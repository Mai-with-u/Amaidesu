"""STTCollector 采集流水线各阶段的失败与回退路径测试。

覆盖目标（改前覆盖率 13%）：
- VAD 评估的坏数据处理（空块 / VAD 抛错）
- 话语起止各阶段在"建连失败 / 发帧失败"时的复位与收尾
- 输入静音时的状态维护与静默满阈值的收尾
- 设备查找的命中 / 未命中 / 出错路径
- 本地音频回调的数据归一化与错误处理
- 采集主循环：坏数据跳过、取消退出时的流清理
"""

from __future__ import annotations

import asyncio
from typing import Any, AsyncGenerator, cast

import numpy as np
import pytest

import tests.modules.collectors.fakes as fakes
from src.modules.collectors.stt import STTCollector
from src.modules.collectors.stt.xunfei_client import STATUS_CONTINUE_FRAME, STATUS_FIRST_FRAME
from src.modules.events.payloads.room import RoomMessagePayload


def make_bare_collector(xunfei: Any = None, **attrs: Any) -> STTCollector:
    """构造走生产构造器的实例：依赖检查结果、讯飞客户端与音频队列经构造器注入。

    本机缺 torch/sounddevice，依赖自检会拒绝构造，core_dependencies 注入依赖
    替身绕开探测；其余差异经公有属性赋值覆写。
    """
    collector = STTCollector(
        config={},
        event_bus=None,
        xunfei=xunfei if xunfei is not None else fakes.FakeXunfeiIatClient(),
        core_dependencies={
            "torch": fakes.FakeTorchModule(),
            "sounddevice": fakes.FakeSoundDeviceModule(),
            "aiohttp": object(),
        },
        audio_queue=asyncio.Queue(),
    )
    collector.vad_model = fakes.FakeVadModel()
    collector.use_remote_stream = True
    for key, value in attrs.items():
        setattr(collector, key, value)
    return collector


async def begin_speaking(collector: STTCollector) -> None:
    """经生产路径进入说话态（``_begin_utterance`` 成功），替代直写内部说话标志。"""
    await collector._begin_utterance(make_silence_bytes(), 0.9)


async def end_utterance_at(collector: STTCollector, now: float, speech_chunk_count: int = 0) -> None:
    """经生产路径把静默计时起点设为指定时刻（``_end_utterance``），替代直写计时字段。"""
    await collector._end_utterance(make_silence_bytes(), now, speech_chunk_count)


def make_silence_bytes(frames: int = 8) -> bytes:
    return np.zeros(frames, dtype=np.int16).tobytes()


# ---------------- VAD 评估 ----------------


def test_evaluate_speech_returns_probability_and_threshold_result() -> None:
    collector = make_bare_collector(vad_model=fakes.FakeVadModel(prob=0.9))
    result = collector._evaluate_speech(make_silence_bytes())
    assert result == (True, 0.9)


def test_evaluate_speech_silent_chunk_below_threshold() -> None:
    collector = make_bare_collector(vad_model=fakes.FakeVadModel(prob=0.1))
    assert collector._evaluate_speech(make_silence_bytes()) == (False, 0.1)


@pytest.mark.parametrize(
    "chunk_bytes",
    [b"", b"\x01"],
    ids=["空块", "奇数字节数"],
)
def test_evaluate_speech_bad_input_returns_none(chunk_bytes: bytes) -> None:
    collector = make_bare_collector()
    assert collector._evaluate_speech(chunk_bytes) is None


def test_evaluate_speech_vad_error_returns_none() -> None:
    collector = make_bare_collector(vad_model=fakes.FakeVadModel(error=RuntimeError("vad 炸了")))
    assert collector._evaluate_speech(make_silence_bytes()) is None


# ---------------- 话语起止阶段 ----------------


async def test_begin_utterance_connect_fail_resets_speaking_state() -> None:
    xunfei = fakes.FakeXunfeiIatClient(ensure_ok=False)
    collector = make_bare_collector(xunfei)

    result = await collector._begin_utterance(make_silence_bytes(), 0.9)

    assert result is None
    assert collector._is_speaking is False  # noqa: SLF001 - 说话标志无公有观察点
    assert ("ensure_connection", None) in xunfei.calls


async def test_begin_utterance_first_frame_fail_closes_connection() -> None:
    xunfei = fakes.FakeXunfeiIatClient(send_error=RuntimeError("发送失败"))
    collector = make_bare_collector(xunfei)

    result = await collector._begin_utterance(make_silence_bytes(), 0.9)

    assert result is None
    assert collector._is_speaking is False  # noqa: SLF001 - 说话标志无公有观察点
    assert ("close", False) in xunfei.calls


async def test_begin_utterance_success_sends_first_frame() -> None:
    xunfei = fakes.FakeXunfeiIatClient()
    collector = make_bare_collector(xunfei)

    result = await collector._begin_utterance(make_silence_bytes(), 0.9)

    assert result == 1
    assert collector._is_speaking is True  # noqa: SLF001 - 说话标志无公有观察点
    assert xunfei.calls == [("ensure_connection", None), ("send_frame", STATUS_FIRST_FRAME, make_silence_bytes())]


async def test_continue_utterance_send_fail_closes_and_resets() -> None:
    xunfei = fakes.FakeXunfeiIatClient(send_error=RuntimeError("发送失败"))
    collector = make_bare_collector(xunfei)

    result = await collector._continue_utterance(make_silence_bytes(), 3)

    assert result == 0
    assert collector._is_speaking is False  # noqa: SLF001 - 说话标志无公有观察点
    assert ("close", False) in xunfei.calls


async def test_continue_utterance_success_increments_count() -> None:
    xunfei = fakes.FakeXunfeiIatClient()
    collector = make_bare_collector(xunfei)

    result = await collector._continue_utterance(make_silence_bytes(), 3)

    assert result == 4
    assert ("send_frame", STATUS_CONTINUE_FRAME, make_silence_bytes()) in xunfei.calls


async def test_end_utterance_send_fail_closes_and_clears_silence_timer() -> None:
    xunfei = fakes.FakeXunfeiIatClient(send_error=RuntimeError("发送失败"))
    collector = make_bare_collector(xunfei)

    result = await collector._end_utterance(make_silence_bytes(), 123.0, 2)

    assert result == 0
    assert collector._is_speaking is False  # noqa: SLF001 - 说话标志无公有观察点
    assert collector._silence_started_time is None  # noqa: SLF001 - 静默计时无公有观察点
    assert ("close", False) in xunfei.calls


async def test_end_utterance_success_starts_silence_timer() -> None:
    xunfei = fakes.FakeXunfeiIatClient()
    collector = make_bare_collector(xunfei)

    result = await collector._end_utterance(make_silence_bytes(), 123.0, 2)

    assert result == 2
    assert collector._silence_started_time == 123.0  # noqa: SLF001 - 静默计时无公有观察点
    assert collector._is_speaking is False  # noqa: SLF001 - 说话标志无公有观察点


async def test_close_current_utterance_carries_last_frame_when_audio_sent() -> None:
    xunfei = fakes.FakeXunfeiIatClient()
    collector = make_bare_collector(xunfei)

    result = await collector._close_current_utterance(5)

    assert result == 0
    assert ("close", True) in xunfei.calls


async def test_close_current_utterance_without_audio_closes_silently() -> None:
    xunfei = fakes.FakeXunfeiIatClient()
    collector = make_bare_collector(xunfei)

    result = await collector._close_current_utterance(0)

    assert result == 0
    assert ("close", False) in xunfei.calls


# ---------------- 输入静音维护 ----------------


async def test_handle_input_silence_speaking_transitions_to_silence_timing() -> None:
    xunfei = fakes.FakeXunfeiIatClient()
    collector = make_bare_collector(xunfei)
    await begin_speaking(collector)
    calls_before = len(xunfei.calls)

    result = await collector._handle_input_silence(3)

    assert result == 3
    assert collector._is_speaking is False  # noqa: SLF001 - 说话标志无公有观察点
    assert collector._silence_started_time is not None  # noqa: SLF001 - 静默计时无公有观察点
    assert len(xunfei.calls) == calls_before  # 静默转段不与讯飞交互


async def test_handle_input_silence_below_threshold_keeps_state() -> None:
    xunfei = fakes.FakeXunfeiIatClient()
    collector = make_bare_collector(xunfei, min_silence_duration_ms=10_000)
    await begin_speaking(collector)
    # 先经生产路径转入静默计时（起点 = 当前 monotonic，阈值 10 秒保证未满）
    await collector._handle_input_silence(3)
    calls_before = len(xunfei.calls)

    result = await collector._handle_input_silence(3)

    assert result == 3
    assert collector._silence_started_time is not None  # noqa: SLF001 - 静默计时无公有观察点
    assert len(xunfei.calls) == calls_before


async def test_handle_input_silence_past_threshold_closes_with_last_frame() -> None:
    xunfei = fakes.FakeXunfeiIatClient()
    collector = make_bare_collector(xunfei, min_silence_duration_ms=1)
    await begin_speaking(collector)
    # 计时起点 0.0：monotonic 起点远大于 1ms，必满阈值
    await end_utterance_at(collector, 0.0, 1)

    result = await collector._handle_input_silence(4)

    assert result == 0
    assert collector._silence_started_time is None  # noqa: SLF001 - 静默计时无公有观察点
    assert collector._is_speaking is False  # noqa: SLF001 - 说话标志无公有观察点
    assert ("close", True) in xunfei.calls


async def test_handle_input_silence_past_threshold_without_audio_closes_without_frame() -> None:
    xunfei = fakes.FakeXunfeiIatClient()
    collector = make_bare_collector(xunfei, min_silence_duration_ms=1)
    await begin_speaking(collector)
    await end_utterance_at(collector, 0.0, 0)

    result = await collector._handle_input_silence(0)

    assert result == 0
    assert ("close", False) in xunfei.calls


async def test_handle_input_silence_past_threshold_without_ws_skips_close() -> None:
    xunfei = fakes.FakeXunfeiIatClient()
    xunfei.set_ws_gone()
    collector = make_bare_collector(xunfei, min_silence_duration_ms=1)
    await begin_speaking(collector)  # 连接不在：进入说话态但不发帧
    await end_utterance_at(collector, 0.0, 0)
    calls_before = len(xunfei.calls)

    await collector._handle_input_silence(4)

    assert len(xunfei.calls) == calls_before
    assert collector._silence_started_time is None  # noqa: SLF001 - 静默计时无公有观察点


# ---------------- 设备查找 ----------------


def test_find_device_index_no_sd_returns_none() -> None:
    collector = make_bare_collector(sd=None)
    assert collector._find_device_index("麦克风", kind="input") is None


def test_find_device_index_matches_by_name_substring() -> None:
    devices = [
        {"name": "麦克风阵列", "max_input_channels": 2, "max_output_channels": 0},
        {"name": "扬声器", "max_input_channels": 0, "max_output_channels": 2},
    ]
    collector = make_bare_collector(sd=fakes.FakeSoundDeviceModule(devices=devices))
    assert collector._find_device_index("麦克风", kind="input") == 0


def test_find_device_index_name_not_found_falls_back_to_default() -> None:
    devices = [{"name": "扬声器", "max_input_channels": 0, "max_output_channels": 2}]
    collector = make_bare_collector(sd=fakes.FakeSoundDeviceModule(devices=devices, default_device=(0, -1)))
    assert collector._find_device_index("不存在的设备", kind="input") is None


def test_find_device_index_default_minus_one_returns_none() -> None:
    collector = make_bare_collector(sd=fakes.FakeSoundDeviceModule(devices=[], default_device=(-1, -1)))
    assert collector._find_device_index(None, kind="input") is None


def test_find_device_index_query_error_returns_none() -> None:
    collector = make_bare_collector(sd=fakes.FakeSoundDeviceModule(query_error=OSError("设备枚举失败")))
    assert collector._find_device_index("麦克风", kind="input") is None


def test_find_device_index_output_kind_uses_second_default() -> None:
    devices = [
        {"name": "麦克风", "max_input_channels": 2, "max_output_channels": 0},
        {"name": "扬声器", "max_input_channels": 0, "max_output_channels": 2},
    ]
    collector = make_bare_collector(sd=fakes.FakeSoundDeviceModule(devices=devices, default_device=(0, 1)))
    assert collector._find_device_index(None, kind="output") == 1


# ---------------- 音频回调 ----------------


def test_audio_callback_int16_mono_enqueues_bytes() -> None:
    collector = make_bare_collector()
    loop = asyncio.new_event_loop()
    try:
        callback = collector._make_audio_callback(loop)
        data = np.array([[100], [-100]], dtype=np.int16)
        callback(data, 2, {}, None)
        loop.stop()
        loop.run_forever()
        audio_queue = collector._internal_audio_queue  # noqa: SLF001 - 队列无公有观察点
        assert audio_queue is not None and audio_queue.qsize() == 1
    finally:
        loop.close()


def test_audio_callback_float32_normalizes_to_int16() -> None:
    collector = make_bare_collector()
    loop = asyncio.new_event_loop()
    try:
        callback = collector._make_audio_callback(loop)
        data = np.array([[0.5], [-0.5]], dtype=np.float32)
        callback(data, 2, {}, None)
        loop.stop()
        loop.run_forever()
        audio_queue = collector._internal_audio_queue  # noqa: SLF001 - 队列无公有观察点
        assert audio_queue is not None and audio_queue.qsize() == 1
    finally:
        loop.close()


def test_audio_callback_with_status_logs_warning() -> None:
    collector = make_bare_collector()
    loop = asyncio.new_event_loop()
    try:
        callback = collector._make_audio_callback(loop)
        data = np.zeros((2, 1), dtype=np.int16)
        # 状态告警不应阻断入队
        callback(data, 2, {}, "input overflow")
        loop.stop()
        loop.run_forever()
        audio_queue = collector._internal_audio_queue  # noqa: SLF001 - 队列无公有观察点
        assert audio_queue is not None and audio_queue.qsize() == 1
    finally:
        loop.close()


# ---------------- cleanup ----------------


async def test_cleanup_disposes_xunfei_and_resets_state() -> None:
    xunfei = fakes.FakeXunfeiIatClient()
    collector = make_bare_collector(xunfei)
    await begin_speaking(collector)  # 经生产路径进入说话态（静默计时为 None）

    await collector.cleanup()

    assert ("dispose", None) in xunfei.calls
    assert collector._is_speaking is False  # noqa: SLF001 - 说话标志无公有观察点
    assert collector._silence_started_time is None  # noqa: SLF001 - 静默计时无公有观察点


# ---------------- 采集主循环 ----------------


async def test_collect_skips_bad_chunks_and_cancels_cleanly() -> None:
    """坏数据块被跳过；取消退出时本地流被停止并关闭、讯飞连接被收尾。"""
    stream = fakes.FakeLocalStream()
    sd = fakes.FakeSoundDeviceWithStream(stream)
    xunfei = fakes.FakeXunfeiIatClient()
    collector = make_bare_collector(
        xunfei,
        use_remote_stream=False,
        sd=sd,
        vad_model=fakes.FakeVadModel(prob=0.1),
    )

    agen: AsyncGenerator[RoomMessagePayload, None] = cast(AsyncGenerator[RoomMessagePayload, None], collector.collect())
    # collect 启动时会重建内部队列：先让任务跑到首个挂起点，再向新队列投喂
    # 一块好数据（静音）+ 一块坏数据（奇数字节触发 VAD 处理错误）
    task = asyncio.create_task(agen.__anext__())
    await asyncio.sleep(0)
    queue = collector._internal_audio_queue  # noqa: SLF001 - 队列无公有观察点
    assert queue is not None
    queue.put_nowait(make_silence_bytes())
    queue.put_nowait(b"\x01")
    await queue.join()

    task.cancel()
    # 取消点在队列等待处：collect 捕获后走 finally 清理并正常收束生成器
    with pytest.raises(StopAsyncIteration):
        await task

    assert "stop" in stream.calls
    assert "close" in stream.calls
    assert ("close", False) in xunfei.calls


async def test_collect_returns_early_without_vad() -> None:
    collector = make_bare_collector(vad_enabled=False)
    payloads = [payload async for payload in collector.collect()]
    assert payloads == []


async def test_collect_remote_stream_mode_yields_recognition_results() -> None:
    """远程流模式下识别结果经 collect 逐条交还消费方，收尾时关闭连接。"""
    payload = fakes.make_room_payload("识别文本")
    xunfei = fakes.FakeXunfeiIatClient(payloads=[payload])
    collector = make_bare_collector(xunfei, vad_model=fakes.FakeVadModel(prob=0.1))

    agen: AsyncGenerator[RoomMessagePayload, None] = cast(AsyncGenerator[RoomMessagePayload, None], collector.collect())
    # collect 启动时会重建内部队列：先让任务跑到首个挂起点，再投一块静音音频驱动循环走到结果排空点
    task = asyncio.create_task(agen.__anext__())
    await asyncio.sleep(0)
    audio_queue = collector._internal_audio_queue  # noqa: SLF001 - 队列无公有观察点
    assert audio_queue is not None
    audio_queue.put_nowait(make_silence_bytes())
    first = await asyncio.wait_for(task, timeout=5.0)
    assert first == payload

    await agen.aclose()
    assert ("close", False) in xunfei.calls
