"""字幕换段吃真实声音时点的离线端到端贯通证明。

链条全部用真实组件：:class:`PcmStreamBuffer`（含句间缓冲节流）按声卡回调
的 20ms 块长拉取含句间隙静音的 PCM，``pull_into`` 的真实输出块经 played
钩子递入真实 :class:`SentenceBoundarySink`，事件经真实 :class:`EventBus`
派发给 :func:`bind_playback_subtitle` 挂满 8 路订阅的字幕跟随器。唯一替身
是时间与字幕服务：silence_watch 的模块级 ``now_ms`` 按 tests/helpers 的
FakeClock 文档载明的 patch-to-import-site 方式替换成假钟，拉取循环每拉一
个声卡块把假钟推进一个块长——事件时刻、跟随器进度钟与兜底定时全部落在
同一时间轴上，真实时间不流逝。声卡回调本身的"实时性"由此不需要模拟：
pull_into 是纯队列状态函数，块序即播放游标。

场景矩阵：

- **缓冲充足**（参数表 upfront 行）：设计的句间静音原样递到分接，节流不
  触发，句边界时长等于设计静音时长；
- **节流挂起延长停顿**（参数表 held 行与全链路）：句间隙处缓冲不足触发
  节流挂起，挂起期静音照常递分接，停顿按挂起时长延长，句边界仍只在停顿
  结束（声音恢复）时发布，且边界时刻与 pause_ended 时刻同拍；
- **全链路**：句边界在恢复点驱动字幕换段，字间碎停顿（低于发布下限）只
  有事件对没有句边界，兜底定时被停顿事件对挂起、全程零开火（换段全部由
  事件完成），句尾排空静音不进分接，finished 清空。

块长与时长的算术：全部时长取 20ms 的整数倍，检测帧 10ms 也整除块长，因
此载荷里的毫秒断言是精确值而非容差值；唯一依赖的浮点行为是节流的连续静
音累计（480/24000 逐块累加 15 次达到 0.3 阈值）在第 15 块恰好判定成立，
已实测确认。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, List, Tuple
from unittest.mock import AsyncMock

import numpy as np
import pytest

from src.modules.audio.pcm_stream_buffer import PcmStreamBuffer
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.utterance import (
    UtteranceFinishedPayload,
    UtterancePlaybackPauseEndedPayload,
    UtterancePlaybackPauseStartedPayload,
    UtterancePlaybackStartedPayload,
    UtteranceSentenceBoundaryPayload,
    UtteranceStartedPayload,
)
from src.modules.subtitle.playback_follower import bind_playback_subtitle
from src.modules.tts.silence_watch import MIN_PUBLISHED_GAP_MS, SentenceBoundarySink
from tests.helpers import FakeClock
from tests.modules.subtitle.helpers import AutoFireScheduler

SAMPLE_RATE = 24_000
# 声卡回调块长：与子进程 null 后端的模拟回调同量级，检测帧（10ms）整除块长
BLOCK_MS = 20
BLOCK_FRAMES = SAMPLE_RATE * BLOCK_MS // 1000
UTT_ID = "utt_gap_e2e"
UTTERANCE_TEXT = "今晚风好大，我们把窗关上，再煮一壶热茶吧。"
SEGMENTS = ["今晚风好大", "我们把窗关上", "再煮一壶热茶吧"]

# 音频时间线（全部 20ms 整数倍）：首段 600ms + 句间隙设计 420ms + 第二段
# 300ms + 字间碎停顿 260ms（低于发布下限 300ms）+ 第二段余下 300ms +
# 第二个句间隙 500ms + 尾段 500ms
_FIRST_SPEECH_MS = 600
_FIRST_GAP_DESIGNED_MS = 420
_SECOND_SPEECH_HALF_MS = 300
_WORD_GAP_MS = 260
_GAP2_MS = 500
_TAIL_SPEECH_MS = 500
_TOTAL_AUDIO_MS = (
    _FIRST_SPEECH_MS
    + _FIRST_GAP_DESIGNED_MS
    + _SECOND_SPEECH_HALF_MS
    + _WORD_GAP_MS
    + _SECOND_SPEECH_HALF_MS
    + _GAP2_MS
    + _TAIL_SPEECH_MS
)
# 节流挂起的参数：缓冲低于 400ms 且游标静音满 300ms（缓冲节流的间隙判定
# 下限，即 silence_watch 的发布下限）时挂起（拉静音等合成）
_PACE_MIN_BUFFER_MS = 400
_PACE_ENGAGE_SILENCE_MS = MIN_PUBLISHED_GAP_MS
# 全链路的挂起时长：装配拍在游标 2600ms 处补投第二段之后的音频
_TAIL_CUE_MS = 2600
_EOS_CUE_MS = 4300
# 拉取循环的保险上限（正常排空在 _TOTAL_AUDIO_MS + 挂起时长处结束）
_MAX_BLOCKS = 400


def _frames_at(duration_ms: int) -> int:
    """毫秒时长换算成 24kHz 帧数。"""
    return SAMPLE_RATE * duration_ms // 1000


def _voiced_ms(duration_ms: int) -> "np.ndarray":
    """440Hz 正弦有声段（int16，帧 RMS 远高于静音阈值 0.01）。"""
    count = _frames_at(duration_ms)
    t = np.arange(count, dtype=np.float64) / SAMPLE_RATE
    return (0.45 * np.sin(2 * np.pi * 440.0 * t) * 32767.0).astype(np.int16)


def _silence_ms(duration_ms: int) -> "np.ndarray":
    return np.zeros(_frames_at(duration_ms), dtype=np.int16)


def _utterance_pieces() -> List["np.ndarray"]:
    """整句 PCM：首段 + 句间隙 + 第二段前半 + 字间碎停顿 + 第二段后半 + 句间隙 + 尾段。"""
    return [
        _voiced_ms(_FIRST_SPEECH_MS),
        _silence_ms(_FIRST_GAP_DESIGNED_MS),
        _voiced_ms(_SECOND_SPEECH_HALF_MS),
        _silence_ms(_WORD_GAP_MS),
        _voiced_ms(_SECOND_SPEECH_HALF_MS),
        _silence_ms(_GAP2_MS),
        _voiced_ms(_TAIL_SPEECH_MS),
    ]


def _make_buffer(sink: SentenceBoundarySink) -> PcmStreamBuffer:
    """装好 played 钩子直递分接的缓冲（生产里这一跳是子进程回传 + 分接泵）。"""
    return PcmStreamBuffer(
        sample_rate=SAMPLE_RATE,
        channels=1,
        dtype=np.int16,
        on_played_frames=lambda chunk: sink.feed(chunk, SAMPLE_RATE),
        sentence_gap_min_buffer_ms=_PACE_MIN_BUFFER_MS,
    )


def _pull_blocks(buffer: PcmStreamBuffer, blocks: int) -> None:
    """按声卡回调形状拉取固定块数（不关心停流信号，用于拉到指定游标）。"""
    out = np.empty((BLOCK_FRAMES, 1), dtype=np.int16)
    for _ in range(blocks):
        buffer.pull_into(out)


def _pull_until_drained(buffer: PcmStreamBuffer, max_blocks: int = _MAX_BLOCKS) -> None:
    """逐块拉取直到句尾排空（pull_into 返回 True）；超限视为缺陷。"""
    out = np.empty((BLOCK_FRAMES, 1), dtype=np.int16)
    for _ in range(max_blocks):
        if buffer.pull_into(out):
            return
    raise AssertionError("播放缓冲未在限定块数内排空")


async def _pump(bus: EventBus) -> None:
    """泵几个循环拍并等总线清空：call_soon_threadsafe 回调与后台派发任务落地。"""
    for _ in range(3):
        await asyncio.sleep(0)
    await bus.wait_until_drained()


class _EventCapture:
    """句间隙事件族四路载荷的收集器（断言发布时机与成对性用）。"""

    def __init__(self) -> None:
        self.playback_started: List[UtterancePlaybackStartedPayload] = []
        self.pause_starts: List[UtterancePlaybackPauseStartedPayload] = []
        self.pause_ends: List[UtterancePlaybackPauseEndedPayload] = []
        self.boundaries: List[UtteranceSentenceBoundaryPayload] = []

    def subscribe(self, bus: EventBus) -> None:
        async def _on_started(event_name: str, payload: UtterancePlaybackStartedPayload, source: str) -> None:
            self.playback_started.append(payload)

        async def _on_pause_start(event_name: str, payload: UtterancePlaybackPauseStartedPayload, source: str) -> None:
            self.pause_starts.append(payload)

        async def _on_pause_end(event_name: str, payload: UtterancePlaybackPauseEndedPayload, source: str) -> None:
            self.pause_ends.append(payload)

        async def _on_boundary(event_name: str, payload: UtteranceSentenceBoundaryPayload, source: str) -> None:
            self.boundaries.append(payload)

        bus.on(CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _on_started, model_class=UtterancePlaybackStartedPayload)
        bus.on(
            CoreEvents.TTS_UTTERANCE_PAUSE_STARTED, _on_pause_start, model_class=UtterancePlaybackPauseStartedPayload
        )
        bus.on(CoreEvents.TTS_UTTERANCE_PAUSE_ENDED, _on_pause_end, model_class=UtterancePlaybackPauseEndedPayload)
        bus.on(CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _on_boundary, model_class=UtteranceSentenceBoundaryPayload)


class _Logger:
    def debug(self, msg: str) -> None: ...

    def warning(self, msg: str) -> None: ...


# ---------------- 缓冲 → 分接：节流对停顿时长的影响（无跟随器，不需要时间轴） ----------------


@pytest.mark.parametrize(
    ("push_mode", "expected_hold_events", "expected_hold_ms", "expected_first_gap_ms"),
    [
        # 缓冲充足（一次性全投）：节流不触发，句间隙按设计时长 1:1 递到分接
        ("upfront", 0, 0, _FIRST_GAP_DESIGNED_MS),
        # 缓冲不足（第二段晚投）：挂起 600ms，句间隙 = 设计 420 + 挂起 600
        ("held", 1, 600, _FIRST_GAP_DESIGNED_MS + 600),
    ],
)
async def test_buffer_gap_reaches_sink_with_throttle_extension(
    push_mode: str, expected_hold_events: int, expected_hold_ms: int, expected_first_gap_ms: int
) -> None:
    bus = EventBus()
    capture = _EventCapture()
    capture.subscribe(bus)
    sink = SentenceBoundarySink(bus)
    sink.start(UTT_ID)
    buffer = _make_buffer(sink)
    pieces = _utterance_pieces()

    if push_mode == "upfront":
        for piece in pieces:
            buffer.push(piece)
        buffer.mark_eos()
        _pull_until_drained(buffer)
    else:
        # 首段 30 块 + 间隙静音前 15 块：第 16 块起节流挂起（连续静音 300ms 达阈值）
        buffer.push(pieces[0])
        buffer.push(pieces[1])
        _pull_blocks(buffer, _frames_at(_FIRST_SPEECH_MS) // BLOCK_FRAMES + 15)
        _pull_blocks(buffer, expected_hold_ms // BLOCK_MS)  # 挂起期拉静音，缓冲不再下降
        for piece in pieces[2:]:
            buffer.push(piece)
        buffer.mark_eos()
        _pull_until_drained(buffer)
    sink.stop()
    await _pump(bus)

    # 节流挂起把设计的句间隙延长了挂起时长；挂起期静音照常递分接
    assert buffer.hold_events == expected_hold_events
    assert buffer.hold_duration_ms == expected_hold_ms
    # 等待属主动停顿不记欠载：整句无一次真实欠载
    assert buffer.stats().events == 0
    assert len(capture.playback_started) == 1
    # 三个静音段（句间隙 / 字间碎停顿 / 第二个句间隙）各一对停顿事件
    assert len(capture.pause_starts) == 3
    assert len(capture.pause_ends) == 3
    assert [p.gap_duration_ms for p in capture.pause_ends] == [
        expected_first_gap_ms,
        _WORD_GAP_MS,
        _GAP2_MS,
    ]
    # 字间碎停顿（260ms）低于发布下限：只有事件对，没有句边界；两个句间隙各推一段
    assert [(p.segment_index, p.gap_duration_ms) for p in capture.boundaries] == [
        (1, expected_first_gap_ms),
        (2, _GAP2_MS),
    ]


# ---------------- 全链路：缓冲 → 分接 → 事件总线 → 字幕跟随器（换段时点与兜底定时竞争） ----------------


async def test_full_chain_switches_follow_voice_resume_and_fallback_timer_never_fires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeClock()
    # silence_watch 在 feed 时读模块级 now_ms 计事件时刻；替换成假钟后，
    # 事件时刻 = 假钟值 = 锚点 + 已拉块数 × 块长，跟随器消费同一时间轴
    monkeypatch.setattr("src.modules.tts.silence_watch.now_ms", clock.now_ms)
    bus = EventBus()
    capture = _EventCapture()
    capture.subscribe(bus)
    sched = AutoFireScheduler(clock)

    shown: List[Tuple[str, int]] = []

    async def _show(text: str, utterance_id: str, quote: Any = None) -> None:
        shown.append((text, clock.now_ms()))

    svc = SimpleNamespace(show=_show, clear=AsyncMock())
    handle = bind_playback_subtitle(bus, svc, _Logger(), now_ms_fn=clock.now_ms, scheduler=sched)
    # 8 路订阅全部挂上（started/failed/finished/boundary/出声/停顿对/speech）
    assert len(handle.subscriptions) == 8

    await bus.emit(
        CoreEvents.TTS_UTTERANCE_STARTED,
        UtteranceStartedPayload(utterance_id=UTT_ID, speech_text=UTTERANCE_TEXT, engine="e2e"),
        source="test",
    )
    await bus.wait_until_drained()

    sink = SentenceBoundarySink(bus)
    sink.start(UTT_ID)
    buffer = _make_buffer(sink)
    anchor_ms = clock.now_ms()
    held_ms = _TAIL_CUE_MS - (_FIRST_SPEECH_MS + _PACE_ENGAGE_SILENCE_MS)  # 挂起从游标 900ms 到 2600ms
    pieces = _utterance_pieces()
    buffer.push(pieces[0])
    buffer.push(pieces[1])
    tail_pushed = False
    eos_marked = False
    fired_total = 0
    pulled_frames = 0
    out = np.empty((BLOCK_FRAMES, 1), dtype=np.int16)

    for _ in range(_MAX_BLOCKS):
        clock.tick(BLOCK_MS)  # 假钟随播放游标同步推进：本块的发布都落在块尾时刻
        should_stop = buffer.pull_into(out)
        pulled_frames += BLOCK_FRAMES
        if not tail_pushed and pulled_frames >= _frames_at(_TAIL_CUE_MS):
            for piece in pieces[2:]:
                buffer.push(piece)  # "合成追上"：节流挂起释放，句间隙被拉长
            tail_pushed = True
        if not eos_marked and pulled_frames >= _frames_at(_EOS_CUE_MS):
            buffer.mark_eos()
            eos_marked = True
        await _pump(bus)  # 本块产生的事件在当前假钟时刻被跟随器消费
        fired_total += sched.fire_due()  # 兜底定时到点即开火（与事件真实竞争）
        if should_stop:
            break
    sink.stop()
    await bus.emit(
        CoreEvents.TTS_UTTERANCE_FINISHED,
        UtteranceFinishedPayload(utterance_id=UTT_ID, engine="e2e", duration_ms=_TOTAL_AUDIO_MS + held_ms),
        source="test",
    )
    await _pump(bus)

    assert held_ms == 1700
    assert buffer.hold_events == 1
    assert buffer.hold_duration_ms == held_ms
    assert buffer.stats().events == 0
    assert len(capture.playback_started) == 1
    assert capture.playback_started[0].utterance_id == UTT_ID

    # 时间轴（相对出声锚，全部精确值）：首段 0-600；间隙静音 600 起，200ms 检出
    # 触发（payload 时刻 = 静音开始 600）、挂起到 2600、余量 120ms 后 2720 恢复；
    # 字间碎停顿 3020-3280；第二间隙 3580-4080；尾段 4080-4580。事件时刻落在
    # "状态变化所在块"的块尾（拉取前先推钟，feed 时的假钟 = 块尾时刻），故恢复
    # 类事件比游标恢复点晚一个块长
    assert [p.timestamp_ms - anchor_ms for p in capture.pause_starts] == [600, 3020, 3580]
    assert [p.timestamp_ms - anchor_ms for p in capture.pause_ends] == [2740, 3300, 4100]
    assert [p.gap_duration_ms for p in capture.pause_ends] == [2120, 260, 500]
    assert [p.gap_duration_ms for p in capture.pause_ends] == [
        _FIRST_GAP_DESIGNED_MS + held_ms,
        _WORD_GAP_MS,
        _GAP2_MS,
    ]
    # 句边界只属于两个句间隙，发布时刻 = 停顿结束（声音恢复）时刻，逐拍一致
    assert [(p.segment_index, p.gap_duration_ms, p.timestamp_ms - anchor_ms) for p in capture.boundaries] == [
        (1, 2120, 2740),
        (2, 500, 4100),
    ]
    assert capture.boundaries[0].timestamp_ms == capture.pause_ends[0].timestamp_ms
    assert capture.boundaries[1].timestamp_ms == capture.pause_ends[2].timestamp_ms

    # 字幕换段全部落在事件拍点：首段跟出声锚，其后两段各在其句边界恢复点；
    # 字间碎停顿与挂起期的兜底定时 deadline（首段定时 1840 落在挂起静音内、
    # 第二段定时 4700 晚于第二间隙恢复）都没有换段
    assert [text for text, _ in shown] == SEGMENTS
    assert [at_ms - anchor_ms for _, at_ms in shown] == [20, 2740, 4100]
    # 定时零开火：换段全部由事件完成——挂起开始（pause_started）撤掉了
    # deadline 落在静音里的定时，句边界先于每次重挂的 deadline 到达；
    # 先证定时确有排程（首段出声兜底 + 段切换定时），零开火不是空真
    assert len(sched.delays()) >= 2
    assert fired_total == 0
    # finished 清空字幕
    assert svc.clear.await_count == 1
    await bus.wait_until_drained()
