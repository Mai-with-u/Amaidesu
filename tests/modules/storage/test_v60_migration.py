"""v60 迁移：新增观众交往明细表 ``viewer_visits`` / ``viewer_likes``，``viewers`` 加 ``like_count`` 列"""

from __future__ import annotations

import sqlite3

from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.migrations.v60_viewer_engagement_details import migrate as v60_migrate
from src.modules.storage.schema import SCHEMA_VERSION


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}  # noqa: S608 表名为测试内常量


def test_v60_creates_engagement_tables_and_like_count_column_idempotently() -> None:
    conn = sqlite3.connect(":memory:")
    # 前置：按 v59 形态手工造 viewers 表（无 like_count），验证旧库升级路径
    conn.executescript(
        """
        CREATE TABLE viewers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform TEXT NOT NULL DEFAULT '',
            account_id TEXT,
            open_id TEXT,
            open_app_id TEXT,
            user_name TEXT NOT NULL,
            name_seen_ms INTEGER NOT NULL DEFAULT 0,
            simulated INTEGER NOT NULL DEFAULT 0,
            link_status TEXT NOT NULL DEFAULT 'confirmed',
            link_candidate_id INTEGER,
            message_count INTEGER NOT NULL DEFAULT 0,
            gift_count INTEGER NOT NULL DEFAULT 0,
            replied_count INTEGER NOT NULL DEFAULT 0,
            interaction_count INTEGER NOT NULL DEFAULT 0,
            paid_count INTEGER NOT NULL DEFAULT 0,
            paid_amount INTEGER NOT NULL DEFAULT 0,
            last_active_ms INTEGER NOT NULL,
            sessions_count INTEGER NOT NULL DEFAULT 0,
            last_session_id INTEGER,
            prev_seen_ms INTEGER,
            forget_requested_at_ms INTEGER,
            UNIQUE(platform, account_id),
            UNIQUE(platform, open_app_id, open_id)
        );
        """
    )
    for _ in range(2):  # 循环执行断言幂等：第二遍零变更
        v60_migrate(conn)
    assert _table_columns(conn, "viewer_visits") == {"id", "live_session_id", "timestamp_ms", "viewer_id", "simulated"}
    assert _table_columns(conn, "viewer_likes") == {
        "id",
        "live_session_id",
        "timestamp_ms",
        "viewer_id",
        "like_num",
        "simulated",
    }
    assert "like_count" in _table_columns(conn, "viewers")
    # 旧库里已有的观众行补列后默认 0，存量数据不受影响
    conn.execute("INSERT INTO viewers(platform, user_name, last_active_ms) VALUES ('bilibili', '老观众', 1)")
    row = conn.execute("SELECT like_count, sessions_count FROM viewers").fetchone()
    assert (row[0], row[1]) == (0, 0)


async def test_full_chain_new_db_records_version_60(store: SQLiteDatabase) -> None:
    """整链级：新库经 initialize 后两张明细表与 like_count 列在位、版本记录推进到 SCHEMA_VERSION。"""
    versions = await store.execute("SELECT version FROM schema_migrations ORDER BY version")
    assert [int(r["version"]) for r in versions] == list(range(1, SCHEMA_VERSION + 1))
    visit_cols = await store.execute("PRAGMA table_info(viewer_visits)")
    like_cols = await store.execute("PRAGMA table_info(viewer_likes)")
    viewer_cols = await store.execute("PRAGMA table_info(viewers)")
    assert {str(r["name"]) for r in visit_cols} >= {"live_session_id", "timestamp_ms", "viewer_id", "simulated"}
    assert {str(r["name"]) for r in like_cols} >= {"live_session_id", "timestamp_ms", "viewer_id", "like_num"}
    assert "like_count" in {str(r["name"]) for r in viewer_cols}
