<!-- framework_delegate 专用卡面（主播 Agent 派活给游戏 Agent）：徽标改已受理/
     已排队，头行尾缀目标 Agent（游戏色），正文为指令与执行方复述（均 2 行钳制
     + 合并展开开关），排队时一行小字说明（全文在载荷区）。
     解析守卫在注册表 match：失败卡与指令/受理态缺失的旧事件走通用卡面 -->
<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue';
import { frameworkDelegateSummary } from '@/utils/liveTools';
import type { FrameworkDelegateSummary } from '@/utils/liveTools';
import { useTimelineCardHost } from '../context';
import type { CardProps } from '../registry';
import ToolCardShell from './ToolCardShell.vue';

const props = defineProps<CardProps>();

const host = useTimelineCardHost();

/** 卡面取值：能进本卡面即 match 已判定指令非空且受理态成立 */
const delegate = computed<FrameworkDelegateSummary>(() =>
  frameworkDelegateSummary(props.entry.detail?.args, props.entry.detail?.result),
);

/** 状态徽标：排队优先于受理（排队必然也受理了，"已排队 · 第 N 位"信息量更大） */
const delegateBadge = computed(() => {
  const s = delegate.value;
  if (s.queued) {
    return {
      label: s.queuePosition != null ? `已排队 · 第 ${s.queuePosition} 位` : '已排队',
      success: true,
    };
  }
  return { label: '已受理', success: true };
});

// 指令/复述两行共用一个展开开关：两行是对照阅读的关系，合并开关一次放开
// 双行钳制；行数未超 2 行时不渲染入口（渲染后按实际溢出量测）
const delegateExpanded = ref(false);
const delegateOverflow = ref(false);
/** 钳制行元素（指令行 + 复述行）：函数式 ref 收集，溢出量测用；卸载回调入参为 null 时跳过 */
const delegateLinesEl = ref<HTMLElement[]>([]);

function setDelegateLineEl(el: unknown): void {
  if (el instanceof HTMLElement && !delegateLinesEl.value.includes(el)) {
    delegateLinesEl.value.push(el);
  }
}

function measureDelegateOverflow(): void {
  delegateOverflow.value = delegateLinesEl.value.some(
    el => el != null && el.scrollHeight > el.clientHeight + 1,
  );
}

function toggleDelegateExpand(): void {
  delegateExpanded.value = !delegateExpanded.value;
}

// 溢出量测依赖钳制样式已生效：挂载后与摘要变化（受理结果异步补齐 own_words 等）后各测一次
onMounted(() => nextTick(measureDelegateOverflow));
watch(delegate, () => {
  delegateExpanded.value = false;
  delegateLinesEl.value = [];
  nextTick(measureDelegateOverflow);
});
</script>

<template>
  <ToolCardShell :entry="entry" :now-ms="nowMs" :default-badge="false" :default-source="false">
    <!-- 状态徽标：已受理 / 已排队 · 第 N 位（绿色成功样式） -->
    <template #head-extra>
      <span v-if="!host.compact" class="act-badge is-success-badge">
        {{ delegateBadge.label }}
      </span>
      <!-- 来源徽标换成目标 Agent（游戏色） -->
      <span class="act-source is-delegate-target" :title="delegate.targetAgent">
        → {{ delegate.targetAgent || '游戏 Agent' }}
      </span>
    </template>
    <!-- 正文：指令行默认展开（2 行钳制 + 展开全文），
         执行方复述与指令字面不同才渲染；排队时一行小字说明（全文在载荷区） -->
    <div class="delegate-body">
      <p
        :ref="el => setDelegateLineEl(el)"
        class="delegate-line"
        :class="{ 'is-clamped': !delegateExpanded }"
      >
        <span class="delegate-label">指令：</span
        ><span class="delegate-text">{{ delegate.instruction }}</span>
      </p>
      <p
        v-if="delegate.ownWords"
        :ref="el => setDelegateLineEl(el)"
        class="delegate-line"
        :class="{ 'is-clamped': !delegateExpanded }"
      >
        <span class="delegate-label">复述：</span
        ><span class="delegate-text">{{ delegate.ownWords }}</span>
      </p>
      <button
        v-if="delegateOverflow"
        type="button"
        class="delegate-toggle"
        :title="delegateExpanded ? '收起' : '展开全文'"
        @click.stop="toggleDelegateExpand"
      >
        {{ delegateExpanded ? '收起 ▴' : '展开 ▾' }}
      </button>
      <p v-if="delegate.queued && delegate.queueNote" class="delegate-queue-note">
        {{ delegate.queueNote }}
      </p>
    </div>
  </ToolCardShell>
</template>

<style scoped>
/* 指令/复述行自动换行，收起时 2 行钳制，
   展开开关放开钳制；排队说明单行截断（全文在载荷区） */
.delegate-body {
  margin-top: 4px;
  min-width: 0;
}
.delegate-line {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-primary);
  word-break: break-word;
}
.delegate-line.is-clamped {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.delegate-label {
  color: var(--text-secondary);
}
.delegate-toggle {
  display: block;
  padding: 0;
  border: none;
  background: none;
  font: inherit;
  font-size: 11px;
  color: var(--text-secondary);
  text-align: left;
  cursor: pointer;
  user-select: none;
}
.delegate-toggle:hover {
  color: var(--text-primary);
}
.delegate-queue-note {
  margin: 2px 0 0;
  font-size: 11px;
  line-height: 1.5;
  color: var(--text-secondary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
/* 目标 Agent 徽标：沿用 act-source 形状，文字与描边换游戏色（跨轨去向一眼可辨） */
.act-source.is-delegate-target {
  color: var(--color-game);
  border-color: var(--color-game-bg);
  max-width: 24ch;
  overflow: hidden;
  text-overflow: ellipsis;
}
</style>
