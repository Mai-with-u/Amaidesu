// format.ts 展示格式化工具的测试
//
// 只锁定"阶梯边界 + 回退行为"两类事实；涉及本地化渲染（toLocaleString/toLocaleDateString）
// 的用例用宽松正则断言日期部分，避免 Node ICU 版本差异造成误报。

import { describe, expect, it } from 'vitest';

import { compactNumber } from './chartFormat';
import {
  formatCost,
  formatDateTime,
  formatDateTimeCn,
  formatDurationShort,
  formatElapsedMs,
  formatImageSize,
  formatDateTimeMinute,
  formatLatency,
  formatCountCompact,
  formatThinkingElapsed,
  formatNumber,
  formatRangeEnd,
  formatSeconds,
  formatTimeHM,
  formatTimeHMS,
  getLatencyClass,
  getProfileNameTag,
  relativeAge,
  relativeTime,
  truncateText,
} from './format';

describe('relativeTime', () => {
  it('秒差换算为短标签', () => {
    expect(relativeTime(10_000, 4_000)).toBe('6s 前');
    expect(relativeTime(120_000, 60_000)).toBe('1m 前');
  });

  it('未来时间戳钳到 0，显示"刚刚"', () => {
    expect(relativeTime(1_000, 9_000)).toBe('刚刚');
  });
});

describe('formatDurationShort', () => {
  it.each([
    [0, '刚刚'],
    [4, '刚刚'],
    [5, '5s 前'],
    [59, '59s 前'],
    [60, '1m 前'],
    [3599, '59m 前'],
    [3600, '1h 前'],
    [86399, '23h 前'],
    [86400, '1d 前'],
    [172800, '2d 前'],
  ])('%i 秒 → "%s"', (diffSec, expected) => {
    expect(formatDurationShort(diffSec)).toBe(expected);
  });
});

describe('formatElapsedMs', () => {
  it.each([
    [0, '0:00'],
    [40_000, '0:40'],
    [59_999, '0:59'],
    [60_000, '1:00'],
    [2_560_000, '42:40'],
    [3_599_999, '59:59'],
    [3_600_000, '1:00:00'],
    [5_400_000, '1:30:00'],
    [5_423_045, '1:30:23'],
    [-5, '0:00'],
  ])('%i 毫秒 → "%s"', (ms, expected) => {
    expect(formatElapsedMs(ms)).toBe(expected);
  });

  it('alwaysHours：固定带小时位，短时长与长时长形状一致', () => {
    expect(formatElapsedMs(40_000, { alwaysHours: true })).toBe('0:00:40');
    expect(formatElapsedMs(300_000, { alwaysHours: true })).toBe('0:05:00');
    expect(formatElapsedMs(5_423_045, { alwaysHours: true })).toBe('1:30:23');
  });
});

describe('formatSeconds', () => {
  it.each([
    [0, '0.00 s'],
    [850, '0.85 s'],
    [10_144, '10.14 s'],
    [1_470_530, '1470.53 s'],
    [-5, '0.00 s'],
  ])('%i 毫秒 → "%s"', (ms, expected) => {
    expect(formatSeconds(ms)).toBe(expected);
  });

  it('自定义小数位', () => {
    expect(formatSeconds(1639, 1)).toBe('1.6 s');
  });
});

describe('formatLatency', () => {
  it('低于 1 秒按毫秒展示', () => {
    expect(formatLatency(850)).toBe('850ms');
    expect(formatLatency(999)).toBe('999ms');
  });

  it('达到 1 秒换算为两位小数的秒', () => {
    expect(formatLatency(1000)).toBe('1.00s');
    expect(formatLatency(1250)).toBe('1.25s');
  });
});

describe('formatThinkingElapsed', () => {
  it.each([
    [0, '0s'],
    [5_000, '5s'],
    [59_999, '59s'],
    [60_000, '1m0s'],
    [83_000, '1m23s'],
    [-100, '0s'],
  ])('%i 毫秒 → "%s"', (ms, expected) => {
    expect(formatThinkingElapsed(ms)).toBe(expected);
  });
});

describe('formatCost', () => {
  it('缺省 6 位小数', () => {
    expect(formatCost(0.001234)).toBe('¥0.001234');
  });

  it('可收窄位数（图表轴等短格式场景）', () => {
    expect(formatCost(0.001234, 2)).toBe('¥0.00');
  });
});

describe('getLatencyClass', () => {
  it.each([
    [0, 'fast'],
    [999, 'fast'],
    [1000, 'normal'],
    [4999, 'normal'],
    [5000, 'slow'],
  ])('%i ms → "%s"', (ms, expected) => {
    expect(getLatencyClass(ms)).toBe(expected);
  });
});

describe('profile 名映射', () => {
  it('已知 profile 映射到 el-tag 类型色', () => {
    expect(getProfileNameTag('planner')).toBe('primary');
    expect(getProfileNameTag('replier')).toBe('success');
    expect(getProfileNameTag('summary')).toBe('warning');
    expect(getProfileNameTag('vision')).toBe('danger');
    expect(getProfileNameTag('minecraft')).toBe('info');
  });

  it('映射之外的 profile 色回退 info', () => {
    expect(getProfileNameTag('nope')).toBe('info');
  });
});

describe('truncateText', () => {
  it('空值返回 "-"', () => {
    expect(truncateText('', 10)).toBe('-');
  });

  it('不超过上限原样返回', () => {
    expect(truncateText('abc', 10)).toBe('abc');
    expect(truncateText('abcdef', 6)).toBe('abcdef');
  });

  it('超长截断并补省略号（总长为上限 +1）', () => {
    expect(truncateText('abcdefg', 3)).toBe('abc…');
  });
});

describe('relativeAge', () => {
  const now = Date.UTC(2026, 8, 26, 12, 0, 0);

  it('空值（0/null 语义）显示 "—"', () => {
    expect(relativeAge(0, now)).toBe('—');
  });

  it('阶梯文案', () => {
    expect(relativeAge(now - 30_000, now)).toBe('刚刚');
    expect(relativeAge(now - 5 * 60_000, now)).toBe('5 分钟前');
    expect(relativeAge(now - 3 * 3_600_000, now)).toBe('3 小时前');
    expect(relativeAge(now - 2 * 86_400_000, now)).toBe('2 天前');
  });

  it('超过当月回落为日期', () => {
    const text = relativeAge(now - 60 * 86_400_000, now);
    expect(text).toMatch(/^\d{4}[/-]\d{1,2}[/-]\d{1,2}$/);
  });
});

describe('formatDateTime', () => {
  it('本地时区日期时间（断言结构而非具体小时，兼容时区与 ICU 差异）', () => {
    const text = formatDateTime(Date.UTC(2026, 8, 26, 12, 30, 5));
    expect(text).toMatch(/^\d{4}[/-]\d{2}[/-]\d{2}[ T]\d{2}:\d{2}:\d{2}$/);
  });
});

describe('formatDateTimeMinute', () => {
  it('精确到分的定长日期时间（不含秒，兼容时区与 ICU 差异）', () => {
    const text = formatDateTimeMinute(Date.UTC(2026, 8, 26, 12, 30, 5));
    expect(text).toMatch(/^\d{4}[/-]\d{2}[/-]\d{2}[ T]\d{2}:\d{2}$/);
  });
});

describe('formatTimeHM / formatTimeHMS', () => {
  it('24 小时制时刻（断言结构而非具体小时，兼容时区差异）', () => {
    expect(formatTimeHM(Date.UTC(2026, 8, 26, 14, 30))).toMatch(/^\d{2}:\d{2}$/);
    expect(formatTimeHMS(Date.UTC(2026, 8, 26, 14, 30, 5))).toMatch(/^\d{2}:\d{2}:\d{2}$/);
  });
});

describe('formatDateTimeCn', () => {
  it('完整日期时间（断言结构，兼容时区与 ICU 差异）', () => {
    const text = formatDateTimeCn(Date.UTC(2026, 8, 26, 12, 30, 5));
    expect(text).toMatch(/^\d{4}[/-]\d{1,2}[/-]\d{1,2}[ T]\d{2}:\d{2}:\d{2}$/);
  });
});

describe('formatNumber', () => {
  it('千分位分组', () => {
    expect(formatNumber(1234567)).toBe('1,234,567');
    expect(formatNumber(42)).toBe('42');
  });
});

describe('formatCountCompact', () => {
  it('B 级一位小数', () => {
    expect(formatCountCompact(3_600_000_000)).toBe('3.6B');
    expect(formatCountCompact(1_000_000_000)).toBe('1.0B');
  });

  it('M 级一位小数', () => {
    expect(formatCountCompact(953801794)).toBe('953.8M');
    expect(formatCountCompact(123456789)).toBe('123.5M');
    expect(formatCountCompact(1_000_000)).toBe('1.0M');
  });

  it('K 级一位小数，小于 1 千保持千分位', () => {
    expect(formatCountCompact(95380)).toBe('95.4K');
    expect(formatCountCompact(10000)).toBe('10.0K');
    expect(formatCountCompact(9999)).toBe('10.0K');
    expect(formatCountCompact(999)).toBe('999');
    expect(formatCountCompact(42)).toBe('42');
  });
});

describe('compactNumber（图表轴紧凑口径）', () => {
  // 图表轴/悬停提示的紧凑口径委托 formatCountCompact，图表与计分板胶囊
  // 共享同一套数字→文本规则；这里的断言锁定"委托后口径一致"本身
  it('与 formatCountCompact 输出一致（阶梯边界与千以内原样）', () => {
    expect(compactNumber(1234)).toBe(formatCountCompact(1234));
    expect(compactNumber(1234)).toBe('1.2K');
    expect(compactNumber(3456000)).toBe('3.5M');
    expect(compactNumber(1_200_000_000)).toBe('1.2B');
    expect(compactNumber(953)).toBe('953');
    expect(compactNumber(42)).toBe('42');
  });
});

describe('formatImageSize', () => {
  it('不满 1KB 显示字节，其余取整 KB', () => {
    expect(formatImageSize(512)).toBe('512 B');
    expect(formatImageSize(1024)).toBe('1 KB');
    expect(formatImageSize((91811 * 3) / 4)).toBe('67 KB');
  });
});

describe('formatRangeEnd', () => {
  it('同一自然日只给时分', () => {
    const start = new Date(2026, 0, 2, 20, 0).getTime();
    const end = new Date(2026, 0, 2, 23, 5).getTime();
    expect(formatRangeEnd(start, end)).toBe('23:05');
  });

  it('跨零点给完整日期时间，不把次日凌晨误读成当天', () => {
    const start = new Date(2026, 0, 2, 22, 0).getTime();
    const end = new Date(2026, 0, 3, 0, 30).getTime();
    const label = formatRangeEnd(start, end);
    expect(label).toContain('00:30');
    expect(label).not.toBe(formatTimeHM(end));
    // 跨日形态带日期部分（本地化渲染细节随 ICU 版本变化，只断言日期在场）
    expect(label).toMatch(/2026/);
  });
});
