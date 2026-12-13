"""「Maigo 同步」页同步内容的读取与服务组合。

出账（推给 MaiGO 的内容）以回填断点文件为本地事实源：解析其中"已完成 ID 集合"，
回查本地 SQLite（只读）取原文展示；选材与格式化复用 ``selection.py``，与回填
实际推送的内容逐字一致。签入载荷与直播期收到的内容以旁路留档文件为事实源
（``sync_log.py``，只覆盖留档上线之后的同步）。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from src.modules.logging import get_logger
from src.modules.maigo_sync.backfill import read_backfill_state
from src.modules.maigo_sync.checkin_payload import format_interaction_fact
from src.modules.maigo_sync.selection import (
    L1_ARCHIVE_KEY_PREFIX,
    L1_COMMITMENT_KEY_PREFIX,
    L1_SUMMARY_KEY_PREFIX,
    clean_text,
    collect_l0_session_records,
    format_creature_record,
    format_work_doc_record,
    l1_archive_key,
    l1_commitment_key,
    l1_summary_key,
    list_tables,
    load_known_viewer_names,
    parse_l1_key_id,
    parse_world_key,
    row_val,
    table_columns,
    WorldKeyParts,
)
from src.modules.maigo_sync.sync_log import CheckinSentLog, ReceivedItemLog

__all__ = ["MaigoSyncContentService", "SyncedContentReader"]

logger = get_logger("MaiGOSyncedContent")

_MAX_LIMIT = 200
_MISSING_TEXT = "本地记录已不在，无法展示推送时的原文"


def _page_of(items: List[Any], limit: int, offset: int) -> List[Any]:
    return items[max(0, offset) : max(0, offset) + max(0, limit)]


class SyncedContentReader:
    """按回填断点枚举已推给 MaiGO 的内容，并从本地库（只读连接）回查原文。"""

    def __init__(self, *, db_path: Path, state_path: Path) -> None:
        self._db_path = Path(db_path)
        self._state_path = Path(state_path)

    # ---- L1 主线事件（档案行 / 公开承诺 / 旧库分段实录回退）----

    def list_l1_entries(self, *, limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        entries = self._resolve_l1_entries()
        entries.sort(key=lambda item: (int(item["occurred_at_ms"]), item["idempotency_key"]), reverse=True)
        return {"items": _page_of(entries, limit, offset), "total": len(entries)}

    def _resolve_l1_entries(self) -> List[Dict[str, Any]]:
        state = read_backfill_state(self._state_path)
        keys: Set[str] = set(state["completed_l1_keys"])
        # 早期断点文件可能只记了承诺编号集合，其幂等键一并并入
        for cid in state["completed_commitments"]:
            keys.add(l1_commitment_key(int(cid)))

        archive_ids: List[int] = []
        commitment_ids: List[int] = []
        summary_ids: List[int] = []
        for key in keys:
            row_id = parse_l1_key_id(key, L1_ARCHIVE_KEY_PREFIX)
            if row_id is not None:
                archive_ids.append(row_id)
                continue
            cid = parse_l1_key_id(key, L1_COMMITMENT_KEY_PREFIX)
            if cid is not None:
                commitment_ids.append(cid)
                continue
            tid = parse_l1_key_id(key, L1_SUMMARY_KEY_PREFIX)
            if tid is not None:
                summary_ids.append(tid)

        conn = self._connect()
        try:
            tables = list_tables(conn)
            archive_rows = self._rows_by_ids(conn, "archive_lines", archive_ids) if archive_ids else {}
            commitment_rows = self._rows_by_ids(conn, "commitments", commitment_ids) if commitment_ids else {}
            summary_rows = self._rows_by_ids(conn, "timeline_summary", summary_ids) if summary_ids else {}
            sessions = self._sessions_by_id(
                conn, tables, self._collect_sids(archive_rows, commitment_rows, summary_rows)
            )

            entries: List[Dict[str, Any]] = []
            entries.extend(self._archive_entries(sorted(set(archive_ids)), archive_rows, sessions))
            entries.extend(self._commitment_entries(sorted(set(commitment_ids)), commitment_rows))
            entries.extend(self._summary_entries(sorted(set(summary_ids)), summary_rows))
            return entries
        finally:
            conn.close()

    def _archive_entries(
        self,
        ids: List[int],
        rows: Dict[int, sqlite3.Row],
        sessions: Dict[int, Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        for row_id in ids:
            key = l1_archive_key(row_id)
            row = rows.get(row_id)
            if row is None:
                items.append(self._missing_item(key, "milestone", source="archive_line"))
                continue
            cols = set(row.keys())
            sid = int(row["live_session_id"])
            started = sessions.get(sid, {}).get("started_at_ms", 0)
            items.append(
                {
                    "idempotency_key": key,
                    "source": "archive_line",
                    "kind": "milestone",
                    "occurred_at_ms": int(row_val(row, cols, "created_at_ms") or started),
                    "summary": clean_text(row_val(row, cols, "text"), max_len=360),
                    "verbatim": clean_text(row_val(row, cols, "quote"), max_len=1000),
                    "save_id": str(row_val(row, cols, "save_id") or "").strip() or None,
                    "live_session_id": sid,
                    "highlight": bool(row_val(row, cols, "highlight", False)),
                    "missing": False,
                }
            )
        return items

    def _commitment_entries(self, ids: List[int], rows: Dict[int, sqlite3.Row]) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        for cid in ids:
            key = l1_commitment_key(cid)
            row = rows.get(cid)
            if row is None:
                items.append(self._missing_item(key, "promise_update", source="commitment"))
                continue
            cols = set(row.keys())
            status = str(row_val(row, cols, "status") or "open").strip().lower()
            if status not in ("open", "closed", "void"):
                status = "open"
            csid = row_val(row, cols, "created_session_id")
            items.append(
                {
                    "idempotency_key": key,
                    "source": "commitment",
                    "kind": "promise_update",
                    "occurred_at_ms": int(
                        row_val(row, cols, "updated_at_ms") or row_val(row, cols, "created_at_ms") or 0
                    ),
                    "summary": clean_text(row_val(row, cols, "what"), max_len=320),
                    "verbatim": clean_text(
                        row_val(row, cols, "close_quote") or row_val(row, cols, "quote"), max_len=1000
                    ),
                    "save_id": str(row_val(row, cols, "save_id") or "").strip() or None,
                    "live_session_id": int(csid) if csid is not None else None,
                    "promise_action": status,
                    "missing": False,
                }
            )
        return items

    def _summary_entries(self, ids: List[int], rows: Dict[int, sqlite3.Row]) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        for tid in ids:
            key = l1_summary_key(tid)
            row = rows.get(tid)
            if row is None:
                items.append(self._missing_item(key, "milestone", source="timeline_summary"))
                continue
            cols = set(row.keys())
            sid = int(row["live_session_id"])
            items.append(
                {
                    "idempotency_key": key,
                    "source": "timeline_summary",
                    "kind": "milestone",
                    "occurred_at_ms": int(row_val(row, cols, "end_ms") or row_val(row, cols, "start_ms") or 0),
                    "summary": clean_text(row_val(row, cols, "summary"), max_len=360),
                    "verbatim": "",
                    "save_id": None,
                    "live_session_id": sid,
                    "missing": False,
                }
            )
        return items

    # ---- L0 原件书库 ----

    def list_l0_sessions(self, *, limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        state = read_backfill_state(self._state_path)
        sids = sorted(state["completed_archive_sessions"], reverse=True)
        page_sids = _page_of(sids, limit, offset)
        conn = self._connect()
        try:
            tables = list_tables(conn)
            sessions = self._sessions_by_id(conn, tables, set(page_sids))
            record_counts = self._l0_record_counts(conn, tables, set(page_sids))
        finally:
            conn.close()
        items = []
        for sid in page_sids:
            item = sessions.get(sid) or self._missing_session(sid)
            item["record_count"] = record_counts.get(sid, 0)
            items.append(item)
        return {"items": items, "total": len(sids)}

    def _l0_record_counts(self, conn: sqlite3.Connection, tables: Set[str], sids: Set[int]) -> Dict[int, int]:
        """按场统计 L0 原件明细条数（前端左列与右栏头的同口径计数依据）。

        计数与单场明细读完全同源：对每场跑一遍 ``selection.collect_l0_session_records``
        （与浏览视图同一个构建器，含噪声过滤、台词长度过滤与超量截断），
        计数等于点开该场实际渲染的条数。代价是本页每场跑一遍选材——页面只在
        手动刷新时请求，场次总量与单页规模内成本可接受。
        """
        counts: Dict[int, int] = {sid: 0 for sid in sids}
        if not sids:
            return counts
        viewer_names = load_known_viewer_names(conn, tables)
        for sid in sids:
            meta = self._session_meta(conn, tables, sid)
            records, _ = collect_l0_session_records(conn, sid, meta, viewer_names, tables)
            counts[sid] = len(records)
        return counts

    def list_l0_records(self, live_session_id: int) -> Dict[str, Any]:
        state = read_backfill_state(self._state_path)
        sid = int(live_session_id)
        if sid not in state["completed_archive_sessions"]:
            return {"session": None, "records": [], "total": 0, "in_backfill": False}
        conn = self._connect()
        try:
            tables = list_tables(conn)
            meta = self._session_meta(conn, tables, sid)
            viewer_names = load_known_viewer_names(conn, tables)
            records, _ = collect_l0_session_records(conn, sid, meta, viewer_names, tables)
        finally:
            conn.close()
        records.sort(key=lambda item: int(item["occurred_at_ms"]))
        return {"session": meta, "records": records, "total": len(records), "in_backfill": True}

    # ---- L2 实体关系图谱 ----

    def list_l2_entries(self, *, limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        state = read_backfill_state(self._state_path)
        inter_ids = sorted(state["completed_knowledge_interactions"], reverse=True)
        sf_ids = sorted(state["completed_social_facts"], reverse=True)
        world_items = self._resolve_world_items(state["completed_world_keys"])
        world_items.sort(key=lambda item: int(item["occurred_at_ms"]), reverse=True)

        conn = self._connect()
        try:
            interactions = self._interaction_page(conn, _page_of(inter_ids, limit, offset))
            social_facts = self._social_fact_page(conn, _page_of(sf_ids, limit, offset))
        finally:
            conn.close()
        return {
            "interactions": {"items": interactions, "total": len(inter_ids)},
            "social_facts": {"items": social_facts, "total": len(sf_ids)},
            "world": {"items": _page_of(world_items, limit, offset), "total": len(world_items)},
        }

    def _resolve_world_items(self, world_keys: Set[str]) -> List[Dict[str, Any]]:
        parsed: List[WorldKeyParts] = []
        for wkey in world_keys:
            parts = parse_world_key(wkey)
            if parts is not None:
                parsed.append(parts)

        conn = self._connect()
        try:
            items: List[Dict[str, Any]] = []
            tables = list_tables(conn)
            for parts in parsed:
                item = self._world_item(
                    conn, tables, parts.kind, parts.game, parts.primary, parts.secondary, parts.updated_ms
                )
                if item is not None:
                    items.append(item)
            return items
        finally:
            conn.close()

    def _world_item(
        self,
        conn: sqlite3.Connection,
        tables: Set[str],
        kind_name: str,
        game: str,
        save_or_creature: str,
        secondary: str,
        updated_ms: int,
    ) -> Optional[Dict[str, Any]]:
        """按世界键回查原行并复用回填的记录拼装；行已更新/删除时给占位条目。"""
        if kind_name == "workdoc":
            if "game_work_docs" not in tables:
                return None
            row = conn.execute(
                "SELECT * FROM game_work_docs WHERE game = ? AND save_id = ? AND updated_at_ms = ?",
                (game, save_or_creature, updated_ms),
            ).fetchone()
            if row is None:
                return self._missing_world_item("work_doc", game, save_or_creature, updated_ms)
            cols = table_columns(conn, "game_work_docs")
            record = format_work_doc_record(row, cols, game=game, save_id=save_or_creature, updated_ms=updated_ms)
            return record or self._missing_world_item("work_doc", game, save_or_creature, updated_ms)
        if "game_creatures" not in tables:
            return None
        row = conn.execute(
            "SELECT * FROM game_creatures WHERE game = ? AND world_key = ? AND creature_key = ? AND updated_at_ms = ?",
            (game, save_or_creature, secondary, updated_ms),
        ).fetchone()
        if row is None:
            return self._missing_world_item("creature", game, save_or_creature, updated_ms)
        cols = table_columns(conn, "game_creatures")
        record = format_creature_record(
            row,
            cols,
            game=game,
            world_key=save_or_creature,
            creature_key=secondary,
            updated_ms=updated_ms,
        )
        return record or self._missing_world_item("creature", game, save_or_creature, updated_ms)

    def _interaction_page(self, conn: sqlite3.Connection, ids: List[int]) -> List[Dict[str, Any]]:
        if not ids:
            return []
        ph = ",".join("?" for _ in ids)
        rows = conn.execute(
            "SELECT i.*, p.game AS p_game, p.uuid AS p_uuid, p.name AS p_name, "
            "p.forget_requested_at_ms AS p_forget "
            "FROM game_player_interactions i JOIN game_players p ON i.player_id = p.id "
            f"WHERE i.id IN ({ph})",
            tuple(ids),
        ).fetchall()
        by_id = {int(r["id"]): r for r in rows}
        items: List[Dict[str, Any]] = []
        for inter_id in ids:  # 按 id 倒序逐个取，保持与场次清单一致的翻页顺序
            row = by_id.get(inter_id)
            if row is None:
                continue
            if row["p_forget"] is not None:  # 推送后才申请遗忘的玩家，展示面同样隐藏
                continue
            cols = set(row.keys())
            name = clean_text(row["p_name"] or "玩家", max_len=48)
            kind = str(row_val(row, cols, "kind") or "interaction").strip()
            items.append(
                {
                    "interaction_id": inter_id,
                    "live_session_id": int(row["live_session_id"]),
                    "player_name": name,
                    "game": str(row["p_game"] or "minecraft").strip() or "minecraft",
                    "kind": kind,
                    "fact_text": format_interaction_fact(name, kind, row_val(row, cols, "fact")),
                    "occurred_at_ms": int(row_val(row, cols, "at_ms") or 0),
                    "save_id": str(row_val(row, cols, "save_id") or "").strip() or None,
                    "missing": False,
                }
            )
        return items

    def _social_fact_page(self, conn: sqlite3.Connection, ids: List[int]) -> List[Dict[str, Any]]:
        if not ids:
            return []
        ph = ",".join("?" for _ in ids)
        rows = conn.execute(f"SELECT * FROM game_social_facts WHERE id IN ({ph})", tuple(ids)).fetchall()
        by_id = {int(r["id"]): r for r in rows}
        items: List[Dict[str, Any]] = []
        for fid in ids:
            row = by_id.get(fid)
            if row is None:
                items.append(
                    {
                        "fact_id": fid,
                        "missing": True,
                        "text": _MISSING_TEXT,
                        "occurred_at_ms": 0,
                    }
                )
                continue
            cols = set(row.keys())
            save_id = str(row_val(row, cols, "save_id") or "").strip() or None
            items.append(
                {
                    "fact_id": fid,
                    "game": str(row_val(row, cols, "game") or "minecraft").strip() or "minecraft",
                    "save_id": save_id,
                    "save_name": clean_text(row_val(row, cols, "save_name"), max_len=80) or save_id,
                    "kind": str(row_val(row, cols, "kind") or "social_fact").strip(),
                    "text": clean_text(row_val(row, cols, "text"), max_len=800),
                    "quote": clean_text(row_val(row, cols, "quote"), max_len=600),
                    "status": str(row_val(row, cols, "status") or "").strip(),
                    "occurred_at_ms": int(
                        row_val(row, cols, "updated_at_ms") or row_val(row, cols, "created_at_ms") or 0
                    ),
                    "missing": False,
                }
            )
        return items

    # ---- 公共查询辅助 ----

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(f"file:{self._db_path.resolve().as_posix()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _rows_by_ids(conn: sqlite3.Connection, table: str, ids: List[int]) -> Dict[int, sqlite3.Row]:
        rows: Dict[int, sqlite3.Row] = {}
        for idx in range(0, len(ids), 500):
            chunk = ids[idx : idx + 500]
            ph = ",".join("?" for _ in chunk)
            for row in conn.execute(f"SELECT * FROM [{table}] WHERE id IN ({ph})", tuple(chunk)):
                rows[int(row["id"])] = row
        return rows

    @staticmethod
    def _collect_sids(
        archive_rows: Dict[int, sqlite3.Row],
        commitment_rows: Dict[int, sqlite3.Row],
        summary_rows: Dict[int, sqlite3.Row],
    ) -> Set[int]:
        sids: Set[int] = set()
        for row in archive_rows.values():
            sids.add(int(row["live_session_id"]))
        for row in commitment_rows.values():
            csid = row["created_session_id"] if "created_session_id" in row.keys() else None
            if csid is not None:
                sids.add(int(csid))
        for row in summary_rows.values():
            sids.add(int(row["live_session_id"]))
        return sids

    def _sessions_by_id(self, conn: sqlite3.Connection, tables: Set[str], sids: Set[int]) -> Dict[int, Dict[str, Any]]:
        if not sids or "live_sessions" not in tables:
            return {}
        ph = ",".join("?" for _ in sids)
        cols = table_columns(conn, "live_sessions")
        sessions: Dict[int, Dict[str, Any]] = {}
        for row in conn.execute(f"SELECT * FROM live_sessions WHERE id IN ({ph})", tuple(sids)):
            sessions[int(row["id"])] = {
                "id": int(row["id"]),
                "title": clean_text(row_val(row, cols, "title"), max_len=200),
                "platform": str(row_val(row, cols, "platform") or "bilibili").strip() or "bilibili",
                "started_at_ms": int(row_val(row, cols, "started_at_ms") or 0),
                "ended_at_ms": (
                    int(row_val(row, cols, "ended_at_ms")) if row_val(row, cols, "ended_at_ms") is not None else None
                ),
            }
        return sessions

    def _session_meta(self, conn: sqlite3.Connection, tables: Set[str], sid: int) -> Dict[str, Any]:
        """单场元数据（L0 明细头）；场次行已不在时给最小占位，保证台账键仍可读。"""
        sessions = self._sessions_by_id(conn, tables, {sid})
        if sid in sessions:
            return sessions[sid]
        return {"id": sid, "title": f"场次 {sid}", "platform": "", "started_at_ms": 0, "ended_at_ms": None}

    @staticmethod
    def _missing_item(key: str, kind: str, *, source: str) -> Dict[str, Any]:
        return {
            "idempotency_key": key,
            "source": source,
            "kind": kind,
            "occurred_at_ms": 0,
            "summary": _MISSING_TEXT,
            "verbatim": "",
            "save_id": None,
            "live_session_id": None,
            "missing": True,
        }

    @staticmethod
    def _missing_session(sid: int) -> Dict[str, Any]:
        return {
            "id": sid,
            "title": f"场次 {sid}（本地记录已不在）",
            "platform": "",
            "started_at_ms": 0,
            "ended_at_ms": None,
            "record_count": 0,
        }

    @staticmethod
    def _missing_world_item(record_type: str, game: str, key_part: str, updated_ms: int) -> Dict[str, Any]:
        return {
            "idempotency_key": f"backfill-{record_type}:{game}:{key_part}:{updated_ms}",
            "record_type": record_type,
            "occurred_at_ms": updated_ms,
            "title": "存档工作笔记（已更新）" if record_type == "work_doc" else "同伴名册（已更新）",
            "content": _MISSING_TEXT,
            "save_id": key_part if record_type == "work_doc" else None,
            "metadata": {"game": game},
            "missing": True,
        }


@dataclass
class MaigoSyncContentService:
    """同步内容页签的读取服务组合：出账读取器 + 签入留档 + 接收留档。"""

    reader: SyncedContentReader
    checkin_sent_log: CheckinSentLog
    received_log: ReceivedItemLog

    def list_checkins(self, *, limit: int = 20, offset: int = 0) -> Dict[str, Any]:
        records = self.checkin_sent_log.read_all()
        records.reverse()  # 追加序即时序，展示最近签出在前
        items = [self._checkin_summary(item) for item in records]
        return {"items": _page_of(items, limit, offset), "total": len(items)}

    def get_checkin(self, live_session_id: int) -> Optional[Dict[str, Any]]:
        for item in self.checkin_sent_log.read_all():
            if int(item.get("live_session_id") or 0) == int(live_session_id):
                return item
        return None

    def list_received(self, *, limit: int = 50, offset: int = 0, kind: str = "") -> Dict[str, Any]:
        records = self.received_log.read_all()
        if kind:
            records = [item for item in records if str(item.get("kind") or "") == kind]
        records.reverse()
        return {"items": _page_of(records, limit, offset), "total": len(records)}

    @staticmethod
    def _checkin_summary(item: Dict[str, Any]) -> Dict[str, Any]:
        payload = item.get("payload")
        payload = payload if isinstance(payload, dict) else {}
        return {
            "live_session_id": int(item.get("live_session_id") or 0),
            "title": str(item.get("title") or ""),
            "checkout_id": str(item.get("checkout_id") or ""),
            "sent_at_ms": int(item.get("sent_at_ms") or 0),
            "discarded": bool(item.get("discarded")),
            "archive_line_count": len(payload.get("archive_lines") or ()),
            "record_count": len(payload.get("archive_records") or ()),
            "promise_count": len(payload.get("promises") or ()),
            "interaction_count": len(payload.get("interactions") or ()),
            "social_fact_count": len(payload.get("social_facts") or ()),
        }
