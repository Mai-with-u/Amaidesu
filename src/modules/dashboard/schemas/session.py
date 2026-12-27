"""直播场次 API Schema

定义场次列表、生命周期控制与时间线回看端点的请求/响应模型。
"""

from typing import Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field

from src.modules.storage.models.memory import SettleReport
from src.modules.types.session_kind import SESSION_KIND_LIVE, SessionKind
from src.modules.types.session_state import SessionState


class SessionItem(BaseModel):
    """场次列表条目"""

    live_session_id: int = Field(..., description="场次主键（live_sessions.id）")
    source: str = Field(default="manual", description="场次来源：manual / replay / generate / legacy")
    kind: SessionKind = Field(default=SESSION_KIND_LIVE, description="场次类型：live=正式 / rehearsal=彩排")
    state: SessionState = Field(
        description="场次状态（后端单点判定）：active / residual / rehearsal / settling / retries_exhausted / settled / migration_marked / reviewed"
    )
    settle_failure: Optional[str] = Field(default=None, description="整理报告里的失败原因；没有报告或读不懂为 null")
    title: Optional[str] = Field(default=None, description="场次标题；未命名为 null，开播默认时间名不会出现在接口里")
    notes: Optional[str] = Field(default=None, description="运营者手写的场次备注（自由文本）")
    overview: Optional[str] = Field(default=None, description="模型写的这场概览（这场发生了什么；空 = 还没生成）")
    room_id: str = Field(default="", description="房间/频道标识（普通属性）")
    platform: str = Field(default="", description="平台标识")
    started_at_ms: int = Field(..., description="开始时刻（Unix 毫秒）")
    ended_at_ms: Optional[int] = Field(default=None, description="结束时刻（Unix 毫秒）；NULL=进行中")
    message_count: int = Field(default=0, description="本场次消息数（live_chat 行数）")
    is_active: bool = Field(default=False, description="是否为当前进行中的显式场次")
    settled_at_ms: Optional[int] = Field(default=None, description="整理完成时刻（Unix 毫秒）；NULL=尚未整理完成")
    settle_attempts: int = Field(default=0, description="自动重新整理已尝试的次数")
    reviewed_at_ms: Optional[int] = Field(default=None, description="运营者标已审的时刻（Unix 毫秒）；NULL=尚未标已审")
    speech_count: Optional[int] = Field(
        default=None,
        description="本场主播发言条数（live_chat 中 sender_role='assistant' 行计数；响应页内条目回填，仓储未装配为 null）",
    )
    danmaku_count: Optional[int] = Field(
        default=None,
        description="本场观众弹幕条数（live_chat 中 danmaku 行计数，排除 simulated=1 的模拟注入；响应页内条目回填，仓储未装配为 null）",
    )
    gift_cny: Optional[float] = Field(
        default=None,
        description=(
            "本场付费礼物折算人民币合计（元；gifts 按 to_cny 折算、super_chats 同口径并入；"
            "无可折算付费为 null，与 0 元区分；响应页内条目回填，仓储未装配为 null）"
        ),
    )
    visitor_count: Optional[int] = Field(
        default=None,
        description="本场进过直播间的去重人数（viewer_visits 按 DISTINCT viewer_id 计数，排除模拟注入；响应页内条目回填，仓储未装配为 null）",
    )
    like_total: Optional[int] = Field(
        default=None,
        description="本场观众点赞总次数（viewer_likes 按推送携带次数求和，排除模拟注入；响应页内条目回填，仓储未装配为 null）",
    )
    llm_cost: Optional[float] = Field(
        default=None,
        description=(
            "本场 LLM 调用花费（元；llm_usage 按场求和，按 model.toml 所配单价折算的"
            "估算值，非服务商实际扣费；响应页内条目回填，仓储未装配为 null）"
        ),
    )
    llm_total_tokens: Optional[int] = Field(
        default=None,
        description="本场 LLM 调用 token 用量合计（输入+输出；llm_usage 按场求和；响应页内条目回填，仓储未装配为 null）",
    )


class SessionListResponse(BaseModel):
    """场次列表响应"""

    items: List[SessionItem] = Field(default_factory=list)
    active_session_id: Optional[int] = Field(default=None, description="当前进行中的显式场次主键")
    wrapup_active_session_id: Optional[int] = Field(
        default=None, description="正在准备下播的场次主键（运营发起、主播自行收尾的阶段）；没有则为 null"
    )
    total: int = Field(default=0, description="筛选后共有多少场（分页总数）")
    max_settle_attempts: int = Field(description="整理自动重试上限（前端判断 retries_exhausted 提示用）")


class SessionResidualResponse(BaseModel):
    """待决残留场次响应（上次进程未正常退出留下的未结算场次，等用户续播或收尾）"""

    items: List[SessionItem] = Field(default_factory=list, description="待决残留场次（含行详情供弹窗展示）")


class SessionDailyBucket(BaseModel):
    """场次汇总的按开播日桶（热力图的一天：该日场次数与时长合计）"""

    date: str = Field(..., description="开播日（yyyy-MM-DD，本地时区）")
    count: int = Field(default=0, description="该日场次数")
    duration_ms: int = Field(default=0, description="该日时长合计（毫秒；进行中场次按请求时刻截算）")


class SessionSummaryResponse(BaseModel):
    """场次清单汇总响应（``GET /live-sessions/summary``）

    与场次列表同一套筛选条件，统计的是筛选命中的全集（不随分页）；清单页的
    汇总行与场次日历由此取数。
    """

    total: int = Field(default=0, description="命中的场次数")
    total_duration_ms: int = Field(default=0, description="时长合计（毫秒）")
    average_duration_ms: int = Field(default=0, description="平均时长（毫秒；无场次为 0）")
    longest_duration_ms: int = Field(default=0, description="最长一场的时长（毫秒）")
    message_total: int = Field(default=0, description="消息条数合计")
    kind_counts: Dict[str, int] = Field(default_factory=dict, description="各类型多少场（键为 kind 原值）")
    source_counts: Dict[str, int] = Field(default_factory=dict, description="各来源多少场（键为 source 原值）")
    daily: List[SessionDailyBucket] = Field(default_factory=list, description="按开播日的场次数与时长（日期升序）")


class ComponentRef(BaseModel):
    """组件引用（组 + 注册名）：开播意图清单的条目。"""

    group: Literal["collectors", "agents"] = Field(description="组件组：collectors / agents")
    name: str = Field(min_length=1, description="组件注册名")


class ComponentPlanItem(BaseModel):
    """单个组件一次意图对齐的回执条目。"""

    group: str = Field(description="组件组：collectors / agents")
    name: str = Field(description="组件注册名")
    action: Literal["start", "stop", "skip"] = Field(
        description="动作：start/stop；skip=不单独处理（附属采集器/常驻组件）"
    )
    result: Literal["started", "stopped", "failed", "skipped"] = Field(
        description="结果：started/stopped/failed/skipped"
    )
    detail: str = Field(default="", description="失败或跳过原因（中文，空串=无）")


class ComponentPlanReport(BaseModel):
    """一次组件意图对齐的逐项回执。"""

    items: List[ComponentPlanItem] = Field(default_factory=list, description="逐项结果")
    config_error: str = Field(default="", description="enabled 名单写盘失败原因（空串=写盘成功）")


class SessionOpenRequest(BaseModel):
    """开启场次请求"""

    kind: SessionKind = Field(
        description=(
            "场次类型（必填）：live=正式，面向真实观众；rehearsal=彩排，模拟、回放与调试。"
            "主播记忆按类型分两条线，对外同步与统计只认正式场"
        )
    )
    title: Optional[str] = Field(default=None, description="场次标题（可选）")
    room_id: Optional[str] = Field(default=None, description="房间/频道标识（可选，缺省用装配默认值）")
    platform: Optional[str] = Field(default=None, description="平台标识（可选，缺省用装配默认值）")
    component_plan: Optional[List[ComponentRef]] = Field(
        default=None,
        description=(
            "组件期望运行全集（可选）。提供时场次开启后把组件运行态与配置态对齐到该清单："
            "在集内未运行的启动、运行中未列出的顶层组件停止（常驻组件除外）；"
            "缺省时完全不碰组件，保持既有行为"
        ),
    )


class SessionOpenResponse(BaseModel):
    """开启场次响应"""

    live_session_id: int = Field(..., description="新场次主键")
    plan_report: Optional[ComponentPlanReport] = Field(
        default=None, description="组件意图对齐回执（请求未带 component_plan 时为 None）"
    )


class SessionActionResponse(BaseModel):
    """场次动作通用响应"""

    success: bool = Field(default=True, description="动作是否成功")
    detail: str = Field(default="", description="动作结果说明")


class PreliveStateResponse(BaseModel):
    """候场/维护状态快照（控制台状态条与倒计时小部件读）。"""

    active: bool = Field(default=False, description="是否处于候场倒计时中")
    kind: SessionKind = Field(default=SESSION_KIND_LIVE, description="本次预备开播的场次类型")
    title: str = Field(default="", description="本次预备开播的标题")
    stream_url: str = Field(default="", description="观众可访问的直播间地址")
    ends_at_ms: int = Field(default=0, description="预计正式开播时刻（Unix 毫秒）；维护中或未激活为 0")
    remaining_ms: int = Field(default=0, description="距正式开播剩余毫秒；维护中为暂停的剩余时长")
    duration_ms: int = Field(default=0, description="本场倒计时总时长（毫秒）")
    maintenance: bool = Field(default=False, description="是否正处于临时维护")
    maintenance_live_pk: Optional[int] = Field(default=None, description="直播中维护对应的场次主键；候场维护为 null")


class PreliveStartRequest(BaseModel):
    """进入候场倒计时请求（仅正式场）。"""

    kind: SessionKind = Field(default=SESSION_KIND_LIVE, description="场次类型：只接受正式场")
    title: Optional[str] = Field(default=None, description="场次标题（可选）")
    room_id: Optional[str] = Field(default=None, description="房间/频道标识（可选）")
    platform: Optional[str] = Field(default=None, description="平台标识（可选）")
    duration_ms: Optional[int] = Field(default=None, ge=0, description="倒计时时长（毫秒）；缺省取配置默认值")
    stream_url: Optional[str] = Field(default=None, description="直播间地址（可选，缺省取配置或按房间号拼接）")
    component_plan: Optional[List[ComponentRef]] = Field(
        default=None, description="组件期望运行全集（与直接开播同义；候场开始时先对齐）"
    )


class PreliveStartResponse(PreliveStateResponse):
    """进入候场倒计时的响应（附组件意图对齐回执）。"""

    plan_report: Optional[ComponentPlanReport] = Field(
        default=None, description="组件意图对齐回执（请求未带 component_plan 时为 None）"
    )


class PreliveExtendRequest(BaseModel):
    """调整候场倒计时请求。"""

    delta_ms: int = Field(..., description="延长（正数）或缩短（负数）的毫秒数")


class PreliveSetRemainingRequest(BaseModel):
    """直接改写剩余时长请求（0 = 立即开播）。"""

    duration_ms: int = Field(..., ge=0, description="剩余时长（毫秒）")


class MaintenanceToggleRequest(BaseModel):
    """进入/结束临时维护请求。"""

    on: bool = Field(..., description="True=进入维护，False=结束维护")


class PreliveGoLiveResponse(BaseModel):
    """候场立即转正式开播的响应。"""

    success: bool = Field(default=True, description="是否成功")
    live_session_id: int = Field(..., description="新场次主键")
    detail: str = Field(default="", description="动作结果说明")


class SessionUpdateRequest(BaseModel):
    """场次资料更新请求（标题与备注各改各的）。

    两个字段各自可选，没带的那个不动——带 ``title`` 只改标题，带 ``notes``
    只改备注。空串表示清掉该字段。
    """

    title: Optional[str] = Field(default=None, description="新标题；空串=清除标题")
    notes: Optional[str] = Field(default=None, description="新备注；空串=清除备注")


class SessionKindRequest(BaseModel):
    """更正已结束场次的类型（存量回填判错时人手改；进行中的场次不改）"""

    kind: SessionKind = Field(description="新类型：live=正式 / rehearsal=彩排")


class SessionRecordCounts(BaseModel):
    """单场记录的机械计数（口径与复盘聚合一致）。

    ``gift_total_cny`` 为 null 表示礼物金额全部不可折算（银瓜子等免费币种）
    或本场没有礼物，与"0 元"区分开。
    """

    danmaku: int = Field(default=0, description="观众弹幕条数")
    speech: int = Field(default=0, description="主播发言条数")
    gift: int = Field(default=0, description="礼物笔数")
    super_chat: int = Field(default=0, description="SC 条数")
    gift_total_cny: Optional[float] = Field(default=None, description="礼物金额折算人民币合计（元）")
    archive_lines: int = Field(default=0, description="本场写下的档案行数")
    commitments: int = Field(default=0, description="本场登记的承诺数")
    clip_segments: int = Field(default=0, description="本场切片段总数")
    clip_done: int = Field(default=0, description="本场已完成切割的片段数")
    llm_calls: int = Field(default=0, description="本场 LLM 请求次数（llm_usage 按场次归属）")
    llm_cost: float = Field(default=0.0, description="本场 LLM 花费合计")
    llm_failed: int = Field(default=0, description="本场失败 LLM 请求笔数（llm_requests 按场次归属）")


class SessionRecordResponse(BaseModel):
    """单场记录响应（``GET /live-sessions/{id}/record``）：条目、计数与整理报告一份齐。"""

    item: SessionItem = Field(description="场次条目（含状态判定结果）")
    max_settle_attempts: int = Field(description="整理自动重试上限")
    counts: SessionRecordCounts = Field(default_factory=SessionRecordCounts, description="本场机械计数")
    settle_report: Optional[SettleReport] = Field(default=None, description="整理报告；没有或读不懂为 null")


class SessionOverviewRegenerateResponse(BaseModel):
    """重新生成概览的响应（``POST /live-sessions/{id}/overview``）：覆盖后的概览与标题。"""

    overview: str = Field(description="新生成的概览文本")
    title: Optional[str] = Field(default=None, description="生成后的标题；标题生成失败时保留原值")


class SessionBatchSetKindRequest(BaseModel):
    """批量更正场次类型的请求"""

    ids: List[int] = Field(..., description="要更正的场次主键列表")
    kind: SessionKind = Field(description="目标类型：live=正式 / rehearsal=彩排")


class SessionBatchOpResult(BaseModel):
    """批量操作的单场回执：逐场给结果，一场失败不影响其它场。"""

    live_session_id: int = Field(description="场次主键")
    outcome: Literal["changed", "unchanged", "failed"] = Field(
        description="changed=已改 / unchanged=目标值与现状相同（未动任何数据） / failed=没做成"
    )
    detail: str = Field(default="", description="结果说明（中文；failed 时给原因）")


class SessionBatchOpResponse(BaseModel):
    """批量操作的逐场回执列表"""

    results: List[SessionBatchOpResult] = Field(default_factory=list, description="逐场结果（与请求 ids 同序）")


class SessionBatchDeleteRequest(BaseModel):
    """批量删除场次的请求"""

    ids: List[int] = Field(..., description="要删除的场次主键列表")


class SessionTimelineResponse(BaseModel):
    """单场时间线回看响应。

    ``items`` 条目形状与实时视图（WS 推送）共用：明细行（消息/发言/礼物/SC）
    与事件条目（``kind="event"``，事件侧覆盖环形缓冲与诊断文件两来源）按
    ``ts_ms`` 升序合并；游标分页由 ``before_timestamp_ms`` 请求参数驱动，
    ``has_more`` 指示是否还有更早条目。
    """

    live_session_id: int = Field(..., description="场次主键")
    items: List["SessionTimelineItem"] = Field(default_factory=list, description="时间线条目（按 ts_ms 升序）")
    has_more: bool = Field(default=False, description="是否还有更早条目（以最旧条目 ts_ms 为游标续翻）")
    events_pruned: bool = Field(
        default=False,
        description="场次时间范围内存在缺失的诊断天目录（被清理或未落盘），事件侧降级为空/部分",
    )


class SessionSearchResponse(BaseModel):
    """单场内容检索响应。

    ``items`` 条目形状与回看时间线一致（明细行 + 事件条目），前端复用同一套
    映射渲染；``has_more`` 指示命中数超出返回条数（还有更早的命中没返回）。
    """

    live_session_id: int = Field(..., description="场次主键")
    items: List["SessionTimelineItem"] = Field(default_factory=list, description="命中条目（按 ts_ms 升序）")
    has_more: bool = Field(default=False, description="命中数超出返回条数，还有更早的命中")
    events_pruned: bool = Field(
        default=False,
        description="场次时间范围内存在缺失的诊断天目录（被清理或未落盘），事件侧降级为空/部分",
    )


class _TimelineEntry(BaseModel):
    """时间线条目公共约束：形状互斥靠 extra=forbid + kind 字面量保证。"""

    model_config = ConfigDict(extra="forbid")

    kind: str
    ts_ms: int = Field(description="条目时刻（Unix 毫秒）")


class TimelineMessageItem(_TimelineEntry):
    """观众消息明细行（live_chat 行，kind 为 message_type 直通：danmaku/guard 等）。"""

    user_name: str = ""
    user_id: str = ""
    viewer_id: Optional[int] = None
    avatar_url: str = Field(default="", description="头像图床 URL（装配层按 viewer_id 关联观众表补齐）")
    content: str
    message_id: Optional[str] = None
    simulated: bool = False


class TimelineSpeechItem(_TimelineEntry):
    """主播发言明细行（kind 固定 speech）。"""

    kind: Literal["speech"]
    text: str
    reply_to_message_id: Optional[str] = None
    simulated: bool = False


class TimelineGiftItem(_TimelineEntry):
    """礼物明细行（gift_row 经 kind 映射后的条目）。"""

    kind: Literal["gift"]
    user_name: str
    user_id: str
    viewer_id: Optional[int] = None
    avatar_url: str = Field(default="", description="头像图床 URL（装配层按 viewer_id 关联观众表补齐）")
    gift_name: str
    gift_count: int
    # 仓储行自带总价（贝壳*数量），声明以通过 extra=forbid 的响应校验
    total_price: int = 0
    simulated: bool = False


class TimelineSuperChatItem(_TimelineEntry):
    """SC 明细行（super_chat_row 经 kind 映射后的条目）。"""

    kind: Literal["super_chat"]
    user_name: str
    user_id: str
    viewer_id: Optional[int] = None
    avatar_url: str = Field(default="", description="头像图床 URL（装配层按 viewer_id 关联观众表补齐）")
    content: str
    amount: float
    simulated: bool = False


class TimelineEventItem(_TimelineEntry):
    """事件历史条目（工具/决策/裁决/阶段/游戏/递话/响应等，与实时卡面同源）。

    事件侧事实源为诊断事件流文件（logs/events）∪ 内存环形缓冲；诊断天目录
    被清理后相应时段事件条目缺失（``events_pruned`` 如实回报）。
    """

    kind: Literal["event"]
    event_type: str
    data: Dict[str, Any] = Field(default_factory=dict)


# 条目联合：明细行 kinds（danmaku/guard 等动态值）由消息条目兜底，
# speech/gift/super_chat/event 的 kind 字面量与 extra=forbid 保证互斥匹配
SessionTimelineItem = Union[
    TimelineSpeechItem,
    TimelineGiftItem,
    TimelineSuperChatItem,
    TimelineEventItem,
    TimelineMessageItem,
]


# 前向引用在此刻已全部可解析，显式重建避免延迟解析失败
SessionTimelineResponse.model_rebuild()
SessionSearchResponse.model_rebuild()


class RundownSegmentRun(BaseModel):
    """流程单单段执行事实（一次进入 = 一行；goto 回跳会再次出现）。

    停留口径：墙钟时长（含暂停），``pause_ms`` 单列供扣除；``left_at_ms``
    为空表示直到场次结束/当前时刻仍停留在该环节（停留未封口，``dwell_ms``
    仅含已确认部分——进行中场次恒为 0）。
    """

    seg_id: str
    seg_title: str = ""
    seg_index: int = 0
    entered_at_ms: int
    left_at_ms: Optional[int] = None
    dwell_ms: int = 0
    expected_ms: Optional[int] = None
    """进入时该环节的预计时长（变更事实行自带，模板改写后以最新一次为准）。"""
    pause_ms: int = 0
    pause_count: int = 0
    """本段内发生过几次暂停（resume 次数）。"""
    by: str = ""
    """进入本段的触发方（agent/human/system）。"""
    action: str = ""
    """进入本段的变更动作（begin/next/goto/append/load/restore…）。"""


class RundownPlannedSegment(BaseModel):
    """流程单计划环节（该场次实例快照里的环节全量，含尚未到达的）。

    来源是 rundown_instances 的实例快照——一场直播一份，模板后来被改写
    也不回溯影响该场当时的口径。
    """

    seq: int = 0
    seg_id: str
    title: str = ""
    task_description: str = ""
    expected_ms: int = 0
    min_duration_ms: Optional[int] = None
    notes: Optional[str] = None
    mode: Optional[str] = None
    beats: List[str] = Field(default_factory=list)


class SessionRundownExecutionResponse(BaseModel):
    """单场流程单执行回看（``GET /live-sessions/{id}/rundown-execution``）。

    把 rundown_transitions 事实行重放为"各环节实际停留 vs 预计时长"的
    结构化视图；无任何变更事实的场次 segments 为空。``planned_segments``
    补上"还没走到"的环节（来自该场实例快照），两者合起来才是完整流程单。
    """

    live_session_id: int
    rundown_id: str = ""
    segments: List[RundownSegmentRun] = Field(default_factory=list)
    planned_segments: List[RundownPlannedSegment] = Field(default_factory=list)
    pause_total_ms: int = 0
    transitions_count: int = 0
