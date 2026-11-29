/**
 * clipRecords 纯函数测试：时间线明细 → 记录投影（类型白名单、文本格式与回看
 * 页同源）与合并视图行装配（只看段折叠 / 全部记录锚定、类型过滤、重叠归属）。
 */
import { describe, expect, it } from 'vitest';
import { buildClipRecords, buildStreamRows, type ClipRecord } from '@/utils/clipRecords';
import type { ClipSegment } from '@/types/clips';
import type { SessionTimelineItem } from '@/types';

function segment(partial: Partial<ClipSegment> & { id: number }): ClipSegment {
  return {
    live_session_id: 7,
    origin: 'ai',
    start_ms: 0,
    end_ms: 0,
    title: `段${partial.id}`,
    reason: '',
    status: 'suggested',
    output_path: '',
    error_message: '',
    created_at_ms: 0,
    updated_at_ms: 0,
    ...partial,
  };
}

function record(partial: Partial<ClipRecord> & { id: string; tsMs: number }): ClipRecord {
  return { type: 'danmaku', actor: '', text: '', note: '', ...partial };
}

function detail(
  kind: string,
  ts: number,
  extra: Record<string, unknown> = {},
): SessionTimelineItem {
  return { kind, ts_ms: ts, ...extra };
}

describe('buildClipRecords', () => {
  it('明细行投影：弹幕/台词/礼物/醒目留言/上舰，文本格式与回看卡片一致', () => {
    const items: SessionTimelineItem[] = [
      detail('danmaku', 1000, { user_name: '阿鱼', content: '来了来了' }),
      detail('speech', 2000, { text: '大家晚上好' }),
      detail('gift', 3000, { user_name: '阿鱼', gift_name: '小花花', gift_count: 2 }),
      detail('super_chat', 4000, { user_name: '阿鱼', content: '加油', amount: 30 }),
      detail('guard', 5000, { user_name: '阿鱼', content: '阿鱼 开通了舰长' }),
    ];
    const records = buildClipRecords(items);
    expect(records.map(r => r.type)).toEqual(['danmaku', 'speech', 'gift', 'super_chat', 'guard']);
    expect(records[0].text).toBe('来了来了');
    expect(records[1].text).toBe('大家晚上好');
    expect(records[2].text).toContain('小花花');
    expect(records[2].text).toContain('×2');
    expect(records[3].text).toBe('加油');
    expect(records[4].text).toBe('阿鱼 开通了舰长');
  });

  it('白名单外的事件（工具调用/决策/系统）不进记录流', () => {
    const items: SessionTimelineItem[] = [
      { kind: 'event', ts_ms: 1000, event_type: 'tool.called', data: {} },
      { kind: 'event', ts_ms: 2000, event_type: 'planner.decision', data: {} },
      { kind: 'event', ts_ms: 3000, event_type: 'core.error', data: {} },
      detail('danmaku', 4000, { user_name: '阿鱼', content: 'hi' }),
    ];
    const records = buildClipRecords(items);
    expect(records).toHaveLength(1);
    expect(records[0].type).toBe('danmaku');
  });

  it('游戏事件与游戏公屏事件进记录流', () => {
    const items: SessionTimelineItem[] = [
      { kind: 'event', ts_ms: 1000, event_type: 'game.milestone', data: { milestone: '击杀' } },
      {
        kind: 'event',
        ts_ms: 2000,
        event_type: 'game.chat.received',
        data: { sender: '小羊', content: '你好' },
      },
    ];
    const records = buildClipRecords(items);
    expect(records.map(r => r.type)).toEqual(['game_event', 'game_chat']);
    expect(records[1].actor).toBe('小羊');
    expect(records[1].text).toBe('你好');
  });

  it('输出保持升序（明细与事件按时间归并）', () => {
    const items: SessionTimelineItem[] = [
      { kind: 'event', ts_ms: 2000, event_type: 'game.milestone', data: {} },
      detail('danmaku', 1000, { user_name: 'x', content: 'a' }),
    ];
    const records = buildClipRecords(items);
    expect(records.map(r => r.tsMs)).toEqual([1000, 2000]);
  });
});

describe('buildStreamRows', () => {
  const segA = segment({ id: 1, start_ms: 1000, end_ms: 3000 });
  const segB = segment({ id: 2, start_ms: 5000, end_ms: 7000 });
  const r1 = record({ id: 'a', tsMs: 500 });
  const r2 = record({ id: 'b', tsMs: 1500, type: 'speech' });
  const r3 = record({ id: 'c', tsMs: 2500, type: 'gift' });
  const r4 = record({ id: 'd', tsMs: 4000 });
  const r5 = record({ id: 'e', tsMs: 6000 });
  const records = [r1, r2, r3, r4, r5];

  function rowIds(rows: ReturnType<typeof buildStreamRows>): string[] {
    return rows.map(row => (row.kind === 'head' ? `h${row.segment.id}` : row.record.id));
  }

  it('只看段模式：组按时间连排，组外记录折叠', () => {
    const rows = buildStreamRows({
      records,
      segments: [segA, segB],
      mode: 'segments',
      typeFilter: 'all',
    });
    expect(rowIds(rows)).toEqual(['h1', 'b', 'c', 'h2', 'e']);
  });

  it('全部记录模式：段头锚在段内首条记录处，记录平铺带归属', () => {
    const rows = buildStreamRows({
      records,
      segments: [segA, segB],
      mode: 'all',
      typeFilter: 'all',
    });
    expect(rowIds(rows)).toEqual(['a', 'h1', 'b', 'c', 'd', 'h2', 'e']);
    const covered = rows.flatMap(row =>
      row.kind === 'record' && row.coveredBy.length > 0 ? [row.record.id] : [],
    );
    expect(covered).toEqual(['b', 'c', 'e']);
  });

  it('段头锚在覆盖范围内的首条记录处，锚点之前与范围之外的记录不带归属', () => {
    const rows = buildStreamRows({
      records: [r1, r2],
      segments: [segA],
      mode: 'all',
      typeFilter: 'all',
    });
    expect(rowIds(rows)).toEqual(['a', 'h1', 'b']);
    // r1 时刻 500 在段起点之前，r2 时刻 1500 在段范围内
    expect(rows[0].kind === 'record' ? rows[0].coveredBy.map(s => s.id) : []).toEqual([]);
    expect(rows[2].kind === 'record' ? rows[2].coveredBy.map(s => s.id) : []).toEqual([1]);
  });

  it('类型过滤只在全部记录模式生效，段头恒在', () => {
    const allRows = buildStreamRows({
      records,
      segments: [segA, segB],
      mode: 'all',
      typeFilter: 'gift',
    });
    expect(allRows.map(row => (row.kind === 'head' ? 'head' : row.record.type))).toEqual([
      'head',
      'gift',
      'head',
    ]);
    // 只看段模式不过滤：组内记录全显
    const segRows = buildStreamRows({
      records,
      segments: [segA],
      mode: 'segments',
      typeFilter: 'gift',
    });
    expect(segRows.filter(row => row.kind === 'record')).toHaveLength(2);
  });

  it('重叠段：记录并列归属，组头按锚点相邻堆放', () => {
    const segC = segment({ id: 3, start_ms: 2000, end_ms: 4500 });
    const rows = buildStreamRows({
      records: [r2, r3, r4],
      segments: [segA, segC],
      mode: 'all',
      typeFilter: 'all',
    });
    const coveredOf = (id: string): number[] => {
      const row = rows.find(r => r.kind === 'record' && r.record.id === id);
      return row && row.kind === 'record' ? row.coveredBy.map(s => s.id) : [];
    };
    expect(coveredOf('b')).toEqual([1]); // 1.5s 只在 A 内
    expect(coveredOf('c')).toEqual([1, 3]); // 2.5s 同时在 A 与 C 内
    expect(coveredOf('d')).toEqual([3]); // 4s 只在 C 内
  });

  it('零记录时段头落在自己起点，顺序按段起点排', () => {
    const rows = buildStreamRows({
      records: [],
      segments: [segB, segA],
      mode: 'all',
      typeFilter: 'all',
    });
    expect(rowIds(rows)).toEqual(['h1', 'h2']);
  });
});
