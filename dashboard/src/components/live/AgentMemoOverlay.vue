<!--
  游戏 Agent 工作文档浮层（直播控制台，纯只读观察者——只读快照，无任何写操作）

  点状态条的"工作文档"展开，盖在时间线上、不改时间线布局；Esc 或点时间线空白处
  收起，钉住后不随点击收起。四块自上而下：在等主播定夺的告警块、进行中任务（多
  任务时取消钮收在这里）、待办（固定不随滚动）、工作笔记（可滚：括号小节分段、
  相对上次改写的新增行标记、坐标点一下复制、关键词筛行）+ 钉住规矩 + 近期上报。
  数据由父组件经 useAgentMemo 注入；本组件不含任何拉取与轮询。
-->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import { ElButton, ElInput, ElMessage } from 'element-plus';

import { lineMatchesFilter, parseNotebookLines, splitCoordinateSegments } from '@/utils/agentMemo';
import { taskStatusText } from '@/composables/useAgentTasks';
import type { AgentMemoResponse, TaskCard } from '@/types';

const props = defineProps<{
  memo: AgentMemoResponse | null;
  runningTasks: TaskCard[];
  /** 笔记里标为"最近一次改写新增"的行序号集合（useAgentMemo 算出） */
  newLineNumbers: ReadonlySet<number>;
  pinned: boolean;
}>();

const emit = defineEmits<{
  close: [];
  'toggle-pin': [];
  'cancel-task': [task: TaskCard];
}>();

/** 根元素供父组件判断点击是否落在浮层内（落在里面不收起） */
const rootEl = ref<HTMLElement | null>(null);
defineExpose({ rootEl });

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape') emit('close');
}
onMounted(() => window.addEventListener('keydown', onKeydown));
onBeforeUnmount(() => window.removeEventListener('keydown', onKeydown));

const TODO_STATUS_TEXT: Record<string, string> = {
  pending: '待办',
  in_progress: '进行中',
  done: '已完成',
};

function todoStatusText(status: string): string {
  return TODO_STATUS_TEXT[status] ?? status;
}

const todoProgressText = computed(() => {
  const todos = props.memo?.todos;
  if (!todos || todos.length === 0) return '';
  const done = todos.filter(todo => todo.status === 'done').length;
  return `${done}/${todos.length} 完成`;
});

/** 上报种类 → 可读文案（未知种类原样展示） */
const REPORT_KIND_TEXT: Record<string, string> = {
  delivery: '交付',
  escalation: '升级',
  undelivered: '停了没交付',
};

function reportKindText(kind: string): string {
  return REPORT_KIND_TEXT[kind] ?? kind;
}

// ---- 工作笔记：筛行 + 展示视图（行序号保留原全文下标，供新增标记对位） ----

const filterQuery = ref('');

const notebookLineViews = computed(() => {
  const notebook = props.memo?.notebook ?? '';
  return parseNotebookLines(notebook)
    .map((view, index) => ({
      // 行序号取全文拆行后的原始下标，供新增标记与筛选互不影响地对位
      index,
      sectionTitle: view.sectionTitle,
      rest: view.rest,
      segments: splitCoordinateSegments(view.rest),
      raw: view.raw,
    }))
    .filter(line => lineMatchesFilter(line.raw, filterQuery.value));
});

function isNewLine(index: number): boolean {
  return props.newLineNumbers.has(index);
}

async function copyCoordinate(text: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(text);
    ElMessage.success(`已复制坐标 ${text}`);
  } catch {
    ElMessage.error('复制失败');
  }
}

const hasRules = computed(
  () => (props.memo?.pinned_rules?.length ?? 0) > 0 || (props.memo?.session_rules?.length ?? 0) > 0,
);
const hasReports = computed(() => (props.memo?.reports?.length ?? 0) > 0);
</script>

<template>
  <div ref="rootEl" class="memo-overlay" @click.stop>
    <div class="memo-overlay-head">
      <span class="memo-overlay-title">麦麦的工作文档</span>
      <span class="memo-overlay-head-actions">
        <ElButton
          size="small"
          text
          class="memo-overlay-pin"
          :class="{ 'is-pinned': pinned }"
          @click="emit('toggle-pin')"
        >
          {{ pinned ? '已钉住' : '钉住' }}
        </ElButton>
        <ElButton size="small" text class="memo-overlay-close" @click="emit('close')">✕</ElButton>
      </span>
    </div>

    <div v-if="memo?.pending_escalation" class="memo-overlay-escalation">
      <span class="memo-overlay-escalation-label">▲ 在等主播定夺</span>
      <p class="memo-overlay-escalation-content">{{ memo.pending_escalation.content }}</p>
    </div>

    <div class="memo-overlay-body">
      <section v-if="runningTasks.length > 0" class="memo-overlay-section">
        <h4 class="memo-overlay-section-title">进行中的任务</h4>
        <ul class="memo-overlay-task-list">
          <li v-for="task in runningTasks" :key="task.task_id" class="memo-overlay-task-item">
            <span class="memo-overlay-task-status">{{ taskStatusText(task.status) }}</span>
            <span class="memo-overlay-task-text" :title="task.instruction">
              {{ task.instruction || task.task_id }}
            </span>
            <ElButton
              size="small"
              type="danger"
              plain
              class="memo-overlay-task-cancel"
              @click="emit('cancel-task', task)"
            >
              取消
            </ElButton>
          </li>
        </ul>
      </section>

      <section class="memo-overlay-section">
        <h4 class="memo-overlay-section-title">
          待办
          <span v-if="todoProgressText" class="memo-overlay-section-meta">{{
            todoProgressText
          }}</span>
        </h4>
        <ul v-if="memo?.todos && memo.todos.length > 0" class="memo-overlay-todo-list">
          <li
            v-for="(todo, index) in memo.todos"
            :key="index"
            class="memo-overlay-todo-item"
            :class="`is-${todo.status}`"
          >
            <span class="memo-overlay-todo-mark">{{
              todo.status === 'done' ? '✓' : todo.status === 'in_progress' ? '▍' : '○'
            }}</span>
            <span class="memo-overlay-todo-text">{{ todo.content }}</span>
            <span class="memo-overlay-todo-status">{{ todoStatusText(todo.status) }}</span>
          </li>
        </ul>
        <p v-else class="memo-overlay-empty">（空）</p>
      </section>

      <section class="memo-overlay-section">
        <div class="memo-overlay-notebook-head">
          <h4 class="memo-overlay-section-title">
            工作笔记
            <span v-if="memo?.notebook_from_last_session" class="memo-overlay-section-meta"
              >记于上一场·本场未改写</span
            >
            <span
              v-else-if="(memo?.notebook_write_count ?? 0) > 0"
              class="memo-overlay-section-meta"
            >
              本场改写 {{ memo?.notebook_write_count }} 次
            </span>
          </h4>
          <ElInput
            v-model="filterQuery"
            size="small"
            clearable
            placeholder="筛行"
            class="memo-overlay-filter"
          />
        </div>
        <div v-if="memo?.notebook" class="memo-overlay-notebook">
          <div
            v-for="line in notebookLineViews"
            :key="line.index"
            class="memo-overlay-notebook-line"
            :class="{ 'is-section': line.sectionTitle !== null, 'is-new': isNewLine(line.index) }"
            :title="isNewLine(line.index) ? '这一行是最近一次改写新增的' : undefined"
          >
            <span v-if="line.sectionTitle !== null" class="memo-overlay-notebook-section">
              【{{ line.sectionTitle }}】
            </span>
            <template v-for="segment in line.segments" :key="`${segment.kind}@${segment.start}`">
              <button
                v-if="segment.kind === 'coord'"
                type="button"
                class="memo-overlay-coord"
                :title="`点一下复制 ${segment.text}`"
                @click="copyCoordinate(segment.text)"
              >
                {{ segment.text }}
              </button>
              <span v-else>{{ segment.text }}</span>
            </template>
          </div>
          <p v-if="notebookLineViews.length === 0" class="memo-overlay-empty">
            没有命中「{{ filterQuery }}」的行
          </p>
        </div>
        <p v-else class="memo-overlay-empty">（还没写）</p>
      </section>

      <section v-if="hasRules" class="memo-overlay-section">
        <h4 class="memo-overlay-section-title">钉住规矩</h4>
        <ul v-if="(memo?.pinned_rules?.length ?? 0) > 0" class="memo-overlay-rule-list">
          <li
            v-for="(rule, index) in memo?.pinned_rules ?? []"
            :key="`p${index}`"
            class="memo-overlay-rule-item"
          >
            <span class="memo-overlay-rule-id">P{{ index + 1 }}</span>
            <span class="memo-overlay-rule-text">{{ rule }}</span>
          </li>
        </ul>
        <ul v-if="(memo?.session_rules?.length ?? 0) > 0" class="memo-overlay-rule-list">
          <li
            v-for="(rule, index) in memo?.session_rules ?? []"
            :key="`s${index}`"
            class="memo-overlay-rule-item is-session"
          >
            <span class="memo-overlay-rule-id">S{{ index + 1 }}</span>
            <span class="memo-overlay-rule-text">{{ rule }}</span>
          </li>
        </ul>
        <p v-if="memo?.session_rules?.length" class="memo-overlay-rule-hint">
          S 开头是本场临时的，开新场自动清空
        </p>
      </section>

      <section v-if="hasReports" class="memo-overlay-section">
        <h4 class="memo-overlay-section-title">近期上报</h4>
        <ul class="memo-overlay-report-list">
          <li
            v-for="(report, index) in memo?.reports ?? []"
            :key="index"
            class="memo-overlay-report-item"
          >
            <span
              class="memo-overlay-report-kind"
              :class="{ 'is-escalation': report.kind === 'escalation' }"
            >
              {{ reportKindText(report.kind || '') }}
            </span>
            <span class="memo-overlay-report-text">
              {{ report.content }}
              <span v-if="report.scene" class="memo-overlay-report-scene"
                >（{{ report.scene }}）</span
              >
            </span>
          </li>
        </ul>
      </section>
    </div>
  </div>
</template>

<style scoped>
.memo-overlay {
  position: absolute;
  top: 8px;
  right: 8px;
  bottom: 8px;
  width: clamp(360px, 32%, 460px);
  display: flex;
  flex-direction: column;
  background: var(--bg-card);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-md);
  box-shadow: 0 4px 16px rgba(0, 0, 0, 0.12);
  z-index: 6;
  min-height: 0;
}

.memo-overlay-head {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 6px 10px;
  border-bottom: 1px solid var(--border-color-light);
}
.memo-overlay-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}
.memo-overlay-head-actions {
  display: flex;
  align-items: center;
  gap: 2px;
}
.memo-overlay-pin.is-pinned {
  color: var(--el-color-primary);
}
.memo-overlay-close {
  color: var(--el-text-color-secondary);
}

.memo-overlay-escalation {
  flex: none;
  margin: 8px 10px 0;
  padding: 8px 10px;
  border: 1px solid var(--el-color-danger);
  border-radius: var(--radius-md);
  background: var(--el-color-danger-light-9);
}
.memo-overlay-escalation-label {
  display: block;
  font-size: 12px;
  font-weight: 600;
  color: var(--el-color-danger);
}
.memo-overlay-escalation-content {
  margin: 4px 0 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--el-text-color-primary);
  word-break: break-word;
}

.memo-overlay-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 4px 10px 10px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.memo-overlay-section {
  min-width: 0;
}
.memo-overlay-section-title {
  margin: 0 0 4px;
  font-size: 12px;
  font-weight: 600;
  color: var(--el-text-color-secondary);
}
.memo-overlay-section-meta {
  margin-left: 8px;
  font-size: 11px;
  font-weight: 400;
  color: var(--el-text-color-placeholder);
}
.memo-overlay-empty {
  margin: 0;
  font-size: 12px;
  color: var(--el-text-color-placeholder);
}

/* 进行中的任务 */
.memo-overlay-task-list {
  margin: 0;
  padding: 0;
  list-style: none;
}
.memo-overlay-task-item {
  display: flex;
  align-items: center;
  gap: 6px;
  line-height: 1.8;
  min-width: 0;
}
.memo-overlay-task-status {
  flex: none;
  font-size: 11px;
  color: var(--el-color-primary);
}
.memo-overlay-task-text {
  flex: 1;
  min-width: 0;
  font-size: 12px;
  color: var(--el-text-color-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.memo-overlay-task-cancel {
  flex: none;
  height: 20px;
  padding: 0 8px;
}

/* 待办：状态靠形状 + 文字区分，不只靠颜色 */
.memo-overlay-todo-list {
  margin: 0;
  padding: 0;
  list-style: none;
}
.memo-overlay-todo-item {
  display: flex;
  align-items: baseline;
  gap: 6px;
  font-size: 13px;
  line-height: 1.7;
  padding-left: 6px;
  min-width: 0;
}
.memo-overlay-todo-mark {
  flex: none;
}
.memo-overlay-todo-text {
  flex: 1;
  min-width: 0;
  word-break: break-word;
  color: var(--el-text-color-primary);
}
.memo-overlay-todo-status {
  flex: none;
  font-size: 11px;
  color: var(--el-text-color-placeholder);
}
.memo-overlay-todo-item.is-done .memo-overlay-todo-text {
  color: var(--el-text-color-secondary);
}
.memo-overlay-todo-item.is-done .memo-overlay-todo-mark {
  color: var(--el-color-success);
}
.memo-overlay-todo-item.is-in_progress {
  border-left: 2px solid var(--el-color-primary);
  padding-left: 4px;
}
.memo-overlay-todo-item.is-in_progress .memo-overlay-todo-mark {
  color: var(--el-color-primary);
}
.memo-overlay-todo-item.is-in_progress .memo-overlay-todo-status {
  color: var(--el-color-primary);
}
.memo-overlay-todo-item.is-pending .memo-overlay-todo-text {
  color: var(--el-text-color-regular);
}

/* 工作笔记 */
.memo-overlay-notebook-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
}
.memo-overlay-filter {
  flex: none;
  width: 120px;
}
.memo-overlay-notebook {
  font-size: 13px;
  line-height: 1.7;
  color: var(--el-text-color-primary);
  word-break: break-word;
}
.memo-overlay-notebook-line {
  position: relative;
  padding-left: 8px;
  min-width: 0;
}
/* 新增行：左侧主色竖线 + 行首小圆点背景提示，标记保留到下一次改写 */
.memo-overlay-notebook-line.is-new {
  background: var(--el-color-primary-light-9);
}
.memo-overlay-notebook-line.is-new::before {
  content: '';
  position: absolute;
  left: 0;
  top: 0;
  bottom: 0;
  width: 2px;
  background: var(--el-color-primary);
}
.memo-overlay-notebook-line.is-section {
  margin-top: 6px;
  font-weight: 600;
}
.memo-overlay-notebook-section {
  color: var(--el-text-color-primary);
}

.memo-overlay-coord {
  border: none;
  background: transparent;
  padding: 0 1px;
  font-family: var(--el-font-family, inherit);
  font-variant-numeric: tabular-nums;
  font-size: inherit;
  color: var(--el-color-primary);
  cursor: pointer;
}
.memo-overlay-coord:hover {
  text-decoration: underline;
}

/* 钉住规矩：编号与 Agent 自己看到的 P/S 编号一致，便于对话里互相引用 */
.memo-overlay-rule-list {
  margin: 0;
  padding: 0;
  list-style: none;
}
.memo-overlay-rule-item {
  display: flex;
  align-items: baseline;
  gap: 6px;
  font-size: 12px;
  line-height: 1.7;
  min-width: 0;
}
.memo-overlay-rule-id {
  flex: none;
  font-size: 11px;
  color: var(--el-text-color-secondary);
  font-variant-numeric: tabular-nums;
}
.memo-overlay-rule-item.is-session .memo-overlay-rule-id {
  color: var(--el-text-color-placeholder);
}
.memo-overlay-rule-text {
  min-width: 0;
  word-break: break-word;
  color: var(--el-text-color-primary);
}
.memo-overlay-rule-hint {
  margin: 2px 0 0;
  font-size: 11px;
  color: var(--el-text-color-placeholder);
}

/* 近期上报 */
.memo-overlay-report-list {
  margin: 0;
  padding: 0;
  list-style: none;
}
.memo-overlay-report-item {
  display: flex;
  align-items: baseline;
  gap: 6px;
  font-size: 12px;
  line-height: 1.7;
  min-width: 0;
}
.memo-overlay-report-kind {
  flex: none;
  font-size: 11px;
  color: var(--el-text-color-secondary);
}
.memo-overlay-report-kind.is-escalation {
  color: var(--el-color-danger);
}
.memo-overlay-report-text {
  min-width: 0;
  word-break: break-word;
  color: var(--el-text-color-primary);
}
.memo-overlay-report-scene {
  color: var(--el-text-color-placeholder);
}
</style>
