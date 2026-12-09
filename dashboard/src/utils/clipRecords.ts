/**
 * 切片页"本场记录"的数据模型与纯函数：回看时间线明细 → 记录条目投影，
 * 以及合并视图的行装配（切片段锚在记录流上）。
 *
 * 记录文本格式与回看卡片单点同源：条目先经 buildReplayEntries（回看页同一套
 * 映射），这里只做类型白名单投影与行装配——卡面措辞永不与本页漂移。
 */

import { buildReplayEntries } from '@/utils/replayFeed';
import type { ShowEntry } from '@/utils/liveFeed';
import type { ClipSegment } from '@/types/clips';
import type { SessionTimelineItem } from '@/types';

/** 记录条目类型（与回看页卡片词汇一致：台词/弹幕/礼物/醒目留言/上舰/游戏公屏/游戏事件） */
export type ClipRecordType =
  | 'speech'
  | 'danmaku'
  | 'gift'
  | 'super_chat'
  | 'guard'
  | 'game_chat'
  | 'game_event';

/** 一条本场记录（切片素材的最小展示单位；时间墙钟毫秒） */
export interface ClipRecord {
  id: string;
  tsMs: number;
  type: ClipRecordType;
  /** 说话人/送礼人/事件来源；台词行为空（有专属样式） */
  actor: string;
  text: string;
  /** 次要信息（折叠数等）；空串 = 无 */
  note: string;
}

/** 记录类型 → 过滤 chip 与行内类型词（一词一义，沿用回看页叫法） */
export const CLIP_RECORD_TYPE_LABELS: Record<ClipRecordType, string> = {
  speech: '台词',
  danmaku: '弹幕',
  gift: '礼物',
  super_chat: '醒目留言',
  guard: '上舰',
  game_chat: '游戏公屏',
  game_event: '游戏事件',
};

/** 进记录流的条目类型白名单：切片素材 = 消息明细 + 游戏事件（工具调用、决策等
 *  Agent 内部流水不是切片素材，不进） */
const RECORD_ENTRY_KINDS: ReadonlySet<ShowEntry['kind']> = new Set([
  'speech',
  'danmaku',
  'gift',
  'super_chat',
  'guard',
  'game_chat',
  'game',
  'milestone',
]);

/** 回看时间线明细 → 记录条目（升序；文本格式出自回看页同一套映射） */
export function buildClipRecords(items: SessionTimelineItem[]): ClipRecord[] {
  const records: ClipRecord[] = [];
  for (const entry of buildReplayEntries(items)) {
    if (!RECORD_ENTRY_KINDS.has(entry.kind)) continue;
    // 白名单守卫保证此处 kind 必属七种记录类型之一；game/milestone 归并为游戏事件
    const type: ClipRecordType =
      entry.kind === 'game' || entry.kind === 'milestone'
        ? 'game_event'
        : (entry.kind as ClipRecordType);
    records.push({
      id: entry.id,
      tsMs: entry.tsMs,
      type,
      actor: entry.actor,
      text: entry.text,
      note: entry.note,
    });
  }
  return records;
}

/** 合并视图的一行：段头（帽）/记录行/连发聚合行 */
export type ClipStreamRow =
  | { kind: 'head'; segment: ClipSegment; members: ClipRecord[] }
  | { kind: 'record'; record: ClipRecord; coveredBy: ClipSegment[] }
  | { kind: 'bundle'; type: ClipRecordType; items: ClipRecord[]; coveredBy: ClipSegment[] };

/** 装配中间态：不含段头的行（记录行与聚合行） */
type ClipStreamEntryRow = Exclude<ClipStreamRow, { kind: 'head' }>;

export interface BuildStreamRowsInput {
  records: ClipRecord[];
  segments: ClipSegment[];
  /** 'segments' = 核对队列（段头连排，成员素材由组件在选中段下方展开）；'all' = 素材浏览（连发聚合的完整底稿） */
  mode: 'segments' | 'all';
  /** 记录类型多选过滤（素材浏览模式生效）；空数组 = 不过滤 */
  typeFilters: readonly ClipRecordType[];
}

/** 聚合成摘要行的记录类型：连发刷屏大户（弹幕/游戏公屏/游戏事件）；台词与
 *  付费类低频高价值，保持单行 */
const BUNDLE_TYPES: ReadonlySet<ClipRecordType> = new Set(['danmaku', 'game_chat', 'game_event']);

/** 相邻同类型记录间隔不超过此值（毫秒）算同一束连发 */
const BUNDLE_GAP_MS = 60_000;

/** 一束至少这么多条才聚合成摘要行；零头保持单行 */
const BUNDLE_MIN_SIZE = 3;

/** 单段覆盖判断：记录时刻落在 [start, end] 内即归属该段 */
function recordsInRange(records: ClipRecord[], segment: ClipSegment): ClipRecord[] {
  return records.filter(r => r.tsMs >= segment.start_ms && r.tsMs <= segment.end_ms);
}

/** 记录时刻命中的段列表（重叠段并列归属） */
function coveredAt(record: ClipRecord, segments: ClipSegment[]): ClipSegment[] {
  return segments.filter(s => s.start_ms <= record.tsMs && record.tsMs <= s.end_ms);
}

/** 连发聚合：相邻同类型（弹幕/游戏公屏/游戏事件）记录按间隔窗合并成摘要行，
 *  束内不足最小条数保持单行；台词与付费类永不聚合 */
function bundleRecords(records: ClipRecord[], segments: ClipSegment[]): ClipStreamEntryRow[] {
  const rows: ClipStreamEntryRow[] = [];
  let i = 0;
  while (i < records.length) {
    const record = records[i];
    if (!BUNDLE_TYPES.has(record.type)) {
      rows.push({ kind: 'record', record, coveredBy: coveredAt(record, segments) });
      i += 1;
      continue;
    }
    let j = i + 1;
    while (
      j < records.length &&
      records[j].type === record.type &&
      records[j].tsMs - records[j - 1].tsMs <= BUNDLE_GAP_MS
    ) {
      j += 1;
    }
    if (j - i >= BUNDLE_MIN_SIZE) {
      const items = records.slice(i, j);
      const covered = new Map<number, ClipSegment>();
      for (const item of items) {
        for (const segment of coveredAt(item, segments)) covered.set(segment.id, segment);
      }
      rows.push({ kind: 'bundle', type: record.type, items, coveredBy: [...covered.values()] });
      i = j;
    } else {
      rows.push({ kind: 'record', record, coveredBy: coveredAt(record, segments) });
      i += 1;
    }
  }
  return rows;
}

/**
 * 记录流行装配。核对队列模式：段头按起点连排，成员素材不进主流（组件在选中
 * 段下方展开渲染）。素材浏览模式：类型过滤后做连发聚合，段头按锚点（第一条
 * 时刻不早于段起点的记录）插进流里，锚点落在已加载记录之前时插在最前，空范
 * 围段锚在自己起点。段重叠时记录行并列标记归属，不做嵌套。
 */
export function buildStreamRows({
  records,
  segments,
  mode,
  typeFilters,
}: BuildStreamRowsInput): ClipStreamRow[] {
  const sortedSegments = [...segments].sort((a, b) => a.start_ms - b.start_ms);

  if (mode === 'segments') {
    return sortedSegments.map(segment => ({
      kind: 'head' as const,
      segment,
      members: recordsInRange(records, segment),
    }));
  }

  const visibleRecords =
    typeFilters.length === 0 ? records : records.filter(r => typeFilters.includes(r.type));
  const recordRows = bundleRecords(visibleRecords, sortedSegments);

  interface OrderedRow {
    ts: number;
    /** 同刻排序：段头 0 先于记录 1 */
    order: number;
    row: ClipStreamRow;
  }
  const items: OrderedRow[] = [];
  for (const segment of sortedSegments) {
    const anchor = records.find(r => r.tsMs >= segment.start_ms);
    const ts = anchor ? anchor.tsMs : segment.start_ms;
    items.push({ ts, order: 0, row: { kind: 'head', segment, members: [] } });
  }
  for (const row of recordRows) {
    const ts = row.kind === 'record' ? row.record.tsMs : row.items[0].tsMs;
    items.push({ ts, order: 1, row });
  }
  items.sort((a, b) => a.ts - b.ts || a.order - b.order);
  const membersById = new Map<number, ClipRecord[]>();
  for (const segment of sortedSegments) {
    membersById.set(segment.id, recordsInRange(visibleRecords, segment));
  }
  return items.map(item => {
    if (item.row.kind === 'head') {
      return {
        kind: 'head',
        segment: item.row.segment,
        members: membersById.get(item.row.segment.id) ?? [],
      };
    }
    return item.row;
  });
}
