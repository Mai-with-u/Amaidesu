<!-- TTS 队列状态：在途句数 / 最近空窗秒 / 失败计数三胶囊。
     空窗口径与警戒线见 useTtsQueueStatus（约 2.5s 正常冲入，>3s 警戒） -->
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
    `距上一句播完的空窗：出声中时为 0s（是否出声看"在途"计数）；约 ${NORMAL_GAP_MS / 1000}s 属正常冲入动作，超过 ${WARN_GAP_MS / 1000}s 提示引擎可能欠载`,
);
</script>

<template>
  <div class="tts-queue-status" :class="{ 'is-warning': warning }" role="status">
    <span class="pill mono" title="已开始出声且未播完/未失败的发声实例数">
      <span class="pill-label">在途</span>{{ queueStatus.inFlightCount }}
    </span>
    <span class="pill mono" :title="gapTitle">
      <span class="pill-label">空窗</span>{{ gapLabel }}
    </span>
    <span class="pill mono" title="近期事件窗口内 tts.utterance.failed 计数">
      <span class="pill-label">失败</span>{{ queueStatus.failureCount }}
    </span>
    <span v-if="warning" class="warn-text">空窗超 3 秒，TTS 引擎可能欠载</span>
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

/* 警戒态：空窗过线，胶囊与文案同切警戒色（琥珀警示族） */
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
