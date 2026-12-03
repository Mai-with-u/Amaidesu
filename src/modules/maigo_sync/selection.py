"""MaiGO 回填与同步内容浏览共用的本地库选材辅助。

历史回填（``backfill.py``）与已推内容浏览（``synced_content.py``）必须用同一套
过滤阈值、文本清洗与原件拼装规则，否则浏览面展示的内容会和实际推给 MaiGO 的
产生漂移——本模块就是那套规则的唯一存放处。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple

from src.modules.storage.privacy import MIN_MASK_NAME_LEN, mask_names_in_text
from src.modules.storage.repos.viewers import is_placeholder_name

__all__ = [
    "L1_ARCHIVE_KEY_PREFIX",
    "L1_COMMITMENT_KEY_PREFIX",
    "L1_SUMMARY_KEY_PREFIX",
    "MAX_SPEECH_PER_SESSION",
    "NOISY_GAME_EVENT_TYPES",
    "SPEECH_MASK_LABEL",
    "SPEECH_MIN_CHARS",
    "WORK_DOC_BODY_MAX_CHARS",
    "WORK_DOC_MAX_OPEN_TODOS",
    "WORK_DOC_MAX_PINNED_RULES",
    "WORK_DOC_NOTEBOOK_MAX_CHARS",
    "assemble_work_doc_body",
    "clean_text",
    "collect_l0_session_records",
    "creature_world_key",
    "format_creature_record",
    "format_work_doc_record",
    "format_work_doc_text",
    "l1_archive_key",
    "l1_commitment_key",
    "l1_summary_key",
    "list_tables",
    "load_known_viewer_names",
    "parse_l1_key_id",
    "parse_world_key",
    "row_val",
    "table_columns",
    "workdoc_world_key",
]

# L0 台词选材阈值：太短的台词与高频噪声事件不进原件书库
SPEECH_MIN_CHARS = 8
MAX_SPEECH_PER_SESSION = 180
NOISY_GAME_EVENT_TYPES = frozenset({"chat", "body", "safety", "move", "heartbeat"})
# 台词遮名后替换观众昵称的统一标签（回填与签入共用）
SPEECH_MASK_LABEL = "某位观众"

# 工作笔记原件拼装阈值：各段截断上限与待办/规矩收录条数
WORK_DOC_NOTEBOOK_MAX_CHARS = 2200
WORK_DOC_MAX_OPEN_TODOS = 12
WORK_DOC_MAX_PINNED_RULES = 8
WORK_DOC_BODY_MAX_CHARS = 3500

# L1 事件幂等键前缀（回填写入断点与同步内容浏览解析共用）
L1_ARCHIVE_KEY_PREFIX = "backfill-amaidesu-archive-"
L1_COMMITMENT_KEY_PREFIX = "backfill-amaidesu-commitment-"
L1_SUMMARY_KEY_PREFIX = "backfill-amaidesu-summary-"


class WorldKeyParts(NamedTuple):
    """世界记录断点键解析结果：kind 为 workdoc 时 secondary 恒为空串。"""

    kind: str
    game: str
    primary: str  # workdoc 存档 id / creature 所属世界键
    secondary: str  # creature 生物键（自身可含冒号），workdoc 为空串
    updated_ms: int


def l1_archive_key(row_id: int) -> str:
    """档案行回填事件的幂等键。"""
    return f"{L1_ARCHIVE_KEY_PREFIX}{int(row_id)}"


def l1_commitment_key(commitment_id: int) -> str:
    """公开承诺回填事件的幂等键。"""
    return f"{L1_COMMITMENT_KEY_PREFIX}{int(commitment_id)}"


def l1_summary_key(summary_id: int) -> str:
    """旧库分段实录回退事件的幂等键。"""
    return f"{L1_SUMMARY_KEY_PREFIX}{int(summary_id)}"


def parse_l1_key_id(key: str, prefix: str) -> Optional[int]:
    """从 L1 幂等键中解析末尾数字编号；非该前缀或尾段非纯数字时返回 None。"""
    if not key.startswith(prefix):
        return None
    tail = key[len(prefix) :]
    return int(tail) if tail.isdigit() else None


def workdoc_world_key(game: str, save_id: str, updated_ms: int) -> str:
    """世界级工作笔记的断点键（按内容更新时刻去重）。"""
    return f"workdoc:{game}:{save_id}:{int(updated_ms)}"


def creature_world_key(game: str, world_key: str, creature_key: str, updated_ms: int) -> str:
    """同伴名册的断点键（creature_key 自身可含冒号）。"""
    return f"creature:{game}:{world_key}:{creature_key}:{int(updated_ms)}"


def parse_world_key(key: str) -> Optional[WorldKeyParts]:
    """解析世界记录断点键；格式不符时返回 None。

    末段取更新时刻、中段整段合并，以兼容自身含冒号的 creature_key。
    """
    parts = key.split(":")
    if len(parts) < 4 or not parts[-1].isdigit():
        return None
    kind = parts[0]
    if kind == "workdoc":
        return WorldKeyParts("workdoc", parts[1], parts[2], "", int(parts[-1]))
    if kind == "creature" and len(parts) >= 5:
        return WorldKeyParts("creature", parts[1], parts[2], ":".join(parts[3:-1]), int(parts[-1]))
    return None


def list_tables(conn: sqlite3.Connection) -> Set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {str(r["name"]) for r in rows}


def table_columns(conn: sqlite3.Connection, table: str) -> Set[str]:
    return {str(r["name"]) for r in conn.execute(f"PRAGMA table_info([{table}])").fetchall()}


def row_val(row: sqlite3.Row, cols: Set[str], key: str, default: Any = None) -> Any:
    return row[key] if key in cols else default


def clean_text(raw: Any, *, max_len: int = 360) -> str:
    compact = " ".join(str(raw or "").split()).strip()
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 1].rstrip() + "…"


def load_known_viewer_names(conn: sqlite3.Connection, tables: Set[str]) -> List[str]:
    """加载库内 2 字以上已知观众昵称（含曾用名），用于跨端归档台词前遮名脱敏。"""
    names: Set[str] = set()
    if "viewers" in tables:
        vcols = table_columns(conn, "viewers")
        if "user_name" in vcols:
            for row in conn.execute("SELECT user_name FROM viewers WHERE user_name IS NOT NULL").fetchall():
                val = str(row["user_name"] or "").strip()
                if len(val) >= MIN_MASK_NAME_LEN and not is_placeholder_name(val):
                    names.add(val)
    if "viewer_names" in tables:
        ncols = table_columns(conn, "viewer_names")
        col = "name" if "name" in ncols else ("user_name" if "user_name" in ncols else "")
        if col:
            for row in conn.execute(f"SELECT {col} FROM viewer_names WHERE {col} IS NOT NULL").fetchall():
                val = str(row[col] or "").strip()
                if len(val) >= MIN_MASK_NAME_LEN and not is_placeholder_name(val):
                    names.add(val)
    return sorted(names, key=len, reverse=True)


def assemble_work_doc_body(notebook: str, open_todo_texts: List[str], pinned_rule_texts: List[str]) -> str:
    """按统一截断规则拼装工作笔记正文（回填与签入共用；各段截断数见同节常量）。"""
    parts: List[str] = []
    notebook_clean = notebook.strip()
    if notebook_clean:
        parts.append(notebook_clean[:WORK_DOC_NOTEBOOK_MAX_CHARS])
    if open_todo_texts:
        parts.append("待办：" + "；".join(open_todo_texts[:WORK_DOC_MAX_OPEN_TODOS]))
    if pinned_rule_texts:
        parts.append("规矩：" + "；".join(pinned_rule_texts[:WORK_DOC_MAX_PINNED_RULES]))
    return "\n".join(parts)[:WORK_DOC_BODY_MAX_CHARS]


def format_work_doc_text(row: sqlite3.Row, cols: Set[str]) -> str:
    """将 game_work_docs 的笔记、未完待办与钉住规矩拼成可读原件文本。"""
    notebook = str(row_val(row, cols, "notebook") or "").strip()

    open_items: List[str] = []
    raw_todos = str(row_val(row, cols, "todos") or "").strip()
    if raw_todos.startswith("["):
        try:
            todos = json.loads(raw_todos)
            open_items = [
                str(t.get("content") or "").strip()
                for t in todos
                if isinstance(t, dict)
                and str(t.get("status") or "pending").lower() not in ("completed", "done", "cancelled", "canceled")
                and str(t.get("content") or "").strip()
            ]
        except json.JSONDecodeError:
            pass

    rules: List[str] = []
    raw_rules = str(row_val(row, cols, "pinned_rules") or "").strip()
    if raw_rules.startswith("["):
        try:
            rules = [str(r).strip() for r in json.loads(raw_rules) if isinstance(r, str) and r.strip()]
        except json.JSONDecodeError:
            pass

    return assemble_work_doc_body(notebook, open_items, rules)


def collect_l0_session_records(
    conn: sqlite3.Connection,
    sid: int,
    meta: Dict[str, Any],
    viewer_names: List[str],
    tables: Set[str],
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """按 L0 选材规则采集单场直播的原件记录；返回 ``(records, 场次存档 id)``。

    记录形态与回填补推给 MaiGO 的 ``archive_records`` 逐字段一致：档案行、非噪声
    游戏事件、分段实录与经遮名脱敏的主播已播台词（太短或超量的台词不收）。
    """
    recs: List[Dict[str, Any]] = []
    session_save_id: Optional[str] = None

    if "archive_lines" in tables:
        acols = table_columns(conn, "archive_lines")
        for row in conn.execute("SELECT * FROM archive_lines WHERE live_session_id = ?", (sid,)).fetchall():
            text = clean_text(row_val(row, acols, "text"), max_len=400)
            if not text:
                continue
            quote = clean_text(row_val(row, acols, "quote"), max_len=1200)
            save_id = str(row_val(row, acols, "save_id") or "").strip() or None
            if save_id and not session_save_id:
                session_save_id = save_id
            recs.append(
                {
                    "idempotency_key": f"backfill-rec-arc-{int(row['id'])}",
                    "record_type": "archive_line",
                    "actor_role": "self",
                    "visibility": "public",
                    "occurred_at_ms": int(row_val(row, acols, "created_at_ms") or meta["started_at_ms"]),
                    "save_id": save_id,
                    "title": text[:200],
                    "content": quote or text,
                    "verbatim": quote,
                    "metadata": {"highlight": bool(row_val(row, acols, "highlight", False))},
                }
            )

    if "game_events" in tables:
        gcols = table_columns(conn, "game_events")
        for row in conn.execute(
            "SELECT * FROM game_events WHERE live_session_id = ? ORDER BY timestamp_ms ASC", (sid,)
        ).fetchall():
            etype = str(row_val(row, gcols, "event_type") or "").strip().lower()
            if etype in NOISY_GAME_EVENT_TYPES:
                continue
            msg = clean_text(row_val(row, gcols, "message"), max_len=800)
            if not msg:
                continue
            game = str(row_val(row, gcols, "game") or "game").strip()
            save_id = str(row_val(row, gcols, "save_id") or "").strip() or None
            if save_id and not session_save_id:
                session_save_id = save_id
            recs.append(
                {
                    "idempotency_key": f"backfill-rec-ge-{int(row['id'])}",
                    "record_type": "game_event",
                    "actor_role": "self",
                    "visibility": "public",
                    "occurred_at_ms": int(row_val(row, gcols, "timestamp_ms") or meta["started_at_ms"]),
                    "save_id": save_id,
                    "title": f"{game}:{etype or 'event'}"[:120],
                    "content": msg,
                    "verbatim": "",
                    "metadata": {"game": game, "event_type": etype},
                }
            )

    if "timeline_summary" in tables:
        tcols = table_columns(conn, "timeline_summary")
        for row in conn.execute(
            "SELECT * FROM timeline_summary WHERE live_session_id = ? ORDER BY start_ms ASC", (sid,)
        ).fetchall():
            summary = clean_text(row_val(row, tcols, "summary"), max_len=1500)
            if not summary:
                continue
            recs.append(
                {
                    "idempotency_key": f"backfill-rec-tl-{int(row['id'])}",
                    "record_type": "timeline_chunk",
                    "actor_role": "system",
                    "visibility": "public",
                    "occurred_at_ms": int(
                        row_val(row, tcols, "end_ms") or row_val(row, tcols, "start_ms") or meta["started_at_ms"]
                    ),
                    "save_id": session_save_id,
                    "title": "分段实录",
                    "content": summary,
                    "verbatim": "",
                    "metadata": {},
                }
            )

    if "live_chat" in tables:
        lcols = table_columns(conn, "live_chat")
        sim_guard = "AND COALESCE(simulated, 0) = 0" if "simulated" in lcols else ""
        drop_guard = "AND dropped_at_ms IS NULL" if "dropped_at_ms" in lcols else ""
        sql_chat = (
            "SELECT id, timestamp_ms, content FROM live_chat "
            f"WHERE live_session_id = ? AND sender_role = 'assistant' {sim_guard} {drop_guard} "
            "ORDER BY timestamp_ms ASC"
        )
        speech_added = 0
        for row in conn.execute(sql_chat, (sid,)).fetchall():
            if speech_added >= MAX_SPEECH_PER_SESSION:
                break
            raw_text = clean_text(row["content"], max_len=600)
            if len(raw_text) < SPEECH_MIN_CHARS:
                continue
            masked = mask_names_in_text(raw_text, viewer_names, SPEECH_MASK_LABEL)
            recs.append(
                {
                    "idempotency_key": f"backfill-rec-speech-{int(row['id'])}",
                    "record_type": "speech",
                    "actor_role": "self",
                    "visibility": "public",
                    "occurred_at_ms": int(row["timestamp_ms"] or meta["started_at_ms"]),
                    "save_id": session_save_id,
                    "title": "主播原话",
                    "content": masked,
                    "verbatim": masked,
                    "metadata": {},
                }
            )
            speech_added += 1

    return recs, session_save_id


def format_work_doc_record(
    row: sqlite3.Row,
    cols: Set[str],
    *,
    game: str,
    save_id: str,
    updated_ms: int,
) -> Optional[Dict[str, Any]]:
    """将 game_work_docs 行拼成 L0 世界笔记记录（正文为空时返回 None）。"""
    body = format_work_doc_text(row, cols)
    if not body:
        return None
    save_name = clean_text(row_val(row, cols, "save_name"), max_len=80) or save_id
    return {
        "idempotency_key": f"backfill-workdoc:{game}:{save_id}:{updated_ms}",
        "record_type": "work_doc",
        "actor_role": "self",
        "visibility": "public",
        "occurred_at_ms": updated_ms,
        "save_id": save_id,
        "title": f"存档工作笔记（{save_name}）"[:200],
        "content": body,
        "verbatim": "",
        "metadata": {"game": game},
    }


def format_creature_record(
    row: sqlite3.Row,
    cols: Set[str],
    *,
    game: str,
    world_key: str,
    creature_key: str,
    updated_ms: int,
) -> Optional[Dict[str, Any]]:
    """将 game_creatures 行拼成 L0 同伴名册记录（无可读名称时返回 None）。"""
    nickname = clean_text(row_val(row, cols, "nickname"), max_len=60)
    name = clean_text(row_val(row, cols, "name"), max_len=60)
    kind = clean_text(row_val(row, cols, "kind") or row_val(row, cols, "type"), max_len=40)
    label = nickname or name or kind
    if not label:
        return None
    died_ms = row_val(row, cols, "died_ms")
    death_note = clean_text(row_val(row, cols, "death_note"), max_len=160)
    status_str = f"已去世（{death_note or '已阵亡'}）" if died_ms else "存活同伴"
    return {
        "idempotency_key": f"backfill-creature:{game}:{world_key}:{creature_key}:{updated_ms}",
        "record_type": "creature",
        "actor_role": "self",
        "visibility": "public",
        "occurred_at_ms": updated_ms,
        "save_id": world_key or None,
        "title": f"同伴名册：{label}"[:200],
        "content": f"{label}（种类：{kind or '生物'}，状态：{status_str}）",
        "verbatim": "",
        "metadata": {"game": game, "died": bool(died_ms)},
    }
