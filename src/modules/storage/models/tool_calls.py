"""工具调用记录（tool_calls 表）的数据契约。"""

from __future__ import annotations

from pydantic import BaseModel

# 结局取值（封闭五态）的词汇声明在产生方 tools 层，此处引用同一组常量
from src.modules.tools.models import (
    TOOL_CALL_OUTCOME_CIRCUIT_TRIPPED,
    TOOL_CALL_OUTCOME_DISABLED,
    TOOL_CALL_OUTCOME_ERROR,
    TOOL_CALL_OUTCOME_SUCCESS,
    TOOL_CALL_OUTCOME_UNKNOWN_TOOL,
)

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


# 分侧规则：invoking_agent 是发起调用的 Agent 注册名。现装配里游戏侧只有
# minecraft 一个 Agent（架构目标"一种游戏对应一个游戏 Agent"），故精确等于
# "minecraft" 的调用归游戏侧，其余（streamer / 空串等）一律归主播侧。
TOOL_SIDE_GAME = "game"
TOOL_SIDE_STREAMER = "streamer"
GAME_SIDE_INVOKING_AGENT = "minecraft"


class ToolCallSideStats(BaseModel):
    """按调用侧聚合的单场统计（复盘看板"游戏侧 vs 主播侧"数据源）。"""

    side: str
    """调用侧：game=游戏 Agent 发起 / streamer=主播侧（含发起方未知的调用）。"""
    total: int
    success_count: int
    error_count: int
    unknown_tool_count: int
    """模型幻觉工具名（unknown_tool）笔数，体检结论"未知工具调用"的判定数据。"""
    disabled_count: int
    circuit_tripped_count: int
    avg_duration_ms: float
    slowest_duration_ms: int


__all__ = [
    "GAME_SIDE_INVOKING_AGENT",
    "TOOL_CALL_OUTCOMES",
    "TOOL_CALL_OUTCOME_CIRCUIT_TRIPPED",
    "TOOL_CALL_OUTCOME_DISABLED",
    "TOOL_CALL_OUTCOME_ERROR",
    "TOOL_CALL_OUTCOME_SUCCESS",
    "TOOL_CALL_OUTCOME_UNKNOWN_TOOL",
    "TOOL_CALL_REJECTED_OUTCOMES",
    "TOOL_CALL_ERROR_MESSAGE_MAX_LEN",
    "TOOL_SIDE_GAME",
    "TOOL_SIDE_STREAMER",
    "NewToolCall",
    "ToolCallSideStats",
    "ToolCallStats",
]
