"""provider 型目标终态的主动唤醒：``task.changed`` 不过滤发起方进主播侧，结果一出就醒。

基类默认订阅按"发起方==自己"过滤，游戏 Agent 自己发起的目标终态主播收不到，只能等下一轮
周期兜底才醒——开口还说着"还在做"，目标成败行里已写明"成了"。这里钉住：provider 终态置位
待定夺信号并刷新即时输入版本；非终态与委派型终态不唤醒；游戏自主主控态不唤醒主播 Planner。
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.tasks import TaskChangedPayload
from src.modules.tools.tasks import TaskRecords

from tests.agents.streamer.helpers import FakeRoundExecutor, make_streamer_agent


def _payload(**overrides: Any) -> TaskChangedPayload:
    fields: dict = {
        "task_id": "maicraft-goal-88",
        "status": "succeeded",
        "summary": "按顺序做完了全部 3 步",
        "initiator": "minecraft",
        "executor": "maicraft",
        "source": "provider",
        "snapshot": {},
        "timestamp_ms": 5,
    }
    fields.update(overrides)
    return TaskChangedPayload(**fields)


def _agent(bus: EventBus, **kwargs: Any) -> Any:
    return make_streamer_agent(
        task_records=TaskRecords(),
        round_executor=FakeRoundExecutor({"speech": "好"}),
        event_bus=bus,
        **kwargs,
    )


async def test_provider_goal_terminal_wakes_the_streamer_regardless_of_initiator() -> None:
    bus = EventBus()
    agent = _agent(bus)
    agent._subscribe_events()
    version_before = agent._fresh_input_version

    await bus.emit(CoreEvents.TASK_CHANGED, _payload(), source="test")
    await bus.wait_until_drained()

    assert agent._proactive_signals.game_pending is True, "provider 终态置位待定夺信号唤醒决策"
    assert agent._fresh_input_version == version_before + 1, "结果一出就唤醒，不等下一轮周期兜底"


async def test_non_terminal_and_delegation_terminal_do_not_wake() -> None:
    """非终态（进行中/告警级状态保持）与委派型（source=agent）终态都不经这条路径唤醒。"""
    bus = EventBus()
    agent = _agent(bus)
    agent._subscribe_events()
    version_before = agent._fresh_input_version

    await bus.emit(CoreEvents.TASK_CHANGED, _payload(status="running"), source="test")
    await bus.emit(
        CoreEvents.TASK_CHANGED,
        _payload(
            task_id="deleg_1",
            source="agent",
            initiator="streamer",
            executor="minecraft",
            status="succeeded",
            snapshot={"instruction": "帮我栽一批树苗"},
        ),
        source="test",
    )
    await bus.wait_until_drained()

    assert agent._proactive_signals.game_pending is False
    assert agent._fresh_input_version == version_before


async def test_game_lead_active_terminal_leaves_scheduling_to_the_game_side() -> None:
    """游戏自主主控态下由前线游戏侧自主调度，provider 终态不唤醒主播 Planner。"""
    bus = EventBus()
    lead_coordinator = MagicMock()
    lead_coordinator.is_game_lead = True
    agent = _agent(bus, lead_coordinator=lead_coordinator)
    agent._subscribe_events()
    version_before = agent._fresh_input_version

    await bus.emit(CoreEvents.TASK_CHANGED, _payload(), source="test")
    await bus.wait_until_drained()

    assert agent._proactive_signals.game_pending is False
    assert agent._fresh_input_version == version_before
