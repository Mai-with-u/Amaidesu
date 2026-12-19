"""MaiGO 生命周期入口测试：开播签出与扩展简报缓存、候场预签出、下播签入与待补推落盘。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Dict

import pytest

from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.live import LiveEndedPayload, LiveStartedPayload
from src.modules.events.payloads.rundown import RundownChangedPayload
from src.modules.maigo_sync import ReceivedItemLog
from src.modules.maigo_sync.checkin_payload import SessionArtifacts
from src.modules.storage.database import SQLiteDatabase
from src.modules.types.session_kind import SESSION_KIND_LIVE, SESSION_KIND_REHEARSAL
from tests.modules.maigo_sync.fakes import _BOARD_RAW_MESSAGES, StubMaiGOClient
from tests.modules.maigo_sync.helpers import make_bridge


async def test_checkout_cache_rehearsal_skip_and_heartbeat_consumption() -> None:
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = make_bridge(bus, client)
    bridge.lifecycle.setup()
    try:
        # 彩排场完全跳过，不发起任何远端请求
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=10, kind=SESSION_KIND_REHEARSAL, title="彩排"),
            source="test",
        )
        await bus.wait_until_drained()
        assert len(client.checkouts) == 0
        assert bridge.agent_view.render_brief_extension() == ""

        # 正式场开播签出并冻结扩展简报，多次读取逐字节一致
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(
                live_session_id=11,
                kind=SESSION_KIND_LIVE,
                title="晚上杂谈",
                platform="bilibili",
                room_id="9001",
                started_at_ms=1_000_000,
            ),
            source="test",
        )
        await bus.wait_until_drained()
        assert len(client.checkouts) == 1
        assert bridge.agent_view.checkout_id == "chk-101"
        ext1 = bridge.agent_view.render_brief_extension()
        ext2 = bridge.agent_view.render_brief_extension()
        assert ext1 == ext2
        assert "粘土捏鱼" in ext1 and "新灯塔" in ext1 and "save-ocean-1" in ext1

        cards = bridge.agent_view.virtual_cards()
        assert len(cards) == 1 and cards[0].id == -21 and "[今日见闻]" in cards[0].title
        assert bridge.agent_view.lookup_person_cue("bilibili", "20002") == (
            7,
            "老熟人甲：在群里聊过下午的手工视频，刚在游戏里见过。",
        )
        # Minecraft UUID 不区分大小写命中
        assert bridge.agent_view.lookup_person_cue("minecraft", "00000000-0000-0000-0000-000000000001") is not None

        # 选用负数虚拟卡后从可用列表移除，并随下一次心跳上报 consumed_seed_ids
        bridge.agent_view.mark_card_used(-21)
        assert bridge.agent_view.virtual_cards() == []
        await bus.emit(
            CoreEvents.RUNDOWN_CHANGED,
            RundownChangedPayload(rundown_id="r1", segment_id="talk", segment_title="自由杂谈", index=0, total=2),
            source="test",
        )
        await bus.wait_until_drained()
        assert len(client.heartbeats) == 1
        hb_id, hb_body = client.heartbeats[0]
        assert hb_id == "chk-101"
        assert hb_body["segment_title"] == "自由杂谈"
        assert hb_body["consumed_seed_ids"] == [21]

        # 再次发送心跳不再重复上传已送出的 seed_id
        assert await bridge.agent_view.flush_heartbeat(save_id="save-ocean-1") is True
        assert client.heartbeats[1][1]["consumed_seed_ids"] == []
        assert client.heartbeats[1][1]["save_id"] == "save-ocean-1"
    finally:
        await bridge.lifecycle.stop()
    assert client.closed is True


async def test_push_settled_session_filters_forgetting_players_and_replays_pending(tmp_path: Path) -> None:
    db = SQLiteDatabase(tmp_path / "amaidesu.db")
    await db.initialize()
    pending_path = tmp_path / "maigo_checkin_pending.jsonl"
    try:
        sid = await db.sessions.insert_live_session(
            stream_id="9001", platform="bilibili", started_at_ms=1_000_000, title="海洋建筑"
        )
        chat_id = await db.chat.insert_live_chat(
            live_session_id=sid,
            timestamp_ms=1_005_000,
            sender_role="assistant",
            content="今晚在海岸边把新灯塔点亮了，而且以前那个灯塔约定算完成啦！",
            message_type="speech",
        )
        await db.archive.insert_line(
            live_session_id=sid,
            text="在MC海岸边建成了新灯塔",
            quote="今晚在海岸边把新灯塔点亮了",
            evidence_chat_id=chat_id,
            game="minecraft",
            save_id="save-ocean-1",
            save_name="海洋一号档",
            highlight=True,
        )
        await db.sessions.update_live_session_overview(
            live_session_id=sid,
            overview="今晚建成了海岸新灯塔",
            updated_at_ms=1_015_000,
        )
        await db.commitments.insert_commitment(
            what="下次再去扩建码头",
            quote="下次再去扩建码头",
            evidence_chat_id=chat_id,
            created_session_id=sid,
            save_id="save-ocean-1",
            now_ms_value=1_006_000,
        )
        # 正常玩家与请求遗忘的玩家
        p_ok = await db.game_players.meet_player(
            game="minecraft",
            uuid="00000000-0000-0000-0000-000000000001",
            name="老熟人甲",
            live_session_id=sid,
            at_ms=1_002_000,
        )
        p_forget = await db.game_players.meet_player(
            game="minecraft",
            uuid="00000000-0000-0000-0000-000000000099",
            name="遗忘玩家",
            live_session_id=sid,
            at_ms=1_003_000,
        )
        await db.game_players.add_interaction(
            player_id=p_ok.id, live_session_id=sid, kind="gift", fact={"item": "面包", "count": 2}, at_ms=1_002_100
        )
        await db.game_players.add_interaction(
            player_id=p_forget.id,
            live_session_id=sid,
            kind="gift",
            fact={"item": "苹果", "count": 1},
            at_ms=1_003_100,
        )
        await db.execute(
            "UPDATE game_players SET forget_requested_at_ms=? WHERE id=?",
            (1_004_000, p_forget.id),
        )
        await db.sessions.close_live_session(live_session_id=sid, ended_at_ms=1_020_000)

        bus = EventBus()
        client = StubMaiGOClient()
        # 前 2 次 checkin 故意抛异常触发持久化待补推队列
        client.fail_checkin_times = 2
        bridge = make_bridge(
            bus,
            client,
            pending_log_path=pending_path,
            retry_delays_ms=(0,),
            clock_ms=lambda: 1_025_000,
        )
        bridge.lifecycle.setup()
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=sid, kind=SESSION_KIND_LIVE, started_at_ms=1_000_000),
            source="test",
        )
        await bus.wait_until_drained()
        bridge.agent_view.mark_promise_resolved(9, status="closed")

        await bus.emit(
            CoreEvents.LIVE_ENDED,
            LiveEndedPayload(live_session_id=sid, kind=SESSION_KIND_LIVE, ended_at_ms=1_020_000),
            source="test",
        )
        await bus.wait_until_drained()

        ok = await bridge.lifecycle.push_settled_session(
            sid,
            artifacts=SessionArtifacts(
                archive_repo=db.archive,
                commitments_repo=db.commitments,
                sessions_repo=db.sessions,
                game_player_repo=db.game_players,
            ),
            save_id="save-ocean-1",
        )
        assert ok is False
        assert pending_path.exists()

        # 服务端恢复后调用 replay_pending_checkins 补推成功并清理队列文件
        replayed = await bridge.lifecycle.replay_pending_checkins()
        assert replayed == 1
        assert not pending_path.exists()

        sent_cid, sent_payload = client.checkins[-1]
        assert sent_cid == "chk-101"
        assert sent_payload["discarded"] is False
        assert sent_payload["overview"] == "今晚建成了海岸新灯塔"
        assert len(sent_payload["archive_lines"]) == 1
        assert sent_payload["archive_lines"][0]["title"] == "在MC海岸边建成了新灯塔"
        assert any(p["anchor_id"] == 9 and p["status"] == "closed" for p in sent_payload["promises"])
        assert any(p["content"] == "下次再去扩建码头" and p["status"] == "open" for p in sent_payload["promises"])
        # 仅保留未请求遗忘的玩家互动，遗忘玩家绝不外泄
        assert len(sent_payload["interactions"]) == 1
        assert sent_payload["interactions"][0]["display_name"] == "老熟人甲"
        await bridge.lifecycle.stop()
    finally:
        await db.close()


async def test_bridge_filters_self_branch_promises_in_brief_but_retains_anchor_for_checkin(tmp_path: Path) -> None:
    """桥接层签出扩展简报滤掉本端回流约定，但内存仍保留其 anchor_id 以支持下播签入回写结案。"""
    db = SQLiteDatabase(tmp_path / "anchor_retain.db")
    await db.initialize()
    try:
        sid = await db.sessions.insert_live_session(
            stream_id="9002", platform="bilibili", started_at_ms=2_000_000, title="树场整理"
        )
        cid = await db.commitments.insert_commitment(
            what="整理树场苗槽",
            quote="下次整理树场苗槽",
            created_session_id=sid - 1 if sid > 1 else None,
            now_ms_value=1_500_000,
        )
        assert cid is not None
        await db.commitments.close_commitment(commitment_id=cid, close_quote="整理完了", updated_at_ms=2_010_000)

        bus = EventBus()
        client = StubMaiGOClient(
            checkout_response={
                "checkout_id": "chk-self-echo",
                "brief_etag": "etag-self",
                "stable_brief": "【跨端还惦记的约定】\n- [约#15] 整理树场苗槽\n- [约#32] 周末在群里发新歌单",
                "live_context": "",
                "open_promises": [
                    {"id": 15, "content": "整理树场苗槽", "status": "open", "source_branch": "amaidesu"},
                    {"id": 32, "content": "周末在群里发新歌单", "status": "open", "source_branch": "maibot"},
                ],
                "topic_cards": [],
                "person_directory": [],
                "save_brief": "",
            }
        )
        bridge = make_bridge(bus, client, clock_ms=lambda: 2_020_000)
        try:
            assert (
                await bridge.lifecycle.ensure_checked_out(
                    LiveStartedPayload(live_session_id=sid, kind=SESSION_KIND_LIVE, started_at_ms=2_000_000)
                )
                is True
            )
            ext = bridge.agent_view.render_brief_extension()
            assert "整理树场苗槽" not in ext
            assert "[跨端约#32]" in ext
            assert ext.count("周末在群里发新歌单") == 1

            assert (
                await bridge.lifecycle.push_settled_session(
                    sid, artifacts=SessionArtifacts(commitments_repo=db.commitments)
                )
                is True
            )
            _, payload = client.checkins[-1]
            assert any(p["anchor_id"] == 15 and p["status"] == "closed" for p in payload["promises"])
        finally:
            await bridge.lifecycle.stop()
    finally:
        await db.close()


async def test_submit_checkin_cancelled_error_flushes_pending_log_immediately(tmp_path: Path) -> None:
    """_submit_checkin 在等待 30s 请求期间遇停机取消时，必须同步写入 pending_log 以便下次启动补推。"""
    pending_path = tmp_path / "pending_checkins.jsonl"
    entered = asyncio.Event()
    release = asyncio.Event()

    class _SlowCheckinClient(StubMaiGOClient):
        async def checkin(self, checkout_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
            entered.set()
            await release.wait()
            return {"ok": True, "checkout_id": checkout_id}

    bus = EventBus()
    slow_client = _SlowCheckinClient()
    bridge = make_bridge(
        bus,
        slow_client,
        pending_log_path=pending_path,
        sse_enabled=False,
        clock_ms=lambda: 99_000,
    )
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=401, kind=SESSION_KIND_LIVE)
        )
        task = asyncio.create_task(
            bridge.lifecycle.push_settled_session(401, artifacts=SessionArtifacts(), save_id="save-cancel-1")
        )
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert pending_path.exists()
        saved = await bridge.sync_status.pending_checkins()
        assert len(saved) == 1
        assert saved[0]["checkout_id"] == "chk-101"
        assert saved[0]["error_text"] == "cancelled_during_shutdown"
    finally:
        await bridge.lifecycle.stop()

    # 下一次启动使用正常客户端可从 pending_log 完整重放
    replay_client = StubMaiGOClient()
    replay_bridge = make_bridge(
        EventBus(),
        replay_client,
        pending_log_path=pending_path,
        sse_enabled=False,
    )
    try:
        assert await replay_bridge.lifecycle.replay_pending_checkins() == 1
        assert not pending_path.exists()
        assert replay_client.checkins[-1][1]["save_id"] == "save-cancel-1"
    finally:
        await replay_bridge.lifecycle.stop()


async def test_prelive_checkout_is_adopted_by_formal_session(tmp_path: Path) -> None:
    """候场预签出后正式开播：复用同一个 checkout_id 改挂真实场次，补记接收回溯且不重复签出。"""
    bus = EventBus()
    client = StubMaiGOClient()
    client.checkout_response["board_messages"] = _BOARD_RAW_MESSAGES
    received_log = ReceivedItemLog(tmp_path / "received.jsonl")
    bridge = make_bridge(bus, client, received_log=received_log)
    bridge.lifecycle.setup()
    try:
        ok = await bridge.lifecycle.begin_prelive(
            kind="live",
            title="周五晚间杂谈",
            platform="bilibili",
            room_id="9001",
            stream_url="https://live.bilibili.com/12345678",
            countdown_ends_at_ms=2_000_000,
        )
        assert ok is True
        assert len(client.checkouts) == 1
        assert client.checkouts[0]["phase"] == "prelive"
        assert client.checkouts[0]["stream_url"] == "https://live.bilibili.com/12345678"
        assert client.checkouts[0]["countdown_ends_at_ms"] == 2_000_000
        assert bridge.agent_view.checkout_id == "chk-101"
        assert bridge.sync_status.snapshot()["heartbeat_loop_alive"] is True
        # 候场保活心跳：只发阶段与倒计时保活，不附带播中活动也不提前消费话题卡
        assert await bridge.agent_view.flush_heartbeat() is True
        assert client.heartbeats[-1][1]["phase"] == "prelive"
        assert client.heartbeats[-1][1]["countdown_ends_at_ms"] == 2_000_000
        assert "live_activity" not in client.heartbeats[-1][1]

        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(
                live_session_id=42,
                kind=SESSION_KIND_LIVE,
                title="周五晚间杂谈",
                platform="bilibili",
                room_id="9001",
                started_at_ms=2_000_000,
            ),
            source="test",
        )
        await bus.wait_until_drained()

        # 没有重复签出：同一个 checkout 句柄改挂正式场次，并回写真实场次号与开播时刻
        assert len(client.checkouts) == 1
        hb_id, hb_body = client.heartbeats[-1]
        assert hb_id == "chk-101"
        assert hb_body["phase"] == "live"
        assert hb_body["external_session_id"] == "42"
        assert hb_body["started_at_ms"] == 2_000_000
        assert hb_body["countdown_ends_at_ms"] == 0
        assert bridge.agent_view.checkout_id == "chk-101"
        # 认领后本地接收留档已补写简报与留言板记录
        entries = received_log.read_all()
        assert any(e["kind"] == "checkout_brief" and e["live_session_id"] == 42 for e in entries)
        assert any(e["kind"] == "board_message" and e["live_session_id"] == 42 for e in entries)
    finally:
        await bridge.lifecycle.stop()


async def test_maigo_sync_phase_pushes_maintenance_and_restores_live() -> None:
    """sync_phase 立即上行阶段切换，后续定期心跳也沿用最新阶段。"""
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = make_bridge(bus, client)
    bridge.lifecycle.setup()
    try:
        assert (
            await bridge.lifecycle.ensure_checked_out(
                LiveStartedPayload(live_session_id=77, kind=SESSION_KIND_LIVE, title="测试", started_at_ms=1_000_000)
            )
            is True
        )
        assert await bridge.lifecycle.sync_phase(phase="maintenance") is True
        assert client.heartbeats[-1][1]["phase"] == "maintenance"

        assert await bridge.agent_view.flush_heartbeat() is True
        assert client.heartbeats[-1][1]["phase"] == "maintenance"

        assert await bridge.lifecycle.sync_phase(phase="live", countdown_ends_at_ms=0) is True
        assert client.heartbeats[-1][1]["phase"] == "live"
        assert client.heartbeats[-1][1]["countdown_ends_at_ms"] == 0
    finally:
        await bridge.lifecycle.stop()


async def test_prelive_abort_discards_checkout_without_leftover_session() -> None:
    """候场取消：预签出以 discarded=true 作废，不在服务端留下幽灵场次。"""
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = make_bridge(bus, client)
    bridge.lifecycle.setup()
    try:
        await bridge.lifecycle.begin_prelive(kind="live", title="取消测试", platform="bilibili", room_id="9001")
        assert bridge.agent_view.checkout_id == "chk-101"

        assert await bridge.lifecycle.abort_prelive() is True
        assert len(client.checkins) == 1
        ci_id, ci_body = client.checkins[0]
        assert ci_id == "chk-101"
        assert ci_body["discarded"] is True
        assert bridge.agent_view.checkout_id == ""
        assert bridge.agent_view.is_live is False
    finally:
        await bridge.lifecycle.stop()
