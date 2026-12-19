<template>
  <section class="rv-panel" aria-label="工具调用">
    <div class="rv-panel-title">
      工具调用 <span class="tools-sub">按调用数降序 · 分侧汇总</span>
    </div>
    <p class="rv-note tools-note">
      记录源：工具注册表出口单点埋点（未知/停用/熔断短路、执行成败五条路径每条恰好
      一条记录）；拒回=未知工具名/停用/熔断撞闸三类短路；失败率超 5% 染黄、超 20% 染红。
      明细表为全场口径（后端未按侧拆工具），分侧只有汇总行。
    </p>
    <table v-if="tools.by_tool.length" class="rv-table">
      <thead>
        <tr>
          <th>工具</th>
          <th class="num">调用</th>
          <th class="num">成功</th>
          <th class="num">失败</th>
          <th class="num">拒回</th>
          <th class="num">最慢一次</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in tools.by_tool" :key="row.tool_name">
          <td>{{ row.tool_name }}</td>
          <td class="num">{{ row.total }}</td>
          <td class="num">{{ row.success_count }}</td>
          <td class="num" :class="errorCellClass(row)">{{ row.error_count }}</td>
          <td class="num" :class="{ 'num--zero': row.rejected_count === 0 }">
            {{ row.rejected_count === 0 ? '—' : row.rejected_count }}
          </td>
          <td class="num">
            {{ row.slowest_duration_ms > 0 ? formatMsAsSeconds(row.slowest_duration_ms) : '—' }}
          </td>
        </tr>
      </tbody>
    </table>
    <div v-if="tools.by_side.length" class="tools-sides">
      <span v-for="side in tools.by_side" :key="side.side" class="tools-side">
        {{ sideLabel(side.side) }} {{ side.total }} 笔 · 失败 {{ side.error_count }} · 拒回
        {{ side.rejected_count }} · 最慢 {{ formatMsAsSeconds(side.slowest_duration_ms) }}
      </span>
    </div>
    <p v-if="!tools.by_tool.length && !tools.by_side.length" class="rv-note">本场无工具调用记录</p>
    <p v-if="tools.unknown_tool_names.length" class="rv-note tools-unknown">
      模型幻觉工具名（调用被拒回）：{{ tools.unknown_tool_names.join('、') }}
    </p>
  </section>
</template>

<script setup lang="ts">
/**
 * 工具调用面板：按工具明细表（调用/成功/失败/拒回/最慢一次）+ 游戏侧/主播侧
 * 汇总行；失败行按失败率超阈染色（阈值前端常量）。委派走任务终态账目，
 * 不在此重复计。
 */
import type { ReviewToolItem } from '@/types/review';
import type { ReviewTools as ReviewToolsData } from '@/types/review';
import { formatMsAsSeconds } from '@/utils/sessionReview';
import { TOOL_FAILURE_RATE_RED, TOOL_FAILURE_RATE_YELLOW } from '@/utils/sessionReview';

defineProps<{ tools: ReviewToolsData }>();

/** 分侧标签（side 值来自后端：game / streamer） */
function sideLabel(side: string): string {
  return side === 'game' ? '游戏侧' : '主播侧';
}

/** 失败率染色：>20% 红、>5% 黄（失败 0 不染） */
function errorCellClass(row: ReviewToolItem): string {
  if (row.total <= 0 || row.error_count === 0) return '';
  const rate = row.error_count / row.total;
  if (rate > TOOL_FAILURE_RATE_RED) return 'cell-red';
  if (rate > TOOL_FAILURE_RATE_YELLOW) return 'cell-yellow';
  return '';
}
</script>

<style scoped>
.tools-sub {
  font-size: 12px;
  font-weight: 400;
  color: var(--text-secondary);
}

.tools-note {
  margin-top: 0;
}

.tools-sides {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 24px;
  margin-top: 8px;
}

.tools-side {
  font-size: 12.5px;
  color: var(--text-secondary);
}

.cell-red {
  color: var(--color-danger);
  font-weight: 600;
}

.cell-yellow {
  color: var(--color-warning);
  font-weight: 600;
}
</style>
