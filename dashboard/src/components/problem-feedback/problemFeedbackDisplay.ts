/**
 * 问题反馈页的展示逻辑（纯函数，供页面与单测复用）。
 *
 * 管三件事：类型标签的文案与颜色、证据按种类分块、未知种类的兜底判定。
 * 分块的顺序与标题是页面契约：环境在前（定位问题先看两边版本），画面在
 * 最后；不认识的种类集中进「其它证据」块，不丢。块内条目保持后端给的
 * 顺序（采集时已按发生先后排列，工具回执尤其不能倒——排查时按调用顺序读）。
 */
import type {
  EnvironmentEvidence,
  GoalPurposeEvidence,
  ProblemFeedbackCloseReason,
  ProblemFeedbackDelivery,
  ProblemFeedbackDeliveryChannel,
  ProblemFeedbackEvidence,
  ProblemFeedbackKind,
  ProblemFeedbackStatus,
  SelfStateEvidence,
  SnapshotEvidence,
  TaskInstructionEvidence,
  ToolReceiptEvidence,
  UnknownEvidence,
} from '@/types/problemFeedback';
import { formatDateTime } from '@/utils/format';

/** 前端认识的证据种类（与后端证据模型判别值一致；之外的一律兜底显示） */
const KNOWN_EVIDENCE_TYPES = [
  'tool_receipt',
  'task_instruction',
  'goal_purpose',
  'self_state',
  'environment',
  'snapshot',
] as const;

/** 问题类型 → 页面文案（与右上角通知标题用词一致） */
export const KIND_LABELS: Record<ProblemFeedbackKind, string> = {
  blocked: '想做但做不成',
  unexpected: '表现不对劲',
};

export function kindLabel(kind: ProblemFeedbackKind): string {
  return KIND_LABELS[kind] ?? kind;
}

/** 问题类型 → 标签颜色：做不成偏"卡住"（danger），不对劲偏"异常"（warning） */
export function kindTagType(kind: ProblemFeedbackKind): 'danger' | 'warning' {
  return kind === 'blocked' ? 'danger' : 'warning';
}

/** 解决状态 → 页面文案（open 未解决 / closed 已解决；closed 无原因时的默认标签） */
export const STATUS_LABELS: Record<ProblemFeedbackStatus, string> = {
  open: '未解决',
  closed: '已解决',
};

export function statusLabel(status: ProblemFeedbackStatus): string {
  return STATUS_LABELS[status] ?? status;
}

/** 关闭原因 → 页面文案（与后端三值枚举一致） */
export const CLOSE_REASON_LABELS: Record<ProblemFeedbackCloseReason, string> = {
  resolved: '已解决',
  duplicate: '与另一条重复',
  not_planned: '不打算修',
};

export function closeReasonLabel(reason: string): string {
  return CLOSE_REASON_LABELS[reason as ProblemFeedbackCloseReason] ?? reason;
}

/** 一条记录的行样式判定：已解决（closed）整行降透明度 */
export function isResolved(status: ProblemFeedbackStatus): boolean {
  return status === 'closed';
}

/** 证据种类的中文标题；不认识的种类进「其它证据」 */
export function evidenceSectionTitle(type: string): string {
  const titles: Record<string, string> = {
    environment: '运行环境',
    task_instruction: '当时的任务',
    goal_purpose: '近期目标',
    self_state: '她的位置',
    tool_receipt: '工具回执',
    snapshot: '画面',
  };
  return titles[type] ?? '其它证据';
}

/** 是否前端不认识的证据种类（详情区原样显示成 JSON） */
export function isUnknownEvidence(item: ProblemFeedbackEvidence): boolean {
  return !(KNOWN_EVIDENCE_TYPES as readonly string[]).includes(item.type);
}

/** 一个证据分块：种类判别 + 该种类的全部条目（模板按 type 分支渲染） */
export type EvidenceSection =
  | { type: 'environment'; title: string; items: EnvironmentEvidence[] }
  | { type: 'task_instruction'; title: string; items: TaskInstructionEvidence[] }
  | { type: 'goal_purpose'; title: string; items: GoalPurposeEvidence[] }
  | { type: 'self_state'; title: string; items: SelfStateEvidence[] }
  | { type: 'tool_receipt'; title: string; items: ToolReceiptEvidence[] }
  | { type: 'snapshot'; title: string; items: SnapshotEvidence[] }
  | { type: 'unknown'; title: string; items: UnknownEvidence[] };

/**
 * 证据列表 → 按种类分块。不认识的种类全部并进末尾的「其它证据」块，
 * 条目原样保留；空列表返回空数组（详情区不渲染任何块）。
 */
export function groupEvidence(evidence: ProblemFeedbackEvidence[]): EvidenceSection[] {
  const byType = new Map<string, ProblemFeedbackEvidence[]>();
  const unknownItems: ProblemFeedbackEvidence[] = [];
  for (const item of evidence) {
    if (isUnknownEvidence(item)) {
      unknownItems.push(item);
      continue;
    }
    const bucket = byType.get(item.type);
    if (bucket) bucket.push(item);
    else byType.set(item.type, [item]);
  }

  /** 取某一种类的全部条目；判别值与 T 一致由 SECTION_ORDER 的构造点保证 */
  function take<T extends ProblemFeedbackEvidence>(type: string): T[] {
    return (byType.get(type) ?? []) as T[];
  }

  const sections: EvidenceSection[] = [];
  const environment = take<EnvironmentEvidence>('environment');
  if (environment.length) {
    sections.push({
      type: 'environment',
      title: evidenceSectionTitle('environment'),
      items: environment,
    });
  }
  const tasks = take<TaskInstructionEvidence>('task_instruction');
  if (tasks.length) {
    sections.push({
      type: 'task_instruction',
      title: evidenceSectionTitle('task_instruction'),
      items: tasks,
    });
  }
  const goals = take<GoalPurposeEvidence>('goal_purpose');
  if (goals.length) {
    sections.push({
      type: 'goal_purpose',
      title: evidenceSectionTitle('goal_purpose'),
      items: goals,
    });
  }
  const selfStates = take<SelfStateEvidence>('self_state');
  if (selfStates.length) {
    sections.push({
      type: 'self_state',
      title: evidenceSectionTitle('self_state'),
      items: selfStates,
    });
  }
  const receipts = take<ToolReceiptEvidence>('tool_receipt');
  if (receipts.length) {
    sections.push({
      type: 'tool_receipt',
      title: evidenceSectionTitle('tool_receipt'),
      items: receipts,
    });
  }
  const snapshots = take<SnapshotEvidence>('snapshot');
  if (snapshots.length) {
    sections.push({ type: 'snapshot', title: evidenceSectionTitle('snapshot'), items: snapshots });
  }
  if (unknownItems.length) {
    sections.push({
      type: 'unknown',
      title: evidenceSectionTitle('unknown'),
      // 未知条目整个保留原样；按 UnknownEvidence 形状收口（type 之外的键随内容走）
      items: unknownItems as UnknownEvidence[],
    });
  }
  return sections;
}

/** 运行环境块的两个版本标识行（Amaidesu 侧 / 游戏 Mod 侧） */
export function environmentRows(item: EnvironmentEvidence): { label: string; value: string }[] {
  return [
    { label: 'Amaidesu', value: item.amaidesu || '（没读到）' },
    { label: '游戏 Mod（MaiCraft）', value: item.maicraft || '（游戏 Mod 没连上，没读到）' },
  ];
}

/** 当时的任务块的行：原话 + 任务号（自主领航时任务号显示成说明文字） */
export function taskInstructionLines(item: TaskInstructionEvidence): string[] {
  return [item.text, item.task_id ? `任务号：${item.task_id}` : '自主领航（没有委派任务号）'];
}

/** 近期目标块的一行：编号、目的、状态（状态没报时不带括号） */
export function goalPurposeLine(item: GoalPurposeEvidence): string {
  const status = item.status ? `（${item.status}）` : '';
  return `#${item.goal_id} ${item.purpose}${status}`;
}

/** 她的位置块的一行：坐标、维度、主手（空手或没报时显示说明文字） */
export function selfStateLine(item: SelfStateEvidence): string {
  const held = item.held_item ? `主手 ${item.held_item}` : '主手空手或没读到';
  return `坐标 (${item.x}, ${item.y}, ${item.z}) · 维度 ${item.dimension} · ${held}`;
}

/** 问题反馈推送渠道 → 页面文案（R8：渠道名写死这两个） */
export const DELIVERY_CHANNEL_LABELS: Record<ProblemFeedbackDeliveryChannel, string> = {
  maigo_group: '开发群',
  github_issue: 'GitHub issue',
};

export function deliveryChannelLabel(channel: ProblemFeedbackDeliveryChannel): string {
  return DELIVERY_CHANNEL_LABELS[channel] ?? channel;
}

/** 推送结果块一行的渲染形态（纯函数产出，页面照着渲染） */
export interface DeliveryRowView {
  /** 状态文案；成功链接态为空串（该态渲染链接不渲染文案） */
  text: string;
  /** 文案是否按错误色显示 */
  isError: boolean;
  /** 需要的操作按钮：无 / 重发（开发群）/ 起草 issue（GitHub） */
  action: 'none' | 'redeliver' | 'draft';
  /** 成功时 GitHub issue 的地址（新标签打开）；其余空串 */
  issueUrl: string;
  /** 时刻文案；没有结果行为空串 */
  timeText: string;
}

/** 开发群行的状态：没推过 / 最新一次推成 / 最新一次没推成（附录 B 状态表） */
export function maigoGroupDeliveryView(
  latest: ProblemFeedbackDelivery | undefined,
): DeliveryRowView {
  if (!latest) {
    return { text: '没推过', isError: false, action: 'redeliver', issueUrl: '', timeText: '' };
  }
  const timeText = formatDateTime(latest.created_at_ms);
  if (latest.success) {
    return {
      text: '已推送到开发群',
      isError: false,
      action: 'none',
      issueUrl: '',
      timeText,
    };
  }
  return {
    text: `没推成：${latest.error || '原因没记下'}`,
    isError: true,
    action: 'redeliver',
    issueUrl: '',
    timeText,
  };
}

/** GitHub issue 行的状态：还没起草 / 没创建成 / 已开出（附录 B 状态表） */
export function githubIssueDeliveryView(
  latest: ProblemFeedbackDelivery | undefined,
): DeliveryRowView {
  if (!latest) {
    return { text: '还没起草', isError: false, action: 'draft', issueUrl: '', timeText: '' };
  }
  if (latest.success) {
    return { text: '', isError: false, action: 'none', issueUrl: latest.issue_url, timeText: '' };
  }
  return {
    text: `没创建成功：${latest.error || '原因没记下'}`,
    isError: true,
    action: 'draft',
    issueUrl: '',
    timeText: '',
  };
}

/** 结果列表 → 每渠道最新一行（列表按发生先后排列时取每个渠道的最后一行） */
export function latestDeliveryByChannel(
  deliveries: ProblemFeedbackDelivery[],
): Partial<Record<ProblemFeedbackDeliveryChannel, ProblemFeedbackDelivery>> {
  const latest: Partial<Record<ProblemFeedbackDeliveryChannel, ProblemFeedbackDelivery>> = {};
  for (const item of deliveries) {
    latest[item.channel] = item;
  }
  return latest;
}
