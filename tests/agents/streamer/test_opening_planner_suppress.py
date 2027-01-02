"""开播规划器抑制窗（场115 开场互斥线）：开场第一句归解说要点通道，开播后短窗口内
规划器的计划复述类主动触发（流程单/定时/冷场）整轮丢弃，流程单开场信号随窗消费
（不保留——留着会在窗后补触发，把重复从并发变成延迟而不是消灭）。

窗口规则：运营递话（必达）、外部点播、游戏待定夺与游戏主控自醒类照常放行；
窗口过后计划复述类照常触发；配置 0 关闭抑制，恢复开播即开轮的旧行为。

流程单信号状态断言沿用 test_decision_loop.py 头注登记的接缝欠账
（pending 信号尚无 Agent 级公开种子/只读观察者，直打 ``agent._proactive_signals``）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional, Tuple

from src.agents.streamer.trigger_cause import TriggerKind
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.live import LiveStartedPayload
from tests.agents.streamer.helpers import FakeRoundExecutor, make_streamer_agent
from tests.config.helpers import wait_until
from tests.helpers import FakeClock

# 抑制窗取生产默认同档的 30 秒；越窗用假时钟推进，不靠真实等待
_WINDOW_MS = 30_000

# 越过窗口的推进量：略超窗口即可，轮次触发由 wait_until 轮询 tick 保证
_PAST_WINDOW_MS = _WINDOW_MS + 1_000

# (Agent, 决策轮替身, 总线, 假时钟) 四元组：本文件所有用例共用同一装配形状
SuppressRig = Tuple[Any, FakeRoundExecutor, EventBus, FakeClock]


def _make_rig(
    sections_extra: dict[str, Any] | None = None,
    *,
    events_dir: Optional[Path] = None,
) -> SuppressRig:
    """装配假时钟 + 决策轮替身 + 总线的最小 Agent：主动发言开启，抑制窗 30 秒。"""
    clock = FakeClock()
    executor = FakeRoundExecutor()
    bus = EventBus()
    extra_kwargs: dict[str, Any] = {"events_dir": events_dir} if events_dir is not None else {}
    agent = make_streamer_agent(
        {"proactive": {"enabled": True}, "opening_planner_suppress_ms": _WINDOW_MS, **(sections_extra or {})},
        round_executor=executor,
        event_bus=bus,
        clock=clock,
        **extra_kwargs,
    )
    return agent, executor, bus, clock


async def _emit_live_started(rig: SuppressRig, live_session_id: int = 9201, *, resumed: bool = False) -> None:
    """开播并等开播回调走完（初始化位复位，主动判定恢复）。"""
    _agent, _executor, bus, clock = rig
    await bus.emit(
        CoreEvents.LIVE_STARTED,
        LiveStartedPayload(live_session_id=live_session_id, kind="live", started_at_ms=clock(), resumed=resumed),
        source="test",
    )
    await bus.wait_until_drained()


async def test_opening_window_discards_rundown_opening_and_recovers_after() -> None:
    """窗内流程单开场信号随窗丢弃、不开轮不计统计；越窗后计划复述类主动轮恢复。"""
    rig = _make_rig()
    agent, executor, bus, clock = rig
    await agent.start()
    try:
        await _emit_live_started(rig)
        assert agent.is_opening_planner_suppressed() is True

        # 开播起算的开场信号在窗内被闸门消费（丢弃）：轮询到 pending 翻 False 这一确定性信号
        await wait_until(lambda: not agent._proactive_signals.rundown_pending, what="开场信号随窗丢弃")
        assert executor.calls == [], "抑制窗内不开任何计划复述轮"
        assert agent.get_statistics()["total_proactive"] == 0

        # 越窗后恢复：环节内持续产出照常给开口机会，闸门不再拦
        clock.tick(_PAST_WINDOW_MS)
        await wait_until(lambda: len(executor.calls) >= 1, what="越窗后计划复述类主动轮恢复")
        assert all(call["trigger_cause"].kind is TriggerKind.RUNDOWN for call in executor.calls)
    finally:
        await agent.cleanup()
        await bus.cleanup()


async def test_opening_window_zero_config_restores_opening_round() -> None:
    """配置 0 关闭抑制：开播即照旧消费开场信号开轮，不装定窗口。"""
    rig = _make_rig({"opening_planner_suppress_ms": 0})
    agent, executor, bus, _clock = rig
    await agent.start()
    try:
        await _emit_live_started(rig)
        assert agent.is_opening_planner_suppressed() is False, "0 = 关闭抑制，不装定窗口"

        await wait_until(lambda: agent.get_statistics()["total_proactive"] >= 1, what="开播即开轮（旧行为）")
        assert executor.calls[0]["trigger_cause"].kind is TriggerKind.RUNDOWN
    finally:
        await agent.cleanup()
        await bus.cleanup()


async def test_reminder_passes_through_opening_window() -> None:
    """运营递话必达不受窗辖：窗内递话照常成轮送达；同窗内随后的流程单开场信号仍被丢弃。"""
    rig = _make_rig()
    agent, executor, bus, _clock = rig
    await agent.start()
    try:
        await _emit_live_started(rig)
        assert agent.is_opening_planner_suppressed() is True

        # 决策轮替身照常取空递话队列（真实执行器在任何决策回合入口取空），送达只此一轮
        assert agent.receive_prompt(content="后台留言", source="test") is True
        executor.drain_reminders = True
        await wait_until(lambda: agent.get_statistics()["total_proactive"] >= 1, what="窗内递话必达成轮")
        assert executor.calls[0]["trigger_cause"].kind is TriggerKind.REMINDER
        assert agent.is_opening_planner_suppressed() is True, "递话成轮发生在窗口内"

        # 同窗内随后的流程单开场信号仍被丢弃：只有递话那一轮，无计划复述轮
        await wait_until(lambda: not agent._proactive_signals.rundown_pending, what="开场信号随窗丢弃")
        assert len(executor.calls) == 1
    finally:
        await agent.cleanup()
        await bus.cleanup()


async def test_resumed_session_keeps_opening_suppression_without_blocking_resume_round(tmp_path: Path) -> None:
    """续播场同样装定开场抑制窗：不挡强制接回轮本身，窗内仍丢弃计划复述类自醒，越窗后恢复。"""
    rig = _make_rig(events_dir=tmp_path / "events")
    agent, executor, bus, clock = rig
    await agent.start()
    try:
        await _emit_live_started(rig, live_session_id=9202, resumed=True)
        assert agent.is_opening_planner_suppressed() is True
        assert len(executor.calls) == 1
        assert executor.calls[0]["trigger_cause"].kind is TriggerKind.RESUME

        # 窗内流程单开场信号仍被丢弃，不会在接回轮之后再补一轮计划复述
        await wait_until(lambda: not agent._proactive_signals.rundown_pending, what="续播窗内开场信号随窗丢弃")
        assert len(executor.calls) == 1

        clock.tick(_PAST_WINDOW_MS)
        await wait_until(lambda: len(executor.calls) >= 2, what="越窗后计划复述类主动轮恢复")
        assert executor.calls[1]["trigger_cause"].kind is TriggerKind.RUNDOWN
    finally:
        await agent.cleanup()
        await bus.cleanup()
