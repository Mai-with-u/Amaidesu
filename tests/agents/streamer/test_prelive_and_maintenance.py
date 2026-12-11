"""候场静默与直播中临时维护的 Agent 接线测试。

经公开事件流驱动：候场期间观众弹幕与进房消息全部隔离不入房态/缓冲、不跑决策；
直播中进入维护暂停弹幕决策与游戏实况解说、禁止在途轮次出声；维护结束触发一轮
带现场说明的恢复发言。
"""

from __future__ import annotations

from typing import Any

from src.agents.streamer.trigger_cause import TriggerKind
from src.modules.agents.lead import CommentaryRequest, LeadCoordinator, LeadHandoverContext
from src.modules.agents.manager import AgentManager
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.live import LiveStartedPayload, MaintenanceStatePayload
from src.modules.events.payloads.room import RoomMessageUser
from tests.agents.streamer.helpers import (
    ActiveSessionStub,
    FakeAutonomousGameAgent,
    FakeRoundExecutor,
    make_streamer_agent,
)
from tests.modules.storage.helpers import make_room_message


def _danmaku(text: str = "嗨") -> Any:
    return make_room_message(user=RoomMessageUser(id="1", name="阿杰"), content=text)


def _enter(name: str = "早鸟观众") -> Any:
    return make_room_message(user=RoomMessageUser(id="2", name=name), content="", message_type="enter")


async def test_prelive_drops_viewer_danmaku_and_enter_without_polluting_room_state() -> None:
    """候场期间观众弹幕与进房均不落进房态与待回复缓冲，不促发决策。"""
    bus = EventBus()
    executor = FakeRoundExecutor()
    manager = ActiveSessionStub(active_pk=None, prelive_active=True)
    agent = make_streamer_agent(
        {"background": {"enabled": False}, "mouth": {"enabled": False}},
        round_executor=executor,
        event_bus=bus,
        session_manager=manager,
    )
    await agent.start()
    try:
        await bus.emit(CoreEvents.ROOM_MESSAGE_DANMAKU, _danmaku("开播了吗"), source="test")
        await bus.emit(CoreEvents.ROOM_MESSAGE_ENTER, _enter("早鸟观众"), source="test")
        await bus.wait_until_drained()

        assert executor.calls == []
        # 候场结束后即使开播，候场期进房者也不得残留在进房欢迎名单里
        assert agent._room_state.recent_unwelcomed_enters() == []
        assert agent._buffer.is_empty
    finally:
        await agent.stop()
        await bus.cleanup()


async def test_maintenance_blocks_danmaku_commentary_and_resumes_with_situation_line() -> None:
    """播中维护屏蔽弹幕与游戏实况解说，并在恢复时触发一轮带"回来了"说明的发言。"""
    bus = EventBus()
    executor = FakeRoundExecutor()
    executor.drain_reminders = True
    agent_mgr = AgentManager()
    game = FakeAutonomousGameAgent(ready=True)
    agent_mgr.register(game)
    lead_coord = LeadCoordinator(agent_mgr, bus)

    manager = ActiveSessionStub(active_pk=5)
    agent = make_streamer_agent(
        {"background": {"enabled": False}, "mouth": {"enabled": False}},
        round_executor=executor,
        event_bus=bus,
        session_manager=manager,
        lead_coordinator=lead_coord,
    )
    agent_mgr.register(agent)
    executor.set_reminders_provider(agent._drain_reminders)

    await game.start()
    await agent.start()
    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=5, kind="live", title="维护测试", started_at_ms=1_000_000),
            source="test",
        )
        await bus.wait_until_drained()
        executor.calls.clear()
        executor.window_reminders.clear()

        assert await lead_coord.request_game_lead(LeadHandoverContext(segment_title="探险"), target=game.name)

        # 切入临时维护
        await bus.emit(
            CoreEvents.LIVE_MAINTENANCE_STARTED,
            MaintenanceStatePayload(live_session_id=5, action="started"),
            source="test",
        )
        await bus.wait_until_drained()

        # 1) 观众弹幕与进房均不促发决策
        await bus.emit(CoreEvents.ROOM_MESSAGE_DANMAKU, _danmaku("还能播吗"), source="test")
        await bus.wait_until_drained()
        assert executor.calls == []

        # 2) 游戏主控实况解说也被拦下，不得在维护画面背后出声
        ack = await lead_coord.submit_commentary(
            game.name,
            CommentaryRequest(game=game.name, summary="刚挖到一颗钻石", urgency="high"),
        )
        assert ack.accepted is False and ack.spoken is False and ack.reason == "maintenance_or_prelive"

        # 3) 已开窗在途的轮次放行判定也被维护态阻断
        assert agent._round_session_still_live() is False

        # 4) 结束维护：触发一轮带现场说明的恢复发言，且放行判定恢复
        await bus.emit(
            CoreEvents.LIVE_MAINTENANCE_ENDED,
            MaintenanceStatePayload(live_session_id=5, action="ended"),
            source="test",
        )
        await bus.wait_until_drained()

        assert agent._round_session_still_live() is True
        assert len(executor.calls) == 1
        assert executor.calls[0]["trigger_cause"].kind is TriggerKind.REMINDER
        assert "临时切到维护画面" in executor.window_reminders[0]
        assert "回来了" in executor.window_reminders[0]
    finally:
        await agent.stop()
        await game.stop()
        await bus.cleanup()
