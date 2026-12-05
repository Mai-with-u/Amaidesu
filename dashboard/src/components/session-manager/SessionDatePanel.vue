<!--
  场次管理页左栏顶部的日期视图块：日历与按开播日热力图两个页签 + 底部统计行。

  数据全部来自未筛选汇总端点（不随清单筛选与翻页变）；点日历或热力图里有
  场次的格子按那天的开播日期筛清单，再点一次取消（判定逻辑沿用 utils 的
  buildMonthGrid / buildHeatmapFromDays，本组件只做装配）。
-->
<template>
  <aside class="session-date-panel" aria-label="场次日期视图">
    <header class="date-head">
      <div class="date-tabs" role="tablist">
        <button
          type="button"
          class="date-tab"
          :class="{ 'is-active': view === 'calendar' }"
          role="tab"
          :aria-selected="view === 'calendar'"
          @click="view = 'calendar'"
        >
          日历
        </button>
        <button
          type="button"
          class="date-tab"
          :class="{ 'is-active': view === 'heatmap' }"
          role="tab"
          :aria-selected="view === 'heatmap'"
          @click="view = 'heatmap'"
        >
          热力图
        </button>
      </div>
      <button type="button" class="date-collapse" @click="collapsed = !collapsed">
        {{ collapsed ? '展开' : '收起' }}
      </button>
    </header>

    <div v-show="!collapsed" class="date-body">
      <!-- 日历视图：月历网格，‹ › 翻月（› 不超过当前月） -->
      <template v-if="view === 'calendar'">
        <div class="cal-nav">
          <button type="button" class="cal-nav-btn" aria-label="上一个月" @click="prevMonth">
            ‹
          </button>
          <span class="cal-month">{{ viewYear }} 年 {{ viewMonth }} 月</span>
          <button
            type="button"
            class="cal-nav-btn"
            aria-label="下一个月"
            :disabled="nextDisabled"
            @click="nextMonth"
          >
            ›
          </button>
        </div>
        <div class="cal-grid" role="grid" aria-label="按开播日的月历">
          <span
            v-for="name in CALENDAR_WEEKDAYS"
            :key="name"
            class="cal-weekday"
            aria-hidden="true"
          >
            {{ name }}
          </span>
          <el-tooltip
            v-for="(cell, index) in monthGrid.flatMap(week => week.days)"
            :key="cell?.date ?? index"
            :content="dayTip(cell)"
            placement="top"
            :disabled="!cell || cell.count === 0"
          >
            <span
              class="cal-cell"
              :class="{
                'is-empty': !cell,
                'is-today': cell?.isToday,
                'is-selected': cell != null && cell.date === selectedDate,
                'is-clickable': cell != null && cell.count > 0,
              }"
              @click="pickCell(cell)"
            >
              <template v-if="cell">
                <span class="cal-day">{{ cell.dayOfMonth }}</span>
                <span v-if="cell.count > 0" class="cal-duration mono">
                  {{ dayDurationText(cell.durationMs) }}
                </span>
              </template>
            </span>
          </el-tooltip>
        </div>
      </template>

      <!-- 热力图视图：按开播日铺格子，深浅按当天总时长分档 -->
      <div v-else class="heat-block">
        <div class="heat-head">
          <span class="heat-note">近 {{ heatmap.weeks.length }} 周</span>
        </div>
        <div class="heat-body">
          <div class="heat-weekdays" aria-hidden="true">
            <span>一</span>
            <span>三</span>
            <span>五</span>
          </div>
          <div ref="heatScrollEl" class="heat-scroll">
            <div class="heat-grid">
              <div
                v-for="week in heatmap.weeks"
                :key="week.days[0]?.date ?? week.monthLabel"
                class="heat-week"
              >
                <span class="heat-month">{{ week.monthLabel }}</span>
                <el-tooltip
                  v-for="(day, dayIndex) in week.days"
                  :key="dayIndex"
                  :content="dayTip(day)"
                  placement="top"
                  :disabled="!day"
                >
                  <span
                    class="heat-cell"
                    :class="[`lv${heatmapLevel(day)}`, { 'is-blank': !day }]"
                    @click="pickHeatCell(day)"
                  />
                </el-tooltip>
              </div>
            </div>
          </div>
        </div>
        <div class="heat-legend">
          <span>短</span>
          <span class="heat-cell lv0" /><span class="heat-cell lv1" /><span
            class="heat-cell lv2"
          /><span class="heat-cell lv3" /><span class="heat-cell lv4" />
          <span>长</span>
        </div>
      </div>
    </div>

    <!-- 统计行：未筛选汇总（全集口径），折叠时也保留，收起后仍是这一块的一行摘要 -->
    <p class="date-stats">{{ statsLine }}</p>
  </aside>
</template>

<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue';
import {
  buildHeatmapFromDays,
  buildMonthGrid,
  heatmapLevel,
  type HeatmapDay,
  type MonthGridCell,
  type SessionLedgerSummary,
} from '@/utils/sessionManager';
import { formatElapsedMs, formatNumber } from '@/utils/format';

const props = defineProps<{
  /** 按开播日的场次数与时长（同一份未筛选汇总响应） */
  dailyBuckets: HeatmapDay[];
  /** 未筛选汇总（全集口径） */
  summary: SessionLedgerSummary;
  /** 当前时刻（共享时钟，毫秒） */
  nowMs: number;
  /** 当天筛中的日期（yyyy-MM-DD）；null = 没有按天筛 */
  selectedDate: string | null;
}>();

const emit = defineEmits<{
  /** 点有场次的格子：按那天筛（父级管再点取消） */
  pickDay: [date: string];
}>();

/** 页签的两个视图，默认日历 */
const view = ref<'calendar' | 'heatmap'>('calendar');
/** 主体收起（日历与热力图一起收，统计行保留） */
const collapsed = ref(false);

// -------------------- 日历视图 --------------------

/** 日历表头：周一起始 */
const CALENDAR_WEEKDAYS = ['一', '二', '三', '四', '五', '六', '日'] as const;

/** 日历正在看的月份；初始为当前月（nowMs 在挂载时取一次即可） */
const initial = new Date(props.nowMs);
const viewYear = ref(initial.getFullYear());
const viewMonth = ref(initial.getMonth() + 1);

/** › 不允许翻过当前月 */
const nextDisabled = computed(() => {
  const now = new Date(props.nowMs);
  return (
    viewYear.value > now.getFullYear() ||
    (viewYear.value === now.getFullYear() && viewMonth.value >= now.getMonth() + 1)
  );
});

function prevMonth(): void {
  if (viewMonth.value === 1) {
    viewYear.value -= 1;
    viewMonth.value = 12;
  } else {
    viewMonth.value -= 1;
  }
}

function nextMonth(): void {
  if (nextDisabled.value) return;
  if (viewMonth.value === 12) {
    viewYear.value += 1;
    viewMonth.value = 1;
  } else {
    viewMonth.value += 1;
  }
}

const monthGrid = computed(() =>
  buildMonthGrid(props.dailyBuckets, viewYear.value, viewMonth.value, props.nowMs),
);

/** 日历格子的当天总时长：时:分（秒对"哪天播了多久"没有读的价值） */
function dayDurationText(ms: number): string {
  const totalMin = Math.round(ms / 60_000);
  const hours = Math.floor(totalMin / 60);
  return `${hours}:${String(totalMin % 60).padStart(2, '0')}`;
}

/** 悬停提示与热力图同一口径：yyyy-MM-DD：N 场 · 时长；没播不给提示 */
function dayTip(day: MonthGridCell | HeatmapDay | null): string {
  if (!day || day.count === 0) return '';
  return `${day.date}：${day.count} 场 · ${formatElapsedMs(day.durationMs, { alwaysHours: true })}`;
}

/** 点有场次的日历格子：按那天筛 */
function pickCell(cell: MonthGridCell | null): void {
  if (!cell || cell.count === 0) return;
  emit('pickDay', cell.date);
}

// -------------------- 热力图视图 --------------------

const heatmap = computed(() => buildHeatmapFromDays(props.dailyBuckets, props.nowMs));

/** 热力图横向滚动容器（数据铺在右端，窗口只装得下一部分） */
const heatScrollEl = ref<HTMLElement | null>(null);

/**
 * 打开热力图或数据到位后把滚动锚到最右端：最近的周是常看的信息，
 * 6 月起的空格子没人想先看（与 GitLab 的贡献图同一定位习惯）。
 */
function anchorHeatmapToRecent(): void {
  if (view.value !== 'heatmap' || collapsed.value) return;
  void nextTick(() => {
    const el = heatScrollEl.value;
    if (el) el.scrollLeft = el.scrollWidth;
  });
}

watch([view, collapsed, () => props.dailyBuckets.length], anchorHeatmapToRecent);

function pickHeatCell(day: HeatmapDay | null): void {
  if (!day || day.count === 0) return;
  emit('pickDay', day.date);
}

// -------------------- 统计行 --------------------

/** 未筛选汇总拼成一行：N 场 · 总 X · 均 X · 最长 X · 消息 N · 正式 N · 彩排 N */
const statsLine = computed(() => {
  const s = props.summary;
  const duration = (ms: number): string => formatElapsedMs(ms, { alwaysHours: true });
  return (
    `${s.count} 场 · 总 ${duration(s.totalDurationMs)} · 均 ${duration(s.averageDurationMs)}` +
    ` · 最长 ${duration(s.longestDurationMs)} · 消息 ${formatNumber(s.messageTotal)}` +
    ` · 正式 ${s.kindCounts.live} · 彩排 ${s.kindCounts.rehearsal}`
  );
});
</script>

<style scoped>
.session-date-panel {
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-lg);
  background: var(--bg-card);
  padding: 8px 12px 10px;
}

.date-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.date-tabs {
  display: flex;
  gap: 4px;
}

.date-tab {
  border: none;
  background: none;
  padding: 2px 8px;
  border-radius: var(--radius-sm);
  font-size: 12px;
  color: var(--text-secondary);
  cursor: pointer;
}

.date-tab:hover {
  color: var(--color-primary);
}

.date-tab.is-active {
  background: var(--bg-active);
  color: var(--color-primary);
  font-weight: 600;
}

.date-collapse {
  border: none;
  background: none;
  padding: 2px 4px;
  font-size: 12px;
  color: var(--text-placeholder);
  cursor: pointer;
}

.date-collapse:hover {
  color: var(--color-primary);
}

.date-body {
  margin-top: 6px;
}

/* 窄屏（左栏变全宽）下内容不无限拉伸 */
@media (max-width: 1179px) {
  .session-date-panel {
    max-width: 400px;
  }
}

/* ---- 日历 ---- */

.cal-nav {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  margin-bottom: 6px;
}

.cal-month {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
  min-width: 96px;
  text-align: center;
}

.cal-nav-btn {
  border: none;
  background: none;
  padding: 0 6px;
  font-size: 14px;
  line-height: 1;
  color: var(--text-secondary);
  cursor: pointer;
}

.cal-nav-btn:hover:not(:disabled) {
  color: var(--color-primary);
}

.cal-nav-btn:disabled {
  color: var(--text-placeholder);
  cursor: default;
}

.cal-grid {
  display: grid;
  grid-template-columns: repeat(7, 1fr);
  gap: 2px;
}

.cal-weekday {
  font-size: 10px;
  color: var(--text-placeholder);
  text-align: center;
}

.cal-cell {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  min-height: 34px;
  padding: 2px 0;
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
}

.cal-cell.is-empty {
  min-height: 0;
}

.cal-day {
  font-size: 11px;
  line-height: 1.3;
  color: var(--text-primary);
}

/* 当天总时长：mono 小字，一眼看到"那天播了多久" */
.cal-duration {
  font-size: 9px;
  line-height: 1.3;
  color: var(--text-secondary);
}

.cal-cell.is-clickable {
  cursor: pointer;
}

.cal-cell.is-clickable:hover {
  background: var(--bg-hover);
}

/* 今天描边、当天筛中的格子描边加粗（两者叠加时以选中为准更醒目） */
.cal-cell.is-today {
  border-color: var(--border-color);
}

.cal-cell.is-selected {
  border-color: var(--color-primary);
  background: var(--bg-active);
}

/* ---- 热力图 ---- */

.heat-head {
  margin-bottom: 6px;
}

.heat-note {
  font-size: 11px;
  color: var(--text-placeholder);
}

.heat-body {
  display: flex;
  align-items: flex-start;
  gap: 4px;
}

.heat-weekdays {
  display: grid;
  grid-template-rows: repeat(7, 11px);
  gap: 3px;
  padding-top: 14px;
  flex-shrink: 0;
}

.heat-weekdays span {
  font-size: 9px;
  line-height: 11px;
  color: var(--text-placeholder);
  text-align: right;
  width: 10px;
}

.heat-scroll {
  overflow-x: auto;
  overflow-y: hidden;
  padding-bottom: 2px;
}

.heat-grid {
  display: flex;
  align-items: flex-start;
  gap: 3px;
}

/* 一列一周：顶上月份标签，下面周一到周日七格。
   列宽固定 11px，月份标签允许溢出到右边的空标签位 */
.heat-week {
  display: flex;
  flex-direction: column;
  gap: 3px;
  flex: 0 0 11px;
  min-width: 0;
}

.heat-month {
  height: 14px;
  line-height: 14px;
  font-size: 9px;
  color: var(--text-placeholder);
  white-space: nowrap;
  overflow: visible;
}

.heat-cell {
  width: 11px;
  height: 11px;
  border-radius: 2px;
  background: var(--bg-hover);
}

/* 有场次的格子才可点（点了按那天筛）：悬停描边提示 */
.heat-grid .heat-cell:not(.is-blank) {
  cursor: pointer;
}

.heat-grid .heat-cell:not(.is-blank):hover {
  outline: 1px solid var(--color-primary);
}

.heat-cell.lv1 {
  background: var(--color-primary);
  opacity: 0.38;
}

.heat-cell.lv2 {
  background: var(--color-primary);
  opacity: 0.62;
}

.heat-cell.lv3 {
  background: var(--color-primary);
  opacity: 0.85;
}

.heat-cell.lv4 {
  background: var(--color-primary);
}

.heat-cell.is-blank {
  background: transparent;
}

.heat-legend {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 3px;
  margin-top: 6px;
  font-size: 10px;
  color: var(--text-placeholder);
}

.heat-legend .heat-cell {
  width: 9px;
  height: 9px;
}

/* ---- 统计行 ---- */

.date-stats {
  margin: 8px 0 0;
  font-size: 11px;
  line-height: 1.6;
  color: var(--text-secondary);
}
</style>
