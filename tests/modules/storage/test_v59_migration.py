"""v59 迁移：新增工具调用记录表 ``tool_calls``（纯建表，无数据搬移）"""

from __future__ import annotations

import sqlite3

from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.migrations.v59_tool_calls import migrate as v59_migrate
from src.modules.storage.schema import SCHEMA_VERSION


def _tool_calls_columns(conn: sqlite3.Connection) -> set[str]:
    return {str(row[1]) for row in conn.execute("PRAGMA table_info(tool_calls)").fetchall()}


def test_v59_creates_table_with_expected_columns_and_is_idempotent() -> None:
    conn = sqlite3.connect(":memory:")
    assert not _tool_calls_columns(conn)  # 前置：表尚不存在
    for _ in range(2):  # 循环执行断言幂等：第二遍零变更
        v59_migrate(conn)
    assert _tool_calls_columns(conn) == {
        "id",
        "live_session_id",
        "tool_name",
        "outcome",
        "caller_source",
        "invoking_agent",
        "round_id",
        "started_ms",
        "ended_ms",
        "duration_ms",
        "error_message",
    }
    # 结局封闭五态由 CHECK 约束把关
    try:
        conn.execute(
            "INSERT INTO tool_calls(live_session_id, tool_name, outcome, started_ms, ended_ms)"
            " VALUES (1, 'x', 'other', 1, 1)"
        )
        raise AssertionError("非法 outcome 未被 CHECK 约束拦下")
    except sqlite3.IntegrityError:
        pass


def test_schema_version_is_59() -> None:
    assert SCHEMA_VERSION == 59


async def test_full_chain_new_db_records_version_59(store: SQLiteDatabase) -> None:
    """整链级：新库经 initialize 后 tool_calls 表在位、版本记录推进到 SCHEMA_VERSION。"""
    versions = await store.execute("SELECT version FROM schema_migrations ORDER BY version")
    assert [int(r["version"]) for r in versions] == list(range(1, SCHEMA_VERSION + 1))
    columns = await store.execute("PRAGMA table_info(tool_calls)")
    assert {str(r["name"]) for r in columns} >= {"live_session_id", "tool_name", "outcome", "duration_ms"}
