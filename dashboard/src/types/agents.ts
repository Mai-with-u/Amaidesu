/** Agent 运行态观测与控制、任务卡接口类型（`/api/v1/agents`、`/api/v1/tasks`）。 */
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
  message?: string;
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
