"""TTS 句子实际播出结局订阅服务。

语音是否真正播完由 TTS 域事件决定，Agent 域不直接订阅该事件族；本服务负责在 TTS
事件总线上汇总 finished/failed/dropped 结局并回调调用方，供送礼口播等依赖"实际
播出"的业务确认交付，而不是把派发成功当成已经播放。
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.utterance import (
    UtteranceDroppedPayload,
    UtteranceFailedPayload,
    UtteranceFinishedPayload,
)
from src.modules.logging import get_logger

logger = get_logger("tts_delivery_status")

UtteranceStatusListener = Callable[[str, str], None]


class UtteranceDeliveryTracker:
    """订阅一条事件总线上的语音结局事件，并转成 ``(utterance_id, status)`` 回调。"""

    def __init__(self, *, event_bus: Optional[EventBus], on_status: UtteranceStatusListener) -> None:
        self._event_bus = event_bus
        self._on_status = on_status
        self._bound = False

    def bind(self) -> None:
        """开始监听；未注入事件总线或已绑定时幂等返回。"""
        if self._event_bus is None or self._bound:
            return
        self._event_bus.on(CoreEvents.TTS_UTTERANCE_FINISHED, self._on_finished, model_class=UtteranceFinishedPayload)
        self._event_bus.on(CoreEvents.TTS_UTTERANCE_FAILED, self._on_failed, model_class=UtteranceFailedPayload)
        self._event_bus.on(CoreEvents.TTS_UTTERANCE_DROPPED, self._on_dropped, model_class=UtteranceDroppedPayload)
        self._bound = True

    def unbind(self) -> None:
        """停止监听；未绑定时幂等返回。"""
        if self._event_bus is None or not self._bound:
            return
        try:
            self._event_bus.off(CoreEvents.TTS_UTTERANCE_FINISHED, self._on_finished)
            self._event_bus.off(CoreEvents.TTS_UTTERANCE_FAILED, self._on_failed)
            self._event_bus.off(CoreEvents.TTS_UTTERANCE_DROPPED, self._on_dropped)
        except Exception as exc:  # noqa: BLE001 - 退订失败不阻断停机
            logger.warning(f"退订 TTS 语音结局事件失败（已忽略）: {exc}")
        self._bound = False

    async def _on_finished(self, event_name: str, payload: Any, source: str) -> None:
        del event_name, source
        self._deliver(payload.utterance_id, "finished")

    async def _on_failed(self, event_name: str, payload: Any, source: str) -> None:
        del event_name, source
        self._deliver(payload.utterance_id, "failed")

    async def _on_dropped(self, event_name: str, payload: Any, source: str) -> None:
        del event_name, source
        self._deliver(payload.utterance_id, "dropped")

    def _deliver(self, utterance_id: str, status: str) -> None:
        uid = str(utterance_id or "").strip()
        if not uid:
            return
        try:
            self._on_status(uid, status)
        except Exception as exc:  # noqa: BLE001 - 旁路回调失败不阻断 TTS 事件总线
            logger.warning(f"TTS 结局回调执行异常（已忽略）: utterance_id={uid}, status={status}, err={exc}")


__all__ = ["UtteranceDeliveryTracker", "UtteranceStatusListener"]
