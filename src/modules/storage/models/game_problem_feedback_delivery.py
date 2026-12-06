"""游戏问题反馈推送结果域数据契约（game_problem_feedback_delivery 表的读写模型）

``game_problem_feedback_delivery`` 一行 = 把一条问题反馈推到外部渠道（开发群消息 /
GitHub issue）的一次结果：成与不成都追加一行，只追加、无更新无删除，
同一记录同一渠道可以有多行，最新的那行是当前状态。

时间字段统一毫秒（Unix epoch 毫秒）。
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "DELIVERY_CHANNEL_GITHUB_ISSUE",
    "DELIVERY_CHANNEL_MAIGO_GROUP",
    "DELIVERY_CHANNELS",
    "GameProblemFeedbackDeliveryRecord",
]

# 问题反馈推送渠道：开发群自动推 / GitHub issue 由人起草开出
DELIVERY_CHANNEL_MAIGO_GROUP = "maigo_group"
DELIVERY_CHANNEL_GITHUB_ISSUE = "github_issue"
DELIVERY_CHANNELS = (DELIVERY_CHANNEL_MAIGO_GROUP, DELIVERY_CHANNEL_GITHUB_ISSUE)


class GameProblemFeedbackDeliveryRecord(BaseModel):
    """一次问题反馈推送的结果行。"""

    model_config = ConfigDict(extra="forbid")

    id: int = Field(..., description="自增主键")
    feedback_id: int = Field(..., description="推的是哪条问题反馈（game_problem_feedback.id）")
    channel: str = Field(..., description="推送渠道（maigo_group / github_issue）")
    success: bool = Field(..., description="推成与否")
    error: str = Field(default="", description="没推成的原因；推成为空串")
    issue_url: str = Field(default="", description="GitHub 渠道推成时开出的 issue 地址；其余为空串")
    created_at_ms: int = Field(..., description="这次推送的时刻（毫秒）")
