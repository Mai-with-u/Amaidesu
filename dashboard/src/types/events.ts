/**
 * WS 协议类型词汇（前端唯一事实源）
 *
 * 镜像对象 = 后端 dashboard WS 桥接的广播词汇，不是 EventBus 事件全集：
 *   - src/modules/dashboard/websocket/broadcaster.py（订阅清单 + 折叠规则）
 *   - src/modules/events/event_type_map.py（折叠类型名常量）
 * 规则：直通事件的 type = EventBus 事件名；两个折叠例外——room.message.*
 * 五个成员折叠为 "room.message"、room.state.watched_count 折叠为 "room.state"，
 * 族内成员由载荷字段判别（payload.message_type 等）；通配族订阅
 * （tool.result.# / tool.health.# / game.body.# / game.chat.#）的 type 为
 * 具体事件名。
 *
 * 漂移守护：tests/dashboard/test_ws_event_vocabulary_contract.py 把本表与
 * broadcaster 订阅清单双向核对——后端新增/退役广播事件时该测试红，前端
 * 在此表过目（补键或显式决定不接）。未进 broadcaster 订阅清单的 EventBus
 * 事件不广播到 WS，不属于本表范围。
 */

/** 总线事件类型表（折叠族 + 直通精确名，值即 WS type 字段） */
const EVENT = {
  // —— 折叠族（广播时折叠，成员在载荷内判别）——
  roomMessage: 'room.message',
  roomState: 'room.state',

  // —— 直通：决策可观测 ——
  plannerDecision: 'planner.decision',
  plannerVerdict: 'planner.verdict',
  streamerStage: 'streamer.stage',

  // —— 直通：场次生命周期与发言 ——
  liveStarted: 'live.started',
  liveEnded: 'live.ended',
  /** 进入准备下播：运营点了准备下播，主播自行收尾并结束场次 */
  liveWrapupStarted: 'live.wrapup.started',
  /** 取消准备下播：回到正常直播 */
  liveWrapupCancelled: 'live.wrapup.cancelled',
  /** 候场倒计时状态变化（进入/加时/维护/恢复/转正式/取消） */
  livePreliveChanged: 'live.prelive.changed',
  /** 直播中临时维护开始 */
  liveMaintenanceStarted: 'live.maintenance.started',
  /** 直播中临时维护结束 */
  liveMaintenanceEnded: 'live.maintenance.ended',
  streamerSpeech: 'streamer.speech',
  /** 观众话题摘要更新（后台维护器每轮落地后发；text 为空串表示清空回空态） */
  streamerAudienceTopicSummary: 'streamer.audience_topic_summary',
  rundownChanged: 'rundown.changed',

  // —— 直通：游戏上报与游戏域事件流已知成员 ——
  gameReport: 'game.report',
  gameAttentionRequired: 'game.attention_required',
  gameError: 'game.error',
  gameMilestone: 'game.milestone',
  /** 游戏 Agent 的问题反馈记录事实：她把工具/能力层面的问题落库成功（完整证据按 feedbackId 查库） */
  problemFeedbackRecorded: 'game.problem_feedback.recorded',
  /** 一次问题反馈推送（往开发群发消息，或开 GitHub issue）结束的事实，成与不成都发 */
  problemFeedbackDeliveryFinished: 'game.problem_feedback.delivery_finished',
  gameChatReceived: 'game.chat.received',

  // —— 直通：任务 / Agent 交互 / TTS 播报态 ——
  taskChanged: 'task.changed',
  agentPrompted: 'agent.prompted',
  agentReplied: 'agent.replied',
  agentLeadChanged: 'agent.lead.changed',
  /** 非强杀建议转达回执：运营提醒转给自主主控的游戏 Agent，由其自行决定是否采纳 */
  agentLeadSuggestion: 'agent.lead.suggestion',
  /** 主控游戏 Agent 的自主解说/复盘行（非观众回复） */
  agentLeadCommentary: 'agent.lead.commentary',
  ttsUtteranceStarted: 'tts.utterance.started',
  ttsUtteranceFinished: 'tts.utterance.finished',
  ttsUtteranceFailed: 'tts.utterance.failed',
  /** 语句被丢弃（被高优打断/过期作废等，未播出）：属于终态，但不是合成失败 */
  ttsUtteranceDropped: 'tts.utterance.dropped',
  ttsUtterancePlaybackStarted: 'tts.utterance.playback_started',
  ttsUtteranceSentenceBoundary: 'tts.utterance.sentence_boundary',

  // —— 直通：系统生命周期 ——
  coreStartup: 'core.startup',
  coreShutdown: 'core.shutdown',
  coreError: 'core.error',

  // —— 直通：后台任务 ——
  backgroundTaskChanged: 'background.task.changed',
} as const;

export { EVENT };

/** 通配订阅族前缀（订阅面为族；WS type 为族内具体事件名，前端按前缀判别与切片） */
export const EVENT_FAMILY = {
  toolResult: 'tool.result.',
  toolHealth: 'tool.health.',
  gameBody: 'game.body.',
  gameChat: 'game.chat.',
} as const;

/** 通配族事件名：WS type 为该族下的具体事件名 */
export type ToolResultEvent = `${typeof EVENT_FAMILY.toolResult}${string}`;
export type ToolHealthEvent = `${typeof EVENT_FAMILY.toolHealth}${string}`;
export type GameBodyEvent = `${typeof EVENT_FAMILY.gameBody}${string}`;
export type GameChatEvent = `${typeof EVENT_FAMILY.gameChat}${string}`;

/** 后台任务状态（running=在跑；finished/failed=终态，收到即从面板移除） */
export type BackgroundTaskState = 'running' | 'finished' | 'failed';

/** 任务内一条并行子步骤的进度行（面板里一任务可堆叠多行，每行一步） */
export interface BackgroundTaskProgressLine {
  /** 子步骤名，如「整理本场档案」「找新承诺」 */
  label: string;
  /** 该步的进度自由文本，如「模型输出中（已 312 字）」 */
  progress_text: string;
  /** 该步已输出的正文字数（仅流式调用期间大于 0） */
  output_chars?: number;
  /** 该步最近输出的文字尾巴（非流式调用期间为空） */
  output_tail?: string;
}

/**
 * 后台任务一行（background.task.changed 载荷 / GET /api/v1/background-tasks 行）。
 * 发布方 = 后端 BackgroundTaskRegistry；finished/failed 事件照发，随后该任务从
 * 注册表移除（前端收到终态后把行从列表去掉，终态提示走通知）。
 */
export interface BackgroundTask {
  task_id: string;
  /** 给人看的标题，如「整理场次：2026-11-06 周五 22:22」 */
  title: string;
  state: BackgroundTaskState;
  /** 自由文本进度，如「并行模型整理中（已完成 1/3 笔）」「还缺 320 行」 */
  progress_text: string;
  /** 任务开始时刻（Unix 毫秒） */
  started_at_ms: number;
  /** 失败原因，仅 state=failed 时带 */
  failure_reason?: string;
  /** 当前这笔模型调用已输出的正文字数（仅流式调用期间大于 0，其他阶段缺省 0） */
  output_chars?: number;
  /** 当前这笔模型调用最近输出的文字尾巴（浮层实时预览用，非模型调用期间为空） */
  output_tail?: string;
  /** 并行子步骤的进度行（每行一步，面板堆叠显示；空/缺省 = 单步骤任务，看 progress_text 即可） */
  progress_lines?: BackgroundTaskProgressLine[];
}

/** 游戏 Agent 的问题反馈记录事实载荷（game.problem_feedback.recorded） */
export interface ProblemFeedbackRecorded {
  live_session_id: number;
  game: string;
  feedback_id: number;
  kind: 'blocked' | 'unexpected';
  intent: string;
  observed: string;
  has_snapshot: boolean;
  timestamp_ms: number;
}

/** 一次问题反馈推送的结果事实载荷（game.problem_feedback.delivery_finished） */
export interface ProblemFeedbackDeliveryFinished {
  live_session_id: number;
  /** 推的是哪条问题反馈（game_problem_feedback.id） */
  feedback_id: number;
  /** 问题反馈推送渠道 */
  channel: 'maigo_group' | 'github_issue';
  /** 推成与否 */
  success: boolean;
  /** 没推成的原因；推成为空串 */
  error: string;
  /** GitHub 渠道推成时开出的 issue 地址；其余为空串 */
  issue_url: string;
  /** 这次推送的时刻（Unix 毫秒）；与结果表该行的 created_at_ms 是同一个值 */
  timestamp_ms: number;
}

/** 总线事件 type 全集（WS kind="event"：折叠族 + 直通精确名 + 通配族具体名） */
export type EventName =
  | (typeof EVENT)[keyof typeof EVENT]
  | ToolResultEvent
  | ToolHealthEvent
  | GameBodyEvent
  | GameChatEvent;

/** 观测流 type（kind="stream"，独立缓冲，不入事件通道） */
export const STREAM = {
  thinkingDelta: 'thinking.delta',
  thinkingEnd: 'thinking.end',
} as const;

/** 协议帧 type（非总线事件：历史引导 / 日志通道 / 传输层握手与心跳） */
export const PROTOCOL = {
  eventsHistory: 'events.history',
  logEntry: 'log.entry',
  connected: 'connected',
  subscribeResponse: 'subscribe_response',
  ping: 'ping',
} as const;

/** WS 消息类别（kind 字段全集；前端按它分流进不同缓冲） */
export type WsKind = 'event' | 'stream' | 'log' | 'transport';

/** WS 消息 type 字段全集（总线事件 + 观测流 + 协议帧） */
export type WsMessageType =
  | EventName
  | (typeof STREAM)[keyof typeof STREAM]
  | (typeof PROTOCOL)[keyof typeof PROTOCOL];

/**
 * 通配族判别守卫：前缀单源 + 类型收窄（收窄后可安全做前缀切片取族内后缀）。
 */
export function isToolResultEvent(type: WsMessageType): type is ToolResultEvent {
  return type.startsWith(EVENT_FAMILY.toolResult);
}

export function isToolHealthEvent(type: WsMessageType): type is ToolHealthEvent {
  return type.startsWith(EVENT_FAMILY.toolHealth);
}

export function isGameBodyEvent(type: WsMessageType): type is GameBodyEvent {
  return type.startsWith(EVENT_FAMILY.gameBody);
}

/** planner 族谓词（decision / verdict 两个成员的粗粒度归族） */
export function isPlannerEvent(type: WsMessageType): boolean {
  return type === EVENT.plannerDecision || type === EVENT.plannerVerdict;
}

/** game 族谓词（上报/里程碑/身体/聊天通配族的粗粒度归族） */
export function isGameFamilyEvent(type: WsMessageType): boolean {
  return (
    type === EVENT.gameReport ||
    type === EVENT.gameAttentionRequired ||
    type === EVENT.gameError ||
    type === EVENT.gameMilestone ||
    type === EVENT.gameChatReceived ||
    isGameBodyEvent(type) ||
    type.startsWith(EVENT_FAMILY.gameChat)
  );
}

/** live 族谓词（场次生命周期两端点 + 准备下播进出） */
export function isLiveFamilyEvent(type: WsMessageType): boolean {
  return (
    type === EVENT.liveStarted ||
    type === EVENT.liveEnded ||
    type === EVENT.liveWrapupStarted ||
    type === EVENT.liveWrapupCancelled
  );
}

/** core 族谓词（系统生命周期三点） */
export function isCoreFamilyEvent(type: WsMessageType): boolean {
  return type === EVENT.coreStartup || type === EVENT.coreShutdown || type === EVENT.coreError;
}
// WebSocket

/**
 * WebSocket 消息。
 *
 * `type` 字段是 WS 广播类型，词汇与折叠规则见本文件（前端唯一事实源，
 * 与后端 broadcaster 订阅清单核对）：直通事件的 type = 事件名；room.message.*
 * 与 room.state.* 折叠为族类型（成员由载荷字段判别）；通配族的 type 为
 * 具体事件名（如 `tool.result.<name>`）。
 */
export interface WebSocketMessage {
  /** 消息类别："event"=事件广播（缺省，进事件缓冲）；"stream"=观测流；"log"=日志通道；"transport"=握手心跳（后两者不入事件通道） */
  kind?: WsKind;
  type: WsMessageType;
  /** 消息时刻（Unix 毫秒） */
  timestamp_ms: number;
  data: Record<string, unknown>;
  /** 事件唯一 ID（前端幂等去重依据） */
  id?: string;
}

/** 思考流单条增量（WS kind="stream" / type="thinking.delta" 的 data.deltas 元素） */
export interface ThinkingDelta {
  round_id: string;
  /** "planner"（主播 ReAct）| "replyer"（表达生成）| "minecraft"（游戏 Agent ReAct） */
  phase: string;
  step: number;
  seq: number;
  text_delta: string;
}

/** 思考流结束帧（WS kind="stream" / type="thinking.end" 的 data）：标记一段思考接收结束 */
export interface ThinkingStreamEnd {
  round_id: string;
  phase: string;
  step: number;
}

export interface SubscribeRequest {
  action: 'subscribe' | 'unsubscribe';
  events: string[];
}

// 事件历史（GET /events，游标续传 + 落盘扩容）

/** 事件历史查询响应：断线/刷新后补缺口（since_id）与时间窗查询共用 */
export interface EventListResponse {
  events: WebSocketMessage[];
  total: number;
  has_more: boolean;
  has_more_newer?: boolean;
}
