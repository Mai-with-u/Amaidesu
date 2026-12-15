"""「Maigo 同步」页同步内容的读取与服务组合。

推发（推给 MaiGO 的内容）以回填断点文件为本地事实源：解析其中"已完成 ID 集合"，
回查本地 SQLite（只读）取原文展示；选材与格式化复用 ``selection.py``，与回填
实际推送的内容逐字一致。签入载荷与直播期收到的内容以旁路留档文件为事实源
（``sync_log.py``，只覆盖留档上线之后的同步）。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from pydantic import BaseModel, Field

from src.modules.logging import get_logger
from src.modules.maigo_sync.backfill import open_readonly_connection, read_backfill_state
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

__all__ = [
    "MaigoL0SessionItem",
    "MaigoL2InteractionItem",
    "MaigoL2SocialFactItem",
    "MaigoPushedL1Item",
    "MaigoSyncContentService",
    "MaigoWorldRecordItem",
    "SyncedContentReader",
]

logger = get_logger("MaiGOSyncedContent")

_MAX_LIMIT = 200
_MISSING_TEXT = "本地记录已不在，无法展示推送时的原文"


class MaigoPushedL1Item(BaseModel):
    """一条已推给 MaiGO 的 L1 主线事件（按断点键回查本地原行）。

    ``missing=True`` 表示本地原行已不在、只能展示占位说明，此时除
    ``idempotency_key`` / ``source`` / ``kind`` / ``summary``（占位文案）外均取缺省值。
    """

    idempotency_key: str = Field(..., description="回填事件幂等键（断点集合的键）")
    source: str = Field(default="", description="来源（archive_line / commitment / timeline_summary）")
    kind: str = Field(default="", description="事件类型（milestone / promise_update）")
    occurred_at_ms: int = Field(default=0, description="事件发生时刻（Unix 毫秒）")
    summary: str = Field(default="", description="事件摘要（与推送给 MaiGO 的 summary 一致）")
    verbatim: str = Field(default="", description="原文引用（与推送的 verbatim 一致）")
    save_id: Optional[str] = Field(default=None, description="关联游戏存档标识")
    live_session_id: Optional[int] = Field(default=None, description="归属场次；承诺类可为空")
    highlight: bool = Field(default=False, description="是否高亮档案行")
    promise_action: Optional[str] = Field(default=None, description="承诺动作（open/closed/void；仅承诺类）")
    missing: bool = Field(default=False, description="本地原行已不在，无法展示原文")

    @classmethod
    def missing_placeholder(cls, *, key: str, kind: str, source: str) -> "MaigoPushedL1Item":
        """本地原行已不在时的占位条目：保留键与来源，说明文案顶替摘要。"""
        return cls(idempotency_key=key, source=source, kind=kind, summary=_MISSING_TEXT, missing=True)


class MaigoL0SessionItem(BaseModel):
    """一场已回填进 L0 原件书库的直播场次。

    本地场次行已不在时没有 ``missing`` 判别字段（对外契约如此）：占位场次以
    标题后缀「（本地记录已不在）」表达缺失。
    """

    id: int = Field(..., description="本地场次主键")
    title: str = Field(default="", description="场次标题")
    platform: str = Field(default="", description="直播平台")
    started_at_ms: int = Field(default=0, description="开播时刻（Unix 毫秒）")
    ended_at_ms: Optional[int] = Field(default=None, description="收播时刻（Unix 毫秒）")
    record_count: int = Field(default=0, description="该场 L0 原件明细条数（四表合计）")

    @classmethod
    def missing_placeholder(cls, sid: int) -> "MaigoL0SessionItem":
        """本地场次行已不在时的占位场次：标题带缺失说明，其余字段取缺省值。"""
        return cls(id=sid, title=f"场次 {sid}（本地记录已不在）")


class MaigoL2InteractionItem(BaseModel):
    """一条已回填的玩家互动（L2 图谱关系）。"""

    interaction_id: int = Field(..., description="本地互动记录主键")
    live_session_id: int = Field(default=0, description="归属场次")
    player_name: str = Field(default="", description="玩家显示名")
    game: str = Field(default="", description="游戏名")
    kind: str = Field(default="", description="互动类型")
    fact_text: str = Field(default="", description="可读事实句（与推送一致）")
    occurred_at_ms: int = Field(default=0, description="发生时刻（Unix 毫秒）")
    save_id: Optional[str] = Field(default=None, description="关联游戏存档标识")
    missing: bool = Field(default=False, description="本地原行已不在或已申请遗忘，无法展示")


class MaigoL2SocialFactItem(BaseModel):
    """一条已回填的现行社交事实。"""

    fact_id: int = Field(..., description="本地社交事实主键")
    game: str = Field(default="", description="游戏名")
    save_id: Optional[str] = Field(default=None, description="关联游戏存档标识")
    save_name: str = Field(default="", description="存档显示名")
    kind: str = Field(default="", description="事实类别")
    text: str = Field(default="", description="事实内容")
    quote: str = Field(default="", description="原文引用")
    status: str = Field(default="", description="当前状态（推送时为 active；此后可能已变化）")
    occurred_at_ms: int = Field(default=0, description="最后更新时刻（Unix 毫秒）")
    missing: bool = Field(default=False, description="本地原行已不在，无法展示原文")

    @classmethod
    def missing_placeholder(cls, fact_id: int) -> "MaigoL2SocialFactItem":
        """本地原行已不在时的占位条目：说明文案顶替事实内容。"""
        return cls(fact_id=fact_id, text=_MISSING_TEXT, missing=True)


class MaigoWorldRecordItem(BaseModel):
    """一条已回填的世界笔记或同伴名册记录。"""

    idempotency_key: str = Field(default="", description="记录幂等键")
    record_type: str = Field(default="", description="记录类型（work_doc / creature）")
    occurred_at_ms: int = Field(default=0, description="内容更新时刻（Unix 毫秒）")
    title: str = Field(default="", description="标题")
    content: str = Field(default="", description="内容")
    save_id: Optional[str] = Field(default=None, description="关联游戏存档/世界标识")
    metadata: Dict[str, Any] = Field(default_factory=dict, description="附加元数据")
    missing: bool = Field(default=False, description="该版本已被更新覆盖或删除，无法展示推送时原文")

    @classmethod
    def missing_placeholder(cls, record_type: str, game: str, key_part: str, updated_ms: int) -> "MaigoWorldRecordItem":
        """断点键匹配不到行时的占位条目：幂等键由断点键拼出，说明文案顶替内容。"""
        return cls(
            idempotency_key=f"backfill-{record_type}:{game}:{key_part}:{updated_ms}",
            record_type=record_type,
            occurred_at_ms=updated_ms,
            title="存档工作笔记（已更新）" if record_type == "work_doc" else "同伴名册（已更新）",
            content=_MISSING_TEXT,
            save_id=key_part if record_type == "work_doc" else None,
            metadata={"game": game},
            missing=True,
        )


def _page_of(items: List[Any], limit: int, offset: int) -> List[Any]:
    return items[max(0, offset) : max(0, offset) + max(0, limit)]


class SyncedContentReader:
    """按回填断点枚举已推给 MaiGO 的内容，并从本地库（只读连接）回查原文。"""

    def __init__(self, *, db_path: Path, state_path: Path) -> None:
        self._db_path = Path(db_path)
        self._state_path = Path(state_path)

    # ---- L1 主线事件（档案行 / 公开承诺 / 旧库分段实录回退）----

    def list_l1_entries(self, *, limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        """两阶段真分页：先轻扫排序键定页，再只对页内 id 全列水合（翻页代价与页码无关）。

        轻扫阶段每表只取排序所需列，occurred_at_ms 推导口径与水合构建函数逐字段一致；
        页内行缺失时仍走原有 missing 占位构建，条目顺序按 ``(occurred_at_ms, idempotency_key)``
        降序，与全量解析后整体排序的结果一致（幂等键唯一，排序无并列歧义）。
        """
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
            ranked = self._rank_l1_keys(conn, tables, archive_ids, commitment_ids, summary_ids)
            ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
            total = len(ranked)
            page = _page_of(ranked, limit, offset)

            # 水合阶段只处理本页 id：全列取行 + 归属场次元数据
            page_archive = sorted({item[2] for item in page if item[3] == "archive_line"})
            page_commitment = sorted({item[2] for item in page if item[3] == "commitment"})
            page_summary = sorted({item[2] for item in page if item[3] == "timeline_summary"})
            archive_rows = self._rows_by_ids(conn, "archive_lines", page_archive) if page_archive else {}
            commitment_rows = self._rows_by_ids(conn, "commitments", page_commitment) if page_commitment else {}
            summary_rows = self._rows_by_ids(conn, "timeline_summary", page_summary) if page_summary else {}
            sessions = self._sessions_by_id(
                conn, tables, self._collect_sids(archive_rows, commitment_rows, summary_rows)
            )

            entries: List[MaigoPushedL1Item] = []
            entries.extend(self._archive_entries(page_archive, archive_rows, sessions))
            entries.extend(self._commitment_entries(page_commitment, commitment_rows))
            entries.extend(self._summary_entries(page_summary, summary_rows))
            entries.sort(key=lambda item: (item.occurred_at_ms, item.idempotency_key), reverse=True)
            return {"items": entries, "total": total}
        finally:
            conn.close()

    def _rank_l1_keys(
        self,
        conn: sqlite3.Connection,
        tables: Set[str],
        archive_ids: List[int],
        commitment_ids: List[int],
        summary_ids: List[int],
    ) -> List[Tuple[int, str, int, str]]:
        """轻扫三表排序所需轻列，返回 ``(occurred_at_ms, 幂等键, 行 id, 来源)`` 元组。

        occurred 推导与水合构建函数同口径：archive 取 created_at_ms、为空回退所属场次
        started_at_ms（场次也缺则 0）；commitment 取 updated_at_ms 回退 created_at_ms；
        summary 取 end_ms 回退 start_ms；本地查不到的 id 记 0（与 missing 占位条目同值）。
        """
        ranked: List[Tuple[int, str, int, str]] = []
        archive_rows = (
            self._light_rows_by_ids(conn, "archive_lines", archive_ids, ["created_at_ms", "live_session_id"])
            if archive_ids
            else {}
        )
        # created_at_ms 为空的档案行需要补查所属场次的 started_at_ms 做回退
        fallback_sids = {
            int(row["live_session_id"])
            for row in archive_rows.values()
            if not row_val(row, set(row.keys()), "created_at_ms")
        }
        started_by_sid = self._light_session_starts(conn, tables, fallback_sids)
        for row_id in archive_ids:
            row = archive_rows.get(row_id)
            if row is None:
                ranked.append((0, l1_archive_key(row_id), row_id, "archive_line"))
                continue
            cols = set(row.keys())
            started = started_by_sid.get(int(row["live_session_id"]), 0)
            occurred = int(row_val(row, cols, "created_at_ms") or started)
            ranked.append((occurred, l1_archive_key(row_id), row_id, "archive_line"))

        commitment_rows = (
            self._light_rows_by_ids(conn, "commitments", commitment_ids, ["updated_at_ms", "created_at_ms"])
            if commitment_ids
            else {}
        )
        for cid in commitment_ids:
            row = commitment_rows.get(cid)
            if row is None:
                ranked.append((0, l1_commitment_key(cid), cid, "commitment"))
                continue
            cols = set(row.keys())
            occurred = int(row_val(row, cols, "updated_at_ms") or row_val(row, cols, "created_at_ms") or 0)
            ranked.append((occurred, l1_commitment_key(cid), cid, "commitment"))

        summary_rows = (
            self._light_rows_by_ids(conn, "timeline_summary", summary_ids, ["end_ms", "start_ms"])
            if summary_ids
            else {}
        )
        for tid in summary_ids:
            row = summary_rows.get(tid)
            if row is None:
                ranked.append((0, l1_summary_key(tid), tid, "timeline_summary"))
                continue
            cols = set(row.keys())
            occurred = int(row_val(row, cols, "end_ms") or row_val(row, cols, "start_ms") or 0)
            ranked.append((occurred, l1_summary_key(tid), tid, "timeline_summary"))
        return ranked

    def _archive_entries(
        self,
        ids: List[int],
        rows: Dict[int, sqlite3.Row],
        sessions: Dict[int, Dict[str, Any]],
    ) -> List[MaigoPushedL1Item]:
        items: List[MaigoPushedL1Item] = []
        for row_id in ids:
            key = l1_archive_key(row_id)
            row = rows.get(row_id)
            if row is None:
                items.append(MaigoPushedL1Item.missing_placeholder(key=key, kind="milestone", source="archive_line"))
                continue
            cols = set(row.keys())
            sid = int(row["live_session_id"])
            started = sessions.get(sid, {}).get("started_at_ms", 0)
            items.append(
                MaigoPushedL1Item(
                    idempotency_key=key,
                    source="archive_line",
                    kind="milestone",
                    occurred_at_ms=int(row_val(row, cols, "created_at_ms") or started),
                    summary=clean_text(row_val(row, cols, "text"), max_len=360),
                    verbatim=clean_text(row_val(row, cols, "quote"), max_len=1000),
                    save_id=str(row_val(row, cols, "save_id") or "").strip() or None,
                    live_session_id=sid,
                    highlight=bool(row_val(row, cols, "highlight", False)),
                )
            )
        return items

    def _commitment_entries(self, ids: List[int], rows: Dict[int, sqlite3.Row]) -> List[MaigoPushedL1Item]:
        items: List[MaigoPushedL1Item] = []
        for cid in ids:
            key = l1_commitment_key(cid)
            row = rows.get(cid)
            if row is None:
                items.append(MaigoPushedL1Item.missing_placeholder(key=key, kind="promise_update", source="commitment"))
                continue
            cols = set(row.keys())
            status = str(row_val(row, cols, "status") or "open").strip().lower()
            if status not in ("open", "closed", "void"):
                status = "open"
            csid = row_val(row, cols, "created_session_id")
            items.append(
                MaigoPushedL1Item(
                    idempotency_key=key,
                    source="commitment",
                    kind="promise_update",
                    occurred_at_ms=int(row_val(row, cols, "updated_at_ms") or row_val(row, cols, "created_at_ms") or 0),
                    summary=clean_text(row_val(row, cols, "what"), max_len=320),
                    verbatim=clean_text(row_val(row, cols, "close_quote") or row_val(row, cols, "quote"), max_len=1000),
                    save_id=str(row_val(row, cols, "save_id") or "").strip() or None,
                    live_session_id=int(csid) if csid is not None else None,
                    promise_action=status,
                )
            )
        return items

    def _summary_entries(self, ids: List[int], rows: Dict[int, sqlite3.Row]) -> List[MaigoPushedL1Item]:
        items: List[MaigoPushedL1Item] = []
        for tid in ids:
            key = l1_summary_key(tid)
            row = rows.get(tid)
            if row is None:
                items.append(
                    MaigoPushedL1Item.missing_placeholder(key=key, kind="milestone", source="timeline_summary")
                )
                continue
            cols = set(row.keys())
            sid = int(row["live_session_id"])
            items.append(
                MaigoPushedL1Item(
                    idempotency_key=key,
                    source="timeline_summary",
                    kind="milestone",
                    occurred_at_ms=int(row_val(row, cols, "end_ms") or row_val(row, cols, "start_ms") or 0),
                    summary=clean_text(row_val(row, cols, "summary"), max_len=360),
                    live_session_id=sid,
                )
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
            item = (
                MaigoL0SessionItem(**sessions[sid]) if sid in sessions else MaigoL0SessionItem.missing_placeholder(sid)
            )
            item.record_count = record_counts.get(sid, 0)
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
        return {"session": MaigoL0SessionItem(**meta), "records": records, "total": len(records), "in_backfill": True}

    # ---- L2 实体关系图谱 ----

    def list_l2_entries(self, *, limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        state = read_backfill_state(self._state_path)
        inter_ids = sorted(state["completed_knowledge_interactions"], reverse=True)
        sf_ids = sorted(state["completed_social_facts"], reverse=True)

        conn = self._connect()
        try:
            interactions = self._interaction_page(conn, _page_of(inter_ids, limit, offset))
            social_facts = self._social_fact_page(conn, _page_of(sf_ids, limit, offset))
            world_items, world_total = self._resolve_world_items(
                state["completed_world_keys"], limit=limit, offset=offset
            )
        finally:
            conn.close()
        return {
            "interactions": {"items": interactions, "total": len(inter_ids)},
            "social_facts": {"items": social_facts, "total": len(sf_ids)},
            "world": {"items": world_items, "total": world_total},
        }

    def _resolve_world_items(
        self, world_keys: Set[str], *, limit: int, offset: int
    ) -> Tuple[List[MaigoWorldRecordItem], int]:
        """世界桶两阶段分页：每表一条查询取全行做内存键匹配与排序，切页后只格式化页内行。

        这两张表规模小（键随内容更新累积），整表各取一次比按复合键逐键查询省去 N+1
        往返，也比拼长 IN 列表简单；内存匹配用与原 SQL 相同的等值比较。排序键直接用
        断点键里的 updated_ms——工作笔记与同伴记录的 occurred_at_ms 即该值，与逐条
        格式化后排序的结果一致。
        """
        parsed: List[WorldKeyParts] = []
        for wkey in world_keys:
            parts = parse_world_key(wkey)
            if parts is not None:
                parsed.append(parts)

        conn = self._connect()
        try:
            tables = list_tables(conn)
            doc_index: Dict[Tuple[str, str, int], sqlite3.Row] = {}
            if "game_work_docs" in tables and any(parts.kind == "workdoc" for parts in parsed):
                for row in conn.execute("SELECT * FROM game_work_docs"):
                    doc_index[(str(row["game"]), str(row["save_id"]), int(row["updated_at_ms"]))] = row
            creature_index: Dict[Tuple[str, str, str, int], sqlite3.Row] = {}
            if "game_creatures" in tables and any(parts.kind == "creature" for parts in parsed):
                for row in conn.execute("SELECT * FROM game_creatures"):
                    creature_index[
                        (str(row["game"]), str(row["world_key"]), str(row["creature_key"]), int(row["updated_at_ms"]))
                    ] = row

            # 键对应表缺席时跳过（与旧行为一致：不计入 items 也不计入 total）
            ranked: List[Tuple[int, str, WorldKeyParts, Optional[sqlite3.Row]]] = []
            for parts in parsed:
                if parts.kind == "workdoc":
                    if "game_work_docs" not in tables:
                        continue
                    row = doc_index.get((parts.game, parts.primary, parts.updated_ms))
                    ranked.append((parts.updated_ms, "work_doc", parts, row))
                else:
                    if "game_creatures" not in tables:
                        continue
                    row = creature_index.get((parts.game, parts.primary, parts.secondary, parts.updated_ms))
                    ranked.append((parts.updated_ms, "creature", parts, row))
            ranked.sort(key=lambda item: item[0], reverse=True)
            total = len(ranked)
            page = _page_of(ranked, limit, offset)

            items: List[MaigoWorldRecordItem] = []
            for _occurred, record_type, parts, row in page:
                if record_type == "work_doc":
                    if row is None:
                        items.append(
                            MaigoWorldRecordItem.missing_placeholder(
                                "work_doc", parts.game, parts.primary, parts.updated_ms
                            )
                        )
                        continue
                    cols = table_columns(conn, "game_work_docs")
                    record = format_work_doc_record(
                        row, cols, game=parts.game, save_id=parts.primary, updated_ms=parts.updated_ms
                    )
                    items.append(
                        MaigoWorldRecordItem.model_validate(record)
                        if record
                        else MaigoWorldRecordItem.missing_placeholder(
                            "work_doc", parts.game, parts.primary, parts.updated_ms
                        )
                    )
                elif row is None:
                    items.append(
                        MaigoWorldRecordItem.missing_placeholder(
                            "creature", parts.game, parts.primary, parts.updated_ms
                        )
                    )
                else:
                    cols = table_columns(conn, "game_creatures")
                    record = format_creature_record(
                        row,
                        cols,
                        game=parts.game,
                        world_key=parts.primary,
                        creature_key=parts.secondary,
                        updated_ms=parts.updated_ms,
                    )
                    items.append(
                        MaigoWorldRecordItem.model_validate(record)
                        if record
                        else MaigoWorldRecordItem.missing_placeholder(
                            "creature", parts.game, parts.primary, parts.updated_ms
                        )
                    )
            return items, total
        finally:
            conn.close()

    def _interaction_page(self, conn: sqlite3.Connection, ids: List[int]) -> List[MaigoL2InteractionItem]:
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
        items: List[MaigoL2InteractionItem] = []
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
                MaigoL2InteractionItem(
                    interaction_id=inter_id,
                    live_session_id=int(row["live_session_id"]),
                    player_name=name,
                    game=str(row["p_game"] or "minecraft").strip() or "minecraft",
                    kind=kind,
                    fact_text=format_interaction_fact(name, kind, row_val(row, cols, "fact")),
                    occurred_at_ms=int(row_val(row, cols, "at_ms") or 0),
                    save_id=str(row_val(row, cols, "save_id") or "").strip() or None,
                )
            )
        return items

    def _social_fact_page(self, conn: sqlite3.Connection, ids: List[int]) -> List[MaigoL2SocialFactItem]:
        if not ids:
            return []
        ph = ",".join("?" for _ in ids)
        rows = conn.execute(f"SELECT * FROM game_social_facts WHERE id IN ({ph})", tuple(ids)).fetchall()
        by_id = {int(r["id"]): r for r in rows}
        items: List[MaigoL2SocialFactItem] = []
        for fid in ids:
            row = by_id.get(fid)
            if row is None:
                items.append(MaigoL2SocialFactItem.missing_placeholder(fid))
                continue
            cols = set(row.keys())
            save_id = str(row_val(row, cols, "save_id") or "").strip() or None
            items.append(
                MaigoL2SocialFactItem(
                    fact_id=fid,
                    game=str(row_val(row, cols, "game") or "minecraft").strip() or "minecraft",
                    save_id=save_id,
                    save_name=clean_text(row_val(row, cols, "save_name"), max_len=80) or save_id,
                    kind=str(row_val(row, cols, "kind") or "social_fact").strip(),
                    text=clean_text(row_val(row, cols, "text"), max_len=800),
                    quote=clean_text(row_val(row, cols, "quote"), max_len=600),
                    status=str(row_val(row, cols, "status") or "").strip(),
                    occurred_at_ms=int(row_val(row, cols, "updated_at_ms") or row_val(row, cols, "created_at_ms") or 0),
                )
            )
        return items

    # ---- 公共查询辅助 ----

    def _connect(self) -> sqlite3.Connection:
        return open_readonly_connection(self._db_path)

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
    def _light_rows_by_ids(
        conn: sqlite3.Connection, table: str, ids: List[int], columns: List[str]
    ) -> Dict[int, sqlite3.Row]:
        """按批只取指定轻列（排序阶段的省流查询，避免整行水合）。

        请求列里表上不存在的列自动剔除（旧库 schema 可能缺列，与水合路径 ``row_val``
        的缺列容忍同口径）；列全缺时只取 id——行存在性本身影响 occurred 取 0 还是回退值。
        """
        existing = [name for name in columns if name in table_columns(conn, table)]
        rows: Dict[int, sqlite3.Row] = {}
        col_sql = ", ".join(f"[{name}]" for name in existing) if existing else ""
        for idx in range(0, len(ids), 500):
            chunk = ids[idx : idx + 500]
            ph = ",".join("?" for _ in chunk)
            for row in conn.execute(
                f"SELECT id{', ' + col_sql if col_sql else ''} FROM [{table}] WHERE id IN ({ph})", tuple(chunk)
            ):
                rows[int(row["id"])] = row
        return rows

    @staticmethod
    def _light_session_starts(conn: sqlite3.Connection, tables: Set[str], sids: Set[int]) -> Dict[int, int]:
        """只取场次表 started_at_ms 轻列（档案行 occurred 回退用）；表缺席或无 id 时返回空。"""
        if not sids or "live_sessions" not in tables:
            return {}
        starts: Dict[int, int] = {}
        id_list = sorted(sids)
        for idx in range(0, len(id_list), 500):
            chunk = id_list[idx : idx + 500]
            ph = ",".join("?" for _ in chunk)
            for row in conn.execute(f"SELECT id, started_at_ms FROM live_sessions WHERE id IN ({ph})", tuple(chunk)):
                starts[int(row["id"])] = int(row["started_at_ms"] or 0)
        return starts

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
        """单场元数据（L0 明细头）；场次行已不在时给最小占位，保证记录键仍可读。"""
        sessions = self._sessions_by_id(conn, tables, {sid})
        if sid in sessions:
            return sessions[sid]
        return {"id": sid, "title": f"场次 {sid}", "platform": "", "started_at_ms": 0, "ended_at_ms": None}


@dataclass
class MaigoSyncContentService:
    """同步内容页签的读取服务组合：推发读取器 + 签入留档 + 接收留档。"""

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
