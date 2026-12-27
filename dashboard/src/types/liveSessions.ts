/** 直播场次接口类型：清单 / 候场 / 时间线 / 流程单执行回看 / OBS 场景。 */

import type { ComponentPlanReport } from './components';
import type { RundownPlannedSegment, RundownSegmentRun } from './rundown';
import type { SessionState } from './session';

// 直播场次（直播控制台）

/**
 * 场次类型：live=正式（面向真实观众）/ rehearsal=彩排（模拟、回放、调试）。
 * 主播记忆按类型分两条线，对外同步与统计只认正式场；开场时必须声明。
 */
export type SessionKind = 'live' | 'rehearsal';

/** 场次列表条目（GET /api/v1/live-sessions） */
export interface LiveSessionItem {
  live_session_id: number;
  /** 场次来源：manual=手动 / replay=模拟器回放 / generate=模拟器生成 / legacy=历史遗留 */
  source: string;
  kind: SessionKind;
  /** 场次标题；未命名为 null，开播默认时间名不会出现在接口里 */
  title: string | null;
  /** 运营者手写的场次备注（自由文本） */
  notes: string | null;
  room_id: string;
  platform: string;
  started_at_ms: number;
  /** NULL = 进行中 */
  ended_at_ms: number | null;
  message_count: number;
  /** 是否为当前进行中的显式场次 */
  is_active: boolean;
  /** 整理完成时刻；NULL = 尚未整理完成 */
  settled_at_ms: number | null;
  /** 自动重新整理已尝试的次数 */
  settle_attempts: number;
  /** 运营者标已审的时刻；NULL = 尚未标已审 */
  reviewed_at_ms: number | null;
  /** 模型写的这场概览（这场发生了什么；空 = 还没生成） */
  overview: string | null;
  /** 场次状态（后端单点判定，前端只显示不推导；取值见 SessionState） */
  state: SessionState;
  /** 最近一次整理失败的原因；state 非 retries_exhausted 时通常为 null */
  settle_failure: string | null;
  /** 本场主播发言条数（本场累计口径；列表响应页内条目回填，仓储未装配为 null） */
  speech_count?: number | null;
  /** 本场观众弹幕条数（本场累计口径，排除模拟注入；列表响应页内条目回填，仓储未装配为 null） */
  danmaku_count?: number | null;
  /** 本场付费礼物折算人民币合计（元，无可折算付费为 null 与 0 元区分；列表响应页内条目回填） */
  gift_cny?: number | null;
  /** 本场进过直播间的去重人数（按进房推送按人去重，模拟注入不计；列表响应页内条目回填） */
  visitor_count?: number | null;
  /** 本场观众点赞总次数（按推送携带次数累加，模拟注入不计；列表响应页内条目回填） */
  like_total?: number | null;
  /** 本场 LLM 调用花费（元；按所配单价折算的估算值，非服务商实际扣费；列表响应页内条目回填） */
  llm_cost?: number | null;
  /** 本场 LLM 调用 token 用量合计（输入+输出；本场累计口径，列表响应页内条目回填，仓储未装配为 null） */
  llm_total_tokens?: number | null;
}

export interface LiveSessionListResponse {
  items: LiveSessionItem[];
  active_session_id: number | null;
  /** 正在准备下播的场次主键；null = 没有场次处于准备下播 */
  wrapup_active_session_id: number | null;
  /** 筛选后共有多少场（分页总数） */
  total: number;
  /** 自动整理重试上限（状态标签的"最多 M 次"取这里） */
  max_settle_attempts: number;
}

/** 场次汇总的按开播日桶（热力图的一天：该日场次数与时长合计） */
export interface SessionDailyBucket {
  /** 开播日 yyyy-MM-DD（本地时区） */
  date: string;
  count: number;
  /** 该日时长合计（毫秒；进行中场次按请求时刻截算） */
  duration_ms: number;
}

/** 场次清单汇总（GET /api/v1/live-sessions/summary）：与列表同一套筛选算全集，不随分页 */
export interface SessionSummaryResponse {
  total: number;
  total_duration_ms: number;
  /** 平均时长（毫秒；无场次为 0） */
  average_duration_ms: number;
  longest_duration_ms: number;
  message_total: number;
  /** 各类型多少场（键为 kind 原值，只含实际出现的取值） */
  kind_counts: Record<string, number>;
  /** 各来源多少场（键为 source 原值） */
  source_counts: Record<string, number>;
  /** 按开播日的场次数与时长（日期升序） */
  daily: SessionDailyBucket[];
}

/** 待决残留场次响应（GET /api/v1/live-sessions/residual） */
export interface SessionResidualResponse {
  /** 上次进程未正常退出留下的未结算场次（含行详情供续播弹窗展示） */
  items: LiveSessionItem[];
}

/** 开启新场次响应（POST /api/v1/live-sessions/open） */
export interface SessionOpenResponse {
  live_session_id: number;
  /** 组件意图对齐回执（请求带 component_plan 时返回，否则为 null） */
  plan_report: ComponentPlanReport | null;
}

/** 场次动作通用响应（close / rename / remove 共用） */
export interface SessionActionResponse {
  success: boolean;
  detail: string;
}

/** 候场 / 维护状态（GET /api/v1/live-sessions/prelive） */
export interface PreliveState {
  active: boolean;
  kind: SessionKind;
  title: string;
  stream_url: string;
  ends_at_ms: number;
  remaining_ms: number;
  duration_ms: number;
  maintenance: boolean;
  maintenance_live_pk: number | null;
}

/** 进入候场响应（附带组件意图对齐回执） */
export interface PreliveStartResponse extends PreliveState {
  plan_report: ComponentPlanReport | null;
}

/** 候场立即转正式开播响应 */
export interface PreliveGoLiveResponse {
  success: boolean;
  live_session_id: number;
  detail: string;
}

/** OBS 演播室场景列表与角色标注状态（GET / PUT /api/v1/studio/obs/scenes） */
export interface ObsSceneState {
  assembled: boolean;
  connected: boolean;
  current_scene: string | null;
  scenes: string[];
  countdown_scene: string;
  live_scene: string;
  maintenance_scene: string;
  detail: string;
}

/** 单场时间线条目（GET /api/v1/live-sessions/{id}/timeline） */
export interface SessionTimelineItem {
  /** danmaku / gift / super_chat / speech / event */
  kind: string;
  ts_ms: number;
  /** kind=event 时的事件类型（planner.decision / streamer.stage / live.* 等） */
  event_type?: string;
  /** kind=event 时的事件负载 */
  data?: Record<string, unknown>;
  /** 弹幕（live_chat）的 message_id；用于发言/决策卡回复引用反查。
   * speech / gift / super_chat / enter 在回看 API 中不带此字段。 */
  message_id?: string;
  [key: string]: unknown;
}

export interface SessionTimelineResponse {
  live_session_id: number;
  items: SessionTimelineItem[];
  /** 是否还有更早条目（以最旧条目 ts_ms 为 before_timestamp_ms 游标续翻） */
  has_more: boolean;
  /** 场次时间范围内存在缺失的诊断天目录（被清理或未落盘），事件侧降级 */
  events_pruned: boolean;
}

/** 单场内容检索响应（命中条目形状与时间线一致） */
export interface SessionSearchResponse {
  live_session_id: number;
  items: SessionTimelineItem[];
  /** 命中数超出返回条数，还有更早的命中没返回 */
  has_more: boolean;
  /** 场次时间范围内存在缺失的诊断天目录（被清理或未落盘），事件侧降级 */
  events_pruned: boolean;
}
/** 单场流程单执行回看（GET /api/v1/live-sessions/{id}/rundown-execution） */
export interface SessionRundownExecutionResponse {
  live_session_id: number;
  rundown_id: string;
  segments: RundownSegmentRun[];
  /** 还没走到的计划环节（来自该场实例快照） */
  planned_segments: RundownPlannedSegment[];
  pause_total_ms: number;
  transitions_count: number;
}
