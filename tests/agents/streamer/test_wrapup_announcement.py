"""游戏侧收尾宣告（场 115）：收尾宣告由游戏 Agent 在自己上下文里生成，经既有解说要点通道
提交并润色播出；主播侧进入收尾轮等它送达（有上限）再跑，宣告文本随触发原因带入本轮——
规划器按"游戏事实已由游戏侧宣告"的情境写直播业务收尾词；等不到退回现状（规划器自写）。
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

from src.agents.streamer.trigger_cause import TriggerWrapupPhase
from src.modules.agents.lead import CommentaryRequest
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.live import WrapupStatePayload
from src.modules.events.payloads.speech import StreamerSpeechPayload
from tests.agents.streamer.helpers import (
    ActiveSessionStub,
    RecordingReplier,
    enter_game_lead_via_rundown,
    make_streamer_lead_env,
    start_streamer_lead_env,
    stop_streamer_lead_env,
)

ANNOUNCEMENT = "这一场把营地围墙砌完了，箱子都归置好了，炉子里还有一组铜锭没烧完"


def _started_calls(round_calls: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [
        call
        for call in round_calls
        if getattr(call["trigger_cause"], "wrapup_phase", None) is TriggerWrapupPhase.STARTED
    ]


def _cancelled_calls(round_calls: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [
        call
        for call in round_calls
        if getattr(call["trigger_cause"], "wrapup_phase", None) is TriggerWrapupPhase.CANCELLED
    ]


async def test_wrapup_announcement_bypasses_min_interval_and_becomes_waitable_text(prompts: Any) -> None:
    """刚播报过解说不足最小间隔时，收尾宣告（普通 urgency）仍穿透防抖播出并登记原文等待读取。"""
    speech_events: List[StreamerSpeechPayload] = []
    replier = RecordingReplier(budget_with_target=60, budget_without_target=60)
    env = make_streamer_lead_env(
        prompts,
        sections={"game_lead_commentary_min_interval_ms": 8_000},
        agent_kwargs={"replier": replier},
    )
    bus = env.bus

    async def _capture(_name: str, payload: StreamerSpeechPayload, _src: str) -> None:
        speech_events.append(payload)

    bus.on(CoreEvents.STREAMER_SPEECH, _capture, model_class=StreamerSpeechPayload)
    await start_streamer_lead_env(env)
    lead_coord, agent = env.lead_coord, env.agent

    try:
        await enter_game_lead_via_rundown(env, live_session_id=9115)

        ack1 = await lead_coord.submit_commentary(
            "adventure",
            CommentaryRequest(game="adventure", summary="洞口看到一只兔子", urgency="normal"),
        )
        await bus.wait_until_drained()
        assert ack1.spoken is True

        # 仅过 2 秒（< 8s）：普通解说被防抖压下；收尾宣告同样普通 urgency，但必须穿透播报
        env.clock.advance(2_000)
        ack_normal = await lead_coord.submit_commentary(
            "adventure",
            CommentaryRequest(game="adventure", summary="顺手补一根火把", urgency="normal"),
        )
        assert ack_normal.spoken is False and ack_normal.reason == "throttled_recorded"

        ack_announcement = await lead_coord.submit_commentary(
            "adventure",
            CommentaryRequest(game="adventure", summary=ANNOUNCEMENT, urgency="normal", wrapup_announcement=True),
        )
        await bus.wait_until_drained()
        assert ack_announcement.accepted is True and ack_announcement.spoken is True
        assert len(speech_events) == 2

        # 宣告原文已登记，等待方读到的是宣告要点原文（非润色后台词）
        assert await agent._await_game_wrapup_announcement(requested=True) == ANNOUNCEMENT
    finally:
        await stop_streamer_lead_env(env)
        await bus.cleanup()


async def test_await_wrapup_announcement_without_request_returns_immediately(prompts: Any) -> None:
    """收尾通知未投递（主播主控态、无协调器）时不等待，收尾轮按现状由规划器自写。"""
    env = make_streamer_lead_env(prompts, sections={"game_wrapup_announcement_wait_ms": 30_000})
    await start_streamer_lead_env(env)
    agent = env.agent
    try:
        assert await agent._await_game_wrapup_announcement(requested=False) == ""
    finally:
        await stop_streamer_lead_env(env)
        await env.bus.cleanup()


async def test_await_wrapup_announcement_zero_config_short_circuits(prompts: Any) -> None:
    """等待上限配置为 0 时不等宣告，直接返回空串退回规划器自写。"""
    session_mgr = ActiveSessionStub(active_pk=1)
    env = make_streamer_lead_env(
        prompts,
        sections={"game_wrapup_announcement_wait_ms": 0},
        agent_kwargs={"session_manager": session_mgr},
    )
    await start_streamer_lead_env(env)
    agent = env.agent
    try:
        assert await agent._await_game_wrapup_announcement(requested=True) == ""
    finally:
        await stop_streamer_lead_env(env)
        await env.bus.cleanup()


async def test_wrapup_started_round_carries_arrived_announcement(prompts: Any) -> None:
    """宣告在等待期间送达：进入收尾轮照常触发，触发原因携带宣告原文供规划器读取。"""
    session_mgr = ActiveSessionStub(active_pk=1)
    env = make_streamer_lead_env(
        prompts,
        sections={"game_wrapup_announcement_wait_ms": 10_000},
        agent_kwargs={"session_manager": session_mgr},
    )
    await start_streamer_lead_env(env)
    agent, round_exec = env.agent, env.round_executor

    try:
        await enter_game_lead_via_rundown(env, live_session_id=9116)
        # 进入准备下播：镜像置位要在进入游戏主控之后（收尾中不向游戏新交主控权）
        session_mgr.wrapup_active_pk = 1
        round_exec.calls.clear()

        handler = asyncio.create_task(
            agent._on_wrapup_started(
                "live.wrapup.started", WrapupStatePayload(live_session_id=9116, action="started"), "test"
            )
        )
        # 让出两次调度：进入收尾回调走到等待宣告的 await 点（通知已投递、上限内）
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        # 宣告在等待期间送达（与生产一致：通知先到，游戏侧下一步才提交宣告）
        agent._note_game_wrapup_announcement(ANNOUNCEMENT)
        await asyncio.wait_for(handler, timeout=5)

        calls = _started_calls(round_exec.calls)
        assert len(calls) == 1, "进入收尾轮照常触发"
        assert calls[0]["trigger_cause"].game_wrapup_announcement == ANNOUNCEMENT
    finally:
        await stop_streamer_lead_env(env)
        await env.bus.cleanup()


async def test_wrapup_started_round_times_out_and_falls_back_to_planner(prompts: Any) -> None:
    """宣告超时未到：进入收尾轮仍触发、触发原因不带宣告——规划器按现状自写收尾词，不卡收播。"""
    session_mgr = ActiveSessionStub(active_pk=1)
    env = make_streamer_lead_env(
        prompts,
        sections={"game_wrapup_announcement_wait_ms": 100},
        agent_kwargs={"session_manager": session_mgr},
    )
    await start_streamer_lead_env(env)
    agent, round_exec = env.agent, env.round_executor

    try:
        await enter_game_lead_via_rundown(env, live_session_id=9117)
        session_mgr.wrapup_active_pk = 1
        round_exec.calls.clear()

        await agent._on_wrapup_started(
            "live.wrapup.started", WrapupStatePayload(live_session_id=9117, action="started"), "test"
        )

        calls = _started_calls(round_exec.calls)
        assert len(calls) == 1, "超时后进入收尾轮照常触发（不卡收播）"
        assert calls[0]["trigger_cause"].game_wrapup_announcement == ""
    finally:
        await stop_streamer_lead_env(env)
        await env.bus.cleanup()


async def test_wrapup_started_round_skipped_when_cancelled_during_wait(prompts: Any) -> None:
    """等待宣告期间收尾被取消：进入收尾轮不再触发，取消轮照常执行。"""
    session_mgr = ActiveSessionStub(active_pk=1)
    env = make_streamer_lead_env(
        prompts,
        sections={"game_wrapup_announcement_wait_ms": 10_000},
        agent_kwargs={"session_manager": session_mgr},
    )
    await start_streamer_lead_env(env)
    agent, round_exec = env.agent, env.round_executor

    try:
        await enter_game_lead_via_rundown(env, live_session_id=9118)
        session_mgr.wrapup_active_pk = 1
        round_exec.calls.clear()

        handler = asyncio.create_task(
            agent._on_wrapup_started(
                "live.wrapup.started", WrapupStatePayload(live_session_id=9118, action="started"), "test"
            )
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        # 等待期间取消准备下播：状态位清零 + 取消回调（其自身会唤醒等待方）
        session_mgr.wrapup_active_pk = None
        await agent._on_wrapup_cancelled(
            "live.wrapup.cancelled", WrapupStatePayload(live_session_id=9118, action="cancelled"), "test"
        )
        await asyncio.wait_for(handler, timeout=5)

        assert _started_calls(round_exec.calls) == [], "等待期间已取消：不再触发进入收尾轮"
        assert len(_cancelled_calls(round_exec.calls)) == 1, "取消轮照常执行"
    finally:
        await stop_streamer_lead_env(env)
        await env.bus.cleanup()
