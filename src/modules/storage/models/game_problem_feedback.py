"""游戏问题反馈域数据契约（game_problem_feedback 表的读写模型）

``game_problem_feedback`` 一行 = 游戏 Agent 遇到问题时自己记下的一条问题反馈记录：
她填的三项（类型 kind、想做成什么 intent、实际怎样 observed）加程序自动附上的证据列表，
供运营者在管理后台查看与下播复盘读取。

解决状态（status / closed_at_ms / close_reason）只有人在管理后台标记：closed 表示这条
记录处理完毕，撤销标记 = 三值一起清回 open。

时间字段统一毫秒（Unix epoch 毫秒）。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "FEEDBACK_CLOSE_REASON_DUPLICATE",
    "FEEDBACK_CLOSE_REASON_NOT_PLANNED",
    "FEEDBACK_CLOSE_REASON_RESOLVED",
    "FEEDBACK_CLOSE_REASONS",
    "FEEDBACK_STATUS_CLOSED",
    "FEEDBACK_STATUS_OPEN",
    "FEEDBACK_STATUSES",
    "GameProblemFeedbackRecord",
]

# 解决状态：open 待处理 / closed 处理完毕；两值永不扩值
FEEDBACK_STATUS_OPEN = "open"
FEEDBACK_STATUS_CLOSED = "closed"
FEEDBACK_STATUSES = (FEEDBACK_STATUS_OPEN, FEEDBACK_STATUS_CLOSED)

# 关闭原因：resolved 已解决 / duplicate 与另一条重复 / not_planned 不打算修
FEEDBACK_CLOSE_REASON_RESOLVED = "resolved"
FEEDBACK_CLOSE_REASON_DUPLICATE = "duplicate"
FEEDBACK_CLOSE_REASON_NOT_PLANNED = "not_planned"
FEEDBACK_CLOSE_REASONS = (
    FEEDBACK_CLOSE_REASON_RESOLVED,
    FEEDBACK_CLOSE_REASON_DUPLICATE,
    FEEDBACK_CLOSE_REASON_NOT_PLANNED,
)


class GameProblemFeedbackRecord(BaseModel):
    """一条游戏问题反馈记录。"""

    model_config = ConfigDict(extra="forbid")

    id: int = Field(..., description="自增主键")
    live_session_id: Optional[int] = Field(default=None, description="记录所属场次；不在开播中记的记录为空")
    game: str = Field(..., description="游戏名（如 minecraft）")
    save_id: str = Field(default="", description="存档编号；空串 = 不分存档或存档不明")
    save_name: str = Field(default="", description="存档显示名（仅展示）")
    source: str = Field(..., description="谁写的记录（现固定为 minecraft）")
    kind: str = Field(..., description="问题类型（blocked 想做但做不成 / unexpected 表现和预期对不上）")
    intent: str = Field(..., description="想做成什么")
    observed: str = Field(..., description="实际怎样")
    evidence: List[Dict[str, Any]] = Field(default_factory=list, description="程序附上的证据列表（每项带 type 字段）")
    created_at_ms: int = Field(default=0, description="记录创建时刻（毫秒）")
    status: str = Field(default=FEEDBACK_STATUS_OPEN, description="解决状态（open 待处理 / closed 处理完毕）")
    closed_at_ms: Optional[int] = Field(default=None, description="标记关闭的时刻（毫秒）；未解决为空")
    close_reason: str = Field(default="", description="关闭原因（resolved / duplicate / not_planned）；未解决为空串")
