/**
 * 场次管理页的接口类型：场次状态、单场记录（事实计数与整理报告）、批量处置结果。
 *
 * 场次状态由后端单点判定（`GET /live-sessions` 的 `state` 字段），前端只显示、
 * 不推导——前端自己从整理三列推导状态的旧口径已删，避免两处判定漂移。
 */
import type { LiveSessionItem } from './liveSessions';
import type { SettleReport } from './memory';

/**
 * 场次状态（后端单点判定）：
 * - active：进行中（当前活动场次）
 * - residual：异常退出留下的未结算残留场次
 * - rehearsal：彩排场，不整理
 * - settling：已结束的正式场，下播整理排队 / 执行中（含自动重试等待）
 * - retries_exhausted：自动整理重试用尽，停在未整理，需要人工介入
 * - settled：整理完成、还没标已审
 * - migration_marked：升级前的历史场次，整理完成时刻是落库时打的标记，从未真正整理
 * - reviewed：整理完成后已标已审
 */
export type SessionState =
  | 'active'
  | 'residual'
  | 'rehearsal'
  | 'settling'
  | 'retries_exhausted'
  | 'settled'
  | 'migration_marked'
  | 'reviewed';

/** 清单的状态筛选取值：八个状态之一，或一次选中所有需要处理的两档（重试用尽、残留未结算） */
export type SessionStateFilter = SessionState | 'needs_attention';

/** 单场的事实计数（GET /live-sessions/{id}/record 的 counts） */
export interface SessionCounts {
  /** 弹幕条数（live_chat 行数） */
  danmaku: number;
  /** 台词条数 */
  speech: number;
  /** 礼物条数（明细行数；金额合计在 gift_total_cny） */
  gift: number;
  /** SC（醒目留言）条数 */
  super_chat: number;
  /** 礼物金额合计（人民币元）；没有礼物流水时为 null */
  gift_total_cny: number | null;
  /** 场次档案行数 */
  archive_lines: number;
  /** 承诺条数 */
  commitments: number;
  /** 切片段数 */
  clip_segments: number;
  /** 其中已切出的段数 */
  clip_done: number;
  /** 模型调用次数 */
  llm_calls: number;
  /** 模型花费（人民币元） */
  llm_cost: number;
  /** 失败的模型请求笔数 */
  llm_failed: number;
}

/** 单场记录响应（GET /live-sessions/{id}/record）：场次行 + 计数 + 整理报告 */
export interface SessionRecordResponse {
  item: LiveSessionItem;
  /** 自动整理重试上限（状态标签的"最多 M 次"取这里） */
  max_settle_attempts: number;
  counts: SessionCounts;
  /** 这场的整理报告；没有整理产物或未整理为 null */
  settle_report: SettleReport | null;
}

/** 批量处置的单场结果 */
export interface SessionBatchOutcome {
  live_session_id: number;
  /** changed=已改 / unchanged=本来就是目标值 / failed=改不了（原因在 detail） */
  outcome: 'changed' | 'unchanged' | 'failed';
  /** failed 时的原因句 */
  detail: string;
}

/** 批量处置响应（批量改类型 / 批量删除共用形状） */
export interface SessionBatchResponse {
  results: SessionBatchOutcome[];
}

/** 重新生成概览的响应（POST /live-sessions/{id}/overview）：覆盖后的概览与标题 */
export interface SessionOverviewRegenerateResponse {
  overview: string;
  /** 生成后的标题；标题生成失败时保留原值 */
  title: string | null;
}
