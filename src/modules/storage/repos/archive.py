"""ArchiveRepo —— 场次档案仓储（archive_lines 与滚动档案快照）。

每场正式场下播整理写 ≤8 行本场新事，标题加她播出原句的逐字片段，写完不改；运营者可以删单行。
她下次开播该记得的事由快照给出：每个整理过的正式场留一份快照（``archive_snapshots`` /
``archive_snapshot_lines``），引用这一场新写的行与前几场仍然成立的行，至多 12 行。快照只引用
原行、不复制：原行被删时外键级联撤掉所有快照里的引用，删观众替换原行文本时快照看到的也是
替换后的文本，回忆工具遮名照样生效。

滚动之前的旧场次没有存下的快照，由它与更早几场的档案行现拼（:func:`_legacy_snapshot`），
升级后的第一次整理从这里接起。记忆摘要取最近一个时长够的场次的快照
（:meth:`ArchiveRepo.latest_snapshot`），整理取开播早于本场的最近一份快照作基底
（:meth:`ArchiveRepo.snapshot_before`），回忆工具按场次查各场自己的档案行。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from src.modules.logging import get_logger
from src.modules.storage.migrations._common import table_exists
from src.modules.storage.models.memory import ArchiveLine, ArchiveSnapshot, SnapshotLine
from src.modules.storage.repos._base import BaseRepo, like_contains as _like_contains
from src.modules.types.session_kind import SESSION_KIND_LIVE, SessionKind

logger = get_logger("ArchiveRepo")

# 档案行读面的列（与 ArchiveLine 字段一一对应）
_ARCHIVE_COLUMNS = (
    "id, live_session_id, text, quote, evidence_chat_id, game, save_id, save_name, human_locked, keywords, place,"
    " source, viewer_chat_id, viewer_word, highlight"
)
_ALIASED_ARCHIVE_COLUMNS = ", ".join(f"a.{col.strip()}" for col in _ARCHIVE_COLUMNS.split(","))
# 快照读面：引用的档案行连同快照标注一起取
_SNAPSHOT_COLUMNS = (
    "a.id, a.live_session_id, a.text, a.quote, a.evidence_chat_id, a.game, a.save_id, a.save_name, a.human_locked,"
    " a.keywords, a.place, a.source, a.viewer_chat_id, a.viewer_word, a.highlight,"
    " l.lasting AS snap_lasting, l.seen_at_ms AS snap_seen_at_ms, l.pinned AS snap_pinned,"
    " l.highlight AS snap_highlight"
)


def keywords_column(keywords: Sequence[str]) -> str:
    """触发词写进库的样子：JSON 字符串列表（中文原样，不转义）。"""
    return json.dumps([str(word) for word in keywords], ensure_ascii=False)


def archive_line_of(row: Any) -> ArchiveLine:
    """库里一行档案转成模型：触发词列是 JSON 文本，解不开的记一条警告、当没有触发词。"""
    data: Dict[str, Any] = dict(row)
    raw = data.get("keywords")
    try:
        parsed = json.loads(raw) if isinstance(raw, str) and raw else []
    except json.JSONDecodeError as exc:
        logger.warning(f"档案行 {data.get('id')} 的触发词不是合法 JSON（当没有触发词）：{exc}")
        parsed = []
    data["keywords"] = [str(word) for word in parsed] if isinstance(parsed, list) else []
    data["place"] = str(data.get("place") or "")
    return ArchiveLine.model_validate(data)


def with_source_viewer_names(conn: sqlite3.Connection, lines: Sequence[ArchiveLine]) -> List[ArchiveLine]:
    """观众定下的事所在行带上那条弹幕的发送者用过的名字（弹幕上的名字、观众的现名与曾用名）。

    她那句回应常常点了这位观众的名（"阿杰说得对，就叫团子"），原话逐字存着不改；渲染进记忆摘要、
    记忆线索、回复器档时按这里带出的名字换成"那位观众"，她就不会当众说出是哪一位定的。
    她自己说的行、弹幕已经不在的行（观众被删时这一行随外键一起删）不带。
    """
    chat_ids = sorted({int(line.viewer_chat_id) for line in lines if line.source == "viewer" and line.viewer_chat_id})
    if not chat_ids:
        return list(lines)
    chat_ph = ",".join("?" for _ in chat_ids)
    rows = conn.execute(
        f"SELECT id, sender_name, viewer_id FROM live_chat WHERE id IN ({chat_ph})",  # noqa: S608 占位符由代码拼
        chat_ids,
    ).fetchall()
    viewer_ids = sorted({int(row["viewer_id"]) for row in rows if row["viewer_id"] is not None})
    names_by_viewer: Dict[int, Set[str]] = {}
    if viewer_ids:
        viewer_ph = ",".join("?" for _ in viewer_ids)
        # 观众后来改了名、或这场之前用过别的名：现名与曾用名一起带上，她那句里点的可能是任何一个
        for row in conn.execute(
            f"SELECT viewer_id, user_name FROM viewer_names WHERE viewer_id IN ({viewer_ph})",  # noqa: S608
            viewer_ids,
        ).fetchall():
            names_by_viewer.setdefault(int(row["viewer_id"]), set()).add(str(row["user_name"] or ""))
        for row in conn.execute(
            f"SELECT id, user_name FROM viewers WHERE id IN ({viewer_ph})",  # noqa: S608
            viewer_ids,
        ).fetchall():
            names_by_viewer.setdefault(int(row["id"]), set()).add(str(row["user_name"] or ""))
    names_by_chat: Dict[int, List[str]] = {}
    for row in rows:
        names = {str(row["sender_name"] or "")}
        if row["viewer_id"] is not None:
            names |= names_by_viewer.get(int(row["viewer_id"]), set())
        names_by_chat[int(row["id"])] = sorted(name.strip() for name in names if name and name.strip())
    return [
        line.model_copy(update={"source_viewer_names": names_by_chat.get(int(line.viewer_chat_id), [])})
        if line.source == "viewer" and line.viewer_chat_id
        else line
        for line in lines
    ]


def _with_snapshot_source_names(conn: sqlite3.Connection, items: Sequence[SnapshotLine]) -> List[SnapshotLine]:
    """快照各行引用的档案行带上来源观众的名字（快照自己的三项标注不动）。"""
    named = with_source_viewer_names(conn, [item.line for item in items])
    return [item.model_copy(update={"line": line}) for item, line in zip(items, named, strict=True)]


# 旧场次现拼快照：连着往前至多取几场有档案行的旧场次，其中凑够几场时长够的就停
# （升级前最后一场如果是开错重开的一小段，也能接到真正的上一场和再前一场）
LEGACY_SNAPSHOT_MAX_SESSIONS = 3
LEGACY_SNAPSHOT_FULL_SESSIONS = 2

# 候选场次：同类型、有快照或有档案行（只有整理会写这两样，所以都整理过）
_CANDIDATE_SQL = (
    "SELECT s.id, s.started_at_ms, s.ended_at_ms,"
    " EXISTS(SELECT 1 FROM archive_snapshots p WHERE p.live_session_id = s.id) AS stored"
    " FROM live_sessions s WHERE s.kind=?"
    " AND (EXISTS(SELECT 1 FROM archive_snapshots p WHERE p.live_session_id = s.id)"
    " OR EXISTS(SELECT 1 FROM archive_lines a WHERE a.live_session_id = s.id))"
)


@dataclass(frozen=True)
class _Candidate:
    """一个候选场次：主键、起止时刻、是否存下了快照。"""

    session_id: int
    started_at_ms: int
    ended_at_ms: Optional[int]
    stored: bool


def _candidates(conn: sqlite3.Connection, where: str, params: Tuple[Any, ...]) -> List[_Candidate]:
    """按附加条件取候选场次（开播时刻从新到旧）。"""
    rows = conn.execute(_CANDIDATE_SQL + where + " ORDER BY s.started_at_ms DESC, s.id DESC", params).fetchall()
    return [
        _Candidate(
            session_id=int(row[0]),
            started_at_ms=int(row[1] or 0),
            ended_at_ms=int(row[2]) if row[2] is not None else None,
            stored=bool(row[3]),
        )
        for row in rows
    ]


def newest_snapshot_owner(
    conn: sqlite3.Connection, kind: SessionKind = SESSION_KIND_LIVE
) -> Optional[Tuple[int, bool]]:
    """开播最晚的候选场次与它存没存下快照：下一场整理拿来当基底的就是这一份。

    记忆页放回、标稳定、新增都改这一份；它是滚动之前的旧场次（没存下快照）时这些操作做不了。
    """
    found = _candidates(conn, "", (kind,))
    return (found[0].session_id, found[0].stored) if found else None


def delete_archive_lines_by_session(conn: sqlite3.Connection, *, live_session_id: int) -> int:
    """删除某一场的全部档案行，返回删除条数（场次改类型、删除场次、重新整理时用）。

    模块级函数供跨表事务内的调用方复用同一条删除语句；ArchiveRepo 的异步方法
    只是它的事务包装。被删的行由外键级联从所有快照里撤掉。
    """
    cur = conn.execute("DELETE FROM archive_lines WHERE live_session_id=?", (int(live_session_id),))
    return int(cur.rowcount or 0)


def delete_snapshot(conn: sqlite3.Connection, *, live_session_id: int) -> None:
    """删除某一场写下的快照（连同它的各行引用；被引用的档案行不动）。"""
    conn.execute("DELETE FROM archive_snapshots WHERE live_session_id=?", (int(live_session_id),))


def _long_enough(candidate: _Candidate, min_duration_ms: int) -> bool:
    """场次时长够不够：没有结束时刻的量不出时长，按够长处理。"""
    if candidate.ended_at_ms is None:
        return True
    return candidate.ended_at_ms - candidate.started_at_ms >= max(0, int(min_duration_ms))


def _stored_lines(conn: sqlite3.Connection, live_session_id: int) -> List[SnapshotLine]:
    """某一场存下的快照各行（按位置）。"""
    rows = conn.execute(
        f"SELECT {_SNAPSHOT_COLUMNS} FROM archive_snapshot_lines l"  # noqa: S608 列名为代码内常量
        " JOIN archive_lines a ON a.id = l.archive_line_id"
        " WHERE l.live_session_id=? ORDER BY l.position ASC, a.id ASC",
        (int(live_session_id),),
    ).fetchall()
    result: List[SnapshotLine] = []
    for row in rows:
        data = dict(row)
        lasting = bool(data.pop("snap_lasting"))
        seen_at_ms = int(data.pop("snap_seen_at_ms"))
        pinned = bool(data.pop("snap_pinned"))
        highlight = bool(data.pop("snap_highlight"))
        result.append(
            SnapshotLine(
                line=archive_line_of(data),
                lasting=lasting,
                seen_at_ms=seen_at_ms,
                pinned=pinned,
                highlight=highlight,
            )
        )
    return _with_snapshot_source_names(conn, result)


def _own_lines(conn: sqlite3.Connection, candidate: _Candidate) -> List[SnapshotLine]:
    """一个旧场次自己的档案行，按快照的样子带出：不算稳定的事，名场面标记沿用原行，最近一次提起就是那一场。"""
    rows = conn.execute(
        f"SELECT {_ARCHIVE_COLUMNS} FROM archive_lines WHERE live_session_id=? ORDER BY id ASC",  # noqa: S608
        (candidate.session_id,),
    ).fetchall()
    own: List[SnapshotLine] = []
    for item in rows:
        parsed = archive_line_of(item)
        own.append(SnapshotLine(line=parsed, seen_at_ms=candidate.started_at_ms, highlight=bool(parsed.highlight)))
    return _with_snapshot_source_names(conn, own)


def _legacy_snapshot(
    conn: sqlite3.Connection, start: _Candidate, kind: SessionKind, min_duration_ms: int
) -> List[SnapshotLine]:
    """滚动之前的旧场次现拼快照：它自己的行，加往前几场的档案行（同一句原话只留最新的一行）。

    往前遇到存下快照的场次就接上它的快照并停；否则连着取旧场次，取满
    :data:`LEGACY_SNAPSHOT_MAX_SESSIONS` 场或其中时长够的凑满 :data:`LEGACY_SNAPSHOT_FULL_SESSIONS`
    场就停。
    """
    lines = _own_lines(conn, start)
    sessions = 1
    full = 1 if _long_enough(start, min_duration_ms) else 0
    for candidate in _candidates(conn, " AND s.started_at_ms < ?", (kind, start.started_at_ms)):
        if sessions >= LEGACY_SNAPSHOT_MAX_SESSIONS or full >= LEGACY_SNAPSHOT_FULL_SESSIONS:
            break
        if candidate.stored:
            lines.extend(_stored_lines(conn, candidate.session_id))
            break
        lines.extend(_own_lines(conn, candidate))
        sessions += 1
        full += 1 if _long_enough(candidate, min_duration_ms) else 0
    seen: Set[int] = set()
    unique: List[SnapshotLine] = []
    for item in lines:
        if int(item.line.evidence_chat_id) in seen:
            continue
        seen.add(int(item.line.evidence_chat_id))
        unique.append(item)
    return unique


def _snapshot_of(
    conn: sqlite3.Connection, candidate: _Candidate, kind: SessionKind, min_duration_ms: int
) -> ArchiveSnapshot:
    """一个候选场次的快照：存下的就照存的读，旧场次现拼。"""
    if candidate.stored:
        return ArchiveSnapshot(owner_session_id=candidate.session_id, lines=_stored_lines(conn, candidate.session_id))
    return ArchiveSnapshot(
        owner_session_id=candidate.session_id,
        lines=_legacy_snapshot(conn, candidate, kind, min_duration_ms),
        stored=False,
    )


def _latest_long_enough(conn: sqlite3.Connection, kind: SessionKind, min_duration_ms: int) -> Optional[_Candidate]:
    """最近一个时长够的候选场次（记忆摘要与承诺线索的"上一场"）。"""
    for candidate in _candidates(conn, "", (kind,)):
        if _long_enough(candidate, min_duration_ms):
            return candidate
    return None


class ArchiveRepo(BaseRepo):
    """archive_lines 与档案快照的读写面。"""

    async def insert_line(
        self,
        *,
        live_session_id: int,
        text: str,
        quote: str,
        evidence_chat_id: int,
        game: Optional[str] = None,
        save_id: str = "",
        save_name: str = "",
        keywords: Sequence[str] = (),
        place: str = "",
        highlight: bool = False,
    ) -> int:
        """写一行档案，返回主键；标题或原话为空时不写（返回 0）。

        档案行自带原话作证据，两者缺一就失去意义（调用方给了空白串也不入库）；
        内容与原话都去首尾空白后再写。不写快照：整理的快照由 ``apply_settlement`` 一起写。
        """
        title = (text or "").strip()
        quote_text = (quote or "").strip()
        if not title or not quote_text:
            return 0

        def _exec() -> int:
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "INSERT INTO archive_lines(live_session_id, text, quote, evidence_chat_id, game, save_id, save_name,"
                    " keywords, place, highlight) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        int(live_session_id),
                        title,
                        quote_text,
                        int(evidence_chat_id),
                        game,
                        save_id or "",
                        save_name or "",
                        keywords_column(keywords),
                        place or "",
                        1 if highlight else 0,
                    ),
                )
                return int(cur.lastrowid or 0)

        return await self._run_in_executor(_exec)

    async def list_lines(self, *, live_session_id: int) -> List[ArchiveLine]:
        """某一场自己的档案行（写入顺序：整理时按模型给出的次序写）。"""

        def _exec() -> List[ArchiveLine]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    f"SELECT {_ARCHIVE_COLUMNS} FROM archive_lines WHERE live_session_id=? ORDER BY id ASC",  # noqa: S608
                    (int(live_session_id),),
                ).fetchall()
                return with_source_viewer_names(conn, [archive_line_of(row) for row in rows])

        return await self._run_in_executor(_exec)

    async def list_lines_by_ids(self, *, line_ids: Sequence[int]) -> List[ArchiveLine]:
        """按主键取档案行（回忆工具把检索结果还原成档案行用）；按给定主键的先后排列，不存在的跳过。"""
        ids = [int(line_id) for line_id in dict.fromkeys(line_ids)]
        if not ids:
            return []

        def _exec() -> List[ArchiveLine]:
            placeholders = ",".join("?" for _ in ids)
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    f"SELECT {_ARCHIVE_COLUMNS} FROM archive_lines WHERE id IN ({placeholders})",  # noqa: S608
                    ids,
                ).fetchall()
                named = with_source_viewer_names(conn, [archive_line_of(row) for row in rows])
            by_id = {int(line.id): line for line in named}
            return [by_id[line_id] for line_id in ids if line_id in by_id]

        return await self._run_in_executor(_exec)

    async def carried_viewer_lines(self, *, live_session_id: int, started_at_ms: int) -> List[SnapshotLine]:
        """重新整理这一场时要接着带进快照的观众定下的事行（人批准的观众候选写成的行）。

        整理重跑时这些行不删（它们不是整理写的），整理器把它们接着放进重写的快照。两类：这一场自己的
        观众定下的事行；这一场现有快照里引用的观众定下的事行（批准时这一场是最新快照，别的场次的候选也插在
        这里）。稳定与否、最近提起的时刻、是否放回照这一场现有快照里那一行；这一场快照里没有的，稳定
        与否和最近提起照最近一份引用它的快照、不算放回；都没有就按不稳定、本场开播时刻算。
        """

        def _exec() -> List[SnapshotLine]:
            columns = ", ".join(f"a.{name.strip()}" for name in _ARCHIVE_COLUMNS.split(","))
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    f"SELECT {columns} FROM archive_lines a WHERE a.source = 'viewer' AND (a.live_session_id = ?"  # noqa: S608
                    " OR a.id IN (SELECT archive_line_id FROM archive_snapshot_lines WHERE live_session_id = ?))"
                    " ORDER BY a.id ASC",
                    (int(live_session_id), int(live_session_id)),
                ).fetchall()
                carried: List[SnapshotLine] = []
                for row in rows:
                    line = archive_line_of(row)
                    own = conn.execute(
                        "SELECT lasting, seen_at_ms, pinned, highlight FROM archive_snapshot_lines"
                        " WHERE live_session_id = ? AND archive_line_id = ?",
                        (int(live_session_id), int(line.id)),
                    ).fetchone()
                    if own is not None:
                        carried.append(
                            SnapshotLine(
                                line=line,
                                lasting=bool(own["lasting"]),
                                seen_at_ms=int(own["seen_at_ms"]),
                                pinned=bool(own["pinned"]),
                                highlight=bool(own["highlight"]),
                            )
                        )
                        continue
                    # 这一场的快照里没有它（批准时最新快照是更晚的一场）：稳定与名场面标记照最近一份引用它的快照
                    latest = conn.execute(
                        "SELECT l.lasting, l.seen_at_ms, l.highlight FROM archive_snapshot_lines l"
                        " JOIN live_sessions s ON s.id = l.live_session_id WHERE l.archive_line_id = ?"
                        " ORDER BY s.started_at_ms DESC, s.id DESC LIMIT 1",
                        (int(line.id),),
                    ).fetchone()
                    carried.append(
                        SnapshotLine(
                            line=line,
                            lasting=bool(latest["lasting"]) if latest is not None else False,
                            seen_at_ms=int(latest["seen_at_ms"]) if latest is not None else int(started_at_ms),
                            highlight=bool(latest["highlight"]) if latest is not None else bool(line.highlight),
                        )
                    )
                return _with_snapshot_source_names(conn, carried)

        return await self._run_in_executor(_exec)

    async def list_cue_lines(self, *, line_ids: Optional[Sequence[int]] = None, limit: int = 500) -> List[ArchiveLine]:
        """被动想起能推的档案行：只取正式场的；新的在前。

        给了 ``line_ids`` 就只在这些行里取（向量一路命中后核对用）；没给就取写了触发词或挂了地点的行
        （规则与地点两路的候选池），至多 ``limit`` 行。
        """
        ids = [int(line_id) for line_id in dict.fromkeys(line_ids)] if line_ids is not None else None
        if ids is not None and not ids:
            return []

        def _exec() -> List[ArchiveLine]:
            columns = ", ".join(f"a.{name.strip()}" for name in _ARCHIVE_COLUMNS.split(","))
            base = f"SELECT {columns} FROM archive_lines a JOIN live_sessions s ON s.id = a.live_session_id"  # noqa: S608
            with self._manager.transaction() as conn:
                if ids is not None:
                    placeholders = ",".join("?" for _ in ids)
                    rows = conn.execute(
                        f"{base} WHERE s.kind=? AND a.id IN ({placeholders}) ORDER BY a.id DESC",
                        (SESSION_KIND_LIVE, *ids),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        f"{base} WHERE s.kind=? AND (a.keywords NOT IN ('', '[]') OR a.place <> '')"
                        " ORDER BY a.id DESC LIMIT ?",
                        (SESSION_KIND_LIVE, int(limit)),
                    ).fetchall()
                return with_source_viewer_names(conn, [archive_line_of(row) for row in rows])

        return await self._run_in_executor(_exec)

    async def get_last_archived_session_id(
        self, *, kind: SessionKind = SESSION_KIND_LIVE, min_duration_ms: int = 0
    ) -> Optional[int]:
        """「上一场」的场次主键：最近一个写过快照或有档案行、时长够的同类型场次；没有返回 None。

        整理失败或当场什么都没写下的场次不算，主播不会把一场空场次当成上一场来回忆。
        ``min_duration_ms`` 大于 0 时，时长不到它的场次也不算：开错后马上重开的那一小段
        照样整理得出档案，不跳过就会顶掉真正的上一场（它的快照照样是下一次整理的基底）。
        时长按场次行的起止时刻算；没有结束时刻的场次量不出时长，按够长处理。
        """

        def _exec() -> Optional[int]:
            with self._manager.transaction() as conn:
                candidate = _latest_long_enough(conn, kind, min_duration_ms)
                return candidate.session_id if candidate is not None else None

        return await self._run_in_executor(_exec)

    async def latest_snapshot(
        self, *, kind: SessionKind = SESSION_KIND_LIVE, min_duration_ms: int = 0
    ) -> Optional[ArchiveSnapshot]:
        """记忆摘要读的快照：「上一场」（口径同 :meth:`get_last_archived_session_id`）的快照。"""

        def _exec() -> Optional[ArchiveSnapshot]:
            with self._manager.transaction() as conn:
                candidate = _latest_long_enough(conn, kind, min_duration_ms)
                return _snapshot_of(conn, candidate, kind, min_duration_ms) if candidate is not None else None

        return await self._run_in_executor(_exec)

    async def snapshot_before(
        self,
        *,
        before_started_at_ms: int,
        kind: SessionKind = SESSION_KIND_LIVE,
        min_duration_ms: int = 0,
    ) -> Optional[ArchiveSnapshot]:
        """整理一场时的基底：开播早于 ``before_started_at_ms`` 的最近一份同类型快照；没有返回 None。

        不看这一份所在场次的时长：短场次的快照照样带着前面几场的事，是最新的一份。
        ``min_duration_ms`` 只用于旧场次现拼时数"时长够的场次"。
        """

        def _exec() -> Optional[ArchiveSnapshot]:
            with self._manager.transaction() as conn:
                earlier = _candidates(conn, " AND s.started_at_ms < ?", (kind, int(before_started_at_ms)))
                return _snapshot_of(conn, earlier[0], kind, min_duration_ms) if earlier else None

        return await self._run_in_executor(_exec)

    async def get_snapshot(self, *, live_session_id: int) -> Optional[ArchiveSnapshot]:
        """某一场存下的快照；这一场没写过快照返回 None（不现拼）。"""

        def _exec() -> Optional[ArchiveSnapshot]:
            with self._manager.transaction() as conn:
                stored = conn.execute(
                    "SELECT 1 FROM archive_snapshots WHERE live_session_id=?", (int(live_session_id),)
                ).fetchone()
                if stored is None:
                    return None
                return ArchiveSnapshot(
                    owner_session_id=int(live_session_id), lines=_stored_lines(conn, int(live_session_id))
                )

        return await self._run_in_executor(_exec)

    async def recent_ended_session_bounds(
        self,
        *,
        kind: SessionKind = SESSION_KIND_LIVE,
        min_duration_ms: int = 0,
        exclude_session_id: Optional[int] = None,
        limit: int = 3,
    ) -> List[Tuple[int, int]]:
        """最近已结束且时长达标的同类型场次的 ``(场次主键, 开播时刻)``（从新到旧，不论整理完没有）。

        用于记忆摘要两处判定：一是核对当前拿到的快照是不是紧邻的上一场（若最近一场还没整理完，
        快照来自更早的场次，记忆摘要不能把它标成"上一场"）；二是算出"最近三场"的开播时刻下界，
        让【最近几场】的"再往前两场"只收最近三场内写下或被再提起过的事件。
        """
        cap = max(1, int(limit))
        threshold = max(0, int(min_duration_ms))

        def _exec() -> List[Tuple[int, int]]:
            where = "WHERE kind=? AND ended_at_ms IS NOT NULL AND (ended_at_ms - started_at_ms) >= ?"
            params: List[Any] = [kind, threshold]
            if exclude_session_id is not None:
                where += " AND id <> ?"
                params.append(int(exclude_session_id))
            params.append(cap)
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    f"SELECT id, started_at_ms FROM live_sessions {where}"  # noqa: S608 子句为代码内常量
                    " ORDER BY started_at_ms DESC, id DESC LIMIT ?",
                    params,
                ).fetchall()
                return [(int(row[0]), int(row[1] or 0)) for row in rows]

        return await self._run_in_executor(_exec)

    async def list_archived_session_bounds(self, *, limit: int = 200) -> List[Tuple[int, int]]:
        """有档案行的场次与它的开播时刻（开播时刻倒序），供回忆工具逐场检索。

        只用档案行判断"这一场有没有档案"，不看 live_chat：保留期清理会把早年弹幕删掉，
        档案还在，回忆工具不能因此查不到。
        """

        def _exec() -> List[Tuple[int, int]]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT s.id AS session_id, s.started_at_ms AS started_at_ms FROM live_sessions s"
                    " JOIN archive_lines a ON a.live_session_id = s.id"
                    " GROUP BY s.id ORDER BY s.started_at_ms DESC, s.id DESC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
                return [(int(row["session_id"]), int(row["started_at_ms"] or 0)) for row in rows]

        return await self._run_in_executor(_exec)

    async def list_viewer_authored_lines(self, *, viewer_ids: Sequence[int], limit: int = 2) -> List[ArchiveLine]:
        """按观众同人簇查当初由这位观众在直播间提议并写入档案的名字或设定（新的在前）。"""
        ids = sorted({int(vid) for vid in viewer_ids})
        if not ids or limit <= 0:
            return []

        def _exec() -> List[ArchiveLine]:
            placeholders = ",".join("?" for _ in ids)
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    f"SELECT {_ALIASED_ARCHIVE_COLUMNS} FROM archive_lines a"  # noqa: S608 列清单与占位符由代码生成
                    " JOIN live_chat c ON c.id = a.viewer_chat_id"
                    f" WHERE a.source = 'viewer' AND c.viewer_id IN ({placeholders})"
                    " ORDER BY a.id DESC LIMIT ?",
                    (*ids, max(1, int(limit))),
                ).fetchall()
                return with_source_viewer_names(conn, [archive_line_of(row) for row in rows])

        return await self._run_in_executor(_exec)

    async def delete_line(self, *, line_id: int) -> bool:
        """运营者删除一行档案（连同所有快照里对它的引用）；行不存在返回 False。"""

        def _exec() -> bool:
            with self._manager.transaction() as conn:
                cur = conn.execute("DELETE FROM archive_lines WHERE id=?", (int(line_id),))
                return cur.rowcount > 0

        return await self._run_in_executor(_exec)

    async def delete_by_session(self, *, live_session_id: int) -> int:
        """删除某一场的全部档案行与它写下的快照，返回删除的档案行条数。"""

        def _exec() -> int:
            with self._manager.transaction() as conn:
                delete_snapshot(conn, live_session_id=int(live_session_id))
                return delete_archive_lines_by_session(conn, live_session_id=int(live_session_id))

        return await self._run_in_executor(_exec)


# -------------------- 隐私擦除（在调用方事务内执行） --------------------


def scrub_replace_nickname_in_archive_texts(
    conn: sqlite3.Connection, *, nickname: str, label: str, session_ids: Sequence[int]
) -> int:
    """指定场次档案行的正文、引用与观众原话里出现该昵称的子串换成代称，返回受影响行数。"""
    if not nickname or not session_ids or not table_exists(conn, "archive_lines"):
        return 0
    sid_ph = ",".join("?" for _ in session_ids)
    cur = conn.execute(
        "UPDATE archive_lines SET text = REPLACE(text, ?, ?), quote = REPLACE(quote, ?, ?),"
        " viewer_word = REPLACE(viewer_word, ?, ?)"
        f" WHERE (live_session_id IN ({sid_ph}))"
        " AND (text LIKE ? ESCAPE '\\' OR quote LIKE ? ESCAPE '\\' OR viewer_word LIKE ? ESCAPE '\\')".format(
            sid_ph=sid_ph
        ),
        [
            nickname,
            label,
            nickname,
            label,
            nickname,
            label,
            *session_ids,
            _like_contains(nickname),
            _like_contains(nickname),
            _like_contains(nickname),
        ],
    )
    return int(cur.rowcount or 0)


def scrub_remove_nickname_from_archive_cues(
    conn: sqlite3.Connection, *, nickname: str, label: str = "", session_ids: Sequence[int] = ()
) -> int:
    """档案行的触发词与地点名里出现这个昵称的：触发词整个去掉，地点名清空，返回改写的行数。

    不替换成代称：触发词换成"某位观众"会被日常弹幕误触发，地点名改了也对不上游戏里记的名字，
    留着只剩泄露。触发词列是 JSON 文本（引号等会被转义），所以解开后逐个比对，不靠 LIKE 判断。
    ``label`` 收下不用：与其它昵称擦除函数保持同一调用形状（编排步骤统一传参）。
    """
    if not nickname or not session_ids or not table_exists(conn, "archive_lines"):
        return 0
    sid_ph = ",".join("?" for _ in session_ids)
    rows = conn.execute(
        f"SELECT id, keywords, place FROM archive_lines WHERE live_session_id IN ({sid_ph})"  # noqa: S608 占位符由代码生成
        " AND (keywords <> '[]' OR place <> '')",
        [*session_ids],
    ).fetchall()
    changed = 0
    for row in rows:
        try:
            words = json.loads(row["keywords"] or "[]")
        except json.JSONDecodeError as exc:
            logger.warning(f"档案行 {row['id']} 的触发词不是合法 JSON，整列清空：{exc}")
            words = []
        words = [str(word) for word in words] if isinstance(words, list) else []
        kept = [word for word in words if nickname not in word]
        place = "" if nickname in str(row["place"] or "") else str(row["place"] or "")
        if kept == words and place == str(row["place"] or ""):
            continue
        conn.execute(
            "UPDATE archive_lines SET keywords = ?, place = ? WHERE id = ?",
            (json.dumps(kept, ensure_ascii=False), place, int(row["id"])),
        )
        changed += 1
    return changed


__all__ = [
    "LEGACY_SNAPSHOT_FULL_SESSIONS",
    "LEGACY_SNAPSHOT_MAX_SESSIONS",
    "ArchiveRepo",
    "delete_archive_lines_by_session",
    "delete_snapshot",
    "newest_snapshot_owner",
]
