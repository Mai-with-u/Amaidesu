"""倒计时小部件服务：状态快照、样式配置透出与状态变化广播。"""

from __future__ import annotations

from typing import Any, Dict, List

from src.modules.config.core_schemas import CountdownWidgetConfig
from src.modules.dashboard.widget.countdown_service import CountdownWidgetService
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.live import LiveEndedPayload, MaintenanceStatePayload, PreliveStatePayload


async def test_latest_state_carries_style_and_broadcasts_on_changes() -> None:
    bus = EventBus()
    state: Dict[str, Any] = {
        "active": True,
        "maintenance": False,
        "kind": "live",
        "title": "周五晚间杂谈",
        "ends_at_ms": 2_000_000,
        "remaining_ms": 300_000,
        "duration_ms": 300_000,
        "stream_url": "https://live.bilibili.com/123",
    }
    sent: List[Dict[str, Any]] = []

    async def _collect(data: Dict[str, Any]) -> None:
        sent.append(data)

    service = CountdownWidgetService(
        bus,
        config=CountdownWidgetConfig(font_size=100, font_color="#ffe066", sub_label="距开播"),
        state_provider=lambda: state,
    )
    service.set_state_callback(_collect)
    await service.start()
    try:
        latest = service.latest_state()
        assert latest["type"] == "state"
        payload = latest["state"]
        assert payload["active"] is True and payload["maintenance"] is False
        assert payload["ends_at_ms"] == 2_000_000
        assert payload["font_size"] == 100 and payload["font_color"] == "#ffe066"
        assert payload["sub_label"] == "距开播"
        assert payload["server_now_ms"] > 0

        await bus.emit(
            CoreEvents.LIVE_PRELIVE_CHANGED,
            PreliveStatePayload(action="started", ends_at_ms=2_000_000, remaining_ms=300_000),
            source="test",
        )
        await bus.wait_until_drained()
        assert len(sent) == 1 and sent[0]["state"]["active"] is True

        # 直播中维护：状态提供方改为维护态，广播随维护事件更新
        state["maintenance"] = True
        state["remaining_ms"] = 0
        await bus.emit(
            CoreEvents.LIVE_MAINTENANCE_STARTED,
            MaintenanceStatePayload(live_session_id=7, action="started"),
            source="test",
        )
        await bus.wait_until_drained()
        assert len(sent) == 2 and sent[-1]["state"]["maintenance"] is True

        # 维护中直接下播：小部件也收到状态刷新并撤下维护横幅
        state["active"] = False
        state["maintenance_live_pk"] = 7
        await bus.emit(
            CoreEvents.LIVE_ENDED,
            LiveEndedPayload(live_session_id=7, kind="live", ended_at_ms=2_100_000),
            source="test",
        )
        await bus.wait_until_drained()
        assert len(sent) == 3 and sent[-1]["state"]["maintenance"] is False
    finally:
        await service.stop()
        await bus.cleanup()
