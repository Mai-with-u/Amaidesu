"""问题反馈读接口的响应模型：游戏 Agent 记下的问题的列表与单条详情。"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field


class ProblemFeedbackSummary(BaseModel):
    """问题反馈列表的一行：她填的三项，加时间、场次、存档与有没有画面。"""

    id: int = Field(description="自增主键")
    live_session_id: Optional[int] = Field(description="记录所属场次；不在开播中记的记录为空")
    game: str = Field(description="游戏名（如 minecraft）")
    source: str = Field(description="记录来源（minecraft = 游戏 Agent 自己记的）")
    kind: str = Field(description="问题类型（blocked 想做但做不成 / unexpected 表现和预期对不上）")
    intent: str = Field(description="想做成什么")
    observed: str = Field(description="实际怎样")
    save_id: str = Field(description="存档编号；空串 = 不分存档或存档不明")
    save_name: str = Field(description="存档显示名（仅展示）")
    has_snapshot: bool = Field(description="证据里有没有画面（type 为 snapshot 的条目）")
    created_at_ms: int = Field(description="记录创建时刻（Unix 毫秒）")
    status: str = Field(description="解决状态（open 未解决 / closed 已解决）")
    closed_at_ms: Optional[int] = Field(description="标记解决的时刻（Unix 毫秒）；未解决为空")
    close_reason: str = Field(description="关闭原因（resolved / duplicate / not_planned）；未解决为空串")


class ProblemFeedbackCloseRequest(BaseModel):
    """标记解决请求体：人在管理后台选一个关闭原因。"""

    reason: Literal["resolved", "duplicate", "not_planned"] = Field(
        description="关闭原因（resolved 已解决 / duplicate 与另一条重复 / not_planned 不打算修）"
    )


class ProblemFeedbackListResponse(BaseModel):
    """问题反馈列表（新的在前）。"""

    items: List[ProblemFeedbackSummary] = Field(default_factory=list, description="问题反馈，新的在前")
    total: int = Field(description="当前筛选条件下的总条数")
    limit: int = Field(description="本页最多返回多少条")
    offset: int = Field(description="跳过前面多少条")


class ProblemFeedbackDetailResponse(ProblemFeedbackSummary):
    """单条问题反馈详情：摘要字段加完整证据列表。"""

    evidence: List[Dict[str, Any]] = Field(
        default_factory=list, description="程序附上的证据列表（每项带 type 字段，原样透传）"
    )


class ProblemFeedbackDeliveryResponse(BaseModel):
    """一次问题反馈推送的结果行（game_problem_feedback_delivery 表一行的透出）。"""

    id: int = Field(description="自增主键")
    feedback_id: int = Field(description="推的是哪条问题反馈")
    channel: str = Field(description="推送渠道（maigo_group 开发群消息 / github_issue GitHub issue）")
    success: bool = Field(description="推成与否")
    error: str = Field(description="没推成的原因；推成为空串")
    issue_url: str = Field(description="GitHub 渠道推成时的 issue 地址；其余为空串")
    created_at_ms: int = Field(description="这次推送的时刻（Unix 毫秒）")


class ProblemFeedbackDeliveryListResponse(BaseModel):
    """一条问题反馈的全部推送结果行（时间正序）。"""

    items: List[ProblemFeedbackDeliveryResponse] = Field(default_factory=list, description="推送结果行，时间正序")


class ProblemFeedbackIssueDraftResponse(BaseModel):
    """一条问题反馈的 issue 草稿：标题与正文均已完成玩家名替换。"""

    repo: str = Field(description="目标仓库 owner/repo；服务端无配置项，恒为空串，由弹窗填")
    title: str = Field(description="草稿标题（已替换玩家名）")
    body: str = Field(description="草稿正文（已替换玩家名）")


class ProblemFeedbackResendRequest(BaseModel):
    """手动重发请求体：目前只有开发群一个渠道。"""

    channel: Literal["maigo_group"] = Field(description="重发渠道，目前只有 maigo_group")


class ProblemFeedbackIssueCreateRequest(BaseModel):
    """直接创建 GitHub issue 的请求体。"""

    repo: str = Field(description="目标仓库，owner/repo 形态")
    title: str = Field(description="issue 标题")
    body: str = Field(description="issue 正文")


class ProblemFeedbackIssueUrlRequest(BaseModel):
    """贴回 issue 地址的请求体（人在 GitHub 网页自己开完 issue 后落账）。"""

    issue_url: str = Field(description="开好的 issue 地址（https://github.com/owner/repo/issues/编号）")
