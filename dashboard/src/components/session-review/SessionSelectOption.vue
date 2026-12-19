<!--
  SessionSelectOption - 场次复盘页选场下拉的单个选项内容

  两行制：第一行开播时间 + 彩排标注 + 标题 + 进行中标注（与 useSessionSelection
  的 sessionLabel 同一口径）；第二行"这场发生了什么"（运营备注优先、模型概览
  兜底，取 sessionSummary；两者皆空不渲染该行）。第二行最多两行钳制，第一行
  单行省略——选项高度随内容增长，保证概览可读而不是被省略号吞掉。
-->
<template>
  <div class="session-select-option">
    <div class="session-select-option-line1">{{ sessionLabel(item) }}</div>
    <div v-if="overviewText" class="session-select-option-line2">{{ overviewText }}</div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue';
import { sessionLabel } from '@/composables/session-review/useSessionSelection';
import type { LiveSessionItem } from '@/types';
import { sessionSummary } from '@/utils/sessionManager';

const props = defineProps<{
  /** 场次条目（下拉数据源的单项） */
  item: LiveSessionItem;
}>();

/** 第二行文案：运营备注优先、模型概览兜底，双空返回空串（该行不渲染） */
const overviewText = computed(() => sessionSummary(props.item).text);
</script>

<style scoped>
/* 第一行单行省略：超长标题不换行，避免把选项撑成多屏 */
.session-select-option-line1 {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* 第二行最多两行钳制：概览保住前两行可读，超出部分截断 */
.session-select-option-line2 {
  margin-top: 2px;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  font-size: 12px;
  color: var(--text-secondary);
  word-break: break-all;
}
</style>
