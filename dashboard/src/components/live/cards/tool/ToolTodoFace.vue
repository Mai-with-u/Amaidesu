<!-- minecraft_todo 专用卡面（待办 write）：头行跟变更摘要（完成·新增·移除计数），
     正文默认展开——条目级 diff 三组（状态变化 → 新增 → 移除），改写措辞的条目
     落成移除+新增一对，不做模糊匹配；约 10 行以上钳制 + 展开开关。
     compact（观众视角）不渲染正文。解析守卫在注册表 match：失败卡与缺 prev
     快照的历史事件走通用卡面 -->
<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue';
import { todoChangeSummary, todoWriteSummary } from '@/utils/liveTools';
import type { TodoWriteSummary } from '@/utils/liveTools';
import { useTimelineCardHost } from '../context';
import type { CardProps } from '../registry';
import ToolCardShell from './ToolCardShell.vue';

const props = defineProps<CardProps>();

const host = useTimelineCardHost();

/** 卡面取值：能进本卡面即 match 已判定 write 入参与 prev 快照齐备 */
const todo = computed<TodoWriteSummary>(
  () => todoWriteSummary(props.entry.detail?.args, props.entry.detail?.result)!,
);

// 正文的钳制/量测/展开：与 delegate 指令行同构（收起约 10 行，展开开关放开）
const todoExpanded = ref(false);
const todoOverflow = ref(false);
const todoDiffEl = ref<HTMLElement | null>(null);

function measureTodoOverflow(): void {
  const el = todoDiffEl.value;
  todoOverflow.value = el != null && el.scrollHeight > el.clientHeight + 1;
}

function toggleTodoExpand(): void {
  todoExpanded.value = !todoExpanded.value;
}

// 溢出量测依赖钳制样式已生效：挂载后与覆盖内容变化后各测一次
onMounted(() => nextTick(measureTodoOverflow));
watch(todo, () => {
  todoExpanded.value = false;
  nextTick(measureTodoOverflow);
});
</script>

<template>
  <ToolCardShell :entry="entry" :now-ms="nowMs">
    <!-- 头行变更摘要小段（完成·新增·移除计数），与徽标同一 compact 口径（观众视角不渲染） -->
    <template #head-extra>
      <span v-if="!host.compact" class="workdoc-summary">
        {{ todoChangeSummary(todo) }}
      </span>
    </template>
    <div v-if="!host.compact" class="workdoc-body">
      <div ref="todoDiffEl" class="todo-diff" :class="{ 'is-clamped': !todoExpanded }">
        <p v-for="(change, i) in todo.statusChanges" :key="`c${i}`" class="todo-change-line">
          <span class="diff-text">{{ change.content }}</span>
          <span class="todo-status-flow">{{ change.fromLabel }} → {{ change.toLabel }}</span>
        </p>
        <p v-for="(item, i) in todo.added" :key="`a${i}`" class="diff-line is-added">
          <span class="diff-mark">+</span>
          <span class="diff-text">{{ item.content }}</span>
        </p>
        <p v-for="(item, i) in todo.removed" :key="`r${i}`" class="diff-line is-removed">
          <span class="diff-mark">−</span>
          <span class="diff-text">{{ item.content }}</span>
        </p>
      </div>
      <button
        v-if="todoOverflow"
        type="button"
        class="workdoc-toggle"
        :title="todoExpanded ? '收起' : '展开全文'"
        @click.stop="toggleTodoExpand"
      >
        {{ todoExpanded ? '收起 ▴' : '展开 ▾' }}
      </button>
    </div>
  </ToolCardShell>
</template>

<style scoped>
/* 状态变化行与状态流向标注：状态变化行不带 +/- 前缀 */
.todo-change-line {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-primary);
  word-break: break-word;
  /* 与 diff 行的前缀列对齐（状态变化行不带 +/- 前缀；diff 行另有 4px 行内边距） */
  padding-left: calc(1.3ch + 6px);
}
.todo-status-flow {
  margin-left: 6px;
  color: var(--text-secondary);
  white-space: nowrap;
}
</style>

<style scoped src="./toolWorkdoc.css"></style>
