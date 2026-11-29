"""MaiGO 同步观测端点的响应模型（只读：MaiGOBridge 内存态与落盘队列的 JSON 镜像）。

``[maigo_sync]`` 未启用时桥接器不装配，status 端点只回 ``assembled=false``；
其余字段全部带缺省值，前端按"未启用"整段降级。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

__all__ = [
    "MaigoBackfillCompleted",
    "MaigoBackfillResponse",
    "MaigoBackfillTotals",
    "MaigoBranchItem",
    "MaigoPendingCheckinItem",
    "MaigoPendingCheckinResponse",
    "MaigoPendingCheckinSession",
    "MaigoRemoteOverviewResponse",
    "MaigoRemoteSessionItem",
    "MaigoSignalItem",
    "MaigoSyncStatusResponse",
    "MaigoTopicCardStats",
]


class MaigoSignalItem(BaseModel):
    """一条未结案的跨端便条（来自副屏群聊/私聊的实时事项）。"""

    signal_id: int = Field(..., description="MaiGO 服务端信令编号")
    kind: str = Field(default="", description="事项类型（如 action / post）")
    requester: str = Field(default="", description="发起人昵称")
    content: str = Field(default="", description="事项内容")
    status: str = Field(default="pending", description="办理状态（pending/delivered/accepted/done/deferred）")
    reply_back: bool = Field(default=True, description="是否需要把办理结果回传副屏")
    reply_note: str = Field(default="", description="已回传的办理结果说明")
    created_at_ms: int = Field(default=0, description="事项创建时刻（Unix 毫秒）")


class MaigoTopicCardStats(BaseModel):
    """本场签出的跨端话头卡消费进度。"""

    total: int = Field(default=0, description="签出的话头卡总数")
    used: int = Field(default=0, description="已被主播选用的话头卡数")


class MaigoPendingCheckinSession(BaseModel):
    """一场已完成但签入尚未成功的场次（签入重试中或即将落盘待补推）。"""

    live_session_id: int = Field(..., description="本地场次主键")
    title: str = Field(default="", description="场次标题")
    started_at_ms: int = Field(default=0, description="开播时刻（Unix 毫秒）")
    ended_at_ms: Optional[int] = Field(default=None, description="收播时刻（Unix 毫秒）")
    discarded: bool = Field(default=False, description="是否为丢弃场（空场/被删，只补一个丢弃标记）")


class MaigoSyncStatusResponse(BaseModel):
    """MaiGO 同步桥接器的运行态快照。"""

    assembled: bool = Field(..., description="桥接器是否装配（false = [maigo_sync].enabled 未开或地址未配）")
    branch_id: str = Field(default="", description="向 MaiGO 自报的分支标识")
    base_url: str = Field(default="", description="MaiGO 服务端根地址")
    live: bool = Field(default=False, description="当前是否有已签出的正式直播场次")
    live_session_id: Optional[int] = Field(default=None, description="进行中场次的本地主键")
    session_title: str = Field(default="", description="进行中场次的标题")
    segment_title: str = Field(default="", description="当前环节名")
    started_at_ms: Optional[int] = Field(default=None, description="本场开播时刻（Unix 毫秒）")
    save_id: Optional[str] = Field(default=None, description="当前游戏存档标识")
    checkout_id: str = Field(default="", description="本场签出句柄")
    brief_etag: str = Field(default="", description="本场冻结的跨端简报版本标识")
    checkout_failed_sessions: List[int] = Field(
        default_factory=list, description="签出失败、本场按单机模式继续的场次列表"
    )
    topic_cards: MaigoTopicCardStats = Field(default_factory=MaigoTopicCardStats, description="话头卡消费进度")
    consumed_seed_count: int = Field(default=0, description="本场累计选用的话头编号数")
    pending_seed_count: int = Field(default=0, description="等待随下一次心跳回传的话头编号数")
    open_signals: List[MaigoSignalItem] = Field(default_factory=list, description="未结案的跨端便条（按到达先后排列）")
    heartbeat_interval_ms: int = Field(default=0, description="心跳间隔（毫秒）")
    heartbeat_loop_alive: bool = Field(default=False, description="心跳循环任务是否在跑（仅直播中为 true）")
    sse_loop_alive: bool = Field(default=False, description="SSE 实时通知流任务是否在跑（仅直播中为 true）")
    last_heartbeat_ok_ms: int = Field(default=0, description="最近一次成功心跳的时刻；0 表示本场从未成功")
    last_error: str = Field(default="", description="最近一次失败的摘要（成功心跳后清空）")
    sessions_pending_checkin: List[MaigoPendingCheckinSession] = Field(
        default_factory=list, description="签入尚未成功的场次（含丢弃场的标记补发）"
    )


class MaigoBackfillTotals(BaseModel):
    """本轮回填开始时的待送总量（进度分母）。"""

    l1_entries: int = Field(default=0, description="L1 主线事件条数")
    l0_sessions: int = Field(default=0, description="L0 原件书库场次数")
    world_records: int = Field(default=0, description="世界笔记与同伴名册条数")
    kg_relations: int = Field(default=0, description="L2 实体关系条数")


class MaigoBackfillCompleted(BaseModel):
    """落盘断点的已完成集合计数（跨启动累计）。"""

    sessions: int = Field(default=0, description="L1 已完结场次数")
    commitments: int = Field(default=0, description="已回填承诺条数")
    archive_sessions: int = Field(default=0, description="L0 已完结场次数")
    knowledge_sessions: int = Field(default=0, description="L2 已完结场次数")
    knowledge_interactions: int = Field(default=0, description="已回填玩家互动条数")
    social_facts: int = Field(default=0, description="已回填社交事实条数")
    world_keys: int = Field(default=0, description="已回填世界笔记/同伴键数")
    updated_at_ms: int = Field(default=0, description="断点最后推进时刻；0 表示尚未写过")


class MaigoBackfillResponse(BaseModel):
    """历史回填运行态与断点计数。"""

    available: bool = Field(..., description="回填器是否装配（false = 未启用自动回填或缺本地库）")
    running: bool = Field(default=False, description="当前是否正在回填")
    layer: str = Field(default="", description="当前层（L1 主线 / L0 原件 / L2 图谱；空 = 未在跑）")
    layer_detail: str = Field(default="", description="当前层的细粒度位置（如 场次 3/12）")
    totals: MaigoBackfillTotals = Field(default_factory=MaigoBackfillTotals, description="本轮回填的待送总量")
    sent_total: int = Field(default=0, description="本轮回填已送达条数")
    started_at_ms: Optional[int] = Field(default=None, description="本轮回填开始时刻")
    finished_at_ms: Optional[int] = Field(default=None, description="本轮回填收尾时刻")
    last_error: str = Field(default="", description="最近一次导致回填暂停的错误摘要")
    completed: MaigoBackfillCompleted = Field(default_factory=MaigoBackfillCompleted, description="落盘断点计数")


class MaigoPendingCheckinItem(BaseModel):
    """一条待补推的签入欠账（签入重试用尽后落盘）。"""

    checkout_id: str = Field(..., description="MaiGO 签出句柄（补推目标）")
    live_session_id: int = Field(default=0, description="本地场次主键；旧格式记录为 0")
    title: str = Field(default="", description="场次标题；旧格式记录为空")
    failed_at_ms: int = Field(default=0, description="落盘时刻（Unix 毫秒）；旧格式记录为 0")
    error_text: str = Field(default="", description="最后一次签入失败的摘要")
    overview_head: str = Field(default="", description="本场档案概览的开头片段")
    archive_line_count: int = Field(default=0, description="待推档案行条数")
    record_count: int = Field(default=0, description="待推 L0 原件条数")
    promise_count: int = Field(default=0, description="待推承诺变更条数")
    interaction_count: int = Field(default=0, description="待推玩家互动条数")
    social_fact_count: int = Field(default=0, description="待推社交事实条数")
    discarded: bool = Field(default=False, description="是否为丢弃场的标记补发")


class MaigoPendingCheckinResponse(BaseModel):
    """待补推队列全量（就地 JSONL 队列的镜像）。"""

    items: List[MaigoPendingCheckinItem] = Field(default_factory=list, description="按落盘先后排列的欠账")


class MaigoBranchItem(BaseModel):
    """MaiGO 侧一个接入分支的在线态。"""

    branch_id: str = Field(..., description="分支标识（amaidesu / maibot 等）")
    mode: str = Field(default="", description="分支工作模式（如 streaming）")
    status: str = Field(default="", description="在线状态（online / offline 等）")
    detail: Dict[str, Any] = Field(default_factory=dict, description="分支自报的附加信息")
    last_seen_ms: int = Field(default=0, description="分支最后心跳时刻（Unix 毫秒）")


class MaigoRemoteSessionItem(BaseModel):
    """MaiGO 侧最近一次签出场次的镜像行。"""

    branch_id: str = Field(default="", description="签出分支")
    external_session_id: str = Field(default="", description="签出方自报的场次标识")
    title: str = Field(default="", description="场次标题")
    active: bool = Field(default=False, description="签出是否仍然活跃（未签入）")
    started_at_ms: int = Field(default=0, description="签出时刻（Unix 毫秒）")
    last_heartbeat_ms: int = Field(default=0, description="最后心跳时刻（Unix 毫秒）")
    ended_at_ms: Optional[int] = Field(default=None, description="签入完成时刻（Unix 毫秒）")


class MaigoRemoteOverviewResponse(BaseModel):
    """MaiGO 服务端在线态查询结果（查询失败不抛错，reachable=false + 摘要）。"""

    ok: bool = Field(..., description="服务端查询是否成功（false = 离线、超时或被拒收）")
    error: str = Field(default="", description="失败原因摘要")
    branches: List[MaigoBranchItem] = Field(default_factory=list, description="各接入分支在线态")
    recent_sessions: List[MaigoRemoteSessionItem] = Field(default_factory=list, description="最近签出的场次")
