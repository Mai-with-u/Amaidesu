<!--
  场次管理页右栏：一场的完整详情。

  分区自上而下：头部（标题/时刻/状态）→ 接着做（跳转）→ 主体四块（宽屏两栏：
  左=这场发生了什么+备注，右=这场留下了什么+下播之后；窄屏回落单栏，顺序
  概览、备注、计数、时间线）→ 更多与删除。状态词来自后端的 state 字段
  （utils 的纯映射），这里不做任何判定。
-->
<template>
  <section class="session-detail-panel" aria-label="场次详情">
    <div v-if="showBack" class="detail-back">
      <el-button size="small" link @click="emit('back')">← 返回场次列表</el-button>
    </div>

    <template v-if="record">
      <!-- 头：有名字的场次标题在上、时刻行在下；未命名的场次时刻行就是标题，开播时刻只出现一次 -->
      <header class="detail-head">
        <!-- 就地改标题：有没有名字都走这一个输入框 -->
        <div v-if="titleEditing" class="title-edit">
          <el-input
            v-model="titleDraft"
            size="small"
            maxlength="60"
            placeholder="这场叫什么（留空恢复未命名）"
            aria-label="场次标题"
            @keyup.enter="submitTitle"
            @keyup.esc="titleEditing = false"
          />
          <el-button size="small" @click="titleEditing = false">取消</el-button>
          <el-button size="small" type="primary" @click="submitTitle">保存</el-button>
        </div>
        <template v-else-if="isNamed">
          <h1 class="detail-title" title="点击改名" @click="startTitleEdit">
            {{ record.item.title }}
          </h1>
          <div class="detail-meta-line">
            <span class="meta-chip">{{ kindLabel(record.item.kind) }}</span>
            <span class="meta-chip">{{ sourceLabel(record.item.source) }}</span>
            <span class="state-tag" :class="`tone-${stateDisplay.tone}`">
              {{ stateDisplay.label }}
            </span>
          </div>
          <div class="time-strip">
            <span class="mono time-range">{{ timeRange }}</span>
            <span class="grow" />
            <span class="mono time-duration">{{ durationLabel }}</span>
          </div>
        </template>
        <template v-else>
          <h1 class="time-strip is-heading">
            <span class="mono time-range">{{ timeRange }}</span>
            <span class="grow" />
            <span class="mono time-duration">{{ durationLabel }}</span>
          </h1>
          <div class="detail-meta-line">
            <span class="meta-chip">{{ kindLabel(record.item.kind) }}</span>
            <span class="meta-chip">{{ sourceLabel(record.item.source) }}</span>
            <span class="state-tag" :class="`tone-${stateDisplay.tone}`">
              {{ stateDisplay.label }}
            </span>
            <el-button size="small" link @click="startTitleEdit">给这场起个名字</el-button>
          </div>
        </template>
      </header>

      <!-- 接着做：放在头部正下方，概要再长也不会把出口顶出首屏 -->
      <div class="detail-block">
        <div class="next-links">
          <!-- 去复盘是最常用的出口，保持主色；其余次要色、悬停转主色 -->
          <router-link class="next-link is-primary" :to="reviewLink">去复盘</router-link>
          <router-link class="next-link" :to="clipsLink">去切片</router-link>
          <router-link class="next-link" :to="replayLink">去回看</router-link>
          <!-- 彩排场不整理、没有档案，这个出口不给 -->
          <router-link v-if="record.item.kind !== 'rehearsal'" class="next-link" :to="archiveLink">
            看记忆产物
          </router-link>
          <router-link class="next-link" :to="llmLink">模型调用</router-link>
        </div>
      </div>

      <!-- 主体四块：宽屏两栏（左=内容与备注，右=产物与时间线），窄屏回落单栏 -->
      <div class="detail-body">
        <div class="detail-col">
          <!-- 这场发生了什么：备注优先，来自备注时带小标，此时概览不显示 -->
          <div class="detail-block">
            <div class="overview-head">
              <h2 class="block-title">这场发生了什么</h2>
              <el-button
                v-if="canRegenerateOverview && item"
                size="small"
                link
                type="primary"
                :loading="regenerating"
                @click="emit('regenerateOverview', item)"
              >
                重新生成
              </el-button>
            </div>
            <p v-if="summary.text" class="overview-text">
              <span v-if="summary.fromNotes" class="meta-chip">备注</span>
              {{ summary.text }}
            </p>
            <p v-else class="overview-text is-none">没有概览</p>
          </div>

          <!-- 备注就地编辑 -->
          <div class="detail-block">
            <h2 class="block-title">备注</h2>
            <template v-if="notesEditing">
              <el-input
                v-model="notesDraft"
                type="textarea"
                :rows="4"
                placeholder="写给自己看的。留空就是没有备注。"
                aria-label="编辑备注"
              />
              <div class="notes-actions">
                <el-button size="small" @click="notesEditing = false">取消</el-button>
                <el-button size="small" type="primary" @click="submitNotes">保存</el-button>
              </div>
            </template>
            <template v-else>
              <p v-if="record.item.notes" class="notes-text">{{ record.item.notes }}</p>
              <p v-else class="notes-text is-none">没有备注</p>
              <el-button size="small" link class="notes-btn" @click="startNotesEdit"
                >写备注</el-button
              >
            </template>
          </div>
        </div>

        <div class="detail-col">
          <!-- 这场留下了什么：按观众/产物/模型三组归堆，值为 0 的数字弱化不隐藏 -->
          <div class="detail-block">
            <h2 class="block-title">这场留下了什么</h2>
            <div class="counts-groups">
              <div class="count-group">
                <span class="count-group-label">观众</span>
                <div class="counts-grid">
                  <span class="count-chip" :class="{ 'is-zero': record.counts.danmaku === 0 }"
                    >弹幕 <b class="mono">{{ formatNumber(record.counts.danmaku) }}</b></span
                  >
                  <span class="count-chip" :class="{ 'is-zero': record.counts.speech === 0 }"
                    >台词 <b class="mono">{{ formatNumber(record.counts.speech) }}</b></span
                  >
                  <span class="count-chip" :class="{ 'is-zero': record.counts.gift === 0 }"
                    >礼物 <b class="mono">{{ formatNumber(record.counts.gift) }}</b></span
                  >
                  <span class="count-chip" :class="{ 'is-zero': record.counts.super_chat === 0 }"
                    >SC <b class="mono">{{ formatNumber(record.counts.super_chat) }}</b></span
                  >
                  <span
                    v-if="record.counts.gift_total_cny != null"
                    class="count-chip"
                    :class="{ 'is-zero': record.counts.gift_total_cny === 0 }"
                  >
                    金额 <b class="mono">¥{{ record.counts.gift_total_cny.toFixed(2) }}</b>
                  </span>
                </div>
              </div>
              <div class="count-group">
                <span class="count-group-label">产物</span>
                <div class="counts-grid">
                  <span class="count-chip" :class="{ 'is-zero': record.counts.clip_segments === 0 }"
                    >切片段
                    <b class="mono">{{ formatNumber(record.counts.clip_segments) }}</b></span
                  >
                  <span class="count-chip" :class="{ 'is-zero': record.counts.archive_lines === 0 }"
                    >场次档案
                    <b class="mono">{{ formatNumber(record.counts.archive_lines) }} 行</b></span
                  >
                  <span class="count-chip" :class="{ 'is-zero': record.counts.commitments === 0 }"
                    >承诺 <b class="mono">{{ formatNumber(record.counts.commitments) }} 条</b></span
                  >
                </div>
              </div>
              <div class="count-group">
                <span class="count-group-label">模型</span>
                <div class="counts-grid">
                  <span class="count-chip" :class="{ 'is-zero': record.counts.llm_calls === 0 }"
                    >模型调用
                    <b class="mono">{{ formatNumber(record.counts.llm_calls) }} 次</b></span
                  >
                  <span class="count-chip" :class="{ 'is-zero': record.counts.llm_cost === 0 }"
                    >花费 <b class="mono">¥{{ record.counts.llm_cost.toFixed(2) }}</b></span
                  >
                  <!-- 失败笔数只在有失败时出现：零失败是常态，常显只会变成噪音 -->
                  <span v-if="record.counts.llm_failed > 0" class="count-chip">
                    请求失败 <b class="mono">{{ formatNumber(record.counts.llm_failed) }} 笔</b>
                  </span>
                </div>
              </div>
            </div>
          </div>

          <!-- 下播之后 -->
          <div v-if="timelineSteps.length" class="detail-block">
            <h2 class="block-title">下播之后</h2>
            <div class="timeline">
              <div v-for="step in timelineSteps" :key="step.label" class="timeline-step">
                <span class="timeline-label">{{ step.label }}</span>
                <span class="mono timeline-time">{{ step.time }}</span>
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- 更多与删除 -->
      <footer class="detail-footer">
        <el-button size="small" link @click="emit('changeKind', record.item)"> 改类型 </el-button>
        <span class="footer-sep">·</span>
        <el-button size="small" link @click="emit('export')">导出数据包</el-button>
        <span class="grow" />
        <el-button size="small" type="danger" plain @click="emit('remove', record.item)">
          删除
        </el-button>
      </footer>
    </template>

    <div v-else-if="loading" class="detail-placeholder">
      <el-skeleton :rows="4" animated />
    </div>
    <div v-else class="detail-placeholder">
      {{ missing ? '这场不存在（可能已被删除）。' : '在左边选一场。' }}
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import {
  WEEKDAY_NAMES_CN,
  kindLabel,
  sessionDurationLabel,
  sessionStateLabel,
  sessionSummary,
  sourceLabel,
} from '@/utils/sessionManager';
import { formatTimeHM, formatDateMD, formatNumber } from '@/utils/format';
import type { SessionRecordResponse } from '@/types/session';

const props = defineProps<{
  record: SessionRecordResponse | null;
  loading: boolean;
  /** 深链指向不存在的场次 */
  missing: boolean;
  /** 当前时刻（共享时钟，毫秒） */
  nowMs: number;
  /** 窄屏下详情替换列表时显示返回按钮 */
  showBack: boolean;
  /** 概览与标题生成中（"重新生成"按钮转 loading，期间不可重复触发） */
  regenerating: boolean;
}>();

const emit = defineEmits<{
  saveTitle: [item: SessionRecordResponse['item'], title: string];
  saveNotes: [item: SessionRecordResponse['item'], notes: string];
  regenerateOverview: [item: SessionRecordResponse['item']];
  changeKind: [item: SessionRecordResponse['item']];
  remove: [item: SessionRecordResponse['item']];
  export: [];
  back: [];
}>();

const item = computed(() => props.record?.item ?? null);

/** 重新生成入口只给已下播的场次（进行中的素材还没长全，下播收尾时会自动生成） */
const canRegenerateOverview = computed(() => item.value != null && item.value.state !== 'active');

/** 有内容标题：标题非空即算（开播默认时间名后端已置空，不会出现在 title 里） */
const isNamed = computed(() => item.value?.title != null && item.value.title !== '');

/** "这场发生了什么"块的取值：备注优先，空白备注视同没有备注 */
const summary = computed(() => {
  const target = item.value;
  return sessionSummary({ notes: target?.notes ?? null, overview: target?.overview ?? null });
});

const stateDisplay = computed(() => {
  const target = item.value;
  if (!target) return { label: '', tone: 'neutral' as const };
  return sessionStateLabel(
    target.state,
    target.settle_attempts,
    props.record?.max_settle_attempts ?? 3,
  );
});

/** 时刻行：MM-DD 周X HH:mm – HH:mm，跨天结束侧带日期 */
const timeRange = computed(() => {
  const target = item.value;
  if (!target) return '';
  const start = new Date(target.started_at_ms);
  const weekday = WEEKDAY_NAMES_CN[start.getDay()] ?? '';
  const head = `${formatDateMD(target.started_at_ms)} ${weekday} ${formatTimeHM(target.started_at_ms)}`;
  if (target.ended_at_ms == null) return `${head} –`;
  const tail =
    start.toDateString() === new Date(target.ended_at_ms).toDateString()
      ? formatTimeHM(target.ended_at_ms)
      : `${formatDateMD(target.ended_at_ms)} ${formatTimeHM(target.ended_at_ms)}`;
  return `${head} – ${tail}`;
});

const durationLabel = computed(() => {
  const target = item.value;
  return target ? (sessionDurationLabel(target, props.nowMs) ?? '—') : '—';
});

// -------------------- 下播之后 --------------------

interface TimelineStep {
  label: string;
  time: string;
}

/** 开播 → 下播 → 整理完成 → 已审；彩排与升级前标记的场次没有整理与已审两步 */
const timelineSteps = computed<TimelineStep[]>(() => {
  const target = item.value;
  if (!target) return [];
  const timeOf = (ms: number | null): string => (ms == null ? '—' : formatTimeHM(ms));
  const steps: TimelineStep[] = [
    { label: '开播', time: formatTimeHM(target.started_at_ms) },
    { label: '下播', time: timeOf(target.ended_at_ms) },
  ];
  const skipSettle = target.kind === 'rehearsal' || target.state === 'migration_marked';
  if (!skipSettle) {
    steps.push({ label: '整理完成', time: timeOf(target.settled_at_ms) });
    steps.push({ label: '已审', time: timeOf(target.reviewed_at_ms) });
  }
  return steps;
});

// -------------------- 接着做（跳转地址） --------------------

const idText = computed(() => String(item.value?.live_session_id ?? ''));

const reviewLink = computed(() => ({ path: '/review', query: { session: idText.value } }));
const clipsLink = computed(() => ({ path: '/clips', query: { session: idText.value } }));
const replayLink = computed(() => ({ path: '/live', query: { session: idText.value } }));
const archiveLink = computed(() => ({
  path: '/memory',
  query: { tab: 'archive', session: idText.value },
}));
const llmLink = computed(() => {
  const target = item.value;
  if (!target) return { path: '/llm/history' };
  // 场次主键深链（?session=）：LLM 历史按明细行的场次归属精确筛选，失败请求
  // 与场后收尾调用都能覆盖（时间窗近似会漏这两类）
  return { path: '/llm/history', query: { session: idText.value } };
});

// -------------------- 标题就地编辑 --------------------

const titleEditing = ref(false);
const titleDraft = ref('');

function startTitleEdit(): void {
  titleDraft.value = isNamed.value ? (item.value?.title ?? '') : '';
  titleEditing.value = true;
}

function submitTitle(): void {
  const target = item.value;
  if (!target) return;
  emit('saveTitle', target, titleDraft.value);
  titleEditing.value = false;
}

// -------------------- 备注就地编辑 --------------------

const notesEditing = ref(false);
const notesDraft = ref('');

function startNotesEdit(): void {
  notesDraft.value = item.value?.notes ?? '';
  notesEditing.value = true;
}

function submitNotes(): void {
  const target = item.value;
  if (!target) return;
  emit('saveNotes', target, notesDraft.value);
  notesEditing.value = false;
}

// 换了场次就退出编辑态，别把上一场的草稿写进另一场
watch(
  () => item.value?.live_session_id,
  () => {
    titleEditing.value = false;
    titleDraft.value = '';
    notesEditing.value = false;
    notesDraft.value = '';
  },
);
</script>

<style scoped>
.session-detail-panel {
  display: flex;
  flex-direction: column;
  gap: 14px;
  min-height: 0;
  padding: 14px 18px;
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-lg);
  background: var(--bg-card);
  overflow-y: auto;
}

.detail-back {
  margin-bottom: -4px;
}

.detail-head {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.detail-title {
  margin: 0;
  font-size: 18px;
  font-weight: 650;
  color: var(--text-primary);
  cursor: pointer;
}

.detail-title:hover {
  color: var(--color-primary);
}

.detail-meta-line {
  display: flex;
  align-items: center;
  gap: 8px;
}

.meta-chip {
  padding: 1px 8px;
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-sm);
  background: var(--bg-hover);
  font-size: 12px;
  color: var(--text-secondary);
}

.state-tag {
  padding: 1px 8px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 600;
  background: var(--bg-hover);
  color: var(--text-secondary);
}

.state-tag.tone-danger {
  background: var(--color-danger-bg);
  color: var(--color-danger);
}

.state-tag.tone-warning {
  background: var(--color-warning-bg);
  color: var(--color-warning);
}

.state-tag.tone-primary {
  background: var(--bg-active);
  color: var(--color-primary);
}

.time-strip {
  display: flex;
  align-items: baseline;
  gap: 8px;
  font-size: 13px;
  color: var(--text-primary);
}

.grow {
  flex: 1;
}

.time-duration {
  font-size: 12px;
  color: var(--text-secondary);
}

/* 未命名的场次：时刻行自己当标题 */
.time-strip.is-heading {
  margin: 0;
  font-size: 18px;
  font-weight: 650;
}

.time-strip.is-heading .time-duration {
  font-size: 12px;
  font-weight: 400;
}

.title-edit {
  display: flex;
  align-items: center;
  gap: 6px;
}

.detail-block {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.block-title {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--text-primary);
}

/* 概览块标题与"重新生成"按钮同行：按钮贴右，与正文间距由块容器的 gap 统一管 */
.overview-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

/* 概要是正文：14px、行高 1.8、行宽封顶约 620px；备注小标随文内联 */
.overview-text {
  margin: 0;
  max-width: 620px;
  font-size: 13px;
  line-height: 1.8;
  color: var(--text-regular);
  white-space: pre-wrap;
  word-break: break-word;
}

.overview-text .meta-chip {
  margin-right: 6px;
}

.overview-text.is-none {
  color: var(--text-placeholder);
}

/* 主体四块的容器：窄屏单栏；≥1400px 视口两栏（左列正文、右列产物） */
.detail-body {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 14px;
}

.detail-col {
  display: flex;
  flex-direction: column;
  gap: 14px;
  min-width: 0;
}

@media (min-width: 1400px) {
  .detail-body {
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  }
}

.counts-groups {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.count-group {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.count-group-label {
  font-size: 11px;
  color: var(--text-placeholder);
}

.counts-grid {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 14px;
}

.count-chip {
  font-size: 12px;
  color: var(--text-secondary);
  white-space: nowrap;
}

.count-chip b {
  margin-left: 2px;
  font-weight: 600;
  color: var(--text-primary);
}

/* 值为 0 的数字弱化成占位色（不隐藏：0 与"没统计"是两回事） */
.count-chip.is-zero,
.count-chip.is-zero b {
  color: var(--text-placeholder);
}

.timeline {
  display: flex;
  flex-direction: column;
  gap: 4px;
  max-width: 320px;
}

.timeline-step {
  display: flex;
  justify-content: space-between;
  gap: 16px;
  font-size: 12px;
}

.timeline-label {
  color: var(--text-secondary);
}

.timeline-time {
  color: var(--text-primary);
}

.next-links {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 16px;
}

.next-link {
  font-size: 13px;
  color: var(--text-secondary);
  text-decoration: none;
}

/* 去复盘是最常用的出口，保持主色；其余悬停转主色 */
.next-link.is-primary,
.next-link:hover {
  color: var(--color-primary);
}

.next-link:hover {
  text-decoration: underline;
}

.notes-text {
  margin: 0;
  max-width: 620px;
  font-size: 13px;
  line-height: 1.7;
  color: var(--text-regular);
  white-space: pre-wrap;
  word-break: break-word;
}

.notes-text.is-none {
  color: var(--text-placeholder);
}

/* 备注块是纵向 flex 容器，按钮作为 flex 项会被拉满整块面板宽，
   文字居中后看起来像浮在面板正中的一个孤零零的词；贴回左边缘 */
.notes-btn {
  align-self: flex-start;
}

.notes-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}

.detail-footer {
  display: flex;
  align-items: center;
  gap: 4px;
  padding-top: 8px;
  border-top: 1px solid var(--border-color-light);
}

.footer-sep {
  color: var(--text-placeholder);
}

.detail-placeholder {
  padding: 48px 16px;
  text-align: center;
  font-size: 13px;
  color: var(--text-placeholder);
}
</style>
