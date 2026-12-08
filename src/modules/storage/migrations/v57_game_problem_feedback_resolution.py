"""v56 → v57：``game_problem_feedback`` 增加解决状态三列。

此前的记录只有游戏 Agent 写入的一项内容，修好的与待办的混在列表里。本迁移加人在
管理后台标记解决所需的三列：

1. ``status``——解决状态，两值 ``open`` / ``closed``；
2. ``closed_at_ms``——标记关闭的时刻（毫秒），open 时为 NULL；
3. ``close_reason``——关闭原因（resolved / duplicate / not_planned），open 时为空串。

三列均可空或带默认值，直接 ``ALTER TABLE ADD COLUMN``，不重写表，存量行全部落在
open（默认 ``'open'`` / NULL / 空串）。

幂等保证：执行前检查列是否已存在（新建库或已迁移库直接跳过），重复执行零副作用。
"""

from __future__ import annotations

import sqlite3

from src.modules.storage.migrations._common import column_exists, table_exists

_NEW_COLUMNS = (
    ("status", "TEXT NOT NULL DEFAULT 'open'"),
    ("closed_at_ms", "INTEGER"),
    ("close_reason", "TEXT NOT NULL DEFAULT ''"),
)


def migrate(conn: sqlite3.Connection) -> None:
    """原地幂等给 ``game_problem_feedback`` 加解决状态三列（缺表的极简测试夹具跳过）。"""
    if not table_exists(conn, "game_problem_feedback"):
        return
    for name, ddl in _NEW_COLUMNS:
        if column_exists(conn, "game_problem_feedback", name):
            continue
        conn.execute(f"ALTER TABLE game_problem_feedback ADD COLUMN {name} {ddl}")  # noqa: S608 列名与 DDL 为代码内常量


__all__ = ["migrate"]
