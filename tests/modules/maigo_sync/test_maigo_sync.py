"""MaiGO 同步桥测试：配置校验、HTTP 客户端、开播签出、心跳、签入与离线补推。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

import main as app_main
from src.modules.config.infra_schemas import InfraRootConfig
from src.modules.dashboard.schemas.maigo_sync import MaigoBackfillResponse
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.game import GamePayload
from src.modules.events.payloads.live import LiveEndedPayload, LiveStartedPayload
from src.modules.events.payloads.rundown import RundownChangedPayload
from src.modules.events.payloads.tasks import TaskChangedPayload
from src.modules.events.payloads.utterance import (
    UtteranceDroppedPayload,
    UtteranceFinishedPayload,
    UtteranceStartedPayload,
)
from src.modules.maigo_sync import (
    CheckinSentLog,
    HttpMaiGOClient,
    MaiGOAuthError,
    MaiGOBridge,
    MaiGOClient,
    MaiGORejected,
    MaiGOSyncConfigSchema,
    ReceivedItemLog,
)
from tests.modules.maigo_sync.fakes import StubMaiGOClient
from src.modules.maigo_sync import backfill as maigo_backfill_mod
from src.modules.maigo_sync import bridge as maigo_bridge_mod
from src.modules.maigo_sync import checkout as maigo_checkout_mod
from src.modules.maigo_sync import errors as maigo_errors_mod
from src.modules.maigo_sync import live_signals as maigo_live_signals_mod
from src.modules.maigo_sync.backfill import StartupHistoryBackfiller
from src.modules.maigo_sync.brief_format import format_brief_extension
from src.modules.maigo_sync.checkin_payload import CachedPromiseEntry, SessionArtifacts
from src.modules.storage.database import SQLiteDatabase
from src.modules.tools.models import ToolInvocation
from src.modules.tools.registry import ToolRegistry
from src.modules.types.session_kind import SESSION_KIND_LIVE, SESSION_KIND_REHEARSAL


def test_stub_client_satisfies_protocol() -> None:
    """测试替身必须实现 MaiGOClient 协议的每个成员：桥接器按协议直调，替身缺方法会在测试期当场暴露。"""
    assert isinstance(StubMaiGOClient(), MaiGOClient)


def test_config_schema_and_infra_section_order() -> None:
    cfg = MaiGOSyncConfigSchema()
    assert cfg.enabled is False and cfg.url == "" and cfg.branch_id == "amaidesu"

    norm = MaiGOSyncConfigSchema(enabled=True, url="http://127.0.0.1:8768/", branch_id="Amaidesu")
    assert norm.url == "http://127.0.0.1:8768" and norm.branch_id == "amaidesu"

    with pytest.raises(ValueError, match="http://"):
        MaiGOSyncConfigSchema(enabled=True, url="ftp://127.0.0.1:8768")

    # 守住 infra.toml 段尾必须仍是 maibot_sync（历史配置迁移锚点依赖）
    field_names = list(InfraRootConfig.model_fields.keys())
    assert field_names[-1] == "maibot_sync"
    assert "maigo_sync" in field_names


def test_group_channel_roster_defaults_empty_and_rejects_duplicates() -> None:
    """未登记频道时名录为空；别名重复或留空必须当场拒收，否则直播端无从判断该发哪个频道。"""
    cfg = MaiGOSyncConfigSchema()
    assert cfg.channels == []

    with pytest.raises(ValueError, match="重复"):
        MaiGOSyncConfigSchema(
            channels=[
                {"id": "dev", "target": "A" * 32, "purpose": "开发"},
                {"id": "dev", "target": "B" * 32},
            ]
        )

    with pytest.raises(ValueError, match="不能为空"):
        MaiGOSyncConfigSchema(channels=[{"id": "dev", "target": "   "}])


async def test_http_client_requests_and_4xx_rejection() -> None:
    received: List[Tuple[str, str, Dict[str, Any]]] = []

    async def handle(request: web.Request) -> web.Response:
        auth = request.headers.get("Authorization", "")
        if auth != "Bearer secret-tok":
            return web.json_response({"detail": "unauthorized"}, status=401)
        body = await request.json()
        received.append((request.method, request.path, body))
        return web.json_response({"ok": True, "checkout_id": "chk-http-1"})

    app = web.Application()
    app.router.add_post("/api/v1/sessions/checkout", handle)
    app.router.add_post("/api/v1/sessions/{cid}/heartbeat", handle)
    app.router.add_post("/api/v1/sessions/{cid}/checkin", handle)
    app.router.add_post("/api/v1/topics/{tid}/consume", handle)

    async with TestServer(app) as server:
        client = HttpMaiGOClient(base_url=str(server.make_url("")), token="secret-tok", timeout_ms=2_000)
        try:
            res = await client.checkout({"branch_id": "amaidesu", "external_session_id": "1"})
            assert res["checkout_id"] == "chk-http-1"
            await client.heartbeat("chk-http-1", {"consumed_seed_ids": [21]})
            await client.checkin("chk-http-1", {"ended_at_ms": 2_000, "discarded": False})
            await client.consume_topic(21, branch_id="amaidesu")
            assert len(received) == 4
        finally:
            await client.close()

        bad_client = HttpMaiGOClient(base_url=str(server.make_url("")), token="wrong-tok", timeout_ms=2_000)
        try:
            with pytest.raises(MaiGORejected):
                await bad_client.checkout({"branch_id": "amaidesu", "external_session_id": "2"})
        finally:
            await bad_client.close()


async def test_checkout_cache_rehearsal_skip_and_heartbeat_consumption() -> None:
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = MaiGOBridge(event_bus=bus, client=client, heartbeat_interval_ms=60_000, retry_delays_ms=())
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
        bridge = MaiGOBridge(
            event_bus=bus,
            client=client,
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


async def test_offline_degrades_gracefully_without_exceptions(tmp_path: Path) -> None:
    bus = EventBus()
    client = StubMaiGOClient()
    client.fail_checkout = ConnectionError("connection refused")
    bridge = MaiGOBridge(event_bus=bus, client=client, retry_delays_ms=())
    bridge.lifecycle.setup()
    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=99, kind=SESSION_KIND_LIVE, started_at_ms=5_000),
            source="test",
        )
        await bus.wait_until_drained()
        assert bridge.agent_view.checkout_id == ""
        assert bridge.agent_view.render_brief_extension() == ""
        assert bridge.agent_view.virtual_cards() == []
        assert bridge.agent_view.lookup_person_cue("bilibili", "20002") is None
        assert await bridge.agent_view.flush_heartbeat() is False
        assert await bridge.lifecycle.push_settled_session(99, artifacts=SessionArtifacts()) is False
    finally:
        await bridge.lifecycle.stop()


async def test_main_wiring_builds_optional_bridge(tmp_path: Path) -> None:
    bus = EventBus()
    assert app_main._build_maigo_bridge(bus, {}) is None

    db = SQLiteDatabase(tmp_path / "w.db")
    await db.initialize()
    try:
        bridge = app_main._build_maigo_bridge(
            bus,
            {"maigo_sync": {"enabled": True, "url": "http://127.0.0.1:8768", "token": "t1"}},
            database=db,
        )
        assert bridge is not None
        await bridge.lifecycle.stop()
    finally:
        await db.close()


async def test_startup_backfill_high_signal_idempotent_and_resumable(tmp_path: Path) -> None:
    db_file = tmp_path / "amaidesu_hist.db"
    state_file = tmp_path / "maigo_backfill_state.json"
    now_val = 1_795_660_000_000
    recent_t = now_val - 2 * 86_400_000

    db = SQLiteDatabase(db_file)
    await db.initialize()
    try:
        live_sid = await db.sessions.insert_live_session(
            stream_id="live-1", platform="bilibili", kind=SESSION_KIND_LIVE, started_at_ms=recent_t, title="主线建家"
        )
        rehearsal_sid = await db.sessions.insert_live_session(
            stream_id="reh-1",
            platform="bilibili",
            kind=SESSION_KIND_REHEARSAL,
            started_at_ms=recent_t + 100,
            title="彩排",
        )
        chat_id = await db.chat.insert_live_chat(
            live_session_id=live_sid,
            timestamp_ms=recent_t + 50,
            sender_role="assistant",
            content="高炉终于亮起来了！周末一定铺完铁路。",
            message_type="speech",
        )
        reh_chat_id = await db.chat.insert_live_chat(
            live_session_id=rehearsal_sid,
            timestamp_ms=recent_t + 150,
            sender_role="assistant",
            content="彩排测试句",
            message_type="speech",
        )
        await db.archive.insert_line(
            live_session_id=live_sid,
            text="在海边建成高炉仓库",
            quote="高炉终于亮起来了！",
            evidence_chat_id=chat_id,
            game="minecraft",
            save_id="save-ocean-1",
            save_name="海洋一号档",
            highlight=True,
        )
        await db.archive.insert_line(
            live_session_id=rehearsal_sid,
            text="彩排测试句子不能进入历史回填",
            quote="测试",
            evidence_chat_id=reh_chat_id,
            game="minecraft",
            save_id="save-ocean-1",
        )
        await db.commitments.insert_commitment(
            what="周末继续铺设铁路",
            quote="周末一定铺完",
            evidence_chat_id=chat_id,
            created_session_id=live_sid,
            save_id="save-ocean-1",
            now_ms_value=recent_t + 200,
        )
        await db.execute(
            "INSERT INTO viewers (id, platform, account_id, user_name, name_seen_ms, last_active_ms) VALUES (77, 'bilibili', 'u-77', '观众丙', ?, ?)",
            (recent_t, recent_t),
        )
        await db.commitments.insert_commitment(
            what="私下答应某观众的悄悄话",
            quote="悄悄话",
            evidence_chat_id=chat_id,
            viewer_id=77,
            created_session_id=live_sid,
            now_ms_value=recent_t + 250,
        )
        p_keep = await db.game_players.meet_player(
            game="minecraft", uuid="uuid-keep-100", name="好友甲", live_session_id=live_sid, at_ms=recent_t + 300
        )
        p_forget = await db.game_players.meet_player(
            game="minecraft", uuid="uuid-forget-200", name="遗忘玩家乙", live_session_id=live_sid, at_ms=recent_t + 350
        )
        await db.execute("UPDATE game_players SET forget_requested_at_ms=? WHERE id=?", (recent_t + 360, p_forget.id))
        await db.game_players.add_interaction(
            player_id=p_keep.id,
            live_session_id=live_sid,
            kind="gift",
            fact={"item": "面包", "count": 2},
            at_ms=recent_t + 400,
        )
        await db.game_players.add_interaction(
            player_id=p_forget.id,
            live_session_id=live_sid,
            kind="gift",
            fact={"item": "苹果", "count": 1},
            at_ms=recent_t + 450,
        )
        await db.sessions.update_live_session_overview(
            live_session_id=live_sid,
            overview="今晚在海边建好了高炉仓库并挖出了第一批矿石。",
            updated_at_ms=recent_t + 500,
        )
        await db.events.insert_game_event(
            live_session_id=live_sid,
            game="minecraft",
            event_type="milestone",
            message="解锁成就：高炉试运行成功",
            timestamp_ms=recent_t + 120,
            save_id="save-ocean-1",
            save_name="海洋一号档",
        )
        await db.execute(
            "INSERT INTO timeline_summary (live_session_id, start_ms, end_ms, summary) VALUES (?, ?, ?, ?)",
            (live_sid, recent_t + 10, recent_t + 200, "前半小时铺铁轨，后半小时建高炉仓库"),
        )
        await db.execute(
            "INSERT INTO game_work_docs (game, save_id, save_name, notebook, todos, pinned_rules, updated_session_id, updated_at_ms) "
            "VALUES ('minecraft', 'save-ocean-1', '海洋一号档', '高炉配料表与红石线路笔记', '[{\"content\":\"补矿车\",\"status\":\"pending\"}]', '[]', ?, ?)",
            (live_sid, recent_t + 480),
        )
        await db.execute(
            "INSERT INTO game_creatures (game, world_key, creature_key, type, kind, name, nickname, updated_at_ms) "
            "VALUES ('minecraft', 'save-ocean-1', 'uuid:dog-1', 'wolf', 'wolf', '狼', '小花', ?)",
            (recent_t + 490,),
        )
        await db.execute(
            "INSERT INTO game_social_facts (game, save_id, save_name, kind, text, quote, status, created_session_id, created_at_ms, updated_at_ms) "
            "VALUES ('minecraft', 'save-ocean-1', '海洋一号档', 'members', '好友甲负责照看海岸农场', '我来看着农场', 'active', ?, ?, ?)",
            (live_sid, recent_t + 460, recent_t + 460),
        )
    finally:
        await db.close()

    bus = EventBus()
    client = StubMaiGOClient()
    client.fail_post_after = 0
    bridge = MaiGOBridge(
        event_bus=bus,
        client=client,
        backfill_db_path=db_file,
        backfill_state_path=state_file,
        backfill_on_startup=True,
        backfill_days=30,
        backfill_batch_interval_ms=0,
        clock_ms=lambda: now_val,
    )
    # 首次服务端离线：失败后不写完成状态，留待下次重启续传
    assert await bridge.lifecycle.run_startup_backfill() == 0
    assert not state_file.exists()

    client.fail_post_after = None
    sent = await bridge.lifecycle.run_startup_backfill()
    assert sent >= 6
    assert state_file.exists()

    # L1 仅推送高信噪比档案行与公开承诺，玩家互动已分流至 L2 知识图谱不再污染 L1
    all_events = [ev for batch in client.posted_batches for ev in batch]
    summaries = [ev["summary"] for ev in all_events]
    assert "在海边建成高炉仓库" in summaries
    assert "周末继续铺设铁路" in summaries
    assert not any("彩排测试" in s or "某观众" in s or "遗忘玩家" in s for s in summaries)

    # L0 原件书库包含场次 overview、game_events、timeline_summary、遮名主播原话、work_docs 与 creatures
    all_arc_records = [rec for batch in client.archive_batches for rec in (batch.get("records") or ())]
    rec_types = {rec["record_type"] for rec in all_arc_records}
    assert {"archive_line", "game_event", "timeline_chunk", "speech", "work_doc", "creature"} <= rec_types
    assert any(
        batch.get("episode", {}).get("overview", "").startswith("今晚在海边建好了高炉仓库")
        for batch in client.archive_batches
        if batch.get("episode")
    )
    assert any("高炉试运行成功" in rec["content"] for rec in all_arc_records)
    assert any("高炉配料表" in rec["content"] for rec in all_arc_records)
    assert any("小花" in rec["title"] for rec in all_arc_records)

    # L2 实体关系图谱包含现行社交事实与带真实物品事实的非遗忘玩家互动（严禁遗忘玩家入库）
    all_relations = [rel for batch in client.knowledge_batches for rel in (batch.get("relations") or ())]
    facts = [rel["fact_text"] for rel in all_relations]
    assert any("照看海岸农场" in f for f in facts)
    assert any("好友甲" in f and "面包" in f for f in facts)
    assert not any("遗忘玩家" in f for f in facts)

    # 再次运行保持幂等，不再重复推送已标记完成的场次、原件与关系
    assert await bridge.lifecycle.run_startup_backfill() == 0

    # 验证场中跨端联邦回忆：保留 QQ群/B站 命中并剔除本地直播间回声
    client.recall_response = {
        "ok": True,
        "strong_hit": True,
        "hits": [
            {
                "item_type": "event",
                "item_id": 11,
                "text": "[2026-11-25 · QQ群] 群里答应大家做灯塔",
                "occurred_at_ms": now_val,
            },
            {
                "item_type": "record",
                "item_id": 12,
                "text": "[2026-11-24 · 直播《建家》] 本地直播原话",
                "occurred_at_ms": now_val,
            },
        ],
    }
    fed_hits = await bridge.agent_view.recall_cross_branch("灯塔", limit=3)
    assert len(fed_hits) == 1
    assert "QQ群" in fed_hits[0]["text"]
    await bridge.lifecycle.stop()


async def test_startup_backfill_chunked_archive_binds_external_episode_id(tmp_path: Path) -> None:
    """单场 L0 原件超过单批上限拆片推送时，第 2 片及之后必须附带 external_episode_id。"""
    db_file = tmp_path / "amaidesu_chunk.db"
    state_file = tmp_path / "backfill_chunk_state.json"
    now_val = 1_800_000_000_000
    recent_t = now_val - 3_600_000

    db = SQLiteDatabase(db_file)
    await db.initialize()
    try:
        sid = await db.sessions.insert_live_session(
            stream_id="live-chunk-1",
            platform="bilibili",
            kind=SESSION_KIND_LIVE,
            started_at_ms=recent_t,
            title="分片绑定测试场",
        )
        for idx in range(5):
            await db.events.insert_game_event(
                live_session_id=sid,
                game="minecraft",
                event_type="milestone",
                message=f"分片测试事件第 {idx + 1} 条",
                timestamp_ms=recent_t + idx * 1000,
                save_id="save-chunk-1",
                save_name="测试档",
            )
    finally:
        await db.close()

    client = StubMaiGOClient()
    backfiller = StartupHistoryBackfiller(
        db_path=db_file,
        state_path=state_file,
        client=client,
        branch_id="amaidesu",
        since_days=30,
        batch_size=2,
        batch_interval_ms=0,
        clock_ms=lambda: now_val,
    )
    sent = await backfiller.run()
    assert sent >= 5
    # 5 条游戏事件按 batch_size=2 拆成 3 片：第 1 片传完整 episode，第 2/3 片携带 external_episode_id
    assert len(client.archive_batches) == 3
    assert client.archive_batches[0].get("episode") is not None
    assert client.archive_batches[0]["episode"]["external_episode_id"] == str(sid)
    assert "external_episode_id" not in client.archive_batches[0]
    for follow_batch in client.archive_batches[1:]:
        assert follow_batch.get("episode") is None
        assert follow_batch.get("external_episode_id") == str(sid)


@pytest.mark.parametrize(
    ("exc_factory", "expected_suffix"),
    [
        (lambda: TimeoutError(), "TimeoutError"),
        (lambda: TimeoutError("   "), "TimeoutError"),
        (lambda: RuntimeError("连接重置"), "RuntimeError: 连接重置"),
    ],
)
async def test_bridge_exception_warnings_include_class_name_without_trailing_colon(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exc_factory: Any,
    expected_suffix: str,
) -> None:
    """异常消息为空串（如 TimeoutError/httpx.ReadTimeout）时告警日志带出异常类名且不留悬空冒号。"""
    warnings: List[str] = []

    def _capture_warning(msg: str, *args: Any, **kwargs: Any) -> None:
        del args, kwargs
        warnings.append(str(msg))

    # 桥的各方法簇模块各持一份同名 logger 实例，逐个替换才能捕获全部告警
    for module in (maigo_bridge_mod, maigo_checkout_mod, maigo_live_signals_mod, maigo_errors_mod):
        monkeypatch.setattr(module.logger, "warning", _capture_warning)

    bus = EventBus()
    client = StubMaiGOClient()
    pending_path = tmp_path / "pending.jsonl"
    bridge = MaiGOBridge(
        event_bus=bus,
        client=client,
        pending_log_path=pending_path,
        retry_delays_ms=(),
        clock_ms=lambda: 20_000,
    )
    try:
        # 1) 开播签出失败
        client.fail_checkout = exc_factory()
        assert (
            await bridge.lifecycle.ensure_checked_out(
                LiveStartedPayload(live_session_id=88, kind=SESSION_KIND_LIVE, started_at_ms=10_000)
            )
            is False
        )
        assert any("MaiGO 开播签出失败" in line and line.endswith(f": {expected_suffix}") for line in warnings), (
            warnings
        )

        # 2) 正常签出后验证心跳失败、下播签入失败与离线补推失败日志均携带异常类名且无悬空冒号
        warnings.clear()
        client.fail_checkout = None
        assert (
            await bridge.lifecycle.ensure_checked_out(
                LiveStartedPayload(live_session_id=89, kind=SESSION_KIND_LIVE, started_at_ms=11_000)
            )
            is True
        )

        client.fail_heartbeat = exc_factory()
        assert await bridge.agent_view.flush_heartbeat() is False
        assert any("MaiGO 心跳上报失败" in line and line.endswith(f": {expected_suffix}") for line in warnings), (
            warnings
        )

        warnings.clear()
        client.fail_checkin_times = 1
        client.checkin_error = exc_factory()
        assert await bridge.lifecycle.push_settled_session(89, artifacts=SessionArtifacts()) is False
        assert any(
            "MaiGO 下播签入失败（checkout=chk-101）" in line and line.endswith(f": {expected_suffix}")
            for line in warnings
        ), warnings
        assert pending_path.exists()

        warnings.clear()
        client.fail_checkin_times = 1
        client.checkin_error = exc_factory()
        assert await bridge.lifecycle.replay_pending_checkins() == 0
        assert any("MaiGO 补推签入失败" in line and line.endswith(f": {expected_suffix}") for line in warnings), (
            warnings
        )
    finally:
        await bridge.lifecycle.stop()


def test_format_brief_extension_rewrites_promise_tags_and_deduplicates_self_branch_echoes() -> None:
    """跨端简报改写 `[约#N]` 为 `[跨端约#N]`、滤除本端回流约定并去重，同时保留真正异端约定且不误伤日常数字。"""
    stable_brief = (
        "# 今日动态\n"
        "- 下午逛了约 5 分钟社区，提到约#88 的闲聊话题。\n\n"
        "【跨端还惦记的约定】\n"
        "- [约#15] 整理树场苗槽\n"
        "- [约#16] 砌菜地墙（来自amaidesu）\n"
        "- [约#32] 周末在群里发新歌单（来自maibot）\n"
    )
    open_promises = [
        CachedPromiseEntry(anchor_id=15, content="整理树场苗槽", status="open", source_branch="amaidesu"),
        CachedPromiseEntry(anchor_id=16, content="砌菜地墙", status="open", source_branch="amaidesu"),
        CachedPromiseEntry(anchor_id=32, content="周末在群里发新歌单", status="open", source_branch="maibot"),
        CachedPromiseEntry(anchor_id=41, content="下周和群友联机挖矿", status="open", source_branch="maibot"),
    ]

    rendered = format_brief_extension(
        stable_brief=stable_brief,
        open_promises=open_promises,
        save_brief="存档备注提到 [约#91] 待跟进",
        current_branch_id="amaidesu",
    )

    # 绝不残留裸 `[约#N]` 或 `约#N`，且日常“约 5 分钟”原样保留
    assert "[约#" not in rendered
    assert "约#15" not in rendered and "约#16" not in rendered
    assert "约 5 分钟" in rendered
    assert "跨端约#88" in rendered
    assert "[跨端约#32] 周末在群里发新歌单（来自maibot）" in rendered
    assert "[跨端约#91]" in rendered
    # 本端同步回流的 amaidesu 约定在两段均被剔除
    assert "整理树场苗槽" not in rendered
    assert "砌菜地墙" not in rendered
    # 已在 stable_brief 出现的异端约#32 不在【跨端还惦记的公开约定】里重复出现，仅补挂未出现过的约#41
    assert rendered.count("周末在群里发新歌单") == 1
    assert "【跨端还惦记的公开约定】" in rendered
    assert "- 跨端约#41（来自maibot）：下周和群友联机挖矿" in rendered

    # 若【跨端还惦记的约定】下全部条目均为本端回流，空分段标题也一并清理
    only_self = format_brief_extension(
        stable_brief="# 今日动态\n- 逛了一圈。\n\n【跨端还惦记的约定】\n- [约#15] 整理树场苗槽\n",
        open_promises=[
            CachedPromiseEntry(anchor_id=15, content="整理树场苗槽", status="open", source_branch="amaidesu")
        ],
        save_brief="",
        current_branch_id="amaidesu",
    )
    assert only_self == "# 今日动态\n- 逛了一圈。"

    # 本端有“修建新木屋”时，明确标注异端来源或编号属已知异端的同词约定绝不因模糊子串被误删
    overlapping_other = format_brief_extension(
        stable_brief=(
            "【跨端还惦记的约定】\n"
            "- [约#15] 修建新木屋\n"
            "- [约#32] 周末群里发修建新木屋的截图（来自maibot）\n"
            "- [约#33] 分享修建新木屋设计草图\n"
        ),
        open_promises=[
            CachedPromiseEntry(anchor_id=15, content="修建新木屋", status="open", source_branch="amaidesu"),
            CachedPromiseEntry(
                anchor_id=32, content="周末群里发修建新木屋的截图", status="open", source_branch="maibot"
            ),
            CachedPromiseEntry(anchor_id=33, content="分享修建新木屋设计草图", status="open", source_branch="maibot"),
        ],
        save_brief="",
        current_branch_id="amaidesu",
    )
    assert "[跨端约#15]" not in overlapping_other
    assert "[跨端约#32] 周末群里发修建新木屋的截图（来自maibot）" in overlapping_other
    assert "[跨端约#33] 分享修建新木屋设计草图" in overlapping_other
    assert "【跨端还惦记的公开约定】" not in overlapping_other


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
        bridge = MaiGOBridge(event_bus=bus, client=client, retry_delays_ms=(), clock_ms=lambda: 2_020_000)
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


@pytest.mark.parametrize(
    ("exc_factory", "expected_suffix"),
    [
        (lambda: TimeoutError(), "TimeoutError"),
        (lambda: TimeoutError("   "), "TimeoutError"),
        (lambda: RuntimeError("连接重置"), "RuntimeError: 连接重置"),
    ],
)
async def test_backfill_exception_warnings_include_class_name_without_trailing_colon(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exc_factory: Any,
    expected_suffix: str,
) -> None:
    """历史回填 L1 / L0 场次 / L0 世界笔记 / L2 异常日志统一带出异常类名，空消息异常不留悬空冒号。"""
    db_file = tmp_path / "backfill_exc.db"
    state_file = tmp_path / "backfill_exc_state.json"
    now_val = 1_800_000_000_000
    recent_t = now_val - 3_600_000

    db = SQLiteDatabase(db_file)
    await db.initialize()
    try:
        sid = await db.sessions.insert_live_session(
            stream_id="live-exc-1",
            platform="bilibili",
            kind=SESSION_KIND_LIVE,
            started_at_ms=recent_t,
            title="异常日志测试场",
        )
        chat_id = await db.chat.insert_live_chat(
            live_session_id=sid,
            timestamp_ms=recent_t + 100,
            sender_role="assistant",
            content="今天把营地工作台整理好了",
            message_type="speech",
        )
        await db.archive.insert_line(
            live_session_id=sid,
            text="整理营地工作台",
            quote="今天把营地工作台整理好了",
            evidence_chat_id=chat_id,
            game="minecraft",
            save_id="save-exc",
        )
        await db.execute(
            "INSERT INTO game_work_docs (game, save_id, save_name, notebook, todos, pinned_rules, updated_session_id, updated_at_ms) "
            "VALUES ('minecraft', 'save-exc', '异常测试档', '测试笔记内容', '[]', '[]', ?, ?)",
            (sid, recent_t + 200),
        )
        await db.execute(
            "INSERT INTO game_social_facts (game, save_id, save_name, kind, text, quote, status, created_session_id, created_at_ms, updated_at_ms) "
            "VALUES ('minecraft', 'save-exc', '异常测试档', 'members', '玩家甲负责仓库', '我管仓库', 'active', ?, ?, ?)",
            (sid, recent_t + 300, recent_t + 300),
        )
    finally:
        await db.close()

    warnings: List[str] = []

    def _capture_warning(msg: str, *args: Any, **kwargs: Any) -> None:
        del args, kwargs
        warnings.append(str(msg))

    monkeypatch.setattr(maigo_backfill_mod.logger, "warning", _capture_warning)

    client = StubMaiGOClient()
    backfiller = StartupHistoryBackfiller(
        db_path=db_file,
        state_path=state_file,
        client=client,
        branch_id="amaidesu",
        since_days=30,
        batch_size=10,
        batch_interval_ms=0,
        clock_ms=lambda: now_val,
    )

    # 1) L1 暂停告警
    client.fail_post_after = 0
    client.fail_post_error = exc_factory()
    assert await backfiller.run() == 0
    assert any("MaiGO 启动历史回填暂停" in line and line.endswith(f": {expected_suffix}") for line in warnings), (
        warnings
    )

    # 2) L0 场次原件暂停告警
    warnings.clear()
    client.fail_post_after = None
    client.fail_post_error = None
    client.fail_archive_error = exc_factory()
    await backfiller.run()
    assert any("MaiGO L0 原件书库回填暂停" in line and line.endswith(f": {expected_suffix}") for line in warnings), (
        warnings
    )

    # 3) L0 世界笔记/同伴名册暂停告警
    warnings.clear()
    client.fail_archive_error = None
    client.fail_world_archive_error = exc_factory()
    await backfiller.run()
    assert any(
        "MaiGO 世界笔记/同伴名册回填暂停" in line and line.endswith(f": {expected_suffix}") for line in warnings
    ), warnings

    # 4) L2 实体关系暂停告警
    warnings.clear()
    client.fail_world_archive_error = None
    client.fail_knowledge_error = exc_factory()
    await backfiller.run()
    assert any("MaiGO L2 实体关系回填暂停" in line and line.endswith(f": {expected_suffix}") for line in warnings), (
        warnings
    )


@pytest.mark.asyncio
async def test_realtime_signals_live_activity_and_maigo_tool_provider() -> None:
    """验证播中实时信令收发、游戏里程碑近况同步与工具清单动态可见名单。"""
    from src.modules.events.payloads.game import GamePayload
    from src.modules.maigo_sync import LiveSignalEntry, MaiGOToolProvider
    from src.modules.tools.models import ToolInvocation

    now_val = 1_800_100_000_000
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = MaiGOBridge(
        event_bus=bus,
        client=client,
        branch_id="amaidesu",
        heartbeat_interval_ms=60_000,
        sse_enabled=False,
        clock_ms=lambda: now_val,
    )
    bridge.lifecycle.setup()

    received: List[LiveSignalEntry] = []

    async def _handler(entry: LiveSignalEntry) -> bool:
        received.append(entry)
        return True

    bridge.lifecycle.bind_signal_handler(_handler)

    try:
        started = LiveStartedPayload(
            live_session_id=88,
            kind=SESSION_KIND_LIVE,
            title="工坊实况",
            platform="bilibili",
            room_id="9001",
            started_at_ms=now_val,
        )
        assert await bridge.lifecycle.ensure_checked_out(started, save_id="save-demo-1") is True

        # 1. 收到副屏托付：通过心跳增量拉回、触发回调、去重并回写 delivered
        client.pending_signals = [
            {
                "id": 12,
                "kind": "action",
                "requester": "群友乙",
                "content": "往营地仓储终端放一桶水",
                "status": "pending",
                "reply_back": True,
                "created_at_ms": now_val + 1_000,
            }
        ]
        assert await bridge.agent_view.flush_heartbeat() is True
        assert len(received) == 1
        assert received[0].id == 12 and received[0].requester == "群友乙"
        assert client.signal_patches[-1] == ("chk-101", 12, {"status": "delivered"})

        # 再次心跳带上游标 last_signal_id=12，不重复投递
        assert await bridge.agent_view.flush_heartbeat() is True
        assert len(received) == 1
        assert client.heartbeats[-1][1]["last_signal_id"] == 12

        # 2. 游戏里程碑事件自动写入 live_activity 并在节流窗口满足时触发心跳上报
        now_val += 10_000
        await bus.emit(
            CoreEvents.GAME_MILESTONE,
            GamePayload(
                live_session_id=88,
                game="minecraft",
                event_type="milestone",
                message="已经把一桶水存进营地仓储终端",
            ),
            source="minecraft",
        )
        await bus.wait_until_drained()
        last_hb = client.heartbeats[-1][1]
        assert "live_activity" in last_hb
        assert "已经把一桶水存进营地仓储终端" in last_hb["live_activity"]["recent_highlights"]

        # 3. MaiGOToolProvider 动态跟随当前主控 Agent，并打通结单、主动发群与查看副屏动态
        current_lead: List[Optional[str]] = [None]
        provider = MaiGOToolProvider(bridge.agent_view, lead_agent_provider=lambda: current_lead[0])
        specs_streamer = list(provider.list_tools())
        assert {s.full_name for s in specs_streamer} == {
            "maigo_update_note",
            "maigo_post_to_group",
            "maigo_check_messages",
            "maigo_post_board_message",
        }
        assert all(s.visible_to == ["streamer"] for s in specs_streamer)

        current_lead[0] = "minecraft"
        specs_game = list(provider.list_tools())
        assert all(s.visible_to == ["streamer", "minecraft"] for s in specs_game)
        assert "maigo_update_note" in provider.guide_for("minecraft")

        # 调用 maigo_update_note 结单
        upd_res = await provider.invoke(
            ToolInvocation(
                tool_name="update_note",
                arguments={"signal_id": 12, "status": "done", "result": "水放进终端啦"},
            )
        )
        assert upd_res.success is True
        assert client.signal_patches[-1] == ("chk-101", 12, {"status": "done", "reply_note": "水放进终端啦"})
        assert bridge.agent_view.open_live_signals() == []

        # 调用 maigo_post_to_group 主动向副屏群聊说话：未登记频道名录时不该暴露 group 参数，发往默认主互通群
        post_spec = next(s for s in specs_game if s.name == "post_to_group")
        assert "group" not in post_spec.parameters_schema["properties"]
        post_res = await provider.invoke(
            ToolInvocation(
                tool_name="post_to_group",
                arguments={"content": "做出第一块合金锭啦！"},
            )
        )
        assert post_res.success is True
        assert client.posted_signals[-1][1]["direction"] == "from_live"
        assert client.posted_signals[-1][1]["target_scope"] == ""

        # 调用 maigo_check_messages 查看副屏动态
        chk_res = await provider.invoke(ToolInvocation(tool_name="check_messages", arguments={}))
        assert chk_res.success is True
        assert "新建筑计划" in chk_res.content
    finally:
        await bridge.lifecycle.stop()


class _RecordingResponse:
    """记录请求参数用的最小异步 HTTP 响应替身。"""

    status = 200

    async def text(self) -> str:
        return "{}"

    async def json(self) -> Dict[str, Any]:
        return {"ok": True}

    async def __aenter__(self) -> _RecordingResponse:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None


class _RecordingSession:
    """记录每次请求方法、URL 与 timeout 参数的假 HTTP 会话。"""

    def __init__(self, default_timeout: aiohttp.ClientTimeout) -> None:
        self.default_timeout = default_timeout
        self.closed = False
        self.calls: List[Tuple[str, str, Optional[float]]] = []

    def _record(self, method: str, url: str, kwargs: Dict[str, Any]) -> _RecordingResponse:
        timeout = kwargs.get("timeout")
        total = timeout.total if isinstance(timeout, aiohttp.ClientTimeout) else None
        self.calls.append((method, url, total))
        return _RecordingResponse()

    def post(self, url: str, **kwargs: Any) -> _RecordingResponse:
        return self._record("POST", url, kwargs)

    def get(self, url: str, **kwargs: Any) -> _RecordingResponse:
        return self._record("GET", url, kwargs)

    def patch(self, url: str, **kwargs: Any) -> _RecordingResponse:
        return self._record("PATCH", url, kwargs)

    async def close(self) -> None:
        self.closed = True


async def test_http_client_applies_split_timeouts_and_allows_overrides() -> None:
    """重型写接口默认使用 30s 宽裕超时，高频实时接口保持 5s 短超时，且支持构造与单次调用覆盖。"""
    sessions: List[_RecordingSession] = []

    def _factory(default_timeout: aiohttp.ClientTimeout) -> _RecordingSession:
        sess = _RecordingSession(default_timeout)
        sessions.append(sess)
        return sess

    client = HttpMaiGOClient(base_url="http://maigo.local", token="tok", session_factory=_factory)
    try:
        assert client.timeout_ms == 5_000
        assert client.heavy_write_timeout_ms == 30_000

        # 高频/实时接口走短超时 5s
        await client.checkout({"branch_id": "amaidesu"})
        await client.heartbeat("chk-1", {"consumed_seed_ids": []})
        await client.consume_topic(1, branch_id="amaidesu")
        await client.recall(query="灯塔")
        await client.list_signals("chk-1")
        await client.patch_signal("chk-1", 3, {"status": "done"})
        await client.post_signal("chk-1", {"content": "hello"})
        await client.get_context(branch_id="amaidesu")

        # 重型写入与回填接口默认走 30s 宽裕超时
        await client.checkin("chk-1", {"discarded": False})
        await client.ingest_knowledge({"branch_id": "amaidesu", "entities": [], "relations": []})
        await client.ingest_archive({"branch_id": "amaidesu", "records": []})
        await client.post_events([{"idempotency_key": "k1"}])

        # 单次调用级 timeout_ms 覆盖
        await client.checkin("chk-1", {"discarded": False}, timeout_ms=45_000)
        await client.ingest_knowledge({"branch_id": "amaidesu", "relations": []}, timeout_ms=15_000)
        await client.heartbeat("chk-1", {}, timeout_ms=1_500)
        await client.recall(query="灯塔", timeout_ms=800)

        assert len(sessions) == 1
        recorded = [(path.replace("http://maigo.local", ""), total) for _, path, total in sessions[0].calls]
        assert recorded == [
            ("/api/v1/sessions/checkout", 5.0),
            ("/api/v1/sessions/chk-1/heartbeat", 5.0),
            ("/api/v1/topics/1/consume", 5.0),
            ("/api/v1/views/recall", 5.0),
            ("/api/v1/sessions/chk-1/signals", 5.0),
            ("/api/v1/sessions/chk-1/signals/3", 5.0),
            ("/api/v1/sessions/chk-1/signals", 5.0),
            ("/api/v1/views/context", 5.0),
            ("/api/v1/sessions/chk-1/checkin", 30.0),
            ("/api/v1/knowledge/ingest", 30.0),
            ("/api/v1/archive/ingest", 30.0),
            ("/api/v1/events", 30.0),
            ("/api/v1/sessions/chk-1/checkin", 45.0),
            ("/api/v1/knowledge/ingest", 15.0),
            ("/api/v1/sessions/chk-1/heartbeat", 1.5),
            ("/api/v1/views/recall", 0.8),
        ]
    finally:
        await client.close()

    # 构造参数显式覆盖两档超时
    custom = HttpMaiGOClient(
        base_url="http://maigo.local",
        timeout_ms=2_000,
        heavy_write_timeout_ms=25_000,
        session_factory=_factory,
    )
    try:
        assert custom.timeout_ms == 2_000
        assert custom.heavy_write_timeout_ms == 25_000
        await custom.heartbeat("chk-2", {})
        await custom.checkin("chk-2", {})
        assert [t for _, _, t in sessions[-1].calls] == [2.0, 25.0]
    finally:
        await custom.close()


async def test_backfill_l2_persists_cursor_per_batch_and_resumes_remaining_only(tmp_path: Path) -> None:
    """L2 第 2 批超时失败时，第 1 批已完成游标已立刻落盘；重跑只补发剩余批次且绝不重传第 1 批。"""
    db_file = tmp_path / "l2_resume.db"
    state_file = tmp_path / "l2_resume_state.json"
    now_val = 1_800_200_000_000
    recent_t = now_val - 3_600_000

    db = SQLiteDatabase(db_file)
    await db.initialize()
    try:
        sid = await db.sessions.insert_live_session(
            stream_id="live-l2-1",
            platform="bilibili",
            kind=SESSION_KIND_LIVE,
            started_at_ms=recent_t,
            title="L2断点续传测试场",
        )
        # 2 条现行社交事实 + 同场 3 条玩家互动 = 共 5 条 L2 关系（batch_size=2 拆成 3 批）
        for idx in range(2):
            await db.execute(
                "INSERT INTO game_social_facts (game, save_id, save_name, kind, text, quote, status, created_session_id, created_at_ms, updated_at_ms) "
                "VALUES ('minecraft', 'save-l2', '续传档', 'members', ?, '', 'active', ?, ?, ?)",
                (f"社交事实第 {idx + 1} 条", sid, recent_t + idx * 10, recent_t + idx * 10),
            )
        player = await db.game_players.meet_player(
            game="minecraft", uuid="uuid-l2-p1", name="同伴丙", live_session_id=sid, at_ms=recent_t + 50
        )
        for idx in range(3):
            await db.game_players.add_interaction(
                player_id=player.id,
                live_session_id=sid,
                kind="gift",
                fact={"item": f"矿石{idx + 1}", "count": idx + 1},
                at_ms=recent_t + 100 + idx * 10,
            )
    finally:
        await db.close()

    client = StubMaiGOClient()
    # 第 1 批（2 条社交事实）成功，第 2 批（前 2 条互动）超时失败
    client.fail_knowledge_after = 1
    client.fail_knowledge_error = TimeoutError()

    backfiller = StartupHistoryBackfiller(
        db_path=db_file,
        state_path=state_file,
        client=client,
        branch_id="amaidesu",
        since_days=30,
        batch_size=2,
        batch_interval_ms=0,
        clock_ms=lambda: now_val,
    )

    await backfiller.run()
    assert len(client.knowledge_batches) == 1
    first_keys = [rel["idempotency_key"] for rel in client.knowledge_batches[0]["relations"]]
    assert len(first_keys) == 2

    # 校验磁盘状态：第 1 批的 2 条社交事实已落盘，场次互动尚未完成故不标 completed_knowledge_sessions
    st1 = json.loads(state_file.read_text(encoding="utf-8"))
    assert len(st1["completed_social_facts"]) == 2
    assert st1["completed_knowledge_interactions"] == []
    assert sid not in st1["completed_knowledge_sessions"]

    # 第 2 次重跑：放行第 2 批（前 2 条互动），第 3 批（最后 1 条互动）再次超时失败
    client.fail_knowledge_after = 2
    await backfiller.run()
    assert len(client.knowledge_batches) == 2
    second_keys = [rel["idempotency_key"] for rel in client.knowledge_batches[1]["relations"]]
    assert len(second_keys) == 2
    assert set(first_keys).isdisjoint(second_keys)

    st2 = json.loads(state_file.read_text(encoding="utf-8"))
    assert len(st2["completed_knowledge_interactions"]) == 2
    assert sid not in st2["completed_knowledge_sessions"]

    # 第 3 次重跑恢复：仅补发剩余最后 1 条互动，场次完结写入；再跑第 4 次幂等返回 0
    client.fail_knowledge_after = None
    client.fail_knowledge_error = None
    sent_final = await backfiller.run()
    assert sent_final == 1
    assert len(client.knowledge_batches) == 3
    all_keys = [rel["idempotency_key"] for batch in client.knowledge_batches for rel in batch["relations"]]
    assert len(all_keys) == 5
    assert len(set(all_keys)) == 5

    st3 = json.loads(state_file.read_text(encoding="utf-8"))
    assert len(st3["completed_knowledge_interactions"]) == 3
    assert sid in st3["completed_knowledge_sessions"]
    assert await backfiller.run() == 0


async def test_backfill_l1_and_world_records_persist_cursor_per_batch(tmp_path: Path) -> None:
    """L1 主线事件与 L0 世界笔记/同伴名册在第 2 批失败时同样每批落盘，续传只补发剩余批次。"""
    db_file = tmp_path / "l1_world_resume.db"
    state_file = tmp_path / "l1_world_resume_state.json"
    now_val = 1_800_300_000_000
    recent_t = now_val - 3_600_000

    db = SQLiteDatabase(db_file)
    await db.initialize()
    try:
        sid = await db.sessions.insert_live_session(
            stream_id="live-l1-w-1",
            platform="bilibili",
            kind=SESSION_KIND_LIVE,
            started_at_ms=recent_t,
            title="L1与世界笔记续传测试场",
        )
        chat_id = await db.chat.insert_live_chat(
            live_session_id=sid,
            timestamp_ms=recent_t + 10,
            sender_role="assistant",
            content="记录一下今天建好的多处设施和同伴",
            message_type="speech",
        )
        for idx in range(3):
            await db.archive.insert_line(
                live_session_id=sid,
                text=f"主线事件第 {idx + 1} 条",
                quote="原话",
                evidence_chat_id=chat_id,
                game="minecraft",
                save_id="save-w",
            )
        for idx in range(3):
            await db.execute(
                "INSERT INTO game_creatures (game, world_key, creature_key, type, kind, name, nickname, updated_at_ms) "
                "VALUES ('minecraft', 'save-w', ?, 'wolf', 'wolf', '狼', ?, ?)",
                (f"uuid:wolf-{idx + 1}", f"小狼{idx + 1}", recent_t + 100 + idx),
            )
    finally:
        await db.close()

    client = StubMaiGOClient()
    # 1) L1 第 1 批（2 条）成功，第 2 批（1 条）失败
    client.fail_post_after = 1
    client.fail_post_error = TimeoutError()
    backfiller = StartupHistoryBackfiller(
        db_path=db_file,
        state_path=state_file,
        client=client,
        branch_id="amaidesu",
        since_days=30,
        batch_size=2,
        batch_interval_ms=0,
        clock_ms=lambda: now_val,
    )
    assert await backfiller.run() == 2
    st_l1 = json.loads(state_file.read_text(encoding="utf-8"))
    assert len(st_l1["completed_l1_keys"]) == 2
    assert sid not in st_l1["completed_sessions"]

    # 2) 放行 L1 剩余 1 条，并在世界笔记/同伴名册第 2 批制造超时
    client.fail_post_after = None
    client.fail_post_error = None
    client.fail_world_archive_after = 1
    client.fail_world_archive_error = TimeoutError()
    await backfiller.run()

    all_l1_keys = [ev["idempotency_key"] for batch in client.posted_batches for ev in batch]
    assert len(all_l1_keys) == 3 and len(set(all_l1_keys)) == 3
    st_world = json.loads(state_file.read_text(encoding="utf-8"))
    assert sid in st_world["completed_sessions"]
    assert len(st_world["completed_world_keys"]) == 2

    # 3) 恢复后仅补发剩余 1 条同伴名册，零重复
    client.fail_world_archive_after = None
    client.fail_world_archive_error = None
    assert await backfiller.run() == 1
    world_recs = [
        rec
        for batch in client.archive_batches
        if batch.get("episode") is None and "external_episode_id" not in batch
        for rec in batch.get("records") or ()
    ]
    world_idem = [rec["idempotency_key"] for rec in world_recs]
    assert len(world_idem) == 3 and len(set(world_idem)) == 3
    assert await backfiller.run() == 0


async def test_observation_snapshot_pending_checkins_and_remote_overview(tmp_path: Path) -> None:
    """观测面接缝：快照反映签出/话头/便条/心跳状态，待补推记录带失败上下文，分支查询可透传。"""
    pending_path = tmp_path / "maigo_checkin_pending.jsonl"
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = MaiGOBridge(
        event_bus=bus,
        client=client,
        pending_log_path=pending_path,
        retry_delays_ms=(),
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
    bridge = MaiGOBridge(event_bus=EventBus(), client=SimpleNamespace(), retry_delays_ms=())
    try:
        with pytest.raises(AttributeError):
            await bridge.sync_status.remote_overview()
    finally:
        await bridge.lifecycle.stop()


async def test_backfill_runtime_snapshot_and_completed_counts(tmp_path: Path) -> None:
    """回填观测：运行态收尾干净、总量与断点计数可见；无待送内容时同样正常收尾。"""
    client = StubMaiGOClient()
    # 库文件不存在：collect 扫不到待送内容，走完整收尾分支
    idle_backfiller = StartupHistoryBackfiller(
        db_path=tmp_path / "missing.db",
        state_path=tmp_path / "idle_state.json",
        client=client,
        since_days=30,
        batch_interval_ms=0,
        clock_ms=lambda: 9_000,
    )
    assert await idle_backfiller.run() == 0
    idle_rt = idle_backfiller.runtime_snapshot()
    assert idle_rt["running"] is False and idle_rt["finished_at_ms"] == 9_000
    assert idle_rt["totals"]["l1_entries_total"] == 0 and idle_rt["sent_total"] == 0
    idle_counts = await idle_backfiller.completed_counts()
    assert idle_counts["sessions"] == 0 and idle_counts["updated_at_ms"] == 0

    # 播种一场带档案行的正式场，回填后总量与断点计数对得上
    db_file = tmp_path / "hist.db"
    db = SQLiteDatabase(db_file)
    await db.initialize()
    try:
        sid = await db.sessions.insert_live_session(
            stream_id="live-obs", platform="bilibili", kind=SESSION_KIND_LIVE, started_at_ms=1_000, title="回填观测场"
        )
        chat_id = await db.chat.insert_live_chat(
            live_session_id=sid,
            timestamp_ms=1_500,
            sender_role="assistant",
            content="今晚在海岸边把新灯塔点亮啦",
            message_type="speech",
        )
        await db.archive.insert_line(
            live_session_id=sid,
            text="在MC海岸边建成了新灯塔",
            quote="今晚在海岸边把新灯塔点亮啦",
            evidence_chat_id=chat_id,
            game="minecraft",
            save_id="save-obs-1",
            save_name="观测档",
            highlight=False,
        )
    finally:
        await db.close()

    backfiller = StartupHistoryBackfiller(
        db_path=db_file,
        state_path=tmp_path / "backfill_state.json",
        client=client,
        since_days=30,
        batch_interval_ms=0,
        clock_ms=lambda: 9_000,
    )
    sent = await backfiller.run()
    assert sent > 0
    rt = backfiller.runtime_snapshot()
    assert rt["running"] is False and rt["finished_at_ms"] == 9_000
    assert rt["started_at_ms"] == 9_000
    assert rt["totals"]["l1_entries_total"] >= 1 and rt["totals"]["l0_sessions_total"] == 1
    assert rt["last_error"] == ""
    counts = await backfiller.completed_counts()
    assert counts["sessions"] == 1 and counts["archive_sessions"] == 1
    assert counts["updated_at_ms"] == 9_000

    # 快照 → 观测 schema 检视：totals 以嵌套结构非零传播，扁平写法漂移时此处报错
    status_payload = {"available": True, **backfiller.runtime_snapshot(), "completed": counts}
    parsed = MaigoBackfillResponse(**status_payload)
    assert parsed.totals.l1_entries_total >= 1
    assert parsed.totals.l0_sessions_total == 1
    assert parsed.totals.world_records_total >= 0 and parsed.totals.kg_relations_total >= 0


async def test_photo_buffer_ttl_dedup_upload_and_idea_signal_isolation() -> None:
    """干净截图池去重/过期/带图发群与结单，以及 kind=idea 不进入未办便条义务清单。"""
    from src.modules.maigo_sync import LiveSignalEntry, MaiGOToolProvider, SharedPhotoBuffer
    from src.modules.tools.models import ToolInvocation

    now_val = 2_000_000_000_000
    jpeg_bytes = b"\xff\xd8\xff\xe0" + b"fake-jpeg-payload" * 8
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"fake-png-payload" * 8

    buf = SharedPhotoBuffer(max_items=2, ttl_ms=300_000, clock_ms=lambda: now_val)
    # 非图片字节直接拒收
    assert buf.stash(b"not-an-image") is None
    pid1 = buf.stash(jpeg_bytes, summary="新灯塔全景", saved_path="/tmp/photo-1.jpg")
    assert pid1 == "photo_1"
    # 同路径再次入池直接复用原编号，防多路回调重复占槽
    assert buf.stash(jpeg_bytes, summary="新灯塔全景", saved_path="/tmp/photo-1.jpg") == "photo_1"
    pid2 = buf.stash(png_bytes, summary="仓库箱子界面", saved_path="/tmp/photo-2.png")
    assert pid2 == "photo_2"

    class _PhotoClient(StubMaiGOClient):
        def __init__(self) -> None:
            super().__init__()
            self.uploaded: List[bytes] = []

        async def upload_media(
            self,
            image_bytes: bytes,
            *,
            timeout_ms: Optional[int] = None,
        ) -> Dict[str, Any]:
            del timeout_ms
            self.uploaded.append(image_bytes)
            return {"ok": True, "media_id": f"200000000000{len(self.uploaded)}-abcdef123456.jpg"}

    bus = EventBus()
    client = _PhotoClient()
    bridge = MaiGOBridge(
        event_bus=bus,
        client=client,
        sse_enabled=False,
        retry_delays_ms=(),
        clock_ms=lambda: now_val,
        photo_buffer=buf,
    )
    delivered: List[LiveSignalEntry] = []

    async def _handler(sig: LiveSignalEntry) -> bool:
        delivered.append(sig)
        return True

    bridge.lifecycle.bind_signal_handler(_handler)
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=202, kind=SESSION_KIND_LIVE)
        )
        # 开播签出会清空上一场遗留截图，重新放入本场刚拍的两张干净截图
        assert buf.get("photo_1") is None
        pid_post = buf.stash(jpeg_bytes, summary="飞艇外景", saved_path="/tmp/live-1.jpg")
        pid_done = buf.stash(png_bytes, summary="水桶放好", saved_path="/tmp/live-2.png")
        assert pid_post is not None and pid_done is not None

        # 收到一条群友轻想法（kind=idea）与一条亲口答应事项（kind=action）
        client.pending_signals = [
            {
                "id": 31,
                "kind": "idea",
                "requester": "群友丙",
                "content": "要不顺便把屋顶换成铜块",
                "status": "pending",
                "reply_back": False,
                "created_at_ms": now_val,
            },
            {
                "id": 32,
                "kind": "action",
                "requester": "群友丁",
                "content": "把铁锭放进二号箱",
                "status": "pending",
                "reply_back": True,
                "created_at_ms": now_val + 1,
            },
        ]
        assert await bridge.agent_view.pull_pending_signals() == 2
        assert [s.kind for s in delivered] == ["idea", "action"]
        # idea 绝不进入本场必须履约结案的 open_live_signals 清单，只留 action
        assert [s.id for s in bridge.agent_view.open_live_signals()] == [32]

        provider = MaiGOToolProvider(bridge.agent_view, lead_agent_provider=lambda: "minecraft")
        # 晒图发群：先上传拿 media_id，再附带在 from_live post 信令里
        post_res = await provider.invoke(
            ToolInvocation(
                tool_name="post_to_group",
                arguments={"content": "快看我刚试飞的飞艇！", "photo_id": pid_post},
            )
        )
        assert post_res.success is True
        assert len(client.uploaded) == 1
        assert client.posted_signals[-1][1]["media_id"].endswith(".jpg")

        # 带图结单：上传另一张图并随 patch_signal 发回原群
        upd_res = await provider.invoke(
            ToolInvocation(
                tool_name="update_note",
                arguments={"signal_id": 32, "status": "done", "result": "放好啦，截图给你看", "photo_id": pid_done},
            )
        )
        assert upd_res.success is True
        assert len(client.uploaded) == 2
        assert client.signal_patches[-1][2]["media_id"].endswith(".jpg")

        # 超过 5 分钟 TTL 后再引用旧 photo_id 应明确拒收并提示
        now_val += 301_000
        expired_res = await provider.invoke(
            ToolInvocation(
                tool_name="post_to_group",
                arguments={"content": "过期旧图测试", "photo_id": pid_post},
            )
        )
        assert expired_res.success is False
        assert "过期" in (expired_res.error_message or "")
    finally:
        await bridge.lifecycle.stop()


async def test_bridge_journals_checkout_signals_topic_used_and_sent_checkin(tmp_path: Path) -> None:
    """桥接器在签出/收便条/选话头/签入成功四个动作点写观测留档；签入失败不写签入留档。"""
    bus = EventBus()
    client = StubMaiGOClient()
    sent_log = CheckinSentLog(tmp_path / "sent.jsonl")
    received_log = ReceivedItemLog(tmp_path / "received.jsonl")
    bridge = MaiGOBridge(
        event_bus=bus,
        client=client,
        retry_delays_ms=(),
        heartbeat_interval_ms=60_000,
        checkin_sent_log=sent_log,
        received_log=received_log,
    )
    bridge.lifecycle.setup()
    try:
        # 开播签出 → checkout_brief 留档（简报/话头卡/承诺随行）
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=91, kind=SESSION_KIND_LIVE, title="留档场", started_at_ms=1_000),
            source="test",
        )
        await bus.wait_until_drained()
        received = received_log.read_all()
        assert received[0]["kind"] == "checkout_brief" and received[0]["live_session_id"] == 91
        assert received[0]["topic_cards"][0]["title"] == "粘土手工甲鱼视频"

        # 选用跨端话头 → topic_used 留档
        bridge.agent_view.mark_card_used(-21)
        received = received_log.read_all()
        assert received[-1]["kind"] == "topic_used" and received[-1]["title"] == "粘土手工甲鱼视频"

        # 心跳拉到跨端便条 → signal 留档
        client.pending_signals = [
            {"id": 12, "kind": "action", "requester": "憧憬少", "content": "帮我带杯水", "status": "pending"}
        ]
        assert await bridge.agent_view.flush_heartbeat() is True
        received = received_log.read_all()
        assert any(r["kind"] == "signal" and r["content"] == "帮我带杯水" for r in received)

        # 签入成功 → 留档当次实际载荷
        assert await bridge.lifecycle.push_settled_session(91, artifacts=SessionArtifacts()) is True
        (sent,) = sent_log.read_all()
        assert sent["live_session_id"] == 91 and sent["payload"]["discarded"] is False
    finally:
        await bridge.lifecycle.stop()

    # 第二座桥：签入持续失败 → 只落待补推队列，不写签入留档
    bus2 = EventBus()
    client2 = StubMaiGOClient()
    client2.fail_checkin_times = 99
    sent_log2 = CheckinSentLog(tmp_path / "sent2.jsonl")
    bridge2 = MaiGOBridge(
        event_bus=bus2,
        client=client2,
        retry_delays_ms=(),
        heartbeat_interval_ms=60_000,
        checkin_sent_log=sent_log2,
        pending_log_path=tmp_path / "pending.jsonl",
    )
    bridge2.lifecycle.setup()
    try:
        await bus2.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=92, kind=SESSION_KIND_LIVE, title="失败场", started_at_ms=2_000),
            source="test",
        )
        await bus2.wait_until_drained()
        assert await bridge2.lifecycle.push_settled_session(92, artifacts=SessionArtifacts()) is False
        assert sent_log2.read_all() == []
        assert (tmp_path / "pending.jsonl").is_file()  # 待补推条目照旧落盘
    finally:
        await bridge2.lifecycle.stop()


async def test_resolve_promise_http_immediate_and_offline_fallback(tmp_path: Path) -> None:
    """HttpMaiGOClient.resolve_promise 直连端点正确；Bridge 在线即同步摘除简报，离线转下播兜底。"""
    seen_requests: List[Tuple[str, Dict[str, Any]]] = []

    async def _handle_resolve(request: web.Request) -> web.Response:
        body = await request.json()
        seen_requests.append((request.match_info["anchor_id"], dict(body)))
        return web.json_response(
            {"ok": True, "anchor_id": int(request.match_info["anchor_id"]), "status": body["status"]}
        )

    app = web.Application()
    app.router.add_post("/api/v1/promises/{anchor_id}/resolve", _handle_resolve)
    async with TestServer(app) as server:
        http_client = HttpMaiGOClient(base_url=str(server.make_url("")), token="t")
        try:
            resp = await http_client.resolve_promise(82, status="closed", note="水桶已交付", branch_id="amaidesu")
            assert resp["ok"] is True
            assert seen_requests == [("82", {"status": "closed", "note": "水桶已交付", "branch_id": "amaidesu"})]
        finally:
            await http_client.close()

    # Bridge：覆盖 embedded 于 stable_brief 与仅在 open_promises 两种场景的即时摘除 + 离线转兜底
    bus = EventBus()
    client = StubMaiGOClient(
        checkout_response={
            "checkout_id": "chk-res-1",
            "brief_etag": "etag-1",
            "stable_brief": "## 还记挂的事\n- [约#82] 下次回营拿水桶（来自maibot）\n- [约#83] 周末去海边玩（来自maibot）",
            "live_context": "",
            "open_promises": [
                {"id": 82, "content": "下次回营拿水桶", "status": "open", "source_branch": "maibot", "save_id": "s1"},
                {"id": 83, "content": "周末去海边玩", "status": "open", "source_branch": "maibot", "save_id": "s1"},
                {"id": 84, "content": "帮群友测试红沙线", "status": "open", "source_branch": "maibot", "save_id": "s1"},
            ],
            "topic_cards": [],
            "person_directory": [],
            "save_brief": "",
        }
    )
    bridge = MaiGOBridge(event_bus=bus, client=client, sse_enabled=False, retry_delays_ms=())
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=301, kind=SESSION_KIND_LIVE)
        )
        ext_before = bridge.agent_view.render_brief_extension()
        assert "跨端约#82" in ext_before and "跨端约#84" in ext_before

        # 1) 在线即时结案：HTTP 调用成功，且从扩展简报立即摘除
        r1 = await bridge.agent_view.resolve_promise_now(82, status="closed", note="已放回箱子")
        assert r1["ok"] is True and r1["synced_now"] is True and r1["queued_for_checkin"] is False
        assert bridge.agent_view.get_open_promise(82) is None
        assert "跨端约#82" not in bridge.agent_view.render_brief_extension()
        assert "跨端约#83" in bridge.agent_view.render_brief_extension()

        # 2) 服务端暂时断连时降级兜底：记入下播签入待推列表并同样立即摘除简报
        client.fail_resolve_error = ConnectionError("temporary offline")
        r2 = await bridge.agent_view.resolve_promise_now(84, status="void", note="条件已失效")
        assert r2["ok"] is True and r2["synced_now"] is False and r2["queued_for_checkin"] is True
        assert "跨端约#84" not in bridge.agent_view.render_brief_extension()

        # 4xx 拒收绝不静默伪造成功
        client.fail_resolve_error = MaiGORejected("HTTP 404: not found")
        r3 = await bridge.agent_view.resolve_promise_now(83, status="closed", note="试试")
        assert r3["ok"] is False and bridge.agent_view.get_open_promise(83) is not None
    finally:
        await bridge.lifecycle.stop()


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
    bridge = MaiGOBridge(
        event_bus=bus,
        client=slow_client,
        pending_log_path=pending_path,
        sse_enabled=False,
        retry_delays_ms=(),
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
    replay_bridge = MaiGOBridge(
        event_bus=EventBus(),
        client=replay_client,
        pending_log_path=pending_path,
        sse_enabled=False,
        retry_delays_ms=(),
    )
    try:
        assert await replay_bridge.lifecycle.replay_pending_checkins() == 1
        assert not pending_path.exists()
        assert replay_client.checkins[-1][1]["save_id"] == "save-cancel-1"
    finally:
        await replay_bridge.lifecycle.stop()


async def test_maigo_tool_provider_dispatches_prefixed_names_through_tool_registry(tmp_path: Path) -> None:
    """经过真实 ToolRegistry 注册并按 maigo_* 全名调用三个工具时，均正确路由而不报未知工具。"""
    from src.modules.maigo_sync import MaiGOToolProvider

    bus = EventBus()
    client = StubMaiGOClient()
    bridge = MaiGOBridge(
        event_bus=bus,
        client=client,
        pending_log_path=tmp_path / "pending.jsonl",
        sse_enabled=False,
        retry_delays_ms=(),
        clock_ms=lambda: 88_000,
    )
    bridge.lifecycle.setup()
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=501, kind=SESSION_KIND_LIVE)
        )
        client.pending_signals = [
            {
                "id": 77,
                "kind": "action",
                "requester": "群友甲",
                "content": "记得修一下门口轨道",
                "status": "pending",
                "reply_back": True,
                "created_at_ms": 87_500,
            }
        ]
        assert await bridge.agent_view.flush_heartbeat() is True

        registry = ToolRegistry()
        registry.register_provider(MaiGOToolProvider(bridge.agent_view, lead_agent_provider=lambda: "minecraft"))

        chk_res = await registry.invoke(ToolInvocation(tool_name="maigo_check_messages", arguments={}))
        assert chk_res.success is True
        assert chk_res.tool_name == "maigo_check_messages"
        assert "记得修一下门口轨道" in chk_res.content

        post_res = await registry.invoke(
            ToolInvocation(
                tool_name="maigo_post_to_group",
                arguments={"content": "轨道已经修通啦"},
            )
        )
        assert post_res.success is True
        assert post_res.tool_name == "maigo_post_to_group"
        assert client.posted_signals[-1][1]["content"] == "轨道已经修通啦"

        upd_res = await registry.invoke(
            ToolInvocation(
                tool_name="maigo_update_note",
                arguments={"signal_id": 77, "status": "done", "result": "门口轨道已修好"},
            )
        )
        assert upd_res.success is True
        assert upd_res.tool_name == "maigo_update_note"
        assert client.signal_patches[-1] == ("chk-101", 77, {"status": "done", "reply_note": "门口轨道已修好"})
        assert bridge.agent_view.open_live_signals() == []
    finally:
        await bridge.lifecycle.stop()


async def test_post_to_group_resolves_channel_alias_and_rejects_unknown(tmp_path: Path) -> None:
    """登记频道后直播端只报别名：真实群标识进信令而不出现在提示词里，报未登记别名当场拒收。"""
    from src.modules.maigo_sync import MaiGOToolProvider
    from src.modules.maigo_sync.config_schema import GroupChannelConfig

    bus = EventBus()
    client = StubMaiGOClient()
    bridge = MaiGOBridge(
        event_bus=bus,
        client=client,
        pending_log_path=tmp_path / "pending.jsonl",
        sse_enabled=False,
        retry_delays_ms=(),
        clock_ms=lambda: 99_000,
        group_channels=[
            GroupChannelConfig(id="dev", target="A" * 32, purpose="开发反馈"),
            GroupChannelConfig(id="fans", target="B" * 32, purpose="日常晒图"),
        ],
    )
    bridge.lifecycle.setup()
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=502, kind=SESSION_KIND_LIVE)
        )
        provider = MaiGOToolProvider(bridge.agent_view, lead_agent_provider=lambda: "minecraft")

        spec = next(s for s in provider.list_tools() if s.name == "post_to_group")
        group_schema = spec.parameters_schema["properties"]["group"]
        assert group_schema["enum"] == ["dev", "fans"]
        assert "开发反馈" in group_schema["description"] and "日常晒图" in group_schema["description"]
        # 群标识只在配置里：工具说明与结果里都不许出现
        assert "A" * 32 not in json.dumps(spec.parameters_schema, ensure_ascii=False)

        ok_res = await provider.invoke(
            ToolInvocation(tool_name="post_to_group", arguments={"content": "卡住了，求救", "group": "dev"})
        )
        assert ok_res.success is True
        assert client.posted_signals[-1][1]["target_scope"] == "A" * 32
        assert "A" * 32 not in ok_res.content

        bad_res = await provider.invoke(
            ToolInvocation(tool_name="post_to_group", arguments={"content": "发错地方了", "group": "核心开发群"})
        )
        assert bad_res.success is False
        assert bad_res.failure_kind == "business"
        assert "dev" in (bad_res.error_message or "") and "fans" in (bad_res.error_message or "")
        assert len(client.posted_signals) == 1
    finally:
        await bridge.lifecycle.stop()


async def test_backfill_auth_error_aborts_without_advancing_cursor(tmp_path: Path) -> None:
    """回填遇到 HTTP 401/403（MaiGOAuthError）必须中止且不推进游标，令牌恢复后能完整补传。"""
    db_path = tmp_path / "auth_backfill.db"
    state_path = tmp_path / "backfill_state.json"
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        sid = await db.sessions.insert_live_session(started_at_ms=10_000, kind="live", title="测试直播场")
        await db.sessions.close_live_session(live_session_id=sid, ended_at_ms=20_000)
        chat_id = await db.chat.insert_live_chat(
            live_session_id=sid, timestamp_ms=15_000, sender_role="assistant", content="搞定啦", message_type="speech"
        )
        await db.archive.insert_line(
            live_session_id=sid, text="完成了测试任务", quote="搞定啦", evidence_chat_id=chat_id, highlight=True
        )
    finally:
        await db.close()

    client = StubMaiGOClient()
    client.fail_post_after = 0
    client.fail_post_error = MaiGOAuthError("HTTP 401: invalid token")
    backfiller = StartupHistoryBackfiller(
        db_path=db_path,
        state_path=state_path,
        client=client,
        since_days=30,
        batch_interval_ms=0,
        clock_ms=lambda: 30_000,
    )
    assert await backfiller.run() == 0
    # 鉴权失败后不得推进游标，状态文件不应把失败场次标记为已完成
    assert (await backfiller.completed_counts())["sessions"] == 0

    # 令牌修正后再次回填应完整送达 L1 与 L0
    client.fail_post_after = None
    client.fail_post_error = None
    sent = await backfiller.run()
    assert sent > 0
    assert (await backfiller.completed_counts())["sessions"] == 1
    assert len(client.posted_batches) == 1


async def test_checkin_marks_session_synced_prevents_backfill_double_write(tmp_path: Path) -> None:
    """下播签入成功后登记回填断点，避免下次启动回填以 backfill 幂等键重推同一场 L1/L0/L2 数据。"""
    db_path = tmp_path / "checkin_dedup.db"
    state_path = tmp_path / "backfill_state.json"
    db = SQLiteDatabase(db_path)
    await db.initialize()
    sid = await db.sessions.insert_live_session(started_at_ms=10_000, kind="live", title="签入去重场")
    await db.sessions.close_live_session(live_session_id=sid, ended_at_ms=20_000)
    chat_id = await db.chat.insert_live_chat(
        live_session_id=sid, timestamp_ms=15_000, sender_role="assistant", content="搞定了", message_type="speech"
    )
    await db.archive.insert_line(
        live_session_id=sid, text="签入已推送的里程碑", quote="搞定了", evidence_chat_id=chat_id, highlight=True
    )

    bus = EventBus()
    client = StubMaiGOClient()
    bridge = MaiGOBridge(
        event_bus=bus,
        client=client,
        pending_log_path=tmp_path / "pending.jsonl",
        backfill_db_path=db_path,
        backfill_state_path=state_path,
        backfill_on_startup=True,
        backfill_batch_interval_ms=0,
        sse_enabled=False,
        retry_delays_ms=(),
        clock_ms=lambda: 30_000,
    )
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=sid, kind=SESSION_KIND_LIVE)
        )
        artifacts = SessionArtifacts(
            sessions_repo=db.sessions,
            archive_repo=db.archive,
            commitments_repo=db.commitments,
            event_repo=db.events,
            chat_repo=db.chat,
            game_player_repo=db.game_players,
            social_fact_repo=db.social_facts,
        )
        assert await bridge.lifecycle.push_settled_session(sid, artifacts=artifacts) is True
        # 签入成功后，启动回填不得再次上传该场的 L1/L0 数据
        assert await bridge.lifecycle.run_startup_backfill() == 0
        assert client.posted_batches == []
        assert client.archive_batches == []
    finally:
        await bridge.lifecycle.stop()
        await db.close()


async def test_post_to_group_multi_channel_requires_group_and_guards_spam(tmp_path: Path) -> None:
    """多频道时 group 必填；同群 60 秒内连发与 5 分钟内近义复读均作业务拒收，推进假时钟后恢复可发。"""
    from src.modules.maigo_sync import MaiGOToolProvider
    from src.modules.maigo_sync.config_schema import GroupChannelConfig

    now_val = 1_000_000
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = MaiGOBridge(
        event_bus=bus,
        client=client,
        pending_log_path=tmp_path / "pending.jsonl",
        sse_enabled=False,
        retry_delays_ms=(),
        clock_ms=lambda: now_val,
        group_channels=[
            GroupChannelConfig(id="dev", target="A" * 32, purpose="开发反馈"),
            GroupChannelConfig(id="fans", target="B" * 32, purpose="粉丝日常"),
        ],
    )
    bridge.lifecycle.setup()
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=503, kind=SESSION_KIND_LIVE)
        )
        provider = MaiGOToolProvider(bridge.agent_view, lead_agent_provider=lambda: "minecraft")
        spec = next(s for s in provider.list_tools() if s.name == "post_to_group")
        assert "group" in spec.parameters_schema["required"]

        # 省略 group 应业务拒收
        missing_group = await provider.invoke(
            ToolInvocation(tool_name="post_to_group", arguments={"content": "忘了填群"})
        )
        assert missing_group.success is False and missing_group.failure_kind == "business"

        # 首次发往 fans 成功
        ok1 = await provider.invoke(
            ToolInvocation(
                tool_name="post_to_group", arguments={"content": "今天把风车水轮全搭好啦！", "group": "fans"}
            )
        )
        assert ok1.success is True

        # 10 秒后同群连发另一句 → 冷却业务拒收；但发往不同频道 dev 不受 fans 冷却阻塞
        now_val += 10_000
        cool_hit = await provider.invoke(
            ToolInvocation(
                tool_name="post_to_group", arguments={"content": "再补一句完全不同的新进展", "group": "fans"}
            )
        )
        assert cool_hit.success is False and cool_hit.failure_kind == "business"
        other_ch = await provider.invoke(
            ToolInvocation(
                tool_name="post_to_group", arguments={"content": "这边遇到个小报错需要看一眼", "group": "dev"}
            )
        )
        assert other_ch.success is True

        # 超过 60 秒冷却但仍在 5 分钟重复窗口内发高度相似内容 → 去重业务拒收
        now_val += 70_000
        dup_hit = await provider.invoke(
            ToolInvocation(tool_name="post_to_group", arguments={"content": "今天把风车水轮全搭好啦", "group": "fans"})
        )
        assert dup_hit.success is False and dup_hit.failure_kind == "business"

        # 发全新内容即可放行
        ok2 = await provider.invoke(
            ToolInvocation(
                tool_name="post_to_group", arguments={"content": "顺手在河边钓到了三条鲑鱼", "group": "fans"}
            )
        )
        assert ok2.success is True
        assert len(client.posted_signals) == 3
    finally:
        await bridge.lifecycle.stop()


# ---- 留言板：解析/渲染、签出解析与留档、SSE 拉取投递、check 工具回执、贴留言、端名册与工具 ----

_BOARD_RAW_MESSAGES = [
    {
        "id": 12,
        "source_branch": "maibot",
        "kind": "browsed",
        "summary": "群里聊过粘土手工视频",
        "reaction": "想顺带聊聊翻车经历",
        "created_at_ms": 1795488000000,
        "materials": [
            {"kind": "link", "url": "https://example.com/v", "title": "视频页", "material_id": None, "mime_type": ""},
            {"kind": "image", "url": "", "title": "", "material_id": 3, "mime_type": "image/png"},
        ],
    },
    {"id": 13, "source_branch": "bilibili_ops", "kind": "milestone", "summary": "B站粉丝过千"},
]


def test_parse_board_messages_tolerates_bad_rows_and_renders_lines() -> None:
    from src.modules.maigo_sync.board import parse_board_messages, render_board_messages_for_prompt

    entries = parse_board_messages(
        [
            *_BOARD_RAW_MESSAGES,
            {"id": "bad", "summary": "编号不是整数"},
            {"id": 14, "summary": ""},
            "junk",
            None,
        ]
    )
    assert [e.id for e in entries] == [12, 13]
    assert entries[0].materials[0].kind == "link" and entries[0].materials[0].url == "https://example.com/v"
    assert entries[0].materials[1].material_id == 3 and entries[0].materials[1].mime_type == "image/png"

    rendered = render_board_messages_for_prompt(entries)
    lines = rendered.splitlines()
    assert lines[0] == "- #12（来自maibot）：群里聊过粘土手工视频（附链接：视频页）（附图）对方备注：想顺带聊聊翻车经历"
    assert lines[1] == "- #13（来自bilibili_ops）：B站粉丝过千"
    assert "{" not in rendered  # 渲染结果里不出现 JSON

    # materials 缺失/非列表时不抛错
    assert parse_board_messages([{"id": 20, "summary": "无材料", "materials": "oops"}])[0].materials == []
    assert parse_board_messages("not-a-list") == []


def test_board_targets_include_self_filters_non_list_targets() -> None:
    from src.modules.maigo_sync.live_signals import board_targets_include_self

    assert board_targets_include_self("amaidesu", {"targets": ["Amaidesu", "maibot"]}) is True
    assert board_targets_include_self("amaidesu", {"targets": ["maibot"]}) is False
    assert board_targets_include_self("amaidesu", {"targets": "amaidesu"}) is False
    assert board_targets_include_self("amaidesu", {}) is False


async def test_prelive_checkout_is_adopted_by_formal_session(tmp_path: Path) -> None:
    """候场预签出后正式开播：复用同一个 checkout_id 改挂真实场次，补记接收回溯且不重复签出。"""
    bus = EventBus()
    client = StubMaiGOClient()
    client.checkout_response["board_messages"] = _BOARD_RAW_MESSAGES
    received_log = ReceivedItemLog(tmp_path / "received.jsonl")
    bridge = MaiGOBridge(
        event_bus=bus,
        client=client,
        heartbeat_interval_ms=60_000,
        retry_delays_ms=(),
        received_log=received_log,
    )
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
    bridge = MaiGOBridge(event_bus=bus, client=client, heartbeat_interval_ms=60_000, retry_delays_ms=())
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
    bridge = MaiGOBridge(event_bus=bus, client=client, heartbeat_interval_ms=60_000, retry_delays_ms=())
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


async def test_checkout_parses_board_messages_into_extension_and_received_log(tmp_path: Path) -> None:
    now_val = 1_900_000_000_000
    bus = EventBus()
    client = StubMaiGOClient()
    client.checkout_response["board_messages"] = _BOARD_RAW_MESSAGES
    received_log = ReceivedItemLog(tmp_path / "received.jsonl")
    bridge = MaiGOBridge(
        event_bus=bus,
        client=client,
        branch_id="amaidesu",
        sse_enabled=False,
        received_log=received_log,
        clock_ms=lambda: now_val,
    )
    try:
        assert await bridge.lifecycle.ensure_checked_out(LiveStartedPayload(live_session_id=61, kind=SESSION_KIND_LIVE))
        extension = bridge.agent_view.render_brief_extension()
        assert "【留言板留言】" in extension
        assert "- #12（来自maibot）：群里聊过粘土手工视频" in extension
        assert "（附图）" in extension and "对方备注：想顺带聊聊翻车经历" in extension

        rows = [r for r in received_log.read_all() if r["kind"] == "board_message"]
        assert [r["message_id"] for r in rows] == [12, 13]
        assert all(r["received_via"] == "checkout" for r in rows)
        assert rows[0]["live_session_id"] == 61
        assert rows[0]["received_at_ms"] == now_val
        assert rows[0]["materials"][1]["material_id"] == 3
    finally:
        await bridge.lifecycle.stop()


async def test_board_section_survives_promise_resolve_recalc() -> None:
    """结案跨端约定重算扩展简报时，留言段不得被抹掉。"""
    bus = EventBus()
    client = StubMaiGOClient()
    client.checkout_response["board_messages"] = _BOARD_RAW_MESSAGES
    bridge = MaiGOBridge(event_bus=bus, client=client, branch_id="amaidesu", sse_enabled=False)
    try:
        assert await bridge.lifecycle.ensure_checked_out(LiveStartedPayload(live_session_id=62, kind=SESSION_KIND_LIVE))
        assert (await bridge.agent_view.resolve_promise_now(9))["ok"] is True  # 签出默认含 maibot 的约#9
        assert "【留言板留言】" in bridge.agent_view.render_brief_extension()
        assert "- #12（来自maibot）" in bridge.agent_view.render_brief_extension()
    finally:
        await bridge.lifecycle.stop()


async def test_check_cross_branch_messages_returns_and_logs_board_messages(tmp_path: Path) -> None:
    now_val = 1_910_000_000_000
    bus = EventBus()
    client = StubMaiGOClient()
    client.context_response = {"live_context": "群里刚聊了新建筑计划", "board_messages": _BOARD_RAW_MESSAGES}
    received_log = ReceivedItemLog(tmp_path / "received.jsonl")
    bridge = MaiGOBridge(
        event_bus=bus,
        client=client,
        branch_id="amaidesu",
        sse_enabled=False,
        received_log=received_log,
        clock_ms=lambda: now_val,
    )
    try:
        assert await bridge.lifecycle.ensure_checked_out(LiveStartedPayload(live_session_id=63, kind=SESSION_KIND_LIVE))
        res = await bridge.agent_view.check_cross_branch_messages()
        assert res["ok"] is True
        assert [m["id"] for m in res["board_messages"]] == [12, 13]
        assert res["board_messages"][0]["materials"][0]["kind"] == "link"

        rows = [r for r in received_log.read_all() if r["kind"] == "board_message"]
        assert [r["message_id"] for r in rows] == [12, 13]
        assert all(r["received_via"] == "check_tool" for r in rows)
    finally:
        await bridge.lifecycle.stop()


async def test_sse_board_message_pulls_and_delivers(tmp_path: Path) -> None:
    now_val = 1_920_000_000_000
    bus = EventBus()
    client = StubMaiGOClient()
    client.context_response = {"live_context": "", "board_messages": _BOARD_RAW_MESSAGES}
    received_log = ReceivedItemLog(tmp_path / "received.jsonl")
    bridge = MaiGOBridge(
        event_bus=bus,
        client=client,
        branch_id="amaidesu",
        sse_enabled=True,
        received_log=received_log,
        clock_ms=lambda: now_val,
    )
    delivered = asyncio.Event()
    got: List[Any] = []

    async def _handler(entries: List[Any]) -> bool:
        got.extend(entries)
        delivered.set()
        return True

    bridge.lifecycle.bind_board_message_handler(_handler)
    client.notification_frames = [
        ("board_message", {"message_id": 12, "source_branch": "maibot", "targets": ["amaidesu"], "ts_ms": 1})
    ]
    try:
        assert await bridge.lifecycle.ensure_checked_out(LiveStartedPayload(live_session_id=64, kind=SESSION_KIND_LIVE))
        await asyncio.wait_for(delivered.wait(), timeout=2.0)
        assert [e.id for e in got] == [12, 13]

        rows = [r for r in received_log.read_all() if r["kind"] == "board_message"]
        assert rows and all(r["received_via"] == "live" for r in rows)
    finally:
        await bridge.lifecycle.stop()


async def test_post_board_message_payload_and_rejections(tmp_path: Path) -> None:
    from src.modules.maigo_sync import MaiGOToolProvider

    now_val = 1_930_000_000_000
    bus = EventBus()
    client = StubMaiGOClient()
    received_log = ReceivedItemLog(tmp_path / "received.jsonl")
    bridge = MaiGOBridge(
        event_bus=bus,
        client=client,
        branch_id="amaidesu",
        sse_enabled=False,
        received_log=received_log,
        clock_ms=lambda: now_val,
    )
    current_lead: List[Optional[str]] = [None]
    provider = MaiGOToolProvider(bridge.agent_view, lead_agent_provider=lambda: current_lead[0])
    try:
        # 未签出时门面与工具都拒收
        res = await bridge.agent_view.post_board_message(content="hi", targets=["maibot"])
        assert res["ok"] is False
        no_session = await provider.invoke(
            ToolInvocation(tool_name="post_board_message", arguments={"content": "hi", "to": ["maibot"]})
        )
        assert no_session.success is False

        assert await bridge.lifecycle.ensure_checked_out(LiveStartedPayload(live_session_id=65, kind=SESSION_KIND_LIVE))

        # 名册未拉到时工具 spec 不带 enum，description 提示常见端标识
        spec = next(s for s in provider.list_tools() if s.name == "post_board_message")
        assert spec.parameters_schema["properties"]["to"]["items"] == {"type": "string"}
        assert "enum" not in spec.parameters_schema["properties"]["to"]

        # 成功路径：payload 形状与去自己/去重/去空
        res = await bridge.agent_view.post_board_message(
            content="今天挖到钻石了",
            targets=["AMAIDESU", "maibot", "", "maibot"],
            link_url="https://example.com/v",
            link_title="钻石点位",
        )
        assert res["ok"] is True and res["message_id"] == 12
        payload = client.posted_board_messages[-1]
        assert payload["idempotency_key"] and payload["branch_id"] == "amaidesu"
        assert payload["occurred_at_ms"] == now_val
        assert payload["kind"] == "speech" and payload["actor_role"] == "self" and payload["visibility"] == "public"
        assert payload["to"] == ["maibot"]
        assert payload["materials"] == [{"kind": "link", "url": "https://example.com/v", "title": "钻石点位"}]

        # 无效照片编号 → 如实拒回，不发留言
        fail_photo = await bridge.agent_view.post_board_message(
            content="看这个", targets=["maibot"], photo_id="photo-nope"
        )
        assert fail_photo["ok"] is False and "photo-nope" in fail_photo["error"]
        assert len(client.posted_board_messages) == 1

        # 服务端异常 → 如实拒回
        client.fail_board_error = RuntimeError("MaiGO 离线")
        fail_net = await bridge.agent_view.post_board_message(content="看这个", targets=["maibot"])
        assert fail_net["ok"] is False and "MaiGO 离线" in fail_net["error"]
        client.fail_board_error = None

        # 全是自提及/空串 → 拒收
        fail_self = await bridge.agent_view.post_board_message(content="hi", targets=["amaidesu", "  "])
        assert fail_self["ok"] is False

        # 工具路径：拉到名册后 enum 出现、未知端拒回、自提及拒回
        client.branches_response = {
            "known_branches": [
                {"branch_id": "amaidesu", "label": "直播端"},
                {"branch_id": "maibot", "label": "副屏记忆端"},
                {"branch_id": "bilibili_ops", "label": "B站运营"},
            ]
        }
        await bridge.agent_view.refresh_branch_roster()
        assert bridge.agent_view.board_roster() == [("maibot", "副屏记忆端"), ("bilibili_ops", "B站运营")]

        spec2 = next(s for s in provider.list_tools() if s.name == "post_board_message")
        to_schema = spec2.parameters_schema["properties"]["to"]
        assert to_schema["items"]["enum"] == ["maibot", "bilibili_ops"]
        assert "maibot（副屏记忆端）" in to_schema["description"]

        unknown = await provider.invoke(
            ToolInvocation(tool_name="post_board_message", arguments={"content": "hi", "to": ["qq_ops"]})
        )
        assert unknown.success is False and "qq_ops" in unknown.error_message
        assert "maibot、bilibili_ops" in unknown.error_message

        self_mention = await provider.invoke(
            ToolInvocation(tool_name="post_board_message", arguments={"content": "hi", "to": ["amaidesu"]})
        )
        assert self_mention.success is False and "不能提及自己" in self_mention.error_message

        empty_to = await provider.invoke(
            ToolInvocation(tool_name="post_board_message", arguments={"content": "hi", "to": []})
        )
        assert empty_to.success is False

        bad_photo_tool = await provider.invoke(
            ToolInvocation(
                tool_name="post_board_message",
                arguments={"content": "下播后想试试那个粘土教程", "to": ["maibot"], "photo_id": "photo-nope"},
            )
        )
        assert bad_photo_tool.success is False and "photo-nope" in bad_photo_tool.error_message
    finally:
        await bridge.lifecycle.stop()


async def test_board_roster_refresh_filters_self_and_tolerates_failure() -> None:
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = MaiGOBridge(event_bus=bus, client=client, branch_id="amaidesu", sse_enabled=False)
    try:
        assert bridge.agent_view.board_roster() == []

        client.branches_response = {
            "known_branches": [
                {"branch_id": "amaidesu", "label": "直播端"},
                {"branch_id": "maibot", "label": "副屏记忆端"},
                {"branch_id": "", "label": "无名端"},
                "junk",
            ]
        }
        await bridge.agent_view.refresh_branch_roster()
        assert bridge.agent_view.board_roster() == [("maibot", "副屏记忆端")]

        client.fail_list_branches_error = RuntimeError("MaiGO 离线")
        await bridge.agent_view.refresh_branch_roster()
        assert bridge.agent_view.board_roster() == [("maibot", "副屏记忆端")]  # 失败保留上次名册
    finally:
        await bridge.lifecycle.stop()


def test_received_board_messages_log_records_three_vias(tmp_path: Path) -> None:
    from src.modules.maigo_sync.board import parse_board_messages

    messages = [asdict(entry) for entry in parse_board_messages(_BOARD_RAW_MESSAGES)]
    log = ReceivedItemLog(tmp_path / "received.jsonl")
    log.append_board_messages(live_session_id=1, messages=messages, received_via="checkout", received_at_ms=100)
    log.append_board_messages(live_session_id=1, messages=messages[:1], received_via="live", received_at_ms=200)
    log.append_board_messages(live_session_id=1, messages=messages[:1], received_via="check_tool", received_at_ms=300)

    records = log.read_all()
    assert len(records) == 4
    assert [r["received_via"] for r in records] == ["checkout", "checkout", "live", "check_tool"]
    assert records[0]["message_id"] == 12 and records[0]["source_branch"] == "maibot"
    assert records[0]["reaction"] == "想顺带聊聊翻车经历"
    assert records[0]["materials"][1]["material_id"] == 3
    assert records[-1]["received_at_ms"] == 300


async def test_embodied_load_tracking_through_utterance_and_game_task_events() -> None:
    """验证发声生命周期、游戏操作委派任务与 45 秒陈旧清理精确驱动心跳身体负荷字段。"""
    now_val = 1_940_000_000_000
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = MaiGOBridge(
        event_bus=bus,
        client=client,
        heartbeat_interval_ms=60_000,
        sse_enabled=False,
        retry_delays_ms=(),
        clock_ms=lambda: now_val,
    )
    bridge.lifecycle.setup()
    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=71, kind=SESSION_KIND_LIVE, title="建筑直播", started_at_ms=now_val),
            source="test",
        )
        await bus.wait_until_drained()

        # 发声开始且跨过节流窗口：speaking=True, hands_busy=False, attention_load=medium
        now_val += 6_000
        await bus.emit(
            CoreEvents.TTS_UTTERANCE_STARTED,
            UtteranceStartedPayload(utterance_id="utt-1", speech_text="大家好呀", engine="edge"),
            source="tts",
        )
        await bus.wait_until_drained()
        act1 = client.heartbeats[-1][1]["live_activity"]
        assert act1["speaking"] is True
        assert act1["hands_busy"] is False
        assert act1["attention_load"] == "medium"

        # 工具型后台任务不得误判为占用游戏双手；仅 source="agent" 的游戏任务置 hands_busy=True, attention_load=high
        now_val += 6_000
        await bus.emit(
            CoreEvents.TASK_CHANGED,
            TaskChangedPayload(
                task_id="prov-1", status="running", initiator="streamer", executor="web", source="provider"
            ),
            source="tasks",
        )
        await bus.emit(
            CoreEvents.TASK_CHANGED,
            TaskChangedPayload(
                task_id="game-1", status="running", initiator="streamer", executor="minecraft", source="agent"
            ),
            source="tasks",
        )
        await bus.wait_until_drained()
        act2 = client.heartbeats[-1][1]["live_activity"]
        assert act2["speaking"] is True
        assert act2["hands_busy"] is True
        assert act2["attention_load"] == "high"

        # 正常结束或队列丢弃清空说话态；同刻连续状态跳变先防抖仅发 1 次心跳，跨过节流或下次心跳后两侧均解除
        now_val += 6_000
        count_before_end = len(client.heartbeats)
        await bus.emit(
            CoreEvents.TTS_UTTERANCE_FINISHED,
            UtteranceFinishedPayload(utterance_id="utt-1", engine="edge", duration_ms=2_000),
            source="tts",
        )
        await bus.emit(
            CoreEvents.TASK_CHANGED,
            TaskChangedPayload(
                task_id="game-1", status="succeeded", initiator="streamer", executor="minecraft", source="agent"
            ),
            source="tasks",
        )
        await bus.wait_until_drained()
        assert len(client.heartbeats) == count_before_end + 1
        now_val += 6_000
        assert await bridge.agent_view.flush_heartbeat() is True
        act3 = client.heartbeats[-1][1]["live_activity"]
        assert act3["speaking"] is False
        assert act3["hands_busy"] is False
        assert act3["last_speech_end_ms"] == now_val - 6_000

        # 若新一轮发声异常丢失结束事件，经过 45 秒清理阈值且超过 8 秒余韵窗后自动回归低负荷
        now_val += 10_000
        await bus.emit(
            CoreEvents.TTS_UTTERANCE_STARTED,
            UtteranceStartedPayload(utterance_id="utt-orphan", speech_text="意外中断", engine="edge"),
            source="tts",
        )
        await bus.wait_until_drained()
        assert client.heartbeats[-1][1]["live_activity"]["speaking"] is True

        now_val += 46_000
        assert await bridge.agent_view.flush_heartbeat() is True
        act4 = client.heartbeats[-1][1]["live_activity"]
        assert act4["speaking"] is False
        assert act4["attention_load"] == "low"

        # 队列丢弃同样解除说话态
        now_val += 6_000
        await bus.emit(
            CoreEvents.TTS_UTTERANCE_STARTED,
            UtteranceStartedPayload(utterance_id="utt-drop", speech_text="被插断", engine="edge"),
            source="tts",
        )
        await bus.wait_until_drained()
        now_val += 6_000
        await bus.emit(
            CoreEvents.TTS_UTTERANCE_DROPPED,
            UtteranceDroppedPayload(utterance_id="utt-drop", reason="segment_interrupted"),
            source="tts",
        )
        await bus.wait_until_drained()
        assert client.heartbeats[-1][1]["live_activity"]["speaking"] is False
    finally:
        await bridge.lifecycle.stop()


async def test_heartbeat_hotplugs_group_topics_into_virtual_cards() -> None:
    """验证播中心跳增量带回群聊公共热议话题后，话题匣冷场立即可抽且选用后不重复拉取。"""
    now_val = 1_941_000_000_000
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = MaiGOBridge(
        event_bus=bus,
        client=client,
        heartbeat_interval_ms=60_000,
        sse_enabled=False,
        retry_delays_ms=(),
        clock_ms=lambda: now_val,
    )
    bridge.lifecycle.setup()
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=72, kind=SESSION_KIND_LIVE, title="夜间聊天", started_at_ms=now_val)
        )
        initial_ids = [c.id for c in bridge.agent_view.virtual_cards()]
        assert initial_ids == [-21]

        # 播中 QQ 群聊热议生成一条公共见闻（编号大于开播时最大编号 21）
        client.fresh_topics = [
            {
                "id": 35,
                "title": "群里刚聊的开源端侧模型",
                "summary": "群里大家刚在讨论端侧量化速度表现。",
                "reaction": "",
                "source_branch": "maibot",
                "transition_hint": "",
            }
        ]
        assert await bridge.agent_view.flush_heartbeat() is True
        hb_req = client.heartbeats[-1][1]
        assert hb_req["include_fresh_topics"] is True
        assert hb_req["last_topic_id"] == 21

        cards = {c.id: c for c in bridge.agent_view.virtual_cards()}
        assert -35 in cards
        assert cards[-35].title == "[群里刚在聊] 群里刚聊的开源端侧模型"

        # 选用该虚拟卡后，再次心跳推进游标且不重复插卡
        bridge.agent_view.mark_card_used(-35)
        assert await bridge.agent_view.flush_heartbeat() is True
        hb_req2 = client.heartbeats[-1][1]
        assert hb_req2["consumed_seed_ids"] == [35]
        assert hb_req2["last_topic_id"] == 35
        assert -35 not in [c.id for c in bridge.agent_view.virtual_cards()]
    finally:
        await bridge.lifecycle.stop()


async def test_game_progress_skips_failure_milestone_and_undelivered_escalation_reports() -> None:
    """失败转发的 milestone 与 undelivered/escalation 报告不写入副屏动态高亮也不触发即时心跳。"""
    now_val = 1_942_000_000_000
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = MaiGOBridge(
        event_bus=bus,
        client=client,
        heartbeat_interval_ms=60_000,
        sse_enabled=False,
        retry_delays_ms=(),
        clock_ms=lambda: now_val,
    )
    bridge.lifecycle.setup()
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=91, kind=SESSION_KIND_LIVE, title="夜间探险", started_at_ms=now_val)
        )
        hb_before = len(client.heartbeats)

        # 失败转发的 milestone 与非交付终态 report 一律跳过
        await bus.emit(
            CoreEvents.GAME_MILESTONE,
            GamePayload(game="minecraft", event_type="milestone", message="采集橡木原木未完成", is_failure=True),
            source="minecraft",
        )
        await bus.emit(
            CoreEvents.GAME_REPORT,
            GamePayload(
                game="minecraft",
                event_type="report",
                report_kind="undelivered",
                message="停手了但包里没见到铜锭",
            ),
            source="minecraft",
        )
        await bus.emit(
            CoreEvents.GAME_REPORT,
            GamePayload(
                game="minecraft",
                event_type="report",
                report_kind="escalation",
                message="背包已满需要主播决定扔哪格",
            ),
            source="minecraft",
        )
        await bus.wait_until_drained()
        assert len(client.heartbeats) == hb_before

        assert await bridge.agent_view.flush_heartbeat() is True
        act = client.heartbeats[-1][1]["live_activity"]
        assert act["recent_highlights"] == []
        assert act["current_activity"] == ""

        # 正常的正面 milestone 与 delivery report 仍照常写入并推进 current_activity
        now_val += 10_000
        await bus.emit(
            CoreEvents.GAME_MILESTONE,
            GamePayload(game="minecraft", event_type="milestone", message="挖到 3 颗钻石"),
            source="minecraft",
        )
        await bus.wait_until_drained()
        now_val += 10_000
        await bus.emit(
            CoreEvents.GAME_REPORT,
            GamePayload(
                game="minecraft",
                event_type="report",
                report_kind="delivery",
                message="铁矿已经放进熔炉箱",
            ),
            source="minecraft",
        )
        await bus.wait_until_drained()
        act_ok = client.heartbeats[-1][1]["live_activity"]
        assert act_ok["recent_highlights"] == ["挖到 3 颗钻石", "铁矿已经放进熔炉箱"]
        assert act_ok["current_activity"] == "铁矿已经放进熔炉箱"
    finally:
        await bridge.lifecycle.stop()


async def test_session_receipts_record_post_update_board_and_reset_on_new_checkout() -> None:
    """post_to_group/update_live_signal/post_board_message 成功后写入本场回执，下次签出清空。"""
    now_val = 1_943_000_000_000
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = MaiGOBridge(
        event_bus=bus,
        client=client,
        heartbeat_interval_ms=60_000,
        sse_enabled=False,
        retry_delays_ms=(),
        clock_ms=lambda: now_val,
    )
    bridge.lifecycle.setup()
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=92, kind=SESSION_KIND_LIVE, title="建筑直播", started_at_ms=now_val)
        )
        long_post = "今天准备把仓库东侧墙体全部翻修一遍，" + "测试补充文本" * 16 + "并且顺便留个尾巴关键字"
        res_post = await bridge.agent_view.post_to_group(content=long_post)
        assert res_post["ok"] is True

        res_note = await bridge.agent_view.update_live_signal(12, status="done", result="合金锭已放进工坊箱")
        assert res_note["ok"] is True

        res_board = await bridge.agent_view.post_board_message(content="今晚把东门墙修好了", targets=["maibot"])
        assert res_board["ok"] is True

        receipts = bridge.agent_view.session_receipts()
        joined = "\n".join(receipts)
        assert "并且顺便留个尾巴关键字" in joined
        assert "便条 #12 已更新为 done" in joined
        assert "合金锭已放进工坊箱" in joined
        assert "已贴到留言板并提及 maibot：今晚把东门墙修好了" in joined

        # 结束本场并开始新场签出时，上一场的回执清空不串场
        await bridge.lifecycle.stop()
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(
                live_session_id=93, kind=SESSION_KIND_LIVE, title="下一场", started_at_ms=now_val + 60_000
            )
        )
        assert bridge.agent_view.session_receipts() == []
    finally:
        await bridge.lifecycle.stop()


async def test_read_backfill_state_cache_hit_and_invalidation(tmp_path: Path, monkeypatch: Any) -> None:
    """断点读缓存：同 (mtime_ns, size) 键命中不重读；落盘推进后失效读到新集合；返回深拷贝。"""
    from src.modules.maigo_sync.backfill import read_backfill_state

    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps({"state_version": 2, "completed_sessions": [1], "updated_at_ms": 0}),
        encoding="utf-8",
    )

    calls = {"n": 0}
    original_read_text = Path.read_text

    def counting_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == state_path:
            calls["n"] += 1
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting_read_text)

    first = read_backfill_state(state_path)
    reads_after_first = calls["n"]
    # 未命中路径同样返回拷贝：首个调用方就地改集合不污染缓存
    first["completed_sessions"].add(888)
    assert read_backfill_state(state_path)["completed_sessions"] == {1}

    second = read_backfill_state(state_path)
    assert calls["n"] == reads_after_first  # 同键命中，不再读文件
    assert second["completed_sessions"] == {1}

    # 返回深拷贝：调用方就地改集合不污染缓存
    second["completed_sessions"].add(999)
    assert read_backfill_state(state_path)["completed_sessions"] == {1}

    # 断点推进（重写文件，size 变化）后缓存失效
    state_path.write_text(
        json.dumps({"state_version": 2, "completed_sessions": [1, 2], "updated_at_ms": 7}),
        encoding="utf-8",
    )
    refreshed = read_backfill_state(state_path)
    assert calls["n"] > reads_after_first
    assert refreshed["completed_sessions"] == {1, 2}
