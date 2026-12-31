"""字幕播放事件跟随器与两个后端适配：started 建会话不出字、出声显示首段（超时兜底）、
句边界事件与估算定时双路切换、failed 显示全文、finished 清空；后端只转发 text 并透传 enabled"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.speech import StreamerSpeechPayload
from src.modules.events.payloads.utterance import (
    UtteranceFailedPayload,
    UtteranceFinishedPayload,
    UtterancePlaybackPauseEndedPayload,
    UtterancePlaybackPauseStartedPayload,
    UtterancePlaybackStartedPayload,
    UtteranceSentenceBoundaryPayload,
    UtteranceStartedPayload,
)
from src.modules.subtitle import DashboardBackend, SubtitleBackend, TkGuiBackend
from src.modules.subtitle.playback_follower import (
    _FIRST_SHOW_FALLBACK_MS,
    PlaybackSubtitleHandle,
    bind_playback_subtitle,
    split_subtitle_segments,
    unbind_playback_subtitle,
)
from src.modules.subtitle.protocol import ReplyQuote
from tests.helpers import FakeClock
from tests.modules.subtitle.helpers import FakeModuleLogger, FakeScheduler


def _service() -> AsyncMock:
    return AsyncMock(show=AsyncMock(), clear=AsyncMock())


def _speech(utterance_id: str, user_name: str | None = None, target_text: str | None = None):
    """构造 streamer.speech 载荷；user_name / target_text 齐全才有引用可登记。"""
    return StreamerSpeechPayload(
        utterance_id=utterance_id,
        text="回复内容",
        emotion="happy",
        emotion_intensity=0.5,
        reply_to_user_name=user_name,
        reply_to_text=target_text,
    )


async def _emit(bus: EventBus, event_name: str, payload) -> None:
    await bus.emit(event_name, payload, source="test")
    await bus.wait_until_drained()


async def test_started_holds_until_playback_failed_shows_full_finished_clears() -> None:
    bus, svc = EventBus(), _service()
    assert isinstance(bind_playback_subtitle(bus, svc, FakeModuleLogger()), PlaybackSubtitleHandle)

    started = UtteranceStartedPayload(utterance_id="utt_p1", speech_text="这句正在播", engine="edge", duration_ms=100)
    await _emit(bus, CoreEvents.TTS_UTTERANCE_STARTED, started)
    svc.show.assert_not_awaited()  # started（合成前）不出字，字幕不领先语音

    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    svc.show.assert_awaited_once_with("这句正在播", "utt_p1", None)  # 出声才显示

    svc.show.reset_mock()
    failed = UtteranceFailedPayload(
        utterance_id="utt_p2", speech_text="失败但字幕要显示", engine="edge", error_message="boom"
    )
    await _emit(bus, CoreEvents.TTS_UTTERANCE_FAILED, failed)  # 合成失败逐句降级：无声音也要给文本
    svc.show.assert_awaited_once_with("失败但字幕要显示", "utt_p2", None)

    finished = UtteranceFinishedPayload(utterance_id="utt_p3", engine="edge", duration_ms=100)
    await _emit(bus, CoreEvents.TTS_UTTERANCE_FINISHED, finished)
    svc.clear.assert_awaited_once()


async def test_subtitle_service_error_does_not_break_the_bus() -> None:
    bus, svc = EventBus(), _service()
    svc.show = AsyncMock(side_effect=RuntimeError("boom"))
    bind_playback_subtitle(bus, svc, FakeModuleLogger())
    seen: list[str] = []

    async def follower(event_name, payload, source=None) -> None:
        seen.append(payload.utterance_id)

    bus.on(CoreEvents.TTS_UTTERANCE_STARTED, follower, model_class=UtteranceStartedPayload)
    await _emit(
        bus,
        CoreEvents.TTS_UTTERANCE_STARTED,
        UtteranceStartedPayload(utterance_id="utt_p4", speech_text="x", engine="edge", duration_ms=1),
    )
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p4"))
    assert seen == ["utt_p4"]  # 装饰性路径的异常被隔离（出声显示路径的 show 失败同样不影响其他订阅者）


def test_binding_needs_both_bus_and_service() -> None:
    assert bind_playback_subtitle(None, _service(), FakeModuleLogger()) is None
    assert bind_playback_subtitle(EventBus(), None, FakeModuleLogger()) is None


def test_handle_subscriptions_match_bus_and_unbind_removes_all() -> None:
    """句柄内的 (事件名, handler) 对与总线实际订阅一一对应。

    bind 后句柄的事件名序列 = 总线注册的事件名序列（顺序即订阅顺序），每路
    恰好一个跟随器 handler；off 按对象身份匹配 handler，句柄退订后总线零
    残留，即证句柄持有的正是订阅时挂入的那批 handler、没有第二份名单错位。
    """
    bus, svc = EventBus(), _service()
    handle = bind_playback_subtitle(bus, svc, FakeModuleLogger())
    assert isinstance(handle, PlaybackSubtitleHandle)
    assert [event_name for event_name, _ in handle.subscriptions] == bus.list_events()
    assert all(bus.get_listeners_count(name) == 1 for name, _ in handle.subscriptions)
    unbind_playback_subtitle(bus, handle, FakeModuleLogger())
    assert bus.list_events() == []


# ---------------- 分段切分 ----------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("你好。今天走！真的吗？", ["你好", "今天走", "真的吗"]),  # 句末标点不显示
        ("等等……好吧。", ["等等", "好吧"]),  # 叠用省略号是边界
        ("天啊！！！真的？！", ["天啊", "真的"]),  # 叠用叹号/问叹连用
        ("没有句末标点的一句话", ["没有句末标点的一句话"]),  # 单段 = 原行为
        ("逗号，也切，分句。收尾", ["逗号", "也切", "分句", "收尾"]),  # 逗号同为切分点且不显示
        ("慢一点,别急,慢慢来。", ["慢一点", "别急", "慢慢来"]),  # 半角逗号同切
        ("第一点；第二点。完了", ["第一点", "第二点", "完了"]),  # 分号是停顿，同切
        ("苹果、香蕉和橘子。", ["苹果、香蕉和橘子"]),  # 顿号是并列不是停顿，不切
        ("提示：请注意，看这里。", ["提示：请注意", "看这里"]),  # 冒号是引出不是停顿，不切
        ("他说：“来吧，坐下。”然后大家就坐了。", ["他说：“来吧，坐下。”然后大家就坐了"]),  # 引号内的逗号/句号不切
        (
            "大家好，“欢迎来到”，今天的直播。开始吧",
            ["大家好", "“欢迎来到”", "今天的直播", "开始吧"],
        ),  # 引号整体作一段，引号外的切点照切
        ("。。。", []),  # 纯标点 → 空段全滤
        ("，，，没有内容的标点。好的", ["没有内容的标点", "好的"]),  # 纯标点段跳过，不产生空段
    ],
)
def test_split_subtitle_segments(text: str, expected: list) -> None:
    assert split_subtitle_segments(text) == expected


# ---------------- 分段跟随：假事件总线 + 注入时钟 + 假定时器 ----------------


def _playback_started(utterance_id: str) -> UtterancePlaybackStartedPayload:
    return UtterancePlaybackStartedPayload(utterance_id=utterance_id)


async def _start(bus: EventBus, text: str, utterance_id: str = "utt_p1", duration_ms: int | None = None) -> None:
    await _emit(
        bus,
        CoreEvents.TTS_UTTERANCE_STARTED,
        UtteranceStartedPayload(utterance_id=utterance_id, speech_text=text, engine="edge", duration_ms=duration_ms),
    )


async def _finish(bus: EventBus, utterance_id: str = "utt_p1") -> None:
    await _emit(
        bus,
        CoreEvents.TTS_UTTERANCE_FINISHED,
        UtteranceFinishedPayload(utterance_id=utterance_id, engine="edge", duration_ms=100),
    )


async def test_first_segment_shows_at_playback_started_not_started() -> None:
    # 字幕跟声音走：started（合成前）不出字，合成首块延迟+声卡预缓冲期间字幕
    # 空窗；出声（首个音频块写声卡）才显示第一段
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "第一段。第二段。第三段")
    svc.show.assert_not_awaited()
    assert len(sched.pending()) == 1  # 出声等待兜底定时在位（首段显示的超时兜底）
    clock.tick(3000)  # 合成首块延迟 3s，音频此刻才真正出声
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    svc.show.assert_awaited_once_with("第一段", "utt_p1", None)
    # 估算此刻才起跑："第二段" 3 字 × 190ms = 570ms + 停顿余量 1000ms
    assert sched.delays() == [_FIRST_SHOW_FALLBACK_MS, 1570]
    assert len(sched.pending()) == 1


async def test_first_show_fallback_displays_when_playback_signal_missing() -> None:
    # 出声信号缺席（播放分接未挂/整句无声）：兜底定时到点把第一段上屏，观众
    # 总能看到文本；不锚估算时钟（没有出声事实就没有零点），停在第一段
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "第一段。第二段")
    assert sched.delays() == [_FIRST_SHOW_FALLBACK_MS]
    clock.tick(_FIRST_SHOW_FALLBACK_MS)
    assert sched.fire_next() is not None
    await _pump()
    svc.show.assert_awaited_once_with("第一段", "utt_p1", None)
    assert sched.pending() == []  # 兜底出字不建估算定时


async def test_late_playback_started_after_fallback_does_not_double_show() -> None:
    # 兜底先出字、出声信号后到：不重复显示首段，只补锚估算零点起跑后续切换
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "第一段。第二段")
    clock.tick(_FIRST_SHOW_FALLBACK_MS)
    assert sched.fire_next() is not None
    await _pump()
    svc.show.assert_awaited_once_with("第一段", "utt_p1", None)
    clock.tick(1000)  # 出声信号迟到 1s
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    assert svc.show.await_count == 1  # 迟到出声信号不重复显示首段
    # 估算定时此刻起跑：3 字 × 190ms = 570ms（距兜底出字已超最短显示时长，无闪切风险）
    assert sched.delays() == [_FIRST_SHOW_FALLBACK_MS, 1570]


async def test_boundary_event_switches_segment_and_cancels_timer() -> None:
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "第一段讲话。第二段讲话。第三段讲话")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    clock.tick(1000)  # 段上屏已足最短时长：边界正常切
    svc.show.reset_mock()
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 1))
    svc.show.assert_awaited_once_with("第二段讲话", "utt_p1", None)
    # 事件先到：兜底定时被取消并按剩余段重排；5 字不足校准起算字数，语速
    # 仍为先验 190ms/字 → 5 × 190 + 停顿余量 1000ms
    assert sched.pending()[0]["delay_ms"] == 1950
    # 文本段耗尽后多余边界事件被忽略（reset_mock 后列表从第二段起计）
    clock.tick(1000)
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 2))
    clock.tick(1000)
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 3))
    calls = [call.args[0] for call in svc.show.await_args_list]
    assert calls == ["第二段讲话", "第三段讲话"]


async def test_early_boundary_within_min_show_is_ignored() -> None:
    # 缺陷场景：静音检测把逗号停顿也报成边界，出声后 ~600ms 就到——首段被过早
    # 切走；段显示不足最短时长的边界事件直接忽略，段不被提前消耗
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "大家晚上好，今天我们聊聊最近发生的一些事。好的")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    clock.tick(600)  # 出声后 600ms：不足最短段显示时长
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 1))
    svc.show.assert_awaited_once_with("大家晚上好", "utt_p1", None)  # 仍停在首段
    clock.tick(400)  # 距上屏已 1000ms：早到的边界放行
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 1))
    calls = [call.args[0] for call in svc.show.await_args_list]
    assert calls == ["大家晚上好", "今天我们聊聊最近发生的一些事"]


def _boundary_at(
    clock: FakeClock, utterance_id: str, segment_index: int, gap_duration_ms: int = 0
) -> UtteranceSentenceBoundaryPayload:
    """带假钟时间戳的边界载荷：说话量闸门比对事件时刻，须与本会话时钟同源。"""
    return UtteranceSentenceBoundaryPayload(
        utterance_id=utterance_id,
        segment_index=segment_index,
        gap_duration_ms=gap_duration_ms,
        timestamp_ms=clock.now_ms(),
    )


async def test_extra_dense_pauses_are_gated_by_spoken_amount() -> None:
    # 缺陷场景：分块合成引擎的音频停顿数多于文本段数（凑块处也停），按序
    # 硬配把文本段提前耗尽、字幕跑在语音前面。对齐口径：累计字数×语速不超
    # 过"累计说话量 + 容差"才把目标段推进到该处，碎停顿形态 = 目标不前进
    # = 等价拒绝（段不消耗），估算定时到点照切
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "播MC啊，先去麦窝把小木屋整利索，门窗户全装好，收尾一句")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    svc.show.reset_mock()

    clock.tick(1200)  # 首段讲完的停顿@1200ms，停顿 300ms：首边界豁免闸门，采纳
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 1, 300))
    svc.show.assert_awaited_once_with("先去麦窝把小木屋整利索", "utt_p1", None)
    # 已说话量 900ms（1200 − 300 停顿）但首段只有 4 字，不足校准起算字数：
    # 语速保持先验 190ms/字 → 第二段预计说话量 11 × 190 + 停顿余量 1000ms
    assert sched.pending()[0]["delay_ms"] == 3090
    svc.show.reset_mock()

    clock.tick(2300)  # 第二段讲完@3500ms，停顿 400ms：累计 15 字×190=2850 ≤ 2800+800，采纳
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 2, 400))
    svc.show.assert_awaited_once_with("门窗户全装好", "utt_p1", None)
    # 校准语速 (900+1900)/(4+11) ≈ 187ms/字，定时取保守值 max(187, 先验190)=190：
    # 第三段预计 6 × 190 + 停顿余量 1000ms
    assert sched.pending()[0]["delay_ms"] == 2140
    svc.show.reset_mock()

    clock.tick(1000)  # 凑块停顿@4500ms，停顿 700ms：累计 21 字×187=3920 > 3100+800，拒绝
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 3, 700))
    svc.show.assert_not_awaited()  # 段不被提前消耗，估算定时保持
    assert len(sched.pending()) == 1

    clock.tick(2500)  # 真实停顿@7000ms，停顿 300ms：累计 21 字×187=3920 ≤ 5300+800，采纳
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 3, 300))
    calls = [call.args[0] for call in svc.show.await_args_list]
    assert calls == ["收尾一句"]


async def test_gate_applies_with_duration_engines_too() -> None:
    # 全量引擎（duration_ms 可用）：段切换估算同为说话量口径（字数 × 语速），
    # 说话量闸门同样生效
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "这句有十个整字啊朋友，第二段话也更长一些。收尾", duration_ms=8000)
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    svc.show.reset_mock()

    clock.tick(1500)  # 首段讲完@1500ms，停顿 100ms：首边界豁免闸门，采纳
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 1, 100))
    svc.show.assert_awaited_once_with("第二段话也更长一些", "utt_p1", None)
    svc.show.reset_mock()

    clock.tick(800)  # 凑块停顿@2300ms，停顿 400ms：累计 19 字×140=2660 > 1800+800，拒绝
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 2, 400))
    svc.show.assert_not_awaited()

    clock.tick(900)  # 真实停顿@3200ms，停顿 100ms：累计 19 字×140=2660 ≤ 2600+800，采纳
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 2, 100))
    svc.show.assert_awaited_once_with("收尾", "utt_p1", None)


async def test_merged_reading_jumps_forward_on_next_boundary() -> None:
    # 并读自愈：引擎把相邻两段并成一口气读（段间无边界事件）时，旧按序硬配
    # 会永久慢一拍；对齐口径下下一个边界按累计说话量一次推进多段，滞后不
    # 残留，其后逐段边界照常
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "甲段有七个字呀，乙段有七个字呀，丙段有七个字呀，丁段有七个字呀，戊段有七个字呀")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    svc.show.reset_mock()

    clock.tick(2000)  # 段1 讲完（1700ms）停 300ms：正常边界切到段2
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 1, 300))
    svc.show.assert_awaited_once_with("乙段有七个字呀", "utt_p1", None)
    svc.show.reset_mock()

    clock.tick(3700)  # 段2+段3 并读一口气讲完（无中间边界）@5700ms 停 300ms：
    # 累计说话量 5100ms 覆盖前 21 字（5100 ≤ 21 字×校准 243），一次跳过段3 到段4
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 3, 300))
    calls = [call.args[0] for call in svc.show.await_args_list]
    assert calls == ["丁段有七个字呀"]  # 一次推进到段4，滞后的段3 不再单独显示

    clock.tick(2000)  # 其后逐段边界照常
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 4, 300))
    calls = [call.args[0] for call in svc.show.await_args_list]
    assert calls == ["丁段有七个字呀", "戊段有七个字呀"]


async def test_missing_boundary_catches_up_on_next_boundary() -> None:
    # 微停顿漏发追平：段2、段3 的触发停顿不足发布下限、不产生边界事件（旧
    # 行为从此"显示段号 = 已说完段号 − 1"永久错位）；对齐口径下段4 讲完的
    # 边界按累计说话量从段2 一次追平到段5，错位不积累
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "甲段有七个字呀，乙段有七个字呀，丙段有七个字呀，丁段有七个字呀，戊段有七个字呀")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    svc.show.reset_mock()

    clock.tick(2000)  # 段1 讲完：正常边界切到段2
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 1, 300))
    svc.show.assert_awaited_once_with("乙段有七个字呀", "utt_p1", None)
    svc.show.reset_mock()

    clock.tick(5400)  # 段2/段3 的停顿都未发布事件，段4 讲完 @7400ms 才有边界：
    # 累计说话量 6800ms 覆盖前 28 字（6800 ≤ 28 字×校准 243），从段2 一次追到段5
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 4, 300))
    calls = [call.args[0] for call in svc.show.await_args_list]
    assert calls == ["戊段有七个字呀"]  # 一次追平三段错位，跳过的段不补显


async def test_mixed_pause_shapes_stay_aligned_without_drift() -> None:
    # 混合形态回放：正常边界、并读、凑块碎停顿（量不足被拒）、微停顿漏发混
    # 出的边界序列（模拟真实合成的随机停顿形态）——全程显示段与累计说话量
    # 对齐，碎停顿不推进、漏发处按累计量追平，无累积滞后
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "甲段有七个字呀，乙段有七个字呀，丙段有七个字呀，丁段有七个字呀，戊段有七个字呀，己段有七个字呀")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    svc.show.reset_mock()

    clock.tick(2000)  # 段1 正常边界 → 段2
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 1, 300))
    svc.show.assert_awaited_once_with("乙段有七个字呀", "utt_p1", None)
    svc.show.reset_mock()

    clock.tick(3700)  # 段2+段3 并读 @5700ms：一次跳到段4
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 3, 300))
    svc.show.assert_awaited_once_with("丁段有七个字呀", "utt_p1", None)
    svc.show.reset_mock()

    clock.tick(1200)  # 段4 讲到一半的凑块碎停顿 @6900ms：累计量不足（6700+800 < 6800），不推进
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 4, 400))
    svc.show.assert_not_awaited()

    clock.tick(800)  # 段4 讲完 @7700ms：正常边界 → 段5
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 4, 300))
    svc.show.assert_awaited_once_with("戊段有七个字呀", "utt_p1", None)
    svc.show.reset_mock()

    clock.tick(3700)  # 段5 的停顿漏发、段6 也讲完 @11400ms：累计量追平 → 段6
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 5, 300))
    calls = [call.args[0] for call in svc.show.await_args_list]
    assert calls == ["己段有七个字呀"]


async def test_fragment_pause_boundary_does_not_advance_target() -> None:
    # 过跳防护：读中凑块停顿发布的边界，累计说话量不足（缺口超过容差）时
    # 对齐目标不前进 = 等价拒绝，段不被提前消耗；够量的真停顿照常采纳
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "十二个字的一小段话呀，第二段也是十二个字呀，第三段还是十二个字呀")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    svc.show.reset_mock()

    clock.tick(2200)  # 段1 真讲完（1900ms）停 300ms：首边界 → 段2
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 1, 300))
    svc.show.assert_awaited_once_with("第二段也是十二个字呀", "utt_p1", None)
    svc.show.reset_mock()

    clock.tick(1000)  # 段2 讲到 1000ms 的凑块停顿：累计 20 字×190=3800 > 2800+800，拒绝
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 2, 100))
    svc.show.assert_not_awaited()
    assert len(sched.pending()) == 1  # 估算定时保持，段不被提前消耗

    clock.tick(1300)  # 段2 真讲完 @4500ms 停 300ms：累计 3800 ≤ 3800+800，采纳
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 2, 300))
    svc.show.assert_awaited_once_with("第三段还是十二个字呀", "utt_p1", None)


async def test_multi_segment_jump_ignores_min_show_gate() -> None:
    # 多段跳不受最短段显示时长约束（追平错位优先于防闪切）：上屏后闸窗内到
    # 达的多跳边界照常推进。真实时间形态下跳段蕴含的说话时长天然超过闸窗，
    # 此场景靠语速校准打到底限（80ms/字）+ 大停顿扣减才可达，是约束的边界形态
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "十整字的首段来开头呀，甲乙，丙丁，戊己")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    svc.show.reset_mock()

    clock.tick(900)  # 首段极速讲完（800ms，校准语速触底 80ms/字）停 100ms → 段2
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 1, 100))
    svc.show.assert_awaited_once_with("甲乙", "utt_p1", None)
    svc.show.reset_mock()

    clock.tick(100)  # 上屏仅 100ms（闸窗内）后三个短段并读完并大停顿：多段跳照常推进
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 3, 400))
    calls = [call.args[0] for call in svc.show.await_args_list]
    assert calls == ["戊己"]  # 跳过段3 直达末段，未受最短显示闸拦截


async def test_first_boundary_is_exempt_from_spoken_amount_gate() -> None:
    # 首切换豁免：校准前语速先验不可信，快读短首段（9 字只讲了 850ms，累计
    # 判据 9×190=1710 > 850+800 会拒）的真停顿不被拒——拒真首边界会整句连
    # 锁错位，豁免保底推进一段
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "欢迎大家来到直播间，今天试试字幕。好")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    svc.show.reset_mock()

    clock.tick(850)  # 首段（9 字）只讲完@850ms：累计判据不足，豁免保底推进一段
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 1))
    svc.show.assert_awaited_once_with("今天试试字幕", "utt_p1", None)


async def test_fallback_delay_uses_current_segment_length() -> None:
    # 切换延时按"正在讲的这段"的预计说话量估算，并抬到最短显示剩余量；
    # 旧实现误用下一段字数，长短段不均时定时会切早/切晚一个段长
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "一二三四五六。七八九十一二三四五。收尾")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    assert sched.pending()[0]["delay_ms"] == 2140  # 首段 6 字 × 190ms + 停顿余量 1000ms
    clock.tick(1260)
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 1))
    # 快读首段校准语速 1260/6 = 210ms/字（保守值 max(210, 190)=210）：
    # 第二段预计 9 字 × 210 + 停顿余量 1000ms
    assert sched.pending()[0]["delay_ms"] == 2890


async def test_comma_level_segments_flow_with_boundaries_and_timer() -> None:
    # 逗号级切分后段数上升：边界事件照段序逐个切换；边界供完的段由估算定时
    # 接管（定时到点同样按累计说话量对齐，累计量覆盖时切最后一段）
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "先把结论说清楚，然后再讲清楚原因，最后给出可操作的建议，大家听完再提问。好的")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    clock.tick(1000)
    for index in range(1, 4):  # 三个边界把前三个逗号段依次切完
        await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", index))
        clock.tick(1200)
    calls = [call.args[0] for call in svc.show.await_args_list]
    assert calls == ["先把结论说清楚", "然后再讲清楚原因", "最后给出可操作的建议", "大家听完再提问"]
    assert len(sched.pending()) == 1  # 最后的"好的"段还有估算兜底定时
    clock.tick(2000)  # 定时到点时累计说话量已覆盖"好的"段：对齐切到最后一段
    sched.fire_next()
    await _pump()
    calls = [call.args[0] for call in svc.show.await_args_list]
    assert calls[-1] == "好的"
    assert sched.pending() == []  # 段耗尽后不再建定时


async def test_boundary_after_segments_exhausted_keeps_last_segment() -> None:
    # 边界数多于段数（静音检测对逗号停顿也报边界）：段耗尽即收会话，多余边界忽略
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "一句话先说清楚，两段意思分开讲。结尾留个念想")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    clock.tick(1000)
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 1))
    clock.tick(1000)
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 2))
    clock.tick(1000)
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 3))  # 段已耗尽
    calls = [call.args[0] for call in svc.show.await_args_list]
    assert calls == ["一句话先说清楚", "两段意思分开讲", "结尾留个念想"]
    assert sched.pending() == []


async def _pump() -> None:
    """泵几个循环拍：定时回调 create_task 出的切段任务落地。"""
    for _ in range(3):
        await asyncio.sleep(0)


async def test_fallback_timer_switches_without_boundary_event() -> None:
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "第一段。第二段")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    assert sched.fire_next() is not None  # 检测不工作：估算定时到点照切
    await _pump()
    svc.show.assert_awaited_with("第二段", "utt_p1", None)


async def test_timer_first_switch_absorbs_late_true_boundary() -> None:
    # 句间缓冲节流把句间停顿拉长后，兜底定时（首段预计说话量 + 余量）恒先
    # 于真实首边界到点。定时完成的第一次切段须消费掉首边界豁免：其后到达
    # 的同一次停顿真边界按普通闸门比对被拒（扣掉拉长停顿后说话量为负），
    # 不得凭豁免再切一段；下一条真边界照常把字幕切到第三段——同一次停顿
    # 被消费两次会让字幕整体错位一位。
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "欢迎来到直播间！今天我们试试字幕断句如何？准备好了吗，那就开始吧")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    assert [call.args[0] for call in svc.show.await_args_list] == ["欢迎来到直播间"]

    clock.tick(2120)  # 定时（7 字 × 先验 190ms + 余量 1000ms）先于被拉长的句间停顿到点
    assert sched.fire_next() is not None
    await _pump()
    assert [call.args[0] for call in svc.show.await_args_list] == [
        "欢迎来到直播间",
        "今天我们试试字幕断句如何",
    ]

    clock.tick(2880)  # 假钟 5000ms 处声音才恢复（句间停顿被节流拉长到约 3s）
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 1, gap_duration_ms=3000))
    assert len(svc.show.await_args_list) == 2  # 同一次停顿的真边界被对齐判据吸收，不二次切段

    clock.tick(4200)  # 第二段讲完（12 字）句末停顿结束：真边界把字幕切到第三段
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 2, gap_duration_ms=2600))
    assert [call.args[0] for call in svc.show.await_args_list][-1] == "准备好了吗"


async def test_pause_events_suspend_fallback_timer_during_silence() -> None:
    # 静音期间墙钟定时不再切段：停顿可能被句间缓冲节流拉长到数秒，定时在
    # 静音里到点会把下一段提前上屏。pause_started 撤定时、pause_ended 重挂，
    # 段切换由句边界事件在真实恢复时刻承担；定时只剩检测彻底失效（事件对
    # 缺席）时的估算兜底一种职责。
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "欢迎来到直播间！今天试试字幕。好")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    assert len(sched.pending()) == 1

    await _emit(
        bus,
        CoreEvents.TTS_UTTERANCE_PAUSE_STARTED,
        UtterancePlaybackPauseStartedPayload(utterance_id="utt_p1"),
    )
    assert sched.pending() == []  # 静音开始即撤兜底定时

    clock.tick(6000)  # 停顿被节流拉长到远超估算 deadline：定时无可触发项，字幕不抢跑
    assert sched.fire_next() is None
    assert [call.args[0] for call in svc.show.await_args_list] == ["欢迎来到直播间"]

    await _emit(
        bus,
        CoreEvents.TTS_UTTERANCE_PAUSE_ENDED,
        UtterancePlaybackPauseEndedPayload(utterance_id="utt_p1", gap_duration_ms=6000),
    )
    # 停顿 6s 已把首段估算量整个耗完：剩余量耗尽也垫空转重试间隔重排（推
    # 进链不断——并读长句无边界事件时定时是唯一推进源，链断 = 字幕僵死到
    # 下一个真停顿），字幕保持第一段等边界接管
    assert len(sched.pending()) == 1
    assert sched.pending()[0]["delay_ms"] == 1500

    clock.tick(100)
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 1, gap_duration_ms=6000))
    assert [call.args[0] for call in svc.show.await_args_list][-1] == "今天试试字幕"  # 切段仍由边界承担


async def test_throttled_pause_without_boundary_keeps_chain_alive() -> None:
    # 现场形态（utt_30）：并读长句只有 pause 事件对、无边界事件（停顿不足
    # 句边界发布下限），且停顿被句间缓冲节流拉长——pause_ended 重挂时静音
    # 已把剩余预期量整个耗尽。旧实现在此放弃排程：其后连读无任何信号源，
    # 字幕僵死到下一个真停顿；修复后垫空转重试间隔，链不断，连读中的对齐
    # 检查到点照常推进
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "十二个字的一小段话呀，第二段也是十二个字呀，第三段还是十二个字呀，末段用十二个字来收尾")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    svc.show.reset_mock()

    clock.tick(2200)  # 段1 讲完停 300ms：正常边界 → 段2
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 1, 300))
    svc.show.assert_awaited_once_with("第二段也是十二个字呀", "utt_p1", None)
    svc.show.reset_mock()

    await _emit(
        bus,
        CoreEvents.TTS_UTTERANCE_PAUSE_STARTED,
        UtterancePlaybackPauseStartedPayload(utterance_id="utt_p1"),
    )
    assert sched.pending() == []  # 静音开始即撤兜底定时

    clock.tick(3500)  # 停顿被节流拉长到 3.5s，期间段2 起的连读无任何边界事件
    await _emit(
        bus,
        CoreEvents.TTS_UTTERANCE_PAUSE_ENDED,
        UtterancePlaybackPauseEndedPayload(utterance_id="utt_p1", gap_duration_ms=3500),
    )
    # 重挂时静音已把剩余量整个耗完（旧实现在此放弃排程 = 推进链死亡）：
    # 垫空转重试间隔，链保持活着
    assert len(sched.pending()) == 1
    assert sched.pending()[0]["delay_ms"] == 1500

    clock.tick(1500)  # 重试到点：累计说话量已覆盖段3（静音虚计入进度钟的口径）→ 跳段推进
    assert sched.fire_next() is not None
    await _pump()
    calls = [call.args[0] for call in svc.show.await_args_list]
    assert calls == ["末段用十二个字来收尾"]  # 不再僵死到下一个真停顿
    assert sched.pending() == []  # 末段耗尽，不再建定时


async def test_noop_timer_fire_rearms_and_chain_still_advances() -> None:
    # 定时到点但目标不前进（判据未过，累计量还不足下一段）：必须重排下一
    # 次对齐检查而不是裸 return——并读长句（连续说话、无边界事件）里定时
    # 是唯一推进源，链断 = 字幕僵死到下一个真停顿。连续空转两轮都仍有定时
    # 在位，其后累计量涨够时推进照常恢复
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "十二个字的一小段话呀，第二段也是十二个字呀，第三段还是十二个字呀，末段用十二个字来收尾")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    svc.show.reset_mock()

    clock.tick(2200)  # 段1 讲完停 300ms → 段2，估算定时重排为 1900+1000
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 1, 300))
    svc.show.assert_awaited_once_with("第二段也是十二个字呀", "utt_p1", None)
    svc.show.reset_mock()

    assert sched.fire_next() is not None  # 定时到点但累计量尚不足段3（判据未过）
    await _pump()
    svc.show.assert_not_awaited()  # 目标不前进，不切段
    assert len(sched.pending()) == 1  # 裸 return 会让推进链在此死亡
    assert sched.pending()[0]["delay_ms"] == 2900  # 按剩余预期量重排（段2 预计 1900 + 余量 1000）

    sched.fire_next()  # 时间未推进再次到点：连续空转仍必须重排（链不死）
    await _pump()
    svc.show.assert_not_awaited()
    assert len(sched.pending()) == 1
    assert sched.pending()[0]["delay_ms"] == 2900

    clock.tick(2600)  # 累计量涨够覆盖段3：对齐推进恢复
    assert sched.fire_next() is not None
    await _pump()
    calls = [call.args[0] for call in svc.show.await_args_list]
    assert calls == ["第三段还是十二个字呀"]


async def test_duration_ms_does_not_drive_segment_timing() -> None:
    # 全量引擎的 duration_ms 含停顿（墙钟口径），不再参与段切换估算：
    # 估算一律走说话量口径（段字数 × 语速），抬到最短显示下限
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "一二三四五。三四五六七。五六七八九", duration_ms=6000)
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    assert sched.pending()[0]["delay_ms"] == 1950  # 首段 5 字 × 190ms + 停顿余量 1000ms
    clock.tick(1000)
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 1))
    assert sched.pending()[0]["delay_ms"] == 1950  # 切换后同口径重排，与总时长无关


async def test_event_beats_timer_no_double_switch() -> None:
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "第一段讲话。第二段讲话。第三段讲话")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    clock.tick(1000)  # 段上屏已足最短时长：边界正常切
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 1))
    # 事件切段后原定时已取消：定时触发不到已被跳过的段
    assert len(sched.pending()) == 1
    clock.tick(1200)  # 累计说话量覆盖第二段：对齐定时切到第三段
    sched.fire_next()
    await _pump()
    calls = [call.args[0] for call in svc.show.await_args_list]
    assert calls == ["第一段讲话", "第二段讲话", "第三段讲话"]  # 无重复切段


# ---------------- 播放开始起跑估算时钟 ----------------


async def test_playback_started_arms_estimation_clock_at_audio_start() -> None:
    # 缺陷场景：流式引擎 started 在合成前发布，估算若从 started 起跑会在出声前
    # 跑完；起跑锚定 playback_started（首块写声卡），任何合成延迟下估算都与听感对齐
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "第一段。第二段。第三段")
    clock.tick(3000)  # 合成首块延迟 3s，音频此刻才真正出声
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    # 估算此刻才起跑："第二段" 3 字 × 190ms = 570ms，抬到最短段显示时长
    assert sched.delays() == [_FIRST_SHOW_FALLBACK_MS, 1570]
    assert len(sched.pending()) == 1


async def test_playback_started_ignored_for_other_utterance() -> None:
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "第一段。第二段", utterance_id="utt_a")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_other"))
    assert sched.delays() == [_FIRST_SHOW_FALLBACK_MS]  # 非本句的播放开始事件：不起跑估算，出声等待兜底仍在等
    assert len(sched.pending()) == 1
    svc.show.assert_not_awaited()  # 其他 utterance 的出声信号不显示本句文本


async def test_playback_started_after_finish_is_ignored() -> None:
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "第一段。第二段", utterance_id="utt_b")
    await _finish(bus, utterance_id="utt_b")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_b"))
    svc.show.assert_not_awaited()  # finished 后迟到的播放开始事件：不出字不建定时
    assert sched.pending() == []  # 兜底定时已随 finished 取消


async def test_estimate_clock_starts_at_playback_not_started() -> None:
    # 估算零点锚在 playback_started（首块写声卡）：started 后等待合成的 5s
    # 不计入说话进度钟，兜底定时按出声时刻重新起算
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "一二三四五六。七八")
    clock.tick(5000)  # started 后 5s 音频才出声
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    assert sched.pending()[0]["delay_ms"] == 2140  # 首段 6 字 × 190ms + 停顿余量，从出声时刻起算


async def test_finished_clears_and_late_boundary_is_ignored() -> None:
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "第一段。第二段")
    await _finish(bus)
    svc.show.assert_not_awaited()  # 未出声即结束（整句无声）：不出字
    svc.clear.assert_awaited_once()
    assert sched.pending() == []  # finished 取消出声等待兜底与估算定时
    svc.show.reset_mock()
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_p1", 1))
    svc.show.assert_not_awaited()  # utterance 结束后迟到事件丢弃


async def test_failed_shows_full_text_without_segmentation() -> None:
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "第一段。第二段")
    svc.show.reset_mock()
    failed = UtteranceFailedPayload(
        utterance_id="utt_p1", speech_text="第一段。第二段", engine="edge", error_message="boom"
    )
    await _emit(bus, CoreEvents.TTS_UTTERANCE_FAILED, failed)
    svc.show.assert_awaited_once_with("第一段。第二段", "utt_p1", None)  # 全文不分段
    assert sched.pending() == []  # 失败即取消分段会话


async def test_new_started_replaces_previous_session() -> None:
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "旧句一。旧句二", utterance_id="utt_a")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_a"))
    await _start(bus, "新句一。新句二", utterance_id="utt_b")  # 旧句会话随新句 started 顶替
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_b"))
    # 旧 utterance 的迟到边界事件不再切新会话的段
    await _emit(bus, CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, _boundary_at(clock, "utt_a", 1))
    calls = [call.args[0] for call in svc.show.await_args_list]
    assert calls == ["旧句一", "新句一"]
    # 旧会话的估算定时与出声等待兜底随顶替取消，只剩新句的估算定时
    assert len(sched.pending()) == 1


async def test_single_segment_shows_full_text_without_schedule() -> None:
    clock, sched = FakeClock(), FakeScheduler()
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger(), now_ms_fn=clock.now_ms, scheduler=sched)
    await _start(bus, "整句无句末标点")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_p1"))
    svc.show.assert_awaited_once_with("整句无句末标点", "utt_p1", None)
    assert sched.pending() == []  # 单段无可切的下一段，出声信号也不建估算定时


# ---------------- 引用弹幕：streamer.speech 登记 → 显示携带 ----------------


async def test_reply_quote_from_speech_flows_into_shows() -> None:
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger())

    await _emit(bus, CoreEvents.STREAMER_SPEECH, _speech("utt_q1", user_name="观众A", target_text="主播你好"))
    await _start(bus, "你好呀观众A。今天玩什么", utterance_id="utt_q1")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_q1"))

    assert svc.show.await_args_list[0].args == ("你好呀观众A", "utt_q1", ReplyQuote(user_name="观众A", text="主播你好"))


async def test_speech_without_reply_target_shows_without_quote() -> None:
    # 主动发言 / 解析不中（宁缺毋假）：无引用可登记，字幕不带引用行
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger())

    await _emit(bus, CoreEvents.STREAMER_SPEECH, _speech("utt_q2"))
    await _start(bus, "大家好", utterance_id="utt_q2")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_q2"))

    assert svc.show.await_args_list[0].args == ("大家好", "utt_q2", None)


async def test_part_id_of_segmented_speech_falls_back_to_base_quote() -> None:
    # 杂谈档分段连播：第 2 段以后的 TTS 事件带基编号加 _pN 后缀，回退基编号查回复目标
    bus, svc = EventBus(), _service()
    bind_playback_subtitle(bus, svc, FakeModuleLogger())

    await _emit(bus, CoreEvents.STREAMER_SPEECH, _speech("utt_q3", user_name="观众B", target_text="唱首歌吧"))
    await _start(bus, "好呀。那我唱了", utterance_id="utt_q3_p2")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_q3_p2"))

    assert svc.show.await_args_list[0].args == ("好呀", "utt_q3_p2", ReplyQuote(user_name="观众B", text="唱首歌吧"))


async def test_unbind_removes_speech_quote_registration() -> None:
    bus, svc = EventBus(), _service()
    handle = bind_playback_subtitle(bus, svc, FakeModuleLogger())
    unbind_playback_subtitle(bus, handle, FakeModuleLogger())

    await _emit(bus, CoreEvents.STREAMER_SPEECH, _speech("utt_q4", user_name="观众C", target_text="早上好"))
    await _start(bus, "早上好呀", utterance_id="utt_q4")
    await _emit(bus, CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, _playback_started("utt_q4"))

    svc.show.assert_not_awaited()  # 退订摘除跟随器全部订阅：引用登记与字幕显示都不再发生


@pytest.mark.parametrize("enabled", [True, False])
async def test_backends_forward_text_only_and_expose_enabled(enabled: bool) -> None:
    widget = MagicMock(show_subtitle=AsyncMock(), clear_subtitle=AsyncMock())
    widget.subtitle_config.enabled = enabled
    dashboard = DashboardBackend(widget)
    gui = MagicMock(enabled=enabled)
    tk = TkGuiBackend(gui)

    for backend in (dashboard, tk):
        assert isinstance(backend, SubtitleBackend) and backend.enabled is enabled
        await backend.show("hello", utterance_id="u-42")  # 展示位暂未消费 utterance_id，只转发 text
        await backend.clear()

    widget.show_subtitle.assert_awaited_once_with("hello", reply_quote=None)
    widget.clear_subtitle.assert_awaited_once_with()
    gui.push_subtitle.assert_called_once_with("hello")
    gui.clear_subtitle.assert_called_once_with()  # 线程安全入队，禁止跨线程直调 Tk（会死锁 GUI 线程）
