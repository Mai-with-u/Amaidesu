"""MaiGO 启动历史回填测试：断点续传、异常告警、鉴权中止与断点读缓存。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, List

import pytest

from src.modules.dashboard.schemas.maigo_sync import MaigoBackfillResponse
from src.modules.events.event_bus import EventBus
from src.modules.events.payloads.live import LiveStartedPayload
from src.modules.maigo_sync import MaiGOAuthError
from src.modules.maigo_sync import backfill as maigo_backfill_mod
from src.modules.maigo_sync.backfill import StartupHistoryBackfiller
from src.modules.maigo_sync.checkin_payload import SessionArtifacts
from src.modules.storage.database import SQLiteDatabase
from src.modules.types.session_kind import SESSION_KIND_LIVE, SESSION_KIND_REHEARSAL
from tests.modules.maigo_sync.fakes import StubMaiGOClient
from tests.modules.maigo_sync.helpers import make_bridge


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
    bridge = make_bridge(
        bus,
        client,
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
    bridge = make_bridge(
        bus,
        client,
        pending_log_path=tmp_path / "pending.jsonl",
        backfill_db_path=db_path,
        backfill_state_path=state_path,
        backfill_on_startup=True,
        backfill_batch_interval_ms=0,
        sse_enabled=False,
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
