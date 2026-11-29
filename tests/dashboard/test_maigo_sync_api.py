"""「Maigo 同步」观测端点与健康墙 maigo 域状态测试。

覆盖两条线：``[maigo_sync]`` 未启用时四个端点的缺席降级；桥接器装配后
状态/在线态透传与健康墙全状态表（disabled/unknown/ok/degraded/offline）。
"""

from __future__ import annotations

from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.live import LiveStartedPayload
from src.modules.maigo_sync import MaiGOBridge
from src.modules.types.session_kind import SESSION_KIND_LIVE
from tests.modules.maigo_sync.test_maigo_sync import _StubMaiGOClient


def _make_bridge(bus: EventBus, client: _StubMaiGOClient) -> MaiGOBridge:
    """观测面测试用的桥接器：无落盘、退避为空、心跳间隔拉满避免真实定时器驱动。"""
    bridge = MaiGOBridge(event_bus=bus, client=client, retry_delays_ms=(), heartbeat_interval_ms=60_000)
    bridge.setup()
    return bridge


async def test_maigo_sync_endpoints_degrade_when_bridge_absent(api) -> None:
    """[maigo_sync] 未启用是配置选择：四个端点按缺席降级，不返回 503。"""
    client = await api()
    resp = await client.get("/api/v1/maigo-sync/status")
    assert resp.status_code == 200
    assert resp.json() == {
        "assembled": False,
        "branch_id": "",
        "base_url": "",
        "live": False,
        "live_session_id": None,
        "session_title": "",
        "segment_title": "",
        "started_at_ms": None,
        "save_id": None,
        "checkout_id": "",
        "brief_etag": "",
        "checkout_failed_sessions": [],
        "topic_cards": {"total": 0, "used": 0},
        "consumed_seed_count": 0,
        "pending_seed_count": 0,
        "open_signals": [],
        "heartbeat_interval_ms": 0,
        "heartbeat_loop_alive": False,
        "sse_loop_alive": False,
        "last_heartbeat_ok_ms": 0,
        "last_error": "",
        "sessions_pending_checkin": [],
    }
    resp = await client.get("/api/v1/maigo-sync/backfill")
    assert resp.status_code == 200 and resp.json()["available"] is False
    resp = await client.get("/api/v1/maigo-sync/pending")
    assert resp.status_code == 200 and resp.json()["items"] == []
    resp = await client.get("/api/v1/maigo-sync/remote-overview")
    body = resp.json()
    assert body["ok"] is False and body["error"] == "MaiGO 同步未启用"


async def test_maigo_sync_status_passes_bridge_snapshot_and_remote_overview(api) -> None:
    """装配后快照逐字段透传；开播签出刷新本场状态；分支查询透传服务端在线态。"""
    bus = EventBus()
    client_stub = _StubMaiGOClient()
    client_stub.base_url = "http://127.0.0.1:8768"
    client_stub.branches_response = {
        "branches": [
            {"branch_id": "amaidesu", "mode": "streaming", "status": "online", "detail": {}, "last_seen_ms": 5}
        ],
        "recent_sessions": [],
    }
    bridge = _make_bridge(bus, client_stub)
    client = await api(maigo_bridge=bridge)
    try:
        body = (await client.get("/api/v1/maigo-sync/status")).json()
        assert body["assembled"] is True and body["base_url"] == "http://127.0.0.1:8768"
        assert body["live"] is False

        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=81, kind=SESSION_KIND_LIVE, title="观测场", started_at_ms=1_000),
            source="test",
        )
        await bus.wait_until_drained()
        body = (await client.get("/api/v1/maigo-sync/status")).json()
        assert body["live"] is True
        assert body["live_session_id"] == 81
        assert body["session_title"] == "观测场"
        assert body["checkout_id"] == "chk-101"

        body = (await client.get("/api/v1/maigo-sync/remote-overview")).json()
        assert body["ok"] is True
        assert body["branches"][0]["branch_id"] == "amaidesu"
    finally:
        await bridge.stop()


async def test_health_wall_maigo_domain_states(api) -> None:
    """健康墙 maigo 域全状态表：disabled / unknown（未开播与待首跳）/ ok / degraded / offline。"""
    # 未装配 → disabled（配置上就没开，非故障）
    client = await api()
    body = (await client.get("/api/v1/system/health")).json()
    assert body["domains"]["maigo"][0]["state"] == "disabled"

    bus = EventBus()
    stub = _StubMaiGOClient()
    bridge = _make_bridge(bus, stub)
    client = await api(maigo_bridge=bridge)
    try:
        # 已装配、未开播 → unknown（跨端连接在开播签出时才建立）
        body = (await client.get("/api/v1/system/health")).json()
        assert body["domains"]["maigo"][0]["state"] == "unknown"

        # 开播后、首跳成功前 → unknown（等待首次心跳）
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=82, kind=SESSION_KIND_LIVE, started_at_ms=1_000),
            source="test",
        )
        await bus.wait_until_drained()
        body = (await client.get("/api/v1/system/health")).json()
        assert body["domains"]["maigo"][0]["state"] == "unknown"

        # 心跳成功 → ok
        assert await bridge.flush_heartbeat() is True
        body = (await client.get("/api/v1/system/health")).json()
        assert body["domains"]["maigo"][0]["state"] == "ok"

        # 成功过后失败 → degraded（待下一次心跳确认恢复）
        stub.fail_heartbeat = RuntimeError("MaiGO 离线")
        assert await bridge.flush_heartbeat() is False
        body = (await client.get("/api/v1/system/health")).json()
        assert body["domains"]["maigo"][0]["state"] == "degraded"

        # 新场次签出后从未心跳成功 → offline
        stub.fail_heartbeat = None
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=83, kind=SESSION_KIND_LIVE, started_at_ms=2_000),
            source="test",
        )
        await bus.wait_until_drained()
        stub.fail_heartbeat = RuntimeError("MaiGO 离线")
        assert await bridge.flush_heartbeat() is False
        body = (await client.get("/api/v1/system/health")).json()
        assert body["domains"]["maigo"][0]["state"] == "offline"

        # 签出失败 → degraded（本场单机模式）
        stub.fail_checkout = ConnectionError("connection refused")
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=84, kind=SESSION_KIND_LIVE, started_at_ms=3_000),
            source="test",
        )
        await bus.wait_until_drained()
        body = (await client.get("/api/v1/system/health")).json()
        assert body["domains"]["maigo"][0]["state"] == "degraded"
        assert "单机" in body["domains"]["maigo"][0]["detail"]
    finally:
        await bridge.stop()
