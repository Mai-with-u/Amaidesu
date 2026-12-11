"""开播倒计时 / 维护提示小部件服务。

订阅候场与直播维护状态变化，把当前状态与样式配置推给前端 WebSocket
（``/ws/widget/countdown``）。前端按 ``ends_at_ms`` 与 ``server_now_ms`` 本地
插值倒数，服务端只在状态变化时广播，不做秒级推送。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, Dict, Optional

from src.modules.config.core_schemas import CountdownWidgetConfig
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.live import LiveEndedPayload, MaintenanceStatePayload, PreliveStatePayload
from src.modules.logging import get_logger
from src.modules.utils.time_utils import now_ms

if TYPE_CHECKING:
    from src.modules.events.event_bus import EventBus


class CountdownWidgetService:
    """候场倒计时与维护提示的状态广播服务。"""

    def __init__(
        self,
        event_bus: "EventBus",
        *,
        config: CountdownWidgetConfig,
        state_provider: Callable[[], Dict[str, Any]],
    ) -> None:
        self._event_bus = event_bus
        self._config = config
        self._state_provider = state_provider
        self._callback: Optional[Callable[[dict], Any]] = None
        self._running = False
        self.logger = get_logger("CountdownWidgetService")

    @property
    def is_running(self) -> bool:
        return self._running

    def set_state_callback(self, callback: Callable[[dict], Any]) -> None:
        """绑定广播回调（WidgetGateway 的 countdown 广播）。"""
        self._callback = callback

    async def start(self) -> None:
        if self._running:
            return
        self._event_bus.on(CoreEvents.LIVE_PRELIVE_CHANGED, self._on_prelive, model_class=PreliveStatePayload)
        self._event_bus.on(
            CoreEvents.LIVE_MAINTENANCE_STARTED, self._on_maintenance, model_class=MaintenanceStatePayload
        )
        self._event_bus.on(CoreEvents.LIVE_MAINTENANCE_ENDED, self._on_maintenance, model_class=MaintenanceStatePayload)
        self._event_bus.on(CoreEvents.LIVE_ENDED, self._on_live_ended, model_class=LiveEndedPayload)
        self._running = True
        self.logger.info("倒计时小部件服务已启动")

    async def stop(self) -> None:
        if not self._running:
            return
        self._event_bus.off(CoreEvents.LIVE_PRELIVE_CHANGED, self._on_prelive)
        self._event_bus.off(CoreEvents.LIVE_MAINTENANCE_STARTED, self._on_maintenance)
        self._event_bus.off(CoreEvents.LIVE_MAINTENANCE_ENDED, self._on_maintenance)
        self._event_bus.off(CoreEvents.LIVE_ENDED, self._on_live_ended)
        self._running = False
        self.logger.info("倒计时小部件服务已停止")

    async def _on_prelive(self, event_name: str, payload: PreliveStatePayload, source: str) -> None:
        del event_name, payload, source
        await self._broadcast_state()

    async def _on_maintenance(self, event_name: str, payload: MaintenanceStatePayload, source: str) -> None:
        del event_name, payload, source
        await self._broadcast_state()

    async def _on_live_ended(self, event_name: str, payload: LiveEndedPayload, source: str) -> None:
        """播中维护期间直接下播：同步刷新小部件状态，并防极端回调顺序下残留旧维护横幅。"""
        del event_name, source
        snapshot = self.latest_state()
        state = snapshot.get("state") if isinstance(snapshot, dict) else None
        if isinstance(state, dict) and state.get("maintenance") and not state.get("active"):
            raw = self._state_provider() or {}
            if raw.get("maintenance_live_pk") == payload.live_session_id:
                state["maintenance"] = False
        if self._callback is not None:
            try:
                await self._callback(snapshot)
            except Exception as exc:  # noqa: BLE001 - 广播失败不反噬下播主链
                self.logger.warning(f"下播清理倒计时状态广播失败: {type(exc).__name__}: {exc}")

    def latest_state(self) -> Dict[str, Any]:
        """当前状态快照（新连接握手时立即下发一份）。"""
        try:
            raw = self._state_provider() or {}
        except Exception as exc:  # noqa: BLE001 - 状态读失败按未激活降级
            self.logger.warning(f"读取候场状态失败（按未激活展示）: {type(exc).__name__}: {exc}")
            raw = {}
        return {
            "type": "state",
            "state": {
                "active": bool(raw.get("active")),
                "maintenance": bool(raw.get("maintenance")),
                "kind": str(raw.get("kind") or ""),
                "title": str(raw.get("title") or ""),
                "ends_at_ms": int(raw.get("ends_at_ms") or 0),
                "remaining_ms": int(raw.get("remaining_ms") or 0),
                "duration_ms": int(raw.get("duration_ms") or 0),
                "stream_url": str(raw.get("stream_url") or ""),
                "server_now_ms": int(now_ms()),
                "font_size": int(self._config.font_size),
                "font_color": str(self._config.font_color),
                "sub_label": str(self._config.sub_label),
                "maintenance_label": str(self._config.maintenance_label),
            },
        }

    async def _broadcast_state(self) -> None:
        if self._callback is None:
            return
        try:
            await self._callback(self.latest_state())
        except Exception as exc:  # noqa: BLE001 - 广播失败不反噬状态链路
            self.logger.warning(f"广播倒计时状态失败: {type(exc).__name__}: {exc}")
