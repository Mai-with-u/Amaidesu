"""游戏问题反馈域数据契约（game_problem_feedback 表的读写模型）

``game_problem_feedback`` 一行 = 游戏 Agent 遇到问题时自己记下的一条问题反馈记录：
她填的三项（类型 kind、想做成什么 intent、实际怎样 observed）加程序自动附上的证据列表，
供运营者在管理后台查看与下播复盘读取。

时间字段统一毫秒（Unix epoch 毫秒）。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field

__all__ = ["GameProblemFeedbackRecord"]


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
