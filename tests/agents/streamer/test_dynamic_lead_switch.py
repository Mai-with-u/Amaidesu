"""动态主从：交权、收权与流程单联动。

覆盖自动随开播/流程单模式/下播的切权、游戏不可用降级与恢复交回、
交权简报组装、周期巡检、streamer_only 回退、流程单变更与收尾冻结。
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

import pytest

from src.agents.streamer.config import StreamerProactiveConfig
from src.agents.streamer.proactive_trigger import ProactiveTrigger
from src.agents.streamer.room_state import RoomState
from src.agents.streamer.trigger_cause import TriggerKind
from src.modules.agents.lead import (
    CommentaryRequest,
    LeadCoordinator,
    LeadHandoverContext,
)
from src.modules.agents.manager import AgentManager
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.game_chat import GameChatPayload
from src.modules.events.payloads.live import LiveEndedPayload, LiveStartedPayload, WrapupStatePayload
from src.modules.events.payloads.rundown import RundownChangedPayload
from src.modules.storage.models.rundown import GAME_OPENING_TALK_RUNDOWN, Rundown, RundownSegment
from src.modules.storage.models.social_facts import SocialFact
from src.modules.tools.models import ToolInvocation
from src.modules.tools.registry import ToolRegistry
from tests.agents.streamer.helpers import (
    ActiveSessionStub,
    FakeAutonomousGameAgent,
    FakeClock,
    FakeGameToolProvider,
    FakeRoundExecutor,
    FakeRundownRepo,
    FakeSocialFactRepo,
    make_streamer_agent,
)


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


async def test_game_unavailable_falls_back_to_streamer_wakes_round_and_recovers(prompts: Any) -> None:
    """游戏断连触发 notify_agent_unavailable 后立即降级回主播、记近况并唤醒圆场；恢复就绪后再交回。"""
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True, yield_summary="矿洞断连前刚采完铁矿")
    manager.register(game)
    await game.start()

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    game_round_done = asyncio.Event()

    class _SignalRoundExecutor(FakeRoundExecutor):
        async def execute(self, batch: List[Any], **kwargs: Any) -> Dict[str, Any]:
            res = await super().execute(batch, **kwargs)
            cause = kwargs.get("trigger_cause")
            if kwargs.get("proactive") and cause is not None and cause.kind is TriggerKind.GAME:
                game_round_done.set()
            return res

    round_exec = _SignalRoundExecutor(result={"speech": "呀游戏掉线了，先聊两句等重连！"})
    agent = make_streamer_agent(
        {
            "rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id,
            "proactive": {"enabled": True},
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
            LiveStartedPayload(live_session_id=102, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True

        # 游戏断连不可用 -> 被动降级回主播
        game.ready = False
        await lead_coord.notify_agent_unavailable("adventure", reason="game_unavailable")
        await bus.wait_until_drained()

        assert lead_coord.mode == "streamer"
        # 验证降级提示与收尾摘要写入近况，且立即唤醒主播决策圆场（等待后台 flush_loop 落完该轮）
        await asyncio.wait_for(game_round_done.wait(), timeout=2.0)
        assert any(call["proactive"] and call["trigger_cause"].kind is TriggerKind.GAME for call in round_exec.calls)
        # 恢复就绪后经同步入口自动交回游戏主控
        game.ready = True
        clock.advance(10_000)
        await agent.sync_lead_mode(reason="periodic_sync")
        assert lead_coord.is_game_lead is True
        assert lead_coord.active_lead_agent == "adventure"
    finally:
        await agent.stop()
        await game.stop()


async def test_silent_unready_game_lead_reclaimed_by_sync_and_periodic_check(prompts: Any) -> None:
    """主控游戏静默变为不可用（ready 为空且未自报）时，状态同步与周期巡检均应兜底降级回主播并唤醒圆场。"""
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True, yield_summary="静默掉线前停在城门外")
    manager.register(game)
    await game.start()

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    game_round_done = asyncio.Event()

    class _SignalRoundExecutor(FakeRoundExecutor):
        async def execute(self, batch: List[Any], **kwargs: Any) -> Dict[str, Any]:
            res = await super().execute(batch, **kwargs)
            cause = kwargs.get("trigger_cause")
            if kwargs.get("proactive") and cause is not None and cause.kind is TriggerKind.GAME:
                game_round_done.set()
            return res

    round_exec = _SignalRoundExecutor(result={"speech": "好像掉线了，先聊两句等回来！"})
    agent = make_streamer_agent(
        {
            "rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id,
            "proactive": {"enabled": True},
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
            LiveStartedPayload(live_session_id=103, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        await agent.rundown_control("next", now_ms=clock())
        assert lead_coord.is_game_lead is True

        # 路径一：主控游戏静默不再就绪，显式状态同步立即兜底上报不可用并降级圆场
        game.ready = False
        await agent.sync_lead_mode(reason="manual_sync")
        await bus.wait_until_drained()
        assert lead_coord.mode == "streamer"
        assert lead_coord.snapshot().reason == "game_unavailable"
        await asyncio.wait_for(game_round_done.wait(), timeout=2.0)

        # 恢复就绪并重新进入游戏主控
        game.ready = True
        game_round_done.clear()
        await agent.sync_lead_mode(reason="manual_sync")
        assert lead_coord.is_game_lead is True

        # 路径二：再次静默不再就绪且不手动调用同步，由后台周期巡检自动兜底收权并唤醒主播圆场
        game.ready = False
        await asyncio.wait_for(game_round_done.wait(), timeout=2.0)
        assert lead_coord.mode == "streamer"
        assert lead_coord.snapshot().reason == "game_unavailable"
    finally:
        await agent.stop()
        await game.stop()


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
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock, enabled=True)
    agent = make_streamer_agent(
        {"rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id, "lead_mode": "streamer_only"},
        prompt=prompts,
        event_bus=bus,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        round_executor=FakeRoundExecutor(),
        lead_coordinator=lead_coord,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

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
        await agent.stop()
        await game.stop()


async def test_lead_ready_listener_respects_all_streamer_gates(prompts: Any) -> None:
    """候选游戏触发 notify_agent_ready 时，主播侧严守未开播/talk 环节/人工覆盖门禁，满足条件即零等待交权。"""
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=False)
    manager.register(game)
    await game.start()

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {"rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id, "lead_mode": "dynamic"},
        prompt=prompts,
        event_bus=bus,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        round_executor=FakeRoundExecutor(),
        lead_coordinator=lead_coord,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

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
        await agent.stop()
        await game.stop()


# ---------------------------------------------------------------------------
# 游戏主控态独立轻量进房秒迎通道（合批、零 Planner、精准核销、取消保护）
# ---------------------------------------------------------------------------


async def test_periodic_lead_sync_waits_for_live_start_and_preserves_game_lead_entered_ms(prompts: Any) -> None:
    """开播回调等待记忆摘要刷新期间，周期巡检绝不抢跑交权；且若已处合法主控则不清空进入锚点。"""
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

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

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {"rundown_id": play_first_rundown.rundown_id, "lead_mode": "dynamic"},
        prompt=prompts,
        event_bus=bus,
        rundown_repo=FakeRundownRepo(play_first_rundown),
        archive_repo=_GatedArchiveRepo(),
        commitments_repo=_EmptyCommitmentsRepo(),
        round_executor=FakeRoundExecutor(),
        lead_coordinator=lead_coord,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        live_task = asyncio.create_task(
            agent._on_live_started(
                CoreEvents.LIVE_STARTED,
                LiveStartedPayload(live_session_id=802, kind="live", started_at_ms=clock()),
                "test",
            )
        )
        await asyncio.wait_for(brief_entered.wait(), timeout=2.0)

        # 开播初始化仍卡在 _refresh_memory_brief 期间：周期巡检必须早退，绝不抢跑交权
        await agent._maybe_periodic_lead_sync()
        assert lead_coord.mode == "streamer"
        assert game.enter_contexts == []

        # 放行简报刷新后，由 _on_live_started 末尾统一完成首次交权并记录进入锚点
        release_brief.set()
        await live_task
        await bus.wait_until_drained()
        assert lead_coord.is_game_lead is True
        assert agent._game_lead_entered_ms == clock()

        # 若已在合法游戏主控下再次经历开播续播回调，不得把有效进入锚点抹为 None
        anchor_before = agent._game_lead_entered_ms
        await agent._on_live_started(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=802, kind="live", started_at_ms=clock(), resumed=True),
            "test",
        )
        assert agent._game_lead_entered_ms == anchor_before
    finally:
        release_brief.set()
        await agent.stop()
        await game.stop()


async def test_rundown_change_in_game_lead_publishes_update_and_skips_redundant_proactive_wake(prompts: Any) -> None:
    """game_lead 下切到非 talk 环节或续时，向主控游戏同步最新环节且不再置位 rundown_pending 唤醒 Planner；切 talk 照常收权唤醒。"""
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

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

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    round_exec = FakeRoundExecutor()
    agent = make_streamer_agent(
        {"rundown_id": multi_play_rundown.rundown_id, "lead_mode": "dynamic", "proactive": {"enabled": True}},
        prompt=prompts,
        event_bus=bus,
        rundown_repo=FakeRundownRepo(multi_play_rundown),
        round_executor=round_exec,
        lead_coordinator=lead_coord,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=803, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        assert lead_coord.is_game_lead is True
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
        await agent.stop()
        await game.stop()


async def test_rundown_change_to_game_segment_without_game_lead_does_not_wake_streamer(prompts: Any) -> None:
    """开播竞态回归：运行时主控仍为主播（主控切换未完成）而流程单停在游戏段时，环节变更不置位主播发言信号（杜绝与游戏侧开场白同秒双白）。"""
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    manager.register(game)
    await game.start()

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

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    round_exec = FakeRoundExecutor()
    agent = make_streamer_agent(
        {"rundown_id": play_first_rundown.rundown_id, "lead_mode": "dynamic", "proactive": {"enabled": True}},
        prompt=prompts,
        event_bus=bus,
        rundown_repo=FakeRundownRepo(play_first_rundown),
        round_executor=round_exec,
        lead_coordinator=lead_coord,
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
        assert lead_coord.is_game_lead is True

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
        await agent.stop()
        await game.stop()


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

    replier_calls: List[Dict[str, Any]] = []

    class _RecordingReplier:
        def budget_for(self, mode: str, *, has_target: bool) -> int:
            del mode, has_target
            return 60

        async def generate(self, **kwargs: Any) -> Dict[str, Any]:
            replier_calls.append(dict(kwargs))
            plan = kwargs["plan"]
            return {"speech": f"播报：{plan.topic_summary}", "llm_request_id": f"req_sw_{len(replier_calls)}"}

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {
            "rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id,
            "game_lead_commentary_min_interval_ms": 8_000,
        },
        prompt=prompts,
        replier=_RecordingReplier(),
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
        assert replier_calls[-1]["plan"].topic_summary == "乙号突发高光时刻"
        assert replier_calls[-1]["state_facts"] == ""
        assert replier_calls[-1]["rundown"] is None
        assert "甲号滞留缓冲旧要点" not in replier_calls[-1]["plan"].topic_summary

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
        live_task = asyncio.create_task(
            agent._on_live_started(
                CoreEvents.LIVE_STARTED,
                LiveStartedPayload(live_session_id=901, kind="live", started_at_ms=clock()),
                "test",
            )
        )
        await asyncio.wait_for(brief_entered.wait(), timeout=2.0)

        # 等待事件总线排空并让出事件循环给任何可能误派的后台任务：初始化未完期间绝不可提前交权，也不得抢跑主动发言
        await bus.wait_until_drained()
        assert lead_coord.mode == "streamer"
        assert game.enter_contexts == []
        assert await agent._evaluate_proactive_round() is False
        assert round_exec.calls == []

        # 放行记忆摘要刷新：由 _on_live_started 末尾一次性交权，且拿到存档名与环节备注
        release_brief.set()
        await live_task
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
    """动态游戏主控的游玩段在未切权窗口内拦截 rundown_ready 防双开场白；streamer_only 游玩段照常允许。"""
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
        {"rundown_id": play_first_rundown.rundown_id, "lead_mode": "dynamic", "proactive": {"enabled": True}},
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
        {"rundown_id": play_first_rundown.rundown_id, "lead_mode": "streamer_only", "proactive": {"enabled": True}},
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

    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game = _ExtendedAutonomousGame()
    manager.register(game)
    await game.start()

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

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {"rundown_id": two_play_rundown.rundown_id, "lead_mode": "dynamic"},
        prompt=prompts,
        event_bus=bus,
        rundown_repo=FakeRundownRepo(two_play_rundown),
        round_executor=FakeRoundExecutor(),
        lead_coordinator=lead_coord,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=904, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        assert lead_coord.is_game_lead is True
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
        await agent.stop()
        await game.stop()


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

    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game = _RecordingGame()
    manager.register(game)
    await game.start()

    original_rundown = Rundown(
        rundown_id="editable_play",
        title="可编辑游玩流程单",
        segments=[
            RundownSegment(id="play_1", title="第一段", task_description="搭营地", expected_ms=1_200_000, mode="play"),
            RundownSegment(id="play_2", title="第二段", task_description="探矿", expected_ms=1_200_000, mode="play"),
        ],
    )

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    agent = make_streamer_agent(
        {"rundown_id": original_rundown.rundown_id, "lead_mode": "dynamic"},
        prompt=prompts,
        event_bus=bus,
        rundown_repo=FakeRundownRepo(original_rundown),
        round_executor=FakeRoundExecutor(),
        lead_coordinator=lead_coord,
        clock=clock,
    )
    manager.register(agent)
    await agent.start()

    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=906, kind="live", started_at_ms=clock()),
            source="test",
        )
        await bus.wait_until_drained()
        assert lead_coord.is_game_lead is True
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
        await agent.stop()
        await game.stop()


@pytest.mark.parametrize(
    "scenario",
    ["streamer_only", "override_streamer", "no_candidates", "no_coordinator"],
)
async def test_rundown_change_to_play_segment_wakes_streamer_when_streamer_owns_lead(
    prompts: Any,
    scenario: str,
) -> None:
    """归主播承接的场次切到非 talk 段时（streamer_only / override==streamer / 无自主候选 / 未装配协调器），置位 rundown_pending 触发开场白。"""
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
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True, yield_summary="收好了摊子")
    manager.register(game)
    await game.start()

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    round_exec = FakeRoundExecutor(result={"speech": "好，收尾开始"})
    # 准备下播状态的只读镜像（事实源在 LiveSessionManager，本用例不经它发事件，
    # 由 _wrapup 助手按事件语义同步改镜像）
    session_mgr = ActiveSessionStub(active_pk=1, wrapup_active_pk=None)
    agent = make_streamer_agent(
        {"rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id, "lead_mode": "dynamic"},
        prompt=prompts,
        event_bus=bus,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        round_executor=round_exec,
        lead_coordinator=lead_coord,
        clock=clock,
        session_manager=session_mgr,
    )
    manager.register(agent)
    await agent.start()

    async def _wrapup(action: str) -> None:
        # 直接驱动主播侧回调：事件由 LiveSessionManager 发（其状态位已有独立测试），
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
        await agent.stop()
        await bus.cleanup()


async def test_wrapup_freezes_new_lead_handover_on_periodic_sync(prompts: Any) -> None:
    """准备下播期间周期巡检也不向游戏新交主控权；取消后巡检恢复交权。

    巡检与显式评估是两处各自实现的门禁，显式评估那一处已有用例守着，这里守
    巡检那一处：漏掉它，巡检会在收尾中途把主控权交回游戏，而游戏并不知道要收尾。
    """
    clock = FakeClock()
    bus = EventBus()
    manager = AgentManager()
    game = FakeAutonomousGameAgent(ready=True, yield_summary="收好了摊子")
    manager.register(game)
    await game.start()

    lead_coord = LeadCoordinator(manager, event_bus=bus, clock=clock)
    round_exec = FakeRoundExecutor(result={"speech": "好，收尾开始"})
    # 准备下播状态的只读镜像（事实源在 LiveSessionManager，本用例不经它发事件，
    # 直接按事件语义改镜像）
    session_mgr = ActiveSessionStub(active_pk=1, wrapup_active_pk=None)
    agent = make_streamer_agent(
        {"rundown_id": GAME_OPENING_TALK_RUNDOWN.rundown_id, "lead_mode": "dynamic"},
        prompt=prompts,
        event_bus=bus,
        rundown_repo=FakeRundownRepo(GAME_OPENING_TALK_RUNDOWN),
        round_executor=round_exec,
        lead_coordinator=lead_coord,
        clock=clock,
        session_manager=session_mgr,
    )
    manager.register(agent)
    await agent.start()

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
        await agent.stop()
        await bus.cleanup()
