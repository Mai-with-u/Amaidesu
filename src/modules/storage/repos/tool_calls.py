"""ToolCallRepo —— 工具调用记录（tool_calls）的写入与按场次聚合查询。

写入侧由 ``ToolCallRecorder``（场次归属解析 + 落库）调用；读侧是复盘看板
的工具调用统计（按工具聚合调用/成功/失败/拒回/时延）。只追加、无更新，
随场次删除级联清理。
"""

from __future__ import annotations

from typing import List

from src.modules.logging import get_logger
from src.modules.storage.models.tool_calls import (
    GAME_SIDE_INVOKING_AGENT,
    TOOL_CALL_ERROR_MESSAGE_MAX_LEN,
    TOOL_CALL_REJECTED_OUTCOMES,
    TOOL_SIDE_GAME,
    TOOL_SIDE_STREAMER,
    NewToolCall,
    ToolCallSideStats,
    ToolCallStats,
)
from src.modules.storage.repos._base import BaseRepo

logger = get_logger("ToolCallRepo")


class ToolCallRepo(BaseRepo):
    """工具调用记录仓储：埋点插入 + 按场次按工具聚合。"""

    async def insert(self, record: NewToolCall) -> int:
        """插入一条调用记录，返回行号。error_message 超长时截断。"""

        def _exec() -> int:
            with self._manager.transaction() as conn:
                cur = conn.execute(
                    "INSERT INTO tool_calls(live_session_id, tool_name, outcome, caller_source,"
                    " invoking_agent, round_id, started_ms, ended_ms, duration_ms, error_message)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        int(record.live_session_id),
                        record.tool_name,
                        record.outcome,
                        record.caller_source,
                        record.invoking_agent,
                        record.round_id,
                        int(record.started_ms),
                        int(record.ended_ms),
                        int(record.duration_ms),
                        record.error_message[:TOOL_CALL_ERROR_MESSAGE_MAX_LEN],
                    ),
                )
                return int(cur.lastrowid or 0)

        return await self._run_in_executor(_exec)

    async def aggregate_by_tool(self, *, live_session_id: int) -> List[ToolCallStats]:
        """某一场按工具聚合：调用总数、成功、失败、拒回、平均与最慢时延。

        拒回 = unknown_tool / disabled / circuit_tripped 三种短路结局合并计数。
        无记录的场次返回空列表。
        """

        def _exec() -> List[ToolCallStats]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT tool_name,"
                    " COUNT(*) AS total,"
                    " SUM(CASE WHEN outcome = 'success' THEN 1 ELSE 0 END) AS success_count,"
                    " SUM(CASE WHEN outcome = 'error' THEN 1 ELSE 0 END) AS error_count,"
                    " SUM(CASE WHEN outcome IN (?, ?, ?) THEN 1 ELSE 0 END) AS rejected_count,"
                    " AVG(duration_ms) AS avg_duration_ms,"
                    " MAX(duration_ms) AS slowest_duration_ms"
                    " FROM tool_calls WHERE live_session_id = ?"
                    " GROUP BY tool_name ORDER BY total DESC, tool_name ASC",
                    (*TOOL_CALL_REJECTED_OUTCOMES, int(live_session_id)),
                ).fetchall()
            return [
                ToolCallStats(
                    tool_name=str(row["tool_name"]),
                    total=int(row["total"]),
                    success_count=int(row["success_count"]),
                    error_count=int(row["error_count"]),
                    rejected_count=int(row["rejected_count"]),
                    avg_duration_ms=float(row["avg_duration_ms"]),
                    slowest_duration_ms=int(row["slowest_duration_ms"]),
                )
                for row in rows
            ]

        return await self._run_in_executor(_exec)

    async def aggregate_by_side(self, *, live_session_id: int) -> List[ToolCallSideStats]:
        """某一场按调用侧聚合（游戏侧 vs 主播侧），结局五态各自成列。

        分侧规则见 ``GAME_SIDE_INVOKING_AGENT``：invoking_agent 精确等于
        "minecraft" 归游戏侧，其余（含空串）归主播侧。无记录的侧不在结果里。
        """

        def _exec() -> List[ToolCallSideStats]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT CASE WHEN invoking_agent = ? THEN ? ELSE ? END AS side,"
                    " COUNT(*) AS total,"
                    " SUM(CASE WHEN outcome = 'success' THEN 1 ELSE 0 END) AS success_count,"
                    " SUM(CASE WHEN outcome = 'error' THEN 1 ELSE 0 END) AS error_count,"
                    " SUM(CASE WHEN outcome = 'unknown_tool' THEN 1 ELSE 0 END) AS unknown_tool_count,"
                    " SUM(CASE WHEN outcome = 'disabled' THEN 1 ELSE 0 END) AS disabled_count,"
                    " SUM(CASE WHEN outcome = 'circuit_tripped' THEN 1 ELSE 0 END) AS circuit_tripped_count,"
                    " AVG(duration_ms) AS avg_duration_ms,"
                    " MAX(duration_ms) AS slowest_duration_ms"
                    " FROM tool_calls WHERE live_session_id = ?"
                    " GROUP BY side ORDER BY side ASC",
                    (
                        GAME_SIDE_INVOKING_AGENT,
                        TOOL_SIDE_GAME,
                        TOOL_SIDE_STREAMER,
                        int(live_session_id),
                    ),
                ).fetchall()
            return [
                ToolCallSideStats(
                    side=str(row["side"]),
                    total=int(row["total"]),
                    success_count=int(row["success_count"]),
                    error_count=int(row["error_count"]),
                    unknown_tool_count=int(row["unknown_tool_count"]),
                    disabled_count=int(row["disabled_count"]),
                    circuit_tripped_count=int(row["circuit_tripped_count"]),
                    avg_duration_ms=float(row["avg_duration_ms"]),
                    slowest_duration_ms=int(row["slowest_duration_ms"]),
                )
                for row in rows
            ]

        return await self._run_in_executor(_exec)

    async def list_unknown_tool_names(self, *, live_session_id: int) -> List[str]:
        """某一场被模型幻觉出的工具名去重清单（unknown_tool 结局的 tool_name）。"""

        def _exec() -> List[str]:
            with self._manager.transaction() as conn:
                rows = conn.execute(
                    "SELECT DISTINCT tool_name FROM tool_calls"
                    " WHERE live_session_id = ? AND outcome = 'unknown_tool' ORDER BY tool_name",
                    (int(live_session_id),),
                ).fetchall()
            return [str(row["tool_name"]) for row in rows]

        return await self._run_in_executor(_exec)


__all__ = ["ToolCallRepo"]
