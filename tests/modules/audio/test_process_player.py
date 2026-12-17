"""播放子进程隔离验收：主进程占住 GIL 期间，子进程照常消费缓冲并补零。

判据与场 89 怪叫的诊断依据同源（"补零统计冻结"= 回调停摆 = 驱动重复
末帧），本文件反向利用它做断言：

- 测试进程（= 主进程角色）用纯 Python 计算紧循环占住 GIL（``time.sleep``
  会释放 GIL 起不到占用效果）；
- 播放子进程持有自己的解释器与 GIL，不受主进程影响——窗口结束后子进程
  结算统计应显示：预灌音频被完整消费，其后整个窗口由欠载补零静音填满，
  且无底层驱动异常状态记录。

全部用例走 ``backend="null"``（真实时间节奏的拉取线程模拟声卡回调），
不在 CI 里依赖真实声卡。
"""

from __future__ import annotations

import time
from unittest.mock import MagicMock

import numpy as np
import pytest

from src.modules.audio.process_player import ProcessAudioDeviceManager
from tests.modules.audio.fakes import RecordingSink

SAMPLE_RATE = 32000
# 主进程 GIL 占用窗口（秒），对齐事故量级
_HOLD_SECONDS = 5.0
# 预灌音频（秒）：窗口内先播完它，其后时间全由欠载补零填满
_AUDIO_SECONDS = 2.0


def _hold_gil(seconds: float) -> None:
    """纯 Python 计算紧循环占住 GIL 直到截止时刻。"""
    deadline = time.monotonic() + seconds
    accumulator = 0
    while time.monotonic() < deadline:
        accumulator += sum(i * i for i in range(1000))
    assert accumulator >= 0


def _make_manager(sink=None, prebuffer_seconds: float = 0.5) -> ProcessAudioDeviceManager:
    return ProcessAudioDeviceManager(
        sample_rate=SAMPLE_RATE,
        channels=1,
        dtype=np.int16,
        sink=sink,
        prebuffer_seconds=prebuffer_seconds,
        backend="null",
        stall_watchdog_enabled=False,
    )


def _open_stream_with_spawn_retry(manager: ProcessAudioDeviceManager) -> object:
    """并行测试负载高时 Windows spawn 启动子进程可能超过 5 秒握手超时，超时后重试一次 open。"""
    try:
        return manager.open_output_stream()
    except RuntimeError as exc:
        if "应答超时" not in str(exc):
            raise
        return manager.open_output_stream()


def _wait_stats_updated(manager: ProcessAudioDeviceManager, min_played_frames: int, timeout_s: float = 5.0) -> None:
    """轮询等待子进程统计经管道回传并更新到主进程缓存。"""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        stats = manager.stream_underrun_stats
        if stats.played_frames >= min_played_frames:
            return
        time.sleep(0.05)
    raise AssertionError(
        f"等待子进程统计更新超时：played_frames={manager.stream_underrun_stats.played_frames}"
        f" 未达到 {min_played_frames}"
    )


def test_child_process_keeps_consuming_while_main_process_holds_gil() -> None:
    """主进程 GIL 被占住整个窗口，子进程消费缓冲 + 欠载补零持续累计。"""
    manager = _make_manager()
    try:
        stream = manager.open_output_stream()
        assert stream is not None
        manager.start_prepared_stream(stream, utterance_id="isolation")

        audio_frames = SAMPLE_RATE * _AUDIO_SECONDS
        chunk = np.zeros(SAMPLE_RATE // 4, dtype=np.int16)
        for _ in range(int(audio_frames / chunk.size)):
            manager.write_chunk(chunk)
        _wait_stats_updated(manager, min_played_frames=SAMPLE_RATE // 2)

        _hold_gil(_HOLD_SECONDS)

        # 窗口内应消费掉全部预灌音频，其后约 (窗口-音频) 秒由补零静音填满
        _wait_stats_updated(manager, min_played_frames=audio_frames)
        stats = manager.stream_underrun_stats
        expected_zero_fill_ms = int((_HOLD_SECONDS - _AUDIO_SECONDS) * 1000)
        assert stats.duration_ms >= expected_zero_fill_ms * 0.6, (
            f"子进程欠载补零统计不足：补零 {stats.duration_ms}ms，窗口 {_HOLD_SECONDS}s 内"
            f"应约 {expected_zero_fill_ms}ms——隔离失效，子进程疑似被主进程拖停"
        )
        # 驱动重复末帧的诊断依据是补零统计冻结 + 驱动异常状态；结算通路无异常记录
        assert manager.driver_statuses == []
    finally:
        manager.stop_stream(discard_pending=True)
        manager.close()


def test_underrun_and_finish_warnings_carry_utterance_id_and_write_cadence() -> None:
    """实时欠载与结束结算告警都带 utterance_id、写入块数和最大块间隔，便于归因到具体句子与喂流节拍。"""
    manager = _make_manager(prebuffer_seconds=0.3)
    manager.logger = MagicMock()
    try:
        stream = _open_stream_with_spawn_retry(manager)
        assert stream is not None
        manager.start_prepared_stream(stream, utterance_id="utt_diag")
        for _ in range(2):
            manager.write_chunk(np.zeros(SAMPLE_RATE // 4, dtype=np.int16))
        _wait_stats_updated(manager, min_played_frames=SAMPLE_RATE // 2)

        # 停止喂流但保持声卡流不标 EOS，让子进程把缓冲播空并发生真实欠载
        _hold_gil(1.0)
        assert manager.check_playback_underrun() is True
        live_warning = " ".join(str(call) for call in manager.logger.warning.call_args_list)
        assert "声卡播放欠载" in live_warning and "utterance_id=utt_diag" in live_warning

        manager.stop_stream(discard_pending=False)
        finish_calls = [
            str(call) for call in manager.logger.warning.call_args_list if "流式播放结束含欠载" in str(call)
        ]
        assert finish_calls, "至少应有一条结束欠载告警"
        finish_warning = finish_calls[-1]
        assert "utterance_id=utt_diag" in finish_warning
        assert "写入块=2" in finish_warning
        assert "最大块间隔=" in finish_warning
    finally:
        manager.close()


def test_playback_and_sink_tap_work_normally_without_gil_contention() -> None:
    """无竞争时功能不回退：缓冲完整播出、欠载为零、分接收到已播数据。"""
    sink = RecordingSink()
    manager = _make_manager(sink=sink)
    try:
        stream = manager.open_output_stream()
        assert stream is not None
        manager.start_prepared_stream(stream, utterance_id="normal")

        audio_frames = SAMPLE_RATE  # 1 秒
        chunk = np.full(SAMPLE_RATE // 4, 300, dtype=np.int16)
        for _ in range(4):
            manager.write_chunk(chunk)
        manager.stop_stream(discard_pending=False)

        stats = manager.stream_underrun_stats
        assert stats.played_frames >= int(audio_frames * 0.9)
        assert stats.events == 0
        assert manager.driver_statuses == []
        manager.wait_until_sink_drained()
        assert any(name == "start" for name, _ in sink.calls)
        assert any(name == "stop" for name, _ in sink.calls)
        fed_samples = sum(int(c.size) for c in sink.fed_chunks())
        assert fed_samples >= int(audio_frames * 0.9)
    finally:
        manager.close()


def test_child_crash_triggers_warning_and_lazy_restart() -> None:
    """子进程被杀后主进程记告警并惰性重启，新会话可正常打开。"""
    manager = _make_manager()
    try:
        stream = manager.open_output_stream()
        assert stream is not None
        manager.start_prepared_stream(stream, utterance_id="crash")
        old_pid = manager._proc.pid

        manager._proc.terminate()
        manager._proc.join(timeout=3.0)
        assert not manager._proc.is_alive()

        reopened = manager.open_output_stream()
        assert reopened is not None
        assert manager._proc.pid != old_pid
        assert manager._proc.is_alive()
    finally:
        manager.close()


def test_close_terminates_child_process() -> None:
    """close 后子进程退出，不留孤儿。"""
    manager = _make_manager()
    proc = manager._proc
    assert proc is not None and proc.is_alive()
    manager.close()
    deadline = time.monotonic() + 3.0
    while proc.is_alive() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not proc.is_alive()


def test_stop_stream_drains_short_utterance_below_prebuffer() -> None:
    """正常停流走 drain：预缓冲未达、声卡流从未开播的短句也强制开播排空播完。

    旧行为只发 EOS（只标记不排空）：流从未开播则无人结算，父进程超时后
    abort 丢弃缓冲余量——整句静音且记录上写正常完成（场 90 短首句丢段实证）。
    """
    manager = _make_manager(prebuffer_seconds=2.5)
    try:
        stream = manager.open_output_stream()
        assert stream is not None
        manager.start_prepared_stream(stream, utterance_id="short")
        # 写入 0.25 秒音频，远低于 2.5 秒预缓冲：声卡流此刻尚未开播
        manager.write_chunk(np.zeros(SAMPLE_RATE // 4, dtype=np.int16))
        assert not manager.is_stream_started

        start_at = time.monotonic()
        manager.stop_stream(discard_pending=False)
        elapsed_s = time.monotonic() - start_at

        # drain 强制开播排空：缓冲余量被播出并结算，而不是等满兜底超时后丢弃
        stats = manager.stream_underrun_stats
        assert stats.played_frames >= SAMPLE_RATE // 5
        assert elapsed_s < 4.0, f"正常停流耗时 {elapsed_s:.1f}s，疑似走了超时兜底丢弃"
    finally:
        manager.close()


def test_open_output_stream_failure_raises() -> None:
    """打开播放会话失败直接上抛，不再吞成 None（吞 None 曾让整句静音按正常完成记录）。"""
    manager = _make_manager()
    manager.close()  # 进入收尾态：子进程不可用，open 请求必然失败
    try:
        with pytest.raises(RuntimeError):
            manager.open_output_stream()
    finally:
        manager.close()


def test_warmup_keeps_child_alive_and_restarts_dead_child() -> None:
    """播放预热确保子进程在位：存活时不重启，死亡后按惰性重启路径拉起新进程。"""
    manager = _make_manager()
    try:
        manager.warmup()
        assert manager._proc is not None and manager._proc.is_alive()
        old_pid = manager._proc.pid

        manager._proc.terminate()
        manager._proc.join(timeout=3.0)
        manager.warmup()
        assert manager._proc.pid != old_pid
        assert manager._proc.is_alive()
    finally:
        manager.close()


def test_sounddevice_backend_stops_with_library_callback_stop(monkeypatch) -> None:
    """sounddevice 后端的停止信号必须是库自己的 CallbackStop：自定义异常会被
    cffi 当普通回调异常上抛，Windows 下每次流结束弹一次 Python-CFFI 错误窗
    （2026-12-07 场89 直播实弹）。"""
    import sys
    import types

    from src.modules.audio import player_process as pp

    class FakeCallbackStop(BaseException):
        pass

    captured: dict = {}

    class FakeOutputStream:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    fake_sd = types.ModuleType("sounddevice")
    fake_sd.CallbackStop = FakeCallbackStop
    fake_sd.OutputStream = FakeOutputStream
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)

    ctx = pp._ChildContext(conn=None)
    ctx.backend = "sounddevice"
    buffer = pp.PcmStreamBuffer(sample_rate=32000, channels=1, dtype=np.int16)
    buffer.push(np.zeros(32000, dtype=np.int16))
    buffer.mark_eos()

    stream = pp._make_stream(ctx, buffer)
    assert isinstance(stream, FakeOutputStream)

    callback = captured["callback"]
    outdata = np.zeros((32000, 1), dtype=np.int16)
    # 缓冲抽干且已 EOS：pull_into 返回 True → 回调应抛库的 CallbackStop
    try:
        callback(outdata, 32000, None, None)
        raised = None
    except BaseException as exc:  # noqa: BLE001 - 断言异常类型本身
        raised = exc
    assert isinstance(raised, FakeCallbackStop)
    assert not isinstance(raised, pp._CallbackStop)


class _RecordingConn:
    """记录子进程外发消息的管道替身（按发送顺序保存完整元组）。"""

    def __init__(self) -> None:
        self.sent: list[tuple] = []

    def send(self, msg: tuple) -> None:
        self.sent.append(msg)


def test_stream_finished_callback_only_marks_event_and_defers_settle() -> None:
    """驱动回调线程只标记"流已停"事件，结算必须交还消息循环线程。

    结算里的 stream.stop/close 与泵收尾若在驱动回调线程内嵌套执行，Windows
    驱动会让该嵌套流操作阻塞约 2 秒（真机探针实测），'finished' 消息整体
    迟到，主进程排空等待的余量被无谓吃掉。
    """
    from src.modules.audio import player_process as pp

    conn = _RecordingConn()
    ctx = pp._ChildContext(conn=conn)
    ctx.backend = "null"
    buffer = pp.PcmStreamBuffer(sample_rate=SAMPLE_RATE, channels=1, dtype=np.int16)
    buffer.push(np.zeros((SAMPLE_RATE // 5, 1), dtype=np.int16))
    stream = pp._make_stream(ctx, buffer)
    session = pp._ChildSession(buffer=buffer, stream=stream, token=7)
    ctx.session = session

    stream.finished_callback()

    # 回调只标记事件：会话未结算、无外发消息
    assert ctx.session is session
    assert not session.closed
    assert buffer.wait_finished(timeout=0) is True
    assert conn.sent == []

    # 排空路径在消息循环线程完成结算并回传，'finished' 带会话代号
    pp._handle_drain(ctx)
    assert ctx.session is None
    finished_msgs = [msg for msg in conn.sent if msg[0] == "finished"]
    assert finished_msgs, "排空路径应回传 'finished' 结算"
    assert finished_msgs[-1][4] == 7


def test_stale_finished_from_previous_session_is_ignored() -> None:
    """旧会话的迟到结算不得清当前会话状态或预先置位排空等待事件。

    上一句被中止后其 'finished' 才送达时，若被误认为当前会话的结算，下一句
    的 stop_stream 排空等待会立即返回、状态被清零，后续写入被丢弃——整句
    无声。旧结算按会话代号对账忽略。
    """
    manager = _make_manager()
    try:
        manager._session_token = 2
        manager._active_handle = object()
        stats_tuple = (0, 0, 0, SAMPLE_RATE, SAMPLE_RATE)

        manager._on_finished(stats_tuple, [], False, session_token=1)
        assert not manager._session_finished.is_set()
        assert manager._active_handle is not None

        manager._on_finished(stats_tuple, [], False, session_token=2)
        assert manager._session_finished.is_set()
    finally:
        manager.close()


def test_open_output_stream_issues_increasing_session_token() -> None:
    """每次打开会话递增会话代号并随 open 下发，供迟到结算对账。"""
    manager = _make_manager()
    try:
        first = manager.open_output_stream()
        assert first is not None
        token_after_first = manager._session_token
        assert token_after_first > 0
        manager.stop_stream(discard_pending=True)
        second = manager.open_output_stream()
        assert second is not None
        assert manager._session_token == token_after_first + 1
    finally:
        manager.close()
