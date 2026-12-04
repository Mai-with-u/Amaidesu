"""问题反馈读接口的响应模型：游戏 Agent 记下的问题的列表与单条详情。"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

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
