/**
 * 记忆记录的展示逻辑（承诺状态、对谁、整理状态文案）
 *
 * 记忆页与场次复盘页共用：组件模板只消费这里的结果，筛选值到接口参数的换算
 * 也收在这里，行为由单元测试直接断言。
 */

import type {
  ArchiveLineItem,
  CandidateKind,
  CandidateStatus,
  CommitmentItem,
  CommitmentStatus,
  NearCommitment,
  SettleSessionItem,
  SideEffectStats,
  SnapshotChangeAction,
  UnregisteredKind,
} from '@/types';

/** 挂了游戏的条目共有的三个字段（承诺与档案行都有） */
export interface GameSaveFields {
  game: string | null;
  save_id: string;
  save_name: string;
}

/**
 * 游戏与存档标签：同一款游戏的不同存档是互不相干的世界，运营者纠错时要看得出是哪个存档里的事。
 * 有存档名写名字，没名字写编号前 8 位，没记存档（旧数据、当时没认出）只写游戏名；不挂游戏为 null。
 */
export function gameSaveLabel(item: GameSaveFields): string | null {
  if (!item.game) return null;
  if (item.save_name) return `${item.game}「${item.save_name}」`;
  if (item.save_id) return `${item.game}「编号 ${item.save_id.slice(0, 8)}」`;
  return item.game;
}

/** 承诺筛选值：all = 全部（与后端 status 参数的空值语义一致） */
export type CommitmentStatusFilter = CommitmentStatus | 'all';

/** 承诺状态 → 页面标签 */
export const COMMITMENT_STATUS_LABELS: Record<CommitmentStatus, string> = {
  open: '未了结',
  closed: '已了结',
  void: '误记',
};

/** 承诺状态 → 标签颜色（未了结待办用醒目色，误记弱化） */
export function commitmentStatusLabel(status: CommitmentStatus): string {
  return COMMITMENT_STATUS_LABELS[status] ?? status;
}

export function commitmentStatusTagType(status: CommitmentStatus): 'warning' | 'success' | 'info' {
  if (status === 'closed') return 'success';
  if (status === 'void') return 'info';
  return 'warning';
}

/**
 * 对谁：有具体观众才显示（昵称，读不到昵称用内部 ID 兜底）；对全场是默认态，
 * 不标——逐行重复的相同标注会稀释状态标签的辨识度。
 */
export function commitmentTargetLabel(
  item: Pick<CommitmentItem, 'viewer_id' | 'viewer_name'>,
): string | null {
  if (item.viewer_id === null) return null;
  return item.viewer_name || `观众 #${item.viewer_id}`;
}

/** 筛选值 → listCommitments 的 status 参数（全部不发该参数） */
export function commitmentStatusQuery(
  filter: CommitmentStatusFilter,
): CommitmentStatus | undefined {
  return filter === 'all' ? undefined : filter;
}

/** 了结原话长度上限（与后端 CommitmentCloseRequest.close_quote 的 max_length 一致） */
export const CLOSE_QUOTE_MAX_LENGTH = 200;

/** 了结原话校验：通过返回 null，超长返回提示文案（ElMessageBox 的 inputValidator 直接消费） */
export function validateCloseQuote(value: string): string | null {
  return value.length <= CLOSE_QUOTE_MAX_LENGTH ? null : `最多 ${CLOSE_QUOTE_MAX_LENGTH} 字`;
}

/** 承诺原话的三种状态：有原话 / 手工登记本就没有 / 原句已从本场台词里删掉 */
export type CommitmentQuoteState = 'quoted' | 'manual' | 'deleted';

/**
 * 承诺原话状态：手工登记的承诺没有来源场次（created_session_id 为空），本就没有原话；
 * 场次整理登记的承诺原话为空，只可能是引用它的那句台词被删了——承诺保留，
 * 页面显示"原句已删除"。
 */
export function commitmentQuoteState(
  item: Pick<CommitmentItem, 'quote' | 'created_session_id'>,
): CommitmentQuoteState {
  if (item.quote) return 'quoted';
  return item.created_session_id === null ? 'manual' : 'deleted';
}

/** 未登记条目类型 → 页面标签 */
export function unregisteredKindLabel(kind: UnregisteredKind): string {
  if (kind === 'candidate') return '观众候选';
  if (kind === 'social_fact') return '社交事实';
  if (kind === 'interaction') return '玩家互动';
  return kind === 'commitment' ? '承诺' : '档案';
}

/** 观众候选类型 → 页面标签 */
export function candidateKindLabel(kind: CandidateKind): string {
  if (kind === 'claimed_missing') return '她说欠着的';
  if (kind === 'viewer_self') return '老观众近况';
  return '观众定下的';
}

/** 观众候选批准前的确认提示文案 */
export function candidateApproveWarning(
  kind: CandidateKind,
  title: string,
  viewerName?: string | null,
): string {
  if (kind === 'claimed_missing') {
    return `批准后登记成一条未了结承诺「${title}」，之后每场都会提醒她兑现。先确认她不是顺着观众的话编的。`;
  }
  if (kind === 'viewer_self') {
    const who = viewerName || '这位老观众';
    return `批准后「${title}」只记在 ${who} 的老观众线索上：仅在 ta 直播间发言时提示，不进开播记忆摘要；删除这位观众或 ta 发“忘了我”时会一起删掉。`;
  }
  return `批准后「${title}」进记忆，下一场开播会记得。这条记忆挂在那位观众的弹幕上：删除这位观众或 ta 发“忘了我”时会一起删掉。`;
}

/** 观众候选状态 → 页面标签 */
export function candidateStatusLabel(status: CandidateStatus): string {
  const labels: Record<CandidateStatus, string> = {
    pending: '待审',
    approved: '已批准',
    rejected: '已驳回',
  };
  return labels[status] ?? status;
}

/** "她说欠着的"旁边那一行：记录里最接近的几条（约#N「标题」已了结）；一条不沾时提醒可能是她编的 */
export function nearestCommitmentsText(nearest: NearCommitment[] | undefined): string {
  if (!nearest || nearest.length === 0)
    return '记录里没有沾边的承诺：可能是漏登记，也可能是她顺着观众的话编的';
  const items = nearest.map(
    item => `约#${item.id}「${item.what}」${item.status === 'closed' ? '（已了结）' : ''}`,
  );
  return `记录里最接近的：${items.join('、')}`;
}

/** 整理报告里观众候选的一句话：列了几条（按类型）、因个人信息丢了几条；都没有返回 null */
export function candidateReportText(
  listed: Partial<Record<CandidateKind | 'player_self', number>> | undefined,
  personalDropped: number | undefined,
): string | null {
  const parts: string[] = [];
  const defined = listed?.viewer_defined ?? 0;
  const viewerSelf = listed?.viewer_self ?? 0;
  const claimed = listed?.claimed_missing ?? 0;
  const players = listed?.player_self ?? 0;
  if (defined) parts.push(`观众定下的 ${defined} 条`);
  if (viewerSelf) parts.push(`老观众近况 ${viewerSelf} 条`);
  if (claimed) parts.push(`她说欠着的 ${claimed} 条`);
  if (players) parts.push(`玩家自述 ${players} 条`);
  const head = parts.length ? `列进待审区：${parts.join('、')}` : '';
  const tail = personalDropped ? `含个人信息丢掉 ${personalDropped} 条` : '';
  return [head, tail].filter(Boolean).join('；') || null;
}

/** 唠叨指标的建议阈值：只在文案里标"偏多"，不拦人；前几场测试直播的实测出来后再定 */
const NAGGING_LIMITS = { maxPerItem: 3, unpromptedPerHour: 4, cardsPerPlayer: 2 } as const;

/** 整理报告里的唠叨指标一句话：同一件旧事提了几次、没人问时主动提几次、推的线索用上几条；都没有返回 null */
export function sideEffectText(stats: SideEffectStats | null | undefined): string | null {
  if (!stats) return null;
  const over = (flag: boolean) => (flag ? '（偏多）' : '');
  const parts: string[] = [];
  if (stats.mentions) {
    parts.push(
      `点名旧事 ${stats.mentions} 次、${stats.items} 条，同一条最多 ${stats.max_per_item} 次` +
        over(stats.max_per_item > NAGGING_LIMITS.maxPerItem),
    );
    parts.push(
      `没人问时主动提 ${stats.unprompted} 次（每小时 ${stats.unprompted_per_hour} 次）` +
        over(stats.unprompted_per_hour > NAGGING_LIMITS.unpromptedPerHour),
    );
    // 围着一件事绕：任意半小时里同一条提了三次，出现就算偏多
    if (stats.circling_items) parts.push(`半小时内提了三次的 ${stats.circling_items} 条（偏多）`);
  }
  const cards = Object.values(stats.cards ?? {});
  if (cards.length) {
    const pushed = cards.reduce((sum, item) => sum + item.pushed, 0);
    const used = cards.reduce((sum, item) => sum + item.used, 0);
    const self = stats.self_triggered_cards
      ? `，只由她自己的话触发 ${stats.self_triggered_cards} 张`
      : '';
    parts.push(`记忆线索推了 ${pushed} 张、用上 ${used} 张${self}`);
  }
  if (stats.max_cards_per_player > NAGGING_LIMITS.cardsPerPlayer) {
    parts.push(`同一位玩家被推线索 ${stats.max_cards_per_player} 条（偏多）`);
  }
  return parts.join('；') || null;
}

/** 档案快照改动 → 页面标签 */
export function snapshotChangeLabel(action: SnapshotChangeAction): string {
  const labels: Record<SnapshotChangeAction, string> = {
    drop: '去掉',
    replace: '替换',
    evicted: '挤出',
    refused: '没采纳',
  };
  return labels[action];
}

/** 记忆摘要至多列 12 行档案：锁住但没放回的行满了会按规则被挤出记忆摘要（仍在档案里，回忆查得到） */
export const SNAPSHOT_BRIEF_LINES = 12;

/** 档案行标题上限（与后端审核仓储一致，和整理写的行同一上限） */
export const ARCHIVE_TITLE_MAX_LENGTH = 30;

/** 新增档案行的原话上限（与后端审核仓储一致） */
export const ARCHIVE_QUOTE_MAX_LENGTH = 80;

/** 档案行标题校验：通过返回 null，否则返回提示文案（ElMessageBox 的 inputValidator 直接消费） */
export function validateArchiveTitle(value: string): string | null {
  const title = value.trim();
  if (!title) return '标题不能为空';
  return title.length <= ARCHIVE_TITLE_MAX_LENGTH ? null : `最多 ${ARCHIVE_TITLE_MAX_LENGTH} 字`;
}

/**
 * 原话是不是那句台词的逐字片段：原文与连续空白压成一个空格后的写法都认（和后端、整理同一口径）。
 */
export function quoteFitsSpeech(quote: string, content: string): boolean {
  const text = quote.trim();
  if (!text) return false;
  return content.includes(text) || content.split(/\s+/).join(' ').includes(text);
}

/** 档案行的标签：在不在最新快照里、稳定的事、人放回的、人改过的 */
export function archiveLineTags(
  line: Pick<ArchiveLineItem, 'in_snapshot' | 'lasting' | 'pinned' | 'human_locked'>,
): { label: string; type: 'success' | 'info' | 'warning' | 'primary' }[] {
  const tags: { label: string; type: 'success' | 'info' | 'warning' | 'primary' }[] = [];
  tags.push(
    line.in_snapshot
      ? { label: '下一场记得', type: 'success' }
      : { label: '不在快照里', type: 'info' },
  );
  if (line.in_snapshot && line.lasting) tags.push({ label: '稳定的事', type: 'primary' });
  if (line.pinned) tags.push({ label: '人放回的', type: 'warning' });
  if (line.human_locked) tags.push({ label: '人改过', type: 'warning' });
  return tags;
}

/** 放回是不是满了：满了不能再放回或新增，要先取消一条 */
export function isPinFull(pinnedCount: number, pinnedMax: number): boolean {
  return pinnedCount >= pinnedMax;
}

/** 放回满了时的提示；没满返回 null（升级前已经超过上限的快照照实报行数） */
export function pinnedFullHint(pinnedCount: number, pinnedMax: number): string | null {
  if (!isPinFull(pinnedCount, pinnedMax)) return null;
  return `最新快照里放回的行已有 ${pinnedCount} 行（至多 ${pinnedMax} 行）：要再放回或新增一行，先在“下一场记得”的行里取消一条放回。`;
}

/** 审核状态标签：待审 / 已审 */
export function reviewStateLabel(reviewedAtMs: number | null): string {
  return reviewedAtMs === null ? '待审' : '已审';
}

/** 整理状态标签：已整理 / 待整理 */
export function settleStateLabel(settledAtMs: number | null): string {
  return settledAtMs === null ? '待整理' : '已整理';
}

/** 自动重试进度："重试 1/3"；上限未知时只报次数 */
export function settleAttemptsText(attempts: number, maxAttempts: number): string {
  return maxAttempts > 0 ? `重试 ${attempts}/${maxAttempts}` : `重试 ${attempts}`;
}

/** 自动重试是否用满（用满后调度不再挑这一场，需要人工点"重新整理"） */
export function settleAttemptsExhausted(attempts: number, maxAttempts: number): boolean {
  return maxAttempts > 0 && attempts >= maxAttempts;
}

/**
 * 这一场之后是否已经有整理好的正式场。
 *
 * 有的话，重新整理这一场只重算它自己的档案快照：它原来的档案行会从之后几场的快照里撤掉，
 * 新写的不会进去（之后几场不重放）。确认框据此提醒运营者，要把结果带到记忆摘要里，得按时间顺序
 * 把之后几场也依次重新整理。
 */
export function hasLaterSettledSession(
  row: Pick<SettleSessionItem, 'live_session_id' | 'started_at_ms'>,
  items: readonly Pick<SettleSessionItem, 'live_session_id' | 'started_at_ms' | 'settled_at_ms'>[],
): boolean {
  return items.some(
    item =>
      item.live_session_id !== row.live_session_id &&
      item.settled_at_ms !== null &&
      item.started_at_ms > row.started_at_ms,
  );
}
