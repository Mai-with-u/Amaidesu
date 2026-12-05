// utils/sessionManager.ts 场次显示口径的测试
//
// 覆盖：来源/类型显示名与选项、星期名表、场次时长标签、整理状态映射、日历
// 热力图（吃汇总端点的按日桶）。

import { describe, expect, it } from 'vitest';

import {
  SESSION_FILTER_ALL,
  SESSION_KIND_OPTIONS,
  SESSION_SOURCE_OPTIONS,
  WEEKDAY_NAMES_CN,
  buildHeatmapFromDays,
  buildMonthGrid,
  dayStart,
  heatmapLevel,
  kindLabel,
  sessionDurationLabel,
  sessionStateLabel,
  sessionSummary,
  sourceLabel,
} from '@/utils/sessionManager';
import type { LiveSessionItem } from '@/types';

function item(partial: Partial<LiveSessionItem>): LiveSessionItem {
  return {
    live_session_id: 1,
    source: 'manual',
    kind: 'live',
    title: null,
    notes: null,
    room_id: 'room',
    platform: 'bilibili',
    started_at_ms: 1_000_000,
    ended_at_ms: null,
    message_count: 0,
    is_active: false,
    settled_at_ms: null,
    settle_attempts: 0,
    reviewed_at_ms: null,
    overview: null,
    state: 'settled',
    settle_failure: null,
    ...partial,
  };
}

describe('来源与类型的取值与显示名', () => {
  it('显示名与选项来自同一份字典', () => {
    expect(sourceLabel('manual')).toBe('手动');
    expect(sourceLabel('replay')).toBe('回放');
    expect(sourceLabel('generate')).toBe('模拟');
    expect(sourceLabel('legacy')).toBe('历史');
    // 认不出来的来源原样透出
    expect(sourceLabel('other')).toBe('other');

    expect(kindLabel('live')).toBe('正式');
    expect(kindLabel('rehearsal')).toBe('彩排');

    expect(SESSION_SOURCE_OPTIONS.map(opt => opt.value)).toEqual([
      'manual',
      'replay',
      'generate',
      'legacy',
    ]);
    expect(SESSION_KIND_OPTIONS.map(opt => opt.value)).toEqual(['live', 'rehearsal']);
    expect(SESSION_FILTER_ALL).toBe('all');
  });

  it('星期名表索引与 Date.getDay() 对齐（0=周日）', () => {
    expect(WEEKDAY_NAMES_CN[new Date(2026, 10, 14, 21, 42).getDay()]).toBe('周六');
    expect(WEEKDAY_NAMES_CN[new Date(2026, 10, 15, 0, 0).getDay()]).toBe('周日');
  });

  it('sessionSummary：备注优先于概览，空白备注视同没有', () => {
    expect(sessionSummary({ notes: '今天换了新麦克风', overview: '播了两小时' })).toEqual({
      text: '今天换了新麦克风',
      fromNotes: true,
    });
    expect(sessionSummary({ notes: '   ', overview: '播了两小时' })).toEqual({
      text: '播了两小时',
      fromNotes: false,
    });
    expect(sessionSummary({ notes: null, overview: '  播了两小时  ' })).toEqual({
      text: '播了两小时',
      fromNotes: false,
    });
    expect(sessionSummary({ notes: null, overview: null })).toEqual({ text: '', fromNotes: false });
  });
});

describe('sessionDurationLabel', () => {
  it('进行中场次给已播时长（随时钟走）', () => {
    const active = item({ is_active: true, started_at_ms: 1_000_000 });
    expect(sessionDurationLabel(active, 1_121_000)).toBe('已播 0:02:01');
  });

  it('已结束场次给用时（固定带小时位）', () => {
    const ended = item({ started_at_ms: 1_000_000, ended_at_ms: 1_180_000 });
    expect(sessionDurationLabel(ended, 9_999_999)).toBe('用时 0:03:00');
  });

  it('缺结束时刻且不是进行中不显示；起止倒挂也不显示', () => {
    expect(sessionDurationLabel(item({}), 1_000_000)).toBeNull();
    expect(
      sessionDurationLabel(item({ started_at_ms: 2_000_000, ended_at_ms: 1_000_000 }), 3_000_000),
    ).toBeNull();
  });
});

describe('sessionStateLabel', () => {
  it('八个后端状态逐字映射成页面上的词', () => {
    expect(sessionStateLabel('active', 0, 3)).toEqual({ label: '进行中', tone: 'primary' });
    expect(sessionStateLabel('settling', 0, 3)).toEqual({ label: '整理中', tone: 'warning' });
    expect(sessionStateLabel('retries_exhausted', 3, 3)).toEqual({
      label: '需要你处理',
      tone: 'danger',
    });
    expect(sessionStateLabel('residual', 0, 3)).toEqual({ label: '需要你处理', tone: 'danger' });
    expect(sessionStateLabel('settled', 0, 3)).toEqual({ label: '已整理', tone: 'neutral' });
    expect(sessionStateLabel('migration_marked', 0, 3)).toEqual({
      label: '未整理（升级前的场次）',
      tone: 'neutral',
    });
    expect(sessionStateLabel('reviewed', 0, 3)).toEqual({ label: '已审', tone: 'neutral' });
    expect(sessionStateLabel('rehearsal', 0, 3)).toEqual({
      label: '彩排，不整理',
      tone: 'neutral',
    });
  });

  it('整理中带重试进度时标注第几次与上限', () => {
    expect(sessionStateLabel('settling', 2, 3).label).toBe('整理中（第 2 次，最多 3 次）');
    expect(sessionStateLabel('settling', 0, 3).label).toBe('整理中');
  });
});

describe('dayStart', () => {
  it('yyyy-MM-DD 按本地时区取当天零点（不是 new Date(字符串) 的 UTC 解析）', () => {
    expect(dayStart('2026-11-11')).toBe(new Date(2026, 10, 11).getTime());
  });
});

describe('buildHeatmapFromDays', () => {
  const day = (d: number, h = 21) => new Date(2026, 10, d, h, 0).getTime();

  it('按周排成列、周一在上；汇总桶落在当周对应的那一格', () => {
    // 2026-11-09 是周一，窗口往前两周 = 2026-11-01
    const now = day(15, 12);
    const heat = buildHeatmapFromDays(
      [{ date: '2026-11-11', count: 2, durationMs: 1_200_000 }],
      now,
      { minWeeks: 2 },
    );
    // 三列：10-26 那周、11-02 那周、11-09 那周
    expect(heat.weeks).toHaveLength(3);
    const lastWeek = heat.weeks[2];
    // 周一起算，11-11 是周三 → 第三格
    expect(lastWeek.days[2]?.date).toBe('2026-11-11');
    expect(lastWeek.days[2]?.count).toBe(2);
    expect(lastWeek.days[2]?.durationMs).toBe(1_200_000);
    // 没播的日子也占格子（count 0），窗口外的日子留空
    expect(lastWeek.days[0]?.count).toBe(0);
    expect(heat.weeks[0].days[0]).toBeNull();
  });

  it('窗口至少铺满 minWeeks 周；更早的桶把窗口往前延（不藏数据）', () => {
    const now = day(15, 12);
    const short = buildHeatmapFromDays([], now, { minWeeks: 4 });
    // 窗口起点不一定落在周一，首列可能是半列——列数只会多不会少
    expect(short.weeks.length).toBeGreaterThanOrEqual(4);

    const long = buildHeatmapFromDays(
      [{ date: '2026-01-05', count: 1, durationMs: 3_600_000 }],
      now,
      { minWeeks: 4 },
    );
    // 最早那场在 1 月，窗口一路延过去
    expect(long.weeks.length).toBeGreaterThan(40);
    expect(long.weeks[0].days.some(day => day?.count === 1)).toBe(true);
  });

  it('月份标签只在换月的那一列出现', () => {
    const heat = buildHeatmapFromDays([], day(15, 12), { minWeeks: 8 });
    const labels = heat.weeks.map(week => week.monthLabel).filter(Boolean);
    expect(labels.length).toBeGreaterThan(0);
    expect(labels).toContain('11月');
  });
});

describe('heatmapLevel', () => {
  it('没播是 0，按当天总时长分四档（<1h / 1–2h / 2–3h / ≥3h）', () => {
    expect(heatmapLevel(null)).toBe(0);
    expect(heatmapLevel({ date: '2026-11-11', count: 0, durationMs: 0 })).toBe(0);
    expect(heatmapLevel({ date: '2026-11-11', count: 1, durationMs: 0.5 * 3_600_000 })).toBe(1);
    expect(heatmapLevel({ date: '2026-11-11', count: 1, durationMs: 1 * 3_600_000 })).toBe(2);
    expect(heatmapLevel({ date: '2026-11-11', count: 1, durationMs: 2 * 3_600_000 })).toBe(3);
    expect(heatmapLevel({ date: '2026-11-11', count: 1, durationMs: 3 * 3_600_000 })).toBe(4);
    expect(heatmapLevel({ date: '2026-11-11', count: 5, durationMs: 9 * 3_600_000 })).toBe(4);
  });
});

describe('buildMonthGrid', () => {
  const now = new Date(2026, 11, 5, 12, 0).getTime(); // 2026-12-05（周六）

  it('按自然周排成行、周一起始；只画当月的日子，其余留空', () => {
    const grid = buildMonthGrid([], 2026, 12, now);
    // 2026-12-01 是周二 → 首行周一（11-30）留空，12-01 在第二格
    expect(grid[0].days[0]).toBeNull();
    expect(grid[0].days[1]?.dayOfMonth).toBe(1);
    expect(grid[0].days[1]?.date).toBe('2026-12-01');
    // 12-31 是周四 → 末行只画到周四，周五到周日留空
    const lastWeek = grid[grid.length - 1];
    expect(lastWeek.days[3]?.dayOfMonth).toBe(31);
    expect(lastWeek.days[4]).toBeNull();
  });

  it('按日桶填当天的场次数与时长；没有场次的天 count 为 0 但格子照画', () => {
    const grid = buildMonthGrid(
      [
        { date: '2026-12-01', count: 2, durationMs: 7_200_000 },
        { date: '2026-12-03', count: 1, durationMs: 3_600_000 },
      ],
      2026,
      12,
      now,
    );
    expect(grid[0].days[1]?.count).toBe(2);
    expect(grid[0].days[1]?.durationMs).toBe(7_200_000);
    expect(grid[0].days[2]?.count).toBe(0);
    // 桶里的其他月份（11 月）不影响 12 月的格子
    const withOtherMonth = buildMonthGrid(
      [{ date: '2026-11-20', count: 1, durationMs: 1 }],
      2026,
      12,
      now,
    );
    expect(
      withOtherMonth.flatMap(week => week.days).every(cell => cell === null || cell.count === 0),
    ).toBe(true);
  });

  it('今天（nowMs 落在的那天）标 isToday，别的月份翻页时不标', () => {
    const grid = buildMonthGrid([], 2026, 12, now);
    const todayCell = grid.flatMap(week => week.days).find(cell => cell?.isToday);
    expect(todayCell?.date).toBe('2026-12-05');

    const otherMonth = buildMonthGrid([], 2026, 11, now);
    expect(otherMonth.flatMap(week => week.days).some(cell => cell?.isToday)).toBe(false);
  });
});
