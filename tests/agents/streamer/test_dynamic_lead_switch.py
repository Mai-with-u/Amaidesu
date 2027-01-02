"""动态主从：交权、收权与流程单联动。

覆盖自动随开播/流程单模式/下播的切权、游戏不可用降级与恢复交回、
交权简报组装、周期巡检、streamer_only 回退、流程单变更与收尾冻结。
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agents.streamer.config import StreamerProactiveConfig
from src.agents.streamer.delegation_workbench import PLANNER_CALL_SOURCE
from src.agents.streamer.proactive_trigger import ProactiveTrigger
from src.agents.streamer.room_state import RoomState
from src.agents.streamer.trigger_cause import TriggerKind
from src.modules.agents.control import DelegationCore, build_agent_control_provider
from src.modules.agents.lead import (
    CommentaryRequest,
    LeadCoordinator,
    LeadHandoverContext,
)
from src.modules.agents.manager import AgentManager
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.core import CoreStartupPayload
from src.modules.events.payloads.game_chat import GameChatPayload
from src.modules.events.payloads.live import LiveEndedPayload, LiveStartedPayload, WrapupStatePayload
from src.modules.events.payloads.rundown import RundownChangedPayload
from src.modules.events.payloads.speech import StreamerSpeechPayload
from src.modules.llm.payload import Response, ToolCall
from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.models.rundown import GAME_OPENING_TALK_RUNDOWN, Rundown, RundownSegment
from src.modules.storage.models.social_facts import SocialFact
from src.modules.tools.models import ToolInvocation
from src.modules.tools.registry import ToolRegistry
from src.modules.tools.tasks import TASK_QUEUED, TaskRecords
from tests.agents.streamer.helpers import (
    ActiveSessionStub,
    FakeAutonomousGameAgent,
    FakeGameToolProvider,
    FakeRoundExecutor,
    FakeRundownRepo,
    FakeSocialFactRepo,
    RecordingReplier,
    enter_game_lead_via_rundown,
    make_streamer_agent,
    make_streamer_lead_env,
    start_streamer_lead_env,
    stop_streamer_lead_env,
)
from tests.helpers import FakeClock


async def test_auto_lead_switch_follows_live_and_rundown_modes(prompts: Any) -> None:
    """开播在 talk 环节保持主播主控；切 play 自动交权；切回 talk 与下播自动收权并记录收尾摘要。"""
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True, yield_summary="刚修好风车并放好工具箱")
    manager.register(game)
    await game.start()

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    round_exec = FakeRoundExecutor(result={"speech": "大家晚安呀"})
    agent = make_streamer_agent(
        {"rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id, "lead_mode": "dynamic"},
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
        # 1) 未开播：始终保持主播主控
        assert lead_coord.mode == "streamer"
        assert not agent.is_game_lead_active

        # 2) 开播（opening_talk 为 talk 模式）：不交权给游戏
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=101, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        assert lead_coord.mode == "streamer"
        assert game.enter_contexts == []

        # 3) 流程单切入 main_play（play 模式）：自动交权给就绪游戏 Agent
        ok, _, _ = await agent.rundown_control("next", now_ms=clock())
        assert ok is True
        assert lead_coord.mode == "game"
        assert lead_coord.active_lead_agent == "adventure"
        assert agent.is_game_lead_active is True
        assert len(game.enter_contexts) == 1
        assert game.enter_contexts[0].segment_id == "main_play"

        # 4) 流程单切入 closing（talk 模式）：自动收回主播主控并把收尾摘要写入近况
        ok, _, _ = await agent.rundown_control("next", now_ms=clock())
        assert ok is True
        assert lead_coord.mode == "streamer"
        assert not agent.is_game_lead_active
        assert game.yield_reasons == ["rundown_changed"]

        # 验证收尾摘要已写入待落时间线的游戏近况，主播下一窗衔接可见
        window_batch = agent._scope.drain_window()
        assert any("刚修好风车并放好工具箱" in line for line in window_batch.events)

        # 5) 再次切回 main_play 后下播：道别轮执行前先收回游戏主控，摘要落入近况
        ok, _, _ = await agent.rundown_control("goto", segment_id="main_play", now_ms=clock())
        assert ok is True
        assert lead_coord.is_game_lead is True

        game.yield_summary = "收工前把矿车停回了车站"
        await bus.emit(
            CoreEvents.LIVE_ENDED,
            LiveEndedPayload(live_session_id=101, kind="live", ended_at_ms=clock(), duration_ms=600_000),
            source="test",
        )
        await bus.wait_until_drained()
        assert lead_coord.mode == "streamer"
        assert "live_ended" in game.yield_reasons
        assert any(call["trigger_cause"].kind is TriggerKind.SIGNOFF for call in round_exec.calls)
    finally:
        await agent.stop()
        await game.stop()


# ---------------------------------------------------------------------------
# 2. 游戏不可用被动降级回主播并唤醒圆场 + 恢复后自动交回
# ---------------------------------------------------------------------------


class SignalRoundExecutor(FakeRoundExecutor):
    """决策轮执行器替身：proactive GAME 轮进入时置位 ``signal`` 事件（供等待后台圆场轮落完）。"""

    def __init__(self, result: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(result=result)
        self.signal = asyncio.Event()

    async def execute(self, batch: List[Any], **kwargs: Any) -> Dict[str, Any]:
        res = await super().execute(batch, **kwargs)
        cause = kwargs.get("trigger_cause")
        if kwargs.get("proactive") and cause is not None and cause.kind is TriggerKind.GAME:
            self.signal.set()
        return res


async def test_game_unavailable_falls_back_to_streamer_wakes_round_and_recovers(prompts: Any) -> None:
    """游戏断连触发 notify_agent_unavailable 后立即降级回主播、记近况并唤醒圆场；恢复就绪后再交回。"""
    round_exec = SignalRoundExecutor(result={"speech": "呀游戏掉线了，先聊两句等重连！"})
    env = make_streamer_lead_env(
        prompts,
        game=FakeAutonomousGameAgent(ready=True, yield_summary="矿洞断连前刚采完铁矿"),
        sections={"proactive": {"enabled": True}},
        round_executor=round_exec,
    )
    await start_streamer_lead_env(env)
    clock, bus, game, lead_coord, agent = env.clock, env.bus, env.game, env.lead_coord, env.agent

    try:
        await enter_game_lead_via_rundown(env, live_session_id=102)

        # 游戏断连不可用 -> 被动降级回主播
        game.ready = False
        await lead_coord.notify_agent_unavailable("adventure", reason="game_unavailable")
        await bus.wait_until_drained()

        assert lead_coord.mode == "streamer"
        # 验证降级提示与收尾摘要写入近况，且立即唤醒主播决策圆场（等待后台 flush_loop 落完该轮）
        await asyncio.wait_for(round_exec.signal.wait(), timeout=2.0)
        assert any(call["proactive"] and call["trigger_cause"].kind is TriggerKind.GAME for call in round_exec.calls)
        # 恢复就绪后经同步入口自动交回游戏主控
        game.ready = True
        clock.advance(10_000)
        await agent.sync_lead_mode(reason="periodic_sync")
        assert lead_coord.is_game_lead is True
        assert lead_coord.active_lead_agent == "adventure"
    finally:
        await stop_streamer_lead_env(env)


async def test_silent_unready_game_lead_reclaimed_by_sync_and_periodic_check(prompts: Any) -> None:
    """主控游戏静默变为不可用（ready 为空且未自报）时，状态同步与周期巡检均应兜底降级回主播并唤醒圆场。"""
    round_exec = SignalRoundExecutor(result={"speech": "好像掉线了，先聊两句等回来！"})
    env = make_streamer_lead_env(
        prompts,
        game=FakeAutonomousGameAgent(ready=True, yield_summary="静默掉线前停在城门外"),
        sections={"proactive": {"enabled": True}},
        round_executor=round_exec,
    )
    await start_streamer_lead_env(env)
    _, bus, game, lead_coord, agent = env.clock, env.bus, env.game, env.lead_coord, env.agent

    try:
        await enter_game_lead_via_rundown(env, live_session_id=103)

        # 路径一：主控游戏静默不再就绪，显式状态同步立即兜底上报不可用并降级圆场
        game.ready = False
        await agent.sync_lead_mode(reason="manual_sync")
        await bus.wait_until_drained()
        assert lead_coord.mode == "streamer"
        assert lead_coord.snapshot().reason == "game_unavailable"
        await asyncio.wait_for(round_exec.signal.wait(), timeout=2.0)

        # 恢复就绪并重新进入游戏主控
        game.ready = True
        round_exec.signal.clear()
        await agent.sync_lead_mode(reason="manual_sync")
        assert lead_coord.is_game_lead is True

        # 路径二：再次静默不再就绪且不手动调用同步，由后台周期巡检自动兜底收权并唤醒主播圆场
        game.ready = False
        await asyncio.wait_for(round_exec.signal.wait(), timeout=2.0)
        assert lead_coord.mode == "streamer"
        assert lead_coord.snapshot().reason == "game_unavailable"
    finally:
        await stop_streamer_lead_env(env)


# ---------------------------------------------------------------------------
# 3. 交权简报（LeadHandoverContext）组装
# ---------------------------------------------------------------------------


async def test_handover_context_assembles_rundown_save_memory_notes_and_recent_3_speeches(prompts: Any) -> None:
    """交权简报包含流程单环节、目标游戏存档名、该游戏社交事实简报、待处理运营备忘与最近 3 句台词。"""
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    registry = ToolRegistry()
    game_provider = FakeGameToolProvider(game_name="adventure", save_name="星海二周目")
    registry.register_provider(game_provider)

    social_repo = FakeSocialFactRepo(
        [
            SocialFact(
                id=1,
                game="adventure",
                save_id="save_star",
                kind="sharing",
                text="和同伴小周约好共用北边仓库",
                quote="北边仓库大家一起用",
                created_at_ms=clock() - 60_000,
                updated_at_ms=clock() - 60_000,
            ),
            SocialFact(
                id=2,
                game="other_game",
                save_id="other_save",
                kind="sharing",
                text="别的游戏的事实不应混入",
                quote="别的游戏",
                created_at_ms=clock() - 60_000,
                updated_at_ms=clock() - 60_000,
            ),
        ]
    )

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    session_mgr = ActiveSessionStub(active_pk=201)
    agent = make_streamer_agent(
        {"rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id},
        prompt=prompts,
        event_bus=bus,
        tool_registry=registry,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        social_fact_repo=social_repo,
        session_manager=session_mgr,
        round_executor=FakeRoundExecutor(),
        lead_coordinator=lead_coord,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=201, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()

        # 写入运营备注与 4 句口播（交权简报应保留最近 3 句）
        assert agent.receive_prompt(content="今晚重点修好风车别跑太远", source="operator") is True
        for line in ("第一句旧台词", "第二句开场白", "第三句聊风车", "第四句准备进游戏"):
            await agent.speech.dispatch({"speech": line, "emotion": {"name": "happy", "intensity": 0.5}})

        # 切到 main_play 触发自动交权并校验简报内容
        ok, _, _ = await agent.rundown_control("next", now_ms=clock())
        assert ok is True
        assert len(game.enter_contexts) == 1
        ctx = game.enter_contexts[0]
        assert ctx.segment_id == "main_play"
        assert ctx.segment_title == "主线游玩推进"
        assert "边玩游戏" in ctx.segment_goal
        assert ctx.expected_ms == 3_600_000
        assert ctx.save_name == "星海二周目"
        assert "和同伴小周约好共用北边仓库" in ctx.memory_brief
        assert "别的游戏的事实不应混入" not in ctx.memory_brief
        assert ctx.operator_notes == ["今晚重点修好风车别跑太远"]
        assert ctx.recent_speech == ["第二句开场白", "第三句聊风车", "第四句准备进游戏"]
    finally:
        await agent.stop()
        await game.stop()


# ---------------------------------------------------------------------------
# 4. 游戏主控态停用高频自主找话 + 低频冷场兜底 + 兜底轮零游戏工具
# ---------------------------------------------------------------------------


def test_proactive_trigger_skips_rundown_ready_and_uses_idle_fallback_in_game_lead() -> None:
    """游戏主控态跳过高频 rundown_ready，仅连续无声满 game_lead_idle_fallback_ms 才触发冷场兜底。"""
    trigger = ProactiveTrigger(
        StreamerProactiveConfig(enabled=True, rundown_ready_interval_ms=15_000, rundown_think_lead_ms=5_000),
        game_lead_idle_fallback_ms=50_000,
        game_lead_self_wake_ms=0,
    )
    room = RoomState()
    t0 = 1_000_000
    room.record_speech(t0)

    # 20s / 49.999s：主播主控态早已满足 rundown_ready，但游戏主控态严格静默不抢话
    assert trigger.should_trigger(room, t0 + 20_000, rundown_ready=True, in_game_lead=False) is TriggerKind.RUNDOWN
    assert trigger.should_trigger(room, t0 + 20_000, rundown_ready=True, in_game_lead=True) is None
    assert trigger.should_trigger(room, t0 + 49_999, rundown_ready=True, in_game_lead=True) is None

    # 观众弹幕攒批期间优先让路给弹幕
    assert (
        trigger.should_trigger(
            room,
            t0 + 50_000,
            rundown_ready=True,
            in_game_lead=True,
            viewer_waiting_since_ms=t0 + 49_000,
        )
        is None
    )

    # 连续无声满 50s 且无攒批弹幕 -> 触发低频冷场兜底
    assert (
        trigger.should_trigger(room, t0 + 50_000, rundown_ready=True, in_game_lead=True)
        is TriggerKind.GAME_LEAD_IDLE_FALLBACK
    )
    assert trigger.should_pace_speech(TriggerKind.GAME_LEAD_IDLE_FALLBACK) is False

    # 若任意出口（解说/即时反应/观众回复）出声更新 last_speech_ms -> 立刻复位冷场兜底计时
    room.record_speech(t0 + 45_000)
    assert trigger.should_trigger(room, t0 + 80_000, rundown_ready=True, in_game_lead=True) is None
    assert (
        trigger.should_trigger(room, t0 + 95_000, rundown_ready=True, in_game_lead=True)
        is TriggerKind.GAME_LEAD_IDLE_FALLBACK
    )

    # 沉默轮后进入冷场冷却，防每 tick 空跑
    trigger.record_silent_round(t0 + 95_000)
    assert trigger.should_trigger(room, t0 + 120_000, rundown_ready=True, in_game_lead=True) is None
    assert (
        trigger.should_trigger(room, t0 + 145_000, rundown_ready=True, in_game_lead=True)
        is TriggerKind.GAME_LEAD_IDLE_FALLBACK
    )


async def test_streamer_only_mode_disables_handover_completely(prompts: Any) -> None:
    """lead_mode='streamer_only' 时同步禁用协调器，进入 play 环节仍保持传统主播主控。"""
    env = make_streamer_lead_env(prompts, sections={"lead_mode": "streamer_only"})
    await start_streamer_lead_env(env)
    clock, bus, game, lead_coord, agent = env.clock, env.bus, env.game, env.lead_coord, env.agent

    try:
        assert lead_coord.enabled is False
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=501, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.mode == "streamer"
        assert not agent.is_game_lead_active
        assert game.enter_contexts == []

        # 主播主控态下收到玩家游戏公屏照常置位唤醒信号（传统委派链路完全回退）
        await bus.emit(
            CoreEvents.GAME_CHAT_RECEIVED,
            GameChatPayload(
                game="adventure",
                kind="player",
                sender="同伴乙",
                sender_id="uuid-b",
                sender_online=True,
                content="帮我看下炉子",
                timestamp_ms=clock(),
            ),
            source="test",
        )
        await bus.wait_until_drained()
        assert agent._proactive_signals.game_pending is True
    finally:
        await stop_streamer_lead_env(env)


async def test_lead_ready_listener_respects_all_streamer_gates(prompts: Any) -> None:
    """候选游戏触发 notify_agent_ready 时，主播侧严守未开播/talk 环节/人工覆盖门禁，满足条件即零等待交权。"""
    env = make_streamer_lead_env(prompts, sections={"lead_mode": "dynamic"}, game=FakeAutonomousGameAgent(ready=False))
    await start_streamer_lead_env(env)
    clock, bus, game, lead_coord, agent = env.clock, env.bus, env.game, env.lead_coord, env.agent

    try:
        # 1) 未开播时收到就绪通知：不交权
        game.ready = True
        await lead_coord.notify_agent_ready("adventure", reason="mcp_reconnected")
        assert lead_coord.mode == "streamer"

        # 2) 开播处于 opening_talk（talk 模式）：收到就绪通知仍不交权
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=702, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await lead_coord.notify_agent_ready("adventure", reason="live_started")
        assert lead_coord.mode == "streamer"

        # 3) 切到 main_play 但先设游戏未就绪，再设人工覆盖锁定 streamer -> 就绪通知被 override 拦下
        game.ready = False
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.mode == "streamer"
        await lead_coord.set_override("streamer", reason="manual_override")
        game.ready = True
        await lead_coord.notify_agent_ready("adventure", reason="mcp_reconnected")
        assert lead_coord.mode == "streamer"

        # 4) 解除覆盖恢复 auto 后再收到 mcp_reconnected 就绪通知 -> 立即零等待交权
        await lead_coord.set_override("auto", reason="manual_override")
        await lead_coord.notify_agent_ready("adventure", reason="mcp_reconnected")
        assert lead_coord.mode == "game"
        assert lead_coord.active_lead_agent == "adventure"
        assert lead_coord.snapshot().reason == "mcp_reconnected"
    finally:
        await stop_streamer_lead_env(env)


# ---------------------------------------------------------------------------
# 游戏主控态独立轻量进房秒迎通道（合批、零 Planner、精准核销、取消保护）
# ---------------------------------------------------------------------------


async def test_periodic_lead_sync_waits_for_live_start_and_preserves_game_lead_entered_ms(prompts: Any) -> None:
    """开播回调等待记忆摘要刷新期间，周期巡检绝不抢跑交权；且若已处合法主控则不清空进入锚点。"""
    brief_entered = asyncio.Event()
    release_brief = asyncio.Event()

    class _GatedArchiveRepo:
        async def get_last_archived_session_id(self, **_kwargs: Any) -> Optional[int]:
            return None

        async def list_latest_snapshot(self, **_kwargs: Any) -> List[Any]:
            return []

    class _EmptyCommitmentsRepo:
        async def list_commitments(self, **_kwargs: Any) -> List[Any]:
            brief_entered.set()
            await release_brief.wait()
            return []

    play_first_rundown = Rundown(
        rundown_id="play_first",
        title="直接开玩流程单",
        segments=[
            RundownSegment(
                id="play_1",
                title="第一段游玩",
                task_description="直接进世界建营地",
                expected_ms=1_800_000,
                mode="play",
            )
        ],
    )

    env = make_streamer_lead_env(
        prompts,
        rundown=play_first_rundown,
        sections={"lead_mode": "dynamic"},
        agent_kwargs={"archive_repo": _GatedArchiveRepo(), "commitments_repo": _EmptyCommitmentsRepo()},
    )
    clock, bus, game, lead_coord, agent = env.clock, env.bus, env.game, env.lead_coord, env.agent
    await start_streamer_lead_env(env)

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=802, kind="live", started_at_ms=clock()),
            source="test",
        )
        await asyncio.wait_for(brief_entered.wait(), timeout=2.0)

        # 开播初始化仍卡在 _refresh_memory_brief 期间：周期巡检必须早退，绝不抢跑交权
        await agent._maybe_periodic_lead_sync()
        assert lead_coord.mode == "streamer"
        assert game.enter_contexts == []

        # 放行简报刷新后，由 _on_live_started 末尾统一完成首次交权并记录进入锚点
        release_brief.set()
        await bus.wait_until_drained()
        assert lead_coord.is_game_lead is True
        assert agent._game_lead_entered_ms == clock()

        # 若已在合法游戏主控下再次经历开播续播回调，不得把有效进入锚点抹为 None
        anchor_before = agent._game_lead_entered_ms
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=802, kind="live", started_at_ms=clock(), resumed=True),
            source="test",
        )
        await bus.wait_until_drained()
        assert agent._game_lead_entered_ms == anchor_before
    finally:
        release_brief.set()
        await stop_streamer_lead_env(env)


async def test_rundown_change_in_game_lead_publishes_update_and_skips_redundant_proactive_wake(prompts: Any) -> None:
    """game_lead 下切到非 talk 环节或续时，向主控游戏同步最新环节且不再置位 rundown_pending 唤醒 Planner；切 talk 照常收权唤醒。"""
    multi_play_rundown = Rundown(
        rundown_id="multi_play",
        title="多游玩段流程单",
        segments=[
            RundownSegment(
                id="play_1", title="建营地", task_description="搭好木屋与仓库", expected_ms=1_800_000, mode="play"
            ),
            RundownSegment(
                id="play_2", title="下矿探险", task_description="采铁矿并找钻石", expected_ms=2_400_000, mode="play"
            ),
            RundownSegment(
                id="closing_talk",
                title="收尾闲聊",
                task_description="总结今天进展并道别",
                expected_ms=600_000,
                mode="talk",
            ),
        ],
    )

    env = make_streamer_lead_env(
        prompts,
        rundown=multi_play_rundown,
        sections={"lead_mode": "dynamic", "proactive": {"enabled": True}},
    )
    await start_streamer_lead_env(env)
    clock, bus, game, lead_coord, agent, round_exec = (
        env.clock,
        env.bus,
        env.game,
        env.lead_coord,
        env.agent,
        env.round_executor,
    )

    try:
        await enter_game_lead_via_rundown(env, live_session_id=803)
        assert agent._proactive_signals.rundown_pending is False

        # 在 game_lead 下从 play_1 切到 play_2：同步新环节给主控游戏侧，且绝不置位 rundown_pending 触发冗余唤醒
        ok, _, _ = await agent.rundown_control("next", now_ms=clock())
        assert ok is True
        assert lead_coord.is_game_lead is True
        assert agent._proactive_signals.rundown_pending is False
        assert game.rundown_updates[-1] == ("play_2", "下矿探险", "采铁矿并找钻石", 2_400_000)

        # 在 game_lead 下续时（renew）：同样同步环节且不触发冗余 rundown_pending
        ok_renew, _, _ = await agent.rundown_control("renew", payload={"extra_ms": 600_000}, now_ms=clock())
        assert ok_renew is True
        assert agent._proactive_signals.rundown_pending is False
        assert game.rundown_updates[-1][0] == "play_2"

        # 切入 closing_talk（talk 模式）：收回主控并照常置位 rundown_pending 触发杂谈开场白
        ok_talk, _, _ = await agent.rundown_control("next", now_ms=clock())
        assert ok_talk is True
        assert lead_coord.mode == "streamer"
        # 切回主播态后，要么信号仍在待消费队列，要么后台 flush 已立即消费并触发 RUNDOWN 决策轮
        await bus.wait_until_drained()
        assert agent._proactive_signals.rundown_pending or any(
            call["trigger_cause"].kind is TriggerKind.RUNDOWN for call in round_exec.calls
        )
    finally:
        await stop_streamer_lead_env(env)


async def test_rundown_change_to_game_segment_without_game_lead_does_not_wake_streamer(prompts: Any) -> None:
    """开播竞态回归：运行时主控仍为主播（主控切换未完成）而流程单停在游戏段时，环节变更不置位主播发言信号（杜绝与游戏侧开场白同秒双白）。"""
    play_first_rundown = Rundown(
        rundown_id="play_first",
        title="游戏先行流程单",
        segments=[
            RundownSegment(
                id="play_1", title="建营地", task_description="搭好木屋与仓库", expected_ms=1_800_000, mode="play"
            ),
            RundownSegment(
                id="closing_talk",
                title="收尾闲聊",
                task_description="总结今天进展并道别",
                expected_ms=600_000,
                mode="talk",
            ),
        ],
    )

    env = make_streamer_lead_env(
        prompts,
        rundown=play_first_rundown,
        sections={"lead_mode": "dynamic", "proactive": {"enabled": True}},
    )
    await start_streamer_lead_env(env)
    clock, bus, lead_coord, agent, round_exec = (
        env.clock,
        env.bus,
        env.lead_coord,
        env.agent,
        env.round_executor,
    )

    try:
        await enter_game_lead_via_rundown(env, live_session_id=804)

        # 人为收回主控制造竞态窗口形态：运行时主控为主播、流程单停在游戏段
        # （等价于开播瞬间 rundown_changed 先于主控切换完成到达）
        await lead_coord.reclaim_streamer_lead(reason="manual")
        await bus.wait_until_drained()
        assert lead_coord.is_game_lead is False

        # 游戏段续时：不置位 rundown_pending（修复前该场景会置位并唤醒主播产开场白）
        ok, _, _ = await agent.rundown_control("renew", payload={"extra_ms": 600_000}, now_ms=clock())
        assert ok is True
        await bus.wait_until_drained()
        assert agent._proactive_signals.rundown_pending is False

        # 切到杂谈段：照常置位主播发言信号（或后台 flush 已直接消费触发 RUNDOWN 决策轮）
        ok_talk, _, _ = await agent.rundown_control("next", now_ms=clock())
        assert ok_talk is True
        await bus.wait_until_drained()
        assert agent._proactive_signals.rundown_pending or any(
            call["trigger_cause"].kind is TriggerKind.RUNDOWN for call in round_exec.calls
        )
    finally:
        await stop_streamer_lead_env(env)


# ---------------------------------------------------------------------------
# 实况解说自纠（correction=True）穿透 8s 防抖立即播报
# ---------------------------------------------------------------------------


async def test_memory_recall_registration_passes_lead_capable_agents_when_supported() -> None:
    """StreamerAgent 注册真实 memory_recall Provider 时动态传入 lead_capable_agents，向自主游戏暴露回忆工具（零硬编码游戏名）。"""
    clock = FakeClock()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    lead_coord = LeadCoordinator(manager, clock=clock)
    registry = ToolRegistry()

    class _DummyRepo:
        pass

    agent = make_streamer_agent(
        {},
        tool_registry=registry,
        lead_coordinator=lead_coord,
        chat_repo=_DummyRepo(),
        commitments_repo=_DummyRepo(),
        archive_repo=_DummyRepo(),
        round_executor=FakeRoundExecutor(),
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        adventure_tools = {spec.full_name for spec in registry.list_tools(for_agent="adventure")}
        streamer_tools = {spec.full_name for spec in registry.list_tools(for_agent="streamer")}
        other_tools = {spec.full_name for spec in registry.list_tools(for_agent="other_plain_game")}
        assert "memory_recall" in adventure_tools
        assert "memory_recall" in streamer_tools
        assert "memory_recall" not in other_tools
    finally:
        await agent.stop()
        await game.stop()


async def test_signoff_and_ended_state_blocks_rundown_control_mutations(prompts: Any) -> None:
    """下播后（not is_live / 收播道别态）经 ToolRegistry 调用 rundown_control 被只读闸拦截，零播后 rundown.changed。"""
    clock = FakeClock()
    bus = EventBus()
    registry = ToolRegistry()
    rundown_events: List[Any] = []

    async def _on_rundown_changed(_e: str, payload: Any, _s: str) -> None:
        rundown_events.append(payload)

    bus.on(CoreEvents.RUNDOWN_CHANGED, _on_rundown_changed, model_class=RundownChangedPayload)

    round_exec = FakeRoundExecutor()
    agent = make_streamer_agent(
        {"rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id, "proactive": {"enabled": True}},
        prompt=prompts,
        event_bus=bus,
        tool_registry=registry,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        round_executor=round_exec,
        clock=clock,
    )
    await agent.start()

    try:
        # 1) 开播前未直播态调用 rundown_control 被只读闸拦下
        pre_live = await registry.invoke(
            ToolInvocation(
                tool_name="rundown_control",
                arguments={"action": "next"},
                source="planner-react",
                invoking_agent="streamer",
            )
        )
        assert pre_live.structured_content["ok"] is False
        assert pre_live.structured_content["reason"] == "not_live_readonly"

        # 2) 开播进行中（跨过首段预期时长）可正常推进流程单
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=809, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        clock.advance(300_000)
        live_res = await registry.invoke(
            ToolInvocation(
                tool_name="rundown_control",
                arguments={"action": "next"},
                source="planner-react",
                invoking_agent="streamer",
            )
        )
        assert live_res.structured_content["ok"] is True
        await bus.wait_until_drained()

        # 3) 下播后（live.ended）所有写操作均被拦截，绝不产出播后 rundown.changed 事件
        await bus.emit(
            CoreEvents.LIVE_ENDED,
            LiveEndedPayload(live_session_id=809),
            source="test",
        )
        await bus.wait_until_drained()
        rundown_events.clear()

        for action, extra in [("next", {}), ("renew", {}), ("goto", {"segment_id": "closing"})]:
            post_res = await registry.invoke(
                ToolInvocation(
                    tool_name="rundown_control",
                    arguments={"action": action, **extra},
                    source="planner-react",
                    invoking_agent="streamer",
                )
            )
            assert post_res.structured_content["ok"] is False
            assert post_res.structured_content["reason"] == "not_live_readonly"
        await bus.wait_until_drained()
        assert rundown_events == []
    finally:
        await agent.stop()


async def test_lead_switch_clears_streamer_commentary_debounce_anchors(prompts: Any) -> None:
    """切入新游戏主控与收回主播主控时，主播侧同步清空同轮与短间隔防抖锚点，不串旧要点也不误拦同轮号。"""
    clock = FakeClock()
    bus = EventBus()

    class _SecondGameAgent(FakeAutonomousGameAgent):
        name = "builder"
        description = "第二款自主领航游戏代理"

    manager = AgentManager()
    game_a = FakeAutonomousGameAgent(ready=True)
    game_b = _SecondGameAgent(ready=True)
    manager.register(game_a)
    manager.register(game_b)
    await game_a.start()
    await game_b.start()

    replier = RecordingReplier(budget_with_target=60, budget_without_target=60)

    def _respond_broadcast(kwargs: Dict[str, Any]) -> Dict[str, Any]:
        plan = kwargs["plan"]
        return {"speech": f"播报：{plan.topic_summary}", "llm_request_id": f"req_sw_{len(replier.generate_calls)}"}

    replier.respond = _respond_broadcast

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {
            "rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id,
            "game_lead_commentary_min_interval_ms": 8_000,
        },
        prompt=prompts,
        replier=replier,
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
            LiveStartedPayload(live_session_id=810, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()

        # 进入甲游戏主控，建立主播侧同轮锚点与防抖缓冲
        assert (
            await lead_coord.request_game_lead(LeadHandoverContext(segment_id="main_play"), target="adventure")
            == "adventure"
        )
        await bus.wait_until_drained()

        ack_a1 = await lead_coord.submit_commentary(
            "adventure",
            CommentaryRequest(game="adventure", summary="甲号首轮探矿进展", urgency="normal", round_id="round_1"),
        )
        await bus.wait_until_drained()
        assert ack_a1.spoken is True and ack_a1.reason == "dispatched"

        clock.advance(2_000)
        ack_a2 = await lead_coord.submit_commentary(
            "adventure",
            CommentaryRequest(game="adventure", summary="甲号滞留缓冲旧要点", urgency="normal", round_id="round_2"),
        )
        assert ack_a2.accepted is True and ack_a2.spoken is False and ack_a2.reason == "throttled_recorded"

        # 切入乙游戏主控（payload.mode == "game"）：主播侧解说缓冲与全部防抖锚点同步清空
        assert (
            await lead_coord.request_game_lead(
                LeadHandoverContext(segment_id="main_play"), target="builder", reason="switch_game"
            )
            == "builder"
        )
        await bus.wait_until_drained()

        # 1) 切入乙游戏后发 high 解说：输入面干净，只带乙号本轮摘要，不带甲号被节流旧要点与过时流程单
        clock.advance(1_000)
        ack_b_high = await lead_coord.submit_commentary(
            "builder",
            CommentaryRequest(game="builder", summary="乙号突发高光时刻", urgency="high"),
        )
        await bus.wait_until_drained()
        assert ack_b_high.spoken is True
        assert replier.generate_calls[-1]["plan"].topic_summary == "乙号突发高光时刻"
        assert replier.generate_calls[-1]["state_facts"] == ""
        assert replier.generate_calls[-1]["rundown"] is None
        assert "甲号滞留缓冲旧要点" not in replier.generate_calls[-1]["plan"].topic_summary

        # 2) 同轮锚点已清：过最小间隔后乙游戏使用与甲游戏相同的 round_id="round_1" 不被误拦
        clock.advance(9_000)
        ack_b_same_round = await lead_coord.submit_commentary(
            "builder",
            CommentaryRequest(game="builder", summary="乙号同名轮次新解说", urgency="normal", round_id="round_1"),
        )
        await bus.wait_until_drained()
        assert ack_b_same_round.spoken is True and ack_b_same_round.reason == "dispatched"

        # 3) 短间隔重复摘要锚点已清：切回甲游戏后短间隔内提交相同摘要，走常规间隔防抖而非 same_round_deduped
        assert (
            await lead_coord.request_game_lead(
                LeadHandoverContext(segment_id="main_play"), target="adventure", reason="switch_back"
            )
            == "adventure"
        )
        await bus.wait_until_drained()
        clock.advance(1_000)
        ack_a_after_switch = await lead_coord.submit_commentary(
            "adventure",
            CommentaryRequest(game="adventure", summary="乙号同名轮次新解说", urgency="normal"),
        )
        assert ack_a_after_switch.accepted is True
        assert ack_a_after_switch.spoken is False
        assert ack_a_after_switch.reason == "throttled_recorded"

        # 4) 收回主播主控（payload.previous_lead != self.name）：清空全部防抖锚点
        clock.advance(9_000)
        ack_before_reclaim = await lead_coord.submit_commentary(
            "adventure",
            CommentaryRequest(
                game="adventure", summary="收权前正常播报", urgency="normal", round_id="round_before_reclaim"
            ),
        )
        await bus.wait_until_drained()
        assert ack_before_reclaim.spoken is True

        clock.advance(2_000)
        ack_buffered_before_reclaim = await lead_coord.submit_commentary(
            "adventure",
            CommentaryRequest(game="adventure", summary="收权前滞留要点", urgency="normal", round_id="round_buf"),
        )
        assert ack_buffered_before_reclaim.reason == "throttled_recorded"

        await lead_coord.reclaim_streamer_lead(reason="rundown_changed")
        await bus.wait_until_drained()
        assert agent._commentary_gate.last_commentary_round_id == ""
        assert agent._commentary_gate.last_commentary_summary == ""
        assert agent._commentary_gate.last_commentary_spoken_ms is None
    finally:
        await agent.stop()
        await game_a.stop()
        await game_b.stop()


async def test_live_start_in_progress_blocks_premature_sync_lead_and_proactive_round(prompts: Any) -> None:
    """开播初始化卡在记忆摘要刷新期间，流程单 begin 不得抢跑派发后台切权，且主动发言轮也不得抢跑触发。"""
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    registry = ToolRegistry()
    registry.register_provider(FakeGameToolProvider(game_name="adventure", save_name="二周目星海"))

    brief_entered = asyncio.Event()
    release_brief = asyncio.Event()

    class _GatedArchiveRepo:
        async def get_last_archived_session_id(self, **_kwargs: Any) -> Optional[int]:
            return None

        async def list_latest_snapshot(self, **_kwargs: Any) -> List[Any]:
            return []

    class _GatedCommitmentsRepo:
        async def list_commitments(self, **_kwargs: Any) -> List[Any]:
            brief_entered.set()
            await release_brief.wait()
            return []

    play_first_rundown = Rundown(
        rundown_id="play_first_race",
        title="游玩首段竞态单",
        segments=[
            RundownSegment(
                id="play_1",
                title="直接开玩",
                task_description="进存档继续修水车",
                expected_ms=1_800_000,
                mode="play",
                notes="先检查仓库库存",
            )
        ],
    )

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    round_exec = FakeRoundExecutor()
    agent = make_streamer_agent(
        {"rundown_id": play_first_rundown.rundown_id, "lead_mode": "dynamic", "proactive": {"enabled": True}},
        prompt=prompts,
        event_bus=bus,
        tool_registry=registry,
        rundown_repo=FakeRundownRepo(play_first_rundown),
        archive_repo=_GatedArchiveRepo(),
        commitments_repo=_GatedCommitmentsRepo(),
        round_executor=round_exec,
        lead_coordinator=lead_coord,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=901, kind="live", started_at_ms=clock()),
            source="test",
        )
        await asyncio.wait_for(brief_entered.wait(), timeout=2.0)

        # 开播回调此刻停在记忆摘要刷新的闸口（等待事件总线排空会连它一起等死锁，
        # 故此处不再 drained）：初始化未完期间绝不可提前交权，也不得抢跑主动发言
        assert lead_coord.mode == "streamer"
        assert game.enter_contexts == []
        assert await agent._evaluate_proactive_round() is False
        assert round_exec.calls == []

        # 放行记忆摘要刷新：由 _on_live_started 末尾一次性交权，且拿到存档名与环节备注
        release_brief.set()
        await bus.wait_until_drained()

        assert lead_coord.is_game_lead is True
        assert len(game.enter_contexts) == 1
        assert game.enter_contexts[0].save_name == "二周目星海"
        assert game.enter_contexts[0].segment_notes == "先检查仓库库存"
        assert game.enter_contexts[0].rundown_finished is False
        assert round_exec.calls == []
    finally:
        release_brief.set()
        await agent.stop()
        await game.stop()


async def test_rundown_ready_blocked_in_dynamic_play_segment_but_allowed_in_streamer_only(prompts: Any) -> None:
    """动态游戏主控的游玩段在未切权窗口内拦截 rundown_ready 防双开场白；streamer_only 游玩段照常允许。

    开播抑制窗关 0：本用例的主 subject 是 ready 信号按段类型与主控归属的门禁，不是
    场115 开场互斥线（窗内丢弃行为归 test_opening_planner_suppress.py）。
    """
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    # 故意设为未就绪，稳定复现“开播后处于游玩段但尚未完成向游戏交权（in_game_lead=False）”的窗口
    game = FakeAutonomousGameAgent(ready=False)
    manager.register(game)
    await game.start()

    play_first_rundown = Rundown(
        rundown_id="play_ready_gate",
        title="游玩首段门禁测试单",
        segments=[
            RundownSegment(id="play_1", title="主线游玩", task_description="建工坊", expected_ms=1_800_000, mode="play")
        ],
    )

    # 1) dynamic 模式：in_game_lead=False 且处于 play 段，rundown_ready 不抢跑唤醒主播 Planner
    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    dyn_exec = FakeRoundExecutor()
    dyn_agent = make_streamer_agent(
        {
            "rundown_id": play_first_rundown.rundown_id,
            "lead_mode": "dynamic",
            "proactive": {"enabled": True},
            "opening_planner_suppress_ms": 0,
        },
        prompt=prompts,
        event_bus=bus,
        rundown_repo=FakeRundownRepo(play_first_rundown),
        round_executor=dyn_exec,
        lead_coordinator=lead_coord,
        clock=clock,
    )
    manager.register(dyn_agent)
    await dyn_agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=902, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        assert lead_coord.is_game_lead is False
        assert await dyn_agent._evaluate_proactive_round() is False
        assert dyn_exec.calls == []
    finally:
        await dyn_agent.stop()

    # 2) streamer_only 模式：同样处于 play 段，主播自主承接，rundown_ready 照常唤醒
    solo_exec = FakeRoundExecutor()
    solo_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    solo_agent = make_streamer_agent(
        {
            "rundown_id": play_first_rundown.rundown_id,
            "lead_mode": "streamer_only",
            "proactive": {"enabled": True},
            "opening_planner_suppress_ms": 0,
        },
        prompt=prompts,
        event_bus=bus,
        rundown_repo=FakeRundownRepo(play_first_rundown),
        round_executor=solo_exec,
        lead_coordinator=solo_coord,
        clock=clock,
    )
    await solo_agent.start()
    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=903, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        assert await solo_agent._evaluate_proactive_round() is True
        assert any(call["trigger_cause"].kind is TriggerKind.RUNDOWN for call in solo_exec.calls)
    finally:
        await solo_agent.stop()
        await game.stop()


async def test_rundown_finish_and_segment_notes_sync_to_game_lead_and_handover(prompts: Any) -> None:
    """交权与切段透传 segment_notes，且流程单推进至 finish（无当前环节）时向游戏主控显式下发 rundown_finished=True。"""

    class _ExtendedAutonomousGame(FakeAutonomousGameAgent):
        def __init__(self) -> None:
            super().__init__(ready=True)
            self.ext_updates: List[Dict[str, Any]] = []

        def receive_rundown_update(
            self,
            *,
            segment_id: str = "",
            segment_title: str = "",
            segment_goal: str = "",
            expected_ms: int = 0,
            segment_notes: str = "",
            rundown_finished: bool = False,
        ) -> None:
            super().receive_rundown_update(
                segment_id=segment_id,
                segment_title=segment_title,
                segment_goal=segment_goal,
                expected_ms=expected_ms,
            )
            self.ext_updates.append(
                {
                    "segment_id": segment_id,
                    "segment_notes": segment_notes,
                    "rundown_finished": rundown_finished,
                }
            )

    game = _ExtendedAutonomousGame()
    two_play_rundown = Rundown(
        rundown_id="two_play_notes",
        title="带备注双游玩段单",
        segments=[
            RundownSegment(
                id="play_1",
                title="第一段",
                task_description="搭营地",
                expected_ms=1_200_000,
                mode="play",
                notes="营地靠河建",
            ),
            RundownSegment(
                id="play_2",
                title="第二段",
                task_description="下矿",
                expected_ms=1_200_000,
                mode="play",
                notes="优先找铁和红石",
            ),
        ],
    )

    env = make_streamer_lead_env(prompts, rundown=two_play_rundown, sections={"lead_mode": "dynamic"}, game=game)
    await start_streamer_lead_env(env)
    clock, _, lead_coord, agent = env.clock, env.bus, env.lead_coord, env.agent

    try:
        await enter_game_lead_via_rundown(env, live_session_id=904)
        assert game.enter_contexts[0].segment_notes == "营地靠河建"
        assert game.enter_contexts[0].rundown_finished is False

        # 切到第二段：同步 segment_notes 且 rundown_finished=False
        ok_mid, _, _ = await agent.rundown_control("next", now_ms=clock())
        assert ok_mid is True
        assert game.ext_updates[-1] == {
            "segment_id": "play_2",
            "segment_notes": "优先找铁和红石",
            "rundown_finished": False,
        }

        # 运营者手动在末段推进导致流程单 finish（segment is None）：显式发送 rundown_finished=True
        ok_fin, _, _ = await agent.rundown_control("next", now_ms=clock())
        assert ok_fin is True
        assert game.ext_updates[-1] == {
            "segment_id": "",
            "segment_notes": "",
            "rundown_finished": True,
        }

        # 流程单已结束后若重新交权（如收权再交权），LeadHandoverContext.rundown_finished 为 True
        await lead_coord.reclaim_streamer_lead(reason="manual")
        await agent.sync_lead_mode(reason="re_enter_after_finish")
        assert game.enter_contexts[-1].rundown_finished is True
    finally:
        await stop_streamer_lead_env(env)


async def test_rundown_replace_definition_deleting_current_segment_does_not_emit_finished(prompts: Any) -> None:
    """运营者经 replace_definition 删除当前环节（index=-1 且未结束）时，不向游戏主控误发 rundown_finished=True。"""

    class _RecordingGame(FakeAutonomousGameAgent):
        def __init__(self) -> None:
            super().__init__(ready=True)
            self.ext_updates: List[Dict[str, Any]] = []

        def receive_rundown_update(
            self,
            *,
            segment_id: str = "",
            segment_title: str = "",
            segment_goal: str = "",
            expected_ms: int = 0,
            segment_notes: str = "",
            rundown_finished: bool = False,
        ) -> None:
            super().receive_rundown_update(
                segment_id=segment_id,
                segment_title=segment_title,
                segment_goal=segment_goal,
                expected_ms=expected_ms,
            )
            self.ext_updates.append(
                {
                    "segment_id": segment_id,
                    "segment_notes": segment_notes,
                    "rundown_finished": rundown_finished,
                }
            )

    env = make_streamer_lead_env(
        prompts,
        rundown=Rundown(
            rundown_id="editable_play",
            title="可编辑游玩流程单",
            segments=[
                RundownSegment(
                    id="play_1", title="第一段", task_description="搭营地", expected_ms=1_200_000, mode="play"
                ),
                RundownSegment(
                    id="play_2", title="第二段", task_description="探矿", expected_ms=1_200_000, mode="play"
                ),
            ],
        ),
        sections={"lead_mode": "dynamic"},
        game=_RecordingGame(),
    )
    await start_streamer_lead_env(env)
    _, bus, game, _, agent = env.clock, env.bus, env.game, env.lead_coord, env.agent

    try:
        await enter_game_lead_via_rundown(env, live_session_id=906)
        assert game.ext_updates == []

        # 运营者编辑流程单并删除当前所在的 play_1：游标退回 index=-1、current_segment 为 None 但 is_finished 为 False
        edited_rundown = Rundown(
            rundown_id="editable_play",
            title="可编辑游玩流程单",
            segments=[
                RundownSegment(
                    id="play_2", title="第二段", task_description="探矿", expected_ms=1_200_000, mode="play"
                ),
            ],
        )
        ok, _, _ = await agent.apply_rundown_definition(edited_rundown.model_dump())
        assert ok is True
        await bus.wait_until_drained()
        assert agent.rundown_coordinator.current_segment() is None
        assert agent.rundown_coordinator.is_finished() is False
        # 绝不能向游戏主控误发 rundown_finished=True
        assert game.ext_updates == []
        assert agent._proactive_signals.rundown_pending is False
    finally:
        await stop_streamer_lead_env(env)


@pytest.mark.parametrize(
    "scenario",
    ["streamer_only", "override_streamer", "no_candidates", "no_coordinator"],
)
async def test_rundown_change_to_play_segment_wakes_streamer_when_streamer_owns_lead(
    prompts: Any,
    scenario: str,
) -> None:
    """归主播承接的场次切到非 talk 段时（streamer_only / override==streamer / 无自主候选 / 未装配协调器），置位 rundown_pending 触发开场白。

    开播抑制窗关 0：本用例的主 subject 是段类型与主控归属对 rundown 信号的分流，
    不是场115 开场互斥线（窗内丢弃行为归 test_opening_planner_suppress.py）。
    """
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game: Optional[FakeAutonomousGameAgent] = None

    if scenario in ("streamer_only", "override_streamer"):
        game = FakeAutonomousGameAgent(ready=True)
        manager.register(game)
        await game.start()

    mixed_rundown = Rundown(
        rundown_id=f"streamer_owned_{scenario}",
        title="主播承接游玩段流程单",
        segments=[
            RundownSegment(
                id="opening_talk", title="开场闲聊", task_description="打招呼", expected_ms=300_000, mode="talk"
            ),
            RundownSegment(
                id="play_1", title="自由游玩", task_description="一起探险", expected_ms=1_200_000, mode="play"
            ),
        ],
    )

    lead_coord = None if scenario == "no_coordinator" else LeadCoordinator(manager, event_bus=bus, clock=clock)
    if scenario == "override_streamer" and lead_coord is not None:
        await lead_coord.set_override("streamer")

    round_exec = FakeRoundExecutor()
    agent = make_streamer_agent(
        {
            "rundown_id": mixed_rundown.rundown_id,
            "lead_mode": "streamer_only" if scenario == "streamer_only" else "dynamic",
            "proactive": {"enabled": True},
            "opening_planner_suppress_ms": 0,
        },
        prompt=prompts,
        event_bus=bus,
        rundown_repo=FakeRundownRepo(mixed_rundown),
        round_executor=round_exec,
        lead_coordinator=lead_coord,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=907, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        # 消费开场 talk 段的信号，清空调用记录，聚焦验证切入 play 段的行为
        await agent._evaluate_proactive_round()
        round_exec.calls.clear()
        assert agent._proactive_signals.rundown_pending is False

        ok, _, _ = await agent.rundown_control("next", now_ms=clock())
        assert ok is True
        await bus.wait_until_drained()

        # 要么已置位 rundown_pending 等下一 tick 触发，要么后台循环已直接消费并产出 RUNDOWN 决策轮
        triggered_in_bg = any(call["trigger_cause"].kind is TriggerKind.RUNDOWN for call in round_exec.calls)
        if not triggered_in_bg:
            assert agent._proactive_signals.rundown_pending is True
            assert await agent._evaluate_proactive_round() is True
            assert any(call["trigger_cause"].kind is TriggerKind.RUNDOWN for call in round_exec.calls)
        if game is not None:
            assert game.rundown_updates == []
    finally:
        await agent.stop()
        if game is not None:
            await game.stop()


async def test_wrapup_forwards_notice_and_freezes_new_lead_handover(prompts: Any) -> None:
    """准备下播开始/取消各转发一条通知给当前主控游戏；期间不收权、也不向游戏新交主控权；取消后恢复评估。"""
    # 准备下播状态的只读镜像（事实源在 LiveSessionManager，本用例不经它发事件，
    # 由 _wrapup 助手按事件语义同步改镜像）
    session_mgr = ActiveSessionStub(active_pk=1, wrapup_active_pk=None)
    env = make_streamer_lead_env(
        prompts,
        sections={"lead_mode": "dynamic", "game_wrapup_announcement_wait_ms": 100},
        game=FakeAutonomousGameAgent(ready=True, yield_summary="收好了摊子"),
        round_executor=FakeRoundExecutor(result={"speech": "好，收尾开始"}),
        agent_kwargs={"session_manager": session_mgr},
    )
    await start_streamer_lead_env(env)
    clock, bus, game, lead_coord, agent = env.clock, env.bus, env.game, env.lead_coord, env.agent

    async def _wrapup(action: str) -> None:
        # 直接驱动主播侧回调：wrapup 事件发射会连正在收尾的派发任务一起等（wait_until_drained
        # 语义与直调不同，重排了交权时序）；事件由 LiveSessionManager 发（其状态位已有独立测试），
        # 本用例只关心主播 Agent 收到事件后的门禁与协调器联动；镜像随事件语义同步
        session_mgr.wrapup_active_pk = 1
        await agent._on_wrapup_started(
            "live.wrapup.started", WrapupStatePayload(live_session_id=1, action=action), "test"
        )

    try:
        # 开播（talk）保持主播主控；切 play 自动交权
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=1, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        ok, _, _ = await agent.rundown_control("next", now_ms=clock())
        assert ok is True and lead_coord.mode == "game"
        enters_after_handover = len(game.enter_contexts)

        # 准备下播开始：通知送达当前主控游戏；已在主控的不收权
        await _wrapup("started")
        await bus.wait_until_drained()
        assert game.wrapup_notices == [False]
        assert lead_coord.mode == "game", "已在游戏主控的不收权（它在收尾）"

        # 期间回到主播主控后，不向游戏新交主控权
        await lead_coord.reclaim_streamer_lead(reason="wrapup_freeze_probe")
        await agent.sync_lead_mode(reason="manual_sync")
        assert lead_coord.mode == "streamer", "准备下播中不向游戏新交主控权"
        assert len(game.enter_contexts) == enters_after_handover

        # 取消准备下播：此刻主播主控，取消通知无主控游戏可投（返回 False 不投递）；
        # 恢复正常评估后重新交权
        session_mgr.wrapup_active_pk = None
        await agent._on_wrapup_cancelled(
            "live.wrapup.cancelled", WrapupStatePayload(live_session_id=1, action="cancelled"), "test"
        )
        await bus.wait_until_drained()
        assert game.wrapup_notices == [False], "取消通知只投当前主控游戏，主播主控态不投"
        await agent.sync_lead_mode(reason="manual_sync")
        assert lead_coord.mode == "game", "取消准备下播后恢复正常交权评估"
        assert len(game.enter_contexts) == enters_after_handover + 1

        # 再走一轮进入/取消（此刻游戏主控）：取消通知送达当前主控游戏
        await _wrapup("started")
        await bus.wait_until_drained()
        assert game.wrapup_notices == [False, False]
        session_mgr.wrapup_active_pk = None
        await agent._on_wrapup_cancelled(
            "live.wrapup.cancelled", WrapupStatePayload(live_session_id=1, action="cancelled"), "test"
        )
        await bus.wait_until_drained()
        assert game.wrapup_notices == [False, False, True]
    finally:
        await stop_streamer_lead_env(env)
        await bus.cleanup()


async def test_wrapup_freezes_new_lead_handover_on_periodic_sync(prompts: Any) -> None:
    """准备下播期间周期巡检也不向游戏新交主控权；取消后巡检恢复交权。

    巡检与显式评估是两处各自实现的门禁，显式评估那一处已有用例守着，这里守
    巡检那一处：漏掉它，巡检会在收尾中途把主控权交回游戏，而游戏并不知道要收尾。
    """
    # 准备下播状态的只读镜像（事实源在 LiveSessionManager，本用例不经它发事件，
    # 直接按事件语义改镜像）
    session_mgr = ActiveSessionStub(active_pk=1, wrapup_active_pk=None)
    env = make_streamer_lead_env(
        prompts,
        sections={"lead_mode": "dynamic", "game_wrapup_announcement_wait_ms": 100},
        game=FakeAutonomousGameAgent(ready=True, yield_summary="收好了摊子"),
        round_executor=FakeRoundExecutor(result={"speech": "好，收尾开始"}),
        agent_kwargs={"session_manager": session_mgr},
    )
    await start_streamer_lead_env(env)
    clock, bus, game, lead_coord, agent = env.clock, env.bus, env.game, env.lead_coord, env.agent

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=1, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        ok, _, _ = await agent.rundown_control("next", now_ms=clock())
        assert ok is True and lead_coord.mode == "game"
        enters_after_handover = len(game.enter_contexts)

        # 进入准备下播后回到主播主控：此刻流程单在游玩段、游戏就绪，巡检本该重新交权
        session_mgr.wrapup_active_pk = 1
        await agent._on_wrapup_started(
            "live.wrapup.started", WrapupStatePayload(live_session_id=1, action="started"), "test"
        )
        await bus.wait_until_drained()
        await lead_coord.reclaim_streamer_lead(reason="wrapup_freeze_probe")
        assert lead_coord.mode == "streamer"

        # 时钟拨过巡检的重试防抖间隔：挡住交权的只能是准备下播，不是防抖
        clock.advance(60_000)
        await agent._maybe_periodic_lead_sync()
        assert lead_coord.mode == "streamer", "准备下播中周期巡检不向游戏新交主控权"
        assert len(game.enter_contexts) == enters_after_handover

        # 取消准备下播后巡检恢复交权
        session_mgr.wrapup_active_pk = None
        await agent._on_wrapup_cancelled(
            "live.wrapup.cancelled", WrapupStatePayload(live_session_id=1, action="cancelled"), "test"
        )
        await bus.wait_until_drained()
        clock.advance(60_000)
        await agent._maybe_periodic_lead_sync()
        assert lead_coord.mode == "game", "取消后周期巡检恢复正常交权"
        assert len(game.enter_contexts) == enters_after_handover + 1
    finally:
        await stop_streamer_lead_env(env)
        await bus.cleanup()


# ---------------------------------------------------------------------------
# 续播开场主控交接先于接回轮（防接回轮抢跑委派随即搁回待办）
# ---------------------------------------------------------------------------


def _play_first_rundown(*, rundown_id: str = "resume_play_first", notes: str = "") -> Rundown:
    """构造首段即游玩环节的流程单，供续播主控交接时序测试复用。"""
    return Rundown(
        rundown_id=rundown_id,
        title="续播游玩流程单",
        segments=[
            RundownSegment(
                id="play_1",
                title="主线游玩",
                task_description="继续修营地围墙",
                expected_ms=1_800_000,
                mode="play",
                notes=notes,
            )
        ],
    )


def _build_resume_real_planner_llm(
    *,
    timeline: List[Any],
    lead_coord: LeadCoordinator,
    reply_line: str = "那我把这面墙接着补完。",
) -> tuple[MagicMock, List[Dict[str, Any]]]:
    """构造按 profile 分流的假 LLM：记录规划器调用时的主控态、工具清单与消息，回传一条接回发言。"""
    captured: List[Dict[str, Any]] = []

    async def _generate(*args: Any, **kwargs: Any) -> Response:
        if kwargs.get("profile") == "planner":
            timeline.append(("planner_call", lead_coord.is_game_lead, lead_coord.active_lead_agent))
            messages = list(args[0]) if args else list(kwargs.get("messages") or [])
            tools = list(kwargs.get("tools") or [])
            captured.append(
                {
                    "is_game_lead": lead_coord.is_game_lead,
                    "lead_agent": lead_coord.active_lead_agent,
                    "tool_names": [str(item.get("name") or "") for item in tools if isinstance(item, dict)],
                    "system_prompt": str(messages[0].get("content") or "") if messages else "",
                    "reference_text": str(messages[-1].get("content") or "") if messages else "",
                }
            )
            return Response(
                success=True,
                content="",
                tool_calls=[
                    ToolCall(
                        id="call_resume_reply",
                        name="streamer_reply",
                        arguments={
                            "topic_summary": "断线续播接回当前进度",
                            "reply_guidance": "自然接上刚才聊到的地方继续说",
                            "topic_tag": "续播接回",
                            "emotion": "neutral",
                            "intensity": 0.4,
                            "is_novel": True,
                        },
                    )
                ],
            )
        return Response(success=True, content=reply_line)

    llm = MagicMock()
    llm.generate = AsyncMock(side_effect=_generate)
    return llm, captured


async def test_resume_hands_over_lead_before_resume_round_with_game_lead_tools(prompts: Any) -> None:
    """续播时先完成主控交接再跑接回轮：接回轮已处游戏主控态，仅见 framework_suggest，不再委派抢跑。"""
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    records = TaskRecords(event_bus=bus, clock=clock)
    registry = ToolRegistry(event_bus=bus)
    game = FakeAutonomousGameAgent(ready=True)
    game_tools = FakeGameToolProvider(game_name=game.name, save_name="星空营地")
    registry.register_provider(game_tools)
    manager.register(game)
    await game.start()

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    core = DelegationCore(manager, records, event_bus=bus, clock=clock)
    lead_coord.bind_delegations(core)
    registry.register_provider(
        build_agent_control_provider(
            manager,
            records,
            event_bus=bus,
            clock=clock,
            delegation_core=core,
            lead_coordinator=lead_coord,
        )
    )

    timeline: List[Any] = []

    async def _on_enter(_ctx: LeadHandoverContext) -> None:
        timeline.append(("enter_lead", game.name))

    game.on_enter_lead = _on_enter
    llm, captured = _build_resume_real_planner_llm(timeline=timeline, lead_coord=lead_coord)
    replier = RecordingReplier(speech="那我把这面墙接着补完。")
    speeches: List[StreamerSpeechPayload] = []

    async def _on_speech(event_name: str, payload: StreamerSpeechPayload, source: str) -> None:
        del event_name, source
        speeches.append(payload)

    bus.on(CoreEvents.STREAMER_SPEECH, _on_speech, model_class=StreamerSpeechPayload)

    agent = make_streamer_agent(
        {
            "rundown_id": "resume_play_tools",
            "lead_mode": "dynamic",
            "background": {"enabled": False},
            "mouth": {"enabled": False},
        },
        llm=llm,
        prompt=prompts,
        replier=replier,
        event_bus=bus,
        tool_registry=registry,
        task_records=records,
        lead_coordinator=lead_coord,
        rundown_repo=FakeRundownRepo(_play_first_rundown(rundown_id="resume_play_tools")),
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=9301, kind="live", started_at_ms=clock(), resumed=True),
            source="test",
        )
        await bus.wait_until_drained()

        assert timeline == [("enter_lead", "adventure"), ("planner_call", True, "adventure")]
        assert lead_coord.is_game_lead is True
        assert len(captured) == 1
        req = captured[0]
        assert req["is_game_lead"] is True and req["lead_agent"] == "adventure"
        assert "framework_suggest" in req["tool_names"]
        assert "streamer_reply" in req["tool_names"]
        assert not {"framework_delegate", "framework_task_settle", "framework_prompt", "adventure_chat_send"} & set(
            req["tool_names"]
        )
        assert "framework_suggest" in req["system_prompt"]
        assert "开始做事、结单与补充要求" not in req["system_prompt"]
        assert "断线续播" in req["reference_text"]
        assert "像没离开过一样" in req["reference_text"]
        assert game_tools.glance_calls == 0, "游戏主控轻从态下续播接回轮不自动拉取沉重现场速览"
        assert [s.text for s in speeches] == ["那我把这面墙接着补完。"]
        assert any(text == "那我把这面墙接着补完。" for text, _src, _ts in game.spoken_echoes)
        assert records.active_task_ids() == []
        assert game.received_delegations == []
        assert game.released_delegations == []
    finally:
        await core.stop()
        await agent.stop()
        await game.stop()
        await bus.cleanup()


async def test_resume_self_restoring_game_delegation_enters_lead_without_double_shelve_or_zombie(
    prompts: Any,
    store: SQLiteDatabase,
) -> None:
    """自恢复委派的游戏续播：已恢复为 queued/held 的旧委派在先交权时不被重复搁置，接回轮也不产僵尸委派。"""
    pk = await store.sessions.insert_live_session(
        stream_id="room", platform="bilibili", started_at_ms=1_000, kind="live"
    )
    await store.events.insert_delegation_event(
        live_session_id=pk,
        game="adventure",
        task_id="deleg_prev",
        kind="accepted",
        text="修水车",
        timestamp_ms=2_000,
        initiator=PLANNER_CALL_SOURCE,
    )
    await store.events.insert_delegation_event(
        live_session_id=pk,
        game="adventure",
        task_id="deleg_prev",
        kind="interrupted",
        text="重启前在做，被打断了",
        timestamp_ms=3_000,
        initiator=PLANNER_CALL_SOURCE,
    )

    clock = FakeClock(start_ms=10_000)
    bus = EventBus()
    manager = AgentManager()
    records = TaskRecords(event_bus=bus, clock=clock)
    registry = ToolRegistry(event_bus=bus)
    game = FakeAutonomousGameAgent(ready=True)
    # 模拟 MinecraftAgent：启动期登记 checkpoint_for（自恢复委派）并在开播时将上一进程委派恢复为 queued/held
    records.checkpoint_for(game.name, lambda _rec: None)
    records.register(
        task_id="deleg_prev",
        provider="framework",
        tool="framework_delegate",
        initiator=PLANNER_CALL_SOURCE,
        executor=game.name,
        status=TASK_QUEUED,
        source="agent",
        snapshot={
            "interrupted": True,
            "held": True,
            "instruction": "修水车",
            "own_words": "修水车",
            "backlog_no": 1,
            "backlog_seq": 1,
            "queued_at_ms": 2_000,
        },
        summary="上次执行中断，等待重新接手",
    )
    manager.register(game)
    await game.start()

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    core = DelegationCore(manager, records, event_bus=bus, clock=clock)
    lead_coord.bind_delegations(core)
    registry.register_provider(
        build_agent_control_provider(
            manager,
            records,
            event_bus=bus,
            clock=clock,
            delegation_core=core,
            lead_coordinator=lead_coord,
        )
    )
    timeline: List[Any] = []

    async def _on_enter(_ctx: LeadHandoverContext) -> None:
        timeline.append(("enter_lead", game.name))

    game.on_enter_lead = _on_enter
    llm, _captured = _build_resume_real_planner_llm(timeline=timeline, lead_coord=lead_coord)
    agent = make_streamer_agent(
        {
            "rundown_id": "resume_self_restore",
            "lead_mode": "dynamic",
            "background": {"enabled": False},
            "mouth": {"enabled": False},
        },
        llm=llm,
        prompt=prompts,
        replier=RecordingReplier(speech="我们接着修水车。"),
        event_bus=bus,
        tool_registry=registry,
        task_records=records,
        event_repo=store.events,
        lead_coordinator=lead_coord,
        rundown_repo=FakeRundownRepo(_play_first_rundown(rundown_id="resume_self_restore")),
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.CORE_STARTUP,
            CoreStartupPayload(event=CoreEvents.CORE_STARTUP, message="启动完成"),
            source="Main",
        )
        await bus.wait_until_drained()
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=pk, kind="live", started_at_ms=1_000, resumed=True),
            source="test",
        )
        await bus.wait_until_drained()

        assert timeline == [("enter_lead", "adventure"), ("planner_call", True, "adventure")]
        assert game.released_delegations == [], "恢复件处于 queued/held，交权 shelve_for_lead 不重复收手搁置"
        assert game.received_delegations == [], "接回轮在游戏主控态执行，不再抢跑新建委派"
        assert records.active_task_ids() == ["deleg_prev"]
        restored = records.get("deleg_prev")
        assert restored is not None and restored.status == TASK_QUEUED
    finally:
        await core.stop()
        await agent.stop()
        await game.stop()
        await bus.cleanup()


async def test_resume_non_self_restoring_delegation_shelves_once_before_resume_round(
    prompts: Any,
    store: SQLiteDatabase,
) -> None:
    """非自恢复游戏的在途委派续播：先由通用恢复回表，再于接回轮前交权时统一搁回待办一次，接回轮不重复委派。"""
    pk = await store.sessions.insert_live_session(
        stream_id="room", platform="bilibili", started_at_ms=1_000, kind="live"
    )
    await store.events.insert_delegation_event(
        live_session_id=pk,
        game="adventure",
        task_id="deleg_prev",
        kind="accepted",
        text="修水车",
        timestamp_ms=2_000,
        initiator=PLANNER_CALL_SOURCE,
    )
    await store.events.insert_delegation_event(
        live_session_id=pk,
        game="adventure",
        task_id="deleg_prev",
        kind="interrupted",
        text="重启前在做，被打断了",
        timestamp_ms=3_000,
        initiator=PLANNER_CALL_SOURCE,
    )

    clock = FakeClock(start_ms=10_000)
    bus = EventBus()
    manager = AgentManager()
    records = TaskRecords(event_bus=bus, clock=clock)
    registry = ToolRegistry(event_bus=bus)
    game = FakeAutonomousGameAgent(ready=True, yield_summary="水车刚搭好底座")
    manager.register(game)
    await game.start()

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    core = DelegationCore(manager, records, event_bus=bus, clock=clock)
    lead_coord.bind_delegations(core)
    registry.register_provider(
        build_agent_control_provider(
            manager,
            records,
            event_bus=bus,
            clock=clock,
            delegation_core=core,
            lead_coordinator=lead_coord,
        )
    )
    timeline: List[Any] = []

    async def _on_enter(_ctx: LeadHandoverContext) -> None:
        timeline.append(("enter_lead", game.name))

    game.on_enter_lead = _on_enter
    llm, _captured = _build_resume_real_planner_llm(timeline=timeline, lead_coord=lead_coord)
    agent = make_streamer_agent(
        {
            "rundown_id": "resume_generic_restore",
            "lead_mode": "dynamic",
            "background": {"enabled": False},
            "mouth": {"enabled": False},
        },
        llm=llm,
        prompt=prompts,
        replier=RecordingReplier(speech="我们接着修水车。"),
        event_bus=bus,
        tool_registry=registry,
        task_records=records,
        event_repo=store.events,
        lead_coordinator=lead_coord,
        rundown_repo=FakeRundownRepo(_play_first_rundown(rundown_id="resume_generic_restore")),
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.CORE_STARTUP,
            CoreStartupPayload(event=CoreEvents.CORE_STARTUP, message="启动完成"),
            source="Main",
        )
        await bus.wait_until_drained()
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=pk, kind="live", started_at_ms=1_000, resumed=True),
            source="test",
        )
        await bus.wait_until_drained()

        assert timeline == [("enter_lead", "adventure"), ("planner_call", True, "adventure")]
        assert game.released_delegations == [("deleg_prev", "切到自主主控", False)]
        assert game.received_delegations == [], "接回轮在游戏主控态执行，不再重新委派"
        assert records.active_task_ids() == ["deleg_prev"]
        shelved = records.get("deleg_prev")
        assert shelved is not None and shelved.status == TASK_QUEUED
        assert int(shelved.snapshot.get("shelved_at_ms") or 0) == 10_000
        assert shelved.snapshot.get("shelved_progress") == "水车刚搭好底座"
        assert shelved.snapshot.get("backlog_no") == 1
        assert core.board_of(game.name).in_hand is None, "接回轮结束后旧委派仍留在待办，未被重新激活"
    finally:
        await core.stop()
        await agent.stop()
        await game.stop()
        await bus.cleanup()


async def test_resume_waits_for_saves_and_memory_brief_before_handover_and_resume_round(prompts: Any) -> None:
    """续播初始化卡在存档/记忆摘要刷新期间，并发游戏就绪通知仍不得提前交权；就绪后先交权再开接回轮。"""
    brief_entered = asyncio.Event()
    release_brief = asyncio.Event()

    class _GatedArchiveRepo:
        async def get_last_archived_session_id(self, **_kwargs: Any) -> Optional[int]:
            return None

        async def list_latest_snapshot(self, **_kwargs: Any) -> List[Any]:
            return []

    class _GatedCommitmentsRepo:
        async def list_commitments(self, **_kwargs: Any) -> List[Any]:
            brief_entered.set()
            await release_brief.wait()
            return []

    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    registry = ToolRegistry(event_bus=bus)
    game = FakeAutonomousGameAgent(ready=True)
    registry.register_provider(FakeGameToolProvider(game_name=game.name, save_name="二周目星海"))
    manager.register(game)
    await game.start()

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    timeline: List[Any] = []

    async def _on_enter(ctx: LeadHandoverContext) -> None:
        timeline.append(("enter_lead", ctx.save_name, ctx.segment_notes))

    game.on_enter_lead = _on_enter

    def _on_execute(entry: Dict[str, Any]) -> None:
        timeline.append(("execute", entry["trigger_cause"].kind, lead_coord.is_game_lead))

    round_exec = FakeRoundExecutor(on_execute=_on_execute)
    rundown = _play_first_rundown(rundown_id="resume_gated", notes="先检查仓库库存")
    agent = make_streamer_agent(
        {"rundown_id": rundown.rundown_id, "lead_mode": "dynamic", "proactive": {"enabled": True}},
        prompt=prompts,
        event_bus=bus,
        tool_registry=registry,
        rundown_repo=FakeRundownRepo(rundown),
        archive_repo=_GatedArchiveRepo(),
        commitments_repo=_GatedCommitmentsRepo(),
        round_executor=round_exec,
        lead_coordinator=lead_coord,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=9302, kind="live", started_at_ms=clock(), resumed=True),
            source="test",
        )
        await asyncio.wait_for(brief_entered.wait(), timeout=2.0)

        # 存档与记忆摘要尚未就绪时，并发到达的游戏就绪通知必须被 live_guard 挡住，接回轮也尚未开始
        await lead_coord.notify_agent_ready(game.name, reason="live_started")
        assert lead_coord.mode == "streamer"
        assert game.enter_contexts == []
        assert timeline == []

        # 放行记忆摘要刷新：先携最新存档与环节备注完成交权，随后在游戏主控态下执行续播接回轮
        release_brief.set()
        await bus.wait_until_drained()

        assert lead_coord.is_game_lead is True
        assert timeline == [
            ("enter_lead", "二周目星海", "先检查仓库库存"),
            ("execute", TriggerKind.RESUME, True),
        ]
    finally:
        release_brief.set()
        await agent.stop()
        await game.stop()
        await bus.cleanup()


@pytest.mark.parametrize("opening_mode", ["play", "talk"])
async def test_non_resume_opening_preserves_handover_and_opening_suppression(
    prompts: Any,
    opening_mode: str,
) -> None:
    """普通开播（resumed=False）不回归：首段游玩正常交权、首段杂谈维持主播态，均不排接回轮且保留 5a 开场抑制窗。"""
    rundown = (
        _play_first_rundown(rundown_id="plain_play")
        if opening_mode == "play"
        else Rundown(
            rundown_id="plain_talk",
            title="普通杂谈开场",
            segments=[
                RundownSegment(
                    id="talk_1",
                    title="开场闲聊",
                    task_description="和观众打招呼聊聊今天安排",
                    expected_ms=600_000,
                    mode="talk",
                )
            ],
        )
    )
    env = make_streamer_lead_env(
        prompts,
        rundown=rundown,
        sections={
            "lead_mode": "dynamic",
            "proactive": {"enabled": True},
            "opening_planner_suppress_ms": 30_000,
        },
    )
    await start_streamer_lead_env(env)
    try:
        await env.bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=9303, kind="live", started_at_ms=env.clock(), resumed=False),
            source="test",
        )
        await env.bus.wait_until_drained()

        assert env.lead_coord.is_game_lead is (opening_mode == "play")
        assert env.round_executor.calls == [], "普通开播不排续播接回轮"
        assert env.agent.is_opening_planner_suppressed() is True, "普通开播照常装定开场规划器抑制窗"
    finally:
        await stop_streamer_lead_env(env)
        await env.bus.cleanup()
