"""DanmakuWidgetService 测试（v2 语义域事件直转路径）。

覆盖回归：2026-08-26 运行时崩溃
- '_DanmakuWidgetService' object has no attribute '_convert_payload_to_widget'
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

from src.modules.dashboard.widget.models import MessageType
from src.modules.dashboard.widget.service import DanmakuWidgetService
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.room import (
    GiftInfo,
    GuardInfo,
    RoomMessagePayload,
    RoomMessageUser,
    SuperChatInfo,
)


def _make_payload(**overrides: Any) -> RoomMessagePayload:
    kwargs: dict[str, Any] = dict(
        message_type="danmaku",
        user=RoomMessageUser(id="u1", name="观众A"),
        content="主播好可爱",
        timestamp_ms=1_706_745_600_000,
    )
    kwargs.update(overrides)
    return RoomMessagePayload(**kwargs)


def _make_service() -> DanmakuWidgetService:
    return DanmakuWidgetService(event_bus=EventBus())


def test_convert_danmaku_message() -> None:
    svc = _make_service()
    msg = svc._convert_payload_to_widget(_make_payload())
    assert msg is not None
    assert msg.message_type == MessageType.TEXT
    assert msg.user_name == "观众A"
    assert msg.user_id == "u1"
    assert msg.content == "主播好可爱"
    # 场次归属由盖章拦截器注入；单元构造未盖章（0）→ room_id 为 None
    assert msg.room_id is None


def test_convert_gift_message() -> None:
    svc = _make_service()
    msg = svc._convert_payload_to_widget(
        _make_payload(
            message_type="gift",
            content="",
            gift=GiftInfo(name="小星星", count=5),
        )
    )
    assert msg is not None
    assert msg.message_type == MessageType.GIFT
    assert msg.gift_name == "小星星"
    assert msg.gift_count == 5


def test_convert_super_chat_message() -> None:
    svc = _make_service()
    msg = svc._convert_payload_to_widget(
        _make_payload(
            message_type="super_chat",
            content="SC 内容",
            sc=SuperChatInfo(total_price=50_000, currency="bilibili_gold_coin"),
        )
    )
    assert msg is not None
    assert msg.message_type == MessageType.SUPER_CHAT
    assert msg.sc_price == 50.0  # 50000 金瓜子 ÷1000 = 元
    assert msg.sc_message == "SC 内容"


def test_convert_enter_message() -> None:
    svc = _make_service()
    msg = svc._convert_payload_to_widget(_make_payload(message_type="enter", content=""))
    assert msg is not None
    assert msg.message_type == MessageType.ENTER


def test_convert_guard_message() -> None:
    """上舰事件转 widget 消息：类型为 guard，舰队等级随 payload.guard 透传。"""
    svc = _make_service()
    msg = svc._convert_payload_to_widget(
        _make_payload(
            message_type="guard",
            content="开通了舰长",
            guard=GuardInfo(guard_level=3, total_price=138_000),
        )
    )
    assert msg is not None
    assert msg.message_type == MessageType.GUARD
    assert msg.guard_level == 3
    assert msg.user_name == "观众A"


def test_convert_simulated_flag_propagates() -> None:
    """simulated 溯源标记从 payload 贯通到 widget 消息，前端靠它过滤模拟弹幕。"""
    svc = _make_service()
    real = svc._convert_payload_to_widget(_make_payload(simulated=False))
    assert real is not None
    assert real.simulated is False
    fake = svc._convert_payload_to_widget(_make_payload(simulated=True))
    assert fake is not None
    assert fake.simulated is True


async def test_start_subscribes_all_room_message_events() -> None:
    """弹幕小部件需订阅全部 5 种 room.message 事件（礼物/SC/上舰/进场也要上屏）。"""
    svc = _make_service()
    await svc.start()
    try:
        for event_name in (
            CoreEvents.ROOM_MESSAGE_DANMAKU,
            CoreEvents.ROOM_MESSAGE_GIFT,
            CoreEvents.ROOM_MESSAGE_SUPER_CHAT,
            CoreEvents.ROOM_MESSAGE_GUARD,
            CoreEvents.ROOM_MESSAGE_ENTER,
        ):
            assert svc.event_bus._handlers.get(event_name), f"缺少订阅: {event_name}"
    finally:
        await svc.stop()
    for event_name in (
        CoreEvents.ROOM_MESSAGE_DANMAKU,
        CoreEvents.ROOM_MESSAGE_GIFT,
        CoreEvents.ROOM_MESSAGE_SUPER_CHAT,
        CoreEvents.ROOM_MESSAGE_GUARD,
        CoreEvents.ROOM_MESSAGE_ENTER,
    ):
        assert not svc.event_bus._handlers.get(event_name), f"stop 后未解除订阅: {event_name}"


async def test_on_input_message_roundtrip() -> None:
    """端到端：事件回调 → 转换 → 入队 → 广播（回归无 AttributeError/NoneType）"""
    svc = _make_service()
    svc._danmaku_callback = AsyncMock()
    await svc.start()
    try:
        await svc.event_bus.emit(CoreEvents.ROOM_MESSAGE_DANMAKU, _make_payload(), source="console")
        await svc.event_bus.wait_until_drained()
    finally:
        await svc.stop()
        await svc.event_bus.cleanup()
    assert len(svc.messages) == 1
    svc._danmaku_callback.assert_awaited_once()


async def test_on_input_message_missing_user_fallback() -> None:
    svc = _make_service()
    await svc.start()
    try:
        await svc.event_bus.emit(CoreEvents.ROOM_MESSAGE_DANMAKU, _make_payload(), source="console")
        await svc.event_bus.wait_until_drained()
    finally:
        await svc.stop()
        await svc.event_bus.cleanup()
    assert svc.messages[0].user_name == "观众A"


async def test_input_message_arrives_via_event_bus() -> None:
    """订阅走组件自己的 start()：总线发 room.message.danmaku，消息进队列并广播给前端回调。"""
    event_bus = EventBus()
    svc = DanmakuWidgetService(event_bus=event_bus)
    received: list[dict] = []

    async def _fake_ws_send(data: dict) -> None:
        received.append(data)

    svc.set_danmaku_callback(_fake_ws_send)
    await svc.start()
    try:
        await event_bus.emit(CoreEvents.ROOM_MESSAGE_DANMAKU, _make_payload(), source="test")
        await event_bus.wait_until_drained()
    finally:
        await svc.stop()
        await event_bus.cleanup()

    assert len(svc.messages) == 1 and svc.messages[0].content == "主播好可爱"
    # 广播帧只断言前端渲染依赖的关键字段，整体 dict 版式以 model_dump 为准不逐字段绑死
    assert len(received) == 1
    frame = received[0]
    assert frame["type"] == "new_message"
    assert frame["message"]["message_type"] == "text"
    assert frame["message"]["user_name"] == "观众A"
    assert frame["message"]["content"] == "主播好可爱"


async def test_event_after_stop_is_not_displayed() -> None:
    """stop 摘除全部 room.message 订阅：之后到达的消息不再上屏。"""
    event_bus = EventBus()
    svc = DanmakuWidgetService(event_bus=event_bus)
    await svc.start()
    await svc.stop()
    try:
        await event_bus.emit(CoreEvents.ROOM_MESSAGE_DANMAKU, _make_payload(), source="test")
        await event_bus.wait_until_drained()
        assert len(svc.messages) == 0
    finally:
        await event_bus.cleanup()
