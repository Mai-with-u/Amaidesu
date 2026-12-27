<!-- maicraft_execute 专用卡面（游戏 Agent 下达 Minecraft 目标的调用）：
     头行同构，状态徽标按受理态显示执行中/完成，配对到任务终态（liveLanes 按
     goal_id 回填）时替换为"终态 · 耗时"，预演调用加灰色徽标；正文默认展开
     能力/意图/要点，steps 可展开，完成时显示结果总结；收拢的进度查询
     （liveLanes.collapseGoalPolls 挂到 polls 字段）可展开逐条明细。
     解析守卫在注册表 match：失败卡与摘要不可解析的旧事件走通用卡面 -->
<script setup lang="ts">
import { computed, ref } from 'vue';
import { formatLatency, formatTimeHMS } from '@/utils/format';
import {
  maicraftExecuteSummary,
  minecraftGoalIdOf,
  minecraftGoalOperationOf,
} from '@/utils/liveTools';
import type { MinecraftExecuteSummary } from '@/utils/liveTools';
import { useTimelineCardHost } from '../context';
import type { CardProps } from '../registry';
import ToolCardShell from './ToolCardShell.vue';

const props = defineProps<CardProps>();

const host = useTimelineCardHost();

/** 卡面取值：能进本卡面即 match 已判定摘要可用（ability/purpose/要点/步骤至少一项） */
const exec = computed<MinecraftExecuteSummary>(() =>
  maicraftExecuteSummary(props.entry.detail?.args, props.entry.detail?.result),
);

/** 状态徽标文案：异步受理态 running=执行中，finished=完成；其余（缺失等）按执行中处理 */
const execStateBadge = computed(() => (exec.value.state === 'finished' ? '完成' : '执行中'));

/** 任务终态徽标：execute 卡与 task.changed 任务窗口按 goal_id 配对后回填的
 *  "终态 · 耗时"（如"完成 · 9.8s"），替换掉"执行中/完成"；未配对为 null */
const execEndBadge = computed(() => {
  const end = props.entry.taskEnd;
  if (!end) return null;
  const duration = end.durationMs != null ? ` · ${formatLatency(end.durationMs)}` : '';
  return { label: `${end.statusLabel}${duration}`, failed: end.failed };
});

/** 步骤单行预览："步骤 N：①〈purpose〉②…"，缺 purpose 的步骤回退能力名 */
const execStepsPreview = computed(() => {
  const steps = exec.value.steps;
  const items = steps
    .map((s, i) => `${stepMark(i)}${s.purpose || s.ability}`)
    .join(' ')
    .trim();
  return `步骤 ${steps.length}：${items}`;
});

/** 步骤序号标记：圈号 ①-⑳，超出回退数字 */
const STEP_MARKS = '①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳';
function stepMark(index: number): string {
  return STEP_MARKS[index] ?? `${index + 1}.`;
}

/** 步骤展开态：声明在卡实例内，条目卸载即随实例回收 */
const execStepsOpen = ref(false);

function toggleExecSteps(): void {
  execStepsOpen.value = !execStepsOpen.value;
}

/** 进度查询明细展开态：同样由卡实例自持 */
const pollsOpen = ref(false);

function togglePolls(): void {
  pollsOpen.value = !pollsOpen.value;
}
</script>

<template>
  <ToolCardShell :entry="entry" :now-ms="nowMs" :default-badge="false">
    <!-- 状态徽标：配对到任务终态时显示"终态 · 耗时"（失败类红色），
         未配对维持执行中/完成（完成沿用成功徽标样式），预演加灰色徽标 -->
    <template #head-extra>
      <template v-if="!host.compact">
        <span
          v-if="execEndBadge"
          class="act-badge"
          :class="{ 'is-success-badge': !execEndBadge.failed }"
        >
          {{ execEndBadge.label }}
        </span>
        <span
          v-else
          class="act-badge"
          :class="exec.state === 'finished' ? 'is-success-badge' : 'is-silent-badge'"
        >
          {{ execStateBadge }}
        </span>
        <span v-if="exec.dryRun" class="act-badge is-dry-run-badge">预演</span>
      </template>
    </template>
    <!-- 正文：意图行默认展开（这是实际进行游戏操作的卡，信息量最大）；
         有分步计划时单行预览可点开纵向列；完成态第三行显示结果总结，执行中不渲染 -->
    <div class="exec-body">
      <p class="exec-line exec-main">
        <code v-if="exec.ability" class="exec-ability mono">{{ exec.ability }}</code>
        <span v-if="exec.purpose" class="exec-purpose">{{ exec.purpose }}</span>
        <span v-if="exec.keyPoints" class="exec-points">{{ exec.keyPoints }}</span>
      </p>
      <div v-if="exec.steps.length > 0" class="exec-steps">
        <button
          type="button"
          class="exec-steps-line"
          :title="execStepsOpen ? '收起分步计划' : '展开分步计划'"
          @click.stop="toggleExecSteps"
        >
          {{ execStepsPreview }}
        </button>
        <ol v-if="execStepsOpen" class="exec-steps-list">
          <li v-for="(step, i) in exec.steps" :key="i" class="exec-step">
            <span class="exec-step-mark">{{ stepMark(i) }}</span>
            <code v-if="step.ability" class="exec-ability mono">{{ step.ability }}</code>
            <span v-if="step.purpose">{{ step.purpose }}</span>
          </li>
        </ol>
      </div>
      <p v-if="exec.state === 'finished' && exec.summary" class="exec-line exec-summary">
        {{ exec.summary }}
      </p>
      <!-- 收拢的进度查询（liveLanes.collapseGoalPolls 挂到 polls 字段）：默认一行小字，
           展开逐条列出时刻 + goal_id + 操作；展开状态由卡实例自持 -->
      <div v-if="entry.polls && entry.polls.length > 0" class="exec-polls">
        <button
          type="button"
          class="exec-polls-toggle"
          :title="pollsOpen ? '收起进度查询' : '展开进度查询'"
          @click.stop="togglePolls"
        >
          进度查询 ×{{ entry.polls.length }} {{ pollsOpen ? '▴' : '▸' }}
        </button>
        <ul v-if="pollsOpen" class="exec-polls-list">
          <li v-for="poll in entry.polls" :key="poll.id" class="exec-polls-item">
            <time class="mono">{{ formatTimeHMS(poll.tsMs) }}</time>
            <span class="mono">goal_id {{ minecraftGoalIdOf(poll) ?? '—' }}</span>
            <span>{{ minecraftGoalOperationOf(poll) || 'get' }}</span>
          </li>
        </ul>
      </div>
    </div>
  </ToolCardShell>
</template>

<style scoped>
/* 正文行单行截断（超长省略，全文在载荷区）；
 * 灰底"预演"徽标区别于状态徽标（执行中=中性灰、完成=绿色成功样式） */
.is-dry-run-badge {
  background: var(--bg-active);
  color: var(--text-secondary);
  border: 1px solid var(--border-color-dark);
  font-weight: 600;
}
.exec-body {
  margin-top: 4px;
  min-width: 0;
}
.exec-line {
  margin: 0;
  display: flex;
  align-items: baseline;
  gap: 8px;
  min-width: 0;
  white-space: nowrap;
  overflow: hidden;
}
.exec-main {
  font-size: 12px;
  color: var(--text-primary);
}
.exec-ability {
  flex-shrink: 0;
  font-weight: 600;
  color: var(--color-game);
}
.exec-purpose {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}
.exec-points {
  flex-shrink: 0;
  color: var(--text-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
}
.exec-steps {
  margin-top: 2px;
  min-width: 0;
}
.exec-steps-line {
  display: block;
  width: 100%;
  padding: 0;
  border: none;
  background: none;
  font: inherit;
  font-size: 11px;
  color: var(--text-secondary);
  text-align: left;
  cursor: pointer;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.exec-steps-line:hover {
  color: var(--text-primary);
}
.exec-steps-list {
  margin: 4px 0 0;
  padding-left: 0;
  list-style: none;
}
.exec-step {
  display: flex;
  align-items: baseline;
  gap: 6px;
  font-size: 11px;
  color: var(--text-secondary);
  white-space: nowrap;
  overflow: hidden;
}
.exec-step-mark {
  flex-shrink: 0;
}
.exec-step > span:last-child {
  overflow: hidden;
  text-overflow: ellipsis;
}
.exec-summary {
  margin-top: 2px;
  font-size: 11px;
  color: var(--text-secondary);
}

/* 收拢的进度查询：入口与"载荷 ▸"同级低调（11px 次要色小字），展开为逐条明细 */
.exec-polls {
  margin-top: 2px;
  min-width: 0;
}
.exec-polls-toggle {
  display: block;
  width: 100%;
  padding: 0;
  border: none;
  background: none;
  font: inherit;
  font-size: 11px;
  color: var(--text-secondary);
  text-align: left;
  cursor: pointer;
}
.exec-polls-toggle:hover {
  color: var(--text-primary);
}
.exec-polls-list {
  margin: 2px 0 0;
  padding-left: 0;
  list-style: none;
}
.exec-polls-item {
  display: flex;
  align-items: baseline;
  gap: 10px;
  font-size: 11px;
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  overflow: hidden;
}
</style>
