"""GameProblemFeedbackDeliveryRepo —— 游戏问题反馈推送结果仓储（game_problem_feedback_delivery）。

每次把一条问题反馈推到外部渠道（开发群消息 / GitHub issue）追加一行结果，
成与不成都记；表只追加、无更新无删除。管理后台的问题反馈页按记录编号查推送结果，
问题反馈推送部件写行后发 ``game.problem_feedback.delivery_finished`` 事件。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from src.modules.storage.models.game_problem_feedback_delivery import GameProblemFeedbackDeliveryRecord
from src.modules.storage.repos._base import BaseRepo
from src.modules.utils.time_utils import now_ms

__all__ = ["GameProblemFeedbackDeliveryRepo"]

_SELECT_COLS = "id, feedback_id, channel, success, error, issue_url, created_at_ms"


def _record_from_row(row: Any) -> GameProblemFeedbackDeliveryRecord:
    return GameProblemFeedbackDeliveryRecord(
        id=int(row["id"]),
        feedback_id=int(row["feedback_id"]),
        channel=str(row["channel"]),
        success=bool(row["success"]),
        error=str(row["error"] or ""),
        issue_url=str(row["issue_url"] or ""),
        created_at_ms=int(row["created_at_ms"] or 0),
    )


class GameProblemFeedbackDeliveryRepo(BaseRepo):
    """game_problem_feedback_delivery 表的读写入口（问题反馈推送部件写行、后台读取）。"""

    async def create_delivery(
        self,
        *,
        feedback_id: int,
        channel: str,
        success: bool,
        error: str = "",
        issue_url: str = "",
        created_at_ms: Optional[int] = None,
    ) -> int:
        """追加一行推送结果，返回自增编号。

        ``created_at_ms`` 缺省 ``None`` 时取当前时刻；传入时用传入值（调用方要求
        事件载荷与落库行时刻一致时使用）。
        """
        ts = int(created_at_ms) if created_at_ms is not None else now_ms()

        def _exec() -> int:
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "INSERT INTO game_problem_feedback_delivery("
                    "feedback_id, channel, success, error, issue_url, created_at_ms"
                    ") VALUES (?, ?, ?, ?, ?, ?)",
                    (feedback_id, channel, int(success), error, issue_url, ts),
                )
                return int(cur.lastrowid or 0)

        return await self._run_in_executor(_exec)

    async def list_deliveries(self, feedback_id: int) -> List[GameProblemFeedbackDeliveryRecord]:
        """按时间正序列出一条问题反馈的全部推送结果行（同一时刻按编号正序）。"""

        def _exec() -> List[GameProblemFeedbackDeliveryRecord]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    f"SELECT {_SELECT_COLS} FROM game_problem_feedback_delivery"  # noqa: S608 常量列名
                    " WHERE feedback_id = ? ORDER BY created_at_ms ASC, id ASC",
                    (feedback_id,),
                ).fetchall()
                return [_record_from_row(row) for row in rows]

        return await self._run_in_executor(_exec)

    async def list_latest_deliveries(
        self, feedback_ids: Sequence[int]
    ) -> Dict[int, Dict[str, GameProblemFeedbackDeliveryRecord]]:
        """每个问题反馈记录每个渠道取时刻最新的那一行（并列取编号大的）。

        返回键是记录编号，值是渠道名 → 结果行的字典；传入的编号没有行时不出现在返回里。
        """

        def _exec() -> Dict[int, Dict[str, GameProblemFeedbackDeliveryRecord]]:
            if not feedback_ids:
                return {}
            placeholders = ", ".join("?" for _ in feedback_ids)
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    f"SELECT {_SELECT_COLS} FROM game_problem_feedback_delivery"  # noqa: S608 常量列名与占位符
                    f" WHERE feedback_id IN ({placeholders})"
                    " ORDER BY created_at_ms ASC, id ASC",
                    list(feedback_ids),
                ).fetchall()
            # 正序遍历，后到的覆盖先到的：循环结束时每个 (记录, 渠道) 键留的就是最新一行
            latest: Dict[int, Dict[str, GameProblemFeedbackDeliveryRecord]] = {}
            for row in rows:
                record = _record_from_row(row)
                latest.setdefault(record.feedback_id, {})[record.channel] = record
            return latest

        return await self._run_in_executor(_exec)
