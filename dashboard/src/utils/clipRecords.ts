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

export type ClipRecordTypeFilter = ClipRecordType | 'all';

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

/** 合并视图的一行：段头（帽）或记录行 */
export type ClipStreamRow =
  | { kind: 'head'; segment: ClipSegment; members: ClipRecord[] }
  | { kind: 'record'; record: ClipRecord; coveredBy: ClipSegment[] };

export interface BuildStreamRowsInput {
  records: ClipRecord[];
  segments: ClipSegment[];
  /** 'segments' = 只看段（组按时间连排，组外记录折叠）；'all' = 全部记录（完整底稿） */
  mode: 'segments' | 'all';
  /** 记录类型过滤；只作用于记录行（段头恒显示） */
  typeFilter: ClipRecordTypeFilter;
}

/** 单段覆盖判断：记录时刻落在 [start, end] 内即归属该段 */
function recordsInRange(records: ClipRecord[], segment: ClipSegment): ClipRecord[] {
  return records.filter(r => r.tsMs >= segment.start_ms && r.tsMs <= segment.end_ms);
}

/**
 * 记录流行装配。只看段模式：每个段一头，组内记录跟在头后，段间记录折叠。
 * 全部记录模式：段头按锚点（第一条时刻不早于段起点的记录）插进记录流，记录行
 * 平铺并带归属标记；锚点落在已加载记录之前时插在最前，空范围段锚在自己起点。
 * 段重叠时组头按锚点相邻堆放、记录行并列标记归属，不做嵌套。
 */
export function buildStreamRows({
  records,
  segments,
  mode,
  typeFilter,
}: BuildStreamRowsInput): ClipStreamRow[] {
  const sortedSegments = [...segments].sort((a, b) => a.start_ms - b.start_ms);
  const visibleRecords =
    mode === 'all' && typeFilter !== 'all' ? records.filter(r => r.type === typeFilter) : records;

  if (mode === 'segments') {
    const rows: ClipStreamRow[] = [];
    for (const segment of sortedSegments) {
      const members = recordsInRange(records, segment);
      rows.push({ kind: 'head', segment, members });
      for (const record of members) rows.push({ kind: 'record', record, coveredBy: [segment] });
    }
    return rows;
  }

  // 全部记录模式：段头与记录按时刻归并（同刻段头在前），段头成员只用于计数与空范围提示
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
  for (const record of visibleRecords) {
    const coveredBy = sortedSegments.filter(
      s => s.start_ms <= record.tsMs && record.tsMs <= s.end_ms,
    );
    items.push({ ts: record.tsMs, order: 1, row: { kind: 'record', record, coveredBy } });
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
