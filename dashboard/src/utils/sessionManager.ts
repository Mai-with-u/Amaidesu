/**
 * 场次显示口径（场次管理页与直播控制台共用）。
 *
 * 这里放的是"场次这件事怎么显示"的纯函数：来源与类型的取值和显示名、场次时长
 * 标签、整理状态标签、清单汇总与按日分布。页面只做装配与交互，判定与算术都在
 * 这里，避免同一口径在两处各写一份后漂移。
 */

import { formatDateYMD, formatElapsedMs } from '@/utils/format';
import type { LiveSessionItem, SessionKind, SessionState } from '@/types';

/**
 * 筛选取值里的"不限"：来源与类型两个筛选框都按这个值表示不筛。
 * 不用空串——Element Plus 的选项在 value 为空时按 label 注册，空串选项永远选不中，
 * 下拉框只能落回"请选择"占位，读者看不出这个框筛的是什么。
 */
export const SESSION_FILTER_ALL = 'all';

/** 场次来源的取值与显示名（筛选框的选项直接取这里，来源只有这一处定义） */
export const SOURCE_LABEL = {
  manual: '手动',
  replay: '回放',
  generate: '模拟',
  legacy: '历史',
} as const;

/** 场次类型的取值与显示名 */
export const KIND_LABEL = {
  live: '正式',
  rehearsal: '彩排',
} as const satisfies Record<SessionKind, string>;

/** 场次来源取值（筛选框按这些值过滤） */
export type SessionSource = keyof typeof SOURCE_LABEL;

/** 筛选框的来源选项（顺序即下拉框顺序） */
export const SESSION_SOURCE_OPTIONS = (
  Object.entries(SOURCE_LABEL) as [SessionSource, string][]
).map(([value, label]) => ({ value, label }));

/** 筛选框的类型选项（顺序即下拉框顺序） */
export const SESSION_KIND_OPTIONS = (Object.entries(KIND_LABEL) as [SessionKind, string][]).map(
  ([value, label]) => ({ value, label }),
);

/** 来源显示名（认不出来的来源原样透出） */
export function sourceLabel(source: string): string {
  const labels: Record<string, string> = SOURCE_LABEL;
  return labels[source] ?? source;
}

/** 类型显示名 */
export function kindLabel(kind: SessionKind): string {
  return KIND_LABEL[kind] ?? kind;
}

/**
 * 星期显示名，索引与 ``Date.getDay()`` 对齐（0=周日）。全站唯一一份——
 * 展示格式（MM-DD 周X 等）各页面自己拼，取值表只在这里。
 */
export const WEEKDAY_NAMES_CN = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'] as const;

/**
 * 备注或概览的展示取值：备注是人写的，写了就优先显示备注；空白备注视同没有。
 * 场次管理页与切片页共用这一份，避免"备注优先"的口径各写一份后漂移。
 */
export function sessionSummary(item: Pick<LiveSessionItem, 'notes' | 'overview'>): {
  text: string;
  fromNotes: boolean;
} {
  const notes = item.notes?.trim() ?? '';
  if (notes) return { text: item.notes!, fromNotes: true };
  return { text: item.overview?.trim() ?? '', fromNotes: false };
}

/**
 * 场次时长标签：进行中场次走传入的当前时刻（已播），已结束场次用结束时刻减开始
 * 时刻（用时）。缺结束时刻且不是进行中（残留场次）不显示。
 * 时长固定带小时位：短场次（0:04:00）与长场次（3:01:00）形状一致，不会把
 * 5:00（5 分钟）误读成 5 小时。
 */
export function sessionDurationLabel(
  item: Pick<LiveSessionItem, 'is_active' | 'started_at_ms' | 'ended_at_ms'>,
  nowMs: number,
): string | null {
  if (item.is_active) {
    return `已播 ${formatElapsedMs(nowMs - item.started_at_ms, { alwaysHours: true })}`;
  }
  if (item.ended_at_ms == null) return null;
  const duration = item.ended_at_ms - item.started_at_ms;
  if (duration < 0) return null;
  return `用时 ${formatElapsedMs(duration, { alwaysHours: true })}`;
}

/** 状态标签的色调：红色只给需要人动手的，琥珀给系统在办的，其余中性 */
export type SessionStateTone = 'danger' | 'warning' | 'primary' | 'neutral';

export interface SessionStateDisplay {
  label: string;
  tone: SessionStateTone;
}

/**
 * 后端状态 → 页面上的词与色调。状态判定在后端单点完成（LiveSessionItem.state），
 * 这里只做显示映射，不从前端字段推导状态。
 */
export function sessionStateLabel(
  state: SessionState,
  settleAttempts: number,
  maxSettleAttempts: number,
): SessionStateDisplay {
  switch (state) {
    case 'active':
      return { label: '进行中', tone: 'primary' };
    case 'settling':
      return {
        label:
          settleAttempts > 0
            ? `整理中（第 ${settleAttempts} 次，最多 ${maxSettleAttempts} 次）`
            : '整理中',
        tone: 'warning',
      };
    case 'retries_exhausted':
    case 'residual':
      return { label: '需要你处理', tone: 'danger' };
    case 'settled':
      return { label: '已整理', tone: 'neutral' };
    case 'migration_marked':
      return { label: '未整理（升级前的场次）', tone: 'neutral' };
    case 'reviewed':
      return { label: '已审', tone: 'neutral' };
    case 'rehearsal':
      return { label: '彩排，不整理', tone: 'neutral' };
    default:
      return { label: state, tone: 'neutral' };
  }
}

/**
 * 清单汇总的视图形状（场次管理页消费）。数值由服务端按同一套筛选条件对全集
 * 算出（``GET /live-sessions/summary``），组合式把响应映射成这个形状——
 * kindCounts 补齐两个键的零值，页面不必判缺。
 */
export interface SessionLedgerSummary {
  /** 命中的场次数 */
  count: number;
  /** 总时长（毫秒；进行中的场次按请求时刻截算） */
  totalDurationMs: number;
  /** 平均时长（毫秒；无场次时为 0） */
  averageDurationMs: number;
  /** 最长一场的时长（毫秒） */
  longestDurationMs: number;
  /** 消息条数合计 */
  messageTotal: number;
  /** 正式场 / 彩排场各多少场 */
  kindCounts: Record<SessionKind, number>;
  /** 各来源多少场 */
  sourceCounts: Record<string, number>;
}

// ==================== 场次日历热力图 ====================

const DAY_MS = 86_400_000;

/** 热力图的一天：该日的场次数与时长合计 */
export interface HeatmapDay {
  /** yyyy-MM-DD */
  date: string;
  count: number;
  durationMs: number;
}

/** 热力图的一周（列）：周一到周日 7 天 */
export interface HeatmapWeek {
  /** 该周第一个月的标签（同月不重复标；空串表示这周不标） */
  monthLabel: string;
  /** 周一→周日；落在窗口外的日子为 null（不画格子） */
  days: (HeatmapDay | null)[];
}

export interface Heatmap {
  weeks: HeatmapWeek[];
}

/**
 * 场次日历热力图：按开播日铺格子，颜色深浅看当天播了多久。
 *
 * 数据是清单汇总端点的按日桶（筛选全集，不随翻页变）；窗口 = 今天往前
 * ``minWeeks`` 周，同时不早于最早有场次的那天（有更早的场次就把窗口往前延，
 * 不藏数据；格子铺得宽时由界面横向滚动）。格子按周排成列、周一在上（与日历
 * 习惯一致）。
 */
export function buildHeatmapFromDays(
  dayList: readonly HeatmapDay[],
  nowMs: number,
  options?: { minWeeks?: number },
): Heatmap {
  const minWeeks = Math.max(1, options?.minWeeks ?? 26);
  const today = startOfDayMs(nowMs);
  const earliest = dayList.length ? Math.min(...dayList.map(day => dayStart(day.date))) : today;
  const windowStart = Math.min(earliest, today - minWeeks * 7 * DAY_MS);

  const byDate = new Map<string, HeatmapDay>();
  for (const day of dayList) byDate.set(day.date, day);

  // 窗口起点对齐到周一，让每列都是完整的一周
  const startWeekday = (new Date(windowStart).getDay() + 6) % 7;
  const gridStart = windowStart - startWeekday * DAY_MS;

  const weeks: HeatmapWeek[] = [];
  let cursor = gridStart;
  let lastMonth = -1;
  while (cursor <= today) {
    const days: (HeatmapDay | null)[] = [];
    for (let offset = 0; offset < 7; offset += 1) {
      const dayMs = cursor + offset * DAY_MS;
      if (dayMs > today || dayMs < windowStart) {
        days.push(null);
        continue;
      }
      const date = formatDateYMD(dayMs);
      days.push(byDate.get(date) ?? { date, count: 0, durationMs: 0 });
    }
    const month = new Date(cursor).getMonth();
    weeks.push({ monthLabel: month !== lastMonth ? `${month + 1}月` : '', days });
    lastMonth = month;
    cursor += 7 * DAY_MS;
  }
  return { weeks };
}

/**
 * 热力图分档的时长阈值（毫秒）：按当天总时长分四档——不足 1 小时最浅，
 * 1–2 / 2–3 小时各一档，3 小时及以上最深。数字是界面常量（一场直播通常
 * 1–4 小时，按这个分布切档层次最明显），不随配置变。
 */
const HEATMAP_LEVEL_THRESHOLDS_MS = [3_600_000, 7_200_000, 10_800_000] as const;

/** 热力图格子的深浅档位：0=没播，1–4 按当天总时长分档 */
export function heatmapLevel(day: HeatmapDay | null): number {
  if (!day || day.count <= 0) return 0;
  let level = 1;
  for (const threshold of HEATMAP_LEVEL_THRESHOLDS_MS) {
    if (day.durationMs >= threshold) level += 1;
  }
  return level;
}

/** 时刻 → 当天零点的毫秒（本地时区） */
function startOfDayMs(ms: number): number {
  const at = new Date(ms);
  return new Date(at.getFullYear(), at.getMonth(), at.getDate()).getTime();
}

/** yyyy-MM-DD → 当天零点的毫秒（本地时区；直接 new Date(字符串) 会按 UTC 解析，差出时区偏移） */
export function dayStart(date: string): number {
  const [year, month, day] = date.split('-').map(Number);
  return new Date(year ?? 1970, (month ?? 1) - 1, day ?? 1).getTime();
}

// ==================== 月历网格 ====================

/** 月历的一格：当月某天（或该月场次的合计口径） */
export interface MonthGridCell {
  /** yyyy-MM-DD */
  date: string;
  /** 几号（月内日号） */
  dayOfMonth: number;
  /** 当天场次数 */
  count: number;
  /** 当天时长合计（毫秒） */
  durationMs: number;
  /** 是否今天 */
  isToday: boolean;
}

/** 月历的一周（行）：周一到周日 7 格，落在当月之外的日子为 null（不画） */
export interface MonthGridWeek {
  days: (MonthGridCell | null)[];
}

/**
 * 某个月的月历网格：按自然周排成行、周一起始，只画当月的日子。当天的
 * 场次数与时长来自按日桶（与热力图同一份数据），没有场次的天也要画格子
 * （日号要显示），只是 count 为 0。
 */
export function buildMonthGrid(
  dayList: readonly HeatmapDay[],
  year: number,
  /** 1–12 月 */
  month: number,
  nowMs: number,
): MonthGridWeek[] {
  const today = startOfDayMs(nowMs);
  const byDate = new Map<string, HeatmapDay>();
  for (const day of dayList) byDate.set(day.date, day);

  const firstOf = new Date(year, month - 1, 1);
  const daysInMonth = new Date(year, month, 0).getDate();
  // 1 号所在周的周一作为网格起点（(getDay()+6)%7 把周日 0 挪到周一一侧）
  const gridStart = firstOf.getTime() - ((firstOf.getDay() + 6) % 7) * DAY_MS;

  const weeks: MonthGridWeek[] = [];
  let cursor = gridStart;
  while (cursor <= firstOf.getTime() + (daysInMonth - 1) * DAY_MS) {
    const days: (MonthGridCell | null)[] = [];
    for (let offset = 0; offset < 7; offset += 1) {
      const dayMs = cursor + offset * DAY_MS;
      const at = new Date(dayMs);
      if (at.getMonth() !== month - 1 || at.getFullYear() !== year) {
        days.push(null);
        continue;
      }
      const date = formatDateYMD(dayMs);
      const bucket = byDate.get(date);
      days.push({
        date,
        dayOfMonth: at.getDate(),
        count: bucket?.count ?? 0,
        durationMs: bucket?.durationMs ?? 0,
        isToday: dayMs === today,
      });
    }
    weeks.push({ days });
    cursor += 7 * DAY_MS;
  }
  return weeks;
}
