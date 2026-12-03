"""v53 → v54 存储迁移与 MemoryCorrectionRepo.insert_record（跨端约定结案留痕）单元测试。

严格只用 tmp_path / :memory:，绝不触碰真实库 data/amaidesu.db。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.migrations.v54_cross_promise_correction_trace import migrate as v54_migrate
from src.modules.storage.schema import SCHEMA_VERSION

# v53 形态的 memory_corrections 建表语句（target_kind CHECK 尚未包含 'cross_promise'，无 target_number 列）
_V53_MEMORY_CORRECTIONS_SQL = """
CREATE TABLE memory_corrections (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    live_session_id        INTEGER NOT NULL REFERENCES live_sessions(id) ON DELETE CASCADE,
    target_kind            TEXT NOT NULL CHECK (target_kind IN ('archive', 'commitment', 'general')),
    archive_line_id        INTEGER REFERENCES archive_lines(id) ON DELETE CASCADE,
    commitment_id          INTEGER REFERENCES commitments(id) ON DELETE CASCADE,
    verdict                TEXT NOT NULL CHECK (verdict IN ('done', 'invalid', 'wrong', 'progress', 'note')),
    summary                TEXT NOT NULL,
    evidence_kind          TEXT NOT NULL CHECK (evidence_kind IN ('game_receipt', 'player_chat', 'operator', 'self_seen')),
    evidence_quote         TEXT NOT NULL DEFAULT '',
    evidence_game_chat_id  INTEGER REFERENCES game_chat(id) ON DELETE CASCADE,
    source                 TEXT NOT NULL CHECK (source IN ('streamer', 'operator')),
    prev_commitment_status TEXT NOT NULL DEFAULT '',
    created_at_ms          INTEGER NOT NULL,
    reverted_at_ms         INTEGER,
    settled_disposition    TEXT NOT NULL DEFAULT ''
)
""".strip()

_V53_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_memory_corrections_session ON memory_corrections(live_session_id, created_at_ms)"
)


def _seed_minimal_parents(conn: sqlite3.Connection) -> None:
    """在内存库构造 memory_corrections 依赖的四张父表并写入最小父行。"""
    conn.executescript(
        """
        PRAGMA foreign_keys = ON;
        CREATE TABLE live_sessions (id INTEGER PRIMARY KEY);
        CREATE TABLE archive_lines (id INTEGER PRIMARY KEY);
        CREATE TABLE commitments (id INTEGER PRIMARY KEY);
        CREATE TABLE game_chat (id INTEGER PRIMARY KEY);
        INSERT INTO live_sessions(id) VALUES (1);
        INSERT INTO archive_lines(id) VALUES (10);
        INSERT INTO commitments(id) VALUES (20);
        INSERT INTO game_chat(id) VALUES (30);
        """
    )


def test_v54_migration_callback_rebuilds_check_adds_target_number_and_is_idempotent() -> None:
    """回调级验证：重建表放宽 target_kind CHECK 允许 'cross_promise' 并新增 target_number 列，存量行完整保留，二次执行严格幂等。"""
    conn = sqlite3.connect(":memory:")
    try:
        _seed_minimal_parents(conn)
        conn.execute(_V53_MEMORY_CORRECTIONS_SQL)
        conn.execute(_V53_INDEX_SQL)

        # 播种存量行（含外键引用）
        conn.execute(
            "INSERT INTO memory_corrections("
            " id, live_session_id, target_kind, archive_line_id, commitment_id, verdict, summary,"
            " evidence_kind, evidence_quote, source, created_at_ms, settled_disposition"
            ") VALUES"
            " (5, 1, 'archive', 10, NULL, 'invalid', '旧档案不成立', 'operator', '已换档', 'streamer', 1000, 'applied'),"
            " (9, 1, 'commitment', NULL, 20, 'done', '旧承诺已完成', 'player_chat', '收到了', 'streamer', 2000, '')"
        )

        # 迁移前插入 'cross_promise' 必须被旧 CHECK 拦下
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO memory_corrections("
                " live_session_id, target_kind, verdict, summary, evidence_kind, source, created_at_ms"
                ") VALUES (1, 'cross_promise', 'done', '跨端约定已兑现', 'game_receipt', 'streamer', 3000)"
            )

        # 连续执行两次：第一次重建表，第二次因 DDL 已含 'cross_promise' 直接跳过
        v54_migrate(conn)
        ddl_after_first = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='memory_corrections'"
        ).fetchone()[0]
        v54_migrate(conn)
        ddl_after_second = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='memory_corrections'"
        ).fetchone()[0]
        assert "'cross_promise'" in ddl_after_first
        assert "target_number" in ddl_after_first
        assert ddl_after_second == ddl_after_first

        # 存量行完整保留（含原 id、全部旧字段；新增 target_number 为 NULL）
        rows = conn.execute(
            "SELECT id, target_kind, target_number, archive_line_id, commitment_id, verdict, summary,"
            " prev_commitment_status, settled_disposition FROM memory_corrections ORDER BY id"
        ).fetchall()
        assert rows == [
            (5, "archive", None, 10, None, "invalid", "旧档案不成立", "", "applied"),
            (9, "commitment", None, None, 20, "done", "旧承诺已完成", "", ""),
        ]

        # 索引与四条 ON DELETE CASCADE 外键全部保留
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(memory_corrections)")}
        assert "idx_memory_corrections_session" in indexes
        fk_targets = {(row[2], row[3], row[6]) for row in conn.execute("PRAGMA foreign_key_list(memory_corrections)")}
        assert fk_targets == {
            ("live_sessions", "live_session_id", "CASCADE"),
            ("archive_lines", "archive_line_id", "CASCADE"),
            ("commitments", "commitment_id", "CASCADE"),
            ("game_chat", "evidence_game_chat_id", "CASCADE"),
        }

        # 迁移后支持 'cross_promise'，仍拒绝非法 target_kind
        conn.execute(
            "INSERT INTO memory_corrections("
            " live_session_id, target_kind, target_number, verdict, summary, evidence_kind, source, created_at_ms"
            ") VALUES (1, 'cross_promise', 82, 'done', '跨端约定已兑现', 'game_receipt', 'streamer', 3000)"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO memory_corrections("
                " live_session_id, target_kind, verdict, summary, evidence_kind, source, created_at_ms"
                ") VALUES (1, 'bogus', 'done', '非法值', 'game_receipt', 'streamer', 3100)"
            )
    finally:
        conn.close()


async def test_v53_db_upgrades_to_v54_and_insert_record_leaves_local_rows_untouched(db_path: Path) -> None:
    """整链级验证：v53 旧库自动升至 v54；insert_record 只插入记录行，不改动本地档案行与承诺。"""
    # 1. 初始化并回退到 v53 形态（旧 CHECK 约束 + 一条存量更正行）
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        session_id = await db.sessions.insert_live_session(started_at_ms=10_000, kind="live")
        comm = await db.commitments.insert_commitment(
            what="补还 PlayerA 三颗钻石",
            quote="下次还你三颗钻石",
            game="sandbox",
            created_session_id=session_id,
            now_ms_value=11_000,
        )
        assert comm is not None

        # 用旧 v53 DDL 替换 memory_corrections 并塞入一条存量运营提醒，版本回退到 53
        await db.execute("DROP TABLE memory_corrections")
        await db.execute(_V53_MEMORY_CORRECTIONS_SQL)
        await db.execute(_V53_INDEX_SQL)
        await db.execute(
            "INSERT INTO memory_corrections("
            " live_session_id, target_kind, verdict, summary, evidence_kind, source, created_at_ms"
            ") VALUES (?, 'general', 'note', '旧运营提醒', 'operator', 'operator', 12000)",
            (session_id,),
        )
        await db.execute("DELETE FROM schema_migrations WHERE version >= 54")
        assert await db.get_schema_version() == 53
    finally:
        await db.close()

    # 2. 重开触发真实 v53 → v54 升级
    upgraded = SQLiteDatabase(db_path)
    await upgraded.initialize()
    try:
        assert SCHEMA_VERSION >= 54
        assert await upgraded.get_schema_version() == SCHEMA_VERSION
        await upgraded.assert_schema_ready()

        # 存量运营提醒保留完好
        existing = await upgraded.memory_corrections.list_active_by_session(live_session_id=session_id)
        assert [(item.target_kind, item.verdict, item.summary) for item in existing] == [
            ("general", "note", "旧运营提醒")
        ]

        # insert_record 写入跨端约定留痕：只记录，编号存 target_number，不挂本地外键
        record = await upgraded.memory_corrections.insert_record(
            live_session_id=session_id,
            target_kind="cross_promise",
            verdict="done",
            summary="铁水桶已经放回公用箱",
            evidence_kind="game_receipt",
            evidence_quote="水桶已放入箱子",
            target_number=82,
            source="streamer",
            created_at_ms=13_000,
        )
        assert record.target_kind == "cross_promise"
        assert record.target_number == 82
        assert record.archive_line_id is None and record.commitment_id is None
        assert record.prev_commitment_status == ""

        # 本地承诺行未被触碰（仍是 open，updated_at_ms 未变）
        comm_row = await upgraded.commitments.get_commitment(commitment_id=comm)
        assert comm_row is not None and comm_row.status == "open"
        assert comm_row.updated_at_ms == 11_000

        # insert_record 是纯记录路径：即使 target_kind='commitment' 也不改承诺状态
        note_only = await upgraded.memory_corrections.insert_record(
            live_session_id=session_id,
            target_kind="commitment",
            commitment_id=comm,
            verdict="done",
            summary="只记录不改行的边界验证",
            evidence_kind="self_seen",
            source="streamer",
            created_at_ms=14_000,
        )
        assert note_only.commitment_id == comm
        comm_row_after = await upgraded.commitments.get_commitment(commitment_id=comm)
        assert comm_row_after is not None and comm_row_after.status == "open"

        # 跨端留痕行按场读取可见（下播整理、统计指标与记忆页共用的读取口）
        rows = await upgraded.memory_corrections.list_by_session(live_session_id=session_id)
        assert [item.target_kind for item in rows] == ["general", "cross_promise", "commitment"]
        cross_row = next(item for item in rows if item.target_kind == "cross_promise")
        assert cross_row.target_number == 82 and cross_row.verdict == "done"
    finally:
        await db.close()
