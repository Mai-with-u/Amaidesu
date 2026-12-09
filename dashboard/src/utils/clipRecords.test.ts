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
    return rows.map(row => {
      if (row.kind === 'head') return `h${row.segment.id}`;
      if (row.kind === 'bundle') return 'bundle';
      return row.record.id;
    });
  }

  it('核对队列模式：段头连排，成员素材不进主流（计数留在段头上）', () => {
    const rows = buildStreamRows({
      records,
      segments: [segA, segB],
      mode: 'segments',
      typeFilters: [],
    });
    expect(rowIds(rows)).toEqual(['h1', 'h2']);
    const isHead = (
      row: ReturnType<typeof buildStreamRows>[number],
    ): row is Extract<ReturnType<typeof buildStreamRows>[number], { kind: 'head' }> =>
      row.kind === 'head';
    const membersOf = (id: number): number =>
      rows.find(
        (row): row is Extract<ReturnType<typeof buildStreamRows>[number], { kind: 'head' }> =>
          isHead(row) && row.segment.id === id,
      )?.members.length ?? -1;
    expect(membersOf(1)).toBe(2); // b、c 在段 A 范围内
    expect(membersOf(2)).toBe(1); // e 在段 B 范围内
  });

  it('素材浏览模式：段头锚在段内首条记录处，记录平铺带归属', () => {
    const rows = buildStreamRows({
      records,
      segments: [segA, segB],
      mode: 'all',
      typeFilters: [],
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
      typeFilters: [],
    });
    expect(rowIds(rows)).toEqual(['a', 'h1', 'b']);
    // r1 时刻 500 在段起点之前，r2 时刻 1500 在段范围内
    expect(rows[0].kind === 'record' ? rows[0].coveredBy.map(s => s.id) : []).toEqual([]);
    expect(rows[2].kind === 'record' ? rows[2].coveredBy.map(s => s.id) : []).toEqual([1]);
  });

  it('类型多选过滤只在素材浏览模式生效，段头恒在', () => {
    const allRows = buildStreamRows({
      records,
      segments: [segA, segB],
      mode: 'all',
      typeFilters: ['gift', 'speech'],
    });
    expect(
      allRows.map(row =>
        row.kind === 'head' ? 'head' : row.kind === 'record' ? row.record.type : 'bundle',
      ),
    ).toEqual(['head', 'speech', 'gift', 'head']);
    // 核对队列不过滤：段头数不受影响
    const segRows = buildStreamRows({
      records,
      segments: [segA],
      mode: 'segments',
      typeFilters: ['gift'],
    });
    expect(segRows).toHaveLength(1);
    expect(segRows[0].kind).toBe('head');
  });

  it('重叠段：记录并列归属，组头按锚点相邻堆放', () => {
    const segC = segment({ id: 3, start_ms: 2000, end_ms: 4500 });
    const rows = buildStreamRows({
      records: [r2, r3, r4],
      segments: [segA, segC],
      mode: 'all',
      typeFilters: [],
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
      typeFilters: [],
    });
    expect(rowIds(rows)).toEqual(['h1', 'h2']);
  });

  it('连发聚合：间隔窗内 ≥3 条弹幕合成摘要行，台词永不聚合', () => {
    const d1 = record({ id: 'd1', tsMs: 10_000, type: 'danmaku', text: '一' });
    const d2 = record({ id: 'd2', tsMs: 20_000, type: 'danmaku', text: '二' });
    const d3 = record({ id: 'd3', tsMs: 30_000, type: 'danmaku', text: '三' });
    const s1 = record({ id: 's1', tsMs: 40_000, type: 'speech', text: '说' });
    const s2 = record({ id: 's2', tsMs: 41_000, type: 'speech', text: '又说' });
    const s3 = record({ id: 's3', tsMs: 42_000, type: 'speech', text: '还说' });
    const rows = buildStreamRows({
      records: [d1, d2, d3, s1, s2, s3],
      segments: [],
      mode: 'all',
      typeFilters: [],
    });
    const kinds = rows.map(row => row.kind);
    expect(kinds).toEqual(['bundle', 'record', 'record', 'record']);
    const bundle = rows[0];
    expect(bundle.kind === 'bundle' ? bundle.items.map(r => r.id) : []).toEqual(['d1', 'd2', 'd3']);
    expect(bundle.kind === 'bundle' ? bundle.type : '').toBe('danmaku');
  });

  it('不足最小条数或间隔超窗的连发保持单行', () => {
    const far1 = record({ id: 'f1', tsMs: 0, type: 'danmaku' });
    const far2 = record({ id: 'f2', tsMs: 0 + 61_000, type: 'danmaku' }); // 间隔超窗
    const pair1 = record({ id: 'p1', tsMs: 200_000, type: 'game_event' });
    const pair2 = record({ id: 'p2', tsMs: 201_000, type: 'game_event' }); // 只 2 条
    const rows = buildStreamRows({
      records: [far1, far2, pair1, pair2],
      segments: [],
      mode: 'all',
      typeFilters: [],
    });
    expect(rows.every(row => row.kind === 'record')).toBe(true);
  });

  it('聚合成束的归属 = 束内记录命中段的并集', () => {
    const inA = record({ id: 'i1', tsMs: 1500, type: 'game_event' });
    const inBoth = record({ id: 'i2', tsMs: 2500, type: 'game_event' });
    const inB = record({ id: 'i3', tsMs: 6000, type: 'game_event' });
    const rows = buildStreamRows({
      records: [inA, inBoth, inB],
      segments: [segA, segB],
      mode: 'all',
      typeFilters: [],
    });
    const bundleRow = rows.find(row => row.kind === 'bundle');
    // i1/i2 在段 A 内，i3 在段 B 内（i2 与 i3 间隔 3.5s 在窗内连成一束，跨 A、B）
    expect(bundleRow?.kind === 'bundle' ? bundleRow.coveredBy.map(s => s.id) : []).toEqual([1, 2]);
  });
});
