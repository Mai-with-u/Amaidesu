"""BiliDanmakuCollector（旧版轮询）的 API 响应处理与坏数据丢弃路径测试。

覆盖目标（改前覆盖率 42%）：会话缺失跳过、非 200 状态、API 错误码、
空列表、水位线过滤、emit 门控、缺文本/缺 uid 丢弃、网络错误分类处理。
不测真实网络请求；HTTP 交互全部注入假会话。
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import aiohttp

from src.modules.collectors.bilibili.legacy import BiliDanmakuCollector
from src.modules.events.names import CoreEvents

from tests.modules.collectors.fakes import FakeBiliResponse, FakeBiliSession


class _FakeBus:
    def __init__(self) -> None:
        self.events: List[tuple] = []

    async def emit(self, event_name: str, payload: object, **kwargs: object) -> None:
        self.events.append((event_name, payload))


def make_collector(bus: Any = None, **config: Any) -> BiliDanmakuCollector:
    config.setdefault("room_id", 123)
    config.setdefault("poll_interval", 1)
    resolved_bus: Any = bus if bus is not None else _FakeBus()
    return BiliDanmakuCollector(config=config, event_bus=resolved_bus)


def make_danmaku(uid: Any = 1, text: str = "你好", ts: int = 0) -> Dict[str, Any]:
    return {"uid": uid, "text": text, "nickname": f"用户{uid}", "check_info": {"ts": ts}}


def api_ok(room: List[Dict[str, Any]]) -> FakeBiliResponse:
    return FakeBiliResponse(json_data={"code": 0, "data": {"room": room}})


def future_ts_seconds(offset: int = 10) -> int:
    """比当前时间晚 offset 秒的时间戳（保证通过毫秒水位线过滤）。"""
    import time

    return int(time.time()) + offset


# ---------------- 会话状态 ----------------


async def test_fetch_skips_when_session_missing() -> None:
    collector = make_collector()
    collector._session = None
    assert [item async for item in collector._fetch_and_process()] == []


# ---------------- 非成功响应 ----------------


async def test_fetch_non_200_status_yields_nothing() -> None:
    collector = make_collector()
    collector._session = FakeBiliSession(response=FakeBiliResponse(status=502))
    # 命中 502 后按 2 倍轮询间隔休眠再返回（poll_interval=1 → 2 秒）
    assert [item async for item in collector._fetch_and_process()] == []


# ---------------- API 错误码与空数据 ----------------


async def test_fetch_api_error_code_yields_nothing() -> None:
    collector = make_collector()
    collector._session = FakeBiliSession(response=FakeBiliResponse(json_data={"code": -400, "message": "请求错误"}))
    assert [item async for item in collector._fetch_and_process()] == []


async def test_fetch_empty_room_list_yields_nothing() -> None:
    collector = make_collector()
    collector._session = FakeBiliSession(response=api_ok([]))
    assert [item async for item in collector._fetch_and_process()] == []


# ---------------- 正常数据与水位线 ----------------


async def test_fetch_yields_new_danmakus_sorted_and_publishes() -> None:
    bus = _FakeBus()
    collector = make_collector(bus)
    ts = future_ts_seconds()
    collector._session = FakeBiliSession(
        response=api_ok([make_danmaku(uid=1, text="第二条", ts=ts + 2), make_danmaku(uid=2, text="第一条", ts=ts + 1)])
    )

    payloads = [item async for item in collector._fetch_and_process()]

    assert [p.content for p in payloads] == ["第一条", "第二条"]
    assert all(p.platform == "bilibili" for p in payloads)
    assert bus.events == [(CoreEvents.ROOM_MESSAGE_DANMAKU, p) for p in payloads]
    assert collector._latest_timestamp == (ts + 2) * 1000


async def test_fetch_filters_items_at_or_below_watermark() -> None:
    collector = make_collector()
    ts_old = future_ts_seconds(-100)
    ts_new = future_ts_seconds(10)
    collector._latest_timestamp = (ts_new - 5) * 1000
    collector._session = FakeBiliSession(
        response=api_ok([make_danmaku(uid=1, ts=ts_old), make_danmaku(uid=2, ts=ts_new - 5)])
    )

    assert [item async for item in collector._fetch_and_process()] == []


async def test_fetch_emit_gate_off_still_yields_but_no_events() -> None:
    bus = _FakeBus()
    collector = make_collector(bus, emit_semantic_events=False)
    ts = future_ts_seconds()
    collector._session = FakeBiliSession(response=api_ok([make_danmaku(uid=1, ts=ts)]))

    payloads = [item async for item in collector._fetch_and_process()]

    assert len(payloads) == 1
    assert bus.events == []


# ---------------- 网络错误分类 ----------------


async def test_fetch_client_error_yields_nothing() -> None:
    collector = make_collector()
    collector._session = FakeBiliSession(error=aiohttp.ClientError("网络断了"))
    assert [item async for item in collector._fetch_and_process()] == []


async def test_fetch_timeout_error_yields_nothing() -> None:
    collector = make_collector()
    collector._session = FakeBiliSession(error=asyncio.TimeoutError())
    assert [item async for item in collector._fetch_and_process()] == []


async def test_fetch_unexpected_error_yields_nothing() -> None:
    collector = make_collector()
    collector._session = FakeBiliSession(error=KeyError("意外错误"))
    assert [item async for item in collector._fetch_and_process()] == []


# ---------------- 载荷构造的坏数据丢弃 ----------------


async def test_create_message_without_text_returns_none() -> None:
    collector = make_collector()
    item = make_danmaku(uid=1)
    item["text"] = ""
    assert await collector._create_danmaku_message(item) is None


async def test_create_message_without_uid_is_dropped_once_with_warning() -> None:
    collector = make_collector()
    item = make_danmaku(uid=0, text="没有身份")

    assert await collector._create_danmaku_message(item) is None

    # 同类弹幕再次出现仍丢弃（warning 只记第一次）
    item2 = make_danmaku(uid=None, text="还是没有身份")
    assert await collector._create_danmaku_message(item2) is None


async def test_create_message_uses_api_timestamp_with_now_fallback() -> None:
    collector = make_collector()
    ts = future_ts_seconds()

    with_ts = await collector._create_danmaku_message(make_danmaku(uid=1, ts=ts))
    without_ts = await collector._create_danmaku_message({"uid": 2, "text": "缺时间戳"})

    assert with_ts is not None and with_ts.timestamp_ms == ts * 1000
    assert without_ts is not None and without_ts.timestamp_ms > 0


# ---------------- 生命周期 ----------------


async def test_cleanup_closes_open_session_once() -> None:
    collector = make_collector()
    session = FakeBiliSession(response=api_ok([]))
    collector._session = session

    await collector.cleanup()

    assert session.closed_count == 1
