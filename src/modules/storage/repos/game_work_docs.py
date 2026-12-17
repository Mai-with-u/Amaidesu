"""GameWorkDocsRepo —— 游戏工作文档仓储（game_work_docs）。

游戏 Agent 的工作笔记（notebook）与待办（todos）按 ``(game, save_id)`` 一存档一行覆盖落库：
进存档时读出，写笔记或写待办时写回，跨进程重启保留；换到别的存档各自独立不串味。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, List, Mapping, Optional, Sequence

from src.modules.storage.migrations._common import table_exists
from src.modules.storage.models.game_work_docs import GameWorkDocRecord
from src.modules.storage.repos._base import BaseRepo, like_contains as _like_contains
from src.modules.utils.time_utils import now_ms

__all__ = ["GameWorkDocsRepo"]


def _parse_todos(raw: Any) -> List[Dict[str, str]]:
    """反序列化库里的 todos JSON 文本，异常或非列表时安全回退空列表。"""
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    items: List[Dict[str, str]] = []
    for entry in parsed:
        if isinstance(entry, Mapping):
            items.append(
                {
                    "content": str(entry.get("content", "")),
                    "status": str(entry.get("status", "pending")),
                }
            )
    return items


def _normalize_pinned_rules(rules: Sequence[Any]) -> List[str]:
    """规整钉住规矩列表：折叠多余空白、跳过空项并保序去重。"""
    normalized: List[str] = []
    seen: set[str] = set()
    for item in rules:
        if not isinstance(item, str):
            continue
        cleaned = " ".join(item.split())
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        normalized.append(cleaned)
    return normalized


def _parse_pinned_rules(raw: Any) -> List[str]:
    """反序列化库里的 pinned_rules JSON 文本，异常或非列表时安全回退空列表。"""
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    return _normalize_pinned_rules(parsed)


class GameWorkDocsRepo(BaseRepo):
    """game_work_docs 表的读写入口（游戏 Agent 认出存档时读、文档更新时写）。"""

    async def get_work_docs(self, *, game: str, save_id: str) -> Optional[GameWorkDocRecord]:
        """读取指定游戏与存档的工作文档；尚未落库时返回 ``None``。"""
        if not save_id:
            return None

        def _exec() -> Optional[GameWorkDocRecord]:
            with self._manager.transaction() as conn:
                row = conn.execute(
                    "SELECT save_id, save_name, notebook, todos, pinned_rules, updated_session_id, updated_at_ms"
                    " FROM game_work_docs WHERE game=? AND save_id=?",
                    (game, save_id),
                ).fetchone()
                if row is None:
                    return None
                return GameWorkDocRecord(
                    save_id=str(row["save_id"]),
                    save_name=str(row["save_name"] or ""),
                    notebook=str(row["notebook"] or ""),
                    todos=_parse_todos(row["todos"]),
                    pinned_rules=_parse_pinned_rules(row["pinned_rules"]),
                    updated_session_id=row["updated_session_id"],
                    updated_at_ms=int(row["updated_at_ms"] or 0),
                )

        return await self._run_in_executor(_exec)

    async def save_work_docs(
        self,
        *,
        game: str,
        save_id: str,
        save_name: str = "",
        notebook: str = "",
        todos: Sequence[Mapping[str, Any]] = (),
        pinned_rules: Optional[Sequence[str]] = None,
        updated_session_id: Optional[int] = None,
    ) -> None:
        """按 ``(game, save_id)`` 覆盖写入工作笔记、待办列表与钉住规矩。

        ``pinned_rules`` 为 ``None`` 时表示调用方本次未修改钉住规矩：新建行写入空数组，
        冲突更新时保留库里已有的 ``pinned_rules``，避免旧调用方只改笔记或待办时误清空规矩。
        """
        if not save_id:
            return
        ts = now_ms()
        normalized_todos = [
            {"content": str(item.get("content", "")), "status": str(item.get("status", "pending"))} for item in todos
        ]
        todos_json = json.dumps(normalized_todos, ensure_ascii=False, separators=(",", ":"))
        keep_existing_rules = pinned_rules is None
        rules_json = json.dumps(
            _normalize_pinned_rules(pinned_rules or ()),
            ensure_ascii=False,
            separators=(",", ":"),
        )

        def _exec() -> None:
            with self._manager.transaction() as conn:
                if keep_existing_rules:
                    conn.execute(
                        "INSERT INTO game_work_docs("
                        "game, save_id, save_name, notebook, todos, pinned_rules, updated_session_id, updated_at_ms"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                        " ON CONFLICT(game, save_id) DO UPDATE SET"
                        " save_name = CASE WHEN excluded.save_name != '' THEN excluded.save_name ELSE game_work_docs.save_name END,"
                        " notebook = excluded.notebook,"
                        " todos = excluded.todos,"
                        " updated_session_id = excluded.updated_session_id,"
                        " updated_at_ms = excluded.updated_at_ms",
                        (game, save_id, save_name, notebook, todos_json, rules_json, updated_session_id, ts),
                    )
                else:
                    conn.execute(
                        "INSERT INTO game_work_docs("
                        "game, save_id, save_name, notebook, todos, pinned_rules, updated_session_id, updated_at_ms"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                        " ON CONFLICT(game, save_id) DO UPDATE SET"
                        " save_name = CASE WHEN excluded.save_name != '' THEN excluded.save_name ELSE game_work_docs.save_name END,"
                        " notebook = excluded.notebook,"
                        " todos = excluded.todos,"
                        " pinned_rules = excluded.pinned_rules,"
                        " updated_session_id = excluded.updated_session_id,"
                        " updated_at_ms = excluded.updated_at_ms",
                        (game, save_id, save_name, notebook, todos_json, rules_json, updated_session_id, ts),
                    )

        await self._run_in_executor(_exec)

    async def move_world(self, *, game: str, from_save_id: str, to_save_id: str) -> int:
        """旧世界编号名下的工作文档迁移到新存档编号（目标编号已有记录时不覆盖）。"""
        if not from_save_id or not to_save_id or from_save_id == to_save_id:
            return 0

        def _exec() -> int:
            with self._manager.transaction() as conn:
                taken = conn.execute(
                    "SELECT 1 FROM game_work_docs WHERE game=? AND save_id=? LIMIT 1",
                    (game, to_save_id),
                ).fetchone()
                if taken is not None:
                    return 0
                cur = conn.execute(
                    "UPDATE game_work_docs SET save_id=? WHERE game=? AND save_id=?",
                    (to_save_id, game, from_save_id),
                )
                return int(cur.rowcount or 0)

        return await self._run_in_executor(_exec)


# -------------------- 隐私擦除（在调用方事务内执行） --------------------


def scrub_replace_nickname_in_work_docs(conn: sqlite3.Connection, *, nickname: str, label: str, game: str = "") -> int:
    """按存档持久化的游戏工作文档（notebook 与 todos JSON 的 content）中出现的名字换成代称。

    ``game`` 给了只处理该游戏的工作文档，空串按全表处理。返回改写的文档行数。
    """
    if not nickname or not table_exists(conn, "game_work_docs"):
        return 0
    pattern = _like_contains(nickname)
    where = " WHERE (notebook LIKE ? ESCAPE '\\' OR todos LIKE ? ESCAPE '\\')"
    params: List[object] = [pattern, pattern]
    if game:
        where += " AND game = ?"
        params.append(game)
    rows = conn.execute(
        f"SELECT game, save_id, notebook, todos FROM game_work_docs{where}",  # noqa: S608 常量表名与列名
        params,
    ).fetchall()
    changed = 0
    for row in rows:
        new_notebook = str(row["notebook"] or "").replace(nickname, label)
        raw_todos = str(row["todos"] or "[]")
        try:
            parsed = json.loads(raw_todos)
        except (TypeError, ValueError):
            new_todos = raw_todos.replace(nickname, label)
        else:
            if isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, dict) and isinstance(item.get("content"), str):
                        item["content"] = item["content"].replace(nickname, label)
                new_todos = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
            else:
                new_todos = raw_todos.replace(nickname, label)
        conn.execute(
            "UPDATE game_work_docs SET notebook = ?, todos = ? WHERE game = ? AND save_id = ?",
            (new_notebook, new_todos, str(row["game"]), str(row["save_id"])),
        )
        changed += 1
    return changed
