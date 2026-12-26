"""为 ``game_players`` 增加运营者维护的身份注记列 ``identity_note``。

第三方挂名账号（例如观众挂在游戏里跑的 AI 玩家）出现在游戏里时，账号名本身不说明账号背后是谁，
她只看账号名容易把挂名账号当成账号主人本人。本迁移为 ``game_players`` 增补
``identity_note TEXT NOT NULL DEFAULT ''``（一句话身份注记，仅由运营者手动维护，与观众对号表
``viewer_player_links`` 彻底无关），【游戏里的熟人】短表渲染时非空则附在名字后。

幂等保证：通过 ``table_exists`` 与 ``column_exists`` 检查列是否已存在，新建库或已迁移库直接跳过，
重复执行零副作用。
"""

from __future__ import annotations

import sqlite3

from src.modules.storage.migrations._common import column_exists, table_exists


def migrate(conn: sqlite3.Connection) -> None:
    """原地幂等为 ``game_players`` 补上 ``identity_note`` 列（默认空串即未登记）。"""
    if table_exists(conn, "game_players") and not column_exists(conn, "game_players", "identity_note"):
        conn.execute("ALTER TABLE game_players ADD COLUMN identity_note TEXT NOT NULL DEFAULT ''")


__all__ = ["migrate"]
