"""MaiGO 同步观测面测试：快照、待补推记录与远端概览透传。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.live import LiveEndedPayload, LiveStartedPayload
from src.modules.maigo_sync.checkin_payload import SessionArtifacts
from src.modules.types.session_kind import SESSION_KIND_LIVE
from tests.modules.maigo_sync.fakes import StubMaiGOClient
from tests.modules.maigo_sync.helpers import make_bridge


async def test_observation_snapshot_pending_checkins_and_remote_overview(tmp_path: Path) -> None:
    """观测面接缝：快照反映签出/话头/便条/心跳状态，待补推记录带失败上下文，分支查询可透传。"""
    pending_path = tmp_path / "maigo_checkin_pending.jsonl"
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = make_bridge(
        bus,
        client,
        pending_log_path=pending_path,
        clock_ms=lambda: 5_000,
    )
    bridge.lifecycle.setup()
    try:
        # 未开播快照：基线值；base_url 取协议声明字段（替身默认空串）
        snap = bridge.sync_status.snapshot()
        assert snap["live"] is False and snap["live_session_id"] is None
        assert snap["checkout_id"] == "" and snap["checkout_failed_sessions"] == []
        assert snap["base_url"] == ""
        assert snap["last_heartbeat_ok_ms"] == 0 and snap["last_error"] == ""

        # 签出失败场次进入快照的降级名单
        client.fail_checkout = ConnectionError("offline")
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=71, kind=SESSION_KIND_LIVE, started_at_ms=1_000),
            source="test",
        )
        await bus.wait_until_drained()
        snap = bridge.sync_status.snapshot()
        assert snap["live"] is False and snap["checkout_failed_sessions"] == [71]

        # 正常签出：话头卡计数、选用计数、心跳成功时刻与循环存活可见
        client.fail_checkout = None
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=72, kind=SESSION_KIND_LIVE, title="观测场", started_at_ms=2_000),
            source="test",
        )
        await bus.wait_until_drained()
        bridge.agent_view.mark_card_used(-21)
        assert await bridge.agent_view.flush_heartbeat() is True
        snap = bridge.sync_status.snapshot()
        assert snap["live"] is True and snap["live_session_id"] == 72
        assert snap["session_title"] == "观测场" and snap["checkout_id"] == "chk-101"
        assert snap["topic_cards"] == {"total": 1, "used": 1}
        assert snap["consumed_seed_count"] == 1 and snap["pending_seed_count"] == 0
        assert snap["last_heartbeat_ok_ms"] == 5_000
        assert snap["heartbeat_loop_alive"] is True
        assert snap["sse_loop_alive"] is True  # 替身已实现 SSE 流（空通知挂起），循环随签出启动

        # 副屏便条：随心跳拉回后进入未结案清单（未绑定投递回调时保持 pending）
        client.pending_signals = [
            {
                "id": 33,
                "kind": "action",
                "requester": "羊羊",
                "content": "帮我看看机器",
                "status": "pending",
                "created_at_ms": 4_000,
            }
        ]
        assert await bridge.agent_view.flush_heartbeat() is True
        signals = bridge.sync_status.snapshot()["open_signals"]
        assert len(signals) == 1
        assert signals[0] == {
            "signal_id": 33,
            "kind": "action",
            "requester": "羊羊",
            "content": "帮我看看机器",
            "status": "pending",
            "reply_back": True,
            "reply_note": "",
            "created_at_ms": 4_000,
        }

        # 分支查询透传服务端列表
        client.branches_response = {
            "branches": [
                {"branch_id": "amaidesu", "mode": "streaming", "status": "online", "detail": {}, "last_seen_ms": 4_500},
            ],
            "recent_sessions": [
                {
                    "branch_id": "amaidesu",
                    "external_session_id": "72",
                    "title": "观测场",
                    "active": True,
                    "started_at_ms": 2_000,
                    "last_heartbeat_ms": 4_900,
                    "ended_at_ms": None,
                }
            ],
        }
        overview = await bridge.sync_status.remote_overview()
        assert overview["ok"] is True
        assert overview["branches"][0]["branch_id"] == "amaidesu"
        assert overview["recent_sessions"][0]["active"] is True

        # 签入重试用尽 → 待补推记录带场次号、标题、失败时刻与原因摘要
        client.fail_checkin_times = 1
        await bus.emit(
            CoreEvents.LIVE_ENDED,
            LiveEndedPayload(live_session_id=72, kind=SESSION_KIND_LIVE, ended_at_ms=3_000),
            source="test",
        )
        await bus.wait_until_drained()
        assert await bridge.lifecycle.push_settled_session(72, artifacts=SessionArtifacts()) is False
        rows = await bridge.sync_status.pending_checkins()
        assert len(rows) == 1
        row = rows[0]
        assert row["checkout_id"] == "chk-101"
        assert row["live_session_id"] == 72 and row["title"] == "观测场"
        assert row["failed_at_ms"] == 5_000
        assert "RuntimeError" in row["error_text"]
        # 待签入场次从快照可见（已出 _sessions 前依赖落盘，此处已落盘故为空）
        assert bridge.sync_status.snapshot()["sessions_pending_checkin"] == []
    finally:
        await bridge.lifecycle.stop()
    assert client.closed is True


async def test_client_missing_protocol_method_fails_loudly() -> None:
    """客户端缺协议声明的方法时当场抛 AttributeError（协议直调），不再静默降级。"""
    bridge = make_bridge(EventBus(), SimpleNamespace())
    try:
        with pytest.raises(AttributeError):
            await bridge.sync_status.remote_overview()
    finally:
        await bridge.lifecycle.stop()
