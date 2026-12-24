"""历史社交事实只读审计与可审计结案操作。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from scripts.audit_social_facts import audit_social_facts
from scripts.memory_maintenance_cli import apply_maintenance_plan
from src.modules.storage.database import SQLiteDatabase


async def _seed_polluted_facts(db_path: Path) -> tuple[int, int]:
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        session_id = await db.sessions.insert_live_session(started_at_ms=1_000, kind="live")
    finally:
        await db.close()
    conn = sqlite3.connect(str(db_path))
    with conn:
        cur1 = conn.execute(
            "INSERT INTO game_social_facts(game, save_id, save_name, kind, text, quote, status, human_locked,"
            " created_session_id, updated_session_id, created_at_ms, updated_at_ms)"
            " VALUES ('minecraft', 's104', '场次104', 'open_question', '动力锯产物去哪了', '', 'active', 0, ?, ?, 2000, 2000)",
            (session_id, session_id),
        )
        dirty_id = int(cur1.lastrowid)
        cur2 = conn.execute(
            "INSERT INTO game_social_facts(game, save_id, save_name, kind, text, quote, status, human_locked,"
            " created_session_id, updated_session_id, created_at_ms, updated_at_ms)"
            " VALUES ('minecraft', 's104', '场次104', 'open_question', '铜线有没有轧出来', '', 'active', 0, ?, ?, 2001, 2001)",
            (session_id, session_id),
        )
        resolved_id = int(cur2.lastrowid)
        conn.execute(
            "INSERT INTO game_social_facts(game, save_id, save_name, kind, text, quote, status, human_locked,"
            " created_session_id, updated_session_id, created_at_ms, updated_at_ms)"
            " VALUES ('minecraft', 's104', '场次104', 'works', '铜线已经轧出来两根', '铜线已经轧出来两根了',"
            " 'active', 0, ?, ?, 3000, 3000)",
            (session_id, session_id),
        )
    conn.close()
    return dirty_id, resolved_id


async def test_audit_social_facts_is_read_only_and_suggests_supersede(tmp_path: Path) -> None:
    db_path = tmp_path / "audit.db"
    dirty_id, resolved_id = await _seed_polluted_facts(db_path)
    before = sqlite3.connect(str(db_path))
    before_rows = before.execute("SELECT id, status, superseded_by FROM game_social_facts ORDER BY id").fetchall()
    before.close()

    report = audit_social_facts(db_path)
    assert report["read_only"] is True
    findings = {item["id"]: item for item in report["findings"]}
    assert set(findings) == {dirty_id, resolved_id}
    assert "empty_quote_and_no_evidence" in findings[dirty_id]["issues"]
    assert "resolved_by_newer_fact" in findings[resolved_id]["issues"]
    op = findings[resolved_id]["suggestions"][0]
    assert op["op"] == "supersede_social_fact"
    assert op["superseded_by"] > resolved_id

    after = sqlite3.connect(str(db_path))
    after_rows = after.execute("SELECT id, status, superseded_by FROM game_social_facts ORDER BY id").fetchall()
    after.close()
    assert after_rows == before_rows, "只读审计不得修改数据库"

    # 建议操作先预演不写，再三步确认落库；重复执行幂等跳过
    replacement_id = int(op["superseded_by"])
    plan = [{"op": "supersede_social_fact", "fact_id": resolved_id, "superseded_by": replacement_id}]
    dry = apply_maintenance_plan(db_path, plan, dry_run=True, clock=lambda: 9_000)
    assert dry["applied"] == 1 and dry["details"][0]["status"] == "would_apply"
    applied = apply_maintenance_plan(db_path, plan, clock=lambda: 9_000)
    assert applied["applied"] == 1
    again = apply_maintenance_plan(db_path, plan, clock=lambda: 9_100)
    assert again["skipped"] == 1
    conn = sqlite3.connect(str(db_path))
    row = conn.execute("SELECT status, superseded_by FROM game_social_facts WHERE id=?", (resolved_id,)).fetchone()
    conn.close()
    assert row == ("superseded", replacement_id)
