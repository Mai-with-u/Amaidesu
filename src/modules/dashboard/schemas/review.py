"""场次复盘聚合响应模型（``/api/v1/review``）

纯聚合只读面：全部字段来自结构化数据（库表 + LLM 请求统计 + 诊断事件流），
不含任何判定逻辑——超阈染色是前端常量的职责，本层只算数。
"""

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class ReviewSessionBrief(BaseModel):
    """聚合范围内的单场基本信息（live_sessions 行投影）。"""

    live_session_id: int
    title: Optional[str] = None
    source: str = "manual"
    started_at_ms: int
    ended_at_ms: Optional[int] = None
    duration_ms: int = 0
    heat: int = 0
    viewer_count: int = 0
    audience_total: int = 0
    """本场累计观看人次（UV 口径；room.state 记录写入，无推送的场次为 0）。"""


class ReviewChips(BaseModel):
    """场次信息 chips（弹幕/进入/礼物/SC 计数，窗口内按 live_chat 三表与进房明细计数）。"""

    danmaku_count: int = 0
    enter_count: int = 0
    distinct_visitor_count: int = 0
    """到场人数（进房明细 ``viewer_visits`` 的去重观众数；无明细的场次为 0）。"""
    gift_count: int = 0
    super_chat_count: int = 0
    gift_total_cny: Optional[float] = None
    """付费礼物折算人民币合计（银瓜子等免费币种不计入；无可折算金额为 None）。"""
    super_chat_total_cny: Optional[float] = None
    """SC 金额折算人民币合计（无可折算金额为 None）。"""


class ReviewSpeech(BaseModel):
    """场内发言与节奏（口径：live_chat 中 sender_role='assistant' 的行）。"""

    count: int = 0
    rate_per_min: Optional[float] = None
    longest_silence_ms: Optional[int] = None
    longest_silence_start_ms: Optional[int] = None
    """最长沉默区间的起点时刻（= 沉默前最后一条发言或场次开始；仅零时长窗口为 None）。"""


class ReviewSpeechItem(BaseModel):
    """复盘页逐句台词（运营者可按句删除）。"""

    chat_id: int
    timestamp_ms: int
    content: str
    dropped: bool = False
    """播放队列确知没送到观众面前（仍算发过，但不该当众承担）；删句同样可删。"""
    memory_refs: List[str] = Field(default_factory=list)
    """这句点名用上的记忆：``约#7`` 是承诺，``档#41`` 是档案行。"""
    emotion: Optional[str] = None
    """这句的情绪标签（Emotion 枚举值）；v49 落库前的旧数据为 None。"""
    emotion_intensity: Optional[float] = None
    """这句的情绪强度 0.0~1.0；旧数据为 None。"""


class ReviewCueItem(BaseModel):
    """复盘页「本场记忆线索」一行：推给规划器的哪张卡、谁触发的、分数、她用上没有。"""

    id: int
    pushed_at_ms: int
    card_kind: str
    """viewer 对象开口 / game 游戏开着 / place 地点 / rule 规则 / vector 语义 / joke 老梗。"""
    label: str
    """条目写法：档#41 / 约#7 / 老梗第 2 条。"""
    title: str = ""
    """档案行标题或承诺动作；条目已被删掉时为空串。"""
    archive_line_id: Optional[int] = None
    commitment_id: Optional[int] = None
    sources: List[str] = Field(default_factory=list)
    """命中它的来源：danmaku 观众弹幕 / place 游戏地点 / situation 游戏情境 / self 她的台词 / game 游戏开着。"""
    detail: Dict[str, Any] = Field(default_factory=dict)
    """分数明细：语义写余弦、名次与融合分，地点写距离；触发词与地点名按档案行眼下的字段现查，行删了就没有。"""
    self_triggered: bool = False
    used_at_ms: Optional[int] = None


class ReviewCueItems(BaseModel):
    items: List[ReviewCueItem] = Field(default_factory=list)


class ReviewSpeechItems(BaseModel):
    items: List[ReviewSpeechItem] = Field(default_factory=list)


class SpeechDeleteResponse(BaseModel):
    """删一句台词的结果：引用它的档案行一并删除，对它的承诺保留并清空原话。"""

    deleted: bool
    archive_lines_removed: int = 0
    commitments_cleared: int = 0


class DecisionLatency(BaseModel):
    """决策定稿→开口的时延分位。

    口径：``planner.verdict``（表达生成之前发出）与 ``streamer.speech`` 按
    ``round_id`` 关联，取 speech 时刻减 verdict 时刻。不做事件流时序配对
    （speech 先于本轮 decision 完成就发出，按先后猜配对会系统性错位）；也不取
    decision 自带的 ``total_duration_ms``（那是整轮总耗时，含思考与收尾，
    不是定稿→开口）。
    """

    sample_count: int = 0
    p50_ms: Optional[int] = None
    p90_ms: Optional[int] = None
    max_ms: Optional[int] = None
    max_at_ms: Optional[int] = None
    """最慢一轮的开口时刻（streamer.speech，供回看定位到时刻）。"""


class ReviewDecisions(BaseModel):
    """决策分布与时延（诊断事件流按事件名常量过滤后聚合）。"""

    total: int = 0
    distribution: Dict[str, int] = Field(default_factory=dict)
    """按 trigger_reason 计数的决策分布（含静默/失败轮）。"""
    silent_count: int = 0
    """被低置信度裁决压制的轮数（silent_reason 非空）。"""
    failed_count: int = 0
    """失败轮数（error 非空）。"""
    latency: DecisionLatency = Field(default_factory=DecisionLatency)


class LLMDomainStats(BaseModel):
    """单 profile（或总体）的 LLM 用量聚合（llm_requests 统计列）。"""

    profile_name: str = ""
    calls: int = 0
    failed_calls: int = 0
    slow_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    # 缓存 hit/miss 原始 token 数不出聚合面（明细在 LLM 历史页统计条），只给比率
    cache_hit_rate: Optional[float] = None
    cost: float = 0.0
    max_prompt_tokens: int = 0


class ReviewLLM(BaseModel):
    """LLM 用量/成本/健康（窗口切片聚合，复用缓存命中率口径）。"""

    overall: LLMDomainStats = Field(default_factory=LLMDomainStats)
    by_profile: List[LLMDomainStats] = Field(default_factory=list)
    # profile → 慢调用阈值（毫秒，与运行期慢调用告警同源）；未配置的 profile 由
    # 聚合侧用缺省阈值计，前端拿它给慢调用深链换算统一的耗时下限
    slow_thresholds: Dict[str, int] = Field(default_factory=dict)


class InputTokenPoint(BaseModel):
    timestamp_ms: int
    prompt_tokens: int
    session_id: int


class InputTokenSeries(BaseModel):
    """单 profile 的 (timestamp, prompt_tokens) 时间序列（单笔输入 tokens 图数据源）。"""

    profile_name: str
    points: List[InputTokenPoint] = Field(default_factory=list)


class GameEventItem(BaseModel):
    """单条游戏事件（game_events 行投影，供复盘页明细列表）。"""

    game: str
    event_type: str
    message: str
    timestamp_ms: int


class ReviewGame(BaseModel):
    """场内游戏事件计数与明细（game_events 表按类型 + 诊断事件流身体事件）。"""

    total: int = 0
    by_type: Dict[str, int] = Field(default_factory=dict)
    items: List[GameEventItem] = Field(default_factory=list)
    """明细列表（按时间正序；超出返回上限被截断时以 truncated 标记）。"""
    truncated: bool = False
    """明细超出单场返回上限被截断（total > len(items) 时为真）。"""
    died_count: int = 0
    """阵亡次数（诊断事件流 ``game.body.died`` 计数；该事实不落 game_events 表）。"""
    dimension_changed_count: int = 0
    """跨维度次数（诊断事件流 ``game.body.dimension_changed`` 计数）。"""


class ViewerSpeakerItem(BaseModel):
    """活跃观众条目（单场发言计数）。"""

    viewer_id: int
    platform: str
    user_name: str = ""
    message_count: int = 0


class ReviewViewers(BaseModel):
    """场内观众侧聚合。"""

    active_total: int = 0
    """场内发过言的观众数（按内部观众 ID 去重）。"""
    new_viewers: int = 0
    """新观众数（历史首条发言落在本场窗口内）。"""
    returning_viewers: int = 0
    """回头观众数（场内发言但历史首条发言早于本场）。"""
    top_speakers: List[ViewerSpeakerItem] = Field(default_factory=list)
    """发言条数最多的观众（倒序，至多 5 位）。"""


class ReviewTasks(BaseModel):
    """任务终态账目（诊断事件流 ``task.changed`` 终态事件聚合）。

    任务状态词表见 ``src/modules/tools/tasks.py``：终态为
    ``succeeded / closed_by_initiator / failed / cancelled / timeout /
    undelivered``。"部分达成"不是独立状态——执行侧把它写进快照的
    ``result_status``（done/partial/failed/cancelled），这里按快照字段单独数出。
    """

    total: int = 0
    """到达终态的任务笔数（含进行中未到终态的不计）。"""
    succeeded_count: int = 0
    """成功笔数（status=succeeded；其中部分达成者另计入 partial_count）。"""
    partial_count: int = 0
    """部分达成笔数（终态快照 result_status=partial，跨 succeeded/failed 出现）。"""
    failed_count: int = 0
    """失败笔数（status=failed）。"""
    cancelled_count: int = 0
    """取消笔数（status=cancelled）。"""
    timeout_count: int = 0
    """执行超时笔数（status=timeout）。"""
    undelivered_count: int = 0
    """执行方自停未交付笔数（status=undelivered）。"""
    closed_by_initiator_count: int = 0
    """发起方认定做完笔数（status=closed_by_initiator）。"""
    status_counts: Dict[str, int] = Field(default_factory=dict)
    """终态原始状态分布（含未单独列出的状态，兜底不丢数）。"""
    failure_reasons: Dict[str, int] = Field(default_factory=dict)
    """失败原因分布：failed/timeout/undelivered 终态的快照 reason/error 或
    变化摘要（截断归组）；载荷无原因信息时归入"未知"。"""


class TTSLatency(BaseModel):
    """发言→出声时延分位（streamer.speech 与 tts.utterance.started 按 utterance_id 配对）。"""

    sample_count: int = 0
    p50_ms: Optional[int] = None
    p90_ms: Optional[int] = None
    max_ms: Optional[int] = None


class ReviewTts(BaseModel):
    """语音链路健康（诊断事件流 ``tts.utterance.*`` 聚合）。"""

    utterance_count: int = 0
    """开声句数（tts.utterance.started 按 utterance_id 去重）。"""
    failed_count: int = 0
    """合成/播放失败句数（tts.utterance.failed）。"""
    dropped_count: int = 0
    """播放队列丢弃句数（tts.utterance.dropped）。"""
    speak_latency: TTSLatency = Field(default_factory=TTSLatency)
    """发言→出声时延分位（关联键 utterance_id；播放路径未挂分接等导致缺
    started 事件的发言不进样本）。"""


class ReviewToolItem(BaseModel):
    """按工具聚合的一行（tool_calls 表）。"""

    tool_name: str
    total: int
    success_count: int
    error_count: int
    rejected_count: int
    """拒回笔数（unknown_tool / disabled / circuit_tripped 三种短路结局合计）。"""
    avg_duration_ms: float
    slowest_duration_ms: int


class ReviewToolSideStats(BaseModel):
    """按调用侧聚合（游戏侧 vs 主播侧）。

    分侧规则：invoking_agent 精确等于 "minecraft"（现装配唯一的游戏 Agent）
    归 game，其余（含未知发起方）归 streamer。
    """

    side: str
    total: int = 0
    success_count: int = 0
    error_count: int = 0
    rejected_count: int = 0
    unknown_tool_count: int = 0
    """模型幻觉工具名笔数（体检结论"未知工具调用"判定数据）。"""
    disabled_count: int = 0
    circuit_tripped_count: int = 0
    """熔断短路笔数（体检结论"熔断事件"判定数据）。"""
    avg_duration_ms: float = 0.0
    slowest_duration_ms: int = 0


class ReviewTools(BaseModel):
    """工具调用统计（tool_calls 表，P1 落库的调用记录）。"""

    total: int = 0
    by_side: List[ReviewToolSideStats] = Field(default_factory=list)
    by_tool: List[ReviewToolItem] = Field(default_factory=list)
    """按调用次数倒序的工具明细。"""
    unknown_tool_names: List[str] = Field(default_factory=list)
    """本场模型幻觉出的工具名去重清单。"""


class SpeechGap(BaseModel):
    """一个空窗段：相邻发言间隔超过阈值（60s）的区间。"""

    start_ms: int
    """空窗起点 = 上一条发言时刻（供前端锚定跳转回看）。"""
    end_ms: int
    """空窗终点 = 下一条发言时刻。"""
    duration_ms: int


class ReviewGaps(BaseModel):
    """发言空窗段（场内相邻发言间隔 > 60s 的段；场次首尾不计入）。"""

    threshold_ms: int = 60_000
    count: int = 0
    segments: List[SpeechGap] = Field(default_factory=list)
    """空窗段列表（按时间正序；超过返回上限被截断，count 仍为全量）。"""


class CompareMetrics(BaseModel):
    """对照用头行指标（与记分板头行同口径的轻量逐场聚合）。"""

    speech_count: int = 0
    """主播发言条数（live_chat assistant 行数）。"""
    danmaku_count: int = 0
    """观众弹幕条数。"""
    decision_count: Optional[int] = None
    """决策轮数（诊断事件流 planner.decision 计数；事件读取面未装配时 None）。"""
    game_event_count: int = 0
    """游戏事件数（game_events 进展事件，不含地点动静与委派记录）。"""
    llm_cost: float = 0.0
    """LLM 花费（llm_requests 按场次归属合计）。"""
    llm_failed_calls: int = 0
    """LLM 失败请求数。"""
    llm_slow_calls: int = 0
    """LLM 慢调用数（按 profile 慢调用阈值）。"""
    cache_hit_rate: Optional[float] = None
    """缓存命中率（hit/(hit+miss)；无请求时 None）。"""


class CompareMetricsItem(CompareMetrics):
    """带场次归属的头行指标行（对照分布的条目）。"""

    live_session_id: int
    started_at_ms: int


class ReviewCompare(BaseModel):
    """场次对照：上一场同口径头行指标 + 近 10 场各指标的分布。

    分布条目含当前场（排在首位），供前端算当前指标在近 10 场中的分位。
    """

    previous: Optional[CompareMetricsItem] = None
    """上一场（当前场之前最近的正式已结束场）；本场之前没有正式已结束场时 None。"""
    distribution: List[CompareMetricsItem] = Field(default_factory=list)
    """近 10 场（当前场 + 最多 9 场先前正式已结束场）的头行指标，新场在前。"""


class SessionReviewResponse(BaseModel):
    """场次复盘聚合响应（单场）。"""

    session: ReviewSessionBrief
    window_start_ms: int = 0
    window_end_ms: int = 0
    chips: ReviewChips = Field(default_factory=ReviewChips)
    speech: ReviewSpeech = Field(default_factory=ReviewSpeech)
    decisions: ReviewDecisions = Field(default_factory=ReviewDecisions)
    llm: ReviewLLM = Field(default_factory=ReviewLLM)
    default_slow_threshold_ms: int
    """慢调用缺省兜底阈值（毫秒）：llm.slow_thresholds 全空时前端深链下限用它，
    与聚合侧缺省同值下发，前端不本地写死。"""
    input_token_series: List[InputTokenSeries] = Field(default_factory=list)
    """单笔输入 tokens 图时间序列（按 profile 分列，复盘页折线图数据源）。"""
    game: ReviewGame = Field(default_factory=ReviewGame)
    viewers: Optional[ReviewViewers] = None
    """观众侧聚合（观众侧仓储未装配时 None）。"""
    tasks: ReviewTasks = Field(default_factory=ReviewTasks)
    tts: ReviewTts = Field(default_factory=ReviewTts)
    tools: ReviewTools = Field(default_factory=ReviewTools)
    compare: Optional[ReviewCompare] = None
    """上一场对照与近 10 场分布（对照数据源未装配时 None）。"""
    gaps: ReviewGaps = Field(default_factory=ReviewGaps)
    report_file: Optional[str] = None
    """复盘可视化页文件名（logs/reviews 下 session-{id}- 前缀的 .html）。

    报告文件存在时填充（经 /api/v1/review/files/ 服务）；未生成时为 None。
    """
    degraded: bool = False
    """诊断事件天目录存在缺失（被清理或从未落盘）——事件侧指标相应降级。"""


class ReviewExportManifest(BaseModel):
    """数据包 manifest（打包口径与文件清单）。"""

    session: ReviewSessionBrief
    window_start_ms: int = 0
    window_end_ms: int = 0
    git_head: Optional[str] = None
    files: List[Dict[str, object]] = Field(default_factory=list)
    notice: str = "包里含观众身份，仅限开发组使用，用完删除"


__all__ = [
    "CompareMetrics",
    "CompareMetricsItem",
    "DecisionLatency",
    "GameEventItem",
    "InputTokenPoint",
    "InputTokenSeries",
    "LLMDomainStats",
    "ReviewChips",
    "ReviewCompare",
    "ReviewDecisions",
    "ReviewExportManifest",
    "ReviewGame",
    "ReviewGaps",
    "ReviewLLM",
    "ReviewSessionBrief",
    "ReviewSpeech",
    "ReviewTts",
    "ReviewTasks",
    "ReviewToolItem",
    "ReviewToolSideStats",
    "ReviewTools",
    "ReviewViewers",
    "SessionReviewResponse",
    "SpeechGap",
    "TTSLatency",
    "ViewerSpeakerItem",
]
