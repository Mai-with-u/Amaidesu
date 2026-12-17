/** 流程单接口类型：运行时快照、控制、流程单库与单场执行事实。 */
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
