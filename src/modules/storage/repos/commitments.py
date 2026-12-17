"""CommitmentRepo —— 承诺表仓储（commitments）。

承诺 = 她当众答应过、还没了结的事。行由三条路径写入：

- 每个正式场下播整理时「找新承诺」（带原话与登记场次）；
- 同一次整理里「了结旧承诺」（只在原状态 open 时改成 closed）；
- 运营者在 WebUI 手建、判误记（改成 void）或删除。

承诺表对模型只开放两种写操作：插入新行、把 open 改成 closed；判误记与删除是运营者的
动作。所以模型改不动运营者处理过的行——了结语句自带 status='open' 条件。
"""

from __future__ import annotations

import sqlite3
from typing import List, Optional, Sequence

from src.modules.storage.models.memory import Commitment
from src.modules.storage.migrations._common import table_exists
from src.modules.storage.repos._base import BaseRepo, like_contains as _like_contains
from src.modules.storage.repos.memory_index import purge_source_index_rows
from src.modules.utils.time_utils import now_ms

# 承诺行读面的列（与 Commitment 字段一一对应）
_COMMITMENT_COLUMNS = (
    "id, what, quote, evidence_chat_id, viewer_id, game, save_id, save_name, status,"
    " created_session_id, close_chat_id, close_quote, created_at_ms, updated_at_ms,"
    " target_player_id, evidence_game_chat_id, last_mentioned_session_id, close_source"
)


def delete_commitments_by_session(conn: sqlite3.Connection, *, live_session_id: int) -> int:
    """删除某一场登记的全部承诺，返回删除条数（场次改类型、删除场次时用）。

    模块级函数供跨表事务内的调用方复用同一条删除语句；CommitmentRepo 的异步方法
    只是它的事务包装。
    """
    cur = conn.execute("DELETE FROM commitments WHERE created_session_id=?", (int(live_session_id),))
    return int(cur.rowcount or 0)


def reopen_commitments_closed_by_session(
    conn: sqlite3.Connection,
    *,
    live_session_id: int,
    updated_at_ms: int,
    include_corrections: bool = True,
) -> int:
    """把"由这一场的台词（以及可选场内更正）了结/作废"的承诺放回未了结，返回条数。

    运营者在 WebUI 手动了结或判误记的行（``close_source='human'`` 或无来源编号）不受影响。
    - 改成彩排（``include_corrections=True``）：本场台词了结与场内更正结案的旧承诺一并还原；
    - 下播整理提交或重跑（``include_corrections=False``）：只还原上一轮整理用本场台词了结的承诺，
      保留本场已通过场内更正当场结案的承诺，避免整理提交将其误冲回 open。
    """
    if include_corrections:
        cur = conn.execute(
            "UPDATE commitments SET status='open', close_chat_id=NULL, close_quote=NULL, close_source='', updated_at_ms=?"
            " WHERE ("
            "   (status='closed' AND close_chat_id IN (SELECT id FROM live_chat WHERE live_session_id=?))"
            "   OR (close_source='correction' AND EXISTS ("
            "       SELECT 1 FROM memory_corrections mc"
            "       WHERE mc.commitment_id = commitments.id AND mc.live_session_id=?"
            "         AND mc.reverted_at_ms IS NULL AND mc.verdict <> 'progress'"
            "   ))"
            " )",
            (int(updated_at_ms), int(live_session_id), int(live_session_id)),
        )
    else:
        cur = conn.execute(
            "UPDATE commitments SET status='open', close_chat_id=NULL, close_quote=NULL, close_source='', updated_at_ms=?"
            " WHERE status='closed' AND close_chat_id IN (SELECT id FROM live_chat WHERE live_session_id=?)",
            (int(updated_at_ms), int(live_session_id)),
        )
    return int(cur.rowcount or 0)


def void_commitment_row(
    conn: sqlite3.Connection,
    *,
    commitment_id: int,
    close_source: str = "human",
    updated_at_ms: int,
) -> bool:
    """把一条承诺判成误记（status='void'），返回是否真的改到了行。

    模块级函数供跨表事务内的调用方复用同一条语句；CommitmentRepo 的异步方法只是它的事务包装。
    判 void 后该行不再该收进派生索引，同一事务里清掉它的全文与向量索引行。
    """
    cur = conn.execute(
        "UPDATE commitments SET status='void', close_source=?, updated_at_ms=? WHERE id=?",
        (str(close_source or ""), int(updated_at_ms), int(commitment_id)),
    )
    if cur.rowcount <= 0:
        return False
    purge_source_index_rows(conn, source="commitment", row_id=int(commitment_id))
    return True


def reopen_commitment_row(conn: sqlite3.Connection, *, commitment_id: int, updated_at_ms: int) -> bool:
    """把已结案或误判 void 的承诺放回未了结（清空结案信息），返回是否真的改到了行。

    已是 open 时幂等返回 False。重开不清理派生索引：closed 行本来就该收（资格条件只排除
    void），索引行继续有效；void 行的索引在判 void 时已清掉，重开后由索引任务按缺行补回。
    """
    cur = conn.execute(
        "UPDATE commitments SET status='open', close_chat_id=NULL, close_quote=NULL,"
        " close_source='', updated_at_ms=? WHERE id=? AND status <> 'open'",
        (int(updated_at_ms), int(commitment_id)),
    )
    return cur.rowcount > 0


def touch_commitments_mentioned(
    conn: sqlite3.Connection,
    *,
    commitment_ids: Sequence[int],
    live_session_id: int,
    updated_at_ms: int,
) -> int:
    """推进一批未了结承诺的最近提起场次；仅当本场不早于既有记录场次时更新（防止补整理旧场往回拨）。"""
    ids = sorted({int(item) for item in commitment_ids})
    if not ids:
        return 0
    placeholders = ",".join("?" for _ in ids)
    cur = conn.execute(
        f"UPDATE commitments SET last_mentioned_session_id=?, updated_at_ms=?"  # noqa: S608 占位符由代码生成
        f" WHERE status='open' AND id IN ({placeholders})"
        " AND ("
        "   last_mentioned_session_id IS NULL"
        "   OR COALESCE((SELECT s.started_at_ms FROM live_sessions s WHERE s.id = commitments.last_mentioned_session_id), 0)"
        "      <= COALESCE((SELECT cur.started_at_ms FROM live_sessions cur WHERE cur.id = ?), 0)"
        " )",
        (int(live_session_id), int(updated_at_ms), *ids, int(live_session_id)),
    )
    return int(cur.rowcount or 0)


class CommitmentRepo(BaseRepo):
    """commitments 表的读写面。"""

    async def insert_commitment(
        self,
        *,
        what: str,
        quote: str = "",
        evidence_chat_id: Optional[int] = None,
        viewer_id: Optional[int] = None,
        game: Optional[str] = None,
        save_id: str = "",
        save_name: str = "",
        created_session_id: Optional[int] = None,
        now_ms_value: Optional[int] = None,
    ) -> Optional[int]:
        """登记一条承诺，返回主键；同一句台词已登记过则返回 None（不重复建）。

        evidence_chat_id 有唯一约束：一句话最多登记成一条承诺，回滚重跑与同场重复整理
        都靠它挡住重复行。没有原话的手建条目该列为空；SQLite 视 NULL 互不相同，
        多条手建行不会互相冲突。
        """
        text = (what or "").strip()
        if not text:
            return None
        ts = int(now_ms_value if now_ms_value is not None else now_ms())

        def _exec() -> Optional[int]:
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "INSERT INTO commitments(what, quote, evidence_chat_id, viewer_id, game, save_id, save_name,"
                    " created_session_id, last_mentioned_session_id, created_at_ms, updated_at_ms)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT(evidence_chat_id) DO NOTHING",
                    (
                        text,
                        (quote or "").strip(),
                        evidence_chat_id,
                        viewer_id,
                        game,
                        save_id or "",
                        save_name or "",
                        created_session_id,
                        created_session_id,
                        ts,
                        ts,
                    ),
                )
                if cur.rowcount <= 0:
                    return None
                return int(cur.lastrowid or 0)

        return await self._run_in_executor(_exec)

    async def get_commitment(self, *, commitment_id: int) -> Optional[Commitment]:
        """按主键取一条承诺；不存在返回 None。"""

        def _exec() -> Optional[Commitment]:
            with self._manager.transaction() as conn:
                row = conn.execute(
                    f"SELECT {_COMMITMENT_COLUMNS} FROM commitments WHERE id=?",  # noqa: S608 列为代码内常量
                    (int(commitment_id),),
                ).fetchone()
                return Commitment.model_validate(dict(row)) if row else None

        return await self._run_in_executor(_exec)

    async def list_commitments(
        self,
        *,
        statuses: Optional[List[str]] = None,
        viewer_id: Optional[int] = None,
        game: Optional[str] = None,
        limit: int = 200,
        offset: int = 0,
        target_player_id: Optional[int] = None,
    ) -> List[Commitment]:
        """按状态/对象（观众或游戏玩家）/游戏筛选承诺，新的在前；没给的筛选项不过滤。"""
        conditions: List[str] = []
        params: List[object] = []
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            conditions.append(f"status IN ({placeholders})")
            params.extend(statuses)
        if viewer_id is not None:
            conditions.append("viewer_id=?")
            params.append(int(viewer_id))
        if game is not None:
            conditions.append("game=?")
            params.append(game)
        if target_player_id is not None:
            conditions.append("target_player_id=?")
            params.append(int(target_player_id))
        where_clause = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        params.extend([max(1, int(limit)), max(0, int(offset))])

        def _exec() -> List[Commitment]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    f"SELECT {_COMMITMENT_COLUMNS} FROM commitments {where_clause}"  # noqa: S608 条件由固定片段拼成
                    " ORDER BY id DESC LIMIT ? OFFSET ?",
                    params,
                ).fetchall()
                return [Commitment.model_validate(dict(row)) for row in rows]

        return await self._run_in_executor(_exec)

    async def close_commitment(
        self,
        *,
        commitment_id: int,
        close_chat_id: Optional[int] = None,
        close_quote: Optional[str] = None,
        close_source: str = "human",
        updated_at_ms: Optional[int] = None,
    ) -> bool:
        """把一条未了结的承诺记成已了结；运营者已处理过的（closed / void）不受影响。

        返回是否真的改到了行：False 说明这条早已不是 open（或不存在），调用方按
        「她说的话不改运营者已定的结论」处理。
        """
        ts = int(updated_at_ms if updated_at_ms is not None else now_ms())

        def _exec() -> bool:
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "UPDATE commitments SET status='closed', close_chat_id=?, close_quote=?, close_source=?, updated_at_ms=?"
                    " WHERE id=? AND status='open'",
                    (close_chat_id, (close_quote or None), str(close_source or ""), ts, int(commitment_id)),
                )
                return cur.rowcount > 0

        return await self._run_in_executor(_exec)

    async def void_commitment(
        self,
        *,
        commitment_id: int,
        close_source: str = "human",
        updated_at_ms: Optional[int] = None,
    ) -> bool:
        """运营者（或场内更正）判误记：转 void 留一行误记标记（保住「别再登记回来」的判据）。

        同一事务里清掉该行的全文与向量派生索引行（判 void 后不再该收）。
        """
        ts = int(updated_at_ms if updated_at_ms is not None else now_ms())

        def _exec() -> bool:
            with self._manager.transaction() as conn:
                return void_commitment_row(
                    conn,
                    commitment_id=int(commitment_id),
                    close_source=str(close_source or ""),
                    updated_at_ms=ts,
                )

        return await self._run_in_executor(_exec)

    async def reopen_commitment(
        self,
        *,
        commitment_id: int,
        updated_at_ms: Optional[int] = None,
    ) -> bool:
        """将已结案或误判 void 的承诺恢复为未了结 open（清空结案信息；已是 open 时幂等返回 False）。"""
        ts = int(updated_at_ms if updated_at_ms is not None else now_ms())

        def _exec() -> bool:
            with self._manager.transaction() as conn:
                return reopen_commitment_row(conn, commitment_id=int(commitment_id), updated_at_ms=ts)

        return await self._run_in_executor(_exec)

    async def touch_mentioned(
        self,
        *,
        commitment_ids: Sequence[int],
        live_session_id: int,
        updated_at_ms: Optional[int] = None,
    ) -> int:
        """推进一批未了结承诺的最近提起场次，返回更新条数。"""
        ts = int(updated_at_ms if updated_at_ms is not None else now_ms())

        def _exec() -> int:
            with self._manager.transaction() as conn:
                return touch_commitments_mentioned(
                    conn,
                    commitment_ids=commitment_ids,
                    live_session_id=int(live_session_id),
                    updated_at_ms=ts,
                )

        return await self._run_in_executor(_exec)

    async def delete_commitment(self, *, commitment_id: int) -> bool:
        """运营者删除一条承诺（彻底清掉，连误记标记行也不留）。"""

        def _exec() -> bool:
            with self._manager.transaction() as conn:
                cur = conn.execute("DELETE FROM commitments WHERE id=?", (int(commitment_id),))
                return cur.rowcount > 0

        return await self._run_in_executor(_exec)

    async def delete_by_session(self, *, live_session_id: int) -> int:
        """删除某一场登记的全部承诺，返回删除条数。

        场次类型从正式场改回彩排时用：那一场的话不该进正式记录。重新整理会重新登记。
        """

        def _exec() -> int:
            with self._manager.transaction() as conn:
                return delete_commitments_by_session(conn, live_session_id=int(live_session_id))

        return await self._run_in_executor(_exec)

    async def list_open_before_session(self, *, live_session_id: int, limit: int = 200) -> List[Commitment]:
        """这一场之前就已存在的未了结承诺（最老的在前）：下播整理拿它们去核对有没有做完。

        判据按场次先后，不按写入时刻：开播时补整理的上一场，它的承诺是在本场开播之后
        才写进库的，按写入时刻截断会漏掉。来源场次开播早于本场的才算——补整理或重新
        整理较早一场时，更晚场次登记的承诺不能拿来核对，否则前一场的台词会"了结"后一场
        才答应的事。手建条目（或来源场次已删）没有场次可比，按建条时刻不晚于本场下播算。
        """
        params: List[object] = [
            int(live_session_id),
            int(live_session_id),
            int(live_session_id),
            max(1, int(limit)),
        ]

        def _exec() -> List[Commitment]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    f"SELECT {_COMMITMENT_COLUMNS} FROM commitments AS c"  # noqa: S608 列为代码内常量
                    " WHERE c.status='open'"
                    " AND (c.created_session_id IS NULL OR c.created_session_id != ?)"
                    " AND CASE"
                    "  WHEN EXISTS (SELECT 1 FROM live_sessions s WHERE s.id = c.created_session_id)"
                    "  THEN (SELECT s.started_at_ms FROM live_sessions s WHERE s.id = c.created_session_id)"
                    "       < (SELECT cur.started_at_ms FROM live_sessions cur WHERE cur.id = ?)"
                    "  ELSE c.created_at_ms <= COALESCE("
                    "       (SELECT cur.ended_at_ms FROM live_sessions cur WHERE cur.id = ?), c.created_at_ms)"
                    " END"
                    " ORDER BY c.id ASC LIMIT ?",
                    params,
                ).fetchall()
                return [Commitment.model_validate(dict(row)) for row in rows]

        return await self._run_in_executor(_exec)

    async def count_commitments(self, *, statuses: Optional[List[str]] = None) -> int:
        """按状态数承诺条数；不给状态即全部。"""
        params: List[object] = []
        where_clause = ""
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            where_clause = f" WHERE status IN ({placeholders})"
            params.extend(statuses)

        def _exec() -> int:
            with self._manager.transaction() as conn:
                row = conn.execute(
                    f"SELECT COUNT(*) FROM commitments{where_clause}",  # noqa: S608 条件由固定片段拼成
                    params,
                ).fetchone()
                return int(row[0]) if row else 0

        return await self._run_in_executor(_exec)

    async def count_by_created_session(self, *, live_session_id: int) -> int:
        """数一数登记在某一场的承诺条数（单场记录页用；含各状态）。"""

        def _exec() -> int:
            with self._manager.transaction() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) FROM commitments WHERE created_session_id=?",
                    (int(live_session_id),),
                ).fetchone()
                return int(row[0]) if row else 0

        return await self._run_in_executor(_exec)


# -------------------- 隐私擦除（在调用方事务内执行） --------------------


def scrub_delete_commitments_of_viewers(conn: sqlite3.Connection, *, viewer_ids: Sequence[int]) -> int:
    """删除对这些观众（含模拟副本）的承诺行，返回删除行数；表不存在时跳过。"""
    if not viewer_ids or not table_exists(conn, "commitments"):
        return 0
    placeholders = ",".join("?" for _ in viewer_ids)
    cur = conn.execute(f"DELETE FROM commitments WHERE viewer_id IN ({placeholders})", list(viewer_ids))  # noqa: S608 占位符由代码生成
    return int(cur.rowcount or 0)


def scrub_replace_nickname_in_commitments(
    conn: sqlite3.Connection, *, nickname: str, label: str, session_ids: Sequence[int]
) -> int:
    """指定场次范围内（创建场次，或结清弹幕落在这些场次）的承诺文本里把昵称换成代称。

    ``what`` / ``quote`` / ``close_quote`` 三列逐列替换，返回受影响行数。
    """
    if not nickname or not session_ids:
        return 0
    sid_ph = ",".join("?" for _ in session_ids)
    cur = conn.execute(
        "UPDATE commitments SET what = REPLACE(what, ?, ?), quote = REPLACE(quote, ?, ?),"
        " close_quote = REPLACE(close_quote, ?, ?)"
        " WHERE ((created_session_id IN ({sid_ph})"
        "         OR close_chat_id IN (SELECT id FROM live_chat WHERE live_session_id IN ({sid_ph})))"
        "       AND (what LIKE ? ESCAPE '\\' OR quote LIKE ? ESCAPE '\\' OR close_quote LIKE ? ESCAPE '\\'))".format(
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
            *session_ids,
            _like_contains(nickname),
            _like_contains(nickname),
            _like_contains(nickname),
        ],
    )
    return int(cur.rowcount or 0)


__all__ = [
    "CommitmentRepo",
    "delete_commitments_by_session",
    "reopen_commitment_row",
    "reopen_commitments_closed_by_session",
    "touch_commitments_mentioned",
    "void_commitment_row",
]
