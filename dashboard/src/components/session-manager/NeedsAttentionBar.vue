<!--
  场次管理页顶部的"需要你处理"条：列出需人工介入的场次与各自的处置动作。

  只显示、转发动作，不做判定——哪些场次需要处理由后端的
  state=needs_attention 清单给（retries_exhausted / residual 两类）。
  空态与加载态不渲染这个条子（页面层按条目有无挂载）；加载期间左栏清单头
  的"需处理 …"筛选片已在承担"还在看、不下结论"的职责。
-->
<template>
  <section class="attention-bar" aria-label="需要你处理的场次">
    <div class="attention-head">
      <span class="attention-title"> {{ titleText }} 场需要你处理 </span>
    </div>
    <ul v-if="items.length" class="attention-list">
      <li v-for="item in items" :key="item.live_session_id" class="attention-row">
        <span class="attention-when mono">{{ startedLabel(item.started_at_ms) }}</span>
        <span class="attention-kind">{{ kindLabel(item.kind) }}</span>
        <span class="attention-duration mono">{{ durationLabel(item) ?? '—' }}</span>
        <!-- 时长标签依赖 nowMs 随时钟刷新 -->
        <span class="attention-reason">
          {{ item.state === 'retries_exhausted' ? exhaustedReason(item) : residualReason }}
          <span
            v-if="item.state === 'retries_exhausted' && item.settle_failure"
            class="attention-failure"
          >
            {{ item.settle_failure }}
          </span>
        </span>
        <span class="attention-actions">
          <template v-if="item.state === 'retries_exhausted'">
            <el-button size="small" type="primary" plain @click="emit('resettle', item)">
              重新整理
            </el-button>
            <el-button size="small" @click="emit('openSettleReport')">看整理报告</el-button>
          </template>
          <template v-else>
            <el-button size="small" type="primary" plain @click="emit('discard', item)">
              收尾这场
            </el-button>
          </template>
        </span>
      </li>
    </ul>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue';
import { kindLabel, sessionDurationLabel } from '@/utils/sessionManager';
import { formatDateYMD, formatTimeHM } from '@/utils/format';
import type { LiveSessionItem } from '@/types';

const props = defineProps<{
  /** 需处理的场次（state=needs_attention 清单） */
  items: LiveSessionItem[];
  /** 当前时刻（页面注入的共享时钟，毫秒）：进行中场次的"已播"随时钟走 */
  nowMs: number;
}>();

const emit = defineEmits<{
  resettle: [item: LiveSessionItem];
  discard: [item: LiveSessionItem];
  /** 看整理报告：跳记忆账本的整理页签 */
  openSettleReport: [];
}>();

const titleText = computed(() => String(props.items.length));

/** 整理重试用尽的原因句（失败详情另有 settle_failure 单独一行） */
function exhaustedReason(item: LiveSessionItem): string {
  return `整理重试 ${item.settle_attempts} 次用尽，这一场的场次档案与承诺没有写进记忆。`;
}

/** 残留场次的原因句（异常退出留下的未结账场次） */
const residualReason = '上次异常退出留下的未结账场次，没有正常下播。';

function startedLabel(ms: number): string {
  return `${formatDateYMD(ms)} ${formatTimeHM(ms)}`;
}

function durationLabel(item: LiveSessionItem): string | null {
  return sessionDurationLabel(item, props.nowMs);
}
</script>

<style scoped>
.attention-bar {
  padding: 10px 14px;
  border: 1px solid var(--color-danger);
  border-radius: var(--radius-lg);
  background: var(--color-danger-bg);
}

.attention-head {
  margin-bottom: 2px;
}

.attention-title {
  font-size: 13px;
  font-weight: 650;
  color: var(--color-danger);
}

.attention-list {
  margin: 4px 0 0;
  padding: 0;
  list-style: none;
}

.attention-row {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 4px 10px;
  padding: 4px 0;
}

.attention-when {
  font-size: 12px;
  color: var(--text-primary);
}

.attention-kind,
.attention-duration {
  font-size: 12px;
  color: var(--text-secondary);
}

.attention-reason {
  flex: 1;
  min-width: 200px;
  font-size: 12px;
  color: var(--text-regular);
}

.attention-failure {
  display: block;
  font-size: 12px;
  color: var(--color-danger);
}

.attention-actions {
  display: flex;
  gap: 8px;
}
</style>
