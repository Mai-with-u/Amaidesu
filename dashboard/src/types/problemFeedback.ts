/**
 * 问题反馈的类型定义（与后端 src/modules/dashboard/schemas/problem_feedback.py
 * 的三个响应模型逐字段对应）。
 *
 * 证据条目按 `type` 判别；现有六种种类各自定型，后端以后新增的种类前端
 * 不认识，收进 UnknownEvidence 兜底（原样展示成 JSON，不丢不报错）。
 */

/** 问题类型：想做但做不成 / 表现和预期对不上（与工具参数枚举一致） */
export type ProblemFeedbackKind = 'blocked' | 'unexpected';

/** 解决状态：open 未解决 / closed 已解决（与后端两值枚举一致，永不扩值） */
export type ProblemFeedbackStatus = 'open' | 'closed';

/** 关闭原因：已解决 / 与另一条重复 / 不打算修（人在页面标记时三选一） */
export type ProblemFeedbackCloseReason = 'resolved' | 'duplicate' | 'not_planned';

/** 列表的一行摘要（ProblemFeedbackSummary） */
export interface ProblemFeedbackSummary {
  id: number;
  /** 记录所属场次；不在开播中记的记录为 null */
  live_session_id: number | null;
  game: string;
  source: string;
  kind: ProblemFeedbackKind;
  intent: string;
  observed: string;
  save_id: string;
  save_name: string;
  has_snapshot: boolean;
  created_at_ms: number;
  /** 解决状态 */
  status: ProblemFeedbackStatus;
  /** 标记解决的时刻（Unix 毫秒）；未解决为 null */
  closed_at_ms: number | null;
  /** 关闭原因；未解决为空串 */
  close_reason: string;
}

/** 列表响应（新的在前；带当前筛选的总数与分页口径） */
export interface ProblemFeedbackListResponse {
  items: ProblemFeedbackSummary[];
  total: number;
  limit: number;
  offset: number;
}

/** 一次工具调用的回执：arguments 与 result 都是原样保留的 JSON 文本字符串（不截断） */
export interface ToolReceiptEvidence {
  type: 'tool_receipt';
  tool: string;
  arguments: string;
  result: string;
  at_ms: number;
}

/** 当前任务的原话；自主领航（没有委派任务号）时 task_id 为 null */
export interface TaskInstructionEvidence {
  type: 'task_instruction';
  text: string;
  task_id: string | null;
}

/** 一条目标的目的说明（取自最近一条带目标列表的 maicraft_goal 回执） */
export interface GoalPurposeEvidence {
  type: 'goal_purpose';
  goal_id: number;
  purpose: string;
  status: string;
  at_ms: number;
}

/** 记录那一刻的自身状态（位置与手上拿的） */
export interface SelfStateEvidence {
  type: 'self_state';
  x: number;
  y: number;
  z: number;
  dimension: string;
  held_item: string | null;
  at_ms: number;
}

/** 记录那一刻两边的代码版本标识（Amaidesu 侧 + 游戏 Mod 侧） */
export interface EnvironmentEvidence {
  type: 'environment';
  amaidesu: string;
  maicraft: string;
  at_ms: number;
}

/** 画面截图证据；图片经 snapshot 接口取，path 是服务端本地路径（页面不显示） */
export interface SnapshotEvidence {
  type: 'snapshot';
  path: string;
  width: number;
  height: number;
  at_ms: number;
}

/** 前端不认识的证据种类：原样保留整个条目，展示成 JSON 代码块 */
export interface UnknownEvidence {
  type: string;
  [key: string]: unknown;
}

export type ProblemFeedbackEvidence =
  | ToolReceiptEvidence
  | TaskInstructionEvidence
  | GoalPurposeEvidence
  | SelfStateEvidence
  | EnvironmentEvidence
  | SnapshotEvidence
  | UnknownEvidence;

/** 单条详情：摘要全部字段加完整证据列表 */
export interface ProblemFeedbackDetailResponse extends ProblemFeedbackSummary {
  evidence: ProblemFeedbackEvidence[];
}

/**
 * 问题反馈推送（把一条问题反馈发到开发群 / 开成 GitHub issue）的类型。
 * 一次推送记一行结果；渠道标识与后端结果表、事件载荷一致。
 */
export type ProblemFeedbackDeliveryChannel = 'maigo_group' | 'github_issue';

/** 一次推送的结果行（与事件 problemFeedbackDeliveryFinished 的载荷同源） */
export interface ProblemFeedbackDelivery {
  channel: ProblemFeedbackDeliveryChannel;
  /** 推成与否 */
  success: boolean;
  /** 没推成的原因；推成为空串 */
  error: string;
  /** GitHub 渠道推成时开出的 issue 地址；其余为空串 */
  issue_url: string;
  /** 这次推送的时刻（Unix 毫秒） */
  created_at_ms: number;
}

/** 某条记录的推送结果列表（GET /{id}/deliveries；按发生先后排列） */
export interface ProblemFeedbackDeliveryListResponse {
  items: ProblemFeedbackDelivery[];
}

/** 每渠道最新一次结果：记录编号 → 渠道名 → 结果行（没推过的渠道缺省） */
export type ProblemFeedbackDeliveryLatestMap = Record<
  number,
  Partial<Record<ProblemFeedbackDeliveryChannel, ProblemFeedbackDelivery>>
>;
