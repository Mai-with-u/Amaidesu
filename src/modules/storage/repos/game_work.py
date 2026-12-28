"""一次提交游戏现场变化及其待送通知。"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from src.modules.storage.repos._base import BaseRepo


class GameWorkRepo(BaseRepo):
    """磁盘上保留历史，启动只读待核实项和未消费通知。"""

    async def restore(self, legacy: Path | None = None) -> dict:
        def load() -> dict:
            with self._manager.transaction() as conn:
                # 独立文件只读导入一次。导入标记和内容一起提交，以免重新导入已消费通知。
                if (
                    legacy
                    and legacy.is_file()
                    and not conn.execute("SELECT 1 FROM game_work WHERE kind='import'").fetchone()
                ):
                    with closing(sqlite3.connect(legacy.resolve().as_uri() + "?mode=ro", uri=True)) as old:
                        conn.executemany(
                            "INSERT OR IGNORE INTO game_work VALUES(?,?,?)",
                            old.execute("SELECT kind,id,value FROM game_work"),
                        )
                    conn.execute("INSERT INTO game_work VALUES('import','work','true')")
                return self._rows(
                    conn,
                    """kind IN ('current','control','notice','conflict','inbox') OR
                    (kind='request' AND json_extract(value,'$.status') IN ('pending','active'))""",
                )

        return await self._run_in_executor(load)

    @staticmethod
    def _rows(conn: sqlite3.Connection, where: str, params: tuple = ()) -> dict:
        result = {}
        for kind, key, value in conn.execute("SELECT kind,id,value FROM game_work WHERE " + where, params):
            result.setdefault(kind, {})[key] = json.loads(value)
        return result

    async def visit(self, play: str) -> dict:
        def load() -> dict:
            with self._manager.transaction() as conn:
                return self._rows(conn, "kind IN ('goal','event') AND json_extract(value,'$.play_id')=?", (play,))

        return await self._run_in_executor(load)

    async def save(self, changes: dict) -> None:
        def persist() -> None:
            with self._manager.transaction() as conn:
                for (kind, key), value in changes.items():
                    if value is None:
                        conn.execute("DELETE FROM game_work WHERE kind=? AND id=?", (kind, key))
                    else:
                        conn.execute(
                            "INSERT OR REPLACE INTO game_work VALUES(?,?,?)",
                            (kind, key, json.dumps(value, ensure_ascii=False)),
                        )

        await self._run_in_executor(persist)
