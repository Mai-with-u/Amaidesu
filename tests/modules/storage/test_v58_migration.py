"""v58 迁移：LLM 请求历史 profile_name 值 replyer → replier（键拼法正名，历史遗留值域不动）"""

from __future__ import annotations

import sqlite3

from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.migrations.v58_replier_profile_name_value import migrate as v58_migrate
from src.modules.storage.schema import SCHEMA_VERSION


def _make_old_tables(conn: sqlite3.Connection) -> None:
    """手工造 v57 形状的两表极简子集（只含迁移涉及的列）。"""
    conn.execute(
        "CREATE TABLE llm_usage (id INTEGER PRIMARY KEY AUTOINCREMENT, profile_name TEXT,"
        " model_name TEXT NOT NULL DEFAULT '', request_type TEXT NOT NULL DEFAULT '')"
    )
    conn.execute("CREATE TABLE llm_requests (request_id TEXT PRIMARY KEY, profile_name TEXT NOT NULL DEFAULT '')")


def _seed_rows(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO llm_usage (profile_name) VALUES ('replyer'), ('replier'), ('planner'), ('llm')")
    conn.executemany(
        "INSERT INTO llm_requests (request_id, profile_name) VALUES (?, ?)",
        (("r1", "replyer"), ("r2", "planner"), ("r3", "llm_fast"), ("r4", "")),
    )


def _profile_values(conn: sqlite3.Connection, table: str) -> list[str]:
    return [
        str(row[0])
        for row in conn.execute(
            f"SELECT profile_name FROM {table} ORDER BY rowid"
            if table == "llm_usage"
            else f"SELECT profile_name FROM {table} ORDER BY request_id"
        ).fetchall()
    ]  # noqa: E501


def test_v58_rewrites_only_replyer_rows_and_is_idempotent() -> None:
    conn = sqlite3.connect(":memory:")
    _make_old_tables(conn)
    _seed_rows(conn)
    for _ in range(2):  # 循环执行断言幂等：第二遍零行变更
        v58_migrate(conn)
    assert _profile_values(conn, "llm_usage") == ["replier", "replier", "planner", "llm"]
    assert _profile_values(conn, "llm_requests") == ["replier", "planner", "llm_fast", ""]


def test_v58_skips_missing_tables() -> None:
    conn = sqlite3.connect(":memory:")
    v58_migrate(conn)  # 极简测试夹具缺表：直接跳过不报错


def test_schema_version_is_current() -> None:
    # 版本锁定随 SCHEMA_VERSION 推进更新（v61 落观众头像链接列、v62 落玩家身份注记列，由 60 依次提到 62）
    assert SCHEMA_VERSION == 62


async def test_full_chain_rewrites_existing_rows(store: SQLiteDatabase) -> None:
    """整链级：对已初始化（v58）的库手工塞入旧值行后再跑迁移回调，行值被改写。"""

    def _seed_and_migrate() -> str:
        with store.manager.transaction() as conn:
            conn.execute(
                "INSERT INTO llm_requests (request_id, timestamp_ms, profile_name) VALUES ('old-1', 1, 'replyer')"
            )
            v58_migrate(conn)
            return str(conn.execute("SELECT profile_name FROM llm_requests WHERE request_id = 'old-1'").fetchone()[0])

    assert await store._run_in_executor(_seed_and_migrate) == "replier"


async def test_fresh_db_records_version_58(store: SQLiteDatabase) -> None:
    """新库经 initialize 后版本记录推进到 SCHEMA_VERSION（严格 +1 链由守护测试另断）。"""

    def _check() -> set[int]:
        with store.manager.transaction() as conn:
            return {int(row[0]) for row in conn.execute("SELECT version FROM schema_migrations").fetchall()}

    versions = await store._run_in_executor(_check)
    assert 58 in versions and max(versions) == SCHEMA_VERSION
