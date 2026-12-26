<!-- TTS 队列状态：出声中句数 / 已静默秒数 / 合成失败计数三胶囊。
     静默口径与警戒线见 useTtsQueueStatus（约 2.5s 正常句间节奏，>3s 警戒） -->
<script setup lang="ts">
import { computed } from 'vue';
import {
  NORMAL_GAP_MS,
  WARN_GAP_MS,
  useTtsQueueStatus,
} from '@/composables/live/useTtsQueueStatus';

const { queueStatus, warning } = useTtsQueueStatus();

const gapLabel = computed(() => {
  const gapMs = queueStatus.value.gapMs;
  if (gapMs === null) return '—';
  return `${(gapMs / 1000).toFixed(1)}s`;
});

const gapTitle = computed(
  () =>
    `距上一句播完的秒数（出声中时为 0s；约 ${NORMAL_GAP_MS / 1000}s 属正常句间节奏，超 ${WARN_GAP_MS / 1000}s 转警戒色）`,
);
</script>

<template>
  <div class="tts-queue-status" :class="{ 'is-warning': warning }" role="status">
    <span class="group-cap">语音</span>
    <span class="pill mono" title="正在出声、还没播完的句子数（大于 0 表示此刻正在说话）">
      <span class="pill-label">出声中</span>{{ queueStatus.inFlightCount }} 句
    </span>
    <span class="pill mono" :title="gapTitle">
      <span class="pill-label">已静默</span>{{ gapLabel }}
    </span>
    <span
      class="pill mono"
      title="近期合成失败的句子数（滚动近期事件窗口，非整场累计；被高优先级打断丢弃的不算）"
    >
      <span class="pill-label">合成失败</span>{{ queueStatus.failureCount }}
    </span>
    <span v-if="warning" class="warn-text">静默超 3 秒，语音合成可能跟不上</span>
  </div>
</template>

<style scoped>
.tts-queue-status {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}

.pill {
  display: inline-flex;
  align-items: baseline;
  gap: 4px;
  padding: 2px 10px;
  border-radius: 999px;
  border: 1px solid var(--border-color);
  font-size: 12px;
  color: var(--text-primary);
  background: var(--bg-card);
}

.pill-label {
  font-size: 11px;
  color: var(--text-secondary);
}

/* 组帽：标注胶囊组归属（这组是语音/TTS 指标），样式对齐计分板条的组名 */
.group-cap {
  font-size: 10px;
  color: var(--text-placeholder);
}

/* 警戒态：静默过线，胶囊与文案同切警戒色（琥珀警示族） */
.is-warning .pill {
  border-color: var(--color-warning, #e6a23c);
  color: var(--color-warning, #e6a23c);
}

.warn-text {
  font-size: 12px;
  font-weight: 600;
  color: var(--color-warning, #e6a23c);
}
</style>
