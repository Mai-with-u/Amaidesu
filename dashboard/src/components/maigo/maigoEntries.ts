/**
 * 同步内容的数据源适配器：把五种来源的原始行归一成统一的 ``SyncEntry``。
 *
 * 内容流列表模块只认 ``SyncEntry``；各来源的字段名、类型判定、缺行占位都在
 * 这里处理。归一放一处，五种来源的差异就集中在一处而不是散在五个面板里。
 */
import type {
  MaigoCheckinSummaryItem,
  MaigoL0RecordItem,
  MaigoL0SessionItem,
  MaigoL2InteractionItem,
  MaigoL2SocialFactItem,
  MaigoPushedL1Item,
  MaigoReceivedItem,
  MaigoWorldRecordItem,
  SyncEntry,
  SyncEntryKind,
} from '@/types/maigoSync';

/** 条目类别 → 徽标文案 */
export const SYNC_ENTRY_LABELS: Record<SyncEntryKind, string> = {
  milestone: '里程碑',
  promise: '承诺',
  archive_line: '档案行',
  speech: '主播原话',
  game_event: '游戏事件',
  timeline: '分段实录',
  interaction: '玩家互动',
  social_fact: '社交事实',
  work_doc: '世界笔记',
  creature: '同伴名册',
  checkin: '签入',
  received_brief: '开播简报',
  received_signal: '跨端便条',
  received_topic: '话头选用',
  received_board: '留言板留言',
};

/** 承诺状态 → 中文 */
const PROMISE_ACTIONS: Record<string, string> = {
  open: '进行中',
  closed: '已了结',
  void: '已作废',
};

/** 原件记录类型 → 条目类别 */
const RECORD_KINDS: Record<string, SyncEntryKind> = {
  archive_line: 'archive_line',
  game_event: 'game_event',
  timeline_chunk: 'timeline',
  speech: 'speech',
};

/**
 * 游戏事件名 → 中文说法。
 *
 * 推给 MaiGO 的事件标题是原始事件名（``minecraft:task_succeeded``），观众
 * 与运营看不懂；正文已是中文说明，标题补一个中文说法便于扫读。
 */
const GAME_EVENT_NAMES: Record<string, string> = {
  attention_required: '需要注意',
  task_succeeded: '任务完成',
  task_failed: '任务失败',
  milestone: '里程碑',
  chat: '公屏消息',
  body: '身体状态',
  safety: '安全事件',
  move: '移动',
  heartbeat: '心跳',
  death: '死亡',
  respawn: '重生',
  inventory: '物品变动',
  craft: '合成',
  break_block: '挖掘',
  place_block: '放置',
};

/**
 * 去掉档案行标题里的游戏名前缀。
 *
 * 档案行标题形如"Minecraft：岸边十二竿钓上八鳕六鲑"，同页的主播原话不带
 * 此类前缀；一律保留反而让人以为说的是不同类型的事。
 */
function stripGamePrefix(title: string): string {
  return title.replace(/^[A-Za-z]+\s*[：:]\s*/, '');
}

/** 游戏事件标题 → 中文说法（认不出时回退原始名） */
function gameEventTitle(raw: string): string {
  const name = raw.includes(':') ? raw.slice(raw.indexOf(':') + 1) : raw;
  return GAME_EVENT_NAMES[name] ?? raw;
}

function text(value: unknown): string {
  return typeof value === 'string' ? value.trim() : '';
}

/** 承诺条目（状态是它的主信息，单独一类不与里程碑混排） */
function promiseEntry(item: MaigoPushedL1Item): SyncEntry {
  const action = text(item.promise_action) || 'open';
  return {
    key: item.idempotency_key,
    kind: 'promise',
    title: item.summary,
    body: item.verbatim,
    meta: PROMISE_ACTIONS[action] ?? action,
    occurredAtMs: item.occurred_at_ms,
    liveSessionId: item.live_session_id ?? 0,
    missing: item.missing,
  };
}

/** 里程碑条目 */
function milestoneEntry(item: MaigoPushedL1Item): SyncEntry {
  return {
    key: item.idempotency_key,
    kind: 'milestone',
    title: stripGamePrefix(item.summary),
    body: item.verbatim,
    meta: item.highlight ? '高亮' : '',
    occurredAtMs: item.occurred_at_ms,
    liveSessionId: item.live_session_id ?? 0,
    missing: item.missing,
  };
}

/** L1 主线事件（承诺与里程碑按类型分流） */
export function toL1Entries(items: MaigoPushedL1Item[]): SyncEntry[] {
  return items.map(item =>
    item.kind === 'promise_update' ? promiseEntry(item) : milestoneEntry(item),
  );
}

/** L0 原件记录（档案行/游戏事件/分段实录/主播原话） */
export function toL0Entries(items: MaigoL0RecordItem[]): SyncEntry[] {
  return items.map(item => {
    const kind = RECORD_KINDS[item.record_type] ?? 'archive_line';
    const label = SYNC_ENTRY_LABELS[kind];
    const rawTitle = item.title || '';
    let title = kind === 'game_event' ? gameEventTitle(rawTitle) : stripGamePrefix(rawTitle);
    // 标题与徽标同名（如台词的标题就是"主播原话"）时不重复显示，正文直接当主行
    if (title === label) title = '';
    const body = item.content || title;
    return {
      key: item.idempotency_key,
      kind,
      title: title || body,
      body: title ? body : '',
      occurredAtMs: item.occurred_at_ms,
      liveSessionId: 0,
      saveName: text(item.save_id) || undefined,
      missing: item.missing,
    };
  });
}

/** L2 玩家互动 */
export function toInteractionEntries(items: MaigoL2InteractionItem[]): SyncEntry[] {
  return items.map(item => ({
    key: `interaction-${item.interaction_id}`,
    kind: 'interaction',
    title: item.fact_text,
    meta: item.player_name,
    occurredAtMs: item.occurred_at_ms,
    liveSessionId: item.live_session_id,
    saveName: text(item.save_id) || undefined,
    missing: item.missing,
  }));
}

/** L2 社交事实 */
export function toSocialFactEntries(items: MaigoL2SocialFactItem[]): SyncEntry[] {
  return items.map(item => ({
    key: `fact-${item.fact_id}`,
    kind: 'social_fact',
    title: item.text,
    body: item.quote,
    meta: item.kind,
    occurredAtMs: item.occurred_at_ms,
    // 社交事实的时刻是入库时刻（同一批整理入库则完全相同），显示出来是误导
    occurredAtMeaningful: false,
    liveSessionId: 0,
    saveName: item.save_name || undefined,
    missing: item.missing,
  }));
}

/** L2 世界笔记与同伴名册 */
export function toWorldEntries(items: MaigoWorldRecordItem[]): SyncEntry[] {
  return items.map(item => ({
    key: item.idempotency_key,
    kind: item.record_type === 'creature' ? 'creature' : 'work_doc',
    title: item.title,
    body: item.content,
    occurredAtMs: item.occurred_at_ms,
    liveSessionId: 0,
    saveName: text(item.save_id) || undefined,
    missing: item.missing,
  }));
}

/** 签入留档摘要（场次源本身即一条留档记录） */
export function toCheckinEntries(items: MaigoCheckinSummaryItem[]): SyncEntry[] {
  return items.map(item => ({
    key: `checkin-${item.live_session_id}`,
    kind: 'checkin',
    title: item.title || `场次 ${item.live_session_id}`,
    body: item.discarded ? '丢弃场，只补发了标记' : '',
    meta: `档案行 ${item.archive_line_count} · 原件 ${item.record_count} · 承诺 ${item.promise_count} · 互动 ${item.interaction_count} · 社交事实 ${item.social_fact_count}`,
    occurredAtMs: item.sent_at_ms,
    liveSessionId: item.live_session_id,
  }));
}

/**
 * 留言板留言的正文段：材料与备注的平实拼接。
 *
 * 只展示链接标题不展示 URL——看板场景下链接地址不可点击、没有阅读意义。
 */
function boardMessageBody(item: MaigoReceivedItem): string {
  const parts: string[] = [];
  for (const material of item.materials ?? []) {
    if (material.kind === 'link') {
      parts.push(material.title ? `附链接：${material.title}` : '附链接');
    } else if (material.kind === 'image') {
      parts.push('附图');
    }
  }
  const reaction = text(item.reaction);
  if (reaction) parts.push(`对方备注：${reaction}`);
  return parts.join('；');
}

/** 接收留档（开播简报 / 跨端便条 / 话头选用 / 留言板留言按 kind 分流） */
export function toReceivedEntries(items: MaigoReceivedItem[]): SyncEntry[] {
  return items.map((item, idx) => {
    const kind: SyncEntryKind =
      item.kind === 'signal'
        ? 'received_signal'
        : item.kind === 'topic_used'
          ? 'received_topic'
          : item.kind === 'board_message'
            ? 'received_board'
            : 'received_brief';
    const title =
      kind === 'received_brief'
        ? text(item.title) || `场次 ${item.live_session_id}`
        : kind === 'received_signal'
          ? text(item.content) || '（无内容）'
          : kind === 'received_board'
            ? text(item.summary) || '（无内容）'
            : text(item.title) || `话头 #${text(item.seed_id)}`;
    const body =
      kind === 'received_brief'
        ? text(item.stable_brief)
        : kind === 'received_board'
          ? boardMessageBody(item)
          : text(item.reply_note);
    return {
      key: `received-${item.received_at_ms}-${idx}`,
      kind,
      title,
      body,
      meta: kind === 'received_signal' ? text(item.requester) : text(item.source_branch),
      occurredAtMs: item.received_at_ms,
      liveSessionId: item.live_session_id ?? 0,
    };
  });
}

/** 场次源在左列的显示信息 */
export function toSessionSource(session: MaigoL0SessionItem, count: number) {
  return {
    key: `session:${session.id}`,
    label: session.title || `场次 ${session.id}`,
    hint: `场次 #${session.id}`,
    count,
    liveSessionId: session.id,
    group: 'session' as const,
  };
}
