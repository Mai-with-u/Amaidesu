"""角色工作与请求证据随主库一起迁移。"""

import sqlite3

from src.modules.storage.schema import GAME_WORK_SQL


def migrate(conn: sqlite3.Connection) -> None:
    """保留已有工作与待核实项。"""
    conn.execute(GAME_WORK_SQL)
