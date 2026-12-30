<template>
  <div class="heatmap">
    <div class="heatmap-head">
      <span class="heatmap-label">近 {{ items.length }} 天每日发言</span>
      <span class="heatmap-legend" aria-hidden="true">
        <span class="legend-text">少</span>
        <span class="heat-cell legend-cell" />
        <span class="heat-cell legend-cell heat-l1" />
        <span class="heat-cell legend-cell heat-l2" />
        <span class="heat-cell legend-cell heat-l3" />
        <span class="heat-cell legend-cell heat-l4" />
        <span class="legend-text">多</span>
      </span>
    </div>
    <div class="heatmap-body">
      <!-- 星期标签列：顶部偏移与月份行同高，行 1/3/5 标一/三/五（网格首行固定为周一） -->
      <div class="weekday-col" aria-hidden="true">
        <span class="weekday-offset" />
        <div class="weekday-rows">
          <span class="weekday-label" style="grid-row: 1">一</span>
          <span class="weekday-label" style="grid-row: 3">三</span>
          <span class="weekday-label" style="grid-row: 5">五</span>
        </div>
      </div>
      <div class="heatmap-right">
        <!-- 月份标签与格子网格共享同一列模板（列宽列距一致），逐月首列定位 -->
        <div class="month-row" aria-hidden="true">
          <span
            v-for="label in monthLabels"
            :key="label.col"
            class="month-label"
            :style="{ gridColumnStart: label.col }"
          >
            {{ label.text }}
          </span>
        </div>
        <!-- 7 行网格按列铺（一列一周）：首日之前的空位补齐，使每天落在自己的星期行 -->
        <div class="heatmap-grid">
          <span v-for="blank in leadingBlanks" :key="`blank-${blank}`" class="heat-cell is-blank" />
          <span
            v-for="cell in cells"
            :key="cell.day"
            class="heat-cell"
            :class="cell.level > 0 ? `heat-l${cell.level}` : undefined"
            :title="`${cell.day} · 发言 ${cell.count} 条`"
          />
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
/**
 * 观众活跃热力图（GitHub 贡献图风格）：一格 = 一天，颜色四档按当天发言条数的
 * 四分位（零档灰底）；月份标签标每月首格所在列、星期列标一/三/五（周一起始）、
 * 标签行右侧带强度图例。纯 CSS 网格渲染，不接跳转（原型）。数据由页面装配
 * （GET /viewers/{id}/activity-days 的连续序列），取不到数据时整块由页面隐藏。
 */
import { computed } from 'vue';
import type { ActivityDayPoint } from '@/types';

const props = defineProps<{ items: ActivityDayPoint[] }>();

/** 非零计数的三分位切点（按位次取值；空数据全为 0，格子全灰） */
const thresholds = computed(() => {
  const nonZero = props.items.map(point => point.count).filter(count => count > 0);
  nonZero.sort((a, b) => a - b);
  const pick = (ratio: number) =>
    nonZero.length > 0
      ? nonZero[Math.min(nonZero.length - 1, Math.floor(nonZero.length * ratio))]
      : 0;
  return { q1: pick(0.25), q2: pick(0.5), q3: pick(0.75) };
});

const cells = computed(() => {
  const { q1, q2, q3 } = thresholds.value;
  return props.items.map(point => ({
    day: point.day,
    count: point.count,
    level:
      point.count === 0
        ? 0
        : point.count <= q1
          ? 1
          : point.count <= q2
            ? 2
            : point.count <= q3
              ? 3
              : 4,
  }));
});

// 首日是星期几（0=周日）→ 周一起始网格的首列前补位：(getDay + 6) % 7
const leadingBlanks = computed(() => {
  if (props.items.length === 0) return 0;
  return (new Date(`${props.items[0].day}T00:00:00`).getDay() + 6) % 7;
});

/** 月份标签：每月首个数据格所在的列线（1 起），文本只带月份不带年份（跨年自然衔接） */
const monthLabels = computed(() => {
  const labels: Array<{ col: number; text: string }> = [];
  let lastMonth = -1;
  props.items.forEach((point, index) => {
    const month = Number(point.day.slice(5, 7));
    if (month === lastMonth) return;
    lastMonth = month;
    labels.push({
      col: Math.floor((leadingBlanks.value + index) / 7) + 1,
      text: `${month}月`,
    });
  });
  return labels;
});
</script>

<style scoped>
.heatmap {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: var(--spacing-xs);
}

.heatmap-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-md);
  width: 100%;
}

.heatmap-label {
  font-size: var(--text-xs);
  color: var(--text-placeholder);
}

/* 图例：少 → 五档小格（8px，复用档位配色） → 多 */
.heatmap-legend {
  display: flex;
  align-items: center;
  gap: 3px;
}

.legend-text {
  font-size: var(--text-xs);
  color: var(--text-placeholder);
  margin: 0 3px;
}

.legend-cell {
  width: 8px;
  height: 8px;
}

.heatmap-body {
  display: flex;
  align-items: flex-start;
  gap: var(--spacing-xs);
}

/* 星期标签列：顶部偏移与月份行同高（10px + 3px 间距），7 行与格子网格同距 */
.weekday-col {
  display: flex;
  flex-direction: column;
  gap: 3px;
  width: 16px;
}

.weekday-offset {
  height: 10px;
}

.weekday-rows {
  display: grid;
  grid-template-rows: repeat(7, 10px);
  gap: 3px;
}

.weekday-label {
  font-size: 10px;
  line-height: 10px;
  color: var(--text-placeholder);
  text-align: right;
}

.heatmap-right {
  display: flex;
  flex-direction: column;
  gap: 3px;
}

/* 月份行与格子网格同列模板（10px 列 + 3px 列距），标签按列线定位 */
.month-row {
  display: grid;
  grid-auto-flow: column;
  grid-auto-columns: 10px;
  gap: 3px;
}

.month-label {
  font-size: 10px;
  line-height: 10px;
  color: var(--text-placeholder);
  white-space: nowrap;
  overflow: hidden;
}

.heatmap-grid {
  display: grid;
  grid-template-rows: repeat(7, 10px);
  grid-auto-flow: column;
  grid-auto-columns: 10px;
  gap: 3px;
}

.heat-cell {
  width: 10px;
  height: 10px;
  border-radius: 2px;
  background: var(--bg-hover);
}

/* 四档强度：语义主色叠不同透明度，纯 CSS 不引图表库 */
.heat-l1 {
  background: var(--color-primary);
  opacity: 0.3;
}
.heat-l2 {
  background: var(--color-primary);
  opacity: 0.55;
}
.heat-l3 {
  background: var(--color-primary);
  opacity: 0.8;
}
.heat-l4 {
  background: var(--color-primary);
  opacity: 1;
}

.is-blank {
  visibility: hidden;
}
</style>
