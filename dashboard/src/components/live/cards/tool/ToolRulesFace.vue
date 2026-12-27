<!-- minecraft_rules 专用卡面（钉住规矩槽）：头行跟操作摘要短编号（钉住 P3 /
     解除 P2 / 查看了规矩 · N 条），正文单行操作详情（durable 语义 + 规矩全文，
     超宽截断）；list 操作只看头行摘要，无正文。compact（观众视角）不渲染正文。
     解析守卫在注册表 match：失败卡与解析不出操作回执的事件走通用卡面 -->
<script setup lang="ts">
import { computed } from 'vue';
import { rulesActionSummary } from '@/utils/liveTools';
import type { RulesActionSummary } from '@/utils/liveTools';
import { useTimelineCardHost } from '../context';
import type { CardProps } from '../registry';
import ToolCardShell from './ToolCardShell.vue';

const props = defineProps<CardProps>();

const host = useTimelineCardHost();

/** 卡面取值：能进本卡面即 match 已判定操作回执可解析（add/remove/list 三态之一） */
const rules = computed<RulesActionSummary>(
  () => rulesActionSummary(props.entry.detail?.args, props.entry.detail?.result)!,
);
</script>

<template>
  <ToolCardShell :entry="entry" :now-ms="nowMs">
    <!-- 头行操作摘要短编号，与徽标同一 compact 口径（观众视角不渲染） -->
    <template #head-extra>
      <span v-if="!host.compact" class="workdoc-summary">{{ rules.headline }}</span>
    </template>
    <!-- 正文：单行操作详情；list 操作只看头行摘要（ruleText 为空），无正文 -->
    <div v-if="!host.compact && rules.ruleText" class="workdoc-body">
      <p class="rules-line">
        <span v-if="rules.durableLabel" class="rules-durable">{{ rules.durableLabel }}</span>
        <span class="rules-text">{{ rules.ruleText }}</span>
      </p>
    </div>
  </ToolCardShell>
</template>

<style scoped>
.rules-line {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-primary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.rules-durable {
  margin-right: 6px;
  font-size: 11px;
  color: var(--text-secondary);
}
</style>

<style scoped src="./toolWorkdoc.css"></style>
