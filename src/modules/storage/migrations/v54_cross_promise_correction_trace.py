"""v53 → v54：``memory_corrections`` 支持跨端约定结案的本地留痕（只记录、不落本地行）。

跨端约#N 结案此前只同步 MaiGO 中心，本地 ``memory_corrections`` 无任何记录，运营看不到
"这场做过什么订正"的完整视图。本迁移以 SQLite 安全重建表的方式：

1. 扩展 ``target_kind`` CHECK 约束，新增 ``'cross_promise'``；
2. 新增可空列 ``target_number``，存跨端约定在 MaiGO 中心的编号（不能复用 ``commitment_id``——
   外键指向本地 ``commitments`` 表，跨端编号在本地无对应行）。

完整保留全部存量行、自增主键、外键级联与索引；新列对存量行取默认 NULL。

幂等保证：执行前读取 ``sqlite_master`` 中 ``memory_corrections`` 的建表 DDL，若已包含
``'cross_promise'``（新建库或已迁移库）则直接跳过不改表，重复执行零副作用。
"""

from __future__ import annotations

import sqlite3

from src.modules.storage.migrations._common import table_exists

_COLUMNS = (
    "id, live_session_id, target_kind, archive_line_id, commitment_id, verdict, summary,"
    " evidence_kind, evidence_quote, evidence_game_chat_id, source, prev_commitment_status,"
    " created_at_ms, reverted_at_ms, settled_disposition"
)

_MEMORY_CORRECTIONS_V54_NEW_SQL = """
CREATE TABLE memory_corrections_v54_new (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    live_session_id        INTEGER NOT NULL REFERENCES live_sessions(id) ON DELETE CASCADE,
    target_kind            TEXT NOT NULL CHECK (target_kind IN ('archive', 'commitment', 'general', 'cross_promise')),
    target_number          INTEGER,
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

_MEMORY_CORRECTIONS_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_memory_corrections_session ON memory_corrections(live_session_id, created_at_ms)"
)


def migrate(conn: sqlite3.Connection) -> None:
    """原地幂等扩展 ``memory_corrections.target_kind`` CHECK 并新增 ``target_number`` 列。"""
    if not table_exists(conn, "memory_corrections"):
        return
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='memory_corrections'").fetchone()
    ddl = str(row[0] or "") if row is not None else ""
    if "cross_promise" in ddl:
        # 新建库或已完成 v54 重建的库直接跳过，避免无意义锁表或改表
        return

    # 安全重建表：创建新表 -> 按列原样拷入全部存量行（保留 id 与外键；target_number 存量行为 NULL）
    # -> 替换原表 -> 重建索引
    conn.execute("DROP TABLE IF EXISTS memory_corrections_v54_new")
    conn.execute(_MEMORY_CORRECTIONS_V54_NEW_SQL)
    conn.execute(
        f"INSERT INTO memory_corrections_v54_new ({_COLUMNS}) SELECT {_COLUMNS} FROM memory_corrections"  # noqa: S608 列为代码内常量
    )
    conn.execute("DROP TABLE memory_corrections")
    conn.execute("ALTER TABLE memory_corrections_v54_new RENAME TO memory_corrections")
    conn.execute(_MEMORY_CORRECTIONS_INDEX_SQL)


__all__ = ["migrate"]
