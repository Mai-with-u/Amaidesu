<!-- 问题反馈卡（game.problem_feedback.recorded）：白底 + 警示色（橙）左边线与徽标
     ——这是运营必看的"她遇到工具或能力本身有问题"事实卡，醒目优先于融入游戏域配色。
     scoped 覆盖样式用两级类选择器（.act.xxx / .act-badge.xxx / .act-note.xxx）压过
     cards-shared.css 的全局两段类规则；来源标签不用全局 act-kind 类（泳道样式会把
     它整行隐藏），改用自有小标签样式保证泳道里也可见。正文两行各自最多 2 行截断
     （observed 可能很长，时间线不能被一张卡撑开），完整文字经 title 悬停可见；
     带记录编号时给「查看详情」跳问题反馈页那条记录 -->
<script setup lang="ts">
import { computed } from 'vue';
import { isRecord } from '@/utils/guards';
import { formatTimeHMS } from '@/utils/format';
import type { CardProps } from './registry';

const props = defineProps<CardProps>();

/** 记录编号（载荷 feedback_id，正整数才可跳转详情页；缺失/非法为 null 不出链接） */
const feedbackId = computed<number | null>(() => {
  const raw = isRecord(props.entry.detail) ? props.entry.detail.feedback_id : null;
  return typeof raw === 'number' && Number.isInteger(raw) && raw > 0 ? raw : null;
});

/** 有没有当场截图（载荷 has_snapshot） */
const hasSnapshot = computed(
  () => isRecord(props.entry.detail) && props.entry.detail.has_snapshot === true,
);
</script>

<template>
  <div class="act problem-feedback-card">
    <div class="act-head">
      <span class="pf-source">问题反馈</span>
      <span v-if="entry.badge" class="act-badge act-badge--problem">{{ entry.badge }}</span>
      <span v-if="hasSnapshot" class="pf-snapshot">有画面</span>
      <span class="grow" />
      <time class="stamp mono">{{ formatTimeHMS(entry.tsMs) }}</time>
    </div>
    <p class="act-text pf-clamp" :title="entry.text">{{ entry.text }}</p>
    <p v-if="entry.note" class="act-note pf-note pf-clamp" :title="entry.note">
      {{ entry.note }}
    </p>
    <RouterLink
      v-if="feedbackId != null"
      class="pf-link"
      :to="`/problem-feedback?selected=${feedbackId}`"
      >查看详情</RouterLink
    >
  </div>
</template>

<style scoped>
/* 白底 + 警示色左边线：通知类卡不与游戏上报（粉底）同款，用橙警示色把"出问题了"
   从一排游戏汇报里顶出来。两级类选择器压过 cards-shared.css 的全局两段类规则 */
.act.problem-feedback-card {
  background: var(--bg-card);
  border-left-color: var(--color-warning);
}
.act-badge.act-badge--problem {
  background: var(--color-warning);
  color: var(--text-inverse);
}

/* 来源标签：警示色文字 + 警示色描边小标签（不用全局 act-kind，泳道会隐藏它） */
.pf-source {
  flex-shrink: 0;
  font-size: 11px;
  color: var(--color-warning);
  border: 1px solid var(--color-warning);
  border-radius: var(--radius-sm);
  padding: 0 4px;
}

.pf-snapshot {
  flex-shrink: 0;
  font-size: 11px;
  color: var(--color-warning);
  border: 1px solid var(--color-warning);
  border-radius: var(--radius-sm);
  padding: 0 4px;
}

/* 正文/备注各最多 2 行截断，完整文字放 title 悬停可见 */
.pf-clamp {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.act-note.pf-note {
  color: var(--text-secondary);
}

.pf-link {
  display: inline-block;
  margin-top: 4px;
  font-size: 11px;
  color: var(--color-primary);
  text-decoration: none;
}
.pf-link:hover {
  text-decoration: underline;
}
</style>
