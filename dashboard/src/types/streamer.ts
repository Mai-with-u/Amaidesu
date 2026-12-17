/** 主播测试台与主动发言接口类型（`/api/v1/streamer*`）。 */
/** 主播发言载荷（streamer.speech）。priority 为 0-3 的表达优先级
 *  （0=观众回复 1=高光 2=常规解说 3=紧急）；source 为表达来源标签
 *  （如 game_commentary=主控游戏自主解说），两者缺省视为常态发言 */
export interface StreamerSpeechPayload {
  text: string;
  /** TTS 全链路关联键 */
  utterance_id?: string;
  round_id?: string;
  reply_to_message_id?: string;
  llm_request_id?: string;
  emotion?: string;
  priority?: number;
  source?: string;
}
// Streamer 测试台（主播发言调试）

/**
 * 模拟弹幕（单条）。nickname 空时后端用「测试观众」占位。
 */
export interface StreamerTestDanmaku {
  nickname?: string;
  text: string;
}

/**
 * 两阶段决策的 Stage 1 产物（DecisionPlan 五字段透传）。
 * `should_reply=false` 时 speech 为 null——"没回复"是有效测试结果。
 */
export interface StreamerDecisionPlan {
  should_reply: boolean;
  target?: string | null;
  topic_summary?: string;
  reply_guidance?: string;
}

/**
 * `POST /api/v1/streamer/test-decision` 请求体。
 *
 * `batch` 与 `proactive` 互斥：主动发言由房间状态驱动，不接受弹幕批次；
 * `forced=true` 强制响应（SC/礼物/上舰）。
 */
export interface StreamerTestDecisionRequest {
  batch?: StreamerTestDanmaku[];
  forced?: boolean;
  proactive?: boolean;
}

/**
 * `POST /api/v1/streamer/test-decision` 响应（同步长请求，典型 10~30s）。
 *
 * `success=true` 表示门面调用成功；决策本身的失败（Planner 拒绝/LLM 异常）
 * 由 `error` / `plan` 如实表达，不算 API 失败。
 */
export interface StreamerTestDecisionResponse {
  success: boolean;
  message?: string | null;
  error?: string | null;
  trigger_reason?: string | null;
  proactive?: boolean;
  forced?: boolean;
  elapsed_ms?: number | null;
  plan?: StreamerDecisionPlan | null;
  speech?: string | null;
  emotion?: string | null;
  utterance_id?: string | null;
}

/** `GET /api/v1/streamer/status` 响应（agent 未注册时 available=false）。 */
export interface StreamerStatusResponse {
  available: boolean;
  message?: string | null;
  config: {
    proactive_enabled?: boolean;
    rundown_id?: string;
    batch_window_ms?: number;
    planner_llm?: string;
    replier_llm?: string;
  };
  statistics: Record<string, number>;
}

/**
 * `GET /api/v1/streamer/audience-topic-summary` 响应。
 *
 * 观众话题摘要：一句话概括观众弹幕在聊什么。空态安全——无进行中场次或
 * 该场还没有摘要时 `has_summary=false`，其余字段为 null，前端渲染空态文案。
 */
export interface AudienceTopicSummaryResponse {
  has_summary: boolean;
  live_session_id?: number | null;
  summary?: string | null;
  updated_ms?: number | null;
}

/** `POST /api/v1/streamer/proactive-toggle` 请求体。 */
export interface ProactiveToggleRequest {
  enabled: boolean;
}

/** `POST /api/v1/streamer/proactive-toggle` 响应。 */
export interface ProactiveToggleResponse {
  enabled: boolean;
  message: string;
}

/** `POST /api/v1/streamer/trigger-proactive` 请求体。 */
export interface TriggerProactiveRequest {
  topic_hint?: string;
}

/** `POST /api/v1/streamer/trigger-proactive` 响应（置位语义，非立即触发）。 */
export interface TriggerProactiveResponse {
  success: boolean;
  message: string;
}
