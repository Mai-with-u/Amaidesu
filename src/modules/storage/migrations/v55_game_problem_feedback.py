"""v54 → v55：新增游戏问题反馈表 ``game_problem_feedback``。

游戏 Agent 遇到问题时自己记下的问题反馈记录（类型、想做成什么、实际怎样 + 程序附上的证据），
此前无处落库。``live_session_id`` 外键指向 ``live_sessions(id)``（删场次时置 NULL，
不在开播中记下的记录本就没有场次）；``evidence`` 是 JSON 数组文本。
"""

from __future__ import annotations

import sqlite3

from src.modules.storage.migrations._common import table_exists

_GAME_PROBLEM_FEEDBACK_DDL = """
CREATE TABLE IF NOT EXISTS game_problem_feedback (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    live_session_id  INTEGER REFERENCES live_sessions(id) ON DELETE SET NULL,
    game             TEXT NOT NULL,
    save_id          TEXT NOT NULL DEFAULT '',
    save_name        TEXT NOT NULL DEFAULT '',
    source           TEXT NOT NULL,
    kind             TEXT NOT NULL,
    intent           TEXT NOT NULL,
    observed         TEXT NOT NULL,
    evidence         TEXT NOT NULL DEFAULT '[]',
    created_at_ms    INTEGER NOT NULL
)
"""


def migrate(conn: sqlite3.Connection) -> None:
    """原地幂等建 ``game_problem_feedback`` 表（缺基础场次表的极简测试夹具跳过）。"""
    if not table_exists(conn, "live_sessions"):
        return
    conn.execute(_GAME_PROBLEM_FEEDBACK_DDL)
