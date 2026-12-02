"""v52 → v53 存储迁移测试：llm_requests 加直播场次归属列 + 索引 + 精确回填。

严格只用 tmp_path / :memory:，绝不触碰真实库 data/amaidesu.db。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.migrations.v53_llm_request_session_link import migrate as v53_migrate
from src.modules.storage.repos.llm import LLMRequestInsert, LLMUsageInsert
from src.modules.storage.schema import SCHEMA_VERSION

# v52 形态的 llm_requests 建表语句（尚无 live_session_id 列）
_V52_LLM_REQUESTS_SQL = """
CREATE TABLE llm_requests (
    request_id          TEXT PRIMARY KEY,
    timestamp_ms        INTEGER NOT NULL,
    profile_name        TEXT NOT NULL DEFAULT '',
    model_name          TEXT NOT NULL DEFAULT '',
    response_content    TEXT,
    prompt_tokens       INTEGER NOT NULL DEFAULT 0,
    completion_tokens   INTEGER NOT NULL DEFAULT 0,
    total_tokens        INTEGER NOT NULL DEFAULT 0,
    cache_hit_tokens    INTEGER NOT NULL DEFAULT 0,
    cache_miss_tokens   INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens    INTEGER NOT NULL DEFAULT 0,
    cost                REAL NOT NULL DEFAULT 0,
    success             INTEGER NOT NULL DEFAULT 1,
    error               TEXT,
    latency_ms          INTEGER NOT NULL DEFAULT 0,
    preview_text        TEXT NOT NULL DEFAULT '',
    image_count         INTEGER NOT NULL DEFAULT 0
)
""".strip()


def _requests_snapshot(conn: sqlite3.Connection) -> list[tuple]:
    """取请求明细全表内容（列顺序无关，按名字取），幂等断言用。"""
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT request_id, timestamp_ms, success, live_session_id FROM llm_requests ORDER BY request_id"
        )
    ]


def test_v53_migration_callback_adds_column_index_and_backfills_exact_rows() -> None:
    """回调级验证：旧表补列建索引、回填只精确取自 llm_usage、连续两次严格幂等。"""
    # 表尚未创建时不报错
    empty_conn = sqlite3.connect(":memory:")
    try:
        v53_migrate(empty_conn)
    finally:
        empty_conn.close()

    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(_V52_LLM_REQUESTS_SQL)
        conn.executescript(
            """
            CREATE TABLE llm_usage (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                live_session_id   INTEGER,
                model_name        TEXT NOT NULL,
                assign_name       TEXT,
                profile_name      TEXT,
                provider_name     TEXT NOT NULL,
                request_type      TEXT NOT NULL,
                prompt_tokens     INTEGER NOT NULL,
                completion_tokens INTEGER NOT NULL,
                total_tokens      INTEGER NOT NULL,
                cache_hit_tokens  INTEGER NOT NULL,
                cache_miss_tokens INTEGER NOT NULL,
                reasoning_tokens  INTEGER NOT NULL DEFAULT 0,
                cost              REAL NOT NULL,
                duration_ms       INTEGER NOT NULL,
                timestamp_ms      INTEGER NOT NULL,
                request_id        TEXT
            )
            """
        )
        # 三类存量行：能精确对上 usage 场次的 / 失败无 usage 行的 / usage 行场次为 NULL 的
        conn.executescript(
            """
            INSERT INTO llm_requests(request_id, timestamp_ms, success) VALUES
              ('req-ok',   1000, 1),
              ('req-fail', 2000, 0),
              ('req-gap',  3000, 1);
            INSERT INTO llm_usage(live_session_id, model_name, provider_name, request_type,
                                  prompt_tokens, completion_tokens, total_tokens,
                                  cache_hit_tokens, cache_miss_tokens, cost, duration_ms,
                                  timestamp_ms, request_id) VALUES
              (3,    'm1', 'p1', 'generate', 10, 5, 15, 0, 0, 0.1, 100, 1000, 'req-ok'),
              (NULL, 'm1', 'p1', 'generate', 10, 5, 15, 0, 0, 0.1, 100, 2000, 'req-gap');
            """
        )

        # 连续执行两次：第一次补列建索引回填，第二次零变更
        v53_migrate(conn)
        first_snapshot = _requests_snapshot(conn)
        columns_after_first = [row[1] for row in conn.execute("PRAGMA table_info(llm_requests)")]
        index_names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        v53_migrate(conn)
        second_snapshot = _requests_snapshot(conn)

        assert "live_session_id" in columns_after_first
        assert "idx_llm_requests_session_ts" in index_names
        assert dict((r[0], r[3]) for r in first_snapshot) == {
            "req-ok": 3,  # usage 行带场次 → 精确回填
            "req-fail": None,  # 失败请求无 usage 行 → 保持 NULL
            "req-gap": None,  # usage 行场次为 NULL（场间消耗）→ 保持 NULL
        }
        assert first_snapshot == second_snapshot
    finally:
        conn.close()


async def test_full_chain_upgrade_to_v53_backfills_from_usage(tmp_path: Path) -> None:
    """整链级验证：真实 v52 旧库形状回退版本号后重开，自动推进且存量成功行补上场次。"""
    db_path = tmp_path / "upgrade_v53.db"

    # 先初始化完整库并写入一场直播 + 一次带场次归属的成功调用 + 一次失败请求
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        session_id = await db.sessions.insert_live_session(started_at_ms=1_000, kind="live")
        await db.llm.insert_llm_call(
            usage=LLMUsageInsert(
                model_name="m1",
                provider_name="p1",
                request_type="generate",
                prompt_tokens=10,
                completion_tokens=5,
                total_tokens=15,
                cost=0.1,
                duration_ms=100,
                live_session_id=session_id,
                request_id="req-ok",
            ),
            request=LLMRequestInsert(request_id="req-ok", timestamp_ms=1_100, model_name="m1"),
        )
        await db.llm.insert_llm_request(
            request_id="req-fail",
            timestamp_ms=1_200,
            model_name="m1",
            success=False,
            error="upstream 500",
            live_session_id=session_id,
        )
        fail_session = await db.llm.count_failed_requests_by_session(live_session_id=session_id)
        assert fail_session == 1  # 写侧归属生效：失败请求已带本场场次
    finally:
        await db.close()

    # 模拟真实 v52 旧库：重建无 live_session_id 列的 llm_requests 表并回退版本记录
    raw = sqlite3.connect(db_path)
    try:
        raw.execute("PRAGMA foreign_keys = OFF")
        raw.execute("ALTER TABLE llm_requests RENAME TO llm_requests_v53_backup")
        raw.execute(_V52_LLM_REQUESTS_SQL)
        raw.execute(
            "INSERT INTO llm_requests(request_id, timestamp_ms, profile_name, model_name, response_content,"
            " prompt_tokens, completion_tokens, total_tokens, cache_hit_tokens, cache_miss_tokens,"
            " reasoning_tokens, cost, success, error, latency_ms, preview_text, image_count)"
            " SELECT request_id, timestamp_ms, profile_name, model_name, response_content,"
            " prompt_tokens, completion_tokens, total_tokens, cache_hit_tokens, cache_miss_tokens,"
            " reasoning_tokens, cost, success, error, latency_ms, preview_text, image_count"
            " FROM llm_requests_v53_backup"
        )
        raw.execute("DROP TABLE llm_requests_v53_backup")
        raw.execute("DELETE FROM schema_migrations WHERE version > 52")
        raw.commit()
        columns_before = [row[1] for row in raw.execute("PRAGMA table_info(llm_requests)")]
        assert "live_session_id" not in columns_before
    finally:
        raw.close()

    # 重开触发 52 → 53 真实升级链
    upgraded = SQLiteDatabase(db_path)
    await upgraded.initialize()
    try:
        assert await upgraded.get_schema_version() == SCHEMA_VERSION
        page = await upgraded.llm.query_llm_requests(page_size=50)
        rows = {row["request_id"]: row["live_session_id"] for row in page["rows"]}
        assert rows == {"req-ok": session_id, "req-fail": None}

        # 升级后场次筛选走新列正常工作；失败存量无归属（回填口径：只精确回填
        # usage 可连的成功行），本场失败计数为 0
        filtered = await upgraded.llm.query_llm_requests(live_session_id=session_id)
        assert filtered["total"] == 1
        assert filtered["rows"][0]["request_id"] == "req-ok"
        assert await upgraded.llm.count_failed_requests_by_session(live_session_id=session_id) == 0

        # 升级后新写入的失败请求带场次归属，失败计数即时生效
        await upgraded.llm.insert_llm_request(
            request_id="req-fail-after-upgrade",
            timestamp_ms=1_300,
            model_name="m1",
            success=False,
            error="upstream 503",
            live_session_id=session_id,
        )
        assert await upgraded.llm.count_failed_requests_by_session(live_session_id=session_id) == 1
    finally:
        await upgraded.close()

    # 第二次重开：版本与数据不再变化（幂等）
    reopened = SQLiteDatabase(db_path)
    await reopened.initialize()
    try:
        assert await reopened.get_schema_version() == SCHEMA_VERSION
        page = await reopened.llm.query_llm_requests(page_size=50)
        rows = {row["request_id"]: row["live_session_id"] for row in page["rows"]}
        assert rows == {
            "req-ok": session_id,
            "req-fail": None,
            "req-fail-after-upgrade": session_id,
        }
    finally:
        await reopened.close()
