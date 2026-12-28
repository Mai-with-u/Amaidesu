"""
Agent 控制 API Schema

定义 /api/v1/agents 控制端点的请求与响应数据模型。
"""

from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class AgentSummary(BaseModel):
    """Agent 列表条目（运行态 + 配置态 enabled 标记）"""

    name: str
    description: str = ""
    state: str
    heartbeat_ms: int
    is_alive: bool
    restart_count: int
    enabled: bool


class AgentListResponse(BaseModel):
    """Agent 列表响应"""

    agents: list[AgentSummary] = []


class AgentStateResponse(BaseModel):
    """单个 Agent 运行状态响应"""

    name: str
    description: str = ""
    state: str
    heartbeat_ms: int
    is_alive: bool
    restart_count: int


class AgentControlAction(str, Enum):
    """Agent 框架级控制动作"""

    PAUSE = "pause"
    RESUME = "resume"
    SHUTDOWN = "shutdown"
    RESTART = "restart"


class AgentControlRequest(BaseModel):
    """Agent 控制请求体。

    ``confirm``：shutdown / restart 属高风险动作（停机 / 重建实例），缺省
    False，缺确认时端点以 400 拒绝；pause / resume 不要求。
    """

    action: str
    confirm: bool = False


class AgentControlResponse(BaseModel):
    """Agent 控制响应"""

    success: bool
    action: str
    name: str
    message: str
    state: Optional[str] = None


class AgentPromptRequest(BaseModel):
    """Agent 递话请求体（运营提醒/插话：纯文本留言，不派新任务）"""

    content: str


class AgentPromptResponse(BaseModel):
    """Agent 递话响应"""

    delivered: bool


class AgentCancelTaskRequest(BaseModel):
    """任务硬取消请求体（理由可选，随停手通知原文转给执行 Agent）"""

    reason: str = ""


class AgentCancelTaskResponse(BaseModel):
    """任务硬取消响应"""

    cancelled: bool


class AgentStopRequest(BaseModel):
    """急停请求体（理由可选；``cancel_delegations`` 为真时连委派单一起撤）"""

    reason: str = ""
    cancel_delegations: bool = False


class AgentStopResponse(BaseModel):
    """急停响应"""

    stopped: bool
    message: str | None = None
    stopping: list[str] | None = None
    completed: list[str] | None = None
    pending: list[str] | None = None
    cancelled: list[str] | None = None


class AgentDelegateRequest(BaseModel):
    """运营直派任务请求体（自然语言指令，派新活有委派记录）"""

    instruction: str


class AgentDelegateResponse(BaseModel):
    """运营直派受理回执（目标忙时排进委派队列：queued 为真，queue_position 从 1 起）"""

    accepted: bool
    task_id: str
    executor: str
    queued: bool = False
    queue_position: int = 0


class MemoTodoItem(BaseModel):
    """minecraft 待办条目（minecraft_todo 文档元素）"""

    content: str
    status: str = "pending"


class AgentMemoResponse(BaseModel):
    """Agent 备忘录/待办快照（只读观测；仅 GET，无任何写端点）。

    ``notebook`` / ``todos`` / ``reports`` 三态三元组，当前只有 minecraft
    目标提供；不提供快照的 Agent（如主播）由端点返回 404。展示辅助字段
    （上一场留下标记、本场改写计数与最近改写时刻、钉住规矩、在等主播定夺的
    上报）只有 minecraft 快照携带，缺省值覆盖未提供的情形。
    """

    name: str
    notebook: str = ""
    todos: Optional[List[MemoTodoItem]] = None
    reports: Optional[List[Dict[str, Any]]] = None
    notebook_from_last_session: bool = False
    notebook_write_count: int = 0
    notebook_updated_at_ms: int = 0
    pinned_rules: List[str] = Field(default_factory=list)
    session_rules: List[str] = Field(default_factory=list)
    pending_escalation: Optional[Dict[str, Any]] = None


class LeadReadinessItemResponse(BaseModel):
    """自主领航就绪分项判定结果（一项一个检查点）。"""

    label: str
    ok: bool


class CandidateLeadReadinessResponse(BaseModel):
    """单个候选 Agent 的就绪明细（三态：ready / pending_live / fault + 分项与原因）。"""

    name: str = ""
    ready: bool
    state: str
    reason: str = ""
    items: List[LeadReadinessItemResponse] = []


class LeadStateResponse(BaseModel):
    """动态主从状态响应（GET / POST /api/v1/agents/lead）。"""

    mode: str
    lead_agent: str
    override: str
    enabled: bool
    candidates: List[str] = []
    ready_candidates: List[str] = []
    # 每个候选的分项就绪明细；旧后端无此字段，前端按缺省空列表兼容
    candidate_readiness: List[CandidateLeadReadinessResponse] = []
    since_ms: int
    reason: str = ""


class LeadSwitchRequest(BaseModel):
    """动态主从人工切换请求体（target: 'auto' / 'streamer' / 具体候选 Agent 名）。"""

    target: str
    reason: str = ""


class LeadSuggestRequest(BaseModel):
    """建议通道请求体（POST /api/v1/agents/lead/suggest）。

    非强杀转达：建议不打断在跑目标、不建委派记录。``content`` 非空（空串
    由 pydantic 校验拒绝，422）；``target`` 缺省时转达给当前主控游戏 Agent。
    """

    content: str = Field(..., min_length=1, description="建议内容全文（非空）")
    target: Optional[str] = Field(default=None, description="建议指向的目标 Agent 注册名；缺省转给当前主控")


class LeadSuggestResponse(BaseModel):
    """建议通道回执（业务结果一律 200，含 accepted=false 的拒收，由前端渲染）。"""

    accepted: bool = Field(..., description="是否受理成功（已转达给主控方）")
    target: str = Field(..., description="建议最终指向的目标 Agent 注册名")
    lead_agent: str = Field(default="", description="转达时的当前主控 Agent 注册名；未知为空串")
    reason: str = Field(default="", description="拒收时的失败码说明；受理成功为空串")
