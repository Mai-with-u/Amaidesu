"""候场静默与直播中临时维护的 Agent 接线测试。

候场期间丢弃观众消息（不落进待回复缓冲、不跑决策）；直播中维护暂停决策，
结束后触发一轮带现场说明的恢复发言。
"""

from __future__ import annotations

from src.agents.streamer.trigger_cause import TriggerKind
from src.modules.events.event_bus import EventBus
from src.modules.events.payloads.live import MaintenanceStatePayload
from src.modules.events.payloads.room import RoomMessageUser
from tests.agents.streamer.helpers import ActiveSessionStub, FakeRoundExecutor, make_streamer_agent
from tests.modules.storage.helpers import make_room_message


def _message(text: str = "嗨") -> object:
    return make_room_message(user=RoomMessageUser(id="1", name="阿杰"), content=text)


async def test_prelive_drops_viewer_messages_and_skips_rounds() -> None:
    """候场期间观众弹幕不进缓冲、不促发决策（彻底隔离）。"""
    bus = EventBus()
    executor = FakeRoundExecutor()
    manager = ActiveSessionStub(active_pk=None)
    manager.prelive_active = True  # type: ignore[attr-defined] - 模拟候场标记
    agent = make_streamer_agent(
        {"background": {"enabled": False}, "mouth": {"enabled": False}},
        round_executor=executor,
        event_bus=bus,
        session_manager=manager,
    )
    await agent.start()
    try:
        await agent.handle_message(_message())  # type: ignore[arg-type]
        await agent._maybe_flush()
        assert executor.calls == []
        assert agent._buffer.is_empty
    finally:
        await agent.stop()
        await bus.cleanup()


async def test_maintenance_pauses_rounds_then_resumes_with_situation_line() -> None:
    """维护中暂停决策与弹幕缓冲；结束后触发一轮带"回来了"说明的恢复发言。"""
    bus = EventBus()
    executor = FakeRoundExecutor()
    executor.drain_reminders = True
    manager = ActiveSessionStub(active_pk=5)
    agent = make_streamer_agent(
        {"background": {"enabled": False}, "mouth": {"enabled": False}},
        round_executor=executor,
        event_bus=bus,
        session_manager=manager,
    )
    executor.set_reminders_provider(agent._drain_reminders)
    await agent.start()
    try:
        agent._live_active = True
        await agent._on_maintenance_started(
            "live.maintenance.started",
            MaintenanceStatePayload(live_session_id=5, action="started"),
            "test",
        )
        assert agent._maintenance_active is True

        await agent.handle_message(_message("还能播吗"))  # type: ignore[arg-type]
        await agent._maybe_flush()
        assert executor.calls == []
        assert agent._buffer.is_empty

        await agent._on_maintenance_ended(
            "live.maintenance.ended",
            MaintenanceStatePayload(live_session_id=5, action="ended"),
            "test",
        )
        assert agent._maintenance_active is False
        assert len(executor.calls) == 1
        assert executor.calls[0]["trigger_cause"].kind is TriggerKind.REMINDER
        assert "临时切到维护画面" in executor.window_reminders[0]
        assert "回来了" in executor.window_reminders[0]
    finally:
        await agent.stop()
        await bus.cleanup()
