<!--
  SessionReview - 场次复盘页（只读聚合，仅单场分析）

  壳只保留三类职责：选场器协调（useSessionSelection 组合式：上一场/可搜索下拉/
  下一场/回到最新 + ?session= 深链）、复盘聚合与单场数据的取数编排、页面级错误
  提示与深入入口；各内容面板在 components/session-review/ 面板组件族（场次档案
  复用记忆页的 ArchiveLineList）。面板公共样式在 styles/session-review.css
  （rv- 前缀），面板独有样式在各组件 scoped 块。
  布局按四个问题组织：这场怎么样（记分板）→ 哪里不对劲（体检结论条，前端纯函数
  判定）→ 具体是什么（明细段两栏：左列流程单/输入 tokens/用量/决策分布，右列观众/
  场内事件/工具调用）→ 材料段（档案/台词/线索/报告四合一 tab，复核删行动线）。
  全部数字来自后端结构化聚合（GET /api/v1/review，单 session_id）；体检判定在
  前端纯函数（utils/sessionReview 的 buildFindings），后端只出数据不做判定；
  深挖取证不在本页——带数字开 AI 会话。
-->
<template>
  <div class="session-review">
    <header class="review-head">
      <div>
        <h1 class="page-title">场次复盘</h1>
        <p class="review-sub">
          只读聚合 · 仅单场分析 · 体检结论为程序规则判定 · 深挖取证走 AI 会话
        </p>
      </div>
      <div class="review-actions">
        <el-button
          class="review-nav-btn"
          :disabled="!canGoPrev || sessionsLoading || loading"
          @click="goPrev"
        >
          ◀ 上一场
        </el-button>
        <el-select
          :model-value="selectedId"
          filterable
          fit-input-width
          popper-class="review-session-select-popper"
          :filter-method="filterSessions"
          placeholder="选择场次（可搜索时间/标题/概览）"
          class="review-select"
          :loading="sessionsLoading"
          @update:model-value="select"
        >
          <el-option
            v-for="item in filteredSessions"
            :key="item.live_session_id"
            :label="sessionLabel(item)"
            :value="item.live_session_id"
          >
            <!-- 两行选项由 SessionSelectOption 承载：第二行概览最多两行钳制 -->
            <SessionSelectOption :item="item" />
          </el-option>
        </el-select>
        <el-button
          class="review-nav-btn"
          :disabled="!canGoNext || sessionsLoading || loading"
          @click="goNext"
        >
          下一场 ▶
        </el-button>
        <el-button :disabled="sessionsLoading || loading" @click="goLatest">回到最新</el-button>
        <el-button
          class="review-refresh-btn"
          :loading="refreshing"
          :disabled="refreshing || sessionsLoading || loading"
          @click="handleRefresh"
        >
          刷新
        </el-button>
        <el-button type="primary" :disabled="selectedId === null" @click="exportPackage">
          导出数据包
        </el-button>
      </div>
    </header>
    <p v-if="headMeta" class="review-head-meta">{{ headMeta }}</p>
    <!-- 这场发生了什么：备注优先（带小标）、模型概览兜底，双空整行不显示 -->
    <p v-if="headSummary.text" class="review-head-overview">
      <span v-if="headSummary.fromNotes" class="review-overview-chip">备注</span
      >{{ headSummary.text }}
    </p>

    <el-alert
      v-if="errorMessage"
      :title="errorMessage"
      type="error"
      show-icon
      :closable="false"
      class="review-alert"
    />
    <el-alert
      v-else-if="review?.degraded"
      title="部分诊断事件天目录缺失（被清理或从未落盘），决策回合指标按现存数据降级"
      type="warning"
      show-icon
      :closable="false"
      class="review-alert"
    />
    <!-- 选中彩排场：默认选中不会落在彩排场，出现即用户显式选择——明示模拟数据可能混入 -->
    <el-alert
      v-if="includesRehearsal"
      title="选中彩排场：彩排场的观众侧数据可能为模拟，统计仅作调试参考"
      type="warning"
      show-icon
      :closable="false"
      class="review-alert"
    />

    <template v-if="review">
      <!-- ①记分板：五组一排（内容/节奏/模型资源/游戏与任务/链路与工具），异常色点前置 -->
      <ReviewScoreBoard :review="review" />

      <!-- ②体检结论条：命中规则独立成行，未命中折叠，全正常一行（纯函数判定） -->
      <ReviewFindingsBar :result="findingsResult" :links="findingLinks" />

      <ReviewDecisionBars
        :distribution="review.decisions.distribution"
        :total="review.decisions.total"
      />

      <!-- ③明细段：左列过程与资源（流程单/输入 tokens/用量），右列观众/场内事件/工具调用；
           右列无内容时左列占满 -->
      <div class="detail-section" :class="{ 'detail-section--single': !hasRightColumn }">
        <div class="detail-col">
          <!-- 流程单执行（rundown_transitions 事实行重放，含占全场列） -->
          <RundownExecutionCard v-if="rundown && rundown.segments.length" :rundown="rundown" />
          <InputTokensChartCard
            :series="review.input_token_series"
            :max-prompt-tokens="review.llm.overall.max_prompt_tokens"
          />
          <LlmUsageCard :llm="review.llm" />
        </div>
        <div v-if="hasRightColumn" class="detail-col">
          <!-- 观众构成 + 场内事件（类型 chips 筛选 + 搜索，逐条锚定跳转回看）+ 工具调用 -->
          <SessionViewersCard v-if="review.viewers" :viewers="review.viewers" />
          <GameEventsCard
            v-if="review.game.items.length"
            :game="review.game"
            :session-id="sessionId ?? 0"
          />
          <ReviewToolsCard :tools="review.tools" />
          <!-- 本场她记的问题（空场与加载中卡片自身不渲染） -->
          <ProblemFeedbackCard v-if="sessionId !== null" :session-id="sessionId" />
        </div>
      </div>

      <!-- ④材料段：复核材料四合一 tab（删行动线） -->
      <el-tabs v-if="sessionId !== null" v-model="materialTab" class="material-tabs">
        <el-tab-pane label="场次档案" name="archive">
          <ReviewArchiveCard
            flat
            :lines="archiveLines"
            :loading="archiveLoading"
            :error="archiveError"
            :action-error="archiveActionError"
            :busy-line-id="archiveBusyLineId"
            @delete="removeArchiveLine"
          />
        </el-tab-pane>
        <el-tab-pane label="本场台词" name="speech">
          <ReviewSpeechCard
            flat
            :lines="speechLines"
            :loading="speechLoading"
            :error="speechError"
            :action-error="speechActionError"
            :busy-chat-id="speechBusyChatId"
            @delete="removeSpeechLine"
          />
        </el-tab-pane>
        <el-tab-pane label="本场记忆线索" name="cues">
          <ReviewCuesCard flat :items="cues" :loading="cueLoading" :error="cueError" />
        </el-tab-pane>
        <!-- 复盘报告（logs/reviews 可视化页，由直播复盘流程离线生成；仅已生成时渲染） -->
        <el-tab-pane v-if="reportSrc" label="复盘报告" name="report">
          <ReviewReportFrame flat :src="reportSrc" />
        </el-tab-pane>
      </el-tabs>

      <!-- 深入入口 -->
      <section class="rv-panel">
        <div class="rv-panel-title">深入入口</div>
        <div class="rv-links">
          <router-link class="rv-link" :to="eventReviewLink">事件回看 · 本场预过滤</router-link>
          <router-link class="rv-link" :to="llmHistoryLink">LLM 历史 · 本场预过滤</router-link>
          <span class="rv-link-hint"
            >告警叙事与关键事件拣选不在本页——带着上面的数字开 AI 会话深挖</span
          >
        </div>
      </section>
    </template>
    <el-empty v-else-if="!errorMessage && !loading" description="选择一场直播查看复盘聚合" />
  </div>
</template>

<script setup lang="ts">
/**
 * 场次复盘页 —— 单场只读复盘聚合视图
 *
 * keep-alive 生命周期语义：本页被外层路由 `<keep-alive>` 缓存，页面自身不含持续
 * 定时器、事件订阅或 WebSocket；选场器（含上一场/下一场换班）与 `?session=` 深链
 * 的换班协调（含首次挂载与切回静默刷新）在 useSessionSelection 组合式内，其
 * docstring 是该状态机规则的事实源。
 */
import { computed, nextTick, ref, watch } from 'vue';
import { ElMessage } from 'element-plus';
import { commitmentsApi, liveSessionsApi, reviewApi } from '@/api';
import type {
  ArchiveLineItem,
  ReviewSpeechLine,
  SessionReviewResponse,
  SessionRundownExecutionResponse,
} from '@/types';
import { getApiErrorMessage } from '@/utils/apiError';
import { confirmAction } from '@/utils/confirmAction';
import { useArchiveLines } from '@/composables/useArchiveLines';
import { useSessionSelection } from '@/composables/session-review/useSessionSelection';
import { useSessionReviewCues } from '@/composables/session-review/useSessionReviewCues';
import { useSessionReviewSpeech } from '@/composables/session-review/useSessionReviewSpeech';
import {
  buildFindings,
  consoleReplayLink,
  formatDurationMs,
  minSlowThresholdMs,
  type FindingKey,
} from '@/utils/sessionReview';
import { formatTimeHMS } from '@/utils/format';
import { sessionSummary, sourceLabel } from '@/utils/sessionManager';
import ReviewArchiveCard from '@/components/session-review/ReviewArchiveCard.vue';
import SessionSelectOption from '@/components/session-review/SessionSelectOption.vue';
import ReviewDecisionBars from '@/components/session-review/ReviewDecisionBars.vue';
import ReviewFindingsBar from '@/components/session-review/ReviewFindingsBar.vue';
import ReviewScoreBoard from '@/components/session-review/ReviewScoreBoard.vue';
import ReviewCuesCard from '@/components/session-review/ReviewCuesCard.vue';
import ReviewReportFrame from '@/components/session-review/ReviewReportFrame.vue';
import ReviewSpeechCard from '@/components/session-review/ReviewSpeechCard.vue';
import ReviewToolsCard from '@/components/session-review/ReviewToolsCard.vue';
import RundownExecutionCard from '@/components/session-review/RundownExecutionCard.vue';
import SessionViewersCard from '@/components/session-review/SessionViewersCard.vue';
import InputTokensChartCard from '@/components/session-review/InputTokensChartCard.vue';
import LlmUsageCard from '@/components/session-review/LlmUsageCard.vue';
import GameEventsCard from '@/components/session-review/GameEventsCard.vue';
import ProblemFeedbackCard from '@/components/session-review/ProblemFeedbackCard.vue';
import '@/styles/session-review.css';

const refreshing = ref(false);
const review = ref<SessionReviewResponse | null>(null);
const loading = ref(false);
const errorMessage = ref('');

const {
  sessions,
  filteredSessions,
  filterSessions,
  sessionsLoading,
  selectedId,
  endedOrdered,
  select,
  goPrev,
  goNext,
  goLatest,
  loadSessions,
  sessionLabel,
} = useSessionSelection({ errorMessage });

/** 当前选中场次的 id（null=尚无选择） */
const sessionId = selectedId;

/** 上一场/下一场按钮可用性：选中场在已结束场次序列里有相邻场才可用 */
const selectedIndex = computed(() =>
  endedOrdered.value.findIndex(item => item.live_session_id === selectedId.value),
);
const canGoPrev = computed(() => selectedIndex.value > 0);
const canGoNext = computed(
  () => selectedIndex.value >= 0 && selectedIndex.value < endedOrdered.value.length - 1,
);

/** 流程单执行回看（未装配/无事实行时为 null，面板整体隐藏） */
const rundown = ref<SessionRundownExecutionResponse | null>(null);

/**
 * 本场档案行：切场语义与记忆页档案面板共用同一组合式（切场先清空、过期响应
 * 丢弃、错误与空态分开）；删除后原地重拉这一场。
 */
const {
  lines: archiveLines,
  loading: archiveLoading,
  error: archiveError,
  load: loadArchive,
} = useArchiveLines();
const archiveBusyLineId = ref<number | null>(null);
/** 删除档案行的失败原因（加载错误由组合式管；这里只影响提示，不藏列表） */
const archiveActionError = ref('');

/** 本场台词：逐句可删，删除会连带删掉引用它的档案行（同组合式负责 busy 与错误） */
const {
  items: speechLines,
  loading: speechLoading,
  error: speechError,
  actionError: speechActionError,
  busyChatId: speechBusyChatId,
  load: loadSpeech,
  remove: deleteSpeech,
} = useSessionReviewSpeech();

/** 本场记忆线索：只读加载（按来源的本地筛选在 ReviewCuesCard 内） */
const {
  items: cues,
  loading: cueLoading,
  error: cueError,
  load: loadCues,
} = useSessionReviewCues();

/** 复盘聚合请求序号与在途 Promise：快速换班或手动刷新时防乱序、防双发 */
let reviewSeq = 0;
let inFlightReview: Promise<void> | null = null;

watch(selectedId, () => {
  void loadReview();
});

/** 工具栏「刷新」：重拉场次列表与当前复盘数据，加载态防重复点击 */
async function handleRefresh(): Promise<void> {
  if (refreshing.value || sessionsLoading.value || loading.value) return;
  refreshing.value = true;
  try {
    const beforeId = selectedId.value;
    const ok = await loadSessions('manual');
    if (!ok) return;
    if (selectedId.value !== beforeId) {
      // 列表刷新已自动切到更新的默认场次，等待 watch 触发的 loadReview 完成即可，不重复发请求
      await nextTick();
      if (inFlightReview) await inFlightReview;
    } else if (selectedId.value !== null || review.value !== null) {
      await loadReview();
    }
  } finally {
    refreshing.value = false;
  }
}

function loadReview(): Promise<void> {
  const seq = ++reviewSeq;
  const task = (async (): Promise<void> => {
    loading.value = true;
    errorMessage.value = '';
    try {
      const resp = await reviewApi.get(selectedId.value ?? undefined);
      if (seq !== reviewSeq) return;
      review.value = resp.data;
    } catch (error) {
      if (seq !== reviewSeq) return;
      review.value = null;
      errorMessage.value = getApiErrorMessage(error, '复盘聚合加载失败');
    } finally {
      if (seq === reviewSeq) loading.value = false;
    }
    if (seq !== reviewSeq) return;
    archiveActionError.value = '';
    // 单场的几块互不依赖：并行加载，互不阻塞
    await Promise.all([
      loadRundown(),
      loadArchive(sessionId.value),
      loadSpeech(sessionId.value),
      loadCues(sessionId.value),
    ]);
  })();
  inFlightReview = task;
  void task.finally(() => {
    if (inFlightReview === task) inFlightReview = null;
  });
  return task;
}

/** 流程单执行加载；接口不可用/无事实行按无数据降级（面板隐藏） */
async function loadRundown(): Promise<void> {
  const id = selectedId.value;
  if (review.value === null || id === null) {
    rundown.value = null;
    return;
  }
  try {
    const resp = await liveSessionsApi.rundownExecution(id);
    rundown.value = resp.data;
  } catch {
    rundown.value = null;
  }
}

/** 删一行档案：二次确认后调接口，成功原地重拉本场档案（不整体刷新复盘） */
async function removeArchiveLine(line: ArchiveLineItem): Promise<void> {
  if (
    !(await confirmAction(
      `删除档案行「${line.text}」？删掉后这一行不会再出现在下一场开播的回忆里，也不影响承诺表。`,
      '删除档案行',
    ))
  ) {
    return;
  }
  archiveBusyLineId.value = line.id;
  archiveActionError.value = '';
  try {
    await commitmentsApi.deleteArchiveLine(line.id);
    await loadArchive(sessionId.value, { clearLines: false });
  } catch (error) {
    archiveActionError.value = getApiErrorMessage(error, '删除档案行失败');
  } finally {
    archiveBusyLineId.value = null;
  }
}

/**
 * 删一句台词：二次确认后调接口；成功刷新台词与档案两块——引用这句的档案行
 * 会被后端一起删掉，承诺保留但原话清空（记忆页显示"原句已删除"）。
 */
async function removeSpeechLine(line: ReviewSpeechLine): Promise<void> {
  const ok = await confirmAction(
    '删除这句台词？引用它的档案行会一起删除；对它的承诺会保留并显示「原句已删除」。此操作不可恢复。',
    '删除这句台词',
  );
  if (!ok) return;
  const result = await deleteSpeech(line.chat_id);
  if (result === null) return;
  const notes = ['已删除这句台词'];
  if (result.archive_lines_removed > 0)
    notes.push(`同时删掉 ${result.archive_lines_removed} 行档案`);
  if (result.commitments_cleared > 0)
    notes.push(`${result.commitments_cleared} 条承诺的原话已标为删除`);
  ElMessage.success(notes.join('；'));
  await Promise.all([
    loadSpeech(sessionId.value, { clearLines: false }),
    loadArchive(sessionId.value, { clearLines: false }),
  ]);
}

/** 页头场次信息行（#id · 标题 · 起止时间 · 时长 · 来源） */
const headMeta = computed<string>(() => {
  const s = review.value?.session;
  if (!s) return '';
  const endLabel = s.ended_at_ms !== null ? formatTimeHMS(s.ended_at_ms) : '进行中';
  return [
    `场次 #${s.live_session_id}`,
    s.title ?? '',
    `${formatTimeHMS(s.started_at_ms)}–${endLabel}`,
    formatDurationMs(s.duration_ms),
    `来源 ${sourceLabel(s.source)}`,
  ]
    .filter(Boolean)
    .join(' · ');
});

/**
 * 页头"这场发生了什么"概览：备注优先、模型概览兜底（与场次管理页同一取值
 * 口径 sessionSummary）；双空返回空文本，整行不显示。
 */
const headSummary = computed<{ text: string; fromNotes: boolean }>(() => {
  const item = sessions.value.find(i => i.live_session_id === selectedId.value);
  return item ? sessionSummary(item) : { text: '', fromNotes: false };
});

/** 选中彩排场：模拟观众数据可能混入统计（默认选中只认正式场，出现即显式选择） */
const includesRehearsal = computed<boolean>(() =>
  sessions.value.some(
    item => item.kind === 'rehearsal' && item.live_session_id === selectedId.value,
  ),
);

/** 右列是否有内容（观众/场内事件/工具调用至少一项有数） */
const hasRightColumn = computed<boolean>(() => {
  const r = review.value;
  if (!r) return false;
  return Boolean(r.viewers || r.game.items.length || r.tools.by_tool.length);
});

/** 材料段当前 tab（档案/台词/线索/报告） */
const materialTab = ref('archive');

/** 复盘报告 iframe 地址（静态路由 /api/v1/review/files/ 下，同目录相对引用自解析） */
const reportSrc = computed<string | null>(() => {
  const file = review.value?.report_file;
  return file ? `/api/v1/review/files/${encodeURIComponent(file)}` : null;
});

/** 控制台回看深链（本场预过滤；at=时刻锚点） */
function replayLink(atMs?: number): string {
  return sessionId.value !== null ? consoleReplayLink(sessionId.value, atMs) : '/live';
}

const eventReviewLink = computed<string>(() =>
  sessionId.value !== null ? `/live?session=${sessionId.value}` : '/live',
);

const llmHistoryLink = computed<string>(() => {
  const r = review.value;
  if (!r || !r.window_start_ms) return '/llm/history';
  return `/llm/history?start_time=${r.window_start_ms}&end_time=${r.window_end_ms}`;
});

/** 体检结论判定（前端纯函数，含流程单环节停留检查） */
const findingsResult = computed(() =>
  review.value
    ? buildFindings(review.value, { rundownSegments: rundown.value?.segments })
    : { findings: [], normalChecks: [] },
);

/** 体检结论各检查项的跳转链接（按 key 配，无链接的检查不出跳转） */
const findingLinks = computed<Partial<Record<FindingKey, string>>>(() => {
  const links: Partial<Record<FindingKey, string>> = {};
  const r = review.value;
  if (!r) return links;
  if (r.speech.longest_silence_start_ms != null) {
    links.silence = replayLink(r.speech.longest_silence_start_ms);
  }
  if (r.decisions.latency.max_at_ms != null) {
    links.latency_p90 = replayLink(r.decisions.latency.max_at_ms);
  }
  if (r.llm.overall.failed_calls > 0 && r.window_start_ms) {
    links.llm_failed = `${llmHistoryLink.value}&success_only=false`;
  }
  if (r.llm.overall.slow_calls > 0 && r.window_start_ms) {
    links.slow_calls = `${llmHistoryLink.value}&latency_gt_ms=${minSlowThresholdMs(r.llm.slow_thresholds ?? {}, r.default_slow_threshold_ms)}`;
  }
  links.task_failure = eventReviewLink.value;
  links.tts = eventReviewLink.value;
  links.tool_failure_rate = eventReviewLink.value;
  links.unknown_tool = eventReviewLink.value;
  links.circuit = eventReviewLink.value;
  if (rundown.value?.segments.length) {
    // 环节起点回看：取超预计最严重环节的进入时刻
    const worst = [...rundown.value.segments]
      .filter(seg => seg.expected_ms !== null && seg.expected_ms > 0 && seg.dwell_ms > 0)
      .sort((a, b) => b.dwell_ms / (b.expected_ms ?? 1) - a.dwell_ms / (a.expected_ms ?? 1))[0];
    if (worst) links.dwell = replayLink(worst.entered_at_ms);
  }
  return links;
});

function exportPackage(): void {
  // 同源直链下载（浏览器接管 zip 流式响应）
  const url = reviewApi.exportUrl(selectedId.value ?? undefined);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = '';
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
}
</script>

<style scoped>
.session-review {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.review-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
  flex-wrap: wrap;
}

.review-head h1 {
  margin: 0 0 4px;
}

.review-sub {
  margin: 0;
  color: var(--text-secondary);
  font-size: 13px;
}

/* 页头场次信息行（标题行下方，场次元数据从原 chips 条挪入） */
.review-head-meta {
  margin: -8px 0 0;
  color: var(--text-secondary);
  font-size: 13px;
  font-variant-numeric: tabular-nums;
}

/* 页头"这场发生了什么"概览行：两行钳制，超长省略 */
.review-head-overview {
  margin: -4px 0 0;
  color: var(--text-secondary);
  font-size: 13px;
  line-height: 1.5;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

/* 概览来自运营备注时的小标（与场次管理页 meta-chip 同形，本页自持一份） */
.review-overview-chip {
  display: inline-block;
  margin-right: 6px;
  padding: 1px 8px;
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-sm);
  background: var(--bg-hover);
  font-size: 12px;
  color: var(--text-secondary);
}

.review-actions {
  display: flex;
  gap: 8px;
  align-items: center;
  flex-wrap: wrap;
}

.review-select {
  min-width: 280px;
}

.review-alert {
  border-radius: var(--radius-md);
}

/* 明细段：左列过程与资源、右列观众/事件/工具；右列无内容时左列占满 */
.detail-section {
  display: grid;
  grid-template-columns: 1.4fr 1fr;
  gap: 16px;
  align-items: start;
}

.detail-section--single {
  grid-template-columns: 1fr;
}

.detail-col {
  display: flex;
  flex-direction: column;
  gap: 16px;
  min-width: 0;
}

@media (max-width: 1100px) {
  .detail-section,
  .detail-section--single {
    grid-template-columns: 1fr;
  }
}
</style>

<style>
/*
 * 选场下拉面板的选项高度覆盖（popper teleport 到 body，scoped 样式不生效，
 * 用 popper-class 限定作用范围）。Element Plus 默认给选项 34px 定高 + nowrap，
 * 是两行选项被挤扁的根因：放开定高与不换行，行内排版交给选项组件自己的样式。
 */
.review-session-select-popper .el-select-dropdown__item {
  height: auto;
  padding: 8px 16px;
  white-space: normal;
}
</style>
