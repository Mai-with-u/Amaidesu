/**
 * Maigo 同步页类型：与后端 /api/v1/maigo-sync 响应模型一一镜像
 * （src/modules/dashboard/schemas/maigo_sync.py）。
 */

/** 一条未结案的跨端便条（来自副屏群聊/私聊的实时事项） */
export interface MaigoSignalItem {
  signal_id: number;
  kind: string;
  requester: string;
  content: string;
  status: string;
  reply_back: boolean;
  reply_note: string;
  created_at_ms: number;
}

/** 本场签出的跨端话头卡消费进度 */
export interface MaigoTopicCardStats {
  total: number;
  used: number;
}

/** 一场签入尚未成功的场次（签入重试中或即将落盘待补推） */
export interface MaigoPendingCheckinSession {
  live_session_id: number;
  title: string;
  started_at_ms: number;
  ended_at_ms: number | null;
  discarded: boolean;
}

/** 同步桥接器运行态快照（assembled=false = 未启用，其余字段无意义） */
export interface MaigoSyncStatus {
  assembled: boolean;
  branch_id: string;
  base_url: string;
  live: boolean;
  live_session_id: number | null;
  session_title: string;
  segment_title: string;
  started_at_ms: number | null;
  save_id: string | null;
  checkout_id: string;
  brief_etag: string;
  checkout_failed_sessions: number[];
  topic_cards: MaigoTopicCardStats;
  consumed_seed_count: number;
  pending_seed_count: number;
  open_signals: MaigoSignalItem[];
  heartbeat_interval_ms: number;
  heartbeat_loop_alive: boolean;
  sse_loop_alive: boolean;
  last_heartbeat_ok_ms: number;
  last_error: string;
  sessions_pending_checkin: MaigoPendingCheckinSession[];
}

/** 本轮回填的待送总量（进度分母；字段名与桥接器返回键一致） */
export interface MaigoBackfillTotals {
  l1_entries_total: number;
  l0_sessions_total: number;
  world_records_total: number;
  kg_relations_total: number;
}

/** 落盘断点的已完成集合计数（跨启动累计） */
export interface MaigoBackfillCompleted {
  sessions: number;
  commitments: number;
  archive_sessions: number;
  knowledge_sessions: number;
  knowledge_interactions: number;
  social_facts: number;
  world_keys: number;
  updated_at_ms: number;
}

/** 历史回填运行态与断点计数（available=false = 回填器未装配） */
export interface MaigoBackfillStatus {
  available: boolean;
  running: boolean;
  layer: string;
  layer_detail: string;
  totals: MaigoBackfillTotals;
  sent_total: number;
  started_at_ms: number | null;
  finished_at_ms: number | null;
  last_error: string;
  completed: MaigoBackfillCompleted;
}

/** 一条待补推的签入欠账 */
export interface MaigoPendingCheckinItem {
  checkout_id: string;
  live_session_id: number;
  title: string;
  failed_at_ms: number;
  error_text: string;
  overview_head: string;
  archive_line_count: number;
  record_count: number;
  promise_count: number;
  interaction_count: number;
  social_fact_count: number;
  discarded: boolean;
}

/** MaiGO 侧一个接入分支的在线态 */
export interface MaigoBranchItem {
  branch_id: string;
  mode: string;
  status: string;
  detail: Record<string, unknown>;
  last_seen_ms: number;
}

/** MaiGO 侧最近签出场次的镜像行 */
export interface MaigoRemoteSessionItem {
  branch_id: string;
  external_session_id: string;
  title: string;
  active: boolean;
  started_at_ms: number;
  last_heartbeat_ms: number;
  ended_at_ms: number | null;
}

/** MaiGO 服务端在线态查询结果（ok=false = 离线/超时/被拒收） */
export interface MaigoRemoteOverview {
  ok: boolean;
  error: string;
  branches: MaigoBranchItem[];
  recent_sessions: MaigoRemoteSessionItem[];
}

// ---- 同步内容页签（出账 = 按回填断点枚举；签入/接收 = 旁路留档） ----

/** 同步内容类响应的公共降级位（available=false = 读取服务未装配） */
export interface MaigoContentPageBase {
  available: boolean;
}

/** 一条已回填给 MaiGO 的 L1 主线事件（按断点键回查本地原行） */
export interface MaigoPushedL1Item {
  idempotency_key: string;
  source: string;
  kind: string;
  occurred_at_ms: number;
  summary: string;
  verbatim: string;
  save_id: string | null;
  live_session_id: number | null;
  highlight: boolean;
  promise_action: string | null;
  missing: boolean;
}

export interface MaigoPushedL1Response extends MaigoContentPageBase {
  items: MaigoPushedL1Item[];
  total: number;
}

/** 一场已回填进 L0 原件书库的直播场次 */
export interface MaigoL0SessionItem {
  id: number;
  title: string;
  platform: string;
  started_at_ms: number;
  ended_at_ms: number | null;
  /** 该场 L0 原件明细条数（档案行/游戏事件/分段实录/台词四表合计） */
  record_count: number;
}

export interface MaigoL0SessionsResponse extends MaigoContentPageBase {
  items: MaigoL0SessionItem[];
  total: number;
}

/** 一条 L0 原件记录（与推送字段一致；台词已按推送同规则遮名） */
export interface MaigoL0RecordItem {
  idempotency_key: string;
  record_type: string;
  actor_role: string;
  occurred_at_ms: number;
  save_id: string | null;
  title: string;
  content: string;
  verbatim: string;
  metadata: Record<string, unknown>;
  missing: boolean;
}

export interface MaigoL0RecordsResponse extends MaigoContentPageBase {
  in_backfill: boolean;
  session: MaigoL0SessionItem | null;
  records: MaigoL0RecordItem[];
  total: number;
}

/** 一条已回填的玩家互动（L2 图谱关系） */
export interface MaigoL2InteractionItem {
  interaction_id: number;
  live_session_id: number;
  player_name: string;
  game: string;
  kind: string;
  fact_text: string;
  occurred_at_ms: number;
  save_id: string | null;
  missing: boolean;
}

/** 一条已回填的现行社交事实 */
export interface MaigoL2SocialFactItem {
  fact_id: number;
  game: string;
  save_id: string | null;
  save_name: string;
  kind: string;
  text: string;
  quote: string;
  status: string;
  occurred_at_ms: number;
  missing: boolean;
}

/** 一条已回填的世界笔记或同伴名册记录 */
export interface MaigoWorldRecordItem {
  idempotency_key: string;
  record_type: string;
  occurred_at_ms: number;
  title: string;
  content: string;
  save_id: string | null;
  metadata: Record<string, unknown>;
  missing: boolean;
}

export interface MaigoL2Response extends MaigoContentPageBase {
  interactions: MaigoL2InteractionItem[];
  interactions_total: number;
  social_facts: MaigoL2SocialFactItem[];
  social_facts_total: number;
  world: MaigoWorldRecordItem[];
  world_total: number;
}

/** 一场签入成功的留档摘要（留档只覆盖留档上线之后的场次） */
export interface MaigoCheckinSummaryItem {
  live_session_id: number;
  title: string;
  checkout_id: string;
  sent_at_ms: number;
  discarded: boolean;
  archive_line_count: number;
  record_count: number;
  promise_count: number;
  interaction_count: number;
  social_fact_count: number;
}

export interface MaigoCheckinsResponse extends MaigoContentPageBase {
  items: MaigoCheckinSummaryItem[];
  total: number;
}

/** 单场签入留档详情（payload 为当次实际提交给 MaiGO 的请求体） */
export interface MaigoCheckinDetailResponse extends MaigoContentPageBase {
  found: boolean;
  live_session_id: number;
  title: string;
  checkout_id: string;
  sent_at_ms: number;
  discarded: boolean;
  payload: Record<string, unknown>;
}

/** 留言板留言附带的素材（链接或图片；链接地址不参与展示，只取标题） */
export interface MaigoReceivedMaterialItem {
  kind: string;
  url: string;
  title: string;
  material_id: number | null;
  mime_type: string;
}

/** 一条直播期从 MaiGO 收到的内容留档（字段随 kind 不同；已知键之外原样透出） */
export interface MaigoReceivedItem {
  kind: string;
  live_session_id: number;
  received_at_ms: number;
  /** kind=board_message（留言板留言）专属字段；其余留档类型不带 */
  message_id?: number;
  summary?: string;
  reaction?: string;
  materials?: MaigoReceivedMaterialItem[];
  source_branch?: string;
  received_via?: string;
  [key: string]: unknown;
}

export interface MaigoReceivedResponse extends MaigoContentPageBase {
  items: MaigoReceivedItem[];
  total: number;
}

// ---- 同步内容的统一条目模型（五种数据源归一）----

/**
 * 内容流的统一条目：五种数据源（L1 主线 / L0 原件 / L2 图谱 / 签入留档 /
 * 接收留档）都归一成这一种行，由同一个列表模块渲染。
 */
export interface SyncEntry {
  /** 稳定键（同一数据源内唯一） */
  key: string;
  /** 条目类别（决定徽标文案与配色） */
  kind: SyncEntryKind;
  /** 标题行文本 */
  title: string;
  /** 正文或原文引用（可空） */
  body?: string;
  /** 次要说明（时间、场次、玩家等） */
  meta?: string;
  /** 发生时刻（Unix 毫秒；0 表示无时刻） */
  occurredAtMs: number;
  /**
   * 该时刻是否是"事情发生的时刻"。
   *
   * 社交事实这类内容记录的是"何时被整理进库"，同一批入库的内容时刻完全
   * 相同——显示出来是误导（看得出批量入库而非事件时间），不显示更诚实。
   */
  occurredAtMeaningful?: boolean;
  /** 归属场次（0 表示存档级内容，无场次归属） */
  liveSessionId: number;
  /** 所属存档名 */
  saveName?: string;
  /** 本地原行已不可查（内容以占位说明展示） */
  missing?: boolean;
}

/** 条目类别（徽标文案与配色的唯一依据） */
export type SyncEntryKind =
  | 'milestone'
  | 'promise'
  | 'archive_line'
  | 'speech'
  | 'game_event'
  | 'timeline'
  | 'interaction'
  | 'social_fact'
  | 'work_doc'
  | 'creature'
  | 'checkin'
  | 'received_brief'
  | 'received_signal'
  | 'received_topic'
  | 'received_board';

/** 左列的内容源：场次（按时间）或存档级内容桶 */
export interface SyncContentSource {
  /** 源标识（场次用 `session:<id>`，其余用桶名） */
  key: string;
  /** 显示名 */
  label: string;
  /** 副标题（时间或存档名） */
  hint?: string;
  /** 该源下的条目数 */
  count: number;
  /** 场次源的主键；存档级桶为 0 */
  liveSessionId: number;
  /** 源类别：场次 / 存档级 / 留档 */
  group: 'session' | 'bucket' | 'journal';
}
