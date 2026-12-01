<!--
  场次管理页的"投入统计"抽屉：汇总统计行 + 按开播日热力图。

  数据全部来自未筛选汇总端点（不随清单筛选与翻页变）；点热力图格子按那天的
  开播日期筛清单并关掉抽屉，再点一次取消（格子的判定逻辑沿用 utils 的
  buildHeatmapFromDays 与 dayStart，本组件只做装配）。做成抽屉而不放在页面
  里，是因为顶部"需要你处理"条有几场就长多高，页面内的固定高度算不准。
-->
<template>
  <el-drawer
    :model-value="modelValue"
    title="投入统计"
    direction="rtl"
    size="460px"
    class="invest-stats"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div class="stats-row">
      <span class="stat">
        场次 <b>{{ summary.count }}</b>
      </span>
      <span class="stat">
        总时长 <b class="mono">{{ durationText(summary.totalDurationMs) }}</b>
      </span>
      <span class="stat">
        平均 <b class="mono">{{ durationText(summary.averageDurationMs) }}</b>
      </span>
      <span class="stat">
        最长 <b class="mono">{{ durationText(summary.longestDurationMs) }}</b>
      </span>
      <span class="stat">
        消息 <b>{{ formatNumber(summary.messageTotal) }}</b> 条
      </span>
      <span class="stat">
        正式 <b>{{ summary.kindCounts.live }}</b> · 彩排 <b>{{ summary.kindCounts.rehearsal }}</b>
      </span>
    </div>

    <div class="heat-block">
      <div class="heat-head">
        <span class="heat-title">按开播日</span>
        <span class="heat-note">近 {{ heatmap.weeks.length }} 周</span>
      </div>
      <div class="heat-body">
        <div class="heat-weekdays" aria-hidden="true">
          <span>一</span>
          <span>三</span>
          <span>五</span>
        </div>
        <div class="heat-scroll">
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
                  @click="pickDay(day)"
                />
              </el-tooltip>
            </div>
          </div>
        </div>
      </div>
      <div class="heat-legend">
        <span>少</span>
        <span class="heat-cell lv0" /><span class="heat-cell lv1" /><span
          class="heat-cell lv2"
        /><span class="heat-cell lv3" /><span class="heat-cell lv4" />
        <span>多</span>
      </div>
    </div>
  </el-drawer>
</template>

<script setup lang="ts">
import { computed } from 'vue';
import {
  buildHeatmapFromDays,
  heatmapLevel,
  type HeatmapDay,
  type SessionLedgerSummary,
} from '@/utils/sessionManager';
import { formatElapsedMs, formatNumber } from '@/utils/format';

const props = defineProps<{
  /** 抽屉开合（v-model） */
  modelValue: boolean;
  /** 未筛选汇总（全集口径） */
  summary: SessionLedgerSummary;
  /** 按开播日的场次数与时长（同一份汇总响应） */
  dailyBuckets: HeatmapDay[];
  /** 当前时刻（共享时钟，毫秒） */
  nowMs: number;
}>();

const emit = defineEmits<{
  'update:modelValue': [value: boolean];
  /** 点格子：按那天筛（null 不发）；已选中的同一天再点由页面取消 */
  pickDay: [date: string];
}>();

function durationText(ms: number): string {
  return formatElapsedMs(ms, { alwaysHours: true });
}

const heatmap = computed(() => buildHeatmapFromDays(props.dailyBuckets, props.nowMs));

function dayTip(day: HeatmapDay | null): string {
  if (!day) return '';
  if (day.count === 0) return `${day.date} 没播`;
  return `${day.date}：${day.count} 场 · ${formatElapsedMs(day.durationMs, { alwaysHours: true })}`;
}

/** 点有场次的格子：按那天筛清单，并关掉抽屉让人直接看到筛选结果 */
function pickDay(day: HeatmapDay | null): void {
  if (!day || day.count === 0) return;
  emit('pickDay', day.date);
  emit('update:modelValue', false);
}
</script>

<style scoped>
.stats-row {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: var(--spacing-md);
}

.stat {
  font-size: 12px;
  color: var(--text-secondary);
  white-space: nowrap;
}

.stat b {
  margin: 0 2px;
  font-size: 13px;
  color: var(--text-primary);
}

.heat-block {
  margin-top: 10px;
}

.heat-head {
  display: flex;
  align-items: baseline;
  gap: 8px;
  margin-bottom: 6px;
}

.heat-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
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
</style>
