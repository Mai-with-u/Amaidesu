<template>
  <section class="rv-panel" aria-label="流程单执行">
    <div class="rv-panel-title">流程单执行</div>
    <p class="rv-note table-note-top">
      实际停留为墙钟口径（含暂停）；超预计 25% 染黄、一倍染红（阈值为前端常量）；
      占全场为各环节停留占总停留之比
    </p>
    <table class="rv-table">
      <thead>
        <tr>
          <th>环节</th>
          <th>进入</th>
          <th class="num">实际停留</th>
          <th>占全场</th>
          <th class="num">预计</th>
          <th class="num">暂停</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="(seg, i) in rundown.segments" :key="i">
          <td>#{{ seg.seg_index }} {{ seg.seg_title || seg.seg_id || '（无标题）' }}</td>
          <td class="num">{{ formatTimeHMS(seg.entered_at_ms) }}</td>
          <td class="num" :class="dwellCellClass(seg)">
            {{ seg.left_at_ms === null ? '→ 收播' : formatDurationMs(seg.dwell_ms) }}
          </td>
          <td class="rundown-share">
            <span class="share-bar"><i :style="{ width: sharePct(seg) }" /></span>
            <span class="share-num num">{{ sharePct(seg) }}</span>
          </td>
          <td class="num">
            {{ seg.expected_ms === null ? '—' : formatDurationMs(seg.expected_ms) }}
          </td>
          <td class="num" :class="{ 'num--zero': seg.pause_ms === 0 }">
            {{ seg.pause_ms === 0 ? '—' : formatDurationMs(seg.pause_ms) }}
          </td>
        </tr>
      </tbody>
    </table>
    <p v-if="rundown.pause_total_ms > 0" class="rv-note">
      总暂停 {{ formatDurationMs(rundown.pause_total_ms) }}（已含在各段停留内，未从停留扣除）
    </p>
  </section>
</template>

<script setup lang="ts">
/**
 * 流程单执行面板：rundown_transitions 事实行重放为"实际停留 vs 预计"，
 * 另带"占全场"列（8px 微条 + 百分比，条色沿用 --color-rundown）呈现节奏
 * 形状——时间条面板退役后占比形状由本列承载。
 */
import type { RundownSegmentRun, SessionRundownExecutionResponse } from '@/types';
import { dwellLevel, formatDurationMs } from '@/utils/sessionReview';
import { formatTimeHMS } from '@/utils/format';

const props = defineProps<{ rundown: SessionRundownExecutionResponse }>();

/** 停留超时染色类（未封口/无预计不参与比较） */
function dwellCellClass(seg: RundownSegmentRun): string {
  const level = dwellLevel(seg.dwell_ms, seg.expected_ms, seg.left_at_ms);
  return level === 'red' ? 'dwell-red' : level === 'yellow' ? 'dwell-yellow' : '';
}

/** 各环节停留合计（占全场的分母；无数据时避免除零） */
const totalDwellMs = props.rundown.segments.reduce((sum, seg) => sum + seg.dwell_ms, 0);

/** 环节停留占比（百分比字符串，微条宽度与数字共用） */
function sharePct(seg: RundownSegmentRun): string {
  if (totalDwellMs <= 0) return '0%';
  return `${((seg.dwell_ms / totalDwellMs) * 100).toFixed(1)}%`;
}
</script>

<style scoped>
/* 口径说明贴着面板标题（其余脚注在表格下方，走共享 rv-note 的上边距） */
.table-note-top {
  margin: 0 0 10px;
}

/* 占全场列：8px 微条 + 百分比（条色沿用 --color-rundown，与时间条时代同源） */
.rundown-share {
  white-space: nowrap;
}

.share-bar {
  display: inline-block;
  vertical-align: middle;
  width: 90px;
  height: 8px;
  border-radius: 99px;
  background: var(--border-color-light);
  position: relative;
  overflow: hidden;
  margin-right: 4px;
}

.share-bar i {
  position: absolute;
  top: 0;
  bottom: 0;
  left: 0;
  background: var(--color-rundown);
  opacity: 0.55;
  border-radius: 99px;
}

.share-num {
  font-size: 12px;
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
}
</style>
