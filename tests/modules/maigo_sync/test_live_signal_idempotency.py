"""跨端便条更新幂等：重复 done 不重复外发/上传，迟到的服务端未结快照不覆盖本地结单。"""

from __future__ import annotations

import asyncio
from typing import Any, List

from src.modules.events.event_bus import EventBus
from src.modules.events.payloads.live import LiveStartedPayload
from src.modules.maigo_sync import LiveSignalEntry
from src.modules.types.session_kind import SESSION_KIND_LIVE
from tests.modules.maigo_sync.fakes import StubMaiGOClient
from tests.modules.maigo_sync.helpers import make_bridge


async def test_duplicate_done_update_is_idempotent_and_stale_pending_cannot_reopen_it() -> None:
    now_val = 1_800_200_000_000
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = make_bridge(bus, client, sse_enabled=False, clock_ms=lambda: now_val)
    delivered: List[LiveSignalEntry] = []

    async def _handler(entry: LiveSignalEntry) -> bool:
        delivered.append(entry)
        return True

    bridge.lifecycle.bind_signal_handler(_handler)
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=104, kind=SESSION_KIND_LIVE)
        )
        first = await bridge.agent_view.update_live_signal(72, status="done", result="水放进终端啦")
        assert first["ok"] is True
        assert len(client.signal_patches) == 1

        # 连续重复 done：幂等成功，不再次 PATCH，也不重复记录 highlight/receipt
        for _ in range(3):
            duplicate = await bridge.agent_view.update_live_signal(72, status="done", result="水放进终端啦")
            assert duplicate["ok"] is True and duplicate.get("idempotent") is True
            assert duplicate["result"] == "水放进终端啦"
        assert len(client.signal_patches) == 1
        assert len(bridge.agent_view.open_live_signals()) == 0

        # 服务端迟到的 pending 快照不能把已结单便条改回未结
        client.pending_signals = [
            {
                "id": 72,
                "kind": "action",
                "requester": "群友甲",
                "content": "往营地放一桶水",
                "status": "pending",
                "reply_back": True,
                "created_at_ms": now_val,
            }
        ]
        assert await bridge.agent_view.flush_heartbeat() is True
        assert bridge.agent_view.open_live_signals() == []
    finally:
        await bridge.lifecycle.stop()


async def test_concurrent_done_updates_are_serialized_and_patch_once() -> None:
    """两个 Agent 同时提交同一便条 done：锁内第二个看到第一个的回执，只上传/PATCH 一次。"""
    now_val = 1_800_200_100_000
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = make_bridge(bus, client, sse_enabled=False, clock_ms=lambda: now_val)
    started = asyncio.Event()
    release = asyncio.Event()
    patch_calls = 0

    async def slow_patch(checkout_id: str, signal_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal patch_calls
        patch_calls += 1
        started.set()
        await release.wait()
        client.signal_patches.append((checkout_id, int(signal_id), dict(payload)))
        return {"id": int(signal_id), "checkout_id": checkout_id, **payload}

    client.patch_signal = slow_patch  # type: ignore[method-assign]
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=105, kind=SESSION_KIND_LIVE)
        )
        first_task = asyncio.create_task(bridge.agent_view.update_live_signal(72, status="done", result="水放进终端啦"))
        await started.wait()
        second_task = asyncio.create_task(
            bridge.agent_view.update_live_signal(72, status="done", result="水放进终端啦")
        )
        await asyncio.sleep(0)
        release.set()
        first, second = await asyncio.gather(first_task, second_task)
        assert first["ok"] is True and second["ok"] is True
        assert patch_calls == 1 and len(client.signal_patches) == 1
    finally:
        await bridge.lifecycle.stop()


async def test_stale_snapshot_keeps_accepted_receipt_and_done_without_entry() -> None:
    """本地已回写的 accepted/deferred 不被迟到 pending 覆盖；表外编号 done 后也不能再改回。"""
    now_val = 1_800_200_200_000
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = make_bridge(bus, client, sse_enabled=False, clock_ms=lambda: now_val)
    delivered: List[LiveSignalEntry] = []

    async def _handler(entry: LiveSignalEntry) -> bool:
        delivered.append(entry)
        return True

    bridge.lifecycle.bind_signal_handler(_handler)
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=106, kind=SESSION_KIND_LIVE)
        )
        accepted = await bridge.agent_view.update_live_signal(88, status="accepted", result="正在整理")
        assert accepted["ok"] is True
        client.pending_signals = [
            {
                "id": 88,
                "kind": "action",
                "requester": "群友甲",
                "content": "整理箱子",
                "status": "pending",
                "reply_back": True,
                "created_at_ms": now_val,
            }
        ]
        assert await bridge.agent_view.flush_heartbeat() is True
        assert bridge.agent_view.open_live_signals()[0].status == "accepted"
        assert delivered == [], "本地已受理的便条不因迟到旧快照再次投递"

        out_of_table = await bridge.agent_view.update_live_signal(999, status="done", result="表外结单")
        assert out_of_table["ok"] is True
        client.pending_signals = [
            {
                "id": 999,
                "kind": "action",
                "requester": "群友乙",
                "content": "表外便条",
                "status": "pending",
                "reply_back": True,
                "created_at_ms": now_val,
            }
        ]
        assert await bridge.agent_view.flush_heartbeat() is True
        assert [item.id for item in bridge.agent_view.open_live_signals()] == [88]
        blocked = await bridge.agent_view.update_live_signal(999, status="delivered", result="改回未结")
        assert blocked["ok"] is False
    finally:
        await bridge.lifecycle.stop()


async def test_explicit_correction_reopens_known_signal_without_reusing_old_delivery() -> None:
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = make_bridge(bus, client, sse_enabled=False, clock_ms=lambda: 1_800_200_000_000)

    async def accept(entry: LiveSignalEntry) -> bool:
        return True

    bridge.lifecycle.bind_signal_handler(accept)
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=105, kind=SESSION_KIND_LIVE)
        )
        client.pending_signals = [
            {"id": 8, "visibility": "private", "content": "私聊", "kind": "action"},
            {"id": 9, "kind": "action", "content": "带甲认路", "status": "pending"},
        ]
        assert await bridge.agent_view.flush_heartbeat()
        assert [entry.id for entry in bridge.agent_view.open_live_signals()] == [9]
        update = bridge.agent_view.update_live_signal
        assert (await update(9, status="done", result="已交给甲"))["ok"]
        assert not (await update(9, status="accepted"))["ok"]
        assert not (await update(9, status="correct", result=""))["ok"]
        assert not (await update(8, status="correct", result="其他场次"))["ok"]
        client.fail_signal_patch = RuntimeError("连接中断")
        assert not (await update(9, status="correct", result="应带乙认路"))["ok"]
        assert not bridge.agent_view.open_live_signals()
        assert "已交给甲" in bridge.agent_view.session_receipts()
        client.fail_signal_patch = None
        corrected = await update(9, status="correct", result="应带乙认路")
        assert corrected["ok"] and corrected["status"] == "accepted"
        assert client.signal_patches[-1][2] == {
            "status": "accepted",
            "reply_note": "更正：应带乙认路",
            "media_id": "",
            "corrected_content": "应带乙认路",
        }
        assert bridge.agent_view.open_live_signals()[0].reply_note == "更正：应带乙认路"
        assert "已交给甲" not in bridge.agent_view.session_receipts()
        count = len(client.signal_patches)
        assert (await update(9, status="correct", result="应带乙认路"))["idempotent"]
        assert len(client.signal_patches) == count
        assert (await update(9, status="accepted", result="正在带路"))["ok"]
        assert bridge.agent_view.open_live_signals()[0].content == "应带乙认路"
        assert (await update(9, status="done", result="乙已经确认"))["ok"]
        assert not bridge.agent_view.open_live_signals()
    finally:
        await bridge.lifecycle.stop()
