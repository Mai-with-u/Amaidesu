"""v61 迁移：``viewers`` 加 ``avatar_url`` 列（观众头像图床 URL）"""

from __future__ import annotations

import sqlite3

from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.migrations.v61_viewer_avatar_url import migrate as v61_migrate
from src.modules.storage.schema import SCHEMA_VERSION


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}  # noqa: S608 表名为测试内常量


def test_v61_adds_avatar_url_column_idempotently() -> None:
    conn = sqlite3.connect(":memory:")
    # 前置：按 v60 形态手工造 viewers 表（无 avatar_url），验证旧库升级路径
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
            like_count INTEGER NOT NULL DEFAULT 0,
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
    conn.execute("INSERT INTO viewers(platform, user_name, last_active_ms) VALUES ('bilibili', '老观众', 1)")
    for _ in range(2):  # 循环执行断言幂等：第二遍零变更
        v61_migrate(conn)
    assert "avatar_url" in _table_columns(conn, "viewers")
    # 旧库里已有的观众行补列后默认空串（展示层回退首字圆徽），存量数据不受影响
    row = conn.execute("SELECT avatar_url FROM viewers").fetchone()
    assert row[0] == ""


async def test_full_chain_new_db_records_version_61(store: SQLiteDatabase) -> None:
    """整链级：新库经 initialize 后 avatar_url 列在位、版本记录推进到 SCHEMA_VERSION。"""
    versions = await store.execute("SELECT version FROM schema_migrations ORDER BY version")
    assert [int(r["version"]) for r in versions] == list(range(1, SCHEMA_VERSION + 1))
    viewer_cols = await store.execute("PRAGMA table_info(viewers)")
    assert "avatar_url" in {str(r["name"]) for r in viewer_cols}
