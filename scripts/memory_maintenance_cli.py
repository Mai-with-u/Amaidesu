"""直播数据库幂等运维命令行工具：按结构化 JSON 修复方案安全修正直播记忆与关联档案。

典型用途（直播机停播维护，先备份 ``amaidesu.db`` 再执行）：
  1. 预演检查（只读，不修改数据库）：
     uv run python scripts/memory_maintenance_cli.py --db data/amaidesu.db --apply-plan plan.json --dry-run
  2. 正式落库（单事务幂等执行，重复执行第二遍 applied 为 0）：
     uv run python scripts/memory_maintenance_cli.py --db data/amaidesu.db --apply-plan plan.json
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from src.modules.logging import get_logger
from src.modules.storage.models.game_players import normalize_player_aliases
from src.modules.storage.repos.commitments import reopen_commitment_row, void_commitment_row
from src.modules.storage.repos.memory_index import purge_source_index_rows
from src.modules.storage.repos.sessions import update_live_session_overview_row
from src.modules.storage.repos.social_facts import delete_social_fact_row, supersede_social_fact_row
from src.modules.utils.time_utils import now_ms

logger = get_logger("memory_maintenance_cli")


class MaintenanceError(RuntimeError):
    """运维方案执行错误（缺少目标行、参数缺失或命中人工锁保护）。"""


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="按 JSON 运维方案幂等维护 Amaidesu 记忆数据库")
    parser.add_argument("--db", default="data/amaidesu.db", help="SQLite 数据库文件路径")
    parser.add_argument("--apply-plan", required=True, help="运维修复方案 JSON 文件路径")
    parser.add_argument("--dry-run", action="store_true", help="只读预演，不修改数据库文件")
    return parser.parse_args(argv)


def _open_readonly(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _open_readwrite(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _viewer_token(item: Mapping[str, Any]) -> Tuple[str, str, str, str]:
    platform = str(item.get("platform") or "").strip()
    account_id = str(item.get("account_id") or "").strip()
    open_id = str(item.get("open_id") or "").strip()
    open_app_id = str(item.get("open_app_id") or "").strip() if open_id else ""
    return (platform, account_id, open_id, open_app_id)


def _find_viewer_id(conn: sqlite3.Connection, item: Mapping[str, Any]) -> Optional[int]:
    """按 viewer_id、platform+account_id 或 platform+open_id 查找观众主键。"""
    raw_vid = item.get("viewer_id")
    if raw_vid is not None:
        row = conn.execute("SELECT id FROM viewers WHERE id=?", (int(raw_vid),)).fetchone()
        return int(row["id"]) if row is not None else None
    platform, account_id, open_id, open_app_id = _viewer_token(item)
    if account_id:
        row = conn.execute(
            "SELECT id FROM viewers WHERE platform=? AND account_id=? LIMIT 1",
            (platform, account_id),
        ).fetchone()
        return int(row["id"]) if row is not None else None
    if open_id:
        row = conn.execute(
            "SELECT id FROM viewers WHERE platform=? AND open_id=?"
            " AND (open_app_id=? OR open_app_id='' OR open_app_id IS NULL)"
            " ORDER BY (open_app_id=?) DESC LIMIT 1",
            (platform, open_id, open_app_id, open_app_id),
        ).fetchone()
        return int(row["id"]) if row is not None else None
    return None


def _find_player_row(conn: sqlite3.Connection, item: Mapping[str, Any]) -> sqlite3.Row:
    raw_pid = item.get("player_id")
    if raw_pid is not None:
        row = conn.execute(
            "SELECT id, game, uuid, name, aliases FROM game_players WHERE id=?", (int(raw_pid),)
        ).fetchone()
        if row is not None:
            return row
    game = str(item.get("game") or "minecraft").strip()
    player_uuid = str(item.get("player_uuid") or item.get("uuid") or "").strip().lower()
    if player_uuid:
        row = conn.execute(
            "SELECT id, game, uuid, name, aliases FROM game_players WHERE game=? AND LOWER(uuid)=?",
            (game, player_uuid),
        ).fetchone()
        if row is not None:
            return row
    player_name = str(item.get("player_name") or "").strip()
    if player_name:
        rows = conn.execute(
            "SELECT id, game, uuid, name, aliases FROM game_players WHERE game=? AND name=?",
            (game, player_name),
        ).fetchall()
        if len(rows) == 1:
            return rows[0]
    raise MaintenanceError(f"找不到对应游戏玩家: {dict(item)}")


def _json_str_list(raw: Any) -> List[str]:
    if isinstance(raw, str):
        parsed = json.loads(raw or "[]")
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        parsed = list(raw)
    else:
        parsed = []
    return [str(x) for x in parsed if str(x).strip()] if isinstance(parsed, list) else []


def _op_ensure_viewer(
    conn: sqlite3.Connection,
    item: Mapping[str, Any],
    *,
    dry_run: bool,
    ts: int,
    planned_viewers: set[Tuple[str, str, str, str]],
) -> str:
    token = _viewer_token(item)
    platform, account_id, open_id, open_app_id = token
    user_name = str(item.get("user_name") or "").strip()
    if not platform or not user_name or (not account_id and not open_id):
        raise MaintenanceError(f"ensure_viewer 缺少 platform/user_name/外部ID: {dict(item)}")
    existing_id = _find_viewer_id(conn, item)
    if existing_id is not None:
        return "skipped"
    if dry_run:
        if token in planned_viewers:
            return "skipped"
        planned_viewers.add(token)
        return "would_apply"
    cur = conn.execute(
        "INSERT INTO viewers(platform, account_id, open_id, open_app_id, user_name, name_seen_ms,"
        " simulated, link_status, last_active_ms) VALUES (?, ?, ?, ?, ?, ?, 0, 'confirmed', ?)",
        (
            platform,
            account_id or None,
            open_id or None,
            open_app_id if open_id else None,
            user_name,
            ts,
            ts,
        ),
    )
    new_id = int(cur.lastrowid or 0)
    conn.execute(
        "INSERT OR IGNORE INTO viewer_names(viewer_id, user_name, first_seen_ms, last_seen_ms) VALUES (?, ?, ?, ?)",
        (new_id, user_name, ts, ts),
    )
    return "applied"


def _op_link_viewer_player(
    conn: sqlite3.Connection,
    item: Mapping[str, Any],
    *,
    dry_run: bool,
    ts: int,
    planned_viewers: set[Tuple[str, str, str, str]],
) -> str:
    viewer_spec: Dict[str, Any] = {
        "viewer_id": item.get("viewer_id"),
        "platform": item.get("viewer_platform") or item.get("platform"),
        "account_id": item.get("viewer_account_id") or item.get("account_id"),
        "open_id": item.get("viewer_open_id") or item.get("open_id"),
        "open_app_id": item.get("viewer_open_app_id") or item.get("open_app_id"),
    }
    viewer_id = _find_viewer_id(conn, viewer_spec)
    player_row = _find_player_row(conn, item)
    player_id = int(player_row["id"])
    if viewer_id is None:
        token = _viewer_token(viewer_spec)
        if dry_run and token in planned_viewers:
            return "would_apply"
        raise MaintenanceError(f"link_viewer_player 找不到观众: {viewer_spec}")
    linked = conn.execute(
        "SELECT 1 FROM viewer_player_links WHERE viewer_id=? AND player_id=?",
        (viewer_id, player_id),
    ).fetchone()
    if linked is not None:
        return "skipped"
    if dry_run:
        return "would_apply"
    conn.execute(
        "INSERT INTO viewer_player_links(viewer_id, player_id, confirmed_at_ms) VALUES (?, ?, ?)",
        (viewer_id, player_id, ts),
    )
    return "applied"


def _op_set_player_aliases(conn: sqlite3.Connection, item: Mapping[str, Any], *, dry_run: bool) -> str:
    player_row = _find_player_row(conn, item)
    player_name = str(player_row["name"])
    current = normalize_player_aliases(_json_str_list(player_row["aliases"]), display_name=player_name)
    target = normalize_player_aliases(_json_str_list(item.get("aliases")), display_name=player_name)
    if current == target:
        return "skipped"
    if dry_run:
        return "would_apply"
    conn.execute(
        "UPDATE game_players SET aliases=? WHERE id=?",
        (json.dumps(target, ensure_ascii=False), int(player_row["id"])),
    )
    return "applied"


def _op_delete_archive_line(conn: sqlite3.Connection, item: Mapping[str, Any], *, dry_run: bool) -> str:
    line_id = int(item.get("line_id") or item.get("id") or 0)
    row = conn.execute("SELECT id, human_locked FROM archive_lines WHERE id=?", (line_id,)).fetchone()
    if row is None:
        return "skipped"
    if int(row["human_locked"] or 0) != 0:
        raise MaintenanceError(f"档案行 #{line_id} 已加人工锁，拒绝删除")
    if dry_run:
        return "would_apply"
    purge_source_index_rows(conn, source="archive", row_id=line_id)
    conn.execute("DELETE FROM archive_lines WHERE id=?", (line_id,))
    return "applied"


def _op_update_archive_line(conn: sqlite3.Connection, item: Mapping[str, Any], *, dry_run: bool) -> str:
    line_id = int(item.get("line_id") or item.get("id") or 0)
    row = conn.execute(
        "SELECT id, text, quote, keywords, place, highlight, human_locked FROM archive_lines WHERE id=?",
        (line_id,),
    ).fetchone()
    if row is None:
        raise MaintenanceError(f"档案行 #{line_id} 不存在，无法更新")
    updates: Dict[str, Any] = {}
    if "text" in item and str(item["text"]) != str(row["text"]):
        updates["text"] = str(item["text"])
    if "quote" in item and str(item["quote"]) != str(row["quote"]):
        updates["quote"] = str(item["quote"])
    if "place" in item and str(item["place"]) != str(row["place"] or ""):
        updates["place"] = str(item["place"])
    if "highlight" in item:
        new_hl = 1 if bool(item["highlight"]) else 0
        if new_hl != int(row["highlight"] or 0):
            updates["highlight"] = new_hl
    if "keywords" in item:
        target_kw = json.dumps(_json_str_list(item["keywords"]), ensure_ascii=False)
        current_kw = json.dumps(_json_str_list(row["keywords"]), ensure_ascii=False)
        if target_kw != current_kw:
            updates["keywords"] = target_kw
    if "human_locked" in item:
        new_locked = 1 if bool(item["human_locked"]) else 0
        if new_locked != int(row["human_locked"] or 0):
            updates["human_locked"] = new_locked
    if not updates:
        return "skipped"
    if int(row["human_locked"] or 0) != 0:
        raise MaintenanceError(f"档案行 #{line_id} 已加人工锁，拒绝修改")
    if dry_run:
        return "would_apply"
    assigns = ", ".join(f"{col}=?" for col in updates)
    if "text" in updates or "quote" in updates:
        purge_source_index_rows(conn, source="archive", row_id=line_id)
    conn.execute(f"UPDATE archive_lines SET {assigns} WHERE id=?", (*updates.values(), line_id))  # noqa: S608 列名白名单
    return "applied"


def _op_delete_social_fact(conn: sqlite3.Connection, item: Mapping[str, Any], *, dry_run: bool) -> str:
    fact_id = int(item.get("fact_id") or item.get("id") or 0)
    row = conn.execute("SELECT id, human_locked FROM game_social_facts WHERE id=?", (fact_id,)).fetchone()
    if row is None:
        return "skipped"
    if int(row["human_locked"] or 0) != 0:
        raise MaintenanceError(f"社交事实 #{fact_id} 已加人工锁，拒绝删除")
    if dry_run:
        return "would_apply"
    delete_social_fact_row(conn, fact_id=fact_id)
    return "applied"


def _op_restore_social_fact(conn: sqlite3.Connection, item: Mapping[str, Any], *, dry_run: bool) -> str:
    """撤销误取代，保留两条独立事实。操作前核对原文和取代关系，避免覆盖后续整理。"""
    fact_id = int(item.get("fact_id") or 0)
    replacement_id = int(item.get("expected_superseded_by") or 0)
    row = conn.execute(
        "SELECT text, status, superseded_by, human_locked FROM game_social_facts WHERE id=?", (fact_id,)
    ).fetchone()
    if row is None or row["text"] != item.get("expected_text"):
        raise MaintenanceError(f"社交事实 #{fact_id} 不存在或原文已变")
    if row["status"] == "active" and row["superseded_by"] is None:
        return "skipped"
    if row["human_locked"] or row["status"] != "superseded" or row["superseded_by"] != replacement_id:
        raise MaintenanceError(f"社交事实 #{fact_id} 已加人工锁或取代关系不符")
    if dry_run:
        return "would_apply"
    # 取代时已覆盖上次确认时间，只能恢复可追溯的登记场次与登记时刻。
    cursor = conn.execute(
        "UPDATE game_social_facts SET status='active', superseded_by=NULL, "
        "updated_session_id=created_session_id, updated_at_ms=created_at_ms "
        "WHERE id=? AND text=? AND status='superseded' AND superseded_by=? AND human_locked=0",
        (fact_id, row["text"], replacement_id),
    )
    if cursor.rowcount != 1:
        raise MaintenanceError(f"社交事实 #{fact_id} 在恢复期间已变化")
    return "applied"


def _op_supersede_social_fact(conn: sqlite3.Connection, item: Mapping[str, Any], *, dry_run: bool, ts: int) -> str:
    """按明确给出的新旧编号标记取代；人工锁与已失效行不动，重复执行幂等跳过。"""
    fact_id = int(item.get("fact_id") or 0)
    replacement_id = int(item.get("superseded_by") or 0)
    if fact_id <= 0 or replacement_id <= 0 or fact_id == replacement_id:
        raise MaintenanceError("supersede_social_fact 需要有效的 fact_id 与不同的 superseded_by")
    old = conn.execute(
        "SELECT id, status, superseded_by, human_locked FROM game_social_facts WHERE id=?", (fact_id,)
    ).fetchone()
    new = conn.execute("SELECT id, status FROM game_social_facts WHERE id=?", (replacement_id,)).fetchone()
    if old is None or new is None:
        raise MaintenanceError(f"社交事实 #{fact_id} 或替代行 #{replacement_id} 不存在")
    if int(old["human_locked"] or 0) != 0:
        raise MaintenanceError(f"社交事实 #{fact_id} 已加人工锁，拒绝取代")
    if str(new["status"]) != "active":
        raise MaintenanceError(f"替代行 #{replacement_id} 不是 active，不能用于结案")
    if str(old["status"]) == "superseded":
        if old["superseded_by"] == replacement_id:
            return "skipped"
        raise MaintenanceError(f"社交事实 #{fact_id} 已被其他行 #{old['superseded_by']} 取代，拒绝覆盖")
    if str(old["status"]) != "active":
        raise MaintenanceError(f"社交事实 #{fact_id} 当前状态为 {old['status']}，不能取代")
    if dry_run:
        return "would_apply"
    if not supersede_social_fact_row(conn, fact_id=fact_id, superseded_by=replacement_id, updated_at_ms=ts):
        raise MaintenanceError(f"社交事实 #{fact_id} 取代未生效")
    return "applied"


def _op_update_social_fact(conn: sqlite3.Connection, item: Mapping[str, Any], *, dry_run: bool, ts: int) -> str:
    fact_id = int(item.get("fact_id") or item.get("id") or 0)
    row = conn.execute(
        "SELECT id, kind, text, quote, status, human_locked FROM game_social_facts WHERE id=?",
        (fact_id,),
    ).fetchone()
    if row is None:
        raise MaintenanceError(f"社交事实 #{fact_id} 不存在，无法更新")
    updates: Dict[str, Any] = {}
    for col in ("kind", "text", "quote", "status"):
        if col in item and str(item[col]) != str(row[col] or ""):
            updates[col] = str(item[col])
    if "human_locked" in item:
        new_locked = 1 if bool(item["human_locked"]) else 0
        if new_locked != int(row["human_locked"] or 0):
            updates["human_locked"] = new_locked
    if not updates:
        return "skipped"
    if int(row["human_locked"] or 0) != 0:
        raise MaintenanceError(f"社交事实 #{fact_id} 已加人工锁，拒绝修改")
    if dry_run:
        return "would_apply"
    updates["updated_at_ms"] = ts
    assigns = ", ".join(f"{col}=?" for col in updates)
    if any(k in updates for k in ("text", "quote", "status")):
        purge_source_index_rows(conn, source="social_fact", row_id=fact_id)
    conn.execute(f"UPDATE game_social_facts SET {assigns} WHERE id=?", (*updates.values(), fact_id))  # noqa: S608 列名白名单
    return "applied"


def _op_insert_social_fact(conn: sqlite3.Connection, item: Mapping[str, Any], *, dry_run: bool, ts: int) -> str:
    """幂等新增一条活跃社交事实，可选同时将既有非人工锁事实标记为已被本条取代。"""
    game = str(item.get("game") or "minecraft").strip()
    save_id = str(item.get("save_id") or "").strip()
    save_name = str(item.get("save_name") or "").strip()
    kind = str(item.get("kind") or "").strip()
    text = str(item.get("text") or "").strip()
    quote = str(item.get("quote") or "").strip()
    if not game or not kind or not text:
        raise MaintenanceError("insert_social_fact 缺少必填字段 (game / kind / text)")

    supersedes_raw = item.get("supersedes_id")
    supersedes_id = int(supersedes_raw) if supersedes_raw is not None else None
    old_row: Optional[sqlite3.Row] = None
    if supersedes_id is not None:
        old_row = conn.execute(
            "SELECT id, status, human_locked FROM game_social_facts WHERE id=?",
            (supersedes_id,),
        ).fetchone()
        if old_row is None:
            raise MaintenanceError(f"insert_social_fact 被取代的社交事实 #{supersedes_id} 不存在")

    existing = conn.execute(
        "SELECT id FROM game_social_facts WHERE game=? AND save_id=? AND kind=? AND text=? AND status='active' LIMIT 1",
        (game, save_id, kind, text),
    ).fetchone()
    if existing is not None:
        if old_row is None or str(old_row["status"]) == "superseded":
            return "skipped"

    if old_row is not None and int(old_row["human_locked"] or 0) != 0:
        raise MaintenanceError(f"社交事实 #{supersedes_id} 已加人工锁，拒绝取代")

    if dry_run:
        return "would_apply"

    created_session_id = int(item["created_session_id"]) if item.get("created_session_id") is not None else None
    updated_session_id = (
        int(item["updated_session_id"]) if item.get("updated_session_id") is not None else created_session_id
    )
    evidence_chat_id = int(item["evidence_chat_id"]) if item.get("evidence_chat_id") is not None else None
    evidence_game_chat_id = (
        int(item["evidence_game_chat_id"]) if item.get("evidence_game_chat_id") is not None else None
    )
    human_locked = 1 if bool(item.get("human_locked")) else 0

    if existing is None:
        cur = conn.execute(
            """
            INSERT INTO game_social_facts(
                game, save_id, save_name, kind, text, quote,
                evidence_chat_id, evidence_game_chat_id,
                status, superseded_by, human_locked,
                created_session_id, updated_session_id,
                created_at_ms, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', NULL, ?, ?, ?, ?, ?)
            """,
            (
                game,
                save_id,
                save_name,
                kind,
                text,
                quote,
                evidence_chat_id,
                evidence_game_chat_id,
                human_locked,
                created_session_id,
                updated_session_id,
                ts,
                ts,
            ),
        )
        new_id = int(cur.lastrowid)
    else:
        new_id = int(existing["id"])

    if old_row is not None:
        # 取代走仓储层同一份实现（人工锁双重核验 + 派生索引同步清理），与生产写入路径库状态一致
        superseded = supersede_social_fact_row(
            conn,
            fact_id=int(supersedes_id),  # type: ignore[arg-type]
            superseded_by=new_id,
            updated_session_id=updated_session_id,
            updated_at_ms=ts,
        )
        if not superseded:
            raise MaintenanceError(f"社交事实 #{supersedes_id} 取代未生效（可能已被并行改动）")
    return "applied"


def _op_restore_archive_snapshot_line(
    conn: sqlite3.Connection, item: Mapping[str, Any], *, dry_run: bool, ts: int
) -> str:
    """将既有 archive_lines 条目幂等恢复到指定场次的档案快照末尾/首部（按 MIN(position)-1 插入）。"""
    live_session_id = int(item.get("live_session_id") or 0)
    archive_line_id = int(item.get("archive_line_id") or 0)
    if live_session_id <= 0 or archive_line_id <= 0:
        raise MaintenanceError("restore_archive_snapshot_line 缺少有效的 live_session_id 或 archive_line_id")
    snap = conn.execute(
        "SELECT live_session_id FROM archive_snapshots WHERE live_session_id=?",
        (live_session_id,),
    ).fetchone()
    if snap is None:
        raise MaintenanceError(f"场次 #{live_session_id} 没有档案快照头记录 (archive_snapshots)")
    arch = conn.execute("SELECT id, highlight FROM archive_lines WHERE id=?", (archive_line_id,)).fetchone()
    if arch is None:
        raise MaintenanceError(f"档案行 #{archive_line_id} 不存在，无法恢复进快照")
    existing = conn.execute(
        "SELECT 1 FROM archive_snapshot_lines WHERE live_session_id=? AND archive_line_id=?",
        (live_session_id, archive_line_id),
    ).fetchone()
    if existing is not None:
        return "skipped"
    if dry_run:
        return "would_apply"
    min_row = conn.execute(
        "SELECT MIN(position) AS min_pos FROM archive_snapshot_lines WHERE live_session_id=?",
        (live_session_id,),
    ).fetchone()
    position = (int(min_row["min_pos"]) - 1) if min_row is not None and min_row["min_pos"] is not None else 0
    lasting = 1 if bool(item.get("lasting", False)) else 0
    pinned = 1 if bool(item.get("pinned", True)) else 0
    highlight = (1 if bool(item["highlight"]) else 0) if "highlight" in item else int(arch["highlight"] or 0)
    seen_at_ms = int(item["seen_at_ms"]) if item.get("seen_at_ms") is not None else ts
    conn.execute(
        """
        INSERT INTO archive_snapshot_lines(
            live_session_id, archive_line_id, position, lasting, seen_at_ms, pinned, highlight
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (live_session_id, archive_line_id, position, lasting, seen_at_ms, pinned, highlight),
    )
    return "applied"


def _op_void_commitment(conn: sqlite3.Connection, item: Mapping[str, Any], *, dry_run: bool, ts: int) -> str:
    cid = int(item.get("commitment_id") or item.get("id") or 0)
    row = conn.execute("SELECT id, status FROM commitments WHERE id=?", (cid,)).fetchone()
    if row is None:
        raise MaintenanceError(f"承诺 #{cid} 不存在，无法置 void")
    if str(row["status"]) == "void":
        return "skipped"
    if dry_run:
        return "would_apply"
    close_source = str(item.get("close_source") or "human")
    void_commitment_row(conn, commitment_id=cid, close_source=close_source, updated_at_ms=ts)
    return "applied"


def _op_reopen_commitment(conn: sqlite3.Connection, item: Mapping[str, Any], *, dry_run: bool, ts: int) -> str:
    cid = int(item.get("commitment_id") or item.get("id") or 0)
    row = conn.execute("SELECT id, status FROM commitments WHERE id=?", (cid,)).fetchone()
    if row is None:
        raise MaintenanceError(f"承诺 #{cid} 不存在，无法重开")
    if str(row["status"]) == "open":
        return "skipped"
    if dry_run:
        return "would_apply"
    reopen_commitment_row(conn, commitment_id=cid, updated_at_ms=ts)
    return "applied"


def _op_update_player_interaction(conn: sqlite3.Connection, item: Mapping[str, Any], *, dry_run: bool) -> str:
    iid = int(item.get("interaction_id") or item.get("id") or 0)
    row = conn.execute("SELECT id, fact FROM game_player_interactions WHERE id=?", (iid,)).fetchone()
    if row is None:
        raise MaintenanceError(f"玩家互动 #{iid} 不存在，无法更新")
    new_fact = item.get("fact")
    if not isinstance(new_fact, Mapping):
        raise MaintenanceError(f"update_player_interaction 缺少字典型 fact: #{iid}")
    existing_fact = json.loads(row["fact"] or "{}")
    if existing_fact == dict(new_fact):
        return "skipped"
    if dry_run:
        return "would_apply"
    conn.execute(
        "UPDATE game_player_interactions SET fact=? WHERE id=?",
        (json.dumps(dict(new_fact), ensure_ascii=False), iid),
    )
    return "applied"


def _op_delete_player_interaction(conn: sqlite3.Connection, item: Mapping[str, Any], *, dry_run: bool) -> str:
    iid = int(item.get("interaction_id") or item.get("id") or 0)
    row = conn.execute("SELECT id FROM game_player_interactions WHERE id=?", (iid,)).fetchone()
    if row is None:
        return "skipped"
    if dry_run:
        return "would_apply"
    conn.execute("DELETE FROM game_player_interactions WHERE id=?", (iid,))
    return "applied"


def _op_update_session_overview(conn: sqlite3.Connection, item: Mapping[str, Any], *, dry_run: bool, ts: int) -> str:
    sid = int(item.get("live_session_id") or item.get("session_id") or item.get("id") or 0)
    row = conn.execute("SELECT id, overview FROM live_sessions WHERE id=?", (sid,)).fetchone()
    if row is None:
        raise MaintenanceError(f"场次 #{sid} 不存在，无法更新概览")
    overview = str(item.get("overview") or "").strip()
    if not overview:
        raise MaintenanceError(f"update_session_overview 概览为空: #{sid}")
    if str(row["overview"] or "").strip() == overview:
        return "skipped"
    if dry_run:
        return "would_apply"
    update_live_session_overview_row(conn, live_session_id=sid, overview=overview, updated_at_ms=ts)
    return "applied"


def _op_patch_work_docs(conn: sqlite3.Connection, item: Mapping[str, Any], *, dry_run: bool, ts: int) -> str:
    game = str(item.get("game") or "minecraft").strip()
    save_id = str(item.get("save_id") or "").strip()
    if not save_id:
        raise MaintenanceError("patch_work_docs 缺少 save_id")
    row = conn.execute(
        "SELECT notebook, todos FROM game_work_docs WHERE game=? AND save_id=?",
        (game, save_id),
    ).fetchone()
    if row is None:
        raise MaintenanceError(f"找不到工作文档 (game={game}, save_id={save_id})")

    notebook = str(row["notebook"] or "")
    new_notebook = notebook
    for rep in item.get("notebook_replacements") or ():
        if isinstance(rep, Mapping) and "old" in rep and "new" in rep:
            new_notebook = new_notebook.replace(str(rep["old"]), str(rep["new"]))

    raw_todos = json.loads(row["todos"] or "[]")
    current_todos = [
        {"content": str(t.get("content", "")), "status": str(t.get("status", "pending"))}
        for t in (raw_todos if isinstance(raw_todos, list) else [])
        if isinstance(t, Mapping)
    ]
    substrings = [str(s) for s in (item.get("remove_todo_substrings") or ()) if str(s)]
    new_todos = [t for t in current_todos if not any(sub in t["content"] for sub in substrings)]

    current_todos_json = json.dumps(current_todos, ensure_ascii=False, separators=(",", ":"))
    new_todos_json = json.dumps(new_todos, ensure_ascii=False, separators=(",", ":"))
    if new_notebook == notebook and new_todos_json == current_todos_json:
        return "skipped"
    if dry_run:
        return "would_apply"
    conn.execute(
        "UPDATE game_work_docs SET notebook=?, todos=?, updated_at_ms=? WHERE game=? AND save_id=?",
        (new_notebook, new_todos_json, ts, game, save_id),
    )
    return "applied"


def apply_maintenance_plan(
    db_path: Path,
    plan: Sequence[Mapping[str, Any]],
    *,
    dry_run: bool = False,
    clock: Callable[[], int] = now_ms,
) -> Dict[str, Any]:
    """按顺序幂等应用或预演运维方案列表，返回包含计数与每步状态的摘要字典。"""
    ts = int(clock())
    planned_viewers: set[Tuple[str, str, str, str]] = set()
    details: List[Dict[str, Any]] = []
    applied = 0
    skipped = 0

    conn = _open_readonly(db_path) if dry_run else _open_readwrite(db_path)
    try:
        if dry_run:
            statuses = _execute_steps(conn, plan, dry_run=True, ts=ts, planned_viewers=planned_viewers)
        else:
            with conn:
                statuses = _execute_steps(conn, plan, dry_run=False, ts=ts, planned_viewers=planned_viewers)
        for idx, (step, status) in enumerate(zip(plan, statuses, strict=True)):
            if status in ("applied", "would_apply"):
                applied += 1
            else:
                skipped += 1
            details.append({"index": idx, "op": str(step.get("op") or ""), "status": status})
    finally:
        conn.close()
    return {"dry_run": dry_run, "applied": applied, "skipped": skipped, "details": details}


def _execute_steps(
    conn: sqlite3.Connection,
    plan: Sequence[Mapping[str, Any]],
    *,
    dry_run: bool,
    ts: int,
    planned_viewers: set[Tuple[str, str, str, str]],
) -> List[str]:
    results: List[str] = []
    for item in plan:
        op = str(item.get("op") or "").strip()
        if op == "ensure_viewer":
            results.append(_op_ensure_viewer(conn, item, dry_run=dry_run, ts=ts, planned_viewers=planned_viewers))
        elif op == "link_viewer_player":
            results.append(_op_link_viewer_player(conn, item, dry_run=dry_run, ts=ts, planned_viewers=planned_viewers))
        elif op == "set_player_aliases":
            results.append(_op_set_player_aliases(conn, item, dry_run=dry_run))
        elif op == "delete_archive_line":
            results.append(_op_delete_archive_line(conn, item, dry_run=dry_run))
        elif op == "update_archive_line":
            results.append(_op_update_archive_line(conn, item, dry_run=dry_run))
        elif op == "delete_social_fact":
            results.append(_op_delete_social_fact(conn, item, dry_run=dry_run))
        elif op == "update_social_fact":
            results.append(_op_update_social_fact(conn, item, dry_run=dry_run, ts=ts))
        elif op == "restore_social_fact":
            results.append(_op_restore_social_fact(conn, item, dry_run=dry_run))
        elif op == "supersede_social_fact":
            results.append(_op_supersede_social_fact(conn, item, dry_run=dry_run, ts=ts))
        elif op == "insert_social_fact":
            results.append(_op_insert_social_fact(conn, item, dry_run=dry_run, ts=ts))
        elif op == "restore_archive_snapshot_line":
            results.append(_op_restore_archive_snapshot_line(conn, item, dry_run=dry_run, ts=ts))
        elif op == "void_commitment":
            results.append(_op_void_commitment(conn, item, dry_run=dry_run, ts=ts))
        elif op == "reopen_commitment":
            results.append(_op_reopen_commitment(conn, item, dry_run=dry_run, ts=ts))
        elif op == "update_player_interaction":
            results.append(_op_update_player_interaction(conn, item, dry_run=dry_run))
        elif op == "delete_player_interaction":
            results.append(_op_delete_player_interaction(conn, item, dry_run=dry_run))
        elif op == "update_session_overview":
            results.append(_op_update_session_overview(conn, item, dry_run=dry_run, ts=ts))
        elif op == "patch_work_docs":
            results.append(_op_patch_work_docs(conn, item, dry_run=dry_run, ts=ts))
        else:
            raise MaintenanceError(f"未知维护操作: {op!r}")
    return results


def main(argv: Optional[Sequence[str]] = None) -> int:
    """命令行入口：校验文件存在并应用或预演 JSON 修复方案。"""
    args = _parse_args(argv)
    db_path = Path(args.db)
    plan_path = Path(args.apply_plan)
    if not db_path.exists():
        logger.error(f"数据库文件不存在: {db_path}")
        return 2
    if not plan_path.exists():
        logger.error(f"方案文件不存在: {plan_path}")
        return 2
    try:
        raw_plan = json.loads(plan_path.read_text(encoding="utf-8"))
        plan = raw_plan.get("operations") if isinstance(raw_plan, Mapping) else raw_plan
        if not isinstance(plan, list):
            raise MaintenanceError("方案文件必须是 JSON 列表，或含 operations 列表的对象")
        summary = apply_maintenance_plan(db_path, plan, dry_run=bool(args.dry_run))
    except (OSError, ValueError, MaintenanceError, sqlite3.Error) as exc:
        logger.error(f"执行运维方案失败: {exc}", exc=True)
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
