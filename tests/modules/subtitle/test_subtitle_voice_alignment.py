"""字幕与语音对齐回归夹具：真实录播的地面真值时间线全链路验证。

音频时间线取自 2026-12-18 场次 99 录播的 utterance（utt_59 类句式的地面真
值）：10ms 帧（24kHz）按有声块/静音块喂 ``SentenceBoundarySink``，产生的
句边界事件再按真实恢复时刻回放给字幕跟随器。历史缺陷是段切换抢跑语音
（估算定时领先真实停顿中位 0.46s）：本文件锁定修复后的行为——六次段切换
全部落在声音恢复时刻，凑块长停顿被说话量闸门拒绝、低于发布下限的字间隙
不产生事件，且"started 不出字 / failed 显全文 / finished 清空"三条现行行
为不回归。
"""

from __future__ import annotations

import asyncio
from typing import List, Tuple
from unittest.mock import AsyncMock

import numpy as np

from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.utterance import (
    UtteranceFailedPayload,
    UtteranceFinishedPayload,
    UtterancePlaybackPauseEndedPayload,
    UtterancePlaybackPauseStartedPayload,
    UtterancePlaybackStartedPayload,
    UtteranceSentenceBoundaryPayload,
    UtteranceStartedPayload,
)
from src.modules.subtitle.playback_follower import bind_playback_subtitle
from src.modules.tts.silence_watch import SentenceBoundarySink
from tests.helpers import FakeClock
from tests.modules.subtitle.helpers import AutoFireScheduler, FakeScheduler

SAMPLE_RATE = 24_000
FRAME_MS = 10
UTTERANCE_TEXT = (
    "憧憬少问的那句木炭能不能用，我记下了。这会儿我就在炉子边烧木炭，AE2灌注机就差碳源；"
    "等攒够了，再给发电机添把火，这笔老账就能往下推了。"
)
SEGMENTS = [
    "憧憬少问的那句木炭能不能用",
    "我记下了",
    "这会儿我就在炉子边烧木炭",
    "AE2灌注机就差碳源",
    "等攒够了",
    "再给发电机添把火",
    "这笔老账就能往下推了",
]
# 有声块时间线（相对 playback_started 的秒，闭区间；块间即静音）
VOICED_BLOCKS_S: List[Tuple[float, float]] = [
    (0.06, 1.02),
    (1.04, 1.23),
    (1.57, 1.70),
    (1.72, 2.47),
    (2.87, 3.23),
    (4.15, 4.34),
    (4.38, 4.62),
    (4.85, 5.23),
    (5.25, 5.74),
    (5.76, 5.92),
    (6.53, 6.93),
    (6.98, 7.25),
    (7.27, 7.42),
    (7.45, 7.55),
    (7.56, 7.67),
    (7.70, 8.05),
    (8.71, 8.86),
    (8.88, 9.04),
    (9.09, 9.37),
    (9.73, 9.82),
    (9.98, 10.08),
    (10.09, 10.25),
    (10.26, 10.35),
    (10.38, 10.67),
    (11.45, 11.63),
    (11.66, 11.97),
    (12.01, 12.22),
    (12.37, 12.69),
    (12.71, 13.16),
]
# 声音恢复时刻（≥ 发布下限 300ms 的停顿的结束点，秒）——即事件应发布的时刻
RESUME_TIMES_S = [1.57, 2.87, 4.15, 6.53, 8.71, 9.73, 11.45]
# 期望的六次段切换时刻（声音恢复时刻，秒；4.15s 的凑块停顿不切换）
EXPECTED_SWITCHES_S = [1.57, 2.87, 6.53, 8.71, 9.73, 11.45]


def _timeline_audio() -> List["np.ndarray"]:
    """按时间线拼出整段音频（有声正弦 + 块间静音，首块前静音对齐时间零点）。"""
    pieces: List["np.ndarray"] = []
    cursor = 0.0
    for start_s, end_s in VOICED_BLOCKS_S:
        if start_s > cursor:
            pieces.append(np.zeros(round(SAMPLE_RATE * (start_s - cursor)), dtype=np.float32))
        count = round(SAMPLE_RATE * (end_s - start_s))
        t = np.arange(count, dtype=np.float64) / SAMPLE_RATE
        pieces.append((0.5 * np.sin(2 * np.pi * 440 * t)).astype(np.float32))
        cursor = end_s
    return pieces


async def _pump(bus: EventBus) -> None:
    """泵循环拍并等总线清空：call_soon_threadsafe 回调与后台派发任务落地。"""
    for _ in range(3):
        await asyncio.sleep(0)
    await bus.wait_until_drained()


async def _collect_sink_events() -> List[UtteranceSentenceBoundaryPayload]:
    """把时间线音频按 10ms 帧喂给分接 sink，捕获发布的句边界事件。"""
    bus = EventBus()
    events: List[UtteranceSentenceBoundaryPayload] = []

    async def capture(event_name: str, payload: UtteranceSentenceBoundaryPayload, source: str) -> None:
        events.append(payload)

    bus.on(CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, capture, model_class=UtteranceSentenceBoundaryPayload)
    sink = SentenceBoundarySink(bus)
    sink.start("utt_fixture")
    frame_samples = SAMPLE_RATE * FRAME_MS // 1000
    for audio in _timeline_audio():
        for start in range(0, len(audio), frame_samples):
            sink.feed(audio[start : start + frame_samples], SAMPLE_RATE)
    sink.stop()
    await _pump(bus)
    return events


async def test_sink_publishes_only_real_pauses_on_ground_truth_timeline() -> None:
    # 凑块停顿（0.92s）与真停顿都发布；230ms 字间隙低于发布下限不产生事件
    events = await _collect_sink_events()
    assert [e.gap_duration_ms for e in events] == [340, 400, 920, 610, 660, 360, 780]
    assert [e.segment_index for e in events] == [1, 2, 3, 4, 5, 6, 7]


async def test_sink_publishes_pause_pair_on_every_detectable_gap() -> None:
    # 停顿事件对与句边界同源同路：每个可检测间隙（≥检测阈值 200ms）发布一对
    # pause_started / pause_ended；低于句边界发布下限的 230ms 碎停顿只有事件
    # 对、没有句边界——订阅方（字幕跟随）用事件对在静音期间挂起/重挂兜底
    # 定时，段切换仍只属于句边界。
    bus = EventBus()
    pause_starts: List[UtterancePlaybackPauseStartedPayload] = []
    pause_ends: List[UtterancePlaybackPauseEndedPayload] = []

    async def cap_start(event_name: str, payload: UtterancePlaybackPauseStartedPayload, source: str) -> None:
        pause_starts.append(payload)

    async def cap_end(event_name: str, payload: UtterancePlaybackPauseEndedPayload, source: str) -> None:
        pause_ends.append(payload)

    bus.on(CoreEvents.TTS_UTTERANCE_PAUSE_STARTED, cap_start, model_class=UtterancePlaybackPauseStartedPayload)
    bus.on(CoreEvents.TTS_UTTERANCE_PAUSE_ENDED, cap_end, model_class=UtterancePlaybackPauseEndedPayload)
    sink = SentenceBoundarySink(bus)
    sink.start("utt_fixture")
    frame_samples = SAMPLE_RATE * FRAME_MS // 1000
    for audio in _timeline_audio():
        for start in range(0, len(audio), frame_samples):
            sink.feed(audio[start : start + frame_samples], SAMPLE_RATE)
    sink.stop()
    await _pump(bus)

    assert len(pause_starts) == 8  # 可检测间隙：340/400/920/230/610/660/360/780 各一对
    assert [p.gap_duration_ms for p in pause_ends] == [340, 400, 920, 230, 610, 660, 360, 780]
    assert [p.utterance_id for p in pause_starts] == ["utt_fixture"] * 8


class _Logger:
    def debug(self, msg: str) -> None: ...

    def warning(self, msg: str) -> None: ...


async def _bind_follower(clock: FakeClock, sched: FakeScheduler) -> Tuple[EventBus, AsyncMock]:
    """装好跟随器并建会话（started 已发、未出声）；返回总线与字幕服务替身。"""
    bus, svc = EventBus(), AsyncMock(show=AsyncMock(), clear=AsyncMock())
    bind_playback_subtitle(bus, svc, _Logger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await bus.emit(
        CoreEvents.TTS_UTTERANCE_STARTED,
        UtteranceStartedPayload(utterance_id="utt_fixture", speech_text=UTTERANCE_TEXT, engine="edge"),
        source="test",
    )
    await bus.wait_until_drained()
    return bus, svc


async def test_segment_switches_land_on_voice_resume_moments() -> None:
    # 全链路：sink 的事件按真实恢复时刻回放给跟随器，六次段切换全部落在
    # 声音恢复时刻 ±0.30s；0.92s 凑块停顿不推进段；第二段显示窗口覆盖其
    # 真实说话区间（1.72–2.47s）
    events = await _collect_sink_events()
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = await _bind_follower(clock, sched)

    svc.show.assert_not_awaited()  # playback_started 前不出字
    await bus.emit(
        CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED,
        UtterancePlaybackStartedPayload(utterance_id="utt_fixture"),
        source="test",
    )
    await bus.wait_until_drained()
    anchor_ms = clock.now_ms()  # 出声锚：切换时刻的相对秒以此为零点
    shown: List[Tuple[float, str]] = [(0.0, SEGMENTS[0])]

    for event, resume_s in zip(events, RESUME_TIMES_S, strict=True):
        resume_ms = anchor_ms + int(resume_s * 1000)
        clock.tick(resume_ms - clock.now_ms())  # 假时钟推进到声音恢复时刻（事件时刻基准）
        payload = UtteranceSentenceBoundaryPayload(
            utterance_id="utt_fixture",
            segment_index=event.segment_index,
            gap_duration_ms=event.gap_duration_ms,
            timestamp_ms=clock.now_ms(),
        )
        count_before = svc.show.await_count
        await bus.emit(CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, payload, source="test")
        await bus.wait_until_drained()
        if svc.show.await_count > count_before:
            shown.append(((clock.now_ms() - anchor_ms) / 1000, svc.show.await_args_list[-1].args[0]))

    switches = shown[1:]
    assert [text for _, text in switches] == SEGMENTS[1:]  # 凑块停顿未推进段，其余逐段切完
    switch_times = [t for t, _ in switches]
    for actual, expected in zip(switch_times, EXPECTED_SWITCHES_S, strict=True):
        assert abs(actual - expected) <= 0.30
    # 第二段（"我记下了"，真实说话区间 1.72–2.47s）的显示窗口覆盖该区间
    assert switch_times[0] <= 1.72 + 0.30  # 第二段上屏不晚于其开始说话
    assert switch_times[1] >= 2.47  # 第三段切换不早于第二段说完


async def test_failed_shows_full_text_and_finished_clears_on_fixture_utterance() -> None:
    # 现行行为回归：failed 显全文不分段；finished 清空
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = await _bind_follower(clock, sched)
    await bus.emit(
        CoreEvents.TTS_UTTERANCE_FAILED,
        UtteranceFailedPayload(
            utterance_id="utt_fixture", speech_text=UTTERANCE_TEXT, engine="edge", error_message="boom"
        ),
        source="test",
    )
    await bus.wait_until_drained()
    svc.show.assert_awaited_once_with(UTTERANCE_TEXT, "utt_fixture", None)

    await bus.emit(
        CoreEvents.TTS_UTTERANCE_FINISHED,
        UtteranceFinishedPayload(utterance_id="utt_fixture", engine="edge", duration_ms=13_160),
        source="test",
    )
    await bus.wait_until_drained()
    svc.clear.assert_awaited_once()


# ---------------- 兜底定时参与竞争 / 检测失效 ----------------


# 检测失效下每段切换的下界（秒）：前序各段 预计说话量（字数×160ms）+ 停顿余量 1000ms 累加
DEAD_TIMER_LOWER_BOUNDS_S = [3.08, 4.72, 7.64, 10.24, 11.88, 14.16]


def _collect_shown(svc: AsyncMock, shown: List[Tuple[float, str]], anchor_ms: int, clock: FakeClock) -> None:
    """把字幕服务新增的 show 调用记入 shown（相对出声锚的秒 + 文本）。"""
    while len(shown) < svc.show.await_count:
        shown.append(((clock.now_ms() - anchor_ms) / 1000, svc.show.await_args_list[len(shown)].args[0]))


async def test_events_win_the_race_against_fallback_timer() -> None:
    # 定时器真实参与竞争：假钟 tick 越过 deadline 定时自动开火。锁定修复后
    # 的关键行为——事件在竞争中必胜，六次段切换仍全部落在声音恢复时刻
    events = await _collect_sink_events()
    clock = FakeClock()
    sched = AutoFireScheduler(clock)
    bus, svc = await _bind_follower(clock, sched)
    await bus.emit(
        CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED,
        UtterancePlaybackStartedPayload(utterance_id="utt_fixture"),
        source="test",
    )
    await bus.wait_until_drained()
    anchor_ms = clock.now_ms()
    shown: List[Tuple[float, str]] = [(0.0, SEGMENTS[0])]

    for event, resume_s in zip(events, RESUME_TIMES_S, strict=True):
        clock.tick(anchor_ms + int(resume_s * 1000) - clock.now_ms())
        sched.fire_due()  # 先让到期定时开火（与事件竞争）
        await _pump(bus)
        _collect_shown(svc, shown, anchor_ms, clock)
        payload = UtteranceSentenceBoundaryPayload(
            utterance_id="utt_fixture",
            segment_index=event.segment_index,
            gap_duration_ms=event.gap_duration_ms,
            timestamp_ms=clock.now_ms(),
        )
        await bus.emit(CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, payload, source="test")
        await bus.wait_until_drained()
        _collect_shown(svc, shown, anchor_ms, clock)

    switches = shown[1:]
    assert [text for _, text in switches] == SEGMENTS[1:]  # 逐段切完，凑块停顿不推进段
    for (actual_s, _), expected_s in zip(switches, EXPECTED_SWITCHES_S, strict=True):
        assert abs(actual_s - expected_s) <= 0.30


async def test_detection_failure_still_walks_all_segments_by_timer() -> None:
    # 检测失效（无任何边界事件）：兜底定时自动开火逐段推进，全部文本最终
    # 可见；每段切换不早于"预计说话量 + 停顿余量"下界（晚切允许，不早切）
    clock = FakeClock()
    sched = AutoFireScheduler(clock)
    bus, svc = await _bind_follower(clock, sched)
    await bus.emit(
        CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED,
        UtterancePlaybackStartedPayload(utterance_id="utt_fixture"),
        source="test",
    )
    await bus.wait_until_drained()
    anchor_ms = clock.now_ms()
    shown: List[Tuple[float, str]] = [(0.0, SEGMENTS[0])]

    while len(shown) < len(SEGMENTS) and clock.now_ms() - anchor_ms < 60_000:
        clock.tick(200)
        sched.fire_due()
        await _pump(bus)
        _collect_shown(svc, shown, anchor_ms, clock)

    switches = shown[1:]
    assert [text for _, text in switches] == SEGMENTS[1:]  # 全部段落最终可见
    for (actual_s, _), lower_s in zip(switches, DEAD_TIMER_LOWER_BOUNDS_S, strict=True):
        assert actual_s >= lower_s - 0.20  # 200ms tick 粒度内不低于下界
