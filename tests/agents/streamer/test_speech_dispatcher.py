"""发言管线：SpeechDispatcher 把 reply 结构化结果扇出到 streamer.speech 业务事件 / 字幕 / TTS 队列。

业务事件与 TTS 启用正交；三路共用同一 utterance_id；任何一路失败都不阻断决策循环。
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agents.streamer.planner import RoundOutcome
from src.agents.streamer.decision_executor import DecisionRoundExecutor
from src.agents.streamer.session_scope import WindowMaterials
from src.agents.streamer.speech_dispatcher import (
    SPEECH_PRIORITY_AUDIENCE,
    SPEECH_PRIORITY_EMERGENCY,
    SPEECH_PRIORITY_HIGHLIGHT,
    SPEECH_PRIORITY_NORMAL,
    SpeechDispatcher,
)
from src.agents.streamer.utterance_queue import (
    SPEECH_PRIORITY_AUDIENCE as QUEUE_PRIORITY_AUDIENCE,
    SPEECH_PRIORITY_EMERGENCY as QUEUE_PRIORITY_EMERGENCY,
    SPEECH_PRIORITY_HIGHLIGHT as QUEUE_PRIORITY_HIGHLIGHT,
    SPEECH_PRIORITY_NORMAL as QUEUE_PRIORITY_NORMAL,
)
from src.agents.streamer.timeline import GameEventBatch
from src.agents.streamer.stats import StreamerStats
from src.agents.streamer.tools.reply_tool import ReplyToolProvider
from src.agents.streamer.trigger_cause import TriggerCause, TriggerKind
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.planner import PlannerDecisionPayload, StreamerStagePayload
from src.modules.events.payloads.speech import StreamerSpeechPayload
from src.modules.events.payloads.utterance import (
    UtteranceDroppedPayload,
    UtterancePlaybackStartedPayload,
    UtteranceStartedPayload,
)
from src.modules.subtitle.protocol import ReplyQuote
from src.modules.tools.registry import ToolRegistry
from tests.agents.streamer.helpers import make_streamer_agent

_TTS_ON = {"enabled": True, "max_queue": 3, "render_timeout_ms": 1000}


class _Engine:
    """TTS 引擎替身：记录 handle_speech，可拖延模拟"合成+播放"全周期。"""

    def __init__(self, delay_s: float = 0.0) -> None:
        self.calls: list[tuple[str, Optional[str]]] = []
        self.delay_s = delay_s

    async def handle_speech(
        self,
        text: str,
        utterance_id: Optional[str] = None,
        emotion: Optional[str] = None,
        emotion_intensity: Optional[float] = None,
    ) -> None:
        self.calls.append((text, utterance_id))
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)


def _capture_speech(bus: EventBus) -> list[tuple[float, StreamerSpeechPayload]]:
    captured: list[tuple[float, StreamerSpeechPayload]] = []

    async def _capture(event_name: str, payload: Any, source: Optional[str] = None) -> None:
        captured.append((time.monotonic(), payload))

    bus.on(CoreEvents.STREAMER_SPEECH, _capture, model_class=StreamerSpeechPayload)
    return captured


async def _until(condition, timeout: float = 2.0) -> None:
    async def _poll() -> None:
        while not condition():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_poll(), timeout)


@pytest.fixture
async def started():
    """启动后的 dispatcher 工厂，测试结束统一 stop。"""
    dispatchers: list[SpeechDispatcher] = []

    async def _make(*, bus=None, subtitle=None, engine=None, config=None) -> SpeechDispatcher:
        dispatcher = SpeechDispatcher(event_bus=bus, subtitle_service=subtitle, tts_engine=engine, speech_config=config)
        await dispatcher.start()
        dispatchers.append(dispatcher)
        return dispatcher

    yield _make
    for dispatcher in dispatchers:
        await dispatcher.stop()


async def test_dispatch_fans_out_with_shared_utterance_id(started) -> None:
    bus, engine = EventBus(), _Engine()
    captured = _capture_speech(bus)
    dispatcher = await started(bus=bus, engine=engine, config=_TTS_ON)

    result = await dispatcher.dispatch(
        {"speech": "你好", "emotion": {"name": "happy", "intensity": 0.8}},
        target_user_id="u1",
        reply_to_message_id="m9",
        round_id="rnd_1",
    )
    await _until(lambda: captured and engine.calls)

    speech, emotion, utterance_id = result
    assert (speech, emotion) == ("你好", "happy") and utterance_id.startswith("utt_")
    payload = captured[0][1]
    assert (payload.text, payload.utterance_id, payload.round_id) == ("你好", utterance_id, "rnd_1")
    assert (payload.target_user_id, payload.reply_to_message_id) == ("u1", "m9")
    assert (payload.emotion, payload.emotion_intensity) == ("happy", 0.8)
    assert engine.calls == [("你好", utterance_id)]
    assert dispatcher.utterance_queue.get_stats()["enqueued"] == 1


async def test_dispatch_stages_in_flight_text_until_the_round_settles(started) -> None:
    """已受理未记为已说的台词在在途暂存可见：出口前核对阻塞期间守卫能比对到，收尾即移除（场115 盲区）。

    前一句生成完还在等播放空档（这里用阻塞的出口前核对占住流程）时，并发生成的复读守卫
    经 ``staged_texts`` 看得到它，第二条就不会逐字照抄。
    """
    bus, engine = EventBus(), _Engine()
    dispatcher = await started(bus=bus, engine=engine, config=_TTS_ON)
    release = asyncio.Event()

    async def _blocked_before_emit(candidate: str) -> Optional[str]:
        await release.wait()
        return candidate

    task = asyncio.create_task(
        dispatcher.dispatch(
            {"speech": "脚手架先欠着，回头补上", "emotion": {"name": "neutral", "intensity": 0.5}},
            before_emit=_blocked_before_emit,
        )
    )
    await _until(lambda: dispatcher.staged_texts() == ["脚手架先欠着，回头补上"])

    release.set()
    await task
    assert dispatcher.staged_texts() == []
    await _until(lambda: any(call[0] == "脚手架先欠着，回头补上" for call in engine.calls))


async def test_dispatch_unstages_when_before_emit_vetoes_the_speech(started) -> None:
    """出口前核对拦下的台词不留在在途暂存里：派发收尾即移除，不残留成假样本。"""
    dispatcher = await started(bus=EventBus(), engine=_Engine(), config=_TTS_ON)

    async def _veto(_candidate: str) -> Optional[str]:
        return None

    result = await dispatcher.dispatch(
        {"speech": "这句会被拦下", "emotion": {"name": "neutral", "intensity": 0.5}},
        before_emit=_veto,
    )

    assert result is None
    assert dispatcher.staged_texts() == []


async def test_reaction_stages_text_while_waiting_for_a_busy_queue(started) -> None:
    """即时反应等前一句播完期间，这句反应在在途暂存可见；播完派发收尾即移除。"""
    gate = asyncio.Event()

    class _GatedEngine:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def handle_speech(
            self,
            text: str,
            utterance_id: Optional[str] = None,
            emotion: Optional[str] = None,
            emotion_intensity: Optional[float] = None,
        ) -> None:
            self.calls.append(text)
            await gate.wait()

    engine = _GatedEngine()
    config = {
        "enabled": True,
        "max_queue": 3,
        "render_timeout_ms": 10_000,
        "max_pending": 0,
        "wait_playback_timeout_ms": 10_000,
    }
    bus = EventBus()
    dispatcher = await started(bus=bus, engine=engine, config=config)

    blocked = asyncio.create_task(
        dispatcher.dispatch({"speech": "先播这句占住嘴", "emotion": {"name": "neutral", "intensity": 0.5}})
    )
    await _until(lambda: dispatcher.utterance_queue is not None and dispatcher.utterance_queue.busy)
    reaction = asyncio.create_task(
        dispatcher.dispatch_reaction("蜘蛛又从背后偷袭我了！", emotion="scared", emotion_intensity=0.7, wait_ms=9_000)
    )
    await _until(lambda: dispatcher.staged_texts() == ["蜘蛛又从背后偷袭我了！"])
    assert not engine.calls or engine.calls[-1] != "蜘蛛又从背后偷袭我了！"

    gate.set()
    await asyncio.gather(blocked, reaction)
    assert dispatcher.staged_texts() == []


async def test_dispatch_carries_reply_quote_to_event_and_subtitle(started) -> None:
    """引用弹幕（回的是谁说的哪句）随发言事件与字幕 show 链出站：直出模式字幕带上引用。"""
    bus = EventBus()
    captured = _capture_speech(bus)
    subtitle = MagicMock()
    subtitle.show = AsyncMock()
    dispatcher = await started(bus=bus, subtitle=subtitle)  # 无引擎 → 派发直出

    quote = ReplyQuote(user_name="观众A", text="主播你好")
    await dispatcher.dispatch(
        {"speech": "你好呀", "emotion": {}},
        reply_to_message_id="m1",
        reply_quote=quote,
    )
    await _until(lambda: captured and subtitle.show.await_count)

    payload = captured[0][1]
    assert (payload.reply_to_user_name, payload.reply_to_text) == ("观众A", "主播你好")
    assert subtitle.show.await_args.args[2] == quote


async def test_dispatch_without_reply_quote_leaves_event_fields_none(started) -> None:
    bus = EventBus()
    captured = _capture_speech(bus)
    dispatcher = await started(bus=bus)

    await dispatcher.dispatch({"speech": "大家好呀", "emotion": {}})
    await _until(lambda: captured)

    payload = captured[0][1]
    assert payload.reply_to_user_name is None and payload.reply_to_text is None


@pytest.mark.parametrize(("given", "expected"), [(None, 0), (42, 42)], ids=["stamped_later", "closing_session"])
async def test_dispatch_carries_explicit_session_id(started, given: Optional[int], expected: int) -> None:
    """常规发言不带场次号（交给盖章拦截器按进行中场次补）；收播道别那一轮带刚结束那一场的编号。"""
    bus = EventBus()
    captured = _capture_speech(bus)
    dispatcher = await started(bus=bus)

    kwargs = {} if given is None else {"live_session_id": given}
    await dispatcher.dispatch({"speech": "下次见", "emotion": {}}, **kwargs)
    await _until(lambda: captured)

    assert captured[0][1].live_session_id == expected


async def test_wait_idle_returns_at_once_without_playback_queue(started) -> None:
    """TTS 关着没有播放队列：队尾没有要等的，立即返回已空闲。"""
    dispatcher = await started()

    assert dispatcher.utterance_queue is None
    assert await dispatcher.wait_idle(timeout_ms=30_000) is True


async def test_wait_idle_forwards_limit_and_verdict_of_playback_queue(started, monkeypatch) -> None:
    """有播放队列时把等待上限原样交给队列，等满仍没播完（TTS 卡住）如实返回 False。"""
    dispatcher = await started(engine=_Engine(), config=_TTS_ON)
    asked: list[Optional[int]] = []

    async def _stuck(timeout_ms: Optional[int] = None) -> bool:
        asked.append(timeout_ms)
        return False

    monkeypatch.setattr(dispatcher.utterance_queue, "wait_idle", _stuck)

    assert await dispatcher.wait_idle(timeout_ms=30_000) is False
    assert asked == [30_000]


async def test_utterance_ids_increment_per_dispatch(started) -> None:
    dispatcher = await started()
    ids = [(await dispatcher.dispatch({"speech": f"第 {i} 句", "emotion": ""}))[2] for i in range(3)]
    assert all(re.fullmatch(r"utt_\d+_\d+", uid) for uid in ids)
    assert [int(uid.rsplit("_", 1)[1]) for uid in ids] == [1, 2, 3]
    assert dispatcher.utterance_seq == 3


async def test_empty_speech_and_non_dict_payload_are_dropped(started, loguru_capture) -> None:
    bus = EventBus()
    subtitle = MagicMock()
    subtitle.show = AsyncMock()
    captured = _capture_speech(bus)
    dispatcher = await started(bus=bus, subtitle=subtitle)

    for empty in ("", "   ", "\n\t  "):
        await dispatcher.dispatch({"speech": empty, "emotion": {"name": "happy", "intensity": 0.5}})
    # 非 dict（reply 工具失败的防御性兜底）：WARN 后跳过
    assert await dispatcher.dispatch(["speech", "emotion"]) is None
    await asyncio.sleep(0.05)

    assert captured == [] and subtitle.show.await_count == 0
    assert dispatcher.utterance_seq == 0
    assert any(r["level"] == "WARNING" and "非 dict" in r["message"] for r in loguru_capture.records)


@pytest.mark.parametrize(
    ("config", "engine"),
    [(None, _Engine()), ({"enabled": False}, _Engine()), (_TTS_ON, None)],
    ids=["default_off", "disabled", "enabled_without_engine"],
)
async def test_tts_off_still_emits_business_speech(started, config, engine) -> None:
    bus = EventBus()
    captured = _capture_speech(bus)
    dispatcher = await started(bus=bus, engine=engine, config=config)
    assert dispatcher.tts_enabled is False and dispatcher.utterance_queue is None

    result = await dispatcher.dispatch({"speech": "今天好冷", "emotion": ""})
    await _until(lambda: captured)

    payload = captured[0][1]
    assert result[0] == payload.text == "今天好冷"
    # 情绪必有值：空串按生产者同款语义规范化为 neutral
    assert (payload.emotion, payload.emotion_intensity) == ("neutral", 0.5)
    assert dispatcher.utterance_seq == 1


async def test_subtitle_failure_does_not_block_dispatch(started, loguru_capture) -> None:
    """直出模式下字幕 show 异常被吞（WARN 记录），派发路径不受影响。"""
    subtitle = MagicMock()
    subtitle.show = AsyncMock(side_effect=RuntimeError("simulated subtitle failure"))
    dispatcher = await started(bus=EventBus(), subtitle=subtitle, config=_TTS_ON)

    result = await dispatcher.dispatch({"speech": "字幕坏了", "emotion": ""})
    await _until(lambda: subtitle.show.await_count)
    assert result is not None
    assert any(r["level"] == "WARNING" and "字幕 show 异常" in r["message"] for r in loguru_capture.records)


# 字幕源择流：裁决在 dispatcher 构造期，两模式互斥


async def test_subtitle_modes_are_mutually_exclusive(started) -> None:
    """TTS 引擎在位 → 跟随播放事件驱动字幕，派发直出停用；无引擎 → 直出。"""
    bus, engine = EventBus(), _Engine()
    follow_subtitle = MagicMock()
    follow_subtitle.show = AsyncMock()
    follow_dispatcher = await started(bus=bus, subtitle=follow_subtitle, engine=engine, config=_TTS_ON)
    assert follow_dispatcher._subtitle_follows_playback is True

    # 派发一句：只走 TTS 队列，不直出字幕
    await follow_dispatcher.dispatch({"speech": "第一句", "emotion": {}})
    await _until(lambda: len(engine.calls) == 1)
    await asyncio.sleep(0.05)
    assert follow_subtitle.show.await_count == 0

    # 播放事件到达时字幕跟随显示：started（合成前）不出字，出声才显示首段
    await bus.emit(
        CoreEvents.TTS_UTTERANCE_STARTED,
        UtteranceStartedPayload(utterance_id=engine.calls[0][1], speech_text=engine.calls[0][0], engine="test"),
        source="test",
    )
    await bus.wait_until_drained()
    assert follow_subtitle.show.await_count == 0  # started 阶段不出字

    await bus.emit(
        CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED,
        UtterancePlaybackStartedPayload(utterance_id=engine.calls[0][1]),
        source="test",
    )
    await _until(lambda: follow_subtitle.show.await_count == 1)
    assert follow_subtitle.show.await_args.args == ("第一句", engine.calls[0][1], None)

    # 无引擎：直出模式，派发即显示
    direct_subtitle = MagicMock()
    direct_subtitle.show = AsyncMock()
    direct_dispatcher = await started(bus=bus, subtitle=direct_subtitle, engine=None, config=_TTS_ON)
    assert direct_dispatcher._subtitle_follows_playback is False
    await direct_dispatcher.dispatch({"speech": "第二句", "emotion": {}})
    await _until(lambda: direct_subtitle.show.await_count == 1)
    assert direct_subtitle.show.await_args.args[0] == "第二句"


async def test_start_failure_falls_back_subtitle_to_direct(monkeypatch) -> None:
    """TTS 管线启动失败降级后：解绑播放跟随器、回切派发直出，字幕不全哑。"""
    bus, engine = EventBus(), _Engine()
    subtitle = MagicMock()
    subtitle.show = AsyncMock()
    dispatcher = SpeechDispatcher(event_bus=bus, subtitle_service=subtitle, tts_engine=engine, speech_config=_TTS_ON)
    assert dispatcher._subtitle_follows_playback is True

    class _BoomQueue:
        def __init__(self, **kwargs: Any) -> None:
            raise RuntimeError("队列起不来")

    monkeypatch.setattr("src.agents.streamer.speech_dispatcher.UtteranceQueue", _BoomQueue)
    await dispatcher.start()
    assert dispatcher.tts_enabled is False
    assert dispatcher._subtitle_follows_playback is False

    # 跟随器已退订：播放事件不再驱动字幕
    await bus.emit(
        CoreEvents.TTS_UTTERANCE_STARTED,
        UtteranceStartedPayload(utterance_id="utt_x", speech_text="不该显示", engine="test"),
        source="test",
    )
    await asyncio.sleep(0.05)
    assert subtitle.show.await_count == 0

    # 派发直出恢复：dispatch 即显示
    await dispatcher.dispatch({"speech": "直出这句", "emotion": {}})
    await _until(lambda: subtitle.show.await_count == 1)
    assert subtitle.show.await_args.args[0] == "直出这句"
    await dispatcher.stop()


async def test_stop_is_idempotent() -> None:
    dispatcher = SpeechDispatcher(event_bus=None, subtitle_service=None, tts_engine=_Engine(), speech_config=_TTS_ON)
    await dispatcher.start()
    assert dispatcher.utterance_queue is not None
    await dispatcher.stop()
    await dispatcher.stop()
    assert dispatcher.utterance_queue is None


# 发言等播放（背压闸）


def _playback_config(wait: bool, timeout_ms: int = 5000, max_pending: int = 0) -> dict:
    return {
        **_TTS_ON,
        "render_timeout_ms": 5000,
        "wait_playback": wait,
        "wait_playback_timeout_ms": timeout_ms,
        "max_pending": max_pending,
    }


@pytest.mark.parametrize(("wait", "min_gap", "max_gap"), [(True, 0.3, 9.9), (False, 0.0, 0.3)])
async def test_wait_playback_gates_next_speech(started, wait: bool, min_gap: float, max_gap: float) -> None:
    """max_pending=0（排空闸）：第二句的业务事件要等第一句播完；关闭时连续 dispatch 不阻塞。"""
    bus, engine = EventBus(), _Engine(delay_s=0.4)
    captured = _capture_speech(bus)
    dispatcher = await started(bus=bus, engine=engine, config=_playback_config(wait))

    await dispatcher.dispatch({"speech": "第一句", "emotion": {}})
    await dispatcher.dispatch({"speech": "第二句", "emotion": {}})
    await _until(lambda: len(engine.calls) == 2 and len(captured) == 2)

    assert min_gap <= captured[1][0] - captured[0][0] < max_gap
    assert [text for text, _ in engine.calls] == ["第一句", "第二句"]


async def test_max_pending_releases_next_speech_while_playing(started) -> None:
    """默认 max_pending=1（欠一句）：第一句播放中，第二句业务事件立即发出、排进队列等播。"""
    bus, engine = EventBus(), _Engine(delay_s=0.5)
    captured = _capture_speech(bus)
    dispatcher = await started(bus=bus, engine=engine, config=_playback_config(True, max_pending=1))

    await dispatcher.dispatch({"speech": "第一句", "emotion": {}})
    await dispatcher.dispatch({"speech": "第二句", "emotion": {}})
    await _until(lambda: len(captured) == 2)

    assert len(engine.calls) == 1  # 第一句还在播，第二句只是先排队
    assert [text for text, _ in engine.calls] == ["第一句"]
    await _until(lambda: [text for text, _ in engine.calls] == ["第一句", "第二句"])


async def test_max_pending_pauses_release_when_queue_is_full(started) -> None:
    """队满即停：未播积压已到上限时，下一句的业务事件等积压消化后才发出。"""
    bus, engine = EventBus(), _Engine(delay_s=1.2)
    dispatcher = await started(bus=bus, engine=engine, config=_playback_config(True, max_pending=1))

    await dispatcher.dispatch({"speech": "第一句", "emotion": {}})
    await _until(lambda: len(engine.calls) == 1)  # 等 worker 取走第一句开始播
    await dispatcher.dispatch({"speech": "第二句", "emotion": {}})
    await dispatcher.dispatch({"speech": "第三句", "emotion": {}})
    # dispatch 返回即已入队：三句里第一句在播、第二三句未播（欠两句 = 默认上限的稳定态）
    assert dispatcher.utterance_queue.size == 2
    assert len(engine.calls) == 1  # 第一句仍在播（延迟足够长，观察到的是稳定状态）

    fourth = asyncio.create_task(dispatcher.dispatch({"speech": "第四句", "emotion": {}}))
    await asyncio.sleep(0.15)
    assert not fourth.done()  # 队满：第四句被闸住，未播积压降不到上限内不放行
    await _until(lambda: fourth.done())  # 第一句播完、积压降到上限内后放行
    await fourth
    await _until(lambda: len(engine.calls) == 4, timeout=8.0)  # 播放仍串行，积压依次播完
    assert [text for text, _ in engine.calls] == ["第一句", "第二句", "第三句", "第四句"]


async def test_wait_playback_fails_open_on_timeout(started) -> None:
    """等播超时放行，不丢话也不无限阻塞决策循环。"""
    dispatcher = await started(
        engine=_Engine(delay_s=1.0), config=_playback_config(True, timeout_ms=150, max_pending=0)
    )
    await dispatcher.dispatch({"speech": "第一句", "emotion": {}})
    # 超时放行：上限取等待超时的数倍、仍低于首句完整播放时长（1s）——
    # 若等播闸死住不放行，这里会等满首句播放才返回并撞上上限
    t0 = time.monotonic()
    result = await asyncio.wait_for(dispatcher.dispatch({"speech": "第二句", "emotion": {}}), timeout=0.8)
    assert result[0] == "第二句"
    # 下界验证"确实等到了等待超时才放行"：它只在提前放行时被违反，机器慢只会让耗时更长，不受负载影响
    assert time.monotonic() - t0 >= 0.1


# 后台扇出持有与停止汇合


async def test_stop_drains_inflight_fanout() -> None:
    """dispatch 后立即 stop：在飞扇出任务被汇合，不留 pending 任务。"""
    subtitle = MagicMock()
    subtitle.show = AsyncMock()
    dispatcher = SpeechDispatcher(
        event_bus=EventBus(), subtitle_service=subtitle, tts_engine=_Engine(), speech_config=_TTS_ON
    )
    await dispatcher.start()
    await dispatcher.dispatch({"speech": "你好", "emotion": {"name": "happy", "intensity": 0.8}}, round_id="rnd")
    await dispatcher.stop()

    assert all(t.done() for t in dispatcher._bg_tasks)
    await asyncio.sleep(0)  # 让 done 回调的 discard 执行
    assert dispatcher._bg_tasks == set()


@pytest.mark.parametrize("speak_seconds", [1.0, 60.0], ids=["slow", "hanging"])
async def test_dispatch_returns_immediately_and_stop_is_bounded(speak_seconds: float) -> None:
    """慢或挂死的 TTS 不阻塞 dispatch；stop 在汇合窗口内返回（挂死由队列取消机制截断）。"""
    speak_started = asyncio.Event()

    async def _slow_speak(text, utterance_id=None, emotion=None, emotion_intensity=None):
        speak_started.set()
        await asyncio.sleep(speak_seconds)

    engine = MagicMock()
    engine.handle_speech = AsyncMock(side_effect=_slow_speak)
    dispatcher = SpeechDispatcher(
        event_bus=None, subtitle_service=None, tts_engine=engine, speech_config={"enabled": True}
    )
    await dispatcher.start()

    # dispatch 只入队不等合成：上限取慢速分支耗时（1s）的一半——
    # 若误等 TTS 完成，慢分支（1s）与挂死分支（60s）都会在此撞上上限
    result = await asyncio.wait_for(
        dispatcher.dispatch({"speech": "x", "emotion": {"name": "happy", "intensity": 0.8}}), timeout=0.5
    )
    assert result[0] == "x"
    await asyncio.wait_for(speak_started.wait(), timeout=1.0)

    # stop 在汇合窗口内返回，挂死的 TTS 由队列取消机制截断；带宽裕上限只防"永远不返回"
    await asyncio.wait_for(dispatcher.stop(), timeout=5.0)
    assert dispatcher.utterance_queue is None


# 决策轮接线


async def test_speech_event_precedes_round_end_events() -> None:
    """streamer.speech 同步发出，先于本轮 planner.decision 与 idle 状态（控制台时间线依赖该顺序）。"""
    bus = EventBus()
    planner = MagicMock()
    planner.plan = AsyncMock(
        return_value=RoundOutcome(
            replied=True,
            target="m1",
            reply_to="m1",
            topic_summary="闲聊",
            reply_guidance="热情一点",
            reply_duration_ms=12,
            raw_content="RAW",
            llm_request_id="req_1",
            reply_payload={"speech": "你好呀", "emotion": {"name": "happy", "intensity": 0.5}, "actions": []},
        )
    )
    executor = DecisionRoundExecutor(
        planner=planner,
        speech=SpeechDispatcher(event_bus=bus, subtitle_service=None, tts_engine=None, speech_config=None),
        event_bus=bus,
        room_state=MagicMock(),
        proactive_trigger=MagicMock(),
        stats=StreamerStats(),
        thinking_sink=None,
        thinking_enabled=False,
        window_opener=AsyncMock(return_value=WindowMaterials(history=[], game_batch=GameEventBatch())),
        rundown_text_provider=MagicMock(return_value=None),
    )
    order: list[str] = []

    def _record(label: str):
        async def _capture(event_name: str, payload: Any, source: Optional[str] = None) -> None:
            order.append(label)

        return _capture

    bus.on(CoreEvents.STREAMER_STAGE, _record("stage"), model_class=StreamerStagePayload)
    bus.on(CoreEvents.STREAMER_SPEECH, _record("speech"), model_class=StreamerSpeechPayload)
    bus.on(CoreEvents.PLANNER_DECISION, _record("decision"), model_class=PlannerDecisionPayload)

    batch = [MagicMock(message_id="m1", content="主播好", user=MagicMock(id="u1", name="观众"))]
    assert (await executor.execute(batch, forced=False, trigger_cause=TriggerCause(kind=TriggerKind.BATCH_FULL)))[
        "speech"
    ] == "你好呀"
    await _until(lambda: len(order) >= 4)
    assert order == ["stage", "speech", "decision", "stage"]


# 登记（只读穿透，合并时进存量记录）：Agent 侧接线断言读取发言管线槽位
# （agent.speech 及其内部依赖句柄）；发言管线尚无公开只读观察者。


async def test_agent_decision_round_completes_with_tts_disabled() -> None:
    reply = {"speech": "OK", "emotion": {"name": "happy", "intensity": 0.5}, "actions": [], "metadata": {}}
    planner = MagicMock()
    planner.plan = AsyncMock(
        return_value=RoundOutcome(
            replied=True,
            target="u1",
            topic_summary="t",
            reply_guidance="r",
            reply_payload=reply,
        )
    )
    replier = MagicMock()
    replier.generate = AsyncMock(return_value=reply)
    provider = ReplyToolProvider(replier=replier, history_provider=None)
    agent = make_streamer_agent(
        tool_registry=ToolRegistry(),
        speech_config={"enabled": False},
        planner=planner,
        reply_provider=provider,
    )

    result = await agent.debug_test_decision(batch=[{"nickname": "观众", "text": "你好"}])
    assert result["speech"] == "OK"
    assert agent.get_statistics()["total_replies"] == 1
    assert agent.speech.utterance_queue is None


async def test_agent_wires_speech_dependencies_into_dispatcher() -> None:
    bus, engine, subtitle = EventBus(), _Engine(), MagicMock()
    agent = make_streamer_agent(event_bus=bus, tts_engine=engine, subtitle_service=subtitle, speech_config=_TTS_ON)
    await agent._on_start()
    try:
        speech = agent.speech
        assert (speech._event_bus, speech._tts_engine, speech._subtitle_service) == (bus, engine, subtitle)
        assert speech.tts_enabled is True and speech.utterance_queue is not None
    finally:
        await agent._on_stop()


# ---------------- 嘴的反应通道 ----------------


async def test_reaction_is_dropped_before_any_record_when_the_mouth_stays_busy(started) -> None:
    """前一句迟迟播不完：反应等到上限就整句作废，业务事件不发（记录里不留"说了却没出声"的话）。"""
    bus, engine = EventBus(), _Engine(delay_s=0.5)
    captured = _capture_speech(bus)
    dispatcher = await started(bus=bus, engine=engine, config=_TTS_ON)
    await dispatcher.dispatch({"speech": "一句很长的话", "emotion": {"name": "happy", "intensity": 0.5}})
    await _until(lambda: len(engine.calls) == 1)

    result = await dispatcher.dispatch_reaction(
        "哇！什么东西？！", emotion="scared", emotion_intensity=0.7, wait_ms=100
    )

    assert result is None
    assert [payload.text for _, payload in captured] == ["一句很长的话"]


async def test_reaction_speaks_once_the_mouth_is_free(started) -> None:
    """前一句播完就出声：业务事件、TTS 共用同一 utterance_id，带上情绪。"""
    bus, engine = EventBus(), _Engine(delay_s=0.05)
    captured = _capture_speech(bus)
    dispatcher = await started(bus=bus, engine=engine, config=_TTS_ON)
    await dispatcher.dispatch({"speech": "前一句", "emotion": {"name": "happy", "intensity": 0.5}})
    await _until(lambda: len(engine.calls) == 1)

    utterance_id = await dispatcher.dispatch_reaction(
        "疼疼疼！", emotion="scared", emotion_intensity=0.7, wait_ms=2000, gap_ms=10, round_id="mouth_1"
    )

    assert utterance_id is not None
    await _until(lambda: len(engine.calls) == 2)
    assert engine.calls[-1] == ("疼疼疼！", utterance_id)
    payload = captured[-1][1]
    assert (payload.text, payload.emotion, payload.round_id) == ("疼疼疼！", "scared", "mouth_1")


def _spy_emit_busy(dispatcher: SpeechDispatcher) -> dict:
    """记下每句业务事件发出那一刻嘴是不是还占着（排在别人后面出声的台词，发出时嘴是忙的）。"""
    busy_at_emit: dict = {}
    original = dispatcher._emit_streamer_speech

    async def _spy(utterance_id: str, text: str, *args: Any, **kwargs: Any) -> None:
        busy_at_emit[text] = dispatcher.utterance_queue.busy
        await original(utterance_id, text, *args, **kwargs)

    dispatcher._emit_streamer_speech = _spy
    return busy_at_emit


async def test_reaction_gives_up_when_a_planner_line_takes_the_gap(started) -> None:
    """前一句播完时 Planner 的下一句先占了空档：嘴空完再看一眼，剩下的时间等不到就作废，不排到那句后面。"""
    engine = _Engine(delay_s=0.3)
    dispatcher = await started(engine=engine, config={**_TTS_ON, "max_pending": 0})
    await dispatcher.dispatch({"speech": "第一句", "emotion": {}})
    await _until(lambda: len(engine.calls) == 1)
    planner = asyncio.create_task(dispatcher.dispatch({"speech": "第二句", "emotion": {}}))

    result = await dispatcher.dispatch_reaction(
        "疼疼疼！", emotion="scared", emotion_intensity=0.7, wait_ms=500, gap_ms=100
    )
    await planner

    assert result is None
    await _until(lambda: len(engine.calls) == 2)
    await asyncio.sleep(0.4)
    assert [text for text, _ in engine.calls] == ["第一句", "第二句"]


async def test_reaction_that_lost_the_gap_waits_for_a_free_mouth_instead_of_queueing_behind(started) -> None:
    """空档被 Planner 那句占了但时间还够：等那句播完再出声，发出那一刻嘴是空的。"""
    engine = _Engine(delay_s=0.3)
    dispatcher = await started(engine=engine, config={**_TTS_ON, "max_pending": 0})
    busy_at_emit = _spy_emit_busy(dispatcher)
    await dispatcher.dispatch({"speech": "第一句", "emotion": {}})
    await _until(lambda: len(engine.calls) == 1)
    planner = asyncio.create_task(dispatcher.dispatch({"speech": "第二句", "emotion": {}}))

    result = await dispatcher.dispatch_reaction(
        "疼疼疼！", emotion="scared", emotion_intensity=0.7, wait_ms=2000, gap_ms=100
    )
    await planner

    assert result is not None
    assert busy_at_emit == {"第一句": False, "第二句": False, "疼疼疼！": False}
    await _until(lambda: len(engine.calls) == 3)
    assert [text for text, _ in engine.calls] == ["第一句", "第二句", "疼疼疼！"]


async def test_planner_line_waits_while_a_reaction_holds_the_gap(started) -> None:
    """嘴已占下空档、还在发出它那句时，Planner 的下一句不能抢先：等嘴那句排进去播完再说。"""
    engine = _Engine(delay_s=0.2)
    dispatcher = await started(engine=engine, config=_TTS_ON)
    original = dispatcher._emit_streamer_speech

    async def _slow_emit(utterance_id: str, text: str, *args: Any, **kwargs: Any) -> None:
        if text == "疼疼疼！":
            # 拉长"占下空档到入队"之间的窗口，让 Planner 那句恰好在这时到
            await asyncio.sleep(0.2)
        await original(utterance_id, text, *args, **kwargs)

    dispatcher._emit_streamer_speech = _slow_emit
    reaction = asyncio.create_task(
        dispatcher.dispatch_reaction("疼疼疼！", emotion="scared", emotion_intensity=0.7, wait_ms=1000)
    )
    await asyncio.sleep(0.05)
    await dispatcher.dispatch({"speech": "接着说", "emotion": {}})

    assert await reaction is not None
    await _until(lambda: len(engine.calls) == 2)
    assert [text for text, _ in engine.calls] == ["疼疼疼！", "接着说"]


@pytest.mark.parametrize("tts_on", [True, False])
async def test_reaction_reports_the_moment_it_starts_playing(started, tts_on: bool) -> None:
    """开始播的回调：TTS 开着时在这句交给 TTS 的那一刻（前一句已播完），关着时在发出的那一刻。"""
    engine = _Engine(delay_s=0.2)
    dispatcher = await started(engine=engine, config=_TTS_ON if tts_on else {"enabled": False})
    await dispatcher.dispatch({"speech": "前一句", "emotion": {}})
    if tts_on:
        await _until(lambda: len(engine.calls) == 1)
    marks: list[int] = []

    await dispatcher.dispatch_reaction(
        "疼疼疼！",
        emotion="scared",
        emotion_intensity=0.7,
        wait_ms=2000,
        on_started=lambda: marks.append(len(engine.calls)),
    )

    if tts_on:
        await _until(lambda: len(engine.calls) == 2)
        assert marks == [1]
    else:
        assert marks == [0]


@pytest.mark.parametrize("tts_on", [True, False])
async def test_reaction_follow_ups_play_as_one_segment_with_their_own_emotions(started, tts_on: bool) -> None:
    """拆成几句的反应：TTS 开着时逐句发事件、排在同一段落里，后面几句标"等播放再切表情"；
    关着时没有播放时刻可对齐，合成一句发出，情绪取第一句。"""
    bus, engine = EventBus(), _Engine()
    captured = _capture_speech(bus)
    dispatcher = await started(bus=bus, engine=engine, config=_TTS_ON if tts_on else {"enabled": False})

    utterance_id = await dispatcher.dispatch_reaction(
        "哇！什么东西？！",
        emotion="scared",
        emotion_intensity=0.7,
        wait_ms=2000,
        follow_ups=[("……原来是只鸡。", "speechless"), ("  ", "happy")],
    )
    await bus.wait_until_drained()

    speeches = [(payload.text, payload.emotion, payload.emotion_at_playback) for _, payload in captured]
    if tts_on:
        # 出口规范化把书面省略号换成逗号再清掉句首逗号：出声与字幕统一无书面标点
        assert speeches == [("哇！什么东西？！", "scared", False), ("原来是只鸡。", "speechless", True)]
        await _until(lambda: len(engine.calls) == 2)
        assert [text for text, _ in engine.calls] == ["哇！什么东西？！", "原来是只鸡。"]
        assert engine.calls[0][1] == utterance_id
    else:
        assert speeches == [("哇！什么东西？！原来是只鸡。", "scared", False)]


async def test_talk_and_viewer_reply_enqueue_whole_paragraph(started) -> None:
    """杂谈档与观众回复目标都不再按句拆分：整段台词一次入队交给 TTS。"""
    bus, engine = EventBus(), _Engine()
    dispatcher = await started(bus=bus, engine=engine, config=_TTS_ON)

    talk_text = "四亿年前我是萨卡班甲鱼混橙子。靠维C抗氧化活到了今天！后来苹果压过橙子我才变成AI。"
    talk_info = await dispatcher.dispatch(
        {"speech": talk_text, "emotion": {"name": "happy", "intensity": 0.6}, "speech_mode": "talk"},
        round_id="rnd_talk",
    )
    assert talk_info is not None
    await _until(lambda: len(engine.calls) == 1)
    assert engine.calls == [(talk_text, talk_info[2])]

    viewer_text = "阿杰问怎么突然去挖红石？家里自动门还差两把红石火把呢。挖完这几块咱们就回地面！"
    viewer_info = await dispatcher.dispatch(
        {"speech": viewer_text, "emotion": {"name": "happy", "intensity": 0.6}},
        target_user_id="u_ajie",
        reply_to_message_id="m_ajie_1",
        reply_quote=ReplyQuote(user_name="阿杰", text="怎么突然去挖红石啦？"),
        round_id="rnd_viewer",
        priority=1,
    )
    assert viewer_info is not None
    await _until(lambda: len(engine.calls) == 2)
    assert engine.calls[1] == (viewer_text, viewer_info[2])
    assert dispatcher.utterance_queue.get_stats()["enqueued"] == 2


# ---------------- 四档优先级、两级打断与游戏实况来源 ----------------


def _capture_dropped(bus: EventBus) -> list[UtteranceDroppedPayload]:
    captured: list[UtteranceDroppedPayload] = []

    async def _capture(event_name: str, payload: UtteranceDroppedPayload, source: str) -> None:
        captured.append(payload)

    bus.on(CoreEvents.TTS_UTTERANCE_DROPPED, _capture, model_class=UtteranceDroppedPayload)
    return captured


def test_speech_dispatcher_reexports_four_priority_constants() -> None:
    """speech_dispatcher 再导出的四档优先级常量与 utterance_queue 完全一致。"""
    assert (
        SPEECH_PRIORITY_NORMAL,
        SPEECH_PRIORITY_HIGHLIGHT,
        SPEECH_PRIORITY_AUDIENCE,
        SPEECH_PRIORITY_EMERGENCY,
    ) == (
        QUEUE_PRIORITY_NORMAL,
        QUEUE_PRIORITY_HIGHLIGHT,
        QUEUE_PRIORITY_AUDIENCE,
        QUEUE_PRIORITY_EMERGENCY,
    )


async def test_dispatch_level1_preempts_queued_low_priority_independent_lines(started) -> None:
    """dispatch 传入高优先级（>0）触发一级打断：清掉排队中的低优独立句子，不掐断正在播放的那一句。"""
    bus = EventBus()
    dropped = _capture_dropped(bus)
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    spoken: list[str] = []

    class _GateEngine:
        async def handle_speech(
            self,
            text: str,
            utterance_id: Optional[str] = None,
            emotion: Optional[str] = None,
            emotion_intensity: Optional[float] = None,
        ) -> None:
            spoken.append(text)
            if text == "正在念的解说":
                first_started.set()
                await release_first.wait()

    dispatcher = await started(
        bus=bus,
        engine=_GateEngine(),
        config={**_TTS_ON, "max_queue": 5, "max_pending": 2},
    )
    await dispatcher.dispatch({"speech": "正在念的解说", "emotion": {}}, priority=SPEECH_PRIORITY_NORMAL)
    await asyncio.wait_for(first_started.wait(), timeout=2.0)
    queued_mono = await dispatcher.dispatch(
        {"speech": "排队中的冷场独白", "emotion": {}}, priority=SPEECH_PRIORITY_NORMAL
    )
    assert queued_mono is not None

    # 观众回复（P2）到来：清掉排队中的 P0 独白，正在念的解说播完后立即接观众回复
    await dispatcher.dispatch(
        {"speech": "谢谢大家的弹幕！", "emotion": {}},
        target_user_id="viewer_1",
        priority=SPEECH_PRIORITY_AUDIENCE,
    )
    release_first.set()
    assert await dispatcher.wait_idle(timeout_ms=2000) is True
    await bus.wait_until_drained()

    assert spoken == ["正在念的解说", "谢谢大家的弹幕！"]
    assert [(d.utterance_id, d.reason) for d in dropped] == [(queued_mono[2], "priority_preempted")]


async def test_dispatch_reaction_hard_interrupt_cuts_p0_only_when_allowed(started) -> None:
    """dispatch_reaction 开启 allow_hard_interrupt=True 且达到极急优先级时掐断在播 P0；默认 False 不硬掐。"""
    bus = EventBus()
    dropped = _capture_dropped(bus)
    p0_started = asyncio.Event()
    p0_cancelled = asyncio.Event()
    emergency_played = asyncio.Event()
    spoken: list[str] = []

    class _CancelAwareEngine:
        async def handle_speech(
            self,
            text: str,
            utterance_id: Optional[str] = None,
            emotion: Optional[str] = None,
            emotion_intensity: Optional[float] = None,
        ) -> None:
            spoken.append(text)
            if text == "常规慢悠悠解说":
                p0_started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    p0_cancelled.set()
                    raise
            if text == "哇掉进岩浆了！":
                emergency_played.set()

    dispatcher = await started(bus=bus, engine=_CancelAwareEngine(), config={**_TTS_ON, "max_pending": 0})
    p0_res = await dispatcher.dispatch({"speech": "常规慢悠悠解说", "emotion": {}}, priority=SPEECH_PRIORITY_NORMAL)
    assert p0_res is not None
    await asyncio.wait_for(p0_started.wait(), timeout=2.0)

    # 默认 allow_hard_interrupt=False：即使传了极急优先级也不硬打断在播 P0，等满 wait_ms 作废
    blocked = await dispatcher.dispatch_reaction(
        "普通即时反应",
        emotion="surprised",
        emotion_intensity=0.7,
        wait_ms=40,
        priority=SPEECH_PRIORITY_EMERGENCY,
    )
    assert blocked is None
    assert not p0_cancelled.is_set()

    # 显式开启 allow_hard_interrupt=True：立刻掐断在播 P0，紧急台词立即出声
    em_uid = await dispatcher.dispatch_reaction(
        "哇掉进岩浆了！",
        emotion="scared",
        emotion_intensity=0.9,
        wait_ms=1000,
        priority=SPEECH_PRIORITY_EMERGENCY,
        allow_hard_interrupt=True,
    )
    assert em_uid is not None
    await asyncio.wait_for(p0_cancelled.wait(), timeout=2.0)
    await asyncio.wait_for(emergency_played.wait(), timeout=2.0)
    assert await dispatcher.wait_idle(timeout_ms=2000) is True
    await bus.wait_until_drained()

    assert spoken == ["常规慢悠悠解说", "哇掉进岩浆了！"]
    assert [(d.utterance_id, d.reason) for d in dropped] == [(p0_res[2], "hard_interrupted")]


async def test_dispatch_reaction_hard_interrupt_skips_gap_ms_and_plays_immediately(started) -> None:
    """带非零 gap_ms（如生产默认 1500ms）触发 P3 二级硬打断时跳过句间留白，立即接播不空等。"""
    bus = EventBus()
    dropped = _capture_dropped(bus)
    p0_started = asyncio.Event()
    p0_cancelled = asyncio.Event()
    emergency_played = asyncio.Event()
    spoken: list[str] = []

    class _CancelAwareEngine:
        async def handle_speech(
            self,
            text: str,
            utterance_id: Optional[str] = None,
            emotion: Optional[str] = None,
            emotion_intensity: Optional[float] = None,
        ) -> None:
            spoken.append(text)
            if text == "常规漫长独白":
                p0_started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    p0_cancelled.set()
                    raise
            if text == "惨了掉岩浆了！":
                emergency_played.set()

    dispatcher = await started(bus=bus, engine=_CancelAwareEngine(), config={**_TTS_ON, "max_pending": 0})
    p0_res = await dispatcher.dispatch({"speech": "常规漫长独白", "emotion": {}}, priority=SPEECH_PRIORITY_NORMAL)
    assert p0_res is not None
    await asyncio.wait_for(p0_started.wait(), timeout=2.0)

    # gap_ms 远大于 wait_ms 与外层 timeout：若未跳过 gap_ms，会直接白睡 1500ms 导致超时失败
    em_uid = await asyncio.wait_for(
        dispatcher.dispatch_reaction(
            "惨了掉岩浆了！",
            emotion="scared",
            emotion_intensity=0.95,
            wait_ms=500,
            gap_ms=1500,
            priority=SPEECH_PRIORITY_EMERGENCY,
            allow_hard_interrupt=True,
        ),
        timeout=0.5,
    )
    assert em_uid is not None
    await asyncio.wait_for(p0_cancelled.wait(), timeout=1.0)
    await asyncio.wait_for(emergency_played.wait(), timeout=1.0)
    assert await dispatcher.wait_idle(timeout_ms=1000) is True
    await bus.wait_until_drained()

    assert spoken == ["常规漫长独白", "惨了掉岩浆了！"]
    assert [(d.utterance_id, d.reason) for d in dropped] == [(p0_res[2], "hard_interrupted")]


async def test_dispatch_hard_interrupt_respects_p2_and_preempts_lower_pending(started) -> None:
    """dispatch 开启 allow_hard_interrupt=True 面对在播 P2 观众回复时绝不硬掐，只做一级打断清低优待播。"""
    bus = EventBus()
    dropped = _capture_dropped(bus)
    p2_started = asyncio.Event()
    release_p2 = asyncio.Event()
    p2_cancelled = False
    spoken: list[str] = []

    class _GateEngine:
        async def handle_speech(
            self,
            text: str,
            utterance_id: Optional[str] = None,
            emotion: Optional[str] = None,
            emotion_intensity: Optional[float] = None,
        ) -> None:
            nonlocal p2_cancelled
            spoken.append(text)
            if text == "感谢老哥上舰！":
                p2_started.set()
                try:
                    await release_p2.wait()
                except asyncio.CancelledError:
                    p2_cancelled = True
                    raise

    dispatcher = await started(
        bus=bus,
        engine=_GateEngine(),
        config={**_TTS_ON, "max_queue": 5, "max_pending": 2},
    )
    await dispatcher.dispatch(
        {"speech": "感谢老哥上舰！", "emotion": {}},
        target_user_id="captain_1",
        priority=SPEECH_PRIORITY_AUDIENCE,
    )
    await asyncio.wait_for(p2_started.wait(), timeout=2.0)
    queued_p0 = await dispatcher.dispatch({"speech": "排队解说", "emotion": {}}, priority=SPEECH_PRIORITY_NORMAL)
    assert queued_p0 is not None

    # 极急发言带 allow_hard_interrupt=True：在播是 P2 拒绝硬掐，但仍通过一级打断清掉排队中的 P0 解说
    await dispatcher.dispatch(
        {"speech": "紧急停一下！", "emotion": {}},
        priority=SPEECH_PRIORITY_EMERGENCY,
        allow_hard_interrupt=True,
    )
    assert p2_cancelled is False
    release_p2.set()
    assert await dispatcher.wait_idle(timeout_ms=2000) is True
    await bus.wait_until_drained()

    assert spoken == ["感谢老哥上舰！", "紧急停一下！"]
    assert [(d.utterance_id, d.reason) for d in dropped] == [(queued_p0[2], "priority_preempted")]


async def test_dispatch_supports_game_commentary_source_and_explicit_priority(started) -> None:
    """dispatch 支持显式传入 source='game_commentary' 与 priority，准确通知带来源回调并正常入队播报。"""
    bus = EventBus()
    engine = _Engine()
    dispatcher = await started(bus=bus, engine=engine, config=_TTS_ON)
    spoken_sources: list[tuple[str, str]] = []
    dispatcher.add_spoken_listener(lambda text, _ts, source: spoken_sources.append((text, source)))

    result = await dispatcher.dispatch(
        {"speech": "前面好像有钻石矿！", "emotion": {"name": "happy", "intensity": 0.8}},
        priority=SPEECH_PRIORITY_HIGHLIGHT,
        source="game_commentary",
    )
    assert result is not None
    assert await dispatcher.wait_idle(timeout_ms=2000) is True
    await bus.wait_until_drained()

    assert spoken_sources == [("前面好像有钻石矿！", "game_commentary")]
    assert engine.calls == [("前面好像有钻石矿！", result[2])]


async def test_dispatch_carries_priority_and_source_to_speech_payload(started) -> None:
    """dispatch / dispatch_reaction 把优先级与来源标识透传进 streamer.speech payload。"""
    bus = EventBus()
    captured = _capture_speech(bus)
    dispatcher = await started(bus=bus)

    # 游戏解说路径：显式 priority + source
    await dispatcher.dispatch(
        {"speech": "这波团战打得好", "emotion": {"name": "excited", "intensity": 0.9}},
        priority=SPEECH_PRIORITY_HIGHLIGHT,
        source="game_commentary",
    )
    await _until(lambda: len(captured) >= 1)
    assert (captured[0][1].priority, captured[0][1].source) == (SPEECH_PRIORITY_HIGHLIGHT, "game_commentary")

    # 主播常规路径：默认值
    await dispatcher.dispatch({"speech": "大家好", "emotion": {"name": "neutral", "intensity": 0.5}})
    await _until(lambda: len(captured) >= 2)
    assert (captured[1][1].priority, captured[1][1].source) == (SPEECH_PRIORITY_NORMAL, "planner")

    # 嘴的突发反应：source 固定 mouth，priority 取调用值
    await dispatcher.dispatch_reaction(
        "哇！",
        emotion="surprised",
        emotion_intensity=0.9,
        wait_ms=10,
        priority=SPEECH_PRIORITY_EMERGENCY,
    )
    await _until(lambda: len(captured) >= 3)
    assert (captured[2][1].priority, captured[2][1].source) == (SPEECH_PRIORITY_EMERGENCY, "mouth")


# ---------------- 超预算长台词拆段（客户端侧拆成多次合成请求） ----------------


def _split_config(max_units: int) -> dict:
    return {**_TTS_ON, "max_queue": 5, "max_units_per_request": max_units}


def _spy_enqueue(dispatcher: SpeechDispatcher) -> list[tuple[str, str, dict]]:
    """记录播放队列入队的全部调用（编号、文本与关键字参数），核对拆段的入队形态。"""
    calls: list[tuple[str, str, dict]] = []
    original = dispatcher.utterance_queue.enqueue

    async def _record(utterance_id: str, text: str, **kwargs: Any) -> bool:
        calls.append((utterance_id, text, kwargs))
        return await original(utterance_id, text, **kwargs)

    dispatcher.utterance_queue.enqueue = _record
    return calls


async def test_speech_within_budget_enqueues_once_without_segment(started) -> None:
    """预算内台词维持单请求行为：同一 utterance_id、一次入队、无 segment 参数。"""
    bus, engine = EventBus(), _Engine()
    dispatcher = await started(bus=bus, engine=engine, config=_split_config(10))
    enqueues = _spy_enqueue(dispatcher)

    text = "今天我们去挖矿吧！"  # 8 个发声单位，预算内
    result = await dispatcher.dispatch({"speech": text, "emotion": {"name": "happy", "intensity": 0.6}})
    await _until(lambda: len(engine.calls) == 1)

    uid = result[2]
    assert engine.calls == [(text, uid)]
    assert enqueues == [(uid, text, {"priority": 0, "emotion": "happy", "emotion_intensity": 0.6, "source": "planner"})]


async def test_long_speech_splits_into_budgeted_requests(started) -> None:
    """超预算台词拆成多次合成请求：首段用原编号、后续段 _pN 派生，全部同段落号；业务事件仍整段一次全文。"""
    bus, engine = EventBus(), _Engine()
    captured = _capture_speech(bus)
    dispatcher = await started(bus=bus, engine=engine, config=_split_config(8))
    enqueues = _spy_enqueue(dispatcher)

    text = "今天我们去挖矿吧！山那边有钻石。回来记得带火把。"  # 8+6+7 个发声单位，预算 8
    result = await dispatcher.dispatch({"speech": text, "emotion": {"name": "happy", "intensity": 0.6}})
    await _until(lambda: len(engine.calls) == 3)
    await bus.wait_until_drained()

    uid = result[2]
    segments = ["今天我们去挖矿吧！", "山那边有钻石。", "回来记得带火把。"]
    assert [tid for _, tid in engine.calls] == [uid, f"{uid}_p2", f"{uid}_p3"]
    assert [t for t, _ in engine.calls] == segments
    assert "".join(t for t, _ in engine.calls) == text
    # 三次入队全部带同一段落号与相同情绪/优先级/来源
    assert [eid for eid, _, _ in enqueues] == [uid, f"{uid}_p2", f"{uid}_p3"]
    assert all(kwargs["segment"] == uid for _, _, kwargs in enqueues)
    assert all(kwargs["emotion"] == "happy" for _, _, kwargs in enqueues)
    # 业务事件面不变：streamer.speech 仍整段发一次（含全文）
    assert [p.text for _, p in captured] == [text]


async def test_default_budget_applies_without_explicit_config(started) -> None:
    """未显式配置时默认预算生效（100）：超过默认预算的长台词照常拆段。"""
    bus, engine = EventBus(), _Engine()
    dispatcher = await started(bus=bus, engine=engine, config=_TTS_ON)
    enqueues = _spy_enqueue(dispatcher)

    text = "好" * 50 + "。" + "好" * 60  # 110 个发声单位 > 默认预算 100
    result = await dispatcher.dispatch({"speech": text, "emotion": {}})
    await _until(lambda: len(engine.calls) == 2)

    uid = result[2]
    assert [t for t, _ in engine.calls] == ["好" * 50 + "。", "好" * 60]
    assert [eid for eid, _, _ in enqueues] == [uid, f"{uid}_p2"]
    assert all(kwargs["segment"] == uid for _, _, kwargs in enqueues)


async def test_zero_budget_disables_splitting(started) -> None:
    """预算 0 = 不拆分：超长台词也整段一次入队，无 segment 参数。"""
    bus, engine = EventBus(), _Engine()
    dispatcher = await started(bus=bus, engine=engine, config=_split_config(0))
    enqueues = _spy_enqueue(dispatcher)

    text = "今天我们去挖矿吧！山那边有钻石。回来记得带火把。"
    result = await dispatcher.dispatch({"speech": text, "emotion": {}})
    await _until(lambda: len(engine.calls) == 1)

    uid = result[2]
    assert engine.calls == [(text, uid)]
    assert enqueues == [
        (uid, text, {"priority": 0, "emotion": "neutral", "emotion_intensity": 0.5, "source": "planner"})
    ]
