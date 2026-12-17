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
from tests.modules.maigo_sync.fakes import StubMaiGOClient


def _make_bridge(bus: EventBus, client: StubMaiGOClient) -> MaiGOBridge:
    """观测面测试用的桥接器：无落盘、退避为空、心跳间隔拉满避免真实定时器驱动。"""
    bridge = MaiGOBridge(event_bus=bus, client=client, retry_delays_ms=(), heartbeat_interval_ms=60_000)
    bridge.lifecycle.setup()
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
    client_stub = StubMaiGOClient()
    client_stub.base_url = "http://127.0.0.1:8768"
    client_stub.branches_response = {
        "branches": [
            {"branch_id": "amaidesu", "mode": "streaming", "status": "online", "detail": {}, "last_seen_ms": 5}
        ],
        "recent_sessions": [],
    }
    bridge = _make_bridge(bus, client_stub)
    client = await api(maigo_sync_status=bridge.sync_status)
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
        await bridge.lifecycle.stop()


async def test_health_wall_maigo_domain_states(api) -> None:
    """健康墙 maigo 域全状态表：disabled / unknown（未开播与待首跳）/ ok / degraded / offline。"""
    # 未装配 → disabled（配置上就没开，非故障）
    client = await api()
    body = (await client.get("/api/v1/system/health")).json()
    assert body["domains"]["maigo"][0]["state"] == "disabled"

    bus = EventBus()
    stub = StubMaiGOClient()
    bridge = _make_bridge(bus, stub)
    client = await api(maigo_sync_status=bridge.sync_status)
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
        assert await bridge.agent_view.flush_heartbeat() is True
        body = (await client.get("/api/v1/system/health")).json()
        assert body["domains"]["maigo"][0]["state"] == "ok"

        # 成功过后失败 → degraded（待下一次心跳确认恢复）
        stub.fail_heartbeat = RuntimeError("MaiGO 离线")
        assert await bridge.agent_view.flush_heartbeat() is False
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
        assert await bridge.agent_view.flush_heartbeat() is False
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
        await bridge.lifecycle.stop()


async def test_maigo_content_endpoints_degrade_when_service_absent(api) -> None:
    """同步内容读取服务未装配（缺库/未接线）时七个端点按 available=false 降级，不返回 503。"""
    client = await api()
    for path in (
        "/content/backfill/l1",
        "/content/backfill/l0",
        "/content/backfill/l2",
        "/content/checkins",
        "/content/received",
    ):
        resp = await client.get(f"/api/v1/maigo-sync{path}")
        assert resp.status_code == 200 and resp.json()["available"] is False
    resp = await client.get("/api/v1/maigo-sync/content/backfill/l0/1")
    assert resp.status_code == 200 and resp.json()["available"] is False
    resp = await client.get("/api/v1/maigo-sync/content/checkins/1")
    assert resp.status_code == 200 and resp.json()["available"] is False and resp.json()["found"] is False


async def test_maigo_content_endpoints_serve_backfill_state_and_journals(api, tmp_path) -> None:
    """装配后：推发按断点文件枚举、签入/接收按旁路留档返回，分页与 kind 过滤生效。"""

    import json

    from src.modules.maigo_sync import (
        CheckinSentLog,
        MaigoSyncContentService,
        ReceivedItemLog,
        SyncedContentReader,
    )
    from src.modules.storage.database import SQLiteDatabase
    from src.modules.types.session_kind import SESSION_KIND_LIVE

    db_file = tmp_path / "amaidesu.db"
    state_file = tmp_path / "maigo_backfill_state.json"
    db = SQLiteDatabase(db_file)
    await db.initialize()
    try:
        sid = await db.sessions.insert_live_session(
            stream_id="live-1",
            platform="bilibili",
            kind=SESSION_KIND_LIVE,
            started_at_ms=1_795_000_000_000,
            title="契约场",
        )
        chat_id = await db.chat.insert_live_chat(
            live_session_id=sid,
            timestamp_ms=1_795_000_100_000,
            sender_role="assistant",
            content="契约场的证据句",
            message_type="speech",
        )
        line_id = await db.archive.insert_line(
            live_session_id=sid,
            text="契约档案行",
            quote="契约原话",
            evidence_chat_id=chat_id,
            game="minecraft",
            save_id="s1",
        )
    finally:
        await db.close()
    assert line_id > 0
    state_file.write_text(
        json.dumps(
            {
                "state_version": 2,
                "completed_l1_keys": [f"backfill-amaidesu-archive-{line_id}"],
                "completed_archive_sessions": [sid],
            }
        ),
        encoding="utf-8",
    )
    sent_log = CheckinSentLog(tmp_path / "maigo_checkin_sent.jsonl")
    received_log = ReceivedItemLog(tmp_path / "maigo_received.jsonl")
    sent_log.append_sent(
        live_session_id=sid,
        title="契约场",
        checkout_id="chk-1",
        sent_at_ms=1_795_000_900_000,
        discarded=False,
        payload={"archive_lines": [{"text": "契约档案行"}], "promises": []},
    )
    received_log.append_signal(
        live_session_id=sid,
        signal_id=5,
        kind="action",
        requester="憧憬少",
        content="看看契约",
        status="pending",
        reply_back=True,
        reply_note="",
        created_at_ms=1_795_000_200_000,
        received_at_ms=1_795_000_200_500,
    )
    service = MaigoSyncContentService(
        reader=SyncedContentReader(db_path=db_file, state_path=state_file),
        checkin_sent_log=sent_log,
        received_log=received_log,
    )
    client = await api(maigo_content=service)
    base = "/api/v1/maigo-sync/content"

    body = (await client.get(f"{base}/backfill/l1")).json()
    assert body["available"] is True and body["total"] == 1
    assert body["items"][0]["summary"] == "契约档案行"

    body = (await client.get(f"{base}/backfill/l0")).json()
    assert body["total"] == 1 and body["items"][0]["id"] == sid
    body = (await client.get(f"{base}/backfill/l0/{sid}")).json()
    assert body["in_backfill"] is True and body["total"] == 1
    assert body["records"][0]["record_type"] == "archive_line"

    body = (await client.get(f"{base}/backfill/l2")).json()
    assert body["interactions_total"] == 0 and body["world_total"] == 0

    body = (await client.get(f"{base}/checkins")).json()
    assert body["total"] == 1 and body["items"][0]["live_session_id"] == sid
    assert body["items"][0]["archive_line_count"] == 1
    body = (await client.get(f"{base}/checkins/{sid}")).json()
    assert body["found"] is True and body["payload"]["archive_lines"] == [{"text": "契约档案行"}]

    body = (await client.get(f"{base}/received")).json()
    assert body["total"] == 1 and body["items"][0]["kind"] == "signal"
    body = (await client.get(f"{base}/received?kind=checkout_brief")).json()
    assert body["total"] == 0
