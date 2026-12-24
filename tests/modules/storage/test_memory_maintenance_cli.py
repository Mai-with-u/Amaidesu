"""记忆库运维工具与 CommitmentRepo.reopen_commitment 的合成库测试。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List

import pytest

from scripts.memory_maintenance_cli import MaintenanceError, apply_maintenance_plan, main
from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.models.social_facts import NewSocialFact


async def test_reopen_commitment_restores_open_and_clears_close_fields(tmp_path: Path) -> None:
    """reopen_commitment 可将 closed / void 承诺恢复为 open 并清空结案字段；已是 open 时幂等返回 False。"""
    db = SQLiteDatabase(tmp_path / "reopen.db")
    await db.initialize()
    try:
        sid = await db.sessions.insert_live_session(started_at_ms=1_000, kind="live")
        cid = await db.commitments.insert_commitment(
            what="下场接着试矿车",
            quote="下次我坐矿车过来",
            game="minecraft",
            created_session_id=sid,
            now_ms_value=1_500,
        )
        assert cid is not None
        close_chat_id = await db.chat.insert_live_chat(
            live_session_id=sid, timestamp_ms=2_000, sender_role="assistant", content="先跳过", message_type="speech"
        )
        assert await db.commitments.close_commitment(
            commitment_id=cid,
            close_chat_id=close_chat_id,
            close_quote="先跳过",
            close_source="settle",
            updated_at_ms=2_500,
        )
        closed_row = await db.commitments.get_commitment(commitment_id=cid)
        assert closed_row is not None and closed_row.status == "closed"

        assert await db.commitments.reopen_commitment(commitment_id=cid, updated_at_ms=3_000) is True
        reopened = await db.commitments.get_commitment(commitment_id=cid)
        assert reopened is not None
        assert reopened.status == "open"
        assert reopened.close_chat_id is None
        assert reopened.close_quote is None
        assert reopened.close_source == ""

        # 重复调用幂等返回 False；从 void 重开同样恢复
        assert await db.commitments.reopen_commitment(commitment_id=cid, updated_at_ms=3_500) is False
        assert await db.commitments.void_commitment(commitment_id=cid, updated_at_ms=4_000) is True
        assert await db.commitments.reopen_commitment(commitment_id=cid, updated_at_ms=4_500) is True
        reopened_after_void = await db.commitments.get_commitment(commitment_id=cid)
        assert reopened_after_void is not None and reopened_after_void.status == "open"
    finally:
        await db.close()


async def test_maintenance_cli_dry_run_apply_index_cleanup_lock_guard_and_idempotency(tmp_path: Path) -> None:
    """合成库验证全 13 类运维动作：dry-run 零写入、human_locked 拒改、派生索引同步清理及二次零改动。"""
    db_path = tmp_path / "maint.db"
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        sid = await db.sessions.insert_live_session(started_at_ms=10_000, kind="live")
        await db.sessions.close_live_session(live_session_id=sid, ended_at_ms=20_000)
        await db.sessions.update_live_session_overview(
            live_session_id=sid, overview="旧的错误概览", updated_at_ms=21_000
        )

        # 两位玩家（其中 P1 已登记、P2 为未关联的另一玩家）与一名已登记观众 V1
        p1 = await db.game_players.meet_player(
            game="minecraft",
            uuid="00000000-0000-0000-0000-000000000001",
            name="PlayerOne",
            live_session_id=sid,
            at_ms=11_000,
        )
        p2 = await db.game_players.meet_player(
            game="minecraft",
            uuid="00000000-0000-0000-0000-000000000002",
            name="PlayerTwo",
            live_session_id=sid,
            at_ms=11_500,
        )
        v1 = await db.viewers.resolve_viewer(
            platform="bilibili",
            external_id="acc-viewer-one",
            id_kind="account",
            user_name="ViewerOne",
            timestamp_ms=11_000,
            name_match_window_ms=0,
        )

        # 档案行（含一条待删 a_del、一条待改 a_upd、一条已人工锁 a_lock）、社交事实与承诺
        c1 = await db.chat.insert_live_chat(
            live_session_id=sid,
            timestamp_ms=12_000,
            sender_role="assistant",
            content="我先去放方块",
            message_type="speech",
        )
        a_del = await db.archive.insert_line(
            live_session_id=sid,
            text="Minecraft：假成功线",
            quote="我先去放方块",
            evidence_chat_id=c1,
            game="minecraft",
        )
        a_upd = await db.archive.insert_line(
            live_session_id=sid,
            text="Minecraft：旧钓鱼数",
            quote="我先去放方块",
            evidence_chat_id=c1,
            game="minecraft",
        )
        a_lock = await db.archive.insert_line(
            live_session_id=sid,
            text="Minecraft：待锁定原行",
            quote="我先去放方块",
            evidence_chat_id=c1,
            game="minecraft",
        )
        assert await db.memory_review.edit_title(line_id=a_lock, text="Minecraft：人工锁定行", at_ms=12_500) is True

        # 社交事实（待删、待改、人工锁各一条）与两条承诺
        f_del, f_upd = await db.social_facts.insert_facts(
            facts=[
                NewSocialFact(
                    game="minecraft",
                    save_id="save-1",
                    kind="open_question",
                    text="过时疑问待删",
                    quote="我先去放方块",
                    created_session_id=sid,
                    updated_session_id=sid,
                ),
                NewSocialFact(
                    game="minecraft",
                    save_id="save-1",
                    kind="works",
                    text="旧工程进度",
                    quote="我去修旧工程",
                    created_session_id=sid,
                    updated_session_id=sid,
                ),
            ],
            now_ms_value=13_000,
        )
        commit_void = await db.commitments.insert_commitment(
            what="陈旧误记承诺", quote="我先去放方块", game="minecraft", created_session_id=sid, now_ms_value=13_100
        )
        commit_reopen = await db.commitments.insert_commitment(
            what="误结案待重开承诺", quote="我先去放方块", game="minecraft", created_session_id=sid, now_ms_value=13_200
        )
        assert commit_void is not None and commit_reopen is not None
        await db.commitments.close_commitment(
            commitment_id=commit_reopen,
            close_chat_id=c1,
            close_quote="我先去放方块",
            close_source="settle",
            updated_at_ms=13_300,
        )

        # 两条玩家互动 & 工作文档
        i_upd = await db.game_players.add_interaction(
            player_id=p2.id,
            live_session_id=sid,
            kind="gift",
            fact={"said": "朝我扔了 1 个旧书"},
            save_id="save-1",
            at_ms=14_000,
        )
        i_del = await db.game_players.add_interaction(
            player_id=p2.id,
            live_session_id=sid,
            kind="helped",
            fact={"what": "误记帮忙", "quote": "我只是路过"},
            save_id="save-1",
            at_ms=14_100,
        )
        await db.game_work_docs.save_work_docs(
            game="minecraft",
            save_id="save-1",
            save_name="测试档",
            notebook="旧笔记说明：有待验证。",
            todos=[
                {"content": "保留的待办", "status": "pending"},
                {"content": "待清的过期待办", "status": "pending"},
            ],
            updated_session_id=sid,
        )
    finally:
        await db.close()

    # 手工植入一组派生检索索引行，验证维护修改/删除会清理对应派生表
    raw_conn = sqlite3.connect(str(db_path))
    with raw_conn:
        raw_conn.execute("INSERT INTO memory_fts_archive(rowid, tokens) VALUES (?, ?)", (a_del, "假成功"))
        raw_conn.execute("INSERT INTO memory_fts_archive(rowid, tokens) VALUES (?, ?)", (a_upd, "旧钓鱼"))
        raw_conn.execute(
            "INSERT INTO memory_vectors_archive(archive_line_id, model, dim, text_hash, vector) VALUES (?, 'm', 1, 'h', ?)",
            (a_upd, b"\x00"),
        )
        raw_conn.execute("INSERT INTO memory_fts_commitment(rowid, tokens) VALUES (?, ?)", (commit_void, "误记"))
        raw_conn.execute("INSERT INTO memory_fts_social_fact(rowid, tokens) VALUES (?, ?)", (f_del, "过时"))
    raw_conn.close()

    # 1) 人工锁保护：未带 allow_locked 尝试改 locked 档案行必须拒绝
    with pytest.raises(MaintenanceError, match="人工锁"):
        apply_maintenance_plan(
            db_path,
            [{"op": "update_archive_line", "line_id": a_lock, "text": "试图覆盖锁行"}],
            clock=lambda: 50_000,
        )

    plan: List[Dict[str, Any]] = [
        {
            "op": "ensure_viewer",
            "platform": "bilibili",
            "open_id": "open-viewer-two",
            "open_app_id": "app-999",
            "user_name": "ViewerTwo",
        },
        {"op": "link_viewer_player", "viewer_id": v1.viewer_id, "game": "minecraft", "player_uuid": p1.uuid},
        {
            "op": "link_viewer_player",
            "platform": "bilibili",
            "open_id": "open-viewer-two",
            "open_app_id": "app-999",
            "game": "minecraft",
            "player_uuid": p2.uuid,
        },
        {"op": "set_player_aliases", "game": "minecraft", "player_uuid": p1.uuid, "aliases": ["一号别称", "ViewerOne"]},
        {"op": "delete_archive_line", "line_id": a_del},
        {"op": "update_archive_line", "line_id": a_upd, "text": "Minecraft：新钓鱼数", "human_locked": 1},
        {"op": "delete_social_fact", "fact_id": f_del},
        {"op": "update_social_fact", "fact_id": f_upd, "text": "已核实的新工程进度", "human_locked": 1},
        {"op": "void_commitment", "commitment_id": commit_void},
        {"op": "reopen_commitment", "commitment_id": commit_reopen},
        {"op": "update_player_interaction", "interaction_id": i_upd, "fact": {"said": "朝我扔了 2 本书"}},
        {"op": "delete_player_interaction", "interaction_id": i_del},
        {"op": "update_session_overview", "live_session_id": sid, "overview": "精炼正确的本场概览。"},
        {
            "op": "patch_work_docs",
            "game": "minecraft",
            "save_id": "save-1",
            "remove_todo_substrings": ["过期待办"],
            "notebook_replacements": [{"old": "有待验证", "new": "已验证通过"}],
        },
    ]

    # 2) dry-run 只读零落盘
    bytes_before = db_path.read_bytes()
    dry = apply_maintenance_plan(db_path, plan, dry_run=True, clock=lambda: 60_000)
    assert dry["dry_run"] is True and dry["applied"] == len(plan) and dry["skipped"] == 0
    assert db_path.read_bytes() == bytes_before

    # 3) 首次正式执行：全部生效、派生索引被清理、CLI 入口返回 0
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps({"operations": plan}, ensure_ascii=False), encoding="utf-8")
    assert main(["--db", str(db_path), "--apply-plan", str(plan_file)]) == 0

    # 4) 二次重跑（包含已变为 human_locked=1 的更新项）：严格返回 applied=0，全部 skipped
    second = apply_maintenance_plan(db_path, plan, clock=lambda: 61_000)
    assert second["applied"] == 0 and second["skipped"] == len(plan)

    # 5) 核查落库结果与人工锁原行完好
    check_conn = sqlite3.connect(str(db_path))
    check_conn.row_factory = sqlite3.Row
    try:
        assert check_conn.execute("SELECT COUNT(*) FROM viewer_player_links").fetchone()[0] == 2
        assert check_conn.execute("SELECT aliases FROM game_players WHERE id=?", (p1.id,)).fetchone()[0] == json.dumps(
            ["一号别称", "ViewerOne"], ensure_ascii=False
        )
        assert check_conn.execute("SELECT 1 FROM archive_lines WHERE id=?", (a_del,)).fetchone() is None
        upd_arch = check_conn.execute("SELECT text, human_locked FROM archive_lines WHERE id=?", (a_upd,)).fetchone()
        assert (upd_arch["text"], upd_arch["human_locked"]) == ("Minecraft：新钓鱼数", 1)
        assert (
            check_conn.execute("SELECT text FROM archive_lines WHERE id=?", (a_lock,)).fetchone()[0]
            == "Minecraft：人工锁定行"
        )
        assert check_conn.execute("SELECT 1 FROM game_social_facts WHERE id=?", (f_del,)).fetchone() is None
        assert check_conn.execute("SELECT status FROM commitments WHERE id=?", (commit_void,)).fetchone()[0] == "void"
        assert check_conn.execute("SELECT status FROM commitments WHERE id=?", (commit_reopen,)).fetchone()[0] == "open"
        assert json.loads(
            check_conn.execute("SELECT fact FROM game_player_interactions WHERE id=?", (i_upd,)).fetchone()[0]
        ) == {"said": "朝我扔了 2 本书"}
        assert check_conn.execute("SELECT 1 FROM game_player_interactions WHERE id=?", (i_del,)).fetchone() is None
        assert (
            check_conn.execute("SELECT overview FROM live_sessions WHERE id=?", (sid,)).fetchone()[0]
            == "精炼正确的本场概览。"
        )
        wd = check_conn.execute("SELECT notebook, todos FROM game_work_docs WHERE save_id='save-1'").fetchone()
        assert "已验证通过" in wd["notebook"] and json.loads(wd["todos"]) == [
            {"content": "保留的待办", "status": "pending"}
        ]
        # 派生索引已清零
        assert (
            check_conn.execute(
                "SELECT COUNT(*) FROM memory_fts_archive WHERE rowid IN (?, ?)", (a_del, a_upd)
            ).fetchone()[0]
            == 0
        )
        assert (
            check_conn.execute(
                "SELECT COUNT(*) FROM memory_vectors_archive WHERE archive_line_id=?", (a_upd,)
            ).fetchone()[0]
            == 0
        )
        assert (
            check_conn.execute("SELECT COUNT(*) FROM memory_fts_commitment WHERE rowid=?", (commit_void,)).fetchone()[0]
            == 0
        )
        assert (
            check_conn.execute("SELECT COUNT(*) FROM memory_fts_social_fact WHERE rowid=?", (f_del,)).fetchone()[0] == 0
        )
    finally:
        check_conn.close()


async def test_insert_social_fact_and_restore_archive_snapshot_line_ops(tmp_path: Path) -> None:
    """insert_social_fact 与 restore_archive_snapshot_line 的人工锁拦截、缺行报错与二次幂等性。"""
    db_path = tmp_path / "ops_extra.db"
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        sid = await db.sessions.insert_live_session(started_at_ms=10_000, kind="live", title="测试")
        chat_id = await db.chat.insert_live_chat(
            live_session_id=sid,
            timestamp_ms=10_100,
            sender_role="assistant",
            content="把桥修好啦",
            message_type="speech",
        )
        line_kept = await db.archive.insert_line(
            live_session_id=sid,
            text="Minecraft：修好西门石桥",
            quote="把桥修好啦",
            evidence_chat_id=chat_id,
            game="minecraft",
        )
        line_restore = await db.archive.insert_line(
            live_session_id=sid,
            text="Minecraft：曾记下东北矿洞坐标",
            quote="把桥修好啦",
            evidence_chat_id=chat_id,
            game="minecraft",
            highlight=True,
        )
        old_fact, locked_fact = await db.social_facts.insert_facts(
            facts=[
                NewSocialFact(
                    game="minecraft",
                    save_id="save-1",
                    save_name="测试档",
                    kind="setting",
                    text="旧家在营地",
                    quote="营地设家",
                    created_session_id=sid,
                    updated_session_id=sid,
                ),
                NewSocialFact(
                    game="minecraft",
                    save_id="save-1",
                    save_name="测试档",
                    kind="setting",
                    text="人工锁定环境",
                    quote="锁定",
                    human_locked=True,
                    created_session_id=sid,
                    updated_session_id=sid,
                ),
            ],
            now_ms_value=10_400,
        )
    finally:
        await db.close()

    seed_conn = sqlite3.connect(str(db_path))
    with seed_conn:
        seed_conn.execute(
            "INSERT INTO archive_snapshots(live_session_id, written_at_ms) VALUES (?, ?)",
            (sid, 10_300),
        )
        seed_conn.execute(
            """
            INSERT INTO archive_snapshot_lines(
                live_session_id, archive_line_id, position, lasting, seen_at_ms, pinned, highlight
            ) VALUES (?, ?, 0, 0, ?, 0, 0)
            """,
            (sid, line_kept, 10_200),
        )
    seed_conn.close()

    # 1) 尝试用 insert_social_fact 取代人工锁定事实时必须报错
    with pytest.raises(MaintenanceError, match="人工锁"):
        apply_maintenance_plan(
            db_path,
            [
                {
                    "op": "insert_social_fact",
                    "game": "minecraft",
                    "save_id": "save-1",
                    "save_name": "测试档",
                    "kind": "setting",
                    "text": "试图顶替锁定环境",
                    "supersedes_id": locked_fact,
                }
            ],
            clock=lambda: 20_000,
        )

    # 2) restore_archive_snapshot_line 缺快照或档案行时明确报错
    with pytest.raises(MaintenanceError, match="archive_snapshots"):
        apply_maintenance_plan(
            db_path,
            [{"op": "restore_archive_snapshot_line", "live_session_id": sid + 99, "archive_line_id": line_restore}],
            clock=lambda: 20_000,
        )

    plan = [
        {
            "op": "insert_social_fact",
            "game": "minecraft",
            "save_id": "save-1",
            "save_name": "测试档",
            "kind": "setting",
            "text": "新家重设在村庄",
            "quote": "已设置家!",
            "supersedes_id": old_fact,
            "created_session_id": sid,
        },
        {
            "op": "restore_archive_snapshot_line",
            "live_session_id": sid,
            "archive_line_id": line_restore,
            "pinned": True,
            "lasting": False,
            "seen_at_ms": 10_500,
        },
    ]

    first = apply_maintenance_plan(db_path, plan, clock=lambda: 21_000)
    assert first["applied"] == 2 and first["skipped"] == 0

    second = apply_maintenance_plan(db_path, plan, clock=lambda: 22_000)
    assert second["applied"] == 0 and second["skipped"] == 2

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        old_row = conn.execute("SELECT status, superseded_by FROM game_social_facts WHERE id=?", (old_fact,)).fetchone()
        new_row = conn.execute(
            "SELECT id, text, quote, status FROM game_social_facts WHERE text='新家重设在村庄'"
        ).fetchone()
        assert old_row["status"] == "superseded" and old_row["superseded_by"] == new_row["id"]
        assert new_row["status"] == "active" and new_row["quote"] == "已设置家!"
        snap_row = conn.execute(
            "SELECT position, pinned, lasting, highlight, seen_at_ms FROM archive_snapshot_lines WHERE live_session_id=? AND archive_line_id=?",
            (sid, line_restore),
        ).fetchone()
        assert (
            snap_row["position"],
            snap_row["pinned"],
            snap_row["lasting"],
            snap_row["highlight"],
            snap_row["seen_at_ms"],
        ) == (
            -1,
            1,
            0,
            1,
            10_500,
        )
    finally:
        conn.close()


async def test_restore_social_fact_checks_original_and_keeps_both_facts(store: SQLiteDatabase) -> None:
    """同一地点的两条独立事实可以共存，恢复时不得改掉后来登记的那一条。"""
    first = await store.sessions.insert_live_session(started_at_ms=1_000, kind="live")
    second = await store.sessions.insert_live_session(started_at_ms=2_000, kind="live")
    old_text = "广场有两座桥"
    (old_id,) = await store.social_facts.insert_facts(
        now_ms_value=1_200,
        facts=[
            NewSocialFact(
                game="minecraft",
                kind="works",
                text=old_text,
                quote=old_text,
                created_session_id=first,
                updated_session_id=first,
            )
        ],
    )
    (new_id,) = await store.social_facts.insert_facts(
        now_ms_value=2_200,
        facts=[
            NewSocialFact(
                game="minecraft",
                kind="works",
                text="广场东桥装了灯",
                quote="东桥装了灯",
                created_session_id=second,
                updated_session_id=second,
                supersedes_id=old_id,
            )
        ],
    )
    op = {"op": "restore_social_fact", "fact_id": old_id, "expected_text": old_text, "expected_superseded_by": new_id}
    for mismatch in ({"expected_text": "别的记录"}, {"expected_superseded_by": new_id + 1}):
        with pytest.raises(MaintenanceError):
            apply_maintenance_plan(store.db_path, [{**op, **mismatch}])
    assert apply_maintenance_plan(store.db_path, [op], dry_run=True)["applied"] == 1
    assert apply_maintenance_plan(store.db_path, [op])["applied"] == 1
    assert apply_maintenance_plan(store.db_path, [op])["applied"] == 0
    conn = sqlite3.connect(store.db_path)
    try:
        assert conn.execute(
            "SELECT id, status, superseded_by, updated_session_id, updated_at_ms FROM game_social_facts ORDER BY id"
        ).fetchall() == [(old_id, "active", None, first, 1_200), (new_id, "active", None, second, 2_200)]
    finally:
        conn.close()


async def test_allow_locked_bypass_removed_and_locked_rows_untouched(tmp_path: Path) -> None:
    """人工锁底线：删除 allow_locked 旁路后，任何操作带 allow_locked=true 也必须拒绝且锁定行原样保留。"""
    db_path = tmp_path / "locked.db"
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        sid = await db.sessions.insert_live_session(started_at_ms=10_000, kind="live")
        chat_id = await db.chat.insert_live_chat(
            live_session_id=sid, timestamp_ms=10_100, sender_role="assistant", content="原话", message_type="speech"
        )
        locked_line = await db.archive.insert_line(
            live_session_id=sid, text="锁定档案行", quote="原话", evidence_chat_id=chat_id, game="minecraft"
        )
        assert await db.memory_review.edit_title(line_id=locked_line, text="人工改过的档案行", at_ms=10_200) is True
        locked_fact = (
            await db.social_facts.insert_facts(
                facts=[
                    NewSocialFact(
                        game="minecraft",
                        save_id="save-1",
                        kind="setting",
                        text="锁定事实",
                        quote="锁定",
                        human_locked=True,
                        created_session_id=sid,
                        updated_session_id=sid,
                    )
                ],
                now_ms_value=10_300,
            )
        )[0]
    finally:
        await db.close()

    base = {"allow_locked": True}
    plans = [
        [{"op": "delete_archive_line", "line_id": locked_line, **base}],
        [{"op": "update_archive_line", "line_id": locked_line, "text": "试图覆盖", **base}],
        [{"op": "delete_social_fact", "fact_id": locked_fact, **base}],
        [{"op": "update_social_fact", "fact_id": locked_fact, "text": "试图改写", **base}],
        [
            {
                "op": "insert_social_fact",
                "game": "minecraft",
                "save_id": "save-1",
                "kind": "setting",
                "text": "试图取代锁定事实",
                "quote": "取代",
                "supersedes_id": locked_fact,
                **base,
            }
        ],
    ]
    for plan in plans:
        with pytest.raises(MaintenanceError, match="人工锁"):
            apply_maintenance_plan(db_path, plan, clock=lambda: 50_000)

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        assert (
            conn.execute("SELECT text FROM archive_lines WHERE id=?", (locked_line,)).fetchone()[0]
            == "人工改过的档案行"
        )
        assert conn.execute("SELECT status FROM game_social_facts WHERE id=?", (locked_fact,)).fetchone()[0] == "active"
    finally:
        conn.close()


async def test_commitment_void_reopen_index_state_matches_repo_path(tmp_path: Path) -> None:
    """作废/重开承诺经 CLI 与经仓储产出同一库状态：void 清派生索引，reopen 不清（closed 行索引仍有效）。"""
    db_path = tmp_path / "commit_index.db"
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        sid = await db.sessions.insert_live_session(started_at_ms=10_000, kind="live")
        chat_id = await db.chat.insert_live_chat(
            live_session_id=sid, timestamp_ms=10_100, sender_role="assistant", content="原话", message_type="speech"
        )
        cid_cli = await db.commitments.insert_commitment(
            what="CLI 误记承诺", quote="原话", game="minecraft", created_session_id=sid, now_ms_value=10_200
        )
        cid_repo = await db.commitments.insert_commitment(
            what="仓储误记承诺", quote="原话", game="minecraft", created_session_id=sid, now_ms_value=10_300
        )
        cid_closed = await db.commitments.insert_commitment(
            what="误结案承诺", quote="原话", game="minecraft", created_session_id=sid, now_ms_value=10_400
        )
        cid_closed_repo = await db.commitments.insert_commitment(
            what="仓储重开承诺", quote="原话", game="minecraft", created_session_id=sid, now_ms_value=10_450
        )
        assert cid_cli is not None and cid_repo is not None and cid_closed is not None and cid_closed_repo is not None
        for cid in (cid_cli, cid_repo, cid_closed, cid_closed_repo):
            assert await db.commitments.close_commitment(
                commitment_id=cid,
                close_chat_id=chat_id,
                close_quote="原话",
                close_source="settle",
                updated_at_ms=10_500,
            )
    finally:
        await db.close()

    # 给每条承诺植入派生索引行，逐条核对其后的状态变化
    seed = sqlite3.connect(str(db_path))
    with seed:
        for cid in (cid_cli, cid_repo, cid_closed, cid_closed_repo):
            seed.execute("INSERT INTO memory_fts_commitment(rowid, tokens) VALUES (?, ?)", (cid, "承诺"))
            seed.execute(
                "INSERT INTO memory_vectors_commitment(commitment_id, model, dim, text_hash, vector)"
                " VALUES (?, 'm', 1, 'h', ?)",
                (cid, b"\x00"),
            )
    seed.close()

    # CLI 路径：void 清掉全文与向量索引；reopen 后保持 open，索引保持已清（由索引任务按缺行补回）
    applied = apply_maintenance_plan(
        db_path,
        [
            {"op": "void_commitment", "commitment_id": cid_cli},
            {"op": "reopen_commitment", "commitment_id": cid_closed},
        ],
        clock=lambda: 20_000,
    )
    assert applied["applied"] == 2

    # 仓储路径：同样的 void 也要清索引、同样的 reopen 也不清索引
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        assert await db.commitments.void_commitment(commitment_id=cid_repo, updated_at_ms=21_000) is True
        assert await db.commitments.reopen_commitment(commitment_id=cid_closed_repo, updated_at_ms=22_000) is True
    finally:
        await db.close()

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        for cid in (cid_cli, cid_repo):
            row = conn.execute("SELECT status FROM commitments WHERE id=?", (cid,)).fetchone()
            assert row["status"] == "void"
            assert conn.execute("SELECT COUNT(*) FROM memory_fts_commitment WHERE rowid=?", (cid,)).fetchone()[0] == 0
            assert (
                conn.execute("SELECT COUNT(*) FROM memory_vectors_commitment WHERE commitment_id=?", (cid,)).fetchone()[
                    0
                ]
                == 0
            )
        # 重开：closed 行的索引本来就有效，重开前后都保留（CLI 与仓储路径一致地不清）
        # 重开：closed 行的索引本来就有效，重开前后都保留（CLI 与仓储路径一致地不清）
        for cid in (cid_closed, cid_closed_repo):
            row = conn.execute("SELECT status FROM commitments WHERE id=?", (cid,)).fetchone()
            assert row["status"] == "open"
            assert conn.execute("SELECT COUNT(*) FROM memory_fts_commitment WHERE rowid=?", (cid,)).fetchone()[0] == 1
            assert (
                conn.execute("SELECT COUNT(*) FROM memory_vectors_commitment WHERE commitment_id=?", (cid,)).fetchone()[
                    0
                ]
                == 1
            )
    finally:
        conn.close()
