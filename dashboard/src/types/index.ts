// 后端 REST/WS 接口的类型定义；事件名以语义域事件名为准。

import type { WsKind, WsMessageType } from './events';
import type { SessionState } from './session';

export type { WsKind, WsMessageType };

// 系统状态

/**
 * 单个组件分组（collectors / agents / tools）的运行统计。
 *
 * 后端 `/api/v1/system/status` 中的 `groups.<name>` 字段：组件注册表派生。
 */
export interface GroupStatus {
  enabled: boolean;
  /** 已启动（运行时状态） */
  started: number;
  /** 已启用（配置）总数 */
  total: number;
}

/**
 * EventBus 总吞吐统计（顶层暴露）。
 */
export interface EventBusStats {
  total_events: number;
}

/** 单个 LLM 用途档尚未解除的致命故障（需运营人工处理：余额不足 / 鉴权失败 / 连不上） */
export interface LLMFatalFaultItem {
  profile: string;
  kind: 'balance' | 'auth' | 'unreachable';
  kind_label: string;
  since_ms: number;
  models: string[];
  detail: string;
}

/**
 * 系统状态响应。
 *
 * 字段说明（与后端 `/api/v1/system/status` 对齐）：
 * - `running` / `uptime_ms` / `version` / `python_version`：运行时元信息
 * - `groups`：三组组件运行统计（collectors / agents / tools）
 * - `event_bus`：EventBus 全局吞吐
 * - `llm_fatal_faults`：当前尚未解除的 LLM 致命故障快照
 */
export interface SystemStatusResponse {
  running: boolean;
  /** 进程运行时长（毫秒） */
  uptime_ms: number;
  version: string;
  python_version: string;
  groups: {
    collectors: GroupStatus;
    agents: GroupStatus;
    tools: GroupStatus;
  };
  event_bus: EventBusStats;
  llm_fatal_faults?: LLMFatalFaultItem[];
}

/**
 * 更新日志响应：CHANGELOG.md 原文（markdown），前端渲染。
 */
export interface ChangelogResponse {
  content: string;
}

/** 健康检查响应（GET /api/v1/system/health） */
export interface SystemHealthResponse {
  status: string;
  timestamp_ms: number;
}

/** 连接健康墙单项：一个可观测组件的连接态快照（GET /system/health）。 */
export interface SystemHealthItem {
  name: string;
  state: 'ok' | 'degraded' | 'offline' | 'unknown' | 'disabled';
  detail: string;
  last_error: string;
  supports_reconnect: boolean;
}

/** 连接健康墙响应：按域分组的组件连接态（domains 为空 = 聚合数据源缺失）。 */
export interface SystemHealthWallResponse {
  status: string;
  timestamp_ms: number;
  checked_at_ms: number | null;
  domains: Record<string, SystemHealthItem[]>;
}

// 组件
/**
 * 组件摘要。
 *
 * 字段：
 * - `name`：组件名（控制路径用）
 * - `group`：v2 唯一分组键 `collectors | agents | tools`
 * - `type`：组件类名或类型标识
 * - `kind`：组件语义种类（如 chat / expression / avatar / perception）
 * - `description`：人类可读描述（来自 ConfigSchema，缺失时为空串）
 * - `is_started`：当前是否已启动（运行时状态）
 * - `is_enabled`：是否在配置中启用
 */
export interface ComponentSummary {
  name: string;
  group: 'collectors' | 'agents';
  type: string;
  kind?: string;
  description?: string;
  is_started: boolean;
  is_enabled: boolean;
  /** 附属采集器随哪个 Agent 开关；通用采集器与 Agent 为空 */
  owner?: string | null;
}

/** 工具不在组件清单：工具以"域开关单元"管理（见 ToolDomainUnit） */
export interface ComponentListResponse {
  collectors: ComponentSummary[];
  agents: ComponentSummary[];
}

export type ComponentControlAction = 'start' | 'stop' | 'restart';

export interface ComponentControlRequest {
  action: ComponentControlAction;
}

export interface ComponentControlResponse {
  success: boolean;
  message: string;
}

/** 开播意图清单条目：组件组 + 注册名（期望运行全集的一员） */
export interface ComponentRef {
  group: 'collectors' | 'agents';
  name: string;
}

/** 开播意图对齐的单组件回执 */
export interface ComponentPlanItem {
  group: string;
  name: string;
  action: 'start' | 'stop' | 'skip';
  result: 'started' | 'stopped' | 'failed' | 'skipped';
  detail: string;
}

/** 开播意图对齐逐项回执（开场请求带 component_plan 时随响应返回） */
export interface ComponentPlanReport {
  items: ComponentPlanItem[];
  /** enabled 名单写盘失败原因（空串=写盘成功） */
  config_error: string;
}

// Agent 控制 API

/**
 * Agent 运行状态列表条目（`GET /api/v1/agents`）。
 *
 * - `state`：Agent 决策循环状态（如 running / paused），由后端派生
 * - `heartbeat_ms`：最近心跳距当前的毫秒数
 * - `is_alive`：心跳是否超时判定存活
 * - `restart_count`：重启计数（跨实例继承）
 * - `enabled`：agents.toml `[agents].enabled` 配置态标记
 */
export interface AgentInfo {
  name: string;
  description: string;
  state: string;
  heartbeat_ms: number;
  is_alive: boolean;
  restart_count: number;
  enabled: boolean;
}

export interface AgentListResponse {
  agents: AgentInfo[];
}

/** 单 Agent 运行状态（`GET /api/v1/agents/{name}/state`，无 enabled） */
export type AgentState = Omit<AgentInfo, 'enabled'>;

/** Agent 框架级控制动作（pause/resume 即时生效；shutdown/restart 高风险需 confirm） */
export type AgentControlActionType = 'pause' | 'resume' | 'shutdown' | 'restart';

export interface AgentControlResponse {
  success: boolean;
  action: string;
  name: string;
  message: string;
  state?: string | null;
}

/** Agent 递话响应（纯文本留言：不派新任务） */
export interface AgentPromptResponse {
  delivered: boolean;
}

/** 任务硬取消响应（任务未知/已终态 404） */
export interface AgentCancelTaskResponse {
  cancelled: boolean;
}

/** Agent 急停响应（停掉所有在跑目标；Agent 不存在 404，不支持急停 409） */
export interface AgentStopResponse {
  stopped: boolean;
}

/** Agent 直派受理回执（派新任务，登记到任务列表） */
export interface AgentDelegateResponse {
  accepted: boolean;
  task_id: string;
  executor: string;
}

/** minecraft 待办条目（minecraft_todo 文档元素） */
export interface MemoTodoItem {
  content: string;
  status: string;
}

/** 在等主播定夺的上报（escalation 发出后任务挂起等待，快照期间一直挂着） */
export interface MemoPendingEscalation {
  content: string;
}

/** Agent 备忘录/待办快照（`GET /api/v1/agents/{name}/memo`，纯只读观测）。
 *  `todos` / `reports` 仅 minecraft 返回（三元组）；没写过的文档为空串或缺省。
 *  展示辅助字段（上一场留下标记、本场改写计数与最近改写时刻、钉住规矩、待定夺
 *  上报）只有 minecraft 快照携带，后端以缺省值覆盖未提供的情形 */
export interface AgentMemoResponse {
  name: string;
  notebook: string;
  todos?: MemoTodoItem[] | null;
  reports?: Array<Record<string, string>> | null;
  notebook_from_last_session?: boolean;
  notebook_write_count?: number;
  notebook_updated_at_ms?: number;
  pinned_rules?: string[];
  session_rules?: string[];
  pending_escalation?: MemoPendingEscalation | null;
}

/** 动态主从模式：streamer=主播主控 / game=游戏主控 */
export type AgentLeadMode = 'streamer' | 'game';

/** 自主领航就绪分项判定结果（一项一个检查点，ok 即通过） */
export interface LeadReadinessItem {
  /** 中文分项名（如"开播"、"游戏连接"） */
  label: string;
  ok: boolean;
}

/** 单个候选 Agent 的就绪明细（三态） */
export interface CandidateLeadReadiness {
  /** 候选 Agent 注册名 */
  name: string;
  /** 与 state 对应的布尔快捷值（ready 态为 true） */
  ready: boolean;
  /** ready=全过可接管 / pending_live=未开播待命（非故障） / fault=开播后真故障 */
  state: 'ready' | 'pending_live' | 'fault';
  /** 未通过时的平实中文原因；就绪时为空串 */
  reason: string;
  items: LeadReadinessItem[];
}

/** 动态主从状态快照（`GET / POST /api/v1/agents/lead`） */
export interface LeadStateResponse {
  mode: AgentLeadMode | string;
  lead_agent: string;
  override: string;
  enabled: boolean;
  candidates: string[];
  ready_candidates: string[];
  /** 每个候选的分项就绪明细；旧后端无此字段（可选，按两态兜底） */
  candidate_readiness?: CandidateLeadReadiness[];
  since_ms: number;
  reason: string;
}

/** 主控权交接记忆摘要（agent.lead.changed 载荷的 handover_brief 字段）。
 *  交权方向（含目标拒收回滚）非 null；收回方向为 null。字段由后端拼装，
 *  前端消费时全部防御解析（缺字段跳过不渲染） */
export interface LeadHandoverBrief {
  segment_id: string;
  segment_title: string;
  segment_goal: string;
  expected_ms: number;
  save_name: string;
  memory_brief: string;
  operator_notes: string[];
  recent_speech: string[];
}

/** 动态主从人工切换请求体（`target`: 'auto' / 'streamer' / 候选游戏 Agent 名） */
export interface LeadSwitchRequest {
  target: string;
  reason?: string;
}

/** 非强杀建议转达回执（`POST /api/v1/agents/lead/suggest`）。
 *  accepted=false 表示主控方拒收（如当前非游戏主控），reason 说明原因 */
export interface LeadSuggestResponse {
  accepted: boolean;
  /** 建议送达的目标 Agent 名 */
  target: string;
  /** 当前主控 Agent 名 */
  lead_agent: string;
  /** 受理/拒收原因 */
  reason: string;
}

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

/** 任务卡（进行中 = 任务列表快照；已完结 = 事件环聚合的终态末次载荷） */
export interface TaskCard {
  task_id: string;
  instruction: string;
  status: string;
  initiator: string;
  executor: string;
  /** 任务归属 Agent（agent 型 = 执行 Agent；provider 型自驱 = 发起 Agent） */
  owner_agent: string;
  summary: string;
  created_at_ms: number;
  updated_at_ms: number;
}

/** 任务卡全量快照（GET /api/v1/tasks；已完结仅本次运行内） */
export interface TaskSnapshotResponse {
  running: TaskCard[];
  finished: TaskCard[];
}

// 配置

/** 合并视图响应（GET /api/v1/config）：顶层键为七个配置 scope 的展平字典 */
export interface ConfigGetResponse {
  config: Record<string, unknown>;
}

/** 批量写回中单条变更的处理结果 */
export interface ConfigBatchResultItem {
  key: string;
  success: boolean;
}

/** 批量写回中失败条目的错误明细 */
export interface ConfigBatchErrorItem {
  key: string;
  message: string;
}

/** 批量原子写回响应（POST /api/v1/config/batch）：全成或整批回退；
 *  requires_restart 表示改动须重启生效 */
export interface ConfigBatchSaveResponse {
  success: boolean;
  message: string;
  requires_restart?: boolean;
  results?: ConfigBatchResultItem[];
  errors?: ConfigBatchErrorItem[];
}

// 调试注入

export interface InjectMessageRequest {
  source?: string;
  text: string;
}

export interface InjectMessageResponse {
  success: boolean;
  message_id?: string;
  error?: string;
}

export interface EventBusStatsResponse {
  total_events: number;
  total_subscribers: number;
  events_by_name: Record<string, number>;
}

// 调试台：基础设施直测（字幕 / TTS）

export interface SubtitleTestRequest {
  text: string;
}

/** show 盲发：逐后端成败以 status 端点与目视为准 */
export interface SubtitleTestResponse {
  success: boolean;
  backend_count: number;
  error?: string;
}

export interface SubtitleClearResponse {
  success: boolean;
  error?: string;
}

/** 单个字幕后端诊断项：enabled=false 即"静默降级"（如 CustomTkinter 不可用） */
export interface SubtitleBackendInfo {
  name: string;
  enabled: boolean;
}

export interface SubtitleStatusResponse {
  available: boolean;
  backend_count: number;
  backends: SubtitleBackendInfo[];
}

export interface TtsTestRequest {
  text: string;
  /** true=试说（声卡播放+字幕联动）；false=生成试听音频（返回 wav 数据） */
  play_on_device?: boolean;
  /** 前端指定 utterance_id（整场回放按它关联 WS 实时进度事件）；缺省服务端按调试前缀生成 */
  utterance_id?: string;
  /** 这句的情绪提示（Emotion 枚举值）；整场回放按句回传落库的历史情绪，缺省中性 */
  emotion?: string;
  /** 情绪强度 0~1；与 emotion 成对出现 */
  emotion_intensity?: number;
  /** 覆盖参数：仅生成试听模式生效，缺省用引擎配置值 */
  temperature?: number;
  speed_factor?: number;
  sample_steps?: number;
  top_k?: number;
  top_p?: number;
}

/** 同步长请求：等待合成与播放，前端需放宽超时 */
export interface TtsTestResponse {
  success: boolean;
  utterance_id?: string;
  error?: string;
  /** 生成试听模式返回的完整 wav 音频（base64） */
  audio_base64?: string;
  /** 服务端处理耗时（毫秒）：播放模式含播放时长，合成模式为纯合成耗时；失败时计到失败点 */
  elapsed_ms?: number;
  /** 请求起点→首个音频块写进声卡（观众等开口的时长）；锚点事件缺席为 null */
  first_audio_ms?: number | null;
  /** 首声→播放完成（流式引擎此段合成与播放并行）；锚点事件缺席为 null */
  playback_ms?: number | null;
}

/** 台前重播请求：同文本重合成（utterance 事件无服务端留档，前端回传原文本） */
export interface TtsSayRequest {
  text: string;
  /** 这句的情绪提示（Emotion 枚举值）；发言卡持有该句落库的情绪，原样回传 */
  emotion?: string;
  /** 情绪强度 0~1 */
  emotion_intensity?: number;
}

/** 台前重播响应（同步长请求；合成失败时引擎已发 tts.utterance.failed） */
export interface TtsSayResponse {
  success: boolean;
  utterance_id?: string;
  error?: string;
}

/** 调试页合成参数描述表单项：由引擎上报（仅 GPT-SoVITS 实现），default 同时是表单初始值与"重置"基准 */
export interface TtsDebugParamInfo {
  key: string;
  label: string;
  min: number;
  max: number;
  step: number;
  precision: number;
  default: number;
}

export interface TtsStatusResponse {
  available: boolean;
  stats: Record<string, unknown>;
  /** 引擎上报的调试参数描述表；未上报（非 GSV 引擎）为 null，前端据此隐藏参数区 */
  debug_params?: TtsDebugParamInfo[] | null;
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
    replyer_llm?: string;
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

// WebSocket

/**
 * WebSocket 消息。
 *
 * `type` 字段是 WS 广播类型，词汇与折叠规则见 `./events`（前端唯一事实源，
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

// 日志历史（GET /logs，扫 logs/webui 按天落盘 JSONL）

export interface LogEntryItem {
  timestamp: string;
  level: string;
  module: string;
  message: string;
  exception?: string;
}

export interface LogsQueryResponse {
  entries: LogEntryItem[];
  total: number;
  has_more_older: boolean;
  has_more_newer: boolean;
  /** 落盘不可用（未启用/目录缺失）时历史降级为空 */
  persist_available: boolean;
  /** 实际生效的窗口起点（Unix 毫秒；缺省=本次启动时刻） */
  window_start_ms: number;
}

// Tools

/** json = array/object/未声明 type 的复杂参数（JSON 文本域承载，提交时解析） */
export type ParameterType = 'string' | 'number' | 'integer' | 'boolean' | 'json';

export interface ParameterSpec {
  type: ParameterType;
  required: boolean;
  default?: unknown;
  description?: string;
  minimum?: number;
  maximum?: number;
}

/**
 * 工具熔断状态（GET /api/v1/tools 中每条工具的可选 `health` 字段）。
 *
 * 后端在工具有失败历史（熔断中或曾失败已恢复）时返回非 null；无任何失败历史时为 null 或不存在。
 */
export interface ToolHealth {
  state: 'tripped' | 'healthy';
  /** 触发熔断时的连续失败次数 */
  failure_count: number;
  /** 最后一次失败的错误文本 */
  last_error: string;
  /** 熔断时刻（Unix epoch 毫秒；未熔断的失败历史为 0） */
  tripped_at_ms: number;
}

/**
 * WS `tool.health.<tool_name>` 消息的 `data` 载荷。
 *
 * `state === 'open'` 表示该工具刚刚触发熔断；`state === 'closed'` 表示熔断恢复。
 * `tool_name` 与 `GET /api/v1/tools` 返回的 `ToolEntry.name` 等价。
 */
export interface ToolHealthEventData {
  tool_name: string;
  provider: string;
  state: 'open' | 'closed';
  failure_count: number;
  last_error: string;
  /** Unix epoch 毫秒 */
  timestamp_ms: number;
}

/**
 * 已注册工具条目（GET /api/v1/tools）。
 *
 * `name` 为完整工具名（`<provider>_<动词>_<对象>`，前缀内嵌）；`provider` /
 * `kind` / `category` 来自 ToolSpec 与注册时声明的提供者分类，不再从名字推断。
 */
export interface ToolEntry {
  name: string;
  /** 注册表调用键（`<provider>_<工具名>`）；停用开关与调试调用都以它为标识 */
  full_name: string;
  description?: string;
  parameters: Record<string, ParameterSpec>;
  /** 工具提供者标识（vts / warudo / obs / vision / memory / text_adv / framework / <mcp server 名>） */
  provider?: string;
  /** 同步（gather 等齐）/ 异步（fire-and-forget + 事件回传） */
  kind?: 'sync' | 'async';
  /** 提供者分类（avatar / studio / vision / memory / mcp / game / framework） */
  category?: string;
  /** 是否已停用（对 LLM 不可见且不可调用；[tools].disabled_tools 驱动） */
  disabled?: boolean;
  /** 异步工具的结果回传事件名（仅 kind === 'async' 时存在） */
  result_event?: string;
  /** 熔断状态快照（仅在被熔断时为非 null；REST 初值 + WS 实时覆盖） */
  health?: ToolHealth | null;
  /**
   * 工具所属 Provider 是否支持手动重连（`POST /tools/providers/{provider_id}/reconnect`）。
   *
   * 仅当为 true 时前端才在工具条目上渲染重连按钮；该字段由后端 `/api/v1/tools`
   * 按所属 Provider 派生填充——前端不二次推断。
   */
  supports_reconnect?: boolean;
}

export interface ToolsView {
  tools: ToolEntry[];
}

/**
 * 工具调试调用响应（POST /tools/{full_name}/invoke）。
 *
 * ToolExecutionResult 的 HTTP 形态：sync 工具即最终结果；async 工具为受理
 * 回执，真实结果经 WS `tool.result.<full_name>` 事件回传。
 */
export interface ToolInvokeResult {
  success: boolean;
  content: string;
  blocks: { kind: 'text' | 'image'; text: string; data: string; mime_type: string }[];
  error_message: string;
  structured_content?: unknown;
  duration_ms: number;
  timestamp_ms: number;
}

/** 工具提供者（GET /api/v1/tools/categories 中分类下的成员） */
export interface ToolProviderUnit {
  /** 提供者配置键（vts / vrchat / warudo / obs；mcp 下为 server 名） */
  key: string;
  /** 工具 provider 标识（通常与 key 相同，例外：obs → obs_control） */
  provider_name: string;
  description: string;
  /** 配置态：开关状态（位置由后端路由——tools.toml 段或提供者声明的 agents.toml 键） */
  enabled: boolean;
  /** 该提供者是否在配置中声明过（false = 已知成员但配置未写，可首次开启） */
  in_config: boolean;
  /** 随 Agent 启用的分类（game / framework）不可开关 */
  switchable: boolean;
  /** 运行态：registry 中该提供者已注册的工具数（含停用） */
  tool_count: number;
  /** 其中停用的工具数 */
  disabled_count: number;
  /** registry 中有该 Provider 的登记记录（false = 仅配置声明，待重启装配） */
  registered?: boolean;
  /** 已登记但 0 工具（通常连接失败降级登记；配合 last_error 展示原因） */
  degraded?: boolean;
  /** Provider 侧最近一次连接失败摘要（无失败历史为空串） */
  last_error?: string;
  /** Provider 级手动重连按钮可见性（无连接语义的 Provider 为 false） */
  supports_reconnect?: boolean;
  /** 随卡片展示的管理提示（如 Agent 私有 MCP 停用后采集器仍会连接） */
  notice?: string;
}

/** 工具提供者分类（GET /api/v1/tools/categories） */
export interface ToolCategoryView {
  category: string;
  providers: ToolProviderUnit[];
}

export interface ToolCategoriesView {
  categories: ToolCategoryView[];
}

export type ToolProviderControlAction = 'enable' | 'disable';

export interface ToolControlResponse {
  success: boolean;
  enabled: boolean;
  message: string;
}

export interface ToolProviderControlResponse {
  success: boolean;
  enabled: boolean;
  message: string;
}

/**
 * `POST /api/v1/tools/providers/{provider_id}/reconnect` 响应。
 *
 * - `recovered`：探活通过、熔断被清除的工具名列表。
 * - `still_tripped`：重连后探活仍失败、继续保持熔断的工具名列表；非空时
 *   前端按 warning 反馈（重连本身成功，但部分工具未恢复）。
 */
export interface ToolReconnectResponse {
  ok: boolean;
  provider_id: string;
  recovered: string[];
  still_tripped: string[];
  /** 工具集刷新报告（降级登记补注册 / server 清单换血）；刷新异常时为 null */
  refreshed?: { added: string[]; removed: string[]; count: number } | null;
}

// Simulator 控制 API

/**
 * SimulatorService 实时状态（`/api/v1/simulator/status` 响应）。
 *
 * 字段语义：
 * - ``enabled``：当前进程在组合根加载时 ``[simulator].enabled`` 的值；
 *   即便 ``enabled=false`` 端点仍返回（不抛 404），前端据此渲染"未启用"空态
 *   并引导用户去 `Settings` 打开开关。
 * - ``is_available``：当前进程内存里是否持有 SimulatorService 实例（用于
 *   区分"配置启用但 LLMManager 未注入导致 setup 提前返回"与"完全没装配"）。
 * - ``is_running``：当前是否在生成循环里。
 * - ``message``：后端的状态说明文案（直接展示）。
 * - ``config``：只读配置摘要（见 backend `simulator._CONFIG_SUMMARY_KEYS`）。
 */
export interface SimulatorStatus {
  enabled: boolean;
  is_available: boolean;
  is_running: boolean;
  /** 当前运行模式（off/generate/replay） */
  mode: string;
  replay_progress: SimulatorReplayProgress | null;
  /** 生成循环最后一次致命故障描述（LLM 不可恢复错误等，无则 null） */
  last_error: string | null;
  message: string;
  config: Record<string, unknown>;
}

/** replay 模式回放进度 */
export interface SimulatorReplayProgress {
  date: string | null;
  total: number;
  remaining: number;
}

/** 可回放录制日期条目（带当日弹幕条数） */
export interface ReplayDateEntry {
  date: string;
  danmaku_count: number;
}

/** 观众模拟器常驻人设（sim_personas 表的运行时视图） */
export interface SimPersona {
  user_id: string;
  user_nickname: string;
  role: string;
  personality: string;
  speaking_style: string;
  fans_medal_level: number;
  guard_level: number;
  is_temporary: boolean;
  is_active: boolean;
  messages_generated: number;
}

/** 模拟器礼物目录条目（sim_gifts 表的运行时视图） */
export interface SimGift {
  gift_id: string;
  gift_name: string;
  category: string;
  weight: number;
  data_type: string;
  unit_price: number;
  sc_amount_rmb: number | null;
}

/**
 * Simulator 启停响应（`/api/v1/simulator/start` 与 `…/stop` 共用）。
 */
export interface SimulatorControlResponse {
  success: boolean;
  message: string;
  is_running?: boolean;
}

/** 模拟器启用/停用响应（`/simulator/enable` 与 `…/disable` 共用；status 为动作后的最新状态） */
export interface SimulatorAssemblyResponse {
  success: boolean;
  message: string;
  status?: SimulatorStatus;
}

/** 可回放录制日期列表响应（GET /api/v1/simulator/replay/dates） */
export interface ReplayDatesResponse {
  dates: ReplayDateEntry[];
}

/** 常驻人设列表响应（GET /api/v1/simulator/personas；pool 未装配时为空列表 + is_available=false） */
export interface PersonaListResponse {
  personas: SimPersona[];
  is_available: boolean;
}

/** 新增常驻人设响应（失败时 persona 为空） */
export interface PersonaCreateResponse {
  success: boolean;
  message?: string;
  persona?: SimPersona;
}

/** 常驻人设更新 / 删除的通用响应 */
export interface PersonaOperationResponse {
  success: boolean;
  message?: string;
}

/** 礼物目录列表响应（GET /api/v1/simulator/gifts；生成器未装配时为空列表 + is_available=false） */
export interface GiftListResponse {
  gifts: SimGift[];
  is_available: boolean;
}

/** 新增礼物响应（失败时 gift 为空） */
export interface GiftCreateResponse {
  success: boolean;
  message?: string;
  gift?: SimGift;
}

/** 礼物更新 / 删除的通用响应 */
export interface GiftOperationResponse {
  success: boolean;
  message?: string;
}

// Rundown（流程单编排页）

/**
 * 流程单运行时快照（`/api/v1/rundown/state` 的 `snapshot` 字段）。
 *
 * - `status` 为后端派生值：`idle`（未加载）/ `armed`（已装载待开播）/
 *   `running` / `paused` / `done`；
 *   前端据此切换"未加载"/"待开播"/"运行中"/"已暂停"/"已结束"布局。
 * - `current` 为 null 表示当前无环节（idle 或 done）。
 * - `paused`：暂停中时为 true；前端据此 toggle 暂停/继续按钮与本地 tick。
 * - `current.elapsed_ms` 为后端扣除暂停后的累计已播毫秒；
 *   `remaining_ms = expected_ms - elapsed_ms`，前端用 1s 本地 tick 重算显示。
 * - `progress_percent` 可能为 null（快照缺失），前端按 fallback 处理。
 */
export interface RundownSnapshot {
  status: 'idle' | 'armed' | 'running' | 'paused' | 'done';
  rundown_id: string;
  title: string;
  current: RundownCurrentSegment | null;
  index: number;
  total: number;
  progress_percent: number | null;
  paused: boolean;
}

/** 当前环节视图（快照嵌入对象；计时已扣除暂停时长）。 */
export interface RundownCurrentSegment {
  id: string;
  title: string;
  expected_ms: number;
  elapsed_ms: number;
  remaining_ms: number;
  /** 说话模式：play 边玩边说 / talk 杂谈（空 = 按游戏在线状态自动判定） */
  mode?: string | null;
  /** 本环节要聊的提纲要点（主播按点推进） */
  beats?: string[];
}

/** 流程单环节完整定义（`/api/v1/rundown/state` 的 `segments` 字段）。 */
export interface RundownSegmentView {
  id: string;
  title: string;
  task_description: string;
  expected_ms: number;
  min_duration_ms: number | null;
  notes: string | null;
  /** 说话模式：play 边玩边说 / talk 杂谈（空 = 按游戏在线状态自动判定） */
  mode?: 'play' | 'talk' | null;
  /** 本环节要聊的提纲要点（主播按点推进，没聊完时不会自己提前切环节） */
  beats?: string[];
}

/** 流程单变更历史（最近 50 条，旧→新由后端保证）。 */
export interface RundownTransitionEntry {
  action: string;
  segment_id: string;
  by: 'agent' | 'human' | 'system';
  at_ms: number;
}

/** 流程单配置摘要（只读；写需走 Settings 页）。 */
export interface RundownConfig {
  rundown_id: string;
}

/**
 * `GET /api/v1/rundown/state` 完整响应。
 *
 * - `available=false` 表示后端未加载流程单（agent 未启动等），
 *   前端按"不可用态"渲染引导用户去编排页新建。
 * - `message` 在 available=false 时填入原因文案，available=true 时为 null。
 * - `transitions` / `segments` 仅在 available=true 时非空。
 */
export interface RundownStateResponse {
  available: boolean;
  message: string | null;
  snapshot: RundownSnapshot | null;
  transitions: RundownTransitionEntry[];
  segments: RundownSegmentView[];
  config: RundownConfig;
}

/**
 * 流程单控制动作枚举（与后端 control 端点对齐；后端固定 by="human"）。
 *
 * - `pause` / `resume` 仅在对应状态合法；
 * - `goto` 需要 `segment_id`；
 * - `next` 在末段时结束整场流程单；
 * - `restart` 整场重开（游标回首环节、计时清零；导演通道）；
 * - `insert` 需要 `payload`（应急插话题：当前环节后插一次性环节）。
 */
export type RundownControlAction = 'pause' | 'resume' | 'next' | 'goto' | 'restart' | 'insert';

/** `insert` 动作的一次性应急话题内容（标题必填，内容可选）。 */
export interface RundownInsertPayload {
  title: string;
  content?: string;
}

/** `POST /api/v1/rundown/control` 请求体。 */
export interface RundownControlRequest {
  action: RundownControlAction;
  segment_id?: string;
  payload?: RundownInsertPayload;
}

/**
 * `POST /api/v1/rundown/control` 响应。
 *
 * `success=false` 时 `message` 填拒绝/错误原因（前端用 ElMessage 弹窗）；成功时
 * `snapshot` 是控制后最新快照（前端用其刷新展示，避免 WS 抖动期的闪烁）。
 */
export interface RundownControlResponse {
  success: boolean;
  message: string;
  snapshot: RundownSnapshot | null;
}

// Rundown 流程单库（编辑器）

/**
 * 流程单完整定义——库列表项与保存请求体共用同一形状。
 *
 * `rundown_id` 为机器标识、不在用户契约：保存请求省略/空串 = 新建（服务端
 * 生成）；带 id = 保存该份单（id 必须已存在）。库列表响应始终携带。
 *
 * 完整性校验（环节 id 唯一、时长下界、最短停留不超预期）由后端领域模型负责，
 * 前端仅做非空预检以省一次往返。
 */
export interface RundownDefinition {
  rundown_id?: string;
  title: string;
  segments: RundownSegmentView[];
}

/** `GET /api/v1/rundowns` 响应；`current_id` 为空表示配置未选单（走内置默认流程单）。 */
export interface RundownListResponse {
  success: boolean;
  message: string;
  rundowns: RundownDefinition[];
  current_id: string;
}

/** `GET /api/v1/rundowns/template` 响应（内置默认流程单，新建预填模板）。 */
export interface RundownTemplateResponse {
  success: boolean;
  message: string;
  definition: RundownDefinition | null;
}

/** 流程单库写操作统一响应（upsert / delete / duplicate / activate）。 */
export interface RundownMutateResponse {
  success: boolean;
  message: string;
  rundown_id: string | null;
}

// 编排页提问箱 / 话题卡（`/api/v1/talk-cards*`）

/** 话题卡种类：marshmallow 提问箱 / episode 往场趣事 / opinion 二选一态度。 */
export type TalkCardKind = 'marshmallow' | 'episode' | 'opinion';

/** 新建 / 导入话题卡的请求体。 */
export interface NewTalkCard {
  kind: TalkCardKind;
  title: string;
  body?: string;
  asker?: string;
  tags?: string[];
  enabled?: boolean;
}

/** 落库后的话题卡（`used_in_session_id` 为空 = 没用过）。 */
export interface TalkCard extends Required<NewTalkCard> {
  id: number;
  used_in_session_id: number | null;
  used_at_ms: number | null;
  created_at_ms: number;
  updated_at_ms: number;
}

/** `GET /api/v1/talk-cards` 响应。 */
export interface TalkCardListResponse {
  success: boolean;
  message: string;
  cards: TalkCard[];
}

/** 话题卡写操作统一响应。 */
export interface TalkCardMutateResponse {
  success: boolean;
  message: string;
  cards: TalkCard[];
  affected: number;
}

// 导出 settings / llm 子模块

export * from './settings';
export * from './llm';
export * from './review';
export * from './session';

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
  /** 本场主播发言条数（本场累计口径；仅进行中场次条目回填，其余为 null） */
  speech_count?: number | null;
  /** 本场观众弹幕条数（本场累计口径，排除模拟注入；仅进行中场次条目回填，其余为 null） */
  danmaku_count?: number | null;
  /** 本场付费礼物折算人民币合计（元，无可折算付费为 null 与 0 元区分；仅进行中场次条目回填） */
  gift_cny?: number | null;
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

/** 流程单单段执行事实（一次进入 = 一条；goto 回跳会再次出现） */
export interface RundownSegmentRun {
  seg_id: string;
  seg_title: string;
  seg_index: number;
  entered_at_ms: number;
  /** 空 = 直到场次结束/当前时刻仍停留在该环节（停留未封口） */
  left_at_ms: number | null;
  /** 墙钟停留（含暂停；未封口只含已确认部分，进行中场次恒 0） */
  dwell_ms: number;
  /** 进入时该环节的预计时长 */
  expected_ms: number | null;
  pause_ms: number;
  /** 本段内发生过几次暂停 */
  pause_count: number;
  /** 进入本段的触发方（agent/human/system） */
  by: string;
  /** 进入本段的变更动作（begin/next/goto/append/load/restore…） */
  action: string;
}

/** 流程单计划环节（该场实例快照里的环节全量，含尚未到达的） */
export interface RundownPlannedSegment {
  seq: number;
  seg_id: string;
  title: string;
  task_description: string;
  expected_ms: number;
  min_duration_ms: number | null;
  notes: string | null;
  mode: string | null;
  beats: string[];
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

// ==================== Vision（视觉捕获） ====================

/** 单台显示器（mss 枚举；index=0 为虚拟合屏，不参与选择） */
export interface VisionMonitor {
  index: number;
  left: number;
  top: number;
  width: number;
  height: number;
  is_primary: boolean;
}

/** `GET /vision/monitors` 响应 */
export interface VisionMonitorsResponse {
  count: number;
  monitors: VisionMonitor[];
}

/** `GET /vision/preview` 响应（抓帧 + region 叠框标注） */
export interface VisionPreviewResponse {
  image_b64: string;
  width: number;
  height: number;
  monitor_index: number;
  region: number[] | null;
}

/** 单平台虚拟形象调试状态（`GET /avatar/debug/status` 成员） */
export interface AvatarDebugPlatformStatus {
  platform: string;
  connected: boolean | null;
  /** 各平台均未暴露"当前表情"读取通道，恒为 null（预留字段） */
  current_expression: string | null;
  detail: string;
  actions: { name: string; type?: string }[];
  emotions: string[];
  stats: Record<string, unknown>;
}

/** `GET /avatar/debug/status` 响应 */
export interface AvatarDebugStatusResponse {
  platforms: AvatarDebugPlatformStatus[];
}

/** `POST /avatar/debug/trigger` 请求 */
export interface AvatarDebugTriggerRequest {
  platform: string;
  kind: 'expression' | 'parameter' | 'action';
  key: string;
  value: number;
}

/** `POST /avatar/debug/trigger` 响应（success=false 表示业务拒绝，原因在 detail） */
export interface AvatarDebugTriggerResponse {
  platform: string;
  kind: string;
  key: string;
  value: number;
  success: boolean;
  detail: string;
  structured_content: Record<string, unknown> | null;
}

/** `GET /avatar/expression_sheet/state`：此刻该显示的差分图（情绪取面捕合成器的主表情） */
export interface ExpressionSheetState {
  emotion: string;
  /** 已按目录扫描结果解析（缺图回退 neutral）；null = 没有可显示的图 */
  image_url: string | null;
}

/** 形象调校页的一个可调字段（标题、说明、范围取自后端配置 Schema） */
export interface AvatarTuningField {
  key: string;
  value: unknown;
  title: string;
  description: string;
  /** JSON Schema 类型：boolean / integer / number */
  type: string;
  min: number | null;
  max: number | null;
  /** 配置页里归为"高级"的字段（调校页照样显示，只是排在组内靠后也无妨） */
  advanced: boolean;
}

/** 一个情绪的表情配方：默认、生效（含人设覆盖）与是否改过 */
export interface AvatarTuningRecipe {
  family: string;
  offsets: Record<string, number>;
  motion: number;
  default_offsets: Record<string, number>;
  default_motion: number;
  overridden: boolean;
}

/** `GET /avatar/tuning`：调校页需要的全部静态信息 */
export interface AvatarTuningProfile {
  fields: AvatarTuningField[];
  recipes: Record<string, AvatarTuningRecipe>;
  /** 配方里能写的键与允许的最大偏移量 */
  recipe_keys: { key: string; span: number }[];
  motion_range: [number, number];
  channels: { name: string; min: number; max: number }[];
  /** 各驱动的换算校准项（如 VTS 上"正常睁眼"对应的输入值） */
  calibrations: { driver: string; items: AvatarTuningField[] }[];
  actions: { name: string; kind: string; description: string }[];
  /** 运行中的调参 / 配方 / 校准项和 avatar.toml 不一致（有没保存的修改） */
  unsaved: boolean;
}

/** `GET /avatar/tuning/state`：此刻的身体状态 */
export interface AvatarTuningState {
  frame: Record<string, number>;
  emotion: string;
  mood: { valence: number; arousal: number };
  thinking: boolean;
  speaking: boolean;
  /** 手动摆姿是否生效中 */
  manual: boolean;
  drivers: string[];
  /** 帧循环是否在跑（没有驱动挂着时不跑，形象不会动） */
  running: boolean;
  /** 最近约 10 秒的实际帧率、最长帧间隔、超过两倍帧周期的次数（卡顿） */
  loop: { fps: number; max_gap_ms: number; stalls: number };
}

/** 观众身份确认状态：confirmed=已确认 / pending=与老观众同名、待人工确认是不是同一个人 */
export type ViewerLinkStatus = 'confirmed' | 'pending';

/** 单行观众统计（viewers 表行投影） */
export interface ViewerListItem {
  /** 内部观众 ID：档案页与各单观众接口按它定位 */
  viewer_id: number;
  platform: string;
  /** 代表外部 ID（账号 ID 优先，其次开放平台 ID；没有真实 ID 时为空），只作展示 */
  user_id: string;
  user_name: string;
  link_status: ViewerLinkStatus;
  message_count: number;
  gift_count: number;
  replied_count: number;
  interaction_count: number;
  /** 付费次数 = 礼物 + SC + 上舰（B 站不计银瓜子免费礼物） */
  paid_count: number;
  /** 付费总额（金瓜子，展示层 ÷1000 = 元） */
  paid_amount: number;
  last_active_ms: number;
  sessions_count?: number;
  forget_requested_at_ms?: number | null;
}

export interface ViewerListResponse {
  /** 命中搜索条件的全量行数（分页器 total） */
  total: number;
  items: ViewerListItem[];
}

/** 按天弹幕量点（本地日期 YYYY-MM-DD） */
export interface DailyDanmakuPoint {
  day: string;
  count: number;
}

/** 互动分析聚合（GET /api/v1/viewers/insights）；活跃分桶互斥 */
export interface ViewerInsights {
  total_viewers: number;
  active_today: number;
  active_week: number;
  active_month: number;
  active_older: number;
  never_replied: number;
  gift_viewers: number;
  daily_danmaku: DailyDanmakuPoint[];
}

/** 观众用过的一个昵称及其最早、最晚出现时刻 */
export interface ViewerNameItem {
  user_name: string;
  first_seen_ms: number;
  last_seen_ms: number;
}

/** 另一位观众的简要信息（并入建议等） */
export interface ViewerBrief {
  viewer_id: number;
  user_name: string;
}

/** 单观众档案（GET /api/v1/viewers/{viewerId}） */
/** 确认过和这位观众是同一个人的游戏玩家（删观众时一并删除） */
export interface ViewerLinkedPlayer {
  player_id: number;
  game: string;
  /** 玩家最近一次见到时的名字 */
  name: string;
}

export interface ViewerDetail {
  viewer_id: number;
  platform: string;
  /** 代表外部 ID（账号 ID 优先） */
  user_id: string;
  /** 平台账号 ID（B 站 uid） */
  account_id: string | null;
  /** 开放平台 ID（B 站 open_id） */
  open_id: string | null;
  /** 发出 open_id 的开放平台应用；空串 = 存量数据不明 */
  open_app_id: string | null;
  user_name: string;
  /** 用过的昵称（含当前昵称），最近在前 */
  names: ViewerNameItem[];
  link_status: ViewerLinkStatus;
  /** 待确认时建议并入的老观众 */
  link_candidate: ViewerBrief | null;
  message_count: number;
  gift_count: number;
  replied_count: number;
  interaction_count: number;
  /** 付费次数 = 礼物 + SC + 上舰 */
  paid_count: number;
  /** 付费总额（金瓜子，展示层 ÷1000 = 元） */
  paid_amount: number;
  last_active_ms: number;
  first_seen_ms: number | null;
  gift_total_count: number;
  sc_total_amount: number;
  sc_total_count: number;
  session_count: number;
  sessions_count?: number;
  forget_requested_at_ms?: number | null;
  forget_due_at_ms?: number | null;
  /** 确认过关联的游戏玩家：删这位观众时一并删除 */
  linked_players?: ViewerLinkedPlayer[];
}

/** 对话交织行：viewer=观众消息 / reply=主播对其的回复 */
export interface ViewerDialogueItem {
  id: number;
  kind: 'viewer' | 'reply';
  content: string;
  timestamp_ms: number;
  live_session_id: number | null;
  message_type: string | null;
  message_id: string | null;
  reply_to_message_id: string | null;
  simulated: boolean;
}

export interface ViewerDialogueResponse {
  items: ViewerDialogueItem[];
  /** 下一批游标（观众消息主轴），无更多为 null */
  next_before: number | null;
}

export interface ViewerGiftItem {
  timestamp_ms: number;
  live_session_id: number | null;
  gift_name: string;
  gift_count: number;
  /** 标价总额（金瓜子，展示层 ÷1000 = 元） */
  total_price: number;
  simulated: boolean;
}

export interface ViewerSuperChatItem {
  timestamp_ms: number;
  live_session_id: number | null;
  amount: number;
  message: string;
  simulated: boolean;
}

/** 观众贡献：汇总 + 明细（GET /api/v1/viewers/{viewerId}/contributions） */
export interface ViewerContributions {
  gift_total_count: number;
  sc_total_amount: number;
  sc_total_count: number;
  gifts: ViewerGiftItem[];
  super_chats: ViewerSuperChatItem[];
}

/** 观众参与的单个场次聚合行 */
export interface ViewerSessionItem {
  live_session_id: number;
  title: string | null;
  message_count: number;
  first_ms: number;
  last_ms: number;
}

export interface ViewerSessionsResponse {
  items: ViewerSessionItem[];
}

/** 一位待确认观众：新建的这一位 + 建议并入的老观众，供人工比对 */
export interface PendingViewerItem {
  viewer_id: number;
  platform: string;
  user_name: string;
  account_id: string | null;
  open_id: string | null;
  message_count: number;
  interaction_count: number;
  /** 付费总额（金瓜子） */
  paid_amount: number;
  last_active_ms: number;
  candidate: ViewerBrief | null;
  candidate_account_id: string | null;
  candidate_open_id: string | null;
  /** 老观众最近一次以该昵称出现的时刻 */
  candidate_name_seen_ms: number;
  candidate_message_count: number;
  candidate_interaction_count: number;
  candidate_paid_amount: number;
  candidate_last_active_ms: number;
  /** 老观众用过的昵称（最近在前） */
  candidate_names: string[];
}

export interface PendingViewersResponse {
  total: number;
  items: PendingViewerItem[];
}

/** 观众身份人工处理的结果：处理后应查看的观众（合并的目标 / 拆出的新观众 / 原观众） */
export interface ViewerIdentityActionResponse {
  viewer_id: number;
}

export interface ViewerDeleteResponse {
  deleted: boolean;
  added_to_forget_list: boolean;
}

export interface ForgetListCountResponse {
  count: number;
}

export interface ForgetListRemoveResponse {
  removed: boolean;
  count: number;
}

// ===== 记忆数据（/api/v1/memory/commitments|archive|settle） =====

/** 承诺状态：open 未了结 / closed 已了结 / void 判误记 */
export type CommitmentStatus = 'open' | 'closed' | 'void';

/** 承诺表一行（GET /api/v1/memory/commitments） */
export interface CommitmentItem {
  id: number;
  /** 动作标题（1..60 字） */
  what: string;
  /** 她播出原句的逐字片段；手工登记的承诺为空串 */
  quote: string;
  /** 对某位观众（内部观众 ID）；null = 不针对具体人 */
  viewer_id: number | null;
  /** 那位观众当前的昵称（读不到时为 null） */
  viewer_name: string | null;
  /** 挂在哪个游戏；null = 不挂 */
  game: string | null;
  /** 答应时角色所在的游戏存档编号；空串 = 不分存档或存档不明 */
  save_id: string;
  /** 那个存档给人看的名字（只显示） */
  save_name: string;
  status: CommitmentStatus;
  /** 登记它的场次；手工登记的承诺为 null */
  created_session_id: number | null;
  /** 了结那句的原话 */
  close_quote: string | null;
  created_at_ms: number;
  updated_at_ms: number;
}

/** 承诺列表：筛选后的行与两个计数（页面顶部与筛选按钮用） */
export interface CommitmentListResponse {
  items: CommitmentItem[];
  /** 当前筛选条件下的条数 */
  total: number;
  open_count: number;
  void_count: number;
}

/** 手工登记承诺请求体 */
export interface CommitmentCreatePayload {
  /** 动作标题（1..60 字） */
  what: string;
  /** 她当时说的原话（可空） */
  quote?: string;
  viewer_id?: number | null;
  game?: string | null;
}

/** 标为了结请求体（了结依据原话可空） */
export interface CommitmentClosePayload {
  close_quote?: string;
}

/** 承诺记录写操作统一回执（标为了结 / 判误记 / 删除 / 删档案行 / 重新整理共用） */
export interface CommitmentMutationResponse {
  success: boolean;
  detail: string;
}

/** 场次档案的一行：标题加她说的原话 */
export interface ArchiveLineItem {
  id: number;
  live_session_id: number;
  /** 标题（游戏相关的写上游戏名） */
  text: string;
  /** 她播出原句的逐字片段 */
  quote: string;
  /** 原话所在的台词行 */
  evidence_chat_id: number;
  /** 写的是哪个游戏里的事；null = 与游戏无关 */
  game: string | null;
  /** 那件事发生时角色所在的游戏存档编号；空串 = 不分存档或存档不明 */
  save_id: string;
  /** 那个存档给人看的名字（只显示） */
  save_name: string;
  /** 人改过标题或稳定标记、或是人新增的：之后的整理不能去掉或替换 */
  human_locked: boolean;
  /** 在最新一份快照里：下一场开播会记得 */
  in_snapshot: boolean;
  /** 最新快照里标的是名字、住处、关系这类稳定的事 */
  lasting: boolean;
  /** 人放回或新增进最新快照的行：整理取舍时排最前、不挤掉 */
  pinned: boolean;
}

/** 某一场的档案行（按写入顺序），连同这一场的审核状态与最新一份快照的概况 */
export interface ArchiveListResponse {
  live_session_id: number;
  items: ArchiveLineItem[];
  /** 标已审的时刻；null = 待审 */
  reviewed_at_ms: number | null;
  /** 这一场整理完了没有（没整理完不能新增、标已审） */
  settled: boolean;
  /** 最新一份快照所在的场次；null = 还没有存下的快照（放回、标稳定、新增做不了） */
  snapshot_session_id: number | null;
  /** 最新快照里人放回、新增的行数 */
  snapshot_pinned_count: number;
  /** 一份快照里人放回、新增的行至多几行；满了要先取消一条才能再放回或新增 */
  snapshot_pinned_max: number;
}

/** 从这一场她播出的一句台词里截原话、写标题，新增一行档案 */
export interface ArchiveLineCreatePayload {
  evidence_chat_id: number;
  /** 从那句台词里逐字截取（至多 80 字） */
  quote: string;
  /** 标题（至多 30 字） */
  text: string;
  lasting: boolean;
}

/** 整理时没能登记的条目类型：承诺 / 档案行 / 观众候选 / 社交事实 / 玩家互动 */
export type UnregisteredKind =
  | 'commitment'
  | 'archive'
  | 'candidate'
  | 'social_fact'
  | 'interaction';

/** 观众候选类型：观众定下的 / 她说欠着的 / 老观众近况 */
export type CandidateKind = 'viewer_defined' | 'claimed_missing' | 'viewer_self';

/** 观众候选状态：待审 / 已批 / 已驳回 */
export type CandidateStatus = 'pending' | 'approved' | 'rejected';

/** 记录里和"她说欠着的"那件事字面最接近的一条承诺 */
export interface NearCommitment {
  id: number;
  what: string;
  status: CommitmentStatus;
}

/** 观众候选的一行：人批准才生效 */
export interface CandidateItem {
  id: number;
  live_session_id: number;
  kind: CandidateKind;
  /** 标题（不写观众昵称） */
  title: string;
  /** 老观众近况所属观众当前昵称；其余候选为空 */
  viewer_name?: string | null;
  /** 观众那条弹幕里定下这件事的那一段（已知昵称已遮成某位观众）；她说欠着的一类可能为空 */
  viewer_quote: string;
  /** 她那句回应（或说欠着的那句）的逐字片段 */
  reply_quote: string;
  game: string | null;
  save_name: string;
  status: CandidateStatus;
  created_at_ms: number;
  decided_at_ms: number | null;
  archive_line_id: number | null;
  commitment_id: number | null;
  /** 她说欠着的一类（待审时）：记录里未了结、已了结里最接近的至多 3 条 */
  nearest_commitments?: NearCommitment[];
}

/** 观众候选列表与待审数 */
export interface CandidateListResponse {
  items: CandidateItem[];
  pending_count: number;
}

/** 玩家的互动种类：打招呼（按场计）/ 送东西 / 切磋 / 一起做事 / 帮过忙 */
export type PlayerInteractionKind = 'greet' | 'gift' | 'spar' | 'together' | 'helped';

/** 运营者确认过和这位玩家是同一个人的直播间观众（只用来连带删除，从不告诉她） */
export interface PlayerLinkedViewer {
  viewer_id: number;
  /** 观众当前昵称；读不到为空 */
  user_name: string;
  confirmed_at_ms: number;
}

/** 见过这位玩家的一个存档；online_mode 是那台服务器验不验正版账号（off 时按名字认人） */
export interface PlayerSave {
  save_id: string;
  save_name: string;
  online_mode: 'on' | 'off' | 'unknown';
}

/** 记忆页"游戏里的人"的一行：她在游戏里遇到过的一位玩家 */
export interface PlayerItem {
  id: number;
  game: string;
  /** 游戏给这个账号的 UUID（删玩家按它进不记录名单） */
  uuid: string;
  /** 最近一次见到时的名字 */
  name: string;
  former_names: string[];
  /** 运营者维护的纯游戏侧常用称呼（与观众对号彻底无关） */
  aliases: string[];
  /** 见过他的存档，按第一次见到的先后 */
  saves: PlayerSave[];
  first_seen_ms: number;
  last_seen_ms: number;
  /** 互动条数（按种类；没出现的种类就是 0） */
  interactions: Partial<Record<PlayerInteractionKind, number>>;
  linked_viewers: PlayerLinkedViewer[];
  /** 他在游戏公屏发"忘了我"的时刻；宽限期满后自动删除 */
  forget_requested_at_ms: number | null;
}

/** 玩家列表（最近见到的在前） */
export interface PlayerListResponse {
  items: PlayerItem[];
}

/** 玩家自述的一行：他在游戏公屏说的关于他自己的事、她当场接住了，人批准才进他的玩家线索 */
export interface PlayerCandidateItem {
  id: number;
  live_session_id: number;
  player_id: number;
  /** 这位玩家最近一次见到时的名字；读不到为空 */
  player_name: string;
  /** 标题（用"他"指他） */
  title: string;
  /** 他那句游戏公屏的逐字片段 */
  player_quote: string;
  /** 她回他的那句的逐字片段 */
  reply_quote: string;
  /** 她在哪儿回的：游戏公屏 / 直播里 */
  reply_in: 'game_chat' | 'speech';
  status: CandidateStatus;
  created_at_ms: number;
  decided_at_ms: number | null;
}

/** 玩家自述列表与待审数 */
export interface PlayerCandidateListResponse {
  items: PlayerCandidateItem[];
  pending_count: number;
}

/** 确认这位玩家是直播间的哪位观众 */
export interface PlayerLinkPayload {
  viewer_id: number;
}

/** 运营者更新一位玩家的纯游戏侧常用称呼 */
export interface PlayerAliasesUpdatePayload {
  aliases: string[];
}

/** 更新玩家常用称呼后的回执（返回清洗落库后的最终列表） */
export interface PlayerAliasesResponse {
  id: number;
  name: string;
  aliases: string[];
}

/** 批准一条候选：可改标题；观众定下的可标稳定 */
export interface CandidateApprovePayload {
  title?: string;
  lasting?: boolean;
}

/** 整理时看懂了却没能登记的条目：留原话给运营者判断要不要手工登记 */
export interface UnregisteredItem {
  kind: UnregisteredKind;
  what: string;
  quote: string;
  /** 没登记的原因（代码给的固定措辞） */
  reason: string;
}

/** 整理对档案快照的一处改动：去掉 / 换成本场新写的一行 / 超出上限被挤出 / 没采纳的操作 */
export type SnapshotChangeAction = 'drop' | 'replace' | 'evicted' | 'refused';

/** 整理对上一份档案快照做的一处改动，给运营者核对去掉的理由与证据 */
export interface SnapshotChange {
  action: SnapshotChangeAction;
  /** 被动到的那一行旧档案的标题 */
  what: string;
  reason: string;
  /** 本场作证据的那句台词原文（去掉、替换时） */
  quote: string;
}

/** 一场的整理报告：失败原因，或成功时那些没能登记的条目与档案快照的改动 */
export interface SettleReport {
  /** 整理失败的原因；成功时为 null */
  failure_reason: string | null;
  unregistered: UnregisteredItem[];
  snapshot_changes: SnapshotChange[];
  /** 这一场列进待审区的观众候选数（按类型） */
  /** 列进待审区的条数：观众候选按类型，玩家自述记在 player_self */
  candidates_listed?: Partial<Record<CandidateKind | 'player_self', number>>;
  /** 因含观众个人信息被代码丢掉的候选数（内容不写进报告） */
  candidates_personal_dropped?: number;
  /** 写进档案、标了“游戏记录里没核实到”的完成说法几条（她说游戏里做成了，记录里对不上） */
  unverified_claims?: number;
  /** 行号引错但引文逐字正确、经全场台词检索收档的条目留痕（大量命中说明行号已系统性错位） */
  quote_rescues?: string[];
  /** 这一场的唠叨指标；本场没点名旧事也没推卡时为 null */
  side_effects?: SideEffectStats | null;
}

/** 一类记忆线索这一场推了几张、她点名用上几张 */
export interface CardKindStat {
  pushed: number;
  used: number;
}

/** 一场的唠叨指标：只有编号和数字，和召回成对看 */
export interface SideEffectStats {
  /** 台词点名旧事的次数（一句点两条算两次） */
  mentions: number;
  /** 被点名的不同条目数 */
  items: number;
  /** 同一条被点名最多的次数与那条的编号 */
  max_per_item: number;
  max_item: string;
  p95_per_item: number;
  /** 没人问时主动点名的次数与每小时次数 */
  unprompted: number;
  unprompted_per_hour: number;
  /** 任意 30 分钟里被点名 3 次及以上的条目数 */
  circling_items: number;
  /** 记忆线索按卡类推了几张、用上几张 */
  cards: Record<string, CardKindStat>;
  /** 只由她自己的台词触发的卡数 */
  self_triggered_cards: number;
  /** 同一位游戏玩家被推卡最多的张数 */
  max_cards_per_player: number;
}

/** 一场正式场的整理状态（GET /api/v1/memory/settle） */
export interface SettleSessionItem {
  live_session_id: number;
  title: string | null;
  started_at_ms: number;
  ended_at_ms: number | null;
  /** 整理完成时刻；null = 待整理 */
  settled_at_ms: number | null;
  /** 自动重试次数 */
  settle_attempts: number;
  settle_report: SettleReport | null;
  /** 本场写了几行档案 */
  archive_count: number;
  /** 标已审的时刻；null = 待审 */
  reviewed_at_ms: number | null;
}

/** 整理状态列表：待整理场数与最近的正式场整理状态 */
export interface SettleListResponse {
  /** 待整理（且自动重试没用完）的正式场数 */
  pending_count: number;
  /** 自动重试用尽、停在未整理的正式场数 */
  failed_count?: number;
  /** 当前正在跑下播整理的场数 */
  running_count?: number;
  /** 自动重试上限 */
  max_attempts: number;
  /** 列出的场次里整理完了、还没标已审的场数 */
  review_pending_count: number;
  /** 最近的正式场，新的在前 */
  items: SettleSessionItem[];
}
export * from './skills';
