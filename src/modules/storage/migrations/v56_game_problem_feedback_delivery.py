"""v55 → v56：新增游戏问题反馈推送结果表 ``game_problem_feedback_delivery``。

每次把一条问题反馈推到外部渠道（开发群 / GitHub issue）追加一行，成与不成都记；
表只追加、无更新无删除。``feedback_id`` 外键引用 ``game_problem_feedback(id)``。
"""

from __future__ import annotations

import sqlite3

from src.modules.storage.migrations._common import table_exists

_GAME_PROBLEM_FEEDBACK_DELIVERY_DDL = """
CREATE TABLE IF NOT EXISTS game_problem_feedback_delivery (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    feedback_id   INTEGER NOT NULL REFERENCES game_problem_feedback(id),
    channel       TEXT NOT NULL,
    success       INTEGER NOT NULL,
    error         TEXT NOT NULL DEFAULT '',
    issue_url     TEXT NOT NULL DEFAULT '',
    created_at_ms INTEGER NOT NULL
)
"""


def migrate(conn: sqlite3.Connection) -> None:
    """原地幂等建 ``game_problem_feedback_delivery`` 表（缺问题反馈表的极简测试夹具跳过）。"""
    if not table_exists(conn, "game_problem_feedback"):
        return
    conn.execute(_GAME_PROBLEM_FEEDBACK_DELIVERY_DDL)
