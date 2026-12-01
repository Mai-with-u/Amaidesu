<!--
  游戏 Agent 工作文档状态条（直播控制台，纯只读观察者——只读快照，无任何写操作）

  一行常驻条，只装"要持续瞄"的东西：在等主播定夺的升级上报、进行中的委派任务
  （并入原任务卡条：单任务就地给取消钮，多任务进浮层）、待办进度与当前项、工作
  笔记最近改写状态。详细内容（笔记全文/上报历史/钉住规矩）点右侧按钮在浮层里看。
  数据由父组件经 useAgentMemo 注入；本组件不含任何拉取与轮询。
-->
<script setup lang="ts">
import { computed } from 'vue';
import { ElButton } from 'element-plus';

import { formatTimeHM } from '@/utils/format';
import type { AgentMemoResponse, TaskCard } from '@/types';

const props = defineProps<{
  memo: AgentMemoResponse | null;
  runningTasks: TaskCard[];
  overlayOpen: boolean;
}>();

const emit = defineEmits<{
  'toggle-overlay': [];
  'cancel-task': [task: TaskCard];
}>();

/** 待办进度与当前项（进行中那条；没有进行中的取第一条未完成） */
const todoProgress = computed(() => {
  const todos = props.memo?.todos;
  if (!todos || todos.length === 0) return null;
  const done = todos.filter(todo => todo.status === 'done').length;
  const current = (
    todos.find(todo => todo.status === 'in_progress') ?? todos.find(todo => todo.status !== 'done')
  )?.content;
  return { total: todos.length, done, current: current ?? null };
});

const allDone = computed(() => {
  const todos = props.memo?.todos;
  return !!todos && todos.length > 0 && todos.every(todo => todo.status === 'done');
});

/** 笔记条状态文案：区分"上一场留下未改写"与"本场改写 N 次 + 最近改写时刻" */
const notebookLabel = computed(() => {
  const memo = props.memo;
  if (!memo || !memo.notebook) return null;
  if (memo.notebook_from_last_session) return '笔记 记于上一场';
  const count = memo.notebook_write_count ?? 0;
  const atMs = memo.notebook_updated_at_ms ?? 0;
  if (count > 0 && atMs > 0) return `笔记 ${formatTimeHM(atMs)} 改×${count}`;
  return '笔记';
});
</script>

<template>
  <div class="memo-strip">
    <template v-if="memo">
      <button
        v-if="memo.pending_escalation"
        type="button"
        class="memo-strip-escalation"
        :title="memo.pending_escalation.content"
        @click="emit('toggle-overlay')"
      >
        ▲ 等主播定夺
      </button>
      <span v-if="runningTasks.length > 0" class="memo-strip-task">
        <template v-if="runningTasks.length === 1">
          <span class="memo-strip-task-text" :title="runningTasks[0].instruction">
            {{ runningTasks[0].instruction || runningTasks[0].task_id }}
          </span>
          <ElButton
            size="small"
            type="danger"
            plain
            class="memo-strip-cancel"
            @click="emit('cancel-task', runningTasks[0])"
          >
            取消
          </ElButton>
        </template>
        <span v-else class="memo-strip-task-text">{{ runningTasks.length }} 个任务进行中</span>
      </span>
      <span v-if="todoProgress" class="memo-strip-todo">
        <span class="memo-strip-todo-count">
          {{
            allDone
              ? `待办 ${todoProgress.done}/${todoProgress.total} 全完成`
              : `待办 ${todoProgress.done}/${todoProgress.total}`
          }}
        </span>
        <span
          v-if="todoProgress.current"
          class="memo-strip-todo-current"
          :title="todoProgress.current"
        >
          {{ todoProgress.current }}
        </span>
      </span>
      <span v-if="notebookLabel" class="memo-strip-notebook">{{ notebookLabel }}</span>
    </template>
    <span v-else class="memo-strip-empty">工作文档暂无快照</span>
    <span class="memo-strip-spacer"></span>
    <ElButton size="small" text class="memo-strip-toggle" @click="emit('toggle-overlay')">
      {{ overlayOpen ? '收起工作文档 ▾' : '工作文档 ▸' }}
    </ElButton>
  </div>
</template>

<style scoped>
.memo-strip {
  display: flex;
  align-items: center;
  gap: 12px;
  height: 32px;
  padding: 0 8px;
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-md);
  background: var(--bg-card);
  font-size: 12px;
  min-width: 0;
}

/* 各段单独截断：优先级高的段（等定夺/任务）不被后面的长文本挤掉 */
.memo-strip > * {
  flex: none;
  min-width: 0;
}
.memo-strip-spacer {
  flex: 1 1 0;
  min-width: 4px;
}

.memo-strip-escalation {
  flex: none;
  border: 1px solid var(--el-color-danger);
  border-radius: 999px;
  padding: 1px 10px;
  background: transparent;
  color: var(--el-color-danger);
  font-size: 12px;
  cursor: pointer;
  max-width: 140px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.memo-strip-escalation:hover {
  background: var(--el-color-danger-light-9);
}

.memo-strip-task {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.memo-strip-task-text {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--el-text-color-primary);
  max-width: 34ch;
}
.memo-strip-cancel {
  flex: none;
  height: 20px;
  padding: 0 8px;
}

.memo-strip-todo {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.memo-strip-todo-count {
  flex: none;
  color: var(--el-text-color-secondary);
}
.memo-strip-todo-current {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--el-text-color-primary);
  max-width: 30ch;
}

.memo-strip-notebook {
  flex: none;
  color: var(--el-text-color-secondary);
  max-width: 24ch;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.memo-strip-empty {
  color: var(--el-text-color-placeholder);
}

.memo-strip-toggle {
  flex: none;
  color: var(--el-text-color-secondary);
}
.memo-strip-toggle:hover {
  color: var(--el-text-color-primary);
}
</style>
