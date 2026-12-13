"""MaiGO 同步观测端点的响应模型（只读：MaiGOBridge 内存态与落盘队列的 JSON 镜像）。

``[maigo_sync]`` 未启用时桥接器不装配，status 端点只回 ``assembled=false``；
其余字段全部带缺省值，前端按"未启用"整段降级。同步内容类端点以
``available=false`` 表示读取服务未装配，空列表表示确实没有内容。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "MaigoBackfillCompleted",
    "MaigoBackfillResponse",
    "MaigoBackfillTotals",
    "MaigoBranchItem",
    "MaigoCheckinDetailResponse",
    "MaigoCheckinSummaryItem",
    "MaigoCheckinsResponse",
    "MaigoL0RecordItem",
    "MaigoL0RecordsResponse",
    "MaigoL0SessionItem",
    "MaigoL0SessionsResponse",
    "MaigoL2InteractionItem",
    "MaigoL2Response",
    "MaigoL2SocialFactItem",
    "MaigoPendingCheckinItem",
    "MaigoPendingCheckinResponse",
    "MaigoPendingCheckinSession",
    "MaigoPushedL1Item",
    "MaigoPushedL1Response",
    "MaigoReceivedItem",
    "MaigoReceivedResponse",
    "MaigoRemoteOverviewResponse",
    "MaigoRemoteSessionItem",
    "MaigoSignalItem",
    "MaigoSyncStatusResponse",
    "MaigoTopicCardStats",
    "MaigoWorldRecordItem",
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

    # 字段名与 StartupHistoryBackfiller.runtime_snapshot() 的 totals 子字典键一一对应
    l1_entries_total: int = Field(default=0, description="L1 主线事件条数")
    l0_sessions_total: int = Field(default=0, description="L0 原件书库场次数")
    world_records_total: int = Field(default=0, description="世界笔记与同伴名册条数")
    kg_relations_total: int = Field(default=0, description="L2 实体关系条数")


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


class MaigoPushedL1Item(BaseModel):
    """一条已回填给 MaiGO 的 L1 主线事件（按断点键回查本地原行）。"""

    idempotency_key: str = Field(..., description="回填事件幂等键（断点集合的键）")
    source: str = Field(default="", description="来源（archive_line / commitment / timeline_summary）")
    kind: str = Field(default="", description="事件类型（milestone / promise_update）")
    occurred_at_ms: int = Field(default=0, description="事件发生时刻（Unix 毫秒）")
    summary: str = Field(default="", description="事件摘要（与推送给 MaiGO 的 summary 一致）")
    verbatim: str = Field(default="", description="原文引用（与推送的 verbatim 一致）")
    save_id: Optional[str] = Field(default=None, description="关联游戏存档标识")
    live_session_id: Optional[int] = Field(default=None, description="归属场次；承诺类可为空")
    highlight: bool = Field(default=False, description="是否高亮档案行")
    promise_action: Optional[str] = Field(default=None, description="承诺动作（open/closed/void；仅承诺类）")
    missing: bool = Field(default=False, description="本地原行已不在，无法展示原文")


class MaigoPushedL1Response(BaseModel):
    """已回填 L1 事件分页清单。"""

    available: bool = Field(default=True, description="同步内容读取服务是否装配")
    items: List[MaigoPushedL1Item] = Field(default_factory=list, description="条目（按发生时刻倒序）")
    total: int = Field(default=0, description="集合内全部条数")


class MaigoL0SessionItem(BaseModel):
    """一场已回填进 L0 原件书库的直播场次。"""

    id: int = Field(..., description="本地场次主键")
    title: str = Field(default="", description="场次标题")
    platform: str = Field(default="", description="直播平台")
    started_at_ms: int = Field(default=0, description="开播时刻（Unix 毫秒）")
    ended_at_ms: Optional[int] = Field(default=None, description="收播时刻（Unix 毫秒）")
    record_count: int = Field(default=0, description="该场 L0 原件明细条数（四表合计）")


class MaigoL0SessionsResponse(BaseModel):
    """已回填 L0 场次分页清单。"""

    available: bool = Field(default=True, description="同步内容读取服务是否装配")
    items: List[MaigoL0SessionItem] = Field(default_factory=list, description="场次（按开播时刻倒序）")
    total: int = Field(default=0, description="已回填场次数")


class MaigoL0RecordItem(BaseModel):
    """一条 L0 原件记录（与回填补推给 MaiGO 的 archive_records 字段一致）。"""

    idempotency_key: str = Field(default="", description="记录幂等键")
    record_type: str = Field(default="", description="记录类型（archive_line/game_event/timeline_chunk/speech）")
    actor_role: str = Field(default="", description="行为角色")
    occurred_at_ms: int = Field(default=0, description="发生时刻（Unix 毫秒）")
    save_id: Optional[str] = Field(default=None, description="关联游戏存档标识")
    title: str = Field(default="", description="标题")
    content: str = Field(default="", description="内容（台词已按推送同规则遮名）")
    verbatim: str = Field(default="", description="原文引用")
    metadata: Dict[str, Any] = Field(default_factory=dict, description="附加元数据")
    missing: bool = Field(default=False, description="本地原行已不在，无法展示原文")


class MaigoL0RecordsResponse(BaseModel):
    """单场 L0 原件明细。"""

    available: bool = Field(default=True, description="同步内容读取服务是否装配")
    in_backfill: bool = Field(default=True, description="该场是否在回填断点内（false = 未回填过）")
    session: Optional[MaigoL0SessionItem] = Field(default=None, description="场次元数据")
    records: List[MaigoL0RecordItem] = Field(default_factory=list, description="原件记录（按发生时刻正序）")
    total: int = Field(default=0, description="本场记录条数")


class MaigoL2InteractionItem(BaseModel):
    """一条已回填的玩家互动（L2 图谱关系）。"""

    interaction_id: int = Field(..., description="本地互动记录主键")
    live_session_id: int = Field(default=0, description="归属场次")
    player_name: str = Field(default="", description="玩家显示名")
    game: str = Field(default="", description="游戏名")
    kind: str = Field(default="", description="互动类型")
    fact_text: str = Field(default="", description="可读事实句（与推送一致）")
    occurred_at_ms: int = Field(default=0, description="发生时刻（Unix 毫秒）")
    save_id: Optional[str] = Field(default=None, description="关联游戏存档标识")
    missing: bool = Field(default=False, description="本地原行已不在或已申请遗忘，无法展示")


class MaigoL2SocialFactItem(BaseModel):
    """一条已回填的现行社交事实。"""

    fact_id: int = Field(..., description="本地社交事实主键")
    game: str = Field(default="", description="游戏名")
    save_id: Optional[str] = Field(default=None, description="关联游戏存档标识")
    save_name: str = Field(default="", description="存档显示名")
    kind: str = Field(default="", description="事实类别")
    text: str = Field(default="", description="事实内容")
    quote: str = Field(default="", description="原文引用")
    status: str = Field(default="", description="当前状态（推送时为 active；此后可能已变化）")
    occurred_at_ms: int = Field(default=0, description="最后更新时刻（Unix 毫秒）")
    missing: bool = Field(default=False, description="本地原行已不在，无法展示原文")


class MaigoWorldRecordItem(BaseModel):
    """一条已回填的世界笔记或同伴名册记录。"""

    idempotency_key: str = Field(default="", description="记录幂等键")
    record_type: str = Field(default="", description="记录类型（work_doc / creature）")
    occurred_at_ms: int = Field(default=0, description="内容更新时刻（Unix 毫秒）")
    title: str = Field(default="", description="标题")
    content: str = Field(default="", description="内容")
    save_id: Optional[str] = Field(default=None, description="关联游戏存档/世界标识")
    metadata: Dict[str, Any] = Field(default_factory=dict, description="附加元数据")
    missing: bool = Field(default=False, description="该版本已被更新覆盖或删除，无法展示推送时原文")


class MaigoL2Response(BaseModel):
    """已回填 L2 内容分页清单（互动 / 社交事实 / 世界记录三桶，各自分页）。"""

    available: bool = Field(default=True, description="同步内容读取服务是否装配")
    interactions: List[MaigoL2InteractionItem] = Field(default_factory=list, description="玩家互动页")
    interactions_total: int = Field(default=0, description="玩家互动总条数")
    social_facts: List[MaigoL2SocialFactItem] = Field(default_factory=list, description="社交事实页")
    social_facts_total: int = Field(default=0, description="社交事实总条数")
    world: List[MaigoWorldRecordItem] = Field(default_factory=list, description="世界记录页")
    world_total: int = Field(default=0, description="世界记录总条数")


class MaigoCheckinSummaryItem(BaseModel):
    """一场签入成功的留档摘要（载荷留档只覆盖留档上线之后的场次）。"""

    live_session_id: int = Field(..., description="本地场次主键")
    title: str = Field(default="", description="场次标题")
    checkout_id: str = Field(default="", description="签出句柄")
    sent_at_ms: int = Field(default=0, description="签入成功时刻（Unix 毫秒）")
    discarded: bool = Field(default=False, description="是否为丢弃场标记补发")
    archive_line_count: int = Field(default=0, description="档案行条数")
    record_count: int = Field(default=0, description="L0 原件条数")
    promise_count: int = Field(default=0, description="承诺变更条数")
    interaction_count: int = Field(default=0, description="玩家互动条数")
    social_fact_count: int = Field(default=0, description="社交事实条数")


class MaigoCheckinsResponse(BaseModel):
    """签入留档分页清单。"""

    available: bool = Field(default=True, description="同步内容读取服务是否装配")
    items: List[MaigoCheckinSummaryItem] = Field(default_factory=list, description="留档场次（最近签入在前）")
    total: int = Field(default=0, description="留档总场数")


class MaigoCheckinDetailResponse(BaseModel):
    """单场签入留档详情（payload 为当次实际提交给 MaiGO 的请求体）。"""

    available: bool = Field(default=True, description="同步内容读取服务是否装配")
    found: bool = Field(default=False, description="该场是否有签入留档")
    live_session_id: int = Field(default=0, description="本地场次主键")
    title: str = Field(default="", description="场次标题")
    checkout_id: str = Field(default="", description="签出句柄")
    sent_at_ms: int = Field(default=0, description="签入成功时刻（Unix 毫秒）")
    discarded: bool = Field(default=False, description="是否为丢弃场标记补发")
    payload: Dict[str, Any] = Field(default_factory=dict, description="签入请求体原文")


class MaigoReceivedItem(BaseModel):
    """一条直播期从 MaiGO 收到的内容留档（字段随 kind 不同，未列出的原样透出）。

    kind=checkout_brief：开播简报（stable_brief/live_context/save_brief/open_promises/
    topic_cards/person_count）；kind=signal：跨端便条；kind=topic_used：话头选用；
    kind=board_message：留言板留言（summary/reaction/materials/source_branch/
    message_id/received_via）。
    """

    model_config = ConfigDict(extra="allow")

    kind: str = Field(
        default="",
        description="留档类型（checkout_brief / signal / topic_used / board_message）",
    )
    live_session_id: int = Field(default=0, description="归属场次；0 表示归属不明")
    received_at_ms: int = Field(default=0, description="留档时刻（Unix 毫秒）")


class MaigoReceivedResponse(BaseModel):
    """接收内容留档分页清单。"""

    available: bool = Field(default=True, description="同步内容读取服务是否装配")
    items: List[MaigoReceivedItem] = Field(default_factory=list, description="留档条目（最近在前）")
    total: int = Field(default=0, description="留档总条数")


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
