"""流式起播门控：PCM 对齐、历史分离、四种模式、降级、超时与预测更新。"""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator, Callable, List, Optional
from unittest.mock import MagicMock

import numpy as np
import pytest

from src.modules.config.core_schemas import StreamingPlaybackParams
from src.modules.tts.streaming_playback import (
    Pcm16Framer,
    PlaybackStartTimeoutError,
    StreamingPlaybackController,
    StreamingPlaybackHistories,
    StreamingPlaybackHistory,
    TextFeatures,
    estimate_text_features,
    iter_aligned_pcm16,
)
from tests.helpers import FakeClock

SAMPLE_RATE = 24000


def _seconds_clock(fake_clock: FakeClock) -> Callable[[], float]:
    return lambda: fake_clock.now_ms() / 1000.0


def _make_controller(
    fake_clock: FakeClock,
    *,
    mode: str = "fixed",
    text: str = "你好",
    utterance_id: str = "utt_test",
    written: Optional[List[tuple[float, int]]] = None,
    history: Optional[StreamingPlaybackHistory] = None,
    hold_gate: bool = False,
    **config_overrides: Any,
) -> tuple[StreamingPlaybackController, List[tuple[float, int]]]:
    written = written if written is not None else []
    config = StreamingPlaybackParams(mode=mode, **config_overrides)
    history = history if history is not None else StreamingPlaybackHistory(config)

    async def _write(chunk: np.ndarray) -> None:
        written.append((fake_clock.now_ms() / 1000.0, int(chunk.size)))

    controller = StreamingPlaybackController(
        config=config,
        sample_rate=SAMPLE_RATE,
        text_features=estimate_text_features(text),
        history=history,
        audio_manager=MagicMock(),
        utterance_id=utterance_id,
        request_started_at=fake_clock.now_ms() / 1000.0,
        write_chunk=_write,
        clock=_seconds_clock(fake_clock),
        wall_clock_ms=fake_clock.now_ms,
        hold_gate=hold_gate,
    )
    return controller, written


def _timed_stream(
    fake_clock: FakeClock,
    schedule: List[tuple[int, int]],
) -> AsyncIterator[np.ndarray]:
    """按绝对毫秒时刻推进假时钟后产出指定样本数的块。"""

    async def _gen() -> AsyncIterator[np.ndarray]:
        last_ms = 0
        for at_ms, samples in schedule:
            if at_ms > last_ms:
                fake_clock.tick(at_ms - last_ms)
                last_ms = at_ms
            yield np.zeros(samples, dtype=np.int16)

    return _gen()


def test_text_features_count_spoken_units_and_punctuation_pause() -> None:
    plain = estimate_text_features("你好世界")
    paused = estimate_text_features("你好，世界！")
    assert plain.units == 4 and paused.units == 4
    assert paused.pause_ms > plain.pause_ms
    assert plain.pause_ms == 0


async def test_pcm_framer_aligns_arbitrary_chunk_boundaries() -> None:
    raw = np.arange(1, 2001, dtype=np.int16).tobytes()
    pieces = [raw[:1], raw[1:7], raw[7:1201], raw[1201:]]
    framer = Pcm16Framer(np.int16)
    output = []

    async def _bytes() -> AsyncIterator[bytes]:
        for piece in pieces:
            yield piece

    async for chunk in iter_aligned_pcm16(_bytes(), framer):
        output.append(chunk)
    joined = np.concatenate(output)
    assert joined.size == 2000
    assert joined.tobytes() == raw
    assert framer.leftover_bytes == 0

    odd = Pcm16Framer(np.int16)
    assert odd.feed(b"\x01\x02\x03").size == 1
    assert odd.leftover_bytes == 1
    assert odd.feed(b"\x04").size == 1
    assert odd.leftover_bytes == 0


def test_histories_separate_instructions_and_plain_cfg_paths() -> None:
    config = StreamingPlaybackParams()
    histories = StreamingPlaybackHistories(config)
    plain = histories.for_instructions("")
    styled = histories.for_instructions("轻快地说话")
    assert plain is not styled
    features = TextFeatures(units=10, pause_ms=0)
    plain.record(actual_duration_s=2.0, features=features, first_packet_s=0.4, steady_rtf=1.2)
    assert plain.rtf_prior == 1.2
    assert styled.rtf_prior == config.initial_rtf
    assert plain.estimate_duration_s(features) == pytest.approx(2.0 * 1.05)
    assert histories.snapshot()["without_instructions"]["samples"] == 1
    assert histories.snapshot()["with_instructions"]["samples"] == 0


async def test_none_mode_starts_on_first_chunk_and_full_waits_for_eos() -> None:
    fake_clock = FakeClock(start_ms=0)
    controller, written = _make_controller(fake_clock, mode="none")
    await controller.play_stream(_timed_stream(fake_clock, [(100, 2400), (500, 2400)]))
    controller.finalize("ok")
    assert [size for _, size in written] == [2400, 2400]
    assert written[0][0] == pytest.approx(0.1)

    fake_clock = FakeClock(start_ms=0)
    controller, written = _make_controller(fake_clock, mode="full")
    await controller.play_stream(_timed_stream(fake_clock, [(100, 2400), (500, 2400)]))
    controller.finalize("ok")
    assert written == [(0.5, 4800)]


async def test_fixed_mode_waits_threshold_but_eos_releases_short_sentence() -> None:
    fake_clock = FakeClock(start_ms=0)
    controller, written = _make_controller(fake_clock, mode="fixed", fixed_prebuffer_ms=2500)
    await controller.play_stream(_timed_stream(fake_clock, [(100, 12000), (300, 2400)]))
    controller.finalize("ok")
    # 0.6s 短句不足 2.5s 阈值，到 EOS 才放行并按一个批次提交
    assert written == [(0.3, 14400)]

    fake_clock = FakeClock(start_ms=0)
    controller, written = _make_controller(fake_clock, mode="fixed", fixed_prebuffer_ms=2500)
    await controller.play_stream(_timed_stream(fake_clock, [(100, 60000), (200, 60000), (900, 2400)]))
    controller.finalize("ok")
    # 第一块凑到 2.5s（60000 样本 @24k）即在 100ms 放行，后续块继续流式写入
    assert [at for at, _ in written] == [pytest.approx(0.1), pytest.approx(0.2), pytest.approx(0.9)]
    assert [size for _, size in written] == [60000, 60000, 2400]


async def test_adaptive_short_sentence_starts_before_eos_while_long_waits_longer() -> None:
    fake_clock = FakeClock(start_ms=0)
    short_controller, short_written = _make_controller(
        fake_clock,
        mode="adaptive",
        text="一二三四五六七八",
        initial_chars_per_second=4.0,
        initial_rtf=1.5,
        safety_margin_ms=500,
        max_wait_ms=10000,
    )
    await short_controller.play_stream(
        _timed_stream(fake_clock, [(100, 12000), (500, 12000), (900, 12000), (2000, 12000)])
    )
    report = short_controller.finalize("ok")
    assert report.buffered_at_start_ms is not None and report.buffered_at_start_ms >= 500
    assert report.degraded is False
    assert short_written and short_written[0][0] < 2.0

    # 同样的到达时间线，长句预估剩余生成更久，必须等到 EOS 才满足连续播放条件
    fake_clock = FakeClock(start_ms=0)
    long_controller, long_written = _make_controller(
        fake_clock,
        mode="adaptive",
        text="一二三四五六七八" * 4,
        initial_chars_per_second=4.0,
        initial_rtf=1.6,
        safety_margin_ms=300,
        max_wait_ms=10000,
    )
    await long_controller.play_stream(
        _timed_stream(fake_clock, [(100, 12000), (500, 12000), (900, 12000), (2000, 12000)])
    )
    long_report = long_controller.finalize("ok")
    assert long_report.buffered_at_start_ms == 2000
    assert long_written and long_written[0][0] == pytest.approx(2.0)


@pytest.mark.parametrize(
    ("policy", "expected_opened", "expected_degraded"),
    [
        ("start_now", True, True),
        ("wait_full", True, True),
        ("fail", False, True),
    ],
)
async def test_adaptive_deadline_policies_are_explicit_and_logged(
    policy: str, expected_opened: bool, expected_degraded: bool, loguru_capture: Any
) -> None:
    fake_clock = FakeClock(start_ms=0)
    controller, written = _make_controller(
        fake_clock,
        mode="adaptive",
        max_wait_ms=5000,
        safety_margin_ms=1000,
        initial_rtf=1.8,
        degrade_policy=policy,
    )
    stream = _timed_stream(fake_clock, [(100, 4800), (6000, 4800)])
    if policy == "fail":
        with pytest.raises(PlaybackStartTimeoutError):
            await controller.play_stream(stream)
        report = controller.finalize("failed")
        assert report.degraded is True
        assert report.timed_out is True and report.timeout_reason == "max_wait_fail"
    else:
        await controller.play_stream(stream)
        report = controller.finalize("ok")
    assert report.degraded is expected_degraded
    assert report.degrade_policy == policy
    assert report.degrade_reason == "max_wait_reached"
    assert bool(written) is expected_opened
    assert any("降级" in record["message"] or "超时" in record["message"] for record in loguru_capture.records)


async def test_retry_reset_keeps_total_wait_deadline_and_no_first_packet_timeout() -> None:
    fake_clock = FakeClock(start_ms=0)
    controller, written = _make_controller(
        fake_clock,
        mode="adaptive",
        max_wait_ms=5000,
        degrade_policy="fail",
    )

    async def failing_stream() -> AsyncIterator[np.ndarray]:
        yield np.zeros(2400, dtype=np.int16)
        raise RuntimeError("stream failed")

    with pytest.raises(RuntimeError):
        await controller.play_stream(failing_stream())
    assert controller.has_submitted_audio is False and written == []
    controller.reset_for_retry()
    fake_clock.tick(5001)

    async def late_stream() -> AsyncIterator[np.ndarray]:
        yield np.zeros(2400, dtype=np.int16)

    with pytest.raises(PlaybackStartTimeoutError):
        await controller.play_stream(late_stream())
    report = controller.finalize("failed")
    assert report.retry_count == 1
    assert report.timed_out is True and report.timeout_reason == "max_wait_fail"
    assert written == []


async def test_rate_window_uses_multiple_samples_not_single_chunk_gap() -> None:
    fake_clock = FakeClock(start_ms=0)
    controller, _ = _make_controller(
        fake_clock,
        mode="adaptive",
        text="一二三四五六七八九十",
        initial_chars_per_second=3.0,
        initial_rtf=2.0,
        safety_margin_ms=0,
        max_wait_ms=100000,
        degrade_policy="wait_full",
    )
    # 0.5s 处先来 0.5s；0.6s 突发送达 1.0s（单块间隔看会算成极快）；随后匀速补块
    await controller.play_stream(
        _timed_stream(
            fake_clock,
            [
                (500, 12000),
                (600, 24000),
                (1500, 12000),
                (2000, 12000),
            ],
        )
    )
    report = controller.finalize("ok")
    assert report.predicted_rtf is not None
    # 若只看 0.5s→0.6s 的突发块会得到接近 0.1 的 RTF；时间窗口估算应明显更高
    assert report.predicted_rtf > 1.0
    assert report.predicted_rtf < 2.5


async def test_cancellation_while_waiting_does_not_write_pcm() -> None:
    fake_clock = FakeClock(start_ms=0)
    controller, written = _make_controller(fake_clock, mode="fixed", fixed_prebuffer_ms=2500)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def hanging_stream() -> AsyncIterator[np.ndarray]:
        yield np.zeros(2400, dtype=np.int16)
        entered.set()
        await release.wait()

    task = asyncio.create_task(controller.play_stream(hanging_stream()))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    report = controller.finalize("cancelled")
    assert written == []
    assert report.status == "cancelled"


async def test_delayed_eos_after_gate_opened_finishes_without_stop_iteration() -> None:
    """门控已放行后流在后台异步结束：EOS 必须走正常收尾，不能冒泡 StopAsyncIteration。"""
    fake_clock = FakeClock(start_ms=0)
    controller, written = _make_controller(fake_clock, mode="none")

    async def delayed_eos() -> AsyncIterator[np.ndarray]:
        yield np.zeros(2400, dtype=np.int16)
        # 让读取任务在下一轮循环仍处于 pending，复现网络流延迟到达 EOF 的形态
        await asyncio.sleep(0)

    await controller.play_stream(delayed_eos())
    report = controller.finalize("ok")
    assert report.status == "ok"
    assert [size for _, size in written] == [2400]


# ----- 预取保持（hold_gate）：两段式合成-播放接口的门控半 -----


async def test_hold_gate_buffers_without_writing_until_released() -> None:
    """预取保持：块只攒不写，EOS 也不放行；release_gate 把攒齐的 PCM 一批放行。"""
    fake_clock = FakeClock(start_ms=0)
    controller, written = _make_controller(fake_clock, mode="fixed", hold_gate=True)
    await controller.play_stream(_timed_stream(fake_clock, [(0, 1200), (100, 1200)]))

    assert written == []  # 预取阶段门不开，只攒不写
    assert controller.submitted_samples == 0
    assert controller.has_submitted_audio is False

    await controller.release_gate()
    assert [size for _, size in written] == [2400]  # 已攒 PCM 合并成一批交给播放器
    assert controller.submitted_samples == 2400


async def test_hold_gate_never_times_out_and_eos_keeps_gate_closed() -> None:
    """预取保持下不起播判定：adaptive 最大等待到期不超时、EOS 不放行，等播放半显式放行。"""
    fake_clock = FakeClock(start_ms=0)
    # 直发路径下 200ms 截止会触发降级/超时；保持下必须平安消费到 EOS 且门仍关着
    controller, written = _make_controller(fake_clock, mode="adaptive", max_wait_ms=200, hold_gate=True)
    await controller.play_stream(_timed_stream(fake_clock, [(0, 600), (500, 600)]))

    assert written == []  # 跨过最大等待也没超时、也没放行
    await controller.release_gate()
    assert [size for _, size in written] == [1200]


def _truncation_alarm_records(loguru_capture: Any) -> List[dict]:
    return [record for record in loguru_capture.records if "疑似合成被提前截断" in record["message"]]


async def test_truncation_alarm_fires_when_actual_audio_far_below_estimate(loguru_capture: Any) -> None:
    """status ok 且实际音频远短于文本估算（估算 ≥10s、比率 <0.7）时，结算发出截断告警。"""
    fake_clock = FakeClock(start_ms=0)
    controller, _ = _make_controller(
        fake_clock,
        mode="none",
        text="一" * 40,
        utterance_id="utt-trunc-1",
        initial_chars_per_second=4.0,
    )
    await controller.play_stream(_timed_stream(fake_clock, [(100, 2400)]))
    report = controller.finalize("ok")
    # 40 单位 @4 单位/秒 × 1.05 保守系数 → 估算 10.5s；只到 0.1s 音频，比率 0.0095
    assert report.estimated_duration_ms == 10_500
    assert report.actual_duration_ms == 100

    records = _truncation_alarm_records(loguru_capture)
    assert len(records) == 1
    assert records[0]["level"] == "WARNING"
    message = records[0]["message"]
    assert "utterance_id=utt-trunc-1" in message
    assert "估算 10.5s" in message
    assert "实际 0.1s" in message
    assert "发声单位 40" in message


@pytest.mark.parametrize(
    ("scenario", "text", "samples", "status"),
    [
        # 实际/估算 ≈ 0.9，高于 0.7 比率阈值，正常完播不告警
        ("ratio_normal", "一" * 40, int(9.45 * SAMPLE_RATE), "ok"),
        # 估算只有 0.525s，低于 10s 下限，即使比率极低也不告警
        ("estimate_below_floor", "你好", 240, "ok"),
        # 非 ok 状态走各自的失败/取消路径，不重复告警
        ("status_not_ok", "一" * 40, 2400, "cancelled"),
    ],
)
async def test_truncation_alarm_suppressed(
    scenario: str, text: str, samples: int, status: str, loguru_capture: Any
) -> None:
    fake_clock = FakeClock(start_ms=0)
    controller, _ = _make_controller(
        fake_clock,
        mode="none",
        text=text,
        initial_chars_per_second=4.0,
    )
    await controller.play_stream(_timed_stream(fake_clock, [(100, samples)]))
    report = controller.finalize(status)
    assert report.status == status
    assert _truncation_alarm_records(loguru_capture) == []


async def test_truncation_alarm_logged_once_when_finalized_repeatedly(loguru_capture: Any) -> None:
    """finalize 幂等：重复结算只发一条截断告警。"""
    fake_clock = FakeClock(start_ms=0)
    controller, _ = _make_controller(
        fake_clock,
        mode="none",
        text="一" * 40,
        initial_chars_per_second=4.0,
    )
    await controller.play_stream(_timed_stream(fake_clock, [(100, 2400)]))
    controller.finalize("ok")
    controller.finalize("ok")
    assert len(_truncation_alarm_records(loguru_capture)) == 1
