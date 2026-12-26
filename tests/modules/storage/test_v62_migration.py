"""v61：``game_players`` 增补运营者维护的身份注记列 ``identity_note``。"""

from __future__ import annotations

import sqlite3

from src.modules.storage.migrations.v62_game_player_identity_note import migrate as v61_migrate


def _make_old_table(conn: sqlite3.Connection) -> None:
    """v60 及更早的 ``game_players`` 形状（无 ``identity_note`` 列）。"""
    conn.execute(
        "CREATE TABLE game_players ("
        " id               INTEGER PRIMARY KEY AUTOINCREMENT,"
        " game             TEXT NOT NULL,"
        " uuid             TEXT NOT NULL,"
        " name             TEXT NOT NULL,"
        " names            TEXT NOT NULL DEFAULT '[]',"
        " aliases          TEXT NOT NULL DEFAULT '[]',"
        " saves            TEXT NOT NULL DEFAULT '[]',"
        " first_session_id INTEGER,"
        " first_seen_ms    INTEGER NOT NULL,"
        " last_session_id  INTEGER,"
        " last_seen_ms     INTEGER NOT NULL,"
        " forget_requested_at_ms INTEGER,"
        " UNIQUE(game, uuid))"
    )
    conn.execute(
        "INSERT INTO game_players(game, uuid, name, first_seen_ms, last_seen_ms)"
        " VALUES ('minecraft', 'u-1', 'UneatenFish', 1, 1)"
    )


def test_v62_adds_identity_note_with_empty_default_and_is_idempotent() -> None:
    conn = sqlite3.connect(":memory:")
    _make_old_table(conn)
    for _ in range(2):  # 循环执行断言幂等：第二遍零行变更
        v61_migrate(conn)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(game_players)")}
    assert "identity_note" in columns
    row = conn.execute("SELECT identity_note FROM game_players WHERE uuid='u-1'").fetchone()
    assert row[0] == ""


def test_v62_skips_missing_tables() -> None:
    conn = sqlite3.connect(":memory:")
    v61_migrate(conn)  # 极简测试夹具缺表：直接跳过不报错
