"""动态主从：游戏主控期的解说、语音打断与推促。

覆盖实况解说直通 Replier 与防抖/同轮去重、字数预算兜底、四档语音优先级、
mouth 触发、弹幕静默窗、冷场与流程单超期推促、观众来源建议透传。
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agents.streamer.config import StreamerMouthConfig
from src.agents.streamer.decision_executor import DecisionRoundExecutor
from src.agents.streamer.game_timeline import GameTimeline
from src.agents.streamer.mouth import HIGH_RISK_ATTACKED_KEY, Mouth, Trigger
from src.agents.streamer.planner import Planner, PlannerConfig, PlannerEnv, RoundOutcome
from src.agents.streamer.replier import TARGET_EXTRA_CHARS, Replier
from src.agents.streamer.room_state import RoomState
from src.agents.streamer.scene_card import GoalLine
from src.agents.streamer.session_scope import SessionScope, WindowMaterials
from src.agents.streamer.speech_dispatcher import (
    SPEECH_PRIORITY_AUDIENCE,
    SPEECH_PRIORITY_EMERGENCY,
    SPEECH_PRIORITY_HIGHLIGHT,
    SPEECH_PRIORITY_NORMAL,
    SpeechDispatcher,
)
from src.agents.streamer.stats import StreamerStats
from src.agents.streamer.timeline import GameEventBatch
from src.agents.streamer.tools.reply_tool import build_reply_tool_spec
from src.agents.streamer.trigger_cause import TriggerCause, TriggerKind
from src.modules.agents.control import build_agent_control_provider
from src.modules.agents.lead import (
    CommentaryRequest,
    LeadCoordinator,
    LeadHandoverContext,
)
from src.modules.agents.manager import AgentManager
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.body import BodyEventPayload
from src.modules.events.payloads.game_chat import GameChatPayload
from src.modules.events.payloads.live import LiveEndedPayload, LiveStartedPayload
from src.modules.events.payloads.room import RoomMessagePayload, RoomMessageUser
from src.modules.events.payloads.speech import StreamerSpeechPayload
from src.modules.events.payloads.tasks import TaskChangedPayload
from src.modules.events.payloads.utterance import UtteranceDroppedPayload, mark_failure_reported
from src.modules.llm.payload import Response, ToolCall
from src.modules.storage.models.game_players import GamePlayer
from src.modules.storage.models.rundown import GAME_OPENING_TALK_RUNDOWN, Rundown, RundownSegment
from src.modules.tools.models import ToolExecutionResult, ToolInvocation, ToolSpec
from src.modules.tools.provider import make_provider_from_specs
from src.modules.tools.registry import ToolRegistry
from tests.agents.streamer.helpers import (
    FakeAutonomousGameAgent,
    FakeClock,
    FakeGameToolProvider,
    FakeRoundExecutor,
    FakeRundownRepo,
    make_streamer_agent,
)
from tests.modules.llm.fakes import FakeLLMManager


async def test_game_lead_idle_fallback_and_viewer_rounds_filter_tools_and_skip_auto_glance(prompts: Any) -> None:
    """轻从模式工具隔离：观众轮隐藏委派与游戏公屏发送、保留建议与只读查询且不自动预抓速览；冷场兜底轮零游戏控制权。"""
    clock = FakeClock()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    lead_coord = LeadCoordinator(manager, clock=clock)
    await lead_coord.request_game_lead(LeadHandoverContext(segment_id="main_play"), target="adventure", reason="test")
    assert lead_coord.is_game_lead is True

    registry = ToolRegistry()
    game_provider = FakeGameToolProvider(game_name="adventure")
    registry.register_provider(game_provider)
    registry.register_provider(build_agent_control_provider(manager, lead_coordinator=lead_coord, clock=clock))

    async def _noop(inv: ToolInvocation) -> ToolExecutionResult:
        return ToolExecutionResult(tool_name=inv.tool_name, success=True, structured_content={})

    registry.register_provider(
        make_provider_from_specs(
            "streamer",
            [
                (
                    ToolSpec(
                        name="reply", description="发言", kind="sync", provider="streamer", visible_to=["streamer"]
                    ),
                    _noop,
                )
            ],
        )
    )
    registry.register_provider(
        make_provider_from_specs(
            "rundown",
            [
                (
                    ToolSpec(
                        name="control",
                        description="流程单控制",
                        kind="sync",
                        provider="rundown",
                        visible_to=["streamer"],
                    ),
                    _noop,
                )
            ],
        )
    )
    registry.register_provider(
        make_provider_from_specs(
            "memory",
            [
                (
                    ToolSpec(
                        name="recall",
                        description="回忆",
                        kind="sync",
                        provider="memory",
                        visible_to=["streamer"],
                    ),
                    _noop,
                )
            ],
        )
    )

    captured_calls: List[Dict[str, Any]] = []
    llm = FakeLLMManager()
    orig_generate = llm.generate

    async def _recording_generate(messages: Any, *, tools: Any = None, **kwargs: Any) -> Response:
        captured_calls.append({"messages": list(messages), "tools": list(tools or [])})
        return await orig_generate(messages, tools=tools, **kwargs)

    llm.generate = _recording_generate  # type: ignore[method-assign]

    planner = Planner(
        config=PlannerConfig(reference_tools=["adventure_glance"]),
        llm_service=llm,
        prompt_service=prompts,
        room_state=RoomState(),
        tool_registry=registry,
        env=PlannerEnv(game_lead_agent_provider=lambda: lead_coord.active_lead_agent),
    )

    try:
        # 1) 观众弹幕轻从轮：隐藏委派/结单/递话/游戏公屏发字，保留 reply/suggest/memory/只读速览/流程单，且不自动抓速览
        danmaku = RoomMessagePayload(
            message_type="danmaku",
            message_id="m_viewer_1",
            content="能去看看北边遗迹吗",
            user=RoomMessageUser(id="u1", name="小星"),
            timestamp_ms=clock(),
        )
        await planner.plan([danmaku], trigger_cause=TriggerCause(kind=TriggerKind.WINDOW_EXPIRED))
        assert game_provider.glance_calls == 0, "游戏主控态不得每轮前自动预抓沉重速览"
        viewer_tools = {t["name"] for t in captured_calls[0]["tools"]}
        assert {"framework_delegate", "framework_task_settle", "framework_prompt", "adventure_chat_send"}.isdisjoint(
            viewer_tools
        )
        assert {
            "streamer_reply",
            "framework_suggest",
            "memory_recall",
            "adventure_glance",
            "adventure_get_work_log",
            "rundown_control",
        }.issubset(viewer_tools)
        # 系统提示词切为建议说明，不再追加委派强杀守则
        system_text = captured_calls[0]["messages"][0]["content"]
        assert "framework_suggest" in system_text
        assert "when_busy='replace'" not in system_text

        # 2) 游戏主控冷场兜底轮：零游戏控制权（连 framework_suggest 与 task_status 也一并隐藏）
        await planner.plan(
            [],
            proactive=True,
            trigger_cause=TriggerCause(kind=TriggerKind.GAME_LEAD_IDLE_FALLBACK),
        )
        assert game_provider.glance_calls == 0
        fallback_tools = {t["name"] for t in captured_calls[1]["tools"]}
        assert {
            "framework_delegate",
            "framework_task_settle",
            "framework_prompt",
            "framework_suggest",
            "framework_task_status",
            "adventure_chat_send",
        }.isdisjoint(fallback_tools)
        assert {"streamer_reply", "memory_recall", "rundown_control"}.issubset(fallback_tools)
        ref_text = captured_calls[1]["messages"][-1]["content"]
        assert "低频冷场兜底" in ref_text
        assert "【冷场】" in ref_text
    finally:
        await game.stop()


# ---------------------------------------------------------------------------
# 5. 游戏主控态下玩家游戏公屏不唤醒主播决策（只记近况）
# ---------------------------------------------------------------------------


async def test_game_chat_records_context_without_waking_streamer_in_game_lead(prompts: Any) -> None:
    """游戏主控态收到玩家游戏公屏时只记近况不置位主播决策信号；主播主控态照常唤醒。"""
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    round_exec = FakeRoundExecutor()
    agent = make_streamer_agent(
        {"rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id, "proactive": {"enabled": True}},
        prompt=prompts,
        event_bus=bus,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        round_executor=round_exec,
        lead_coordinator=lead_coord,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=301, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True
        round_exec.calls.clear()

        # 游戏主控态下发玩家游戏公屏
        await bus.emit(
            CoreEvents.GAME_CHAT_RECEIVED,
            GameChatPayload(
                game="adventure",
                kind="player",
                sender="同伴甲",
                sender_id="uuid-a",
                sender_online=True,
                content="我把铁矿放进箱子啦",
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        assert agent._proactive_signals.game_pending is False
        # 近况记录仍已保留，回答观众时知情
        drained = agent._scope.drain_window()
        assert any("我把铁矿放进箱子啦" in line for line in drained.events)
    finally:
        await agent.stop()
        await game.stop()


# ---------------------------------------------------------------------------
# 6 & 7. 实况解说直通 Replier + 防抖合并 + 落库 + 复位冷场 + spoken echo 零唤醒回传
# ---------------------------------------------------------------------------


async def test_game_commentary_direct_to_replier_debounce_speech_emit_and_spoken_echo(prompts: Any) -> None:
    """实况解说严禁走 Planner，直通轻量 Replier，支持防抖合并、high 绕过、落库、复位冷场并回传 spoken echo。"""
    clock = FakeClock()
    bus = EventBus()
    speech_events: List[StreamerSpeechPayload] = []

    async def _capture_speech(_name: str, payload: StreamerSpeechPayload, _src: str) -> None:
        speech_events.append(payload)

    bus.on(CoreEvents.STREAMER_SPEECH, _capture_speech, model_class=StreamerSpeechPayload)

    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    llm_calls: List[Dict[str, Any]] = []
    reply_texts = iter(["哎呀挖到一片亮晶晶的蓝矿石啦！", "哇突然塌方了快往后退！"])

    class _CommentaryLLM(FakeLLMManager):
        async def generate(self, input: Any, **kwargs: Any) -> Response:
            llm_calls.append({"messages": list(input) if isinstance(input, list) else input, **kwargs})
            return Response(success=True, content=next(reply_texts), request_id=f"req_{len(llm_calls)}")

    # 用假 Planner 验证实况解说绝对不会调到 Planner
    planner_stub = MagicMock()
    planner_stub.plan = AsyncMock(side_effect=AssertionError("实况解说绝不允许经过重型 Planner"))
    planner_stub.workbench = MagicMock()
    planner_stub.workbench.reset = MagicMock()
    planner_stub.workbench.current_goals = MagicMock(return_value=[])
    planner_stub.reset_player_notes = MagicMock()

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {
            "rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id,
            "proactive": {"enabled": True},
            "game_lead_commentary_min_interval_ms": 8_000,
            "game_lead_idle_fallback_ms": 50_000,
        },
        llm=_CommentaryLLM(),
        prompt=prompts,
        planner=planner_stub,
        round_executor=FakeRoundExecutor(),
        event_bus=bus,
        lead_coordinator=lead_coord,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=401, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True

        # 1) 首次普通解说：直通 Replier，发射 streamer.speech，复位 last_speech_ms，回传 spoken echo
        ack1 = await lead_coord.submit_commentary(
            "adventure",
            CommentaryRequest(
                game="adventure", summary="在峡谷底部发现了成片的蓝矿石", mood="excited", urgency="normal"
            ),
        )
        await bus.wait_until_drained()
        assert ack1.accepted is True and ack1.spoken is True and ack1.reason == "dispatched"
        assert planner_stub.plan.await_count == 0
        assert len(llm_calls) == 1 and llm_calls[0]["profile"] == "replier"
        assert len(speech_events) == 1
        assert speech_events[0].text == "哎呀挖到一片亮晶晶的蓝矿石啦！"
        assert speech_events[0].emotion == "excited"
        assert agent.room_state.last_speech_ms == clock()
        # spoken echo 零唤醒回传给主控游戏
        assert len(game.spoken_echoes) == 1
        assert game.spoken_echoes[0][0] == "哎呀挖到一片亮晶晶的蓝矿石啦！"
        assert game.spoken_echoes[0][1] == "game_commentary"

        # 2) 3 秒后再发普通解说（< 8s）：防抖压下，仅记游戏近况不调 LLM，也不把旧摘要堆积喂给后续回复器
        clock.advance(3_000)
        ack2 = await lead_coord.submit_commentary(
            "adventure",
            CommentaryRequest(game="adventure", summary="顺手又捡了两根火把", mood="neutral", urgency="normal"),
        )
        assert ack2.accepted is True and ack2.spoken is False and ack2.reason == "throttled_recorded"
        assert len(llm_calls) == 1

        # 3) 1 秒后发 high 紧急解说：绕过防抖立刻播出；送入 Replier 的输入面已净化（不含陈旧节流堆积与过时流程单）
        clock.advance(1_000)
        ack3 = await lead_coord.submit_commentary(
            "adventure",
            CommentaryRequest(game="adventure", summary="头顶碎石突然塌方砸下来", mood="scared", urgency="high"),
        )
        await bus.wait_until_drained()
        assert ack3.accepted is True and ack3.spoken is True and ack3.reason == "dispatched"
        assert len(llm_calls) == 2
        prompt_text = llm_calls[1]["messages"][0]["content"]
        assert "顺手又捡了两根火把" not in prompt_text
        assert "头顶碎石突然塌方砸下来" in prompt_text
        assert GAME_OPENING_TALK_RUNDOWN.segments[1].title not in prompt_text
        assert "（当前无流程单）" in prompt_text
        assert len(speech_events) == 2 and speech_events[1].emotion == "scared"
        assert agent.room_state.last_speech_ms == clock()
        # 解说播出复位了冷场兜底计时器：40s 后仍不触发冷场兜底
        assert (
            agent._proactive_trigger.should_trigger(
                agent.room_state, clock() + 40_000, rundown_ready=True, in_game_lead=True
            )
            is None
        )
        # 满 50s 后才触发
        assert (
            agent._proactive_trigger.should_trigger(
                agent.room_state, clock() + 50_000, rundown_ready=True, in_game_lead=True
            )
            is TriggerKind.GAME_LEAD_IDLE_FALLBACK
        )
    finally:
        await agent.stop()
        await game.stop()


async def test_game_commentary_word_filter_and_serial_lock(prompts: Any) -> None:
    """实况解说命中敏词整条丢弃时返回 spoken=False；并发解说经异步锁串行执行防撞词。"""
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    entered = asyncio.Event()
    release = asyncio.Event()
    in_flight = 0
    max_in_flight = 0

    class _ConcurrentLLM(FakeLLMManager):
        async def generate(self, input: Any, **kwargs: Any) -> Response:
            nonlocal in_flight, max_in_flight
            del input, kwargs
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            entered.set()
            await release.wait()
            in_flight -= 1
            return Response(success=True, content="这里包含禁词测试", request_id="req_wf")

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {
            "rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id,
            "game_lead_commentary_min_interval_ms": 0,
            "word_filter": {"enabled": True, "words": ["禁词"], "drop_on_match": True},
        },
        llm=_ConcurrentLLM(),
        prompt=prompts,
        round_executor=FakeRoundExecutor(),
        event_bus=bus,
        lead_coordinator=lead_coord,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=402, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True
        t1 = asyncio.create_task(
            lead_coord.submit_commentary(
                "adventure", CommentaryRequest(game="adventure", summary="第一条", urgency="high")
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        t2 = asyncio.create_task(
            lead_coord.submit_commentary(
                "adventure", CommentaryRequest(game="adventure", summary="第二条", urgency="high")
            )
        )
        await asyncio.sleep(0)
        assert max_in_flight == 1, "并发解说必须串行调用 Replier"
        release.set()
        ack1, ack2 = await asyncio.gather(t1, t2)
        assert ack1.accepted is True and ack1.spoken is False
        assert ack2.accepted is True and ack2.spoken is False
    finally:
        await agent.stop()
        await game.stop()


# ---------------------------------------------------------------------------
# 8. 四档优先级与阵亡二级硬打断透传 + 绝不掐断 P2 观众回复
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("batch", "forced", "kind", "expected_priority"),
    [
        ([], True, TriggerKind.FORCED, SPEECH_PRIORITY_AUDIENCE),
        (
            [
                RoomMessagePayload(
                    message_type="danmaku", message_id="m1", content="你好", user=RoomMessageUser(id="u1", name="甲")
                )
            ],
            False,
            TriggerKind.WINDOW_EXPIRED,
            SPEECH_PRIORITY_AUDIENCE,
        ),
        ([], False, TriggerKind.GAME, SPEECH_PRIORITY_HIGHLIGHT),
        ([], False, TriggerKind.COLD, SPEECH_PRIORITY_NORMAL),
        ([], False, TriggerKind.GAME_LEAD_IDLE_FALLBACK, SPEECH_PRIORITY_NORMAL),
    ],
    ids=["forced_paid", "viewer_danmaku", "game_event", "cold_monologue", "game_lead_idle_fallback"],
)
async def test_decision_executor_maps_four_tier_speech_priorities(
    batch: List[RoomMessagePayload],
    forced: bool,
    kind: TriggerKind,
    expected_priority: int,
) -> None:
    """DecisionRoundExecutor 按四档优先级（P2 观众/付费 > P1 游戏 > P0 独白/冷场兜底）透传至 SpeechDispatcher。"""
    outcome = RoundOutcome(
        replied=True,
        target="m1" if batch else None,
        reply_to="m1" if batch else None,
        topic_summary="测试",
        reply_payload={"speech": "收到啦", "emotion": {"name": "happy", "intensity": 0.5}},
    )
    planner = MagicMock()
    planner.plan = AsyncMock(return_value=replace(outcome, raw_content="RAW", llm_request_id="req_p"))
    speech = MagicMock()
    speech.dispatch = AsyncMock(return_value=("收到啦", "happy", "utt_1"))
    proactive_trigger = MagicMock()
    proactive_trigger.should_pace_speech = MagicMock(return_value=False)
    proactive_trigger.speech_release_wait_ms = MagicMock(return_value=0)

    executor = DecisionRoundExecutor(
        planner=planner,
        speech=speech,
        event_bus=None,
        room_state=RoomState(),
        proactive_trigger=proactive_trigger,
        stats=StreamerStats(),
        thinking_sink=None,
        thinking_enabled=False,
        window_opener=AsyncMock(return_value=WindowMaterials(history=[], game_batch=GameEventBatch())),
        rundown_text_provider=MagicMock(return_value=None),
    )

    await executor.execute(batch, forced=forced, trigger_cause=TriggerCause(kind=kind), proactive=not batch)
    assert speech.dispatch.await_args.kwargs["priority"] == expected_priority


async def test_mouth_died_uses_emergency_hard_interrupt_and_protects_p2_audience(prompts: Any) -> None:
    """阵亡反应走 P3 + allow_hard_interrupt=True 掐断在播 P0 独白，且绝不掐断在播 P2 观众回复；高光目击走 P1 不硬打断。"""
    clock = FakeClock()

    class _MouthLLM:
        def __init__(self, line: str) -> None:
            self._line = line

        async def generate(self, messages: Any, *, system: str = "", profile: str = "") -> Response:
            del messages, system, profile
            return Response(success=True, content=self._line, request_id="req_m")

    # 1) 校验优先级与 allow_hard_interrupt 透传
    recorded: List[Dict[str, Any]] = []

    class _CaptureSpeech:
        async def dispatch_reaction(self, speech: str, **kwargs: Any) -> Optional[str]:
            recorded.append({"speech": speech, **kwargs})
            return "utt_m"

    async def _scene() -> str:
        return "在主世界矿洞"

    mouth = Mouth(
        StreamerMouthConfig(enabled=True),
        llm_service=_MouthLLM("scared：啊我怎么突然没了！"),
        prompt_service=prompts,
        speech=_CaptureSpeech(),
        room_state=RoomState(),
        persona={"bot_name": "麦麦", "personality": "活泼", "style_constraints": "短句", "boundaries": ""},
        speech_max_chars=30,
        word_filter=None,
        goals_provider=lambda: [GoalLine(game="adventure", instruction="探矿", started_ms=clock())],
        segment_provider=lambda: "主线游玩",
        scene_reader=_scene,
        is_live=lambda: True,
        clock=clock,
    )

    await mouth.react_once([Trigger(at_ms=clock(), key="body:died", text="意外摔落阵亡", kind="died")])
    await mouth.react_once([Trigger(at_ms=clock(), key="sighting:rare_ore", text="发现稀有矿脉", kind="rare_sighted")])
    await mouth.react_once(
        [Trigger(at_ms=clock(), key="game:notable_milestone", text="开出稀罕宝物", kind="milestone")]
    )

    assert (recorded[0]["priority"], recorded[0]["allow_hard_interrupt"]) == (SPEECH_PRIORITY_EMERGENCY, True)
    assert (recorded[1]["priority"], recorded[1]["allow_hard_interrupt"]) == (SPEECH_PRIORITY_HIGHLIGHT, False)
    assert (recorded[2]["priority"], recorded[2]["allow_hard_interrupt"]) == (SPEECH_PRIORITY_HIGHLIGHT, False)

    # 2) 与真实 SpeechDispatcher + UtteranceQueue 联动：P3 阵亡硬打断在播 P0 独白，但不掐断在播 P2 观众回复
    bus = EventBus()
    dropped: List[UtteranceDroppedPayload] = []

    async def _on_dropped(_name: str, payload: UtteranceDroppedPayload, _src: str) -> None:
        dropped.append(payload)

    bus.on(CoreEvents.TTS_UTTERANCE_DROPPED, _on_dropped, model_class=UtteranceDroppedPayload)

    playing_started = asyncio.Event()
    played_texts: List[str] = []
    release_p2 = asyncio.Event()

    class _ControllableTTS:
        async def handle_speech(
            self,
            text: str,
            utterance_id: Optional[str] = None,
            emotion: Optional[str] = None,
            emotion_intensity: Optional[float] = None,
        ) -> None:
            del utterance_id
            played_texts.append(text)
            playing_started.set()
            if "常规独白" in text:
                await asyncio.Event().wait()
            elif "回复观众" in text:
                await release_p2.wait()

    dispatcher = SpeechDispatcher(
        event_bus=bus,
        subtitle_service=None,
        tts_engine=_ControllableTTS(),
        speech_config={"enabled": True, "wait_playback": False, "max_queue": 4},
    )
    await dispatcher.start()
    try:
        # 2a) P0 在播时，阵亡反应触发二级硬打断
        p0 = await dispatcher.dispatch({"speech": "这是一句常规独白", "emotion": {}}, priority=SPEECH_PRIORITY_NORMAL)
        assert p0 is not None
        await playing_started.wait()
        playing_started.clear()

        mouth_live = Mouth(
            StreamerMouthConfig(enabled=True, reaction_ttl_ms=500, min_gap_ms=0),
            llm_service=_MouthLLM("scared：救命摔下去了！"),
            prompt_service=prompts,
            speech=dispatcher,
            room_state=RoomState(),
            persona={"bot_name": "麦麦", "personality": "活泼", "style_constraints": "短句", "boundaries": ""},
            speech_max_chars=30,
            word_filter=None,
            goals_provider=lambda: [],
            segment_provider=lambda: "主线游玩",
            scene_reader=_scene,
            is_live=lambda: True,
            clock=clock,
        )
        spoken = await mouth_live.react_once(
            [Trigger(at_ms=clock(), key="body:died", text="意外摔落阵亡", kind="died")]
        )
        assert spoken == "救命摔下去了！"
        await dispatcher.wait_idle(timeout_ms=2_000)
        await bus.wait_until_drained()
        assert any(d.utterance_id == p0[2] and d.reason == "hard_interrupted" for d in dropped)
        assert "救命摔下去了！" in played_texts

        # 2b) P2 观众回复在播时，阵亡反应绝不硬打断正在播放的 P2
        dropped.clear()
        playing_started.clear()
        p2 = await dispatcher.dispatch({"speech": "谢谢回复观众提问", "emotion": {}}, priority=SPEECH_PRIORITY_AUDIENCE)
        assert p2 is not None
        await playing_started.wait()

        clock.advance(20_000)
        death_task = asyncio.create_task(
            mouth_live.react_once([Trigger(at_ms=clock(), key="body:died", text="再次阵亡", kind="died")])
        )
        # 让事件循环推进两拍，使阵亡反应走完 _preempt_queue 判定并进入等槽阶段
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await bus.wait_until_drained()
        assert not any(d.utterance_id == p2[2] and d.reason == "hard_interrupted" for d in dropped)
        release_p2.set()
        await death_task
    finally:
        release_p2.set()
        await dispatcher.stop()


# ---------------------------------------------------------------------------
# 9. lead_mode="streamer_only" 完整回退开关 + 提示词守则回归
# ---------------------------------------------------------------------------


async def test_body_event_passes_kind_to_mouth_and_suppresses_planner_wake_in_game_lead(prompts: Any) -> None:
    """游戏主控态下意外阵亡仍驱动即时反应发声（kind='died'），但不再唤醒重型 Planner。"""
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    mouth_stub = MagicMock()
    mouth_stub.start = AsyncMock()
    mouth_stub.stop = AsyncMock()
    mouth_stub.reset = MagicMock()
    mouth_stub.note_game = MagicMock()
    mouth_stub.note_speech = MagicMock()
    mouth_stub.react = MagicMock()

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {"rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id},
        prompt=prompts,
        event_bus=bus,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        round_executor=FakeRoundExecutor(),
        mouth=mouth_stub,
        lead_coordinator=lead_coord,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=601, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True

        await bus.emit(
            CoreEvents.GAME_BODY_DIED,
            BodyEventPayload(game="adventure", kind="died", summary="掉进岩浆意外阵亡", intentional=False),
            source="test",
        )
        await bus.wait_until_drained()

        mouth_stub.react.assert_called_once()
        assert mouth_stub.react.call_args.kwargs["kind"] == "died"
        assert agent._proactive_signals.game_pending is False
    finally:
        await agent.stop()
        await game.stop()


# ---------------------------------------------------------------------------
# 10. 实况解说带 about_player 时的外层字数预算兜底（speech_max_chars + 40）
# ---------------------------------------------------------------------------


def test_replier_budget_for_public_api_matches_mode_and_target(prompts: Any) -> None:
    """Replier.budget_for 公开只读接口与内部长度预算保持单一事实源（0 表示不限字数）。"""
    replier = Replier(
        config={"speech_max_chars": 30, "talk_speech_max_chars": 150},
        llm_service=FakeLLMManager(),
        prompt_service=prompts,
    )
    assert replier.budget_for("play", has_target=False) == 30
    assert replier.budget_for("play", has_target=True) == 30 + TARGET_EXTRA_CHARS
    assert replier.budget_for("talk", has_target=False) == 150
    assert replier.budget_for("talk", has_target=True) == 150 + TARGET_EXTRA_CHARS

    unlimited = Replier(
        config={"speech_max_chars": 0, "talk_speech_max_chars": 0},
        llm_service=FakeLLMManager(),
        prompt_service=prompts,
    )
    assert unlimited.budget_for("play", has_target=True) == 0
    assert unlimited.budget_for("talk", has_target=True) == 0


async def test_game_commentary_with_about_player_enforces_target_budget_guard(prompts: Any) -> None:
    """带 about_player 的超长实况解说须由外层守卫截到 speech_max_chars + 40（70 字）以内，不再无上限放行。"""
    clock = FakeClock()
    bus = EventBus()
    speech_events: List[StreamerSpeechPayload] = []

    async def _capture_speech(_name: str, payload: StreamerSpeechPayload, _src: str) -> None:
        speech_events.append(payload)

    bus.on(CoreEvents.STREAMER_SPEECH, _capture_speech, model_class=StreamerSpeechPayload)

    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    # 简易假 Replier（故意不实现 budget_for 也不做内层截短）：专门检验 _handle_game_commentary 的外层极端长文熔断兜底
    canned_speeches = iter(
        [
            # 1) 超过熔断阈值（budget=70, runaway_limit=140）的多句失控长文：应由外层熔断截到 <= 70 字（> 30）
            "刚才小伙伴小羊把整箱铁锭顺手搬到门口啦！他还顺便帮我们把工作台和熔炉都码得整整齐齐的！"
            "后面咱们再去河边看看有没有羊群可以顺路带回营地一起养着玩呀，顺便把牧场栅栏、水车传动轴、漏斗、传送带和仓库储物箱全部重新规划整理一遍！"
            "晚上再去北边山坡把灯插满顺便检查一下周围有没有新矿脉可以挖，顺路再多带几组木头和圆石回来扩建工坊吧！",
            # 2) 55 字两句台词：远低于熔断阈值且无换行，应完整保留不误截
            "刚才小伙伴小羊把铁锭搬到门口了！他还顺便帮我们把熔炉和工作台都码得整整齐齐的呢！",
        ]
    )

    class _SimpleFakeReplier:
        async def generate(self, **kwargs: Any) -> Dict[str, Any]:
            del kwargs
            return {"speech": next(canned_speeches), "llm_request_id": "req_fake_replier"}

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {
            "rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id,
            "speech_max_chars": 30,
            "game_lead_commentary_min_interval_ms": 0,
        },
        prompt=prompts,
        replier=_SimpleFakeReplier(),
        round_executor=FakeRoundExecutor(),
        event_bus=bus,
        lead_coordinator=lead_coord,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=701, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True

        # 场景 A：超长多句解说带 about_player -> 外层守卫截到 <= 70 字（不再是 0 无上限放行）
        ack1 = await lead_coord.submit_commentary(
            "adventure",
            CommentaryRequest(
                game="adventure",
                summary="同伴小羊帮忙把铁锭和熔炉整理到营地门口了",
                mood="happy",
                urgency="normal",
                about_player="小羊",
            ),
        )
        await bus.wait_until_drained()
        assert ack1.accepted is True and ack1.spoken is True
        assert len(speech_events) == 1
        assert 30 < len(speech_events[0].text) <= 70
        assert "山坡上把灯插满" not in speech_events[0].text

        # 场景 B：55 字带 about_player 解说 -> 落在 70 字预算内，完整保留
        ack2 = await lead_coord.submit_commentary(
            "adventure",
            CommentaryRequest(
                game="adventure",
                summary="同伴小羊刚把门口熔炉和工作台摆齐",
                mood="happy",
                urgency="normal",
                about_player="小羊",
            ),
        )
        await bus.wait_until_drained()
        assert ack2.accepted is True and ack2.spoken is True
        assert len(speech_events) == 2
        assert len(speech_events[1].text) > 30
        assert len(speech_events[1].text) <= 70
        assert "码得整整齐齐的呢！" in speech_events[1].text
    finally:
        await agent.stop()
        await game.stop()


async def test_planner_framework_suggest_passes_viewer_source_dialogue_via_attachment(prompts: Any) -> None:
    """主播 Planner 调 framework_suggest 时经 ToolInvocation.attachment 透传本回合观众原话（保留坐标/物品名）。"""
    clock = FakeClock()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    lead_coord = LeadCoordinator(manager, clock=clock)
    assert (
        await lead_coord.request_game_lead(LeadHandoverContext(segment_id="main_play"), target="adventure")
        == "adventure"
    )

    registry = ToolRegistry()
    registry.register_provider(build_agent_control_provider(manager, lead_coordinator=lead_coord, clock=clock))

    llm = FakeLLMManager(
        responses=[
            Response(
                success=True,
                content="",
                tool_calls=[
                    ToolCall(
                        id="tc_suggest_1",
                        name="framework_suggest",
                        arguments={"content": "观众建议去坐标附近挖下界合金块"},
                    )
                ],
            ),
            Response(success=True, content=""),
        ]
    )
    planner = Planner(
        config=PlannerConfig(),
        llm_service=llm,
        prompt_service=prompts,
        room_state=RoomState(),
        tool_registry=registry,
        env=PlannerEnv(game_lead_agent_provider=lambda: lead_coord.active_lead_agent),
    )

    try:
        danmaku = RoomMessagePayload(
            message_type="danmaku",
            message_id="m_coord_1",
            content="主播去 (128, 64, -240) 看看，那里有下界合金块！",
            user=RoomMessageUser(id="u_star", name="小星"),
            timestamp_ms=clock(),
        )
        await planner.plan([danmaku], trigger_cause=TriggerCause(kind=TriggerKind.WINDOW_EXPIRED))
        assert len(game.suggestions) == 1
        content, source, source_dialogue = game.suggestions[0]
        assert content == "观众建议去坐标附近挖下界合金块"
        assert source == "streamer"
        assert source_dialogue is not None
        assert any("(128, 64, -240)" in line and "下界合金块" in line for line in source_dialogue)
        assert all("[id:m_coord_1]" not in line for line in source_dialogue)
    finally:
        await game.stop()


async def test_game_commentary_correction_bypasses_min_interval_debounce(prompts: Any) -> None:
    """刚播报过解说不足 8s 时，带 correction=True 的普通 urgency 纠偏解说仍直接穿透防抖立即播报。"""
    clock = FakeClock()
    bus = EventBus()
    speech_events: List[StreamerSpeechPayload] = []

    async def _capture(_name: str, payload: StreamerSpeechPayload, _src: str) -> None:
        speech_events.append(payload)

    bus.on(CoreEvents.STREAMER_SPEECH, _capture, model_class=StreamerSpeechPayload)

    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    lines = iter(["刚才看到一块亮晶晶的钻石矿！", "哎呀看花眼啦，凑近一看其实是铁矿石！"])

    class _SeqReplier:
        def budget_for(self, mode: str, *, has_target: bool) -> int:
            del mode, has_target
            return 60

        async def generate(self, **kwargs: Any) -> Dict[str, Any]:
            del kwargs
            return {"speech": next(lines), "llm_request_id": "req_corr"}

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {
            "rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id,
            "game_lead_commentary_min_interval_ms": 8_000,
        },
        prompt=prompts,
        replier=_SeqReplier(),
        round_executor=FakeRoundExecutor(),
        event_bus=bus,
        lead_coordinator=lead_coord,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=804, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True

        ack1 = await lead_coord.submit_commentary(
            "adventure",
            CommentaryRequest(game="adventure", summary="洞口看到疑似钻石矿", urgency="normal"),
        )
        await bus.wait_until_drained()
        assert ack1.spoken is True

        # 仅过 2 秒（< 8s）：普通解说应被防抖压下，但 correction=True 必须立刻穿透播报
        clock.advance(2_000)
        ack_normal = await lead_coord.submit_commentary(
            "adventure",
            CommentaryRequest(game="adventure", summary="顺手补一根火把", urgency="normal", correction=False),
        )
        assert ack_normal.spoken is False and ack_normal.reason == "throttled_recorded"

        ack_correction = await lead_coord.submit_commentary(
            "adventure",
            CommentaryRequest(
                game="adventure",
                summary="刚才看错了，其实是铁矿不是钻石",
                mood="embarrassed",
                urgency="normal",
                correction=True,
            ),
        )
        await bus.wait_until_drained()
        assert ack_correction.accepted is True and ack_correction.spoken is True
        assert len(speech_events) == 2
        assert "铁矿石" in speech_events[1].text
    finally:
        await agent.stop()
        await game.stop()


# ---------------------------------------------------------------------------
# memory_recall 注册时按能力动态注入自主游戏可见名单回调（零游戏名硬编码）
# ---------------------------------------------------------------------------


async def test_outer_guard_preserves_real_replier_names_without_secondary_truncation(prompts: Any) -> None:
    """真实 Replier 补名后若总长略超外层预算，外层兜底不得二次切句把第二句里的观众称呼切丢。"""
    clock = FakeClock()
    # 构造真实 Replier 实例（budget_for("play", has_target=True) == 30 + 40 == 70）
    agent = make_streamer_agent(
        {"speech_max_chars": 30},
        prompt=prompts,
        clock=clock,
    )
    assert isinstance(agent._replier, Replier)

    # 模拟真实 Replier 补名后总长超过 70 字（两句分别含“小明”与“小红”，若外层按 70 字二次截句会切掉第二句导致丢掉“小红”）
    restored_speech = (
        "欢迎小明来到直播间一起看咱们慢慢玩呀，今天正在河边把营地外墙、储物仓库、工作台和照明火把一并收拾整齐顺便再看看附近有没有新矿脉！"
        "也欢迎小红进来坐坐呀！"
    )
    assert len(restored_speech) > 70

    guarded = agent._guard_replier_speech(
        restored_speech,
        reply_to="小明、小红",
        required_names=["小明", "小红"],
        log_label="轻量进房欢迎",
    )
    assert guarded == restored_speech
    assert "小明" in guarded and "小红" in guarded


# ---------------------------------------------------------------------------
# 游戏主控静默暖场提醒 + 封堵游戏主控期误唤醒信号 + 运营递话转发主控游戏
# ---------------------------------------------------------------------------


async def test_game_lead_silence_nudge_triggers_after_threshold_respects_cooldown_and_resets_on_speech(
    prompts: Any,
) -> None:
    """game_lead 连续无声满 game_lead_silence_nudge_ms 且过冷却时通知主控游戏，主播 Planner 零唤醒，新发言清冷却。"""
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    round_exec = FakeRoundExecutor()
    agent = make_streamer_agent(
        {
            "rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id,
            "proactive": {"enabled": True},
            "game_lead_idle_fallback_ms": 0,
            "game_lead_silence_nudge_ms": 75_000,
        },
        prompt=prompts,
        event_bus=bus,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        round_executor=round_exec,
        lead_coordinator=lead_coord,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=806, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True
        round_exec.calls.clear()

        # 未满 75 秒不发送静默提醒
        clock.advance(74_999)
        await agent._maybe_flush()
        assert game.silence_nudges == []
        assert round_exec.calls == []

        # 满 75 秒触发首次静默提醒，且不唤醒主播 Planner
        clock.advance(1)
        await agent._maybe_flush()
        assert game.silence_nudges == [75_000]
        assert round_exec.calls == []

        # 冷却期内（再过 30 秒）不重复发送提醒
        clock.advance(30_000)
        await agent._maybe_flush()
        assert game.silence_nudges == [75_000]

        # 满第二个冷却周期（距上次提醒满 75 秒）再次发送提醒
        clock.advance(45_000)
        await agent._maybe_flush()
        assert game.silence_nudges == [75_000, 150_000]

        # 任一出口新发言（如游戏解说/即时反应/欢迎）刷新 last_speech_ms 并清零静默提醒冷却
        await agent.speech.dispatch(
            {"speech": "这边刚把仓库屋顶补好啦！", "emotion": {"name": "happy", "intensity": 0.5}}
        )
        agent.room_state.record_speech(clock())
        await bus.wait_until_drained()
        clock.advance(74_999)
        await agent._maybe_flush()
        assert len(game.silence_nudges) == 2

        clock.advance(1)
        await agent._maybe_flush()
        assert game.silence_nudges == [75_000, 150_000, 75_000]
        assert round_exec.calls == []
    finally:
        await agent.stop()
        await game.stop()


async def test_game_lead_blocks_set_game_leaks_and_forwards_operator_prompt_as_suggestion(prompts: Any) -> None:
    """game_lead 下封堵 _on_mouth_superseded / on_task_notification 置位 game_pending，且运营递话异步转发主控游戏。"""
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    round_exec = FakeRoundExecutor()
    agent = make_streamer_agent(
        {"rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id, "proactive": {"enabled": True}},
        prompt=prompts,
        event_bus=bus,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        round_executor=round_exec,
        lead_coordinator=lead_coord,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=807, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True

        # 嘴覆盖撤回路径：game_lead 下即使时间线有新事件也不置位 game_pending
        agent._game_timeline.record_event("adventure", "milestone", "刚到达东岸码头", clock())
        agent._on_mouth_superseded()
        assert agent._proactive_signals.game_pending is False

        # 任务停滞告警路径：game_lead 下记录但不置位 game_pending 唤醒 Planner
        alert_payload = TaskChangedPayload(
            task_id="deleg_test_1",
            source="agent",
            provider="framework",
            tool="framework_delegate",
            initiator="streamer",
            executor="adventure",
            status="running",
            alert=True,
            summary="委派长时间无活动",
            snapshot={"own_words": "去采木头"},
            timestamp_ms=clock(),
        )
        agent.on_task_notification(alert_payload)
        assert agent._proactive_signals.game_pending is False

        # 运营/控制台递话在 game_lead 下额外异步转发非强杀建议给主控游戏侧
        assert agent.receive_prompt(content="先优先把仓库灯插满再探索", source="operator") is True
        assert agent.receive_prompt(content="别跑太远，十分钟后准备收尾", source="dashboard") is True
        if agent._memory_tasks:
            await asyncio.gather(*list(agent._memory_tasks), return_exceptions=True)
        assert ("先优先把仓库灯插满再探索", "operator", None) in game.suggestions
        assert ("别跑太远，十分钟后准备收尾", "operator", None) in game.suggestions
    finally:
        await agent.stop()
        await game.stop()


async def test_game_lead_rundown_overdue_pushes_throttled_nudge_without_waking_streamer(prompts: Any) -> None:
    """游戏主控期游玩段超期：下一段仍是游玩段时按节流推送提醒；下一段为收尾 talk 段或已是末段时不催促自动切段。"""
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    multi_stage_rundown = Rundown(
        rundown_id="multi_stage_play",
        title="多阶段游玩流程单",
        segments=[
            RundownSegment(
                id="opening_talk", title="开场热身", task_description="和观众打招呼", expected_ms=300_000, mode="talk"
            ),
            RundownSegment(
                id="play_1", title="营地建设", task_description="建好基础工坊", expected_ms=1_800_000, mode="play"
            ),
            RundownSegment(
                id="play_2", title="矿洞探险", task_description="下矿采集矿石", expected_ms=1_800_000, mode="play"
            ),
            RundownSegment(
                id="closing", title="收尾闲聊", task_description="总结今晚并道别", expected_ms=300_000, mode="talk"
            ),
        ],
    )

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    round_exec = FakeRoundExecutor()
    agent = make_streamer_agent(
        {
            "rundown_id": multi_stage_rundown.rundown_id,
            "proactive": {"enabled": True, "rundown_overdue_interval_ms": 300_000},
        },
        prompt=prompts,
        event_bus=bus,
        rundown_repo=FakeRundownRepo(multi_stage_rundown),
        round_executor=round_exec,
        lead_coordinator=lead_coord,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=808, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        # 切入 play_1（expected_ms=1_800_000，下一段为 play_2 游玩段）并进入游戏主控态
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True
        round_exec.calls.clear()
        game.rundown_nudges.clear()

        # 未超时不推送
        clock.advance(1_800_000)
        await agent._maybe_flush()
        assert game.rundown_nudges == []
        assert round_exec.calls == []

        # 超期（> 1_800_000ms）且下一段为游玩段 -> 触发首次推送给主控游戏侧，主播零越权唤醒
        clock.advance(1_000)
        await agent._maybe_flush()
        assert len(game.rundown_nudges) == 1
        nudge = game.rundown_nudges[0]
        assert nudge["segment_id"] == "play_1"
        assert nudge["elapsed_ms"] == 1_801_000
        assert nudge["expected_ms"] == 1_800_000
        assert nudge["next_segment_id"] == "play_2"
        assert round_exec.calls == []

        # 5 分钟节流期内不重复推送
        clock.advance(299_000)
        await agent._maybe_flush()
        assert len(game.rundown_nudges) == 1
        assert round_exec.calls == []

        # 满 5 分钟节流后再次推送，主播仍不越权唤醒
        clock.advance(1_000)
        await agent._maybe_flush()
        assert len(game.rundown_nudges) == 2
        assert round_exec.calls == []

        # 切入 play_2（下一段是 closing 收尾 talk 段）：超期不推送闹钟，把收尾切段权留给运营者或下播流程
        await agent.rundown_control("next", now_ms=clock())
        game.rundown_nudges.clear()
        clock.advance(1_801_000)
        await agent._maybe_flush()
        assert game.rundown_nudges == []
        assert round_exec.calls == []
    finally:
        await agent.stop()
        await game.stop()

    # 单游玩末段（无下一段）：超期同样不推送超时闹钟催促游戏自动结束流程单
    single_play_rundown = Rundown(
        rundown_id="single_play_last",
        title="单段自由游玩单",
        segments=[
            RundownSegment(
                id="only_play", title="自由游玩", task_description="持续探险", expected_ms=1_200_000, mode="play"
            )
        ],
    )
    clock2 = FakeClock()
    bus2 = EventBus()
    manager2 = AgentManager()
    game2 = FakeAutonomousGameAgent(ready=True)
    manager2.register(game2)
    await game2.start()
    lead_coord2 = LeadCoordinator(manager2, event_bus=bus2, clock=clock2)
    agent2 = make_streamer_agent(
        {
            "rundown_id": single_play_rundown.rundown_id,
            "proactive": {"enabled": True, "rundown_overdue_interval_ms": 300_000},
        },
        prompt=prompts,
        event_bus=bus2,
        rundown_repo=FakeRundownRepo(single_play_rundown),
        round_executor=FakeRoundExecutor(),
        lead_coordinator=lead_coord2,
        clock=clock2,
    )
    manager2.register(agent2)
    await agent2.start()
    try:
        await bus2.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=818, kind="live", started_at_ms=clock2()),
            source="test",
        )
        await bus2.wait_until_drained()
        assert lead_coord2.is_game_lead is True
        clock2.advance(1_201_000)
        await agent2._maybe_flush()
        assert game2.rundown_nudges == []
    finally:
        await agent2.stop()
        await game2.stop()


async def test_danmaku_quiet_window_flushes_single_fast_and_merges_burst_with_fake_clock(prompts: Any) -> None:
    """假时钟端到端验证：单条观众弹幕 800ms 静默快放，连发弹幕自动顺延合并为一批送入决策轮。"""
    clock = FakeClock()
    bus = EventBus()
    round_exec = FakeRoundExecutor()
    agent = make_streamer_agent(
        {
            "batch": {
                "batch_window_ms": 3_000,
                "danmaku_quiet_window_ms": 800,
                "enable_idle_compensation": True,
                "batch_max_wait_ms": 30_000,
            },
            "proactive": {"enabled": False},
        },
        prompt=prompts,
        event_bus=bus,
        round_executor=round_exec,
        clock=clock,
    )
    await agent.start()

    try:
        # 单条弹幕：t+799 未放行，t+800 立即放行（远早于 3000ms）
        await agent.handle_message(
            RoomMessagePayload(
                message_type="danmaku",
                user=RoomMessageUser(id="u1", name="观众甲"),
                content="晚上好呀",
            )
        )
        clock.advance(799)
        await agent._maybe_flush()
        assert len(round_exec.calls) == 0

        clock.advance(1)
        await agent._maybe_flush()
        assert len(round_exec.calls) == 1
        assert [m.content for m in round_exec.calls[0]["batch"]] == ["晚上好呀"]

        # 连发 2 条弹幕（间隔 500ms）：不触发 9.5s 空窗补偿拖延，距第 2 条满 800ms 合并放行
        round_exec.calls.clear()
        await agent.handle_message(
            RoomMessagePayload(
                message_type="danmaku",
                user=RoomMessageUser(id="u2", name="观众乙"),
                content="这波操作好秀",
            )
        )
        clock.advance(500)
        await agent.handle_message(
            RoomMessagePayload(
                message_type="danmaku",
                user=RoomMessageUser(id="u2", name="观众乙"),
                content="能不能再演示一遍",
            )
        )
        clock.advance(799)
        await agent._maybe_flush()
        assert len(round_exec.calls) == 0

        clock.advance(1)
        await agent._maybe_flush()
        assert len(round_exec.calls) == 1
        assert [m.content for m in round_exec.calls[0]["batch"]] == ["这波操作好秀", "能不能再演示一遍"]
    finally:
        await agent.stop()


async def test_framework_commentary_same_round_dedupes_without_blocking_cross_round_or_high_urgency(
    prompts: Any,
) -> None:
    """同轮普通解说二连发在协调器与主播侧均静默去重，不产 throttled_recorded；跨轮与高紧急度正常播报。"""
    clock = FakeClock()
    bus = EventBus()
    speech_events: List[StreamerSpeechPayload] = []

    async def _capture(_name: str, payload: StreamerSpeechPayload, _src: str) -> None:
        speech_events.append(payload)

    bus.on(CoreEvents.STREAMER_SPEECH, _capture, model_class=StreamerSpeechPayload)

    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    replier_calls: List[Dict[str, Any]] = []
    speeches = iter(
        [
            "先把矿车轨道铺到矿洞门口啦！",
            "哇前面突然刷出一只苦力怕，赶紧撤！",
            "新一轮继续把水车齿轮接上吧！",
        ]
    )

    class _CountingReplier:
        def budget_for(self, mode: str, *, has_target: bool) -> int:
            del mode, has_target
            return 60

        async def generate(self, **kwargs: Any) -> Dict[str, Any]:
            replier_calls.append(dict(kwargs))
            return {"speech": next(speeches), "llm_request_id": f"req_c_{len(replier_calls)}"}

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {
            "rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id,
            "game_lead_commentary_min_interval_ms": 8_000,
        },
        prompt=prompts,
        replier=_CountingReplier(),
        round_executor=FakeRoundExecutor(),
        event_bus=bus,
        lead_coordinator=lead_coord,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=807, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True

        # 1) 同轮首次普通解说正常播出
        ack1 = await lead_coord.submit_commentary(
            "adventure",
            CommentaryRequest(
                game="adventure", summary="矿车轨道已经铺到矿洞门口", urgency="normal", round_id="mc_round_1"
            ),
        )
        await bus.wait_until_drained()
        assert ack1.accepted is True and ack1.spoken is True and ack1.reason == "dispatched"
        assert len(replier_calls) == 1

        # 2) 3 秒后同轮二连发普通解说 → 直接同轮去重，不调 Replier，不产出 throttled_recorded
        clock.advance(3_000)
        ack2 = await lead_coord.submit_commentary(
            "adventure",
            CommentaryRequest(
                game="adventure", summary="矿车轨道铺完了准备下矿", urgency="normal", round_id="mc_round_1"
            ),
        )
        assert ack2.accepted is True and ack2.spoken is False and ack2.reason == "same_round_deduped"
        assert len(replier_calls) == 1

        # 3) 即使已超过 8 秒间隔，同轮普通解说仍防抖拦截；但同轮 high 紧急度穿透播报
        clock.advance(10_000)
        ack3 = await lead_coord.submit_commentary(
            "adventure",
            CommentaryRequest(game="adventure", summary="还在同一轮补充一句", urgency="normal", round_id="mc_round_1"),
        )
        assert ack3.accepted is True and ack3.spoken is False and ack3.reason == "same_round_deduped"
        assert len(replier_calls) == 1

        ack_high = await lead_coord.submit_commentary(
            "adventure",
            CommentaryRequest(
                game="adventure", summary="前方突发苦力怕贴脸", urgency="high", mood="scared", round_id="mc_round_1"
            ),
        )
        await bus.wait_until_drained()
        assert ack_high.accepted is True and ack_high.spoken is True and ack_high.reason == "dispatched"
        assert len(replier_calls) == 2

        # 4) 跨轮新 round_id 且过间隔 → 正常播出；随后短间隔内无 round_id 重复摘要亦去重不积压缓冲
        clock.advance(9_000)
        ack_next_round = await lead_coord.submit_commentary(
            "adventure",
            CommentaryRequest(
                game="adventure", summary="新一轮把水车齿轮接好了", urgency="normal", round_id="mc_round_2"
            ),
        )
        await bus.wait_until_drained()
        assert ack_next_round.accepted is True and ack_next_round.spoken is True
        assert len(replier_calls) == 3

        clock.advance(3_000)
        ack_dup_text = await lead_coord.submit_commentary(
            "adventure",
            CommentaryRequest(game="adventure", summary="新一轮把水车齿轮接好了", urgency="normal"),
        )
        assert (
            ack_dup_text.accepted is True
            and ack_dup_text.spoken is False
            and ack_dup_text.reason == "same_round_deduped"
        )
        assert len(speech_events) == 3
    finally:
        await agent.stop()
        await game.stop()


async def test_high_risk_attacked_triggers_mouth_in_game_lead_without_waking_planner(prompts: Any) -> None:
    """游戏自主主控态下：高危 game.body.attacked 放行触发 Mouth（独立长冷却桶）且不唤醒 Planner；轻摔伤静默。"""
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    mouth_stub = MagicMock()
    mouth_stub.start = AsyncMock()
    mouth_stub.stop = AsyncMock()
    mouth_stub.reset = MagicMock()
    mouth_stub.note_game = MagicMock()
    mouth_stub.note_speech = MagicMock()
    mouth_stub.react = MagicMock()

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {"rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id, "mouth": {"enabled": True}},
        prompt=prompts,
        event_bus=bus,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        round_executor=FakeRoundExecutor(),
        mouth=mouth_stub,
        lead_coordinator=lead_coord,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=905, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True

        # 普通轻摔伤：只记背景不触发 Mouth
        await bus.emit(
            CoreEvents.GAME_BODY_ATTACKED,
            BodyEventPayload(game="adventure", kind="attacked", summary="摔了一下"),
            source="test",
        )
        await bus.wait_until_drained()
        mouth_stub.react.assert_not_called()

        # 高危受击（爆炸）：放行触发 Mouth，走独立冷却桶且不置位 game_pending 唤醒 Planner
        await bus.emit(
            CoreEvents.GAME_BODY_ATTACKED,
            BodyEventPayload(
                game="adventure",
                kind="attacked",
                summary="被苦力怕炸到一下",
                attacker="minecraft:creeper",
                hits=1,
            ),
            source="test",
        )
        await bus.wait_until_drained()
        mouth_stub.react.assert_called_once_with(
            HIGH_RISK_ATTACKED_KEY,
            "被苦力怕炸到一下",
            refresh_scene=False,
            kind="attacked",
            game="adventure",
        )
        assert agent._proactive_signals.game_pending is False
    finally:
        await agent.stop()
        await game.stop()


async def test_commentary_same_round_dedup_releases_on_dropped_failed_and_death(prompts: Any) -> None:
    """同轮解说去重豁免：前句被硬打断（dropped）或合成失败（failed）或角色死亡后放行；正常完播且无死亡仍去重。"""
    clock = FakeClock()
    bus = EventBus()
    dropped_events: List[UtteranceDroppedPayload] = []
    dropped_ready = asyncio.Event()

    async def _on_dropped(_name: str, payload: UtteranceDroppedPayload, _src: str) -> None:
        dropped_events.append(payload)
        dropped_ready.set()

    bus.on(CoreEvents.TTS_UTTERANCE_DROPPED, _on_dropped, model_class=UtteranceDroppedPayload)

    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    first_started = asyncio.Event()
    fail_done = asyncio.Event()
    finished_ids: List[str] = []
    engine_mode: Dict[str, Any] = {"mode": "block_first"}

    class _ControllableTTSEngine:
        async def handle_speech(
            self,
            text: str,
            utterance_id: Optional[str] = None,
            emotion: Optional[str] = None,
            emotion_intensity: Optional[float] = None,
        ) -> None:
            del text, emotion, emotion_intensity
            mode = engine_mode["mode"]
            if mode == "block_first":
                first_started.set()
                await asyncio.Event().wait()
            if mode == "fail_reported":
                exc = RuntimeError("HTTP 503 busy")
                mark_failure_reported(exc)
                fail_done.set()
                raise exc
            if utterance_id:
                finished_ids.append(utterance_id)

    reply_idx = {"n": 0}

    class _SeqReplier:
        def budget_for(self, mode: str, *, has_target: bool) -> int:
            del mode, has_target
            return 60

        async def generate(self, **kwargs: Any) -> Dict[str, Any]:
            reply_idx["n"] += 1
            plan = kwargs["plan"]
            return {"speech": f"播报{reply_idx['n']}：{plan.topic_summary}", "llm_request_id": f"req_{reply_idx['n']}"}

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {
            "rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id,
            "game_lead_commentary_min_interval_ms": 8_000,
        },
        prompt=prompts,
        replier=_SeqReplier(),
        round_executor=FakeRoundExecutor(),
        event_bus=bus,
        lead_coordinator=lead_coord,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        tts_engine=_ControllableTTSEngine(),
        speech_config={"enabled": True, "wait_playback": False, "max_queue": 6},
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=911, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True

        # 场景 1：前句实况解说在合成/播放中被极急发言硬打断（dropped）→ 释放同轮去重，后续同轮解说放行
        ack1 = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(game=game.name, summary="准备走过桥头", urgency="normal", round_id="mc_round_a"),
        )
        assert ack1.spoken is True
        await asyncio.wait_for(first_started.wait(), timeout=2.0)

        engine_mode["mode"] = "ok"
        assert agent.speech.utterance_queue is not None
        hard_cut = await agent.speech.utterance_queue.hard_interrupt_playing(SPEECH_PRIORITY_EMERGENCY)
        assert hard_cut is True
        await asyncio.wait_for(dropped_ready.wait(), timeout=2.0)
        await agent.speech.wait_idle(timeout_ms=2_000)

        clock.advance(9_000)
        ack1_retry = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(
                game=game.name, summary="刚过桥遇到状况补说一句", urgency="normal", round_id="mc_round_a"
            ),
        )
        await agent.speech.wait_idle(timeout_ms=2_000)
        assert ack1_retry.spoken is True and ack1_retry.reason == "dispatched"

        # 场景 2：上一句已正常完播且无死亡 → 同轮重复普通解说仍正常去重
        clock.advance(9_000)
        ack_dup = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(
                game=game.name, summary="同一轮再来一句普通解说", urgency="normal", round_id="mc_round_a"
            ),
        )
        assert ack_dup.accepted is True and ack_dup.spoken is False and ack_dup.reason == "same_round_deduped"

        # 场景 3：无关语音（非当前解说句）合成失败 → 不得误清空当前轮去重锚点
        engine_mode["mode"] = "fail_reported"
        fail_done.clear()
        await agent.speech.dispatch(
            {"speech": "无关旁白句", "emotion": {"name": "neutral", "intensity": 0.5}},
            round_id="unrelated_round",
            priority=SPEECH_PRIORITY_NORMAL,
            source="planner",
        )
        await asyncio.wait_for(fail_done.wait(), timeout=2.0)
        await agent.speech.wait_idle(timeout_ms=2_000)
        clock.advance(9_000)
        ack_still_deduped = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(
                game=game.name, summary="无关句失败不应放行本轮", urgency="normal", round_id="mc_round_a"
            ),
        )
        assert ack_still_deduped.spoken is False and ack_still_deduped.reason == "same_round_deduped"

        # 场景 4：新轮解说自身在引擎侧 503 失败（mark_failure_reported）→ 精确释放同轮去重，后续同轮解说放行
        fail_done.clear()
        ack2 = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(game=game.name, summary="冲进矿洞被围攻", urgency="normal", round_id="mc_round_b"),
        )
        assert ack2.spoken is True
        await asyncio.wait_for(fail_done.wait(), timeout=2.0)
        await agent.speech.wait_idle(timeout_ms=2_000)

        engine_mode["mode"] = "ok"
        clock.advance(9_000)
        ack2_after_fail = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(game=game.name, summary="补报刚才矿洞脱险情况", urgency="normal", round_id="mc_round_b"),
        )
        await agent.speech.wait_idle(timeout_ms=2_000)
        assert ack2_after_fail.spoken is True and ack2_after_fail.reason == "dispatched"

        # 场景 5：本轮已正常完播过解说，随后收到角色死亡事件（CoreEvents.GAME_BODY_DIED）→ 释放同轮去重，死后说明放行
        await bus.emit(
            CoreEvents.GAME_BODY_DIED,
            BodyEventPayload(
                game=game.name,
                kind="died",
                summary="角色意外阵亡",
                intentional=False,
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()

        clock.advance(9_000)
        ack_after_death = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(
                game=game.name, summary="刚才掉进岩浆没了现在回营地复活", urgency="normal", round_id="mc_round_b"
            ),
        )
        await agent.speech.wait_idle(timeout_ms=2_000)
        assert ack_after_death.spoken is True and ack_after_death.reason == "dispatched"
        assert len(finished_ids) >= 3
    finally:
        await agent.stop()
        await game.stop()


async def test_commentary_in_flight_remember_round_failure_and_death_do_not_lock_round(prompts: Any) -> None:
    """竞态 PoC 回归：remember_round 挂起期间遇 TTS 失败或角色死亡转折，绝不让旧解说事后锁死 LeadCoordinator 轮次。"""
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    remember_entered = asyncio.Event()
    remember_release = asyncio.Event()
    should_pause = {"active": False}

    class _PausingSessionScope(SessionScope):
        async def remember_round(self, *args: Any, **kwargs: Any) -> None:
            if should_pause["active"]:
                should_pause["active"] = False
                remember_entered.set()
                await remember_release.wait()
            await super().remember_round(*args, **kwargs)

    fail_done = asyncio.Event()
    engine_mode: Dict[str, str] = {"mode": "fail_reported"}

    class _RaceTTSEngine:
        async def handle_speech(
            self,
            text: str,
            utterance_id: Optional[str] = None,
            emotion: Optional[str] = None,
            emotion_intensity: Optional[float] = None,
        ) -> None:
            del text, utterance_id, emotion, emotion_intensity
            if engine_mode["mode"] == "fail_reported":
                exc = RuntimeError("HTTP 503 busy")
                mark_failure_reported(exc)
                fail_done.set()
                raise exc

    reply_idx = {"n": 0}

    class _RaceReplier:
        def budget_for(self, mode: str, *, has_target: bool) -> int:
            del mode, has_target
            return 60

        async def generate(self, **kwargs: Any) -> Dict[str, Any]:
            reply_idx["n"] += 1
            plan = kwargs["plan"]
            return {
                "speech": f"竞态播报{reply_idx['n']}：{plan.topic_summary}",
                "llm_request_id": f"req_r_{reply_idx['n']}",
            }

    scope = _PausingSessionScope(game_timeline=GameTimeline(), timeline=MagicMock(), chat=None, session_manager=None)
    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {
            "rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id,
            "game_lead_commentary_min_interval_ms": 8_000,
        },
        prompt=prompts,
        replier=_RaceReplier(),
        round_executor=FakeRoundExecutor(),
        session_scope=scope,
        event_bus=bus,
        lead_coordinator=lead_coord,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        tts_engine=_RaceTTSEngine(),
        speech_config={"enabled": True, "wait_playback": False, "max_queue": 6},
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=913, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True

        # PoC 1：await remember_round 挂起期间 TTS 触发 fail_reported → 返回 spoken=False 且不锁 LeadCoordinator 轮次
        should_pause["active"] = True
        remember_entered.clear()
        remember_release.clear()
        fail_done.clear()
        engine_mode["mode"] = "fail_reported"

        task1 = asyncio.create_task(
            lead_coord.submit_commentary(
                game.name,
                CommentaryRequest(game=game.name, summary="冲矿洞第一句", urgency="normal", round_id="mc_race_1"),
            )
        )
        await asyncio.wait_for(remember_entered.wait(), timeout=2.0)
        await asyncio.wait_for(fail_done.wait(), timeout=2.0)
        await agent.speech.wait_idle(timeout_ms=2_000)
        remember_release.set()

        ack1 = await asyncio.wait_for(task1, timeout=2.0)
        assert ack1.accepted is True and ack1.spoken is False and ack1.reason == "utterance_undelivered"

        engine_mode["mode"] = "ok"
        clock.advance(9_000)
        ack1_retry = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(game=game.name, summary="同轮补救第二句", urgency="normal", round_id="mc_race_1"),
        )
        await agent.speech.wait_idle(timeout_ms=2_000)
        assert ack1_retry.spoken is True and ack1_retry.reason == "dispatched"

        # PoC 2：await remember_round 挂起期间收到 GAME_BODY_DIED → 旧解说放行后绝不事后锁死轮次，同轮死后说明放行
        should_pause["active"] = True
        remember_entered.clear()
        remember_release.clear()
        clock.advance(9_000)
        task2 = asyncio.create_task(
            lead_coord.submit_commentary(
                game.name,
                CommentaryRequest(game=game.name, summary="死前还在桥头", urgency="normal", round_id="mc_race_2"),
            )
        )
        await asyncio.wait_for(remember_entered.wait(), timeout=2.0)
        await bus.emit(
            CoreEvents.GAME_BODY_DIED,
            BodyEventPayload(
                game=game.name,
                kind="died",
                summary="在途解说期间意外阵亡",
                intentional=False,
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        remember_release.set()

        ack2 = await asyncio.wait_for(task2, timeout=2.0)
        await agent.speech.wait_idle(timeout_ms=2_000)
        assert ack2.spoken is True and ack2.reason == "dispatched"

        clock.advance(9_000)
        ack2_after_death = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(game=game.name, summary="刚复活回营地说明一下", urgency="normal", round_id="mc_race_2"),
        )
        await agent.speech.wait_idle(timeout_ms=2_000)
        assert ack2_after_death.spoken is True and ack2_after_death.reason == "dispatched"
    finally:
        await agent.stop()
        await game.stop()


def test_topic_tag_prompt_and_tool_schema_omit_inductive_example_phrase(prompts: Any) -> None:
    """规划器提示词与 reply 工具的 topic_tag 说明保持中性开放描述，不含诱发词「女仆妖精」。"""
    rendered = prompts.render(
        "amaidesu_planner_react",
        bot_name="麦麦",
        personality="活泼",
        behavior_style="自然",
        boundaries_rule="",
        inside_jokes="",
        game_rules="",
        social_fact_step="",
    )
    assert "女仆妖精" not in rendered
    tool_spec = build_reply_tool_spec()
    topic_tag_desc = str(tool_spec.parameters_schema["properties"]["topic_tag"]["description"])
    assert "女仆妖精" not in topic_tag_desc


async def test_death_purges_pre_death_commentary_without_blocking_mouth_or_post_death(prompts: Any) -> None:
    """P2-5 回归：死亡拦截死前在途/过时普通解说并清理队列中死前待播解说，不阻塞 mouth 急报与死后新解说。"""
    clock = FakeClock()
    bus = EventBus()
    emitted_speeches: List[StreamerSpeechPayload] = []
    dropped_events: List[UtteranceDroppedPayload] = []

    async def _on_speech(_name: str, payload: StreamerSpeechPayload, _src: str) -> None:
        emitted_speeches.append(payload)

    async def _on_dropped(_name: str, payload: UtteranceDroppedPayload, _src: str) -> None:
        dropped_events.append(payload)

    bus.on(CoreEvents.STREAMER_SPEECH, _on_speech, model_class=StreamerSpeechPayload)
    bus.on(CoreEvents.TTS_UTTERANCE_DROPPED, _on_dropped, model_class=UtteranceDroppedPayload)

    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    # 可控 TTS：先锁住第一条观众回复，让死前普通解说停留在队列里等待合成
    tts_first_entered = asyncio.Event()
    tts_release = asyncio.Event()
    tts_spoken: List[str] = []

    class _GateTTSEngine:
        async def handle_speech(
            self,
            text: str,
            utterance_id: Optional[str] = None,
            emotion: Optional[str] = None,
            emotion_intensity: Optional[float] = None,
        ) -> None:
            del emotion, emotion_intensity
            if text == "先回答一下观众问题":
                tts_first_entered.set()
                await tts_release.wait()
            tts_spoken.append(text)
            del utterance_id

    # 可控 Replier：可在润色期间暂停以模拟死前解说正在润色时收到 GAME_BODY_DIED
    gen_entered = asyncio.Event()
    gen_release = asyncio.Event()
    pause_next_gen = {"active": False}

    class _PausableReplier:
        def budget_for(self, mode: str, *, has_target: bool) -> int:
            del mode, has_target
            return 60

        async def generate(self, **kwargs: Any) -> Dict[str, Any]:
            plan = kwargs["plan"]
            if pause_next_gen["active"]:
                pause_next_gen["active"] = False
                gen_entered.set()
                await gen_release.wait()
            return {"speech": f"口播：{plan.topic_summary}", "llm_request_id": "req_death_guard"}

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {
            "rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id,
            "game_lead_commentary_min_interval_ms": 8_000,
        },
        prompt=prompts,
        replier=_PausableReplier(),
        round_executor=FakeRoundExecutor(),
        event_bus=bus,
        lead_coordinator=lead_coord,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        tts_engine=_GateTTSEngine(),
        speech_config={"enabled": True, "wait_playback": False, "max_queue": 6},
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=922, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True

        # 场景 1：先占住播放工位，再排入一条死前普通解说（停在队列等待合成），同时再发起一条正在润色的死前普通解说
        await agent.speech.dispatch(
            {"speech": "先回答一下观众问题", "emotion": {"name": "happy", "intensity": 0.5}},
            round_id="viewer_blocking",
            priority=SPEECH_PRIORITY_AUDIENCE,
            source="planner",
        )
        await asyncio.wait_for(tts_first_entered.wait(), timeout=2.0)

        ack_queued = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(
                game=game.name,
                summary="死前排队中的旧解说",
                urgency="normal",
                round_id="r_die_1",
                timestamp_ms=clock(),
            ),
        )
        assert ack_queued.spoken is True

        # 再发起一条跨轮普通解说，停在 Replier 润色阶段（复现 #198 死前生成、死后才出口）
        clock.advance(9_000)
        pause_next_gen["active"] = True
        inflight_task = asyncio.create_task(
            lead_coord.submit_commentary(
                game.name,
                CommentaryRequest(
                    game=game.name,
                    summary="血就剩小半，先爬出来再说",
                    urgency="normal",
                    round_id="r_die_2",
                    timestamp_ms=clock(),
                ),
            )
        )
        await asyncio.wait_for(gen_entered.wait(), timeout=2.0)

        # 此时角色岩浆死亡！
        clock.advance(2_000)
        death_ts = clock()
        await bus.emit(
            CoreEvents.GAME_BODY_DIED,
            BodyEventPayload(
                game=game.name,
                kind="died",
                summary="掉进岩浆没了",
                intentional=False,
                timestamp_ms=death_ts,
            ),
            source="test",
        )
        await bus.wait_until_drained()

        # 放行正在润色的死前解说：应因死亡代际号不匹配被直接拦截不出口
        gen_release.set()
        ack_inflight = await asyncio.wait_for(inflight_task, timeout=2.0)
        assert ack_inflight.accepted is True and ack_inflight.spoken is False
        assert ack_inflight.reason == "stale_before_death"

        # 场景 2：迟到的、时间戳早于死亡时刻的普通解说同样被拦截
        ack_late_pre_death = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(
                game=game.name,
                summary="死前就写好但晚到的解说",
                urgency="normal",
                round_id="r_die_3",
                timestamp_ms=death_ts - 500,
            ),
        )
        assert ack_late_pre_death.accepted is True and ack_late_pre_death.spoken is False
        assert ack_late_pre_death.reason == "stale_before_death"

        # 场景 3：模拟 mouth 发出死亡急报，随即放开前一句 TTS 闸门（零真实等待）验证 mouth 急报不被死亡清理阻断并真实播出
        mouth_task = asyncio.create_task(
            agent.speech.dispatch_reaction(
                "哎呀人就没了！",
                emotion="scared",
                emotion_intensity=0.8,
                wait_ms=2_000,
                priority=SPEECH_PRIORITY_EMERGENCY,
                allow_hard_interrupt=False,
            )
        )
        tts_release.set()
        mouth_uid = await asyncio.wait_for(mouth_task, timeout=2.0)
        assert mouth_uid is not None

        # 场景 4：死亡之后的新解说正常放行播报
        clock.advance(1_000)
        ack_post_death = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(
                game=game.name,
                summary="刚在营地复活，先看看装备还在不在",
                urgency="normal",
                round_id="r_die_2",
                timestamp_ms=clock(),
            ),
        )
        assert ack_post_death.spoken is True and ack_post_death.reason == "dispatched"

        # 等待队列排空：验证死前排队的旧解说被清理未播出、死前在途解说未出口、mouth 急报与死后新解说均正常播出
        assert await agent.speech.wait_idle(timeout_ms=2_000) is True
        await bus.wait_until_drained()

        assert "口播：死前排队中的旧解说" not in tts_spoken
        assert "口播：血就剩小半，先爬出来再说" not in tts_spoken
        assert "口播：死前就写好但晚到的解说" not in tts_spoken
        assert "哎呀人就没了！" in tts_spoken
        assert any("哎呀人就没了" in s.text and s.source == "mouth" for s in emitted_speeches)
        assert "口播：刚在营地复活，先看看装备还在不在" in tts_spoken
        assert any(d.reason == "death_stale_commentary" for d in dropped_events)
        assert all("血就剩小半" not in s.text for s in emitted_speeches)
    finally:
        gen_release.set()
        tts_release.set()
        await agent.stop()
        await game.stop()


async def test_same_round_dedup_exempts_high_value_clarification_and_player_interaction_while_blocking_chatter(
    prompts: Any,
) -> None:
    """P2-5 回归：端到端验证同轮普通续说仍去重，而玩家互动/误拆澄清/放弃改道/故障定位与 correction=True 放行。"""
    clock = FakeClock()
    bus = EventBus()
    speech_events: List[StreamerSpeechPayload] = []

    async def _on_speech(_name: str, payload: StreamerSpeechPayload, _src: str) -> None:
        speech_events.append(payload)

    bus.on(CoreEvents.STREAMER_SPEECH, _on_speech, model_class=StreamerSpeechPayload)

    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    class _EchoReplier:
        def budget_for(self, mode: str, *, has_target: bool) -> int:
            del mode, has_target
            return 60

        async def generate(self, **kwargs: Any) -> Dict[str, Any]:
            plan = kwargs["plan"]
            return {"speech": f"说：{plan.topic_summary}", "llm_request_id": "req_exempt"}

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {
            "rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id,
            "game_lead_commentary_min_interval_ms": 8_000,
        },
        prompt=prompts,
        replier=_EchoReplier(),
        round_executor=FakeRoundExecutor(),
        event_bus=bus,
        lead_coordinator=lead_coord,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=923, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True

        # 1) 同轮首句正常播报
        ack1 = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(game=game.name, summary="先过去把车间屋顶的缺格补齐", round_id="r_exempt_1"),
        )
        assert ack1.spoken is True

        # 2) 同轮普通重复/续说唠叨：仍被同轮去重拦截
        clock.advance(2_000)
        ack_chatter = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(game=game.name, summary="手里木板够用再往上搭两块", round_id="r_exempt_1"),
        )
        assert ack_chatter.spoken is False and ack_chatter.reason == "same_round_deduped"

        # 3) 同轮玩家互动致谢（携带新 about_player，且即使在最小间隔内也立即放行）
        clock.advance(2_000)
        ack_thanks = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(
                game=game.name,
                summary="多谢同伴甲刚帮忙把梯子架到屋顶边上",
                about_player="同伴甲",
                round_id="r_exempt_1",
            ),
        )
        assert ack_thanks.spoken is True and ack_thanks.reason == "dispatched"

        # 4) 同轮误拆澄清/放弃补格/故障定位等实质转折：放行
        clock.advance(2_000)
        ack_clarify = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(
                game=game.name,
                summary="刚才误拆了旁边的传送带已经装回去了，这边空间卡死放弃补格先回仓库",
                round_id="r_exempt_1",
            ),
        )
        assert ack_clarify.spoken is True and ack_clarify.reason == "dispatched"

        # 5) 超过单轮普通豁免上限后普通解说再次受控拦截，但显式 correction=True 仍放行
        clock.advance(2_000)
        ack_capped = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(
                game=game.name,
                summary="定位到故障原因原来是转速不够",
                round_id="r_exempt_1",
            ),
        )
        assert ack_capped.spoken is False and ack_capped.reason == "same_round_deduped"

        ack_correction = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(
                game=game.name,
                summary="纠偏一下，其实是旁边离合器没开",
                correction=True,
                round_id="r_exempt_1",
            ),
        )
        assert ack_correction.spoken is True and ack_correction.reason == "dispatched"
        await bus.wait_until_drained()
        assert len(speech_events) == 4
    finally:
        await agent.stop()
        await game.stop()


async def test_game_commentary_blocks_when_not_live_and_after_live_ended(prompts: Any) -> None:
    """未开播或已下播时收到游戏实况解说须以 not_live 拦截，绝不调用 Replier。"""
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    replier_calls: List[Dict[str, Any]] = []

    class _SpyReplier:
        def budget_for(self, mode: str, *, has_target: bool) -> int:
            del mode, has_target
            return 30

        async def generate(self, **kwargs: Any) -> Dict[str, Any]:
            replier_calls.append(dict(kwargs))
            return {"speech": "不应播出", "llm_request_id": "req_unused"}

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {"rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id},
        prompt=prompts,
        replier=_SpyReplier(),
        round_executor=FakeRoundExecutor(),
        event_bus=bus,
        lead_coordinator=lead_coord,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        clock=clock,
    )
    manager.register(agent)
    await agent.start()
    try:
        # 1) 未开播前即便是游戏主控态，提交实况解说也被 not_live 拦截
        assert await lead_coord.request_game_lead(LeadHandoverContext(segment_title="pre-live"), target=game.name)
        ack_before = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(game=game.name, summary="开播前测试走动一下", urgency="high"),
        )
        assert ack_before.accepted is False and ack_before.spoken is False and ack_before.reason == "not_live"
        assert replier_calls == []

        # 2) 开播再下播（LIVE_ENDED）后同样彻底拦下迟到解说
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=925, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await bus.emit(
            CoreEvents.LIVE_ENDED,
            LiveEndedPayload(live_session_id=925, ended_at_ms=clock() + 10_000),
            source="test",
        )
        await bus.wait_until_drained()
        assert await lead_coord.request_game_lead(LeadHandoverContext(segment_title="post-end"), target=game.name)
        ack_after = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(game=game.name, summary="下播后滞留解说", urgency="high"),
        )
        assert ack_after.accepted is False and ack_after.spoken is False and ack_after.reason == "not_live"
        assert replier_calls == []
    finally:
        await agent.stop()
        await game.stop()
        await bus.cleanup()


# ---------------------------------------------------------------------------
# 准备下播：通知转发与交权门禁（直接驱动主播侧回调；事件由场次管理器发，此处
# 只验证主播 Agent 自身的镜像状态与协调器联动，与场次管理器测试分工）
# ---------------------------------------------------------------------------


async def test_game_commentary_infers_player_aliases_and_guards_misattribution(prompts: Any) -> None:
    """about_player 为空但 summary 提到活跃游戏同伴时自动注入别名保护；台词张冠李戴时清近期口播重试，仍错则安全丢弃。"""
    clock = FakeClock()
    bus = EventBus()
    speech_events: List[StreamerSpeechPayload] = []

    async def _capture_speech(_name: str, payload: StreamerSpeechPayload, _src: str) -> None:
        speech_events.append(payload)

    bus.on(CoreEvents.STREAMER_SPEECH, _capture_speech, model_class=StreamerSpeechPayload)

    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    class _TwoPlayersRepo:
        async def list_players(self, *, limit: int = 200) -> List[GamePlayer]:
            del limit
            return [
                GamePlayer(
                    id=1,
                    game=game.name,
                    uuid="uuid-alpha",
                    name="PlayerAlpha",
                    names=["PlayerAlpha"],
                    aliases=["阿法"],
                    first_seen_ms=100,
                    last_seen_ms=200,
                ),
                GamePlayer(
                    id=2,
                    game=game.name,
                    uuid="uuid-beta",
                    name="PlayerBeta",
                    names=["PlayerBeta"],
                    aliases=["乙宝"],
                    first_seen_ms=100,
                    last_seen_ms=250,
                ),
            ]

    llm_calls: List[Dict[str, Any]] = []
    canned = iter(
        [
            # 1) 场景 A：about_player=""，summary 提到 PlayerAlpha -> 自动推断并接受别称「阿法」
            Response(success=True, content="刚看到阿法把铁砧搬进工坊啦", request_id="req_infer_ok"),
            # 2) 场景 B：summary 提到 PlayerAlpha，首稿错说成无关玩家乙宝，解说通路内部纠偏重调后改回阿法
            Response(success=True, content="刚才乙宝帮忙送来了好多原木", request_id="req_misattr_1"),
            Response(success=True, content="刚才阿法帮忙送来了好多原木", request_id="req_misattr_retry_ok"),
            # 3) 场景 C：首稿与重试稿都错说成 PlayerBeta，重试仍错则安全丢弃不进 TTS
            Response(success=True, content="谢谢PlayerBeta今天帮着看家", request_id="req_still_wrong_1"),
            Response(success=True, content="谢谢乙宝今天帮着看家", request_id="req_still_wrong_2"),
        ]
    )

    class _ScriptedLLM:
        async def generate(self, messages: List[Dict[str, Any]], **kwargs: Any) -> Response:
            llm_calls.append({"user": messages[-1]["content"], **kwargs})
            return next(canned)

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {
            "rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id,
            "game_lead_commentary_min_interval_ms": 0,
        },
        prompt=prompts,
        replier=Replier(config={}, llm_service=_ScriptedLLM(), prompt_service=prompts),
        round_executor=FakeRoundExecutor(),
        event_bus=bus,
        lead_coordinator=lead_coord,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        game_player_repo=_TwoPlayersRepo(),
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=8501, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True

        # 场景 A：自动推断 summary 中的 PlayerAlpha
        ack1 = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(game=game.name, summary="看到 PlayerAlpha 在工坊摆铁砧", mood="happy"),
        )
        await bus.wait_until_drained()
        assert ack1.accepted is True and ack1.spoken is True
        assert len(llm_calls) == 1
        assert "PlayerAlpha" in llm_calls[0]["user"]

        # 场景 B：首稿误喊成乙宝 -> 解说通路内部隔绝近期口播重调纠偏后播出
        ack2 = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(game=game.name, summary="PlayerAlpha 往仓库送来几组原木", mood="happy"),
        )
        await bus.wait_until_drained()
        assert ack2.accepted is True and ack2.spoken is True
        assert len(llm_calls) == 3
        # 首调带最近口播防复读上下文；纠偏重调隔绝近期口播并强调准确称呼
        assert "刚看到阿法把铁砧搬进工坊啦" in llm_calls[1]["user"]
        assert "刚看到阿法把铁砧搬进工坊啦" not in llm_calls[2]["user"]
        assert "不要套用近期别的同伴名称" in llm_calls[2]["user"]
        assert [e.text for e in speech_events] == [
            "刚看到阿法把铁砧搬进工坊啦",
            "刚才阿法帮忙送来了好多原木",
        ]

        # 场景 C：重试后仍错叫成 PlayerBeta/乙宝 -> player_name_mismatch 拦截丢弃
        ack3 = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(
                game=game.name,
                summary="阿法在村口帮忙站岗",
                mood="happy",
                about_player="PlayerAlpha",
            ),
        )
        await bus.wait_until_drained()
        assert ack3.accepted is True and ack3.spoken is False
        assert ack3.reason == "player_name_mismatch"
        assert len(llm_calls) == 5
        assert len(speech_events) == 2
    finally:
        await agent.stop()
        await bus.cleanup()
