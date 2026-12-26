<!-- 工具调用卡（tool.result.*）：状态徽标（成功/失败）+ 来源徽标（主播决策/游戏 Agent）拆双槽。
     工具卡一律中性底——状态由左边线色 + 徽标承载，避免高频工具行刷成警报墙。
     默认单行：头行内并排工具名、状态徽标、参数药丸（超宽截断）与时间戳；
     载荷入口收在头行右侧小字（失败卡显示"错误"并用错误色）。
     轮次跳转收在头部蓝字链接（整卡可点误触率高）；compact 下成功徽标与载荷入口不渲染。
     maicraft_execute（游戏 Agent 下达 Minecraft 目标的调用）按 actor 分流出专用卡面：
     头行同构，正文默认展开能力/意图/要点，steps 可展开，完成时显示结果总结。
     framework_delegate（主播 Agent 派活给游戏 Agent）同款分流：徽标改已受理/已排队，
     头行尾缀目标 Agent，正文为指令与执行方复述（均 2 行钳制 + 合并展开开关）。
     framework_commentary（游戏 Agent 主控期向主播提交解说素材）同款分流：徽标按受理
     回执显示已播出/已记录·节流等同义，正文为解说摘要全文（2 行钳制 + 展开开关）。
     minecraft_notebook / minecraft_todo / minecraft_rules（游戏 Agent 的工作文档工具）
     同款分流：头行跟变更摘要（+N −N 行计数 / 完成新增移除计数 / 钉住解除短编号），
     正文默认展开——notebook 修改行成对显示的行 diff（行内字符级片段标出变化）、
     todo 条目级 diff、rules 单行操作详情（约 10 行钳制 + 展开开关）。增删语义由
     整行浅底承载（IDE / Code Agent 惯例，文字保持主色）；diff 是运营信息，
     compact（观众视角）不渲染正文 -->
<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue';
import { CopyDocument } from '@element-plus/icons-vue';
import VueJsonPretty from 'vue-json-pretty';
import 'vue-json-pretty/lib/styles.css';
import { formatLatency, formatTimeHMS } from '@/utils/format';
import { agentGroupOf } from '@/utils/liveFeed';
import {
  frameworkCommentaryBadge,
  frameworkCommentarySummary,
  frameworkDelegateSummary,
  isFrameworkCommentaryCard,
  isFrameworkDelegateCard,
  isMinecraftExecuteEntry,
  isMinecraftNotebookCard,
  isMinecraftRulesCard,
  isMinecraftTodoCard,
  maicraftExecuteSummary,
  minecraftGoalIdOf,
  minecraftGoalOperationOf,
  notebookChangeSummary,
  notebookWriteSummary,
  rulesActionSummary,
  todoChangeSummary,
  todoWriteSummary,
} from '@/utils/liveTools';
import type {
  DiffRow,
  FrameworkCommentarySummary,
  FrameworkDelegateSummary,
  MinecraftExecuteSummary,
  NotebookWriteSummary,
  RulesActionSummary,
  TodoWriteSummary,
} from '@/utils/liveTools';
import { useTimelineCardHost } from './context';
import type { CardProps } from './registry';

const props = defineProps<CardProps>();

const host = useTimelineCardHost();

/** 载荷懒渲染：首次展开才挂载 JSON 树。声明在卡实例内——条目卸载即随实例回收，
 *  外壳无需再做展开集合的随列修剪 */
const payloadOpen = ref(false);

function togglePayload(): void {
  payloadOpen.value = !payloadOpen.value;
}

/** 工具卡的 detail 字段读取守卫——liveFeed.fromToolResult 总是写入 detail，但回看路径或老事件可能为 null */
function toolDetail(entry: CardProps['entry']): {
  args: unknown;
  result: unknown;
  error_message: string;
} {
  const detail = entry.detail;
  if (!detail) return { args: null, result: null, error_message: '' };
  return {
    args: detail.args ?? null,
    result: detail.result ?? null,
    error_message: typeof detail.error_message === 'string' ? detail.error_message : '',
  };
}

/** 折叠区可见性：args / result / error_message 任一非空即视为有可展示载荷 */
function hasToolDetail(entry: CardProps['entry']): boolean {
  const d = toolDetail(entry);
  return hasToolArgs(entry) || hasToolResult(entry) || (entry.failed && d.error_message.length > 0);
}
function hasPayloadValue(value: unknown): boolean {
  if (value === null || value === undefined) return false;
  if (typeof value === 'string') return value.length > 0;
  if (typeof value === 'object' && !Array.isArray(value)) return Object.keys(value).length > 0;
  return true;
}
function hasToolArgs(entry: CardProps['entry']): boolean {
  return hasPayloadValue(toolDetail(entry).args);
}
function hasToolResult(entry: CardProps['entry']): boolean {
  return hasPayloadValue(toolDetail(entry).result);
}
function toolErrorOf(entry: CardProps['entry']): string {
  return toolDetail(entry).error_message;
}

// maicraft_execute 专用卡面：按 actor 分流（工具名两种拼写都覆盖）。
// 失败卡不进专用面（走通用错误路径）；入参解析不出 ability/purpose/steps 时
// 同样退回通用形态，避免老事件渲染成空卡
const exec = computed<MinecraftExecuteSummary | null>(() => {
  if (!isMinecraftExecuteEntry(props.entry) || props.entry.failed) return null;
  const d = toolDetail(props.entry);
  const summary = maicraftExecuteSummary(d.args, d.result);
  const usable =
    summary.ability || summary.purpose || summary.keyPoints || summary.steps.length > 0;
  return usable ? summary : null;
});

/** 状态徽标文案：异步受理态 running=执行中，finished=完成；其余（缺失等）按执行中处理 */
const execStateBadge = computed(() => (exec.value?.state === 'finished' ? '完成' : '执行中'));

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
  const steps = exec.value?.steps ?? [];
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

// framework_delegate 专用卡面：按 actor 分流（失败卡走通用错误路径）。
// 受理态缺失（accepted=false 且未排队）或指令为空的旧事件退回通用形态
const delegate = computed<FrameworkDelegateSummary | null>(() => {
  if (!isFrameworkDelegateCard(props.entry)) return null;
  const d = toolDetail(props.entry);
  const summary = frameworkDelegateSummary(d.args, d.result);
  return summary.instruction && (summary.accepted || summary.queued) ? summary : null;
});

/** 状态徽标：排队优先于受理（排队必然也受理了，"已排队 · 第 N 位"信息量更大） */
const delegateBadge = computed(() => {
  const s = delegate.value;
  if (!s) return null;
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
onMounted(() =>
  nextTick(() => {
    measureDelegateOverflow();
    measureCommentaryOverflow();
    measureNotebookOverflow();
    measureTodoOverflow();
  }),
);
watch(delegate, () => {
  delegateExpanded.value = false;
  delegateLinesEl.value = [];
  nextTick(measureDelegateOverflow);
});

// framework_commentary 专用卡面：按 actor 分流（失败卡走通用错误路径）。
// summary 为空或解析不出受理态的旧事件退回通用形态
const commentary = computed<FrameworkCommentarySummary | null>(() => {
  if (!isFrameworkCommentaryCard(props.entry)) return null;
  const d = toolDetail(props.entry);
  const summary = frameworkCommentarySummary(d.args, d.result);
  return summary.summary && summary.accepted !== undefined ? summary : null;
});

/** 状态徽标：按受理回执语义显示已播出/已记录·节流等（映射收口在 liveFeed） */
const commentaryBadge = computed(() => {
  const s = commentary.value;
  if (!s) return null;
  const d = toolDetail(props.entry);
  return { label: frameworkCommentaryBadge(d.args, d.result), success: true };
});

// 摘要行的钳制/量测/展开与 delegate 指令行同构，独立一套卡实例自持的展开状态
const commentaryExpanded = ref(false);
const commentaryOverflow = ref(false);
const commentaryLinesEl = ref<HTMLElement[]>([]);

function setCommentaryLineEl(el: unknown): void {
  if (el instanceof HTMLElement && !commentaryLinesEl.value.includes(el)) {
    commentaryLinesEl.value.push(el);
  }
}

function measureCommentaryOverflow(): void {
  commentaryOverflow.value = commentaryLinesEl.value.some(
    el => el != null && el.scrollHeight > el.clientHeight + 1,
  );
}

function toggleCommentaryExpand(): void {
  commentaryExpanded.value = !commentaryExpanded.value;
}

watch(commentary, () => {
  commentaryExpanded.value = false;
  commentaryLinesEl.value = [];
  nextTick(measureCommentaryOverflow);
});

// 工作文档工具卡面（minecraft_notebook / minecraft_todo / minecraft_rules）：
// 按工具名分流（失败卡与缺 prev 快照的历史事件已在各守卫内排除，走通用错误路径）。
// notebook/todo 展示覆盖前后的 diff，rules 展示钉住/解除操作
const notebook = computed<NotebookWriteSummary | null>(() => {
  if (!isMinecraftNotebookCard(props.entry)) return null;
  const d = toolDetail(props.entry);
  return notebookWriteSummary(d.args, d.result);
});
const todo = computed<TodoWriteSummary | null>(() => {
  if (!isMinecraftTodoCard(props.entry)) return null;
  const d = toolDetail(props.entry);
  return todoWriteSummary(d.args, d.result);
});
const rules = computed<RulesActionSummary | null>(() => {
  if (!isMinecraftRulesCard(props.entry)) return null;
  const d = toolDetail(props.entry);
  return rulesActionSummary(d.args, d.result);
});

/** notebook diff 行的渲染类：行类型打底；相邻的底色行贴合成一整块，圆角只落在
 *  块的首尾行（is-rounded-top / is-rounded-bottom，中间行方角保证块内无缝）；
 *  配对行额外标 is-paired，供行内变化片段的第二档深底样式作用域 */
function diffRowClasses(rows: DiffRow[], index: number): Record<string, boolean> {
  const row = rows[index];
  const colored = row.kind !== 'same';
  const prev = index > 0 ? rows[index - 1] : undefined;
  const next = index < rows.length - 1 ? rows[index + 1] : undefined;
  const prevColored = prev != null && prev.kind !== 'same';
  const nextColored = next != null && next.kind !== 'same';
  return {
    [`is-${row.kind}`]: true,
    'is-paired': row.paired,
    'is-rounded-top': colored && !prevColored,
    'is-rounded-bottom': colored && !nextColored,
  };
}

// diff 正文的钳制/量测/展开：与 delegate 指令行同构（收起约 10 行，展开开关放开），
// notebook 与 todo 各自一套卡实例自持的展开状态
const notebookExpanded = ref(false);
const notebookOverflow = ref(false);
const notebookDiffEl = ref<HTMLElement | null>(null);

function measureNotebookOverflow(): void {
  const el = notebookDiffEl.value;
  notebookOverflow.value = el != null && el.scrollHeight > el.clientHeight + 1;
}

function toggleNotebookExpand(): void {
  notebookExpanded.value = !notebookExpanded.value;
}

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

watch(notebook, () => {
  notebookExpanded.value = false;
  nextTick(measureNotebookOverflow);
});
watch(todo, () => {
  todoExpanded.value = false;
  nextTick(measureTodoOverflow);
});

/** vue-json-pretty 的 data 仅接受 JSON 结构；事件 payload 来自线上数据用 JSON 往返归一化
 * （剥掉 undefined / 函数等非 JSON 值），避免直接强转掩盖真实脏数据。
 * 序列化结果按载荷对象引用缓存（WeakMap）：同一事件的 args/result 在缓冲区里引用稳定，
 * 列表每次重渲染不必对全量载荷重复 JSON 往返——高频流式更新下的主要 CPU 开销来源 */
type JsonData = string | number | boolean | null | JsonData[] | { [key: string]: JsonData };
const jsonDataCache = new WeakMap<object, JsonData>();
function toJsonData(value: unknown): JsonData {
  if (value === null || value === undefined) return null;
  if (typeof value !== 'object') return JSON.parse(JSON.stringify(value)) as JsonData;
  const cached = jsonDataCache.get(value);
  if (cached !== undefined) return cached;
  const parsed = JSON.parse(JSON.stringify(value)) as JsonData;
  jsonDataCache.set(value, parsed);
  return parsed;
}

/** 复制交互与 LLM 历史页一致：剪贴板写入格式化 JSON；循环引用等异常落兜底文本 */
async function copyJson(data: unknown): Promise<void> {
  let text = '';
  try {
    text = JSON.stringify(data, null, 2);
  } catch {
    text = '[不可序列化]';
  }
  await navigator.clipboard.writeText(text);
}
async function copyText(text: string): Promise<void> {
  await navigator.clipboard.writeText(text);
}
</script>

<template>
  <div
    class="act is-tool-neutral"
    :class="{
      'is-failed': entry.failed,
      'is-speak': entry.speak,
      'is-agent-streamer': agentGroupOf(entry) === 'streamer',
      'is-agent-game': agentGroupOf(entry) === 'game',
    }"
  >
    <div class="act-head">
      <span class="act-kind">工具调用</span>
      <code class="act-tool mono">{{ entry.actor }}</code>
      <!-- 状态徽标：成功/失败。compact 模式下成功徽标隐藏（失败照常显示） -->
      <!-- 专用卡面状态徽标：配对到任务终态时显示"终态 · 耗时"（失败类红色），
           未配对维持执行中/完成（完成沿用成功徽标样式），预演加灰色徽标 -->
      <template v-if="exec && !host.compact">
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
      <!-- 派活卡状态徽标：已受理 / 已排队 · 第 N 位（绿色成功样式） -->
      <template v-else-if="delegate && !host.compact">
        <span v-if="delegateBadge" class="act-badge is-success-badge">
          {{ delegateBadge.label }}
        </span>
      </template>
      <!-- 解说卡状态徽标：按受理回执显示已播出/已记录·节流等语义（绿色成功样式） -->
      <template v-else-if="commentary && !host.compact">
        <span v-if="commentaryBadge" class="act-badge is-success-badge">
          {{ commentaryBadge.label }}
        </span>
      </template>
      <span
        v-else-if="entry.badge && (!host.compact || entry.failed)"
        class="act-badge"
        :class="{ 'is-success-badge': entry.badge === '成功' }"
      >
        {{ entry.badge }}
      </span>
      <!-- 工作文档卡头行的变更摘要小段（+N −N 行计数 / 完成·新增·移除计数 / 钉住·解除短编号），
           紧跟成功徽标；与徽标同一 compact 口径（观众视角不渲染） -->
      <span v-if="notebook && !host.compact" class="workdoc-summary">
        {{ notebookChangeSummary(notebook) }}
      </span>
      <span v-else-if="todo && !host.compact" class="workdoc-summary">
        {{ todoChangeSummary(todo) }}
      </span>
      <span v-else-if="rules && !host.compact" class="workdoc-summary">
        {{ rules.headline }}
      </span>
      <!-- 来源徽标（中性色，与状态徽标区分不抢视觉）；派活卡换成目标 Agent（游戏色） -->
      <span v-if="delegate" class="act-source is-delegate-target" :title="delegate.targetAgent">
        → {{ delegate.targetAgent || '游戏 Agent' }}
      </span>
      <span v-else-if="entry.source" class="act-source">{{ entry.source }}</span>
      <!-- 参数药丸并入头行：超宽整体截断，完整参数在载荷区；入参为空时回退纯文本正文。
           专用卡面头行不塞药丸——要点在第 2 行平文展示 -->
      <div
        v-if="
          !exec &&
          !delegate &&
          !commentary &&
          !notebook &&
          !todo &&
          !rules &&
          entry.argPills.length > 0
        "
        class="act-args"
      >
        <span v-for="pill in entry.argPills" :key="pill.key" class="arg-pill">
          <span class="arg-key">{{ pill.key }}</span>
          <span class="arg-value">{{ pill.value }}</span>
        </span>
      </div>
      <p
        v-else-if="!exec && !delegate && !commentary && !notebook && !todo && !rules && entry.text"
        class="act-text"
      >
        {{ entry.text }}
      </p>
      <span class="grow" />
      <!-- 载荷入口：头行右侧小字，失败卡点名"错误"并用错误色 -->
      <button
        v-if="!host.compact && hasToolDetail(entry)"
        type="button"
        class="payload-toggle"
        :class="{ 'is-error': entry.failed }"
        @click.stop="togglePayload"
      >
        {{ entry.failed ? '错误 ▸' : '载荷 ▸' }}
      </button>
      <a
        v-if="host.isRoundClickable(entry)"
        class="d-link"
        title="在 Agent 页查看这轮决策"
        @click.stop="host.onRowClick(entry)"
      >
        这轮决策 ↗
      </a>
      <time class="stamp mono">{{ formatTimeHMS(entry.tsMs) }}</time>
    </div>
    <!-- maicraft_execute 专用正文：意图行默认展开（这是实际进行游戏操作的卡，信息量最大）；
         有分步计划时单行预览可点开纵向列；完成态第三行显示结果总结，执行中不渲染 -->
    <div v-if="exec" class="exec-body">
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
    <!-- framework_delegate 专用正文：指令行默认展开（2 行钳制 + 展开全文），
         执行方复述与指令字面不同才渲染；排队时一行小字说明（全文在载荷区） -->
    <div v-else-if="delegate" class="delegate-body">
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
    <!-- framework_commentary 专用正文：解说摘要全文默认展示（2 行钳制 + 展开开关），
         行内前缀纠偏/急标记（次要色小字，与排队说明同档） -->
    <div v-else-if="commentary" class="commentary-body">
      <p
        :ref="el => setCommentaryLineEl(el)"
        class="commentary-line"
        :class="{ 'is-clamped': !commentaryExpanded }"
      >
        <span v-if="commentary.correction" class="commentary-mark">纠偏</span>
        <span v-if="commentary.urgencyHigh" class="commentary-mark">急</span>
        <span class="commentary-text">{{ commentary.summary }}</span>
      </p>
      <button
        v-if="commentaryOverflow"
        type="button"
        class="commentary-toggle"
        :title="commentaryExpanded ? '收起' : '展开全文'"
        @click.stop="toggleCommentaryExpand"
      >
        {{ commentaryExpanded ? '收起 ▴' : '展开 ▾' }}
      </button>
    </div>
    <!-- minecraft_notebook 专用正文：IDE / Code Agent 形态的行 diff——修改行成对显示
         （先旧行后新行，行内字符级片段标出真正变化的部分），增删语义由整行浅底承载、
         文字保持主色，未变行次要色无底；默认展开；约 10 行以上钳制 + 展开开关
         （溢出量测与 delegate 指令行同款）。片段 span 相邻拼接（不引入空白），
         拼起来就是原行文本 -->
    <div v-else-if="notebook && !host.compact" class="workdoc-body">
      <div ref="notebookDiffEl" class="notebook-diff" :class="{ 'is-clamped': !notebookExpanded }">
        <p
          v-for="(row, i) in notebook.rows"
          :key="i"
          class="diff-line"
          :class="diffRowClasses(notebook.rows, i)"
        >
          <span class="diff-mark">{{
            row.kind === 'added' ? '+' : row.kind === 'removed' ? '−' : ' '
          }}</span>
          <span class="diff-text"
            ><span v-for="(seg, k) in row.segments" :key="k" :class="`diff-seg-${seg.type}`">{{
              seg.text
            }}</span></span
          >
        </p>
      </div>
      <button
        v-if="notebookOverflow"
        type="button"
        class="workdoc-toggle"
        :title="notebookExpanded ? '收起' : '展开全文'"
        @click.stop="toggleNotebookExpand"
      >
        {{ notebookExpanded ? '收起 ▴' : '展开 ▾' }}
      </button>
    </div>
    <!-- minecraft_todo 专用正文：条目级 diff 三组（状态变化 → 新增 → 移除），默认展开；
         约 10 行以上钳制 + 展开开关。改写措辞的条目落成移除+新增一对，不做模糊匹配 -->
    <div v-else-if="todo && !host.compact" class="workdoc-body">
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
    <!-- minecraft_rules 专用正文：单行操作详情（durable 语义 + 规矩全文，超宽截断）；
         list 操作只看头行摘要（查看了规矩 · N 条），无正文 -->
    <div v-else-if="rules && rules.ruleText && !host.compact" class="workdoc-body">
      <p class="rules-line">
        <span v-if="rules.durableLabel" class="rules-durable">{{ rules.durableLabel }}</span>
        <span class="rules-text">{{ rules.ruleText }}</span>
      </p>
    </div>
    <p v-else-if="entry.note" class="act-note">{{ entry.note }}</p>
    <!-- 参数/结果载荷区：compact 下不渲染（首页保持紧凑）；detail 为空时整段不渲染。
         JSON 树与复制交互对齐 LLM 历史页（vue-json-pretty + 剪贴板） -->
    <div v-if="!host.compact && payloadOpen" class="t-payload">
      <!-- 载荷懒渲染：展开才挂载——大 JSON 树在高频重渲染的时间线里是主要渲染成本 -->
      <template v-if="payloadOpen">
        <!-- 失败时错误文本优先展示（开发者定位异常最直接的线索） -->
        <div v-if="entry.failed && toolErrorOf(entry)" class="t-payload-block">
          <div class="t-payload-head">
            <span class="t-payload-tag t-payload-tag--error">错误</span>
            <el-icon
              class="copy-icon"
              role="button"
              tabindex="0"
              aria-label="复制错误信息"
              title="复制错误信息"
              @click.stop="copyText(toolErrorOf(entry))"
              @keydown.enter.prevent="copyText(toolErrorOf(entry))"
              @keydown.space.prevent="copyText(toolErrorOf(entry))"
            >
              <CopyDocument />
            </el-icon>
          </div>
          <pre class="t-payload-text mono">{{ toolErrorOf(entry) }}</pre>
        </div>
        <div v-if="hasToolArgs(entry)" class="t-payload-block">
          <div class="t-payload-head">
            <span class="t-payload-tag">参数</span>
            <el-icon
              class="copy-icon"
              role="button"
              tabindex="0"
              aria-label="复制参数 JSON"
              title="复制 JSON"
              @click.stop="copyJson(toolDetail(entry).args)"
              @keydown.enter.prevent="copyJson(toolDetail(entry).args)"
              @keydown.space.prevent="copyJson(toolDetail(entry).args)"
            >
              <CopyDocument />
            </el-icon>
          </div>
          <div class="t-payload-json">
            <VueJsonPretty :data="toJsonData(toolDetail(entry).args)" theme="dark" show-line />
          </div>
        </div>
        <div v-if="hasToolResult(entry)" class="t-payload-block">
          <div class="t-payload-head">
            <span class="t-payload-tag">结果</span>
            <el-icon
              class="copy-icon"
              role="button"
              tabindex="0"
              aria-label="复制结果 JSON"
              title="复制 JSON"
              @click.stop="copyJson(toolDetail(entry).result)"
              @keydown.enter.prevent="copyJson(toolDetail(entry).result)"
              @keydown.space.prevent="copyJson(toolDetail(entry).result)"
            >
              <CopyDocument />
            </el-icon>
          </div>
          <div class="t-payload-json">
            <VueJsonPretty :data="toJsonData(toolDetail(entry).result)" theme="dark" show-line />
          </div>
        </div>
      </template>
    </div>
  </div>
</template>

<style scoped>
/* 工具调用卡特例：失败/成功不再刷整行底色——工具调用是高频行，红底视觉噪音过大。
 * 状态由左边线色 + 徽标承载；卡体统一中性面板底（继承 .act 默认的 --color-tool-bg） */
.act.is-tool-neutral {
  background: var(--bg-card);
}
/* 工具卡正文（无药丸时的回退文本）并入头行：超宽截断，全文在载荷区 */
.act.is-tool-neutral .act-text {
  flex: 0 1 auto;
  min-width: 0;
  margin: 0;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
/* 参数药丸并入头行：单行不换行，容器截断超宽部分——入参轮廓一眼可扫，全文在载荷区 */
.act-args {
  display: flex;
  flex-wrap: nowrap;
  gap: 4px;
  /* 药丸区是头行里的可让出部分：先压缩药丸，工具名与时间戳不被挤占 */
  flex: 1 1 0;
  min-width: 0;
  overflow: hidden;
}
.arg-pill {
  display: inline-flex;
  align-items: baseline;
  gap: 6px;
  flex: none;
  max-width: 100%;
  padding: 1px 8px;
  border-radius: var(--radius-sm);
  background: var(--bg-active);
  border: 1px solid var(--border-color-light);
  font-size: 11px;
  line-height: 1.7;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.arg-key {
  flex-shrink: 0;
  font-size: 11px;
  color: var(--text-secondary);
}
.arg-key::after {
  content: '·';
  margin-left: 6px;
  color: var(--text-secondary);
}
.arg-value {
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 36ch;
}
.act.is-tool-neutral.is-failed {
  background: var(--bg-card);
  border-left-color: var(--color-danger);
  border-left-width: 2px;
}
.act.is-tool-neutral.is-agent-streamer,
.act.is-tool-neutral.is-agent-game {
  background: var(--bg-card);
}
.act.is-tool-neutral.is-agent-game.is-failed {
  background: var(--bg-card);
  border-left-color: var(--color-danger);
}
/* 成功无显式 is-success 类——沿用 .act 默认的 --color-tool 边线（绿色系）即可 */
.act.is-tool-neutral.is-speak {
  background: var(--bg-card);
}

/* maicraft_execute 专用卡面：正文行单行截断（超长省略，全文在载荷区）；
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

/* framework_delegate 专用卡面：指令/复述行自动换行，收起时 2 行钳制，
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

/* framework_commentary 专用卡面：摘要行自动换行，收起时 2 行钳制，展开开关放开；
   纠偏/急标记为行内次要色小字（视觉档次与派活卡的排队说明一致） */
.commentary-body {
  margin-top: 4px;
  min-width: 0;
}
.commentary-line {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-primary);
  word-break: break-word;
}
.commentary-line.is-clamped {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.commentary-mark {
  margin-right: 6px;
  font-size: 11px;
  color: var(--text-secondary);
}
.commentary-toggle {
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
.commentary-toggle:hover {
  color: var(--text-primary);
}

/* 工作文档工具卡面（minecraft_notebook/todo/rules）：头行变更摘要是次要色小段，
   正文为 diff/操作详情——增删语义由整行浅底承载（IDE / Code Agent 惯例），
   文字保持主色，卡面底色保持中性；钳制收起约 10 行，展开开关与 delegate/commentary 同款 */
.workdoc-summary {
  flex-shrink: 0;
  max-width: 30ch;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 11px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  color: var(--text-secondary);
}
.workdoc-body {
  margin-top: 4px;
  min-width: 0;
}
.notebook-diff,
.todo-diff {
  min-width: 0;
}
.notebook-diff.is-clamped,
.todo-diff.is-clamped {
  display: -webkit-box;
  -webkit-line-clamp: 10;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.workdoc-toggle {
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
.workdoc-toggle:hover {
  color: var(--text-primary);
}
.diff-line {
  margin: 0;
  /* 行内左右留一点内边距，浅底不贴着文字；所有行统一，前缀列保持对齐 */
  padding: 0 4px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
  word-break: break-word;
}
.diff-mark {
  display: inline-block;
  width: 1.3ch;
  margin-right: 2px;
  font-weight: 600;
  white-space: pre;
}
/* 增删行：整行浅底承载语义（不再整行红绿文字）；相邻的底色行贴合成一整块 */
.diff-line.is-added {
  background: var(--color-success-bg);
  color: var(--text-primary);
}
.diff-line.is-removed {
  background: var(--color-danger-bg);
  color: var(--text-primary);
}
/* 底色块的圆角只落在外侧首尾行（中间行方角，块内无缝拼接） */
.diff-line.is-rounded-top {
  border-top-left-radius: var(--radius-sm);
  border-top-right-radius: var(--radius-sm);
}
.diff-line.is-rounded-bottom {
  border-bottom-left-radius: var(--radius-sm);
  border-bottom-right-radius: var(--radius-sm);
}
/* 配对行（修改行对）内：公共部分降为次要色；真正被删/被插的字符片段在行底色上
   再叠一档更深底色并加粗（第二档强调，color-mix 随主题自适应），不加删除线 */
.diff-line.is-paired .diff-seg-same {
  color: var(--text-secondary);
}
.diff-line.is-paired .diff-seg-del {
  background: color-mix(in srgb, var(--color-danger) 30%, transparent);
  font-weight: 600;
}
.diff-line.is-paired .diff-seg-add {
  background: color-mix(in srgb, var(--color-success) 30%, transparent);
  font-weight: 600;
}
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

.act-tool {
  font-size: 11px;
  font-weight: 600;
  color: var(--text-secondary);
  /* 工具名是头行里的不可让出部分：不许被药丸挤窄（工具名很短，截断即丢关键信息） */
  flex-shrink: 0;
  max-width: 30ch;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* 参数/结果载荷区：形态对齐 LLM 历史页（暗底 JSON 树 + 悬浮复制），
   入口是头行右侧的 11px 小字按钮，避免与卡片主文案争夺层级 */
.payload-toggle {
  flex-shrink: 0;
  padding: 0;
  border: none;
  background: none;
  font: inherit;
  font-size: 11px;
  color: var(--text-secondary);
  cursor: pointer;
  user-select: none;
}
.payload-toggle:hover {
  color: var(--text-primary);
}
.payload-toggle.is-error {
  color: var(--color-danger);
}
.t-payload {
  margin-top: 6px;
}
.t-payload-block {
  margin-top: 6px;
}
.t-payload-head {
  display: flex;
  align-items: center;
  gap: 6px;
}
.t-payload-tag {
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.05em;
  color: var(--text-secondary);
}
.t-payload-tag--error {
  color: var(--color-danger);
}
.t-payload-head .copy-icon {
  font-size: 12px;
  color: var(--text-placeholder);
  cursor: pointer;
}
.t-payload-head .copy-icon:hover {
  color: var(--text-primary);
}
.t-payload-json {
  margin-top: 4px;
  background: #1e1e1e;
  border-radius: var(--radius-md);
  padding: 8px 10px;
  max-height: 260px;
  overflow: auto;
  font-size: 12px;
}
/* vue-json-pretty 的 key 不自带颜色（继承容器文字色，浅色主题下是深灰），
   深底上必须显式给高对比配色；字符串/数字用比库默认更亮的变体 */
.t-payload-json :deep(.vjs-tree) {
  color: #d4d4d4;
}
.t-payload-json :deep(.vjs-value-string) {
  color: #7ee787;
}
.t-payload-json :deep(.vjs-value-number),
.t-payload-json :deep(.vjs-value-boolean) {
  color: #79c0ff;
}
.t-payload-json :deep(.vjs-value-null) {
  color: #79c0ff;
}
.t-payload-text {
  margin: 4px 0 0;
  background: #1e1e1e;
  border-radius: var(--radius-md);
  padding: 8px 10px;
  max-height: 260px;
  overflow: auto;
  font-size: 12px;
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-word;
  color: var(--color-danger);
}
</style>
