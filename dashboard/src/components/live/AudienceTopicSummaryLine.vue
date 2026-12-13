<!-- 直播控制台"观众在聊什么"话题行：环节横幅下方一行，展示当前场次最新一条
     观众话题摘要（后台维护器每约 60 秒生成，经 WS 事件实时刷新；挂载时 REST
     回填首屏）。仅当前场次直播中渲染（live=false 整行隐藏，同 RundownSlate 的
     可见性行为）；摘要为空或尚未生成时显示空态文案。 -->
<script setup lang="ts">
import { onMounted } from 'vue';
import { useAudienceTopicSummary } from '@/composables/live/useAudienceTopicSummary';
import { formatTimeHMS } from '@/utils/format';

defineProps({
  /** 是否处于当前场次直播中（回看历史场次/无直播时整行隐藏） */
  live: { type: Boolean, default: false },
});

const { summary, loadLatest } = useAudienceTopicSummary();

// 挂载回填一次首屏：WS 事件缓冲是进程内有界窗口，页面刷新后的最新摘要只能从 REST 拿
onMounted(() => {
  void loadLatest();
});
</script>

<template>
  <div v-if="live" class="topic-line" aria-label="观众话题摘要">
    <span class="topic-cap">观众在聊</span>
    <span v-if="summary && summary.text" class="topic-text" :title="summary.text">{{
      summary.text
    }}</span>
    <span v-else class="topic-empty">还没有话题摘要——观众开始聊之后每分钟左右更新一次</span>
    <span v-if="summary && summary.updatedMs" class="topic-time">
      {{ formatTimeHMS(summary.updatedMs) }}
    </span>
  </div>
</template>

<style scoped>
.topic-line {
  display: flex;
  align-items: baseline;
  gap: 8px;
  padding: 4px 12px;
  font-size: 12px;
  color: var(--text-primary);
  background: var(--bg-card);
  border: 1px solid var(--border-color);
  border-radius: 6px;
}

/* 行首口径标注（与计分板 group-cap 同款） */
.topic-cap {
  flex-shrink: 0;
  font-size: 10px;
  color: var(--text-placeholder);
}

.topic-text {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.topic-empty {
  color: var(--text-placeholder);
}

.topic-time {
  flex-shrink: 0;
  margin-left: auto;
  font-size: 11px;
  color: var(--text-secondary);
}
</style>
