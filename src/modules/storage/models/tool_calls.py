"""工具调用记录（tool_calls 表）的数据契约。"""

from __future__ import annotations

from pydantic import BaseModel

# 结局取值（封闭五态）：执行路径两态 + 短路拒回三态
TOOL_CALL_OUTCOME_SUCCESS = "success"
TOOL_CALL_OUTCOME_ERROR = "error"
TOOL_CALL_OUTCOME_UNKNOWN_TOOL = "unknown_tool"
TOOL_CALL_OUTCOME_DISABLED = "disabled"
TOOL_CALL_OUTCOME_CIRCUIT_TRIPPED = "circuit_tripped"

# 短路拒回三态（未真正执行工具实现；统计里归为"拒回"）
TOOL_CALL_REJECTED_OUTCOMES = (
    TOOL_CALL_OUTCOME_UNKNOWN_TOOL,
    TOOL_CALL_OUTCOME_DISABLED,
    TOOL_CALL_OUTCOME_CIRCUIT_TRIPPED,
)

TOOL_CALL_OUTCOMES = (
    TOOL_CALL_OUTCOME_SUCCESS,
    TOOL_CALL_OUTCOME_ERROR,
    TOOL_CALL_OUTCOME_UNKNOWN_TOOL,
    TOOL_CALL_OUTCOME_DISABLED,
    TOOL_CALL_OUTCOME_CIRCUIT_TRIPPED,
)

# error_message 落库截断长度（失败文案可能很长，只留前段供排查）
TOOL_CALL_ERROR_MESSAGE_MAX_LEN = 500


class NewToolCall(BaseModel):
    """待落库的一次工具调用记录。"""

    live_session_id: int
    tool_name: str
    outcome: str
    caller_source: str = ""
    invoking_agent: str = ""
    round_id: str = ""
    started_ms: int
    ended_ms: int = 0
    duration_ms: int = 0
    error_message: str = ""


class ToolCallStats(BaseModel):
    """按工具聚合的单场统计（复盘看板工具分节数据源）。"""

    tool_name: str
    total: int
    success_count: int
    error_count: int
    rejected_count: int
    avg_duration_ms: float
    slowest_duration_ms: int


__all__ = [
    "TOOL_CALL_OUTCOMES",
    "TOOL_CALL_OUTCOME_CIRCUIT_TRIPPED",
    "TOOL_CALL_OUTCOME_DISABLED",
    "TOOL_CALL_OUTCOME_ERROR",
    "TOOL_CALL_OUTCOME_SUCCESS",
    "TOOL_CALL_OUTCOME_UNKNOWN_TOOL",
    "TOOL_CALL_REJECTED_OUTCOMES",
    "TOOL_CALL_ERROR_MESSAGE_MAX_LEN",
    "NewToolCall",
    "ToolCallStats",
]
