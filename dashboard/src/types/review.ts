/**
 * 场次复盘页类型（GET /api/v1/review*，与后端 schemas/review.py 逐字段对应；仅单场分析）
 */

/** 单 profile（或总体）的 LLM 用量聚合 */
export interface ReviewLLMDomainStats {
  profile_name: string;
  calls: number;
  failed_calls: number;
  slow_calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  cache_hit_rate: number | null;
  cost: number;
  max_prompt_tokens: number;
}

/** 聚合范围内的单场基本信息 */
export interface ReviewSessionBrief {
  live_session_id: number;
  title: string | null;
  source: string;
  started_at_ms: number;
  ended_at_ms: number | null;
  duration_ms: number;
  heat: number;
  viewer_count: number;
  /** 本场累计观看人次（UV 口径；无推送的场次为 0） */
  audience_total: number;
}

/** 决策→发言链路时延分位（口径：planner.verdict → streamer.speech 按 round_id 配对） */
export interface DecisionLatency {
  sample_count: number;
  p50_ms: number | null;
  p90_ms: number | null;
  max_ms: number | null;
  /** 最慢一轮的开口时刻（供回看定位到时刻） */
  max_at_ms: number | null;
}

export interface ReviewDecisions {
  total: number;
  /** 按 trigger_reason 计数的决策分布（含静默/失败轮） */
  distribution: Record<string, number>;
  /** 被低置信度裁决压制的轮数（silent_reason 非空） */
  silent_count: number;
  /** 失败轮数（error 非空） */
  failed_count: number;
  latency: DecisionLatency;
}

export interface InputTokenPoint {
  timestamp_ms: number;
  prompt_tokens: number;
  session_id: number;
}

export interface InputTokenSeries {
  profile_name: string;
  points: InputTokenPoint[];
}

/** 单条游戏事件（复盘页明细列表） */
export interface ReviewGameEventItem {
  game: string;
  event_type: string;
  message: string;
  timestamp_ms: number;
}

/** 任务终态账目（诊断事件流 task.changed 终态事件聚合） */
export interface ReviewTasks {
  /** 到达终态的任务笔数（进行中未到终态的不计） */
  total: number;
  /** 成功笔数（status=succeeded；其中部分达成者另计入 partial_count） */
  succeeded_count: number;
  /** 部分达成笔数（终态快照 result_status=partial） */
  partial_count: number;
  /** 失败笔数（status=failed） */
  failed_count: number;
  /** 取消笔数（status=cancelled） */
  cancelled_count: number;
  /** 执行超时笔数（status=timeout） */
  timeout_count: number;
  /** 执行方自停未交付笔数（status=undelivered） */
  undelivered_count: number;
  /** 发起方认定做完笔数（status=closed_by_initiator） */
  closed_by_initiator_count: number;
  /** 终态原始状态分布（兜底不丢数） */
  status_counts: Record<string, number>;
  /** 失败原因分布（载荷无原因信息时归入"未知"） */
  failure_reasons: Record<string, number>;
}

/** 发言→出声时延分位（streamer.speech 与 tts.utterance.started 按 utterance_id 配对） */
export interface TTSLatency {
  sample_count: number;
  p50_ms: number | null;
  p90_ms: number | null;
  max_ms: number | null;
}

/** 语音链路健康（诊断事件流 tts.utterance.* 聚合） */
export interface ReviewTts {
  /** 开声句数（tts.utterance.started 按 utterance_id 去重） */
  utterance_count: number;
  /** 合成/播放失败句数 */
  failed_count: number;
  /** 播放队列丢弃句数 */
  dropped_count: number;
  speak_latency: TTSLatency;
}

/** 按工具聚合的一行（tool_calls 表） */
export interface ReviewToolItem {
  tool_name: string;
  total: number;
  success_count: number;
  error_count: number;
  /** 拒回笔数（unknown_tool / disabled / circuit_tripped 三种短路结局合计） */
  rejected_count: number;
  avg_duration_ms: number;
  slowest_duration_ms: number;
}

/** 按调用侧聚合（游戏侧 vs 主播侧；invoking_agent=minecraft 归 game，其余归 streamer） */
export interface ReviewToolSideStats {
  side: string;
  total: number;
  success_count: number;
  error_count: number;
  rejected_count: number;
  /** 模型幻觉工具名笔数（体检"未知工具调用"判定数据） */
  unknown_tool_count: number;
  disabled_count: number;
  /** 熔断短路笔数（体检"熔断事件"判定数据） */
  circuit_tripped_count: number;
  avg_duration_ms: number;
  slowest_duration_ms: number;
}

/** 工具调用统计（tool_calls 表，P1 落库的调用记录） */
export interface ReviewTools {
  total: number;
  by_side: ReviewToolSideStats[];
  /** 按调用次数倒序的工具明细 */
  by_tool: ReviewToolItem[];
  /** 本场模型幻觉出的工具名去重清单 */
  unknown_tool_names: string[];
}

/** 对照用头行指标（与记分板头行同口径的轻量逐场聚合） */
export interface CompareMetrics {
  /** 主播发言条数 */
  speech_count: number;
  /** 观众弹幕条数 */
  danmaku_count: number;
  /** 决策轮数（事件读取面未装配时 null） */
  decision_count: number | null;
  /** 游戏事件数（进展事件，不含地点动静与委派记录） */
  game_event_count: number;
  /** LLM 花费 */
  llm_cost: number;
  /** LLM 失败请求数 */
  llm_failed_calls: number;
  /** LLM 慢调用数（按 profile 慢调用阈值） */
  llm_slow_calls: number;
  /** 缓存命中率（无请求时 null） */
  cache_hit_rate: number | null;
}

/** 带场次归属的头行指标行（对照分布的条目） */
export interface CompareMetricsItem extends CompareMetrics {
  live_session_id: number;
  started_at_ms: number;
}

/** 场次对照：上一场同口径头行指标 + 近 10 场分布（新场在前含当前场，供前端算分位） */
export interface ReviewCompare {
  /** 上一场（当前场之前最近的正式已结束场）；本场之前没有正式已结束场时 null */
  previous: CompareMetricsItem | null;
  /** 近 10 场头行指标（当前场 + 最多 9 场先前正式已结束场），新场在前 */
  distribution: CompareMetricsItem[];
}

/** 一个空窗段：相邻发言间隔超过阈值（60s）的区间 */
export interface SpeechGap {
  /** 空窗起点 = 上一条发言时刻（供前端锚定跳转回看） */
  start_ms: number;
  /** 空窗终点 = 下一条发言时刻 */
  end_ms: number;
  duration_ms: number;
}

/** 发言空窗段（场内相邻发言间隔 > 60s 的段；场次首尾不计入） */
export interface ReviewGaps {
  threshold_ms: number;
  /** 空窗段数（全量计数） */
  count: number;
  /** 空窗段列表（时间正序；超过返回上限被截断，count 仍为全量） */
  segments: SpeechGap[];
}

/** 场内观众侧聚合 */
export interface ReviewViewers {
  /** 场内发过言的观众数（去重） */
  active_total: number;
  /** 新观众数（历史首条发言落在本场窗口内） */
  new_viewers: number;
  /** 回头观众数（场内发言但历史首条发言早于本场） */
  returning_viewers: number;
  top_speakers: Array<{
    /** 内部观众 ID（同一位观众换了数据源也只算一人） */
    viewer_id: number;
    platform: string;
    user_name: string;
    message_count: number;
  }>;
}

/** 单场复盘聚合响应 */
export interface SessionReviewResponse {
  session: ReviewSessionBrief;
  window_start_ms: number;
  window_end_ms: number;
  chips: {
    danmaku_count: number;
    enter_count: number;
    /** 到场人数（进房明细去重观众数；无明细的场次为 0） */
    distinct_visitor_count: number;
    gift_count: number;
    super_chat_count: number;
    /** 付费礼物折算人民币合计（免费币种不计入；无可折算金额为 null） */
    gift_total_cny: number | null;
    /** SC 金额折算人民币合计（无可折算金额为 null） */
    super_chat_total_cny: number | null;
  };
  speech: {
    count: number;
    rate_per_min: number | null;
    longest_silence_ms: number | null;
    /** 最长沉默区间起点（=沉默前最后一条发言或场次开始，回看锚定跳转目标；零时长窗口为 null） */
    longest_silence_start_ms: number | null;
  };
  decisions: ReviewDecisions;
  llm: {
    overall: ReviewLLMDomainStats;
    by_profile: ReviewLLMDomainStats[];
    /** profile → 慢调用阈值毫秒（与运行期告警同源；未配置的 profile 走聚合侧缺省） */
    slow_thresholds: Record<string, number>;
  };
  /** 慢调用缺省兜底阈值毫秒（llm.slow_thresholds 全空时深链下限用它，与聚合侧同源下发） */
  default_slow_threshold_ms: number;
  /** 单笔输入 tokens 图时间序列（按 profile 分列，复盘页折线图数据源） */
  input_token_series: InputTokenSeries[];
  game: {
    total: number;
    by_type: Record<string, number>;
    /** 明细列表（时间正序；超出返回上限被截断时以 truncated 标记） */
    items: ReviewGameEventItem[];
    /** 明细超出单场返回上限被截断 */
    truncated: boolean;
    /** 阵亡次数（诊断事件流 game.body.died 计数） */
    died_count: number;
    /** 跨维度次数（诊断事件流 game.body.dimension_changed 计数） */
    dimension_changed_count: number;
  };
  /** 观众侧聚合（观众侧仓储未装配时 null） */
  viewers: ReviewViewers | null;
  tasks: ReviewTasks;
  tts: ReviewTts;
  tools: ReviewTools;
  /** 上一场对照与近 10 场分布（对照数据源未装配时 null） */
  compare: ReviewCompare | null;
  gaps: ReviewGaps;
  /** 复盘可视化页文件名（已生成时填充；未生成时 null） */
  report_file: string | null;
  degraded: boolean;
}

/** 本场推过的一张记忆线索（GET /api/v1/review/cues，按推送先后） */
export interface ReviewCueItem {
  id: number;
  pushed_at_ms: number;
  /** viewer 对象开口 / game 游戏开着 / place 地点 / rule 触发词 / vector 意思相近 / joke 老梗 */
  card_kind: string;
  /** 条目写法：档#41 / 约#7 / 老梗第 2 条（记录不存梗的原词） */
  label: string;
  /** 档案行标题或承诺动作；条目已被删掉时为空串 */
  title: string;
  archive_line_id: number | null;
  commitment_id: number | null;
  /** 命中来源：danmaku 观众弹幕 / self 她的台词 / place 游戏地点 / situation 游戏情境 / game 游戏开着 */
  sources: string[];
  /** 分数明细：意思相近写 cosine/rank，地点写 distance；触发词 keywords 与地点名 place 由后端按档案行现查，行删了就没有 */
  detail: Record<string, unknown>;
  /** 只由她自己的台词触发（防打转的统计口径） */
  self_triggered: boolean;
  /** 检测到她点名用上的时刻；没用上为 null */
  used_at_ms: number | null;
}

/** 某一场的记忆线索列表 */
export interface ReviewCueListResponse {
  items: ReviewCueItem[];
}

/** 本场一句台词（GET /api/v1/review/speech，按时间正序） */
export interface ReviewSpeechLine {
  /** 台词行主键（live_chat.id，删除接口按它定位） */
  chat_id: number;
  timestamp_ms: number;
  content: string;
  /** 确知没送到观众面前（TTS 丢弃等）；仍列出以便运营者删除 */
  dropped: boolean;
  /** 这句点名用上的记忆：约#7 是承诺，档#41 是档案行 */
  memory_refs: string[];
  /** 这句的情绪标签（Emotion 枚举值）；旧场次数据为 null */
  emotion?: string | null;
  /** 这句的情绪强度 0~1；旧场次数据为 null */
  emotion_intensity?: number | null;
}

/** 某一场的台词列表 */
export interface ReviewSpeechListResponse {
  items: ReviewSpeechLine[];
}

/** 删除一句台词的回执（DELETE /api/v1/review/speech/{chat_id}） */
export interface ReviewSpeechDeleteResponse {
  deleted: boolean;
  /** 跟着一起删掉的档案行数（引用这句的） */
  archive_lines_removed: number;
  /** 被清空原话的承诺数（承诺保留，页面显示"原句已删除"） */
  commitments_cleared: number;
}
