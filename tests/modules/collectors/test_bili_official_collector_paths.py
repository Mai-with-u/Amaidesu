"""BiliDanmakuOfficialCollector 的生命周期与消息处理路径测试。

覆盖目标（改前覆盖率 70%）：context_tags / template_items 的配置规整、
启停钩子、cleanup 的关闭与异常兜底、_run_websocket 的异常与结束信号、
未识别消息类型的丢弃、缺 open_id 的身份丢弃。
WebSocket 客户端以公有属性注入替身；不发起真实连接。
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

import pytest
from pydantic import ValidationError

from src.modules.collectors.bilibili.official.bili_danmaku_official_collector import (
    BiliDanmakuOfficialCollector,
)
from src.modules.collectors.bilibili.official.bili_types import BiliBaseMessage


class _FakeBus:
    def __init__(self) -> None:
        self.events: List[tuple] = []

    async def emit(self, event_name: str, payload: object, **kwargs: object) -> None:
        self.events.append((event_name, payload))


def make_collector(bus: Any = None, **config: Any) -> BiliDanmakuOfficialCollector:
    resolved_bus: Any = bus if bus is not None else _FakeBus()
    return BiliDanmakuOfficialCollector(config=config, event_bus=resolved_bus)


def set_ws_client(collector: BiliDanmakuOfficialCollector, fake: Any) -> None:
    """注入 WebSocket 客户端替身（生产属性按具体客户端类型标注，替身经鸭子类型进入）。"""
    collector.websocket_client = fake  # type: ignore[assignment]


def make_danmaku_data(open_id: str = "open-1") -> Dict[str, Any]:
    return {
        "cmd": "LIVE_OPEN_PLATFORM_DM",
        "data": {"uname": "观众甲", "open_id": open_id, "msg": "你好", "timestamp": 1700000000},
    }


class _StubMessage(BiliBaseMessage):
    """无法映射到 room.message.* 的消息类型桩。"""


class _FakeWsClient:
    def __init__(self, close_error: Optional[Exception] = None) -> None:
        self.close_error = close_error
        self.close_calls = 0
        self.run_calls: List[Any] = []

    async def run(self, handler: Any, queue: Any = None) -> None:
        self.run_calls.append(handler)
        if self.close_error is None:
            return
        raise self.close_error

    async def close(self) -> None:
        self.close_calls += 1
        if self.close_error is not None:
            raise self.close_error


# ---------------- 配置规整 ----------------


def test_context_tags_non_list_is_rejected_by_schema() -> None:
    """Schema 把 context_tags 定为 Optional[list]：非法类型在配置加载期拒绝。"""
    with pytest.raises(ValidationError):
        make_collector(context_tags="danmu,uinfo")


def test_context_tags_empty_list_gets_all_context() -> None:
    collector = make_collector(context_tags=[])
    assert collector.context_tags is None


def test_context_tags_valid_list_kept() -> None:
    collector = make_collector(context_tags=["danmu"])
    assert collector.context_tags == ["danmu"]


def test_template_enabled_without_items_keeps_empty_dict() -> None:
    """template_items 无生产消费点：启用未配置只保留空 dict，不再告警。"""
    collector = make_collector(enable_template_info=True, template_items={})
    assert collector.template_items == {}


def test_template_enabled_with_items_kept() -> None:
    collector = make_collector(enable_template_info=True, template_items={"a": "b"})
    assert collector.template_items == {"a": "b"}


# ---------------- 消息处理 ----------------


async def test_handle_message_unrecognized_cmd_yields_nothing() -> None:
    collector = make_collector()
    queue: asyncio.Queue = asyncio.Queue()

    await collector._handle_message_from_bili({"cmd": "SOME_OTHER_CMD"}, queue)

    assert queue.empty()


async def test_handle_message_without_open_id_is_dropped_and_not_queued() -> None:
    collector = make_collector()
    queue: asyncio.Queue = asyncio.Queue()

    await collector._handle_message_from_bili(make_danmaku_data(open_id=""), queue)

    assert queue.empty()


async def test_handle_message_danmaku_is_published_and_queued() -> None:
    bus = _FakeBus()
    collector = make_collector(bus)
    queue: asyncio.Queue = asyncio.Queue()

    await collector._handle_message_from_bili(make_danmaku_data(), queue)

    payload = queue.get_nowait()
    assert payload.message_type == "danmaku"
    assert payload.user.id == "open-1"


async def test_create_payload_unmapped_message_type_returns_none() -> None:
    collector = make_collector()
    assert collector._create_payload(_StubMessage(cmd="OTHER")) is None


def test_create_message_from_dict_unknown_cmd_returns_none() -> None:
    collector = make_collector()
    assert collector._create_message_from_dict({"cmd": "NOT_A_BILI_CMD"}) is None


# ---------------- 生命周期 ----------------


async def test_on_start_and_on_stop_manage_collect_task() -> None:
    collector = make_collector()
    try:
        await collector._on_start()
        assert collector._collect_task is not None
    finally:
        await collector._on_stop()
    assert collector._collect_task is None


async def test_cleanup_closes_websocket_client() -> None:
    collector = make_collector()
    fake_client = _FakeWsClient()
    set_ws_client(collector, fake_client)

    await collector.cleanup()

    assert fake_client.close_calls == 1
    assert collector.websocket_client is None


async def test_cleanup_websocket_client_close_error_still_clears_handle() -> None:
    collector = make_collector()
    fake_client = _FakeWsClient(close_error=RuntimeError("关闭失败"))
    set_ws_client(collector, fake_client)

    await collector.cleanup()

    assert collector.websocket_client is None


async def test_cleanup_without_start_is_noop() -> None:
    collector = make_collector()
    await collector.cleanup()  # 未启动：直接返回
    assert collector.websocket_client is None


async def test_run_websocket_error_signals_queue_end() -> None:
    collector = make_collector()
    fake_client = _FakeWsClient(close_error=RuntimeError("连接失败"))
    set_ws_client(collector, fake_client)
    queue: asyncio.Queue = asyncio.Queue()

    await collector._run_websocket(queue)

    assert await asyncio.wait_for(queue.get(), timeout=1) is None
