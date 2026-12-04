"""GameProblemFeedbackRepo —— 游戏问题反馈仓储（game_problem_feedback）。

游戏 Agent 遇到问题时自己记下的问题反馈记录：她填类型、想做成什么、实际怎样三项，
程序附上证据列表（JSON 数组，每项带 type 字段的字典，存取原样不做类型校验——
类型校验放在游戏 Agent 一侧）；运营者在管理后台查看、下播复盘读取。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from src.modules.storage.models.game_problem_feedback import GameProblemFeedbackRecord
from src.modules.storage.repos._base import BaseRepo
from src.modules.utils.time_utils import now_ms

__all__ = ["GameProblemFeedbackRepo"]


def _dump_evidence(evidence: Sequence[Mapping[str, Any]]) -> str:
    """证据列表序列化为 JSON 文本（ensure_ascii=False，保证昵称等非 ASCII 内容原样可替换）。"""
    return json.dumps(list(evidence), ensure_ascii=False, separators=(",", ":"))


def _parse_evidence(raw: Any) -> List[Dict[str, Any]]:
    """反序列化库里的 evidence JSON 文本；异常或非列表时安全回退空列表。"""
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    return [dict(item) for item in parsed if isinstance(item, Mapping)]


def _record_from_row(row: Any) -> GameProblemFeedbackRecord:
    return GameProblemFeedbackRecord(
        id=int(row["id"]),
        live_session_id=row["live_session_id"],
        game=str(row["game"]),
        save_id=str(row["save_id"] or ""),
        save_name=str(row["save_name"] or ""),
        source=str(row["source"]),
        kind=str(row["kind"]),
        intent=str(row["intent"]),
        observed=str(row["observed"]),
        evidence=_parse_evidence(row["evidence"]),
        created_at_ms=int(row["created_at_ms"] or 0),
    )


_SELECT_COLS = "id, live_session_id, game, save_id, save_name, source, kind, intent, observed, evidence, created_at_ms"


class GameProblemFeedbackRepo(BaseRepo):
    """game_problem_feedback 表的读写入口（游戏 Agent 记录问题、后台与复盘读取）。"""

    async def create_feedback(
        self,
        *,
        game: str,
        source: str,
        kind: str,
        intent: str,
        observed: str,
        evidence: Sequence[Mapping[str, Any]] = (),
        save_id: str = "",
        save_name: str = "",
        live_session_id: Optional[int] = None,
        created_at_ms: Optional[int] = None,
    ) -> int:
        """创建一条问题反馈记录，返回自增编号。

        ``created_at_ms`` 缺省 ``None`` 时取当前时刻；传入时用传入值（调用方注入
        时钟、要求事件载荷与落库行时刻一致时使用）。
        """
        evidence_json = _dump_evidence(evidence)
        ts = int(created_at_ms) if created_at_ms is not None else now_ms()

        def _exec() -> int:
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "INSERT INTO game_problem_feedback("
                    "live_session_id, game, save_id, save_name, source, kind, intent, observed, evidence, created_at_ms"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (live_session_id, game, save_id, save_name, source, kind, intent, observed, evidence_json, ts),
                )
                return int(cur.lastrowid or 0)

        return await self._run_in_executor(_exec)

    async def get_feedback(self, feedback_id: int) -> Optional[GameProblemFeedbackRecord]:
        """按编号取一条记录；没有返回 ``None``。"""

        def _exec() -> Optional[GameProblemFeedbackRecord]:
            with self._manager.transaction() as conn:
                row = conn.execute(
                    f"SELECT {_SELECT_COLS} FROM game_problem_feedback WHERE id = ?",  # noqa: S608 常量列名
                    (feedback_id,),
                ).fetchone()
                if row is None:
                    return None
                return _record_from_row(row)

        return await self._run_in_executor(_exec)

    async def list_feedback(
        self,
        *,
        live_session_id: Optional[int] = None,
        kind: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Tuple[List[GameProblemFeedbackRecord], int]:
        """按创建时刻倒序列出记录，同时返回符合条件的总数。

        ``live_session_id`` / ``kind`` 为 ``None`` 表示不加该条件；给了值则只列该场次 /
        该类型的记录。
        """
        conditions: List[str] = []
        params: List[object] = []
        if live_session_id is not None:
            conditions.append("live_session_id = ?")
            params.append(live_session_id)
        if kind is not None:
            conditions.append("kind = ?")
            params.append(kind)
        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""

        def _exec() -> Tuple[List[GameProblemFeedbackRecord], int]:
            with self._manager.transaction() as conn:
                total = int(
                    conn.execute(f"SELECT COUNT(*) AS n FROM game_problem_feedback{where}", params).fetchone()["n"]
                )  # noqa: S608 常量表名与列名
                rows = conn.execute(
                    f"SELECT {_SELECT_COLS} FROM game_problem_feedback{where}"  # noqa: S608 常量列名
                    " ORDER BY created_at_ms DESC, id DESC LIMIT ? OFFSET ?",
                    [*params, limit, offset],
                ).fetchall()
                return [_record_from_row(row) for row in rows], total

        return await self._run_in_executor(_exec)

    async def replace_evidence(self, feedback_id: int, evidence: Sequence[Mapping[str, Any]]) -> bool:
        """把一条记录的证据列表整体替换；记录不存在返回 ``False``。"""
        evidence_json = _dump_evidence(evidence)

        def _exec() -> bool:
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "UPDATE game_problem_feedback SET evidence = ? WHERE id = ?",
                    (evidence_json, feedback_id),
                )
                return cur.rowcount > 0

        return await self._run_in_executor(_exec)
