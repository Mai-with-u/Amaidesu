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

/** 本轮回填的待送总量（进度分母） */
export interface MaigoBackfillTotals {
  l1_entries: number;
  l0_sessions: number;
  world_records: number;
  kg_relations: number;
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
