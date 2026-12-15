<!--
  运行总览（直播间状态板）

  首页只回答运营视角的四个问题：
  - 她在正常陪观众聊吗？（直播对话流 + 决策心跳）
  - 她卡住了吗 / 出错了吗？（结论条 + 主播体征）
  - 花多少？（今日成本 / 调用）
  - 节目到哪了？（基座一行末尾）

  组件启停、批量控制、运行时元信息（版本 / Python / 入口 URL）
  归 /collectors、/agents、/tools 各页管辖，首页不重复承载。
-->
<template>
  <div class="dashboard stagger-in">
    <!-- 致命模型故障醒目告警（仅余额不足 / 鉴权失败 / 持续连不上触发，可重试瞬时错误不入表） -->
    <section
      v-if="fatalFaultAlerts.length > 0"
      class="fatal-fault-banner"
      role="alert"
      aria-live="assertive"
    >
      <div class="fatal-fault-head">
        <span class="fatal-fault-badge">模型不可用 · 需运营处理</span>
        <span class="fatal-fault-hint">派活重试不会自行恢复，请充值、检查密钥或修复端点连接</span>
      </div>
      <ul class="fatal-fault-list">
        <li v-for="alert in fatalFaultAlerts" :key="alert.profile" class="fatal-fault-item">
          <strong class="fatal-fault-summary">{{ alert.summary }}</strong>
          <span v-if="alert.modelsText" class="fatal-fault-models mono">
            模型：{{ alert.modelsText }}
          </span>
        </li>
      </ul>
    </section>

    <!-- 结论条 -->
    <header class="verdict-bar" :class="`is-${verdict.tone}`">
      <div class="verdict-lamp">
        <span
          class="verdict-dot"
          :class="{ 'is-live': verdict.tone === 'live' }"
          aria-hidden="true"
        />
        <span class="verdict-label">{{ verdict.phrase }}</span>
        <span v-if="verdict.detail" class="verdict-detail">{{ verdict.detail }}</span>
      </div>
      <div class="verdict-meta">
        <span class="verdict-meta-item mono">运行时长 {{ formatUptime(uptimeMs) }}</span>
        <span class="verdict-meta-sep" aria-hidden="true">·</span>
        <span class="verdict-meta-item mono">今日成本 {{ todayCostText }}</span>
        <span v-if="todayCostSubText" class="verdict-meta-sub mono">{{ todayCostSubText }}</span>
        <span class="verdict-meta-sep" aria-hidden="true">·</span>
        <span class="verdict-meta-item mono">今日调用 {{ todayCallsText }}</span>
        <span class="verdict-meta-sep" aria-hidden="true">·</span>
        <div class="verdict-proactive">
          <span class="verdict-meta-item">主动发言</span>
          <el-switch
            v-model="proactiveEnabled"
            :loading="proactiveToggling"
            @change="onProactiveToggle"
          />
        </div>
        <el-button class="verdict-eventlog" type="primary" plain @click="goEventLog">
          事件流
        </el-button>
      </div>
    </header>

    <!-- 记忆整理与审核一行提醒（无待办不占位置） -->
    <section
      v-if="memoryReminder"
      class="memory-reminder-strip"
      :class="`is-${memoryReminder.tone}`"
      aria-label="记忆待办提醒"
    >
      <span class="memory-reminder-tag">记忆台账</span>
      <span class="memory-reminder-text">{{ memoryReminder.text }}</span>
      <span class="grow" />
      <a class="card-link" href="/memory" @click.prevent="router.push('/memory')">去记忆页处理</a>
    </section>

    <!-- 主网格：直播对话流（hero） + 主播体征 / 活动脉搏（右列） -->
    <section class="main-grid">
      <article class="card feed-card">
        <div class="card-head">
          <h2 class="card-title">直播对话流</h2>
          <span class="card-hint">最近 {{ liveEntries.length }} 条 · 实时折叠</span>
          <span class="grow" />
          <a class="card-link" href="/live" @click.prevent="router.push('/live')">打开直播控制台</a>
        </div>
        <div class="feed-scroll">
          <FeedTimeline :entries="liveEntries" compact empty-text="暂无直播活动" />
        </div>
      </article>

      <div class="side-column">
        <article class="card vitals-card">
          <div class="card-head">
            <h2 class="card-title">主播体征</h2>
            <span class="card-hint">启动以来累计</span>
          </div>
          <div v-if="!streamerAvailable" class="vitals-empty">主播 Agent 未运行</div>
          <div v-else class="vitals-body">
            <div class="heartbeat-row">
              <span class="heartbeat-label">决策心跳</span>
              <span class="heartbeat-time mono" :class="`tone-${heartbeat.tone}`">
                {{ heartbeat.text }}
              </span>
            </div>
            <div class="funnel-row">
              <template v-for="(step, idx) in funnelSteps" :key="step.label">
                <span class="funnel-step">
                  <span class="funnel-value mono">{{ step.value }}</span>
                  <span class="funnel-label">{{ step.label }}</span>
                </span>
                <span v-if="idx < funnelSteps.length - 1" class="funnel-arrow" aria-hidden="true"
                  >→</span
                >
              </template>
              <span class="funnel-rate mono">{{ replyRateText }}</span>
            </div>
            <div class="fail-row">
              <span v-for="fail in failItems" :key="fail.key" class="fail-item">
                <span class="fail-label">{{ fail.label }}</span>
                <span class="fail-value mono" :class="{ 'is-warn': fail.value > 0 }">
                  {{ fail.value }}
                </span>
              </span>
            </div>
          </div>
        </article>

        <article class="card pulse-card">
          <div class="card-head">
            <h2 class="card-title">活动脉搏</h2>
            <span class="card-hint">近 60 分钟（本地缓冲）</span>
          </div>
          <PulseChart :series="pulseSeries" :labels="pulseLabels" :height="120" />
        </article>
      </div>
    </section>

    <!-- 今日统计条 -->
    <section class="stats-strip" aria-label="今日统计">
      <template v-for="(item, idx) in statsStrip" :key="item.key">
        <div v-if="idx > 0" class="stat-divider" aria-hidden="true" />
        <div class="stat-block">
          <span class="stat-num mono">{{ item.value }}</span>
          <span class="stat-key">{{ item.label }}</span>
          <span class="stat-cap">{{ item.window }}</span>
        </div>
      </template>
      <span class="grow" />
      <span class="stat-strip-tail">本地缓冲窗口</span>
    </section>

    <!-- 连接健康墙：开播前外部连接一眼可查 + 一键自检 -->
    <HealthWall />

    <!-- 基座一行 -->
    <footer class="infra-row" aria-label="基座状态">
      <a class="infra-link" href="/collectors" @click.prevent="router.push('/collectors')">
        <span>采集</span>
        <span class="mono">{{ infra.collectors.started }} / {{ infra.collectors.total }}</span>
        <span v-if="infra.collectors.idleNames.length > 0" class="infra-idle mono">
          （{{ infra.collectors.idleNames.join('、') }}）
        </span>
      </a>
      <span class="infra-sep" aria-hidden="true">·</span>
      <a class="infra-link" href="/tools" @click.prevent="router.push('/tools')">
        <span>工具熔断</span>
        <span class="mono" :class="{ 'is-warn': infra.tools.tripped > 0 }">
          {{ infra.tools.tripped }}
        </span>
      </a>
      <span class="infra-sep" aria-hidden="true">·</span>
      <a
        class="infra-link"
        :class="{ 'is-disabled': infra.rundown.unavailable }"
        href="/outline"
        @click.prevent="router.push('/outline')"
      >
        <span>节目</span>
        <span class="mono">{{ infra.rundown.text }}</span>
      </a>
      <span class="grow" />
    </footer>
  </div>
</template>

<script setup lang="ts">
import { computed, onActivated, onDeactivated, onMounted, ref, watch } from 'vue';
import { useRouter } from 'vue-router';
import { ElMessage } from 'element-plus';
import { storeToRefs } from 'pinia';
import { useSystemStore, useEventsStore } from '@/stores';
import {
  rundownApi,
  componentApi,
  commitmentsApi,
  liveSessionsApi,
  llmApi,
  playersApi,
  streamerApi,
  toolsApi,
  viewersApi,
} from '@/api';
import type {
  RundownStateResponse,
  LiveSessionListResponse,
  LLMHistoryStatistics,
  LLMUsageSummary,
  SettleListResponse,
  StreamerStatusResponse,
  ToolEntry,
} from '@/types';
import FeedTimeline from '@/components/live/FeedTimeline.vue';
import PulseChart from '@/components/dashboard/PulseChart.vue';
import HealthWall from '@/components/dashboard/HealthWall.vue';
import { EVENT } from '@/types/events';
import { useChartPalette } from '@/composables/useECharts';
import { useKeepAlivePolling } from '@/composables/useKeepAlivePolling';
import {
  buildFatalFaultAlerts,
  buildMemoryReminderLine,
  buildPulse,
  bufferCounts,
  formatUptime,
  heartbeatOf,
  verdictOf,
  type BucketWindow,
  type CollectorSummary,
} from '@/utils/dashboardInsight';
import { buildLiveEntries, type FeedEvent, type ShowEntry } from '@/utils/liveFeed';

const router = useRouter();
const systemStore = useSystemStore();
const eventsStore = useEventsStore();
const { status } = storeToRefs(systemStore);

// 运行状态（持续取自 system store）

const uptimeMs = computed(() => status.value?.uptime_ms ?? 0);

// 组件 / 工具 / 主播 / 流程单 / 场次（REST 周期刷）

const collectors = ref<CollectorSummary[]>([]);
const tools = ref<ToolEntry[]>([]);
const streamerStatus = ref<StreamerStatusResponse | null>(null);
const proactiveEnabled = ref(false);
const proactiveToggling = ref(false);

async function onProactiveToggle(value: string | number | boolean) {
  const enabled = Boolean(value);
  proactiveToggling.value = true;
  try {
    const resp = await streamerApi.toggleProactive({ enabled });
    ElMessage.success(resp.data.message || (enabled ? '主动发言已开启' : '主动发言已关闭'));
  } catch (error) {
    proactiveEnabled.value = !enabled;
    ElMessage.error(`切换失败: ${(error as Error).message}`);
  } finally {
    proactiveToggling.value = false;
  }
}
const viewerCount = ref<number>(0);
const rundownState = ref<RundownStateResponse | null>(null);
const sessions = ref<LiveSessionListResponse | null>(null);
const settleState = ref<SettleListResponse | null>(null);
const pendingCandidateTotal = ref<number>(0);

const memoryReminder = computed(() =>
  buildMemoryReminderLine({
    runningCount: settleState.value?.running_count ?? 0,
    pendingCount: settleState.value?.pending_count ?? 0,
    failedCount: settleState.value?.failed_count ?? 0,
    candidatePendingCount: pendingCandidateTotal.value,
    reviewPendingCount: settleState.value?.review_pending_count ?? 0,
  }),
);

const streamerAvailable = computed(() => streamerStatus.value?.available === true);

// LLM 今日统计 + 累计兜底

const llmStats = ref<LLMHistoryStatistics | null>(null);
const llmSummary = ref<LLMUsageSummary | null>(null);

/** Unix 毫秒：今日本地零点。用于截取今日聚合统计 */
function todayStartMs(): number {
  const now = new Date();
  now.setHours(0, 0, 0, 0);
  return now.getTime();
}

async function fetchLLM() {
  const [statsRes, summaryRes] = await Promise.allSettled([
    llmApi.getStatistics({ start_time: todayStartMs() }),
    llmApi.getUsageSummary(),
  ]);
  llmStats.value = statsRes.status === 'fulfilled' ? statsRes.value.data : null;
  llmSummary.value = summaryRes.status === 'fulfilled' ? summaryRes.value.data : null;
}

const todayCostText = computed(() => {
  const stats = llmStats.value;
  if (stats && stats.total_cost > 0) return `¥${stats.total_cost.toFixed(2)}`;
  if (stats && stats.total_requests > 0) return '¥0.00';
  return '¥—';
});

/** 累计兜底小字：仅在今日统计不可用但累计数据存在时显示 */
const todayCostSubText = computed(() => {
  if (llmStats.value && llmStats.value.total_requests > 0) return '';
  const summary = llmSummary.value;
  if (!summary || summary.total_cost <= 0) return '';
  return `累计 ¥${summary.total_cost.toFixed(2)}`;
});

const todayCallsText = computed(() => {
  const stats = llmStats.value;
  if (!stats) return '—';
  if (stats.total_requests === 0) return '0 次';
  const rate = Math.round(stats.success_rate * 100);
  return `${stats.total_requests} 次 · 成功率 ${rate}%`;
});

// 直播对话流：把 events 折叠成 ShowEntry 后取尾 15

const liveEntries = computed<ShowEntry[]>(() => {
  const events = eventsStore.events;
  const list = buildLiveEntries(events, new Set<string>());
  return list.slice(-15);
});

// 主播体征：决策心跳 + 漏斗 + 失败计数

const stats = computed(() => {
  const s = streamerStatus.value?.statistics ?? {};
  return {
    messages: s.total_messages ?? 0,
    batches: s.total_batches ?? 0,
    replies: s.total_replies ?? 0,
    proactive: s.total_proactive ?? 0,
    plannerFailures: s.planner_failures ?? 0,
    replyerFailures: s.replyer_failures ?? 0,
  };
});

const replyRateText = computed(() => {
  const m = stats.value.messages;
  if (m <= 0) return '回复率 —';
  return `回复率 ${((stats.value.replies / m) * 100).toFixed(1)}%`;
});

const funnelSteps = computed(() => [
  { label: '消息', value: stats.value.messages },
  { label: '批次', value: stats.value.batches },
  { label: '回复', value: stats.value.replies },
]);

const failItems = computed(() => [
  { key: 'planner', label: '决策失败', value: stats.value.plannerFailures },
  { key: 'replyer', label: '生成失败', value: stats.value.replyerFailures },
]);

const heartbeat = computed(() => heartbeatOf(eventsStore.events, Date.now()));

// 活动脉搏：60 分钟按分钟分桶的弹幕 / 发言双系列

// 柱色经 palette 运行时取值：canvas 不解析 CSS 变量
const chartPalette = useChartPalette();

function buildPulseWindow(events: FeedEvent[]): BucketWindow {
  return buildPulse(events, Date.now(), {
    audience: chartPalette.value.collectorColor,
    streamer: chartPalette.value.agentColor,
  });
}

const pulseWindow = computed(() => buildPulseWindow(eventsStore.events));
const pulseSeries = computed(() => pulseWindow.value.series);
const pulseLabels = computed(() => pulseWindow.value.labels);

// 今日缓冲窗口按类型分桶（仅取 room.message）

const bufferCountsValue = computed(() => bufferCounts(eventsStore.events));

interface StatItem {
  key: string;
  label: string;
  value: number;
  window: string;
}

const statsStrip = computed<StatItem[]>(() => [
  { key: 'danmaku', label: '弹幕', value: bufferCountsValue.value.danmaku, window: '缓冲' },
  { key: 'gift', label: '礼物', value: bufferCountsValue.value.gift, window: '缓冲' },
  { key: 'sc', label: 'SC', value: bufferCountsValue.value.superChat, window: '缓冲' },
  { key: 'enter', label: '进场', value: bufferCountsValue.value.enter, window: '缓冲' },
  { key: 'viewers', label: '观众', value: viewerCount.value, window: '入库以来' },
  { key: 'replies', label: '回复', value: stats.value.replies, window: '启动以来' },
  { key: 'proactive', label: '主动', value: stats.value.proactive, window: '启动以来' },
]);

// 结论条：异常 > 降级 > 直播中 > 空闲

const fatalFaultAlerts = computed(() => buildFatalFaultAlerts(status.value?.llm_fatal_faults));

const verdict = computed(() =>
  verdictOf(
    {
      tools: tools.value,
      events: eventsStore.events,
      collectors: collectors.value,
      streamerAvailable: streamerAvailable.value,
      sessions: sessions.value,
      llmFatalFaults: status.value?.llm_fatal_faults,
    },
    Date.now(),
  ),
);

// 基座一行：采集、工具熔断、节目

const infra = computed(() => {
  const total = collectors.value.length;
  const started = collectors.value.filter(c => c.is_started).length;
  const idle = collectors.value.filter(c => !c.is_started).map(c => c.name);
  const tripped = tools.value.filter(t => t.health?.state === 'tripped').length;

  let rundownText = '未加载';
  let unavailable = false;
  const snap = rundownState.value?.snapshot ?? null;
  if (snap?.status === 'running' || snap?.status === 'paused') {
    const cur = snap.current;
    rundownText = `环节 ${snap.index + 1}/${snap.total} · ${cur?.title ?? '环节'}`;
    if (snap.status === 'paused') rundownText += ' · 已暂停';
  } else if (snap?.status === 'done') {
    rundownText = '已完结';
  } else {
    unavailable = true;
    rundownText = '未加载';
  }

  return {
    collectors: { total, started, idleNames: idle.slice(0, 3) },
    tools: { tripped },
    rundown: { text: rundownText, unavailable },
  };
});

// 周期刷新（采集/工具/主播/节目/场次）：12s 快照轮询随激活态启停，
// 首屏快照由 onMounted 的显式拉取负责，轮询只做周期保鲜

async function refreshSnapshot(): Promise<void> {
  // 组件清单由 systemStore 轮询驱动（1s tick），这里只补独立 REST
  try {
    const [compResp, toolsResp, streamerResp, rundownResp, sessionsResp] = await Promise.all([
      componentApi.getAll(),
      toolsApi.list(),
      streamerApi.getStatus(),
      rundownApi.getState(),
      liveSessionsApi.list(),
    ]);
    collectors.value = compResp.data.collectors ?? [];
    tools.value = toolsResp.data.tools ?? [];
    streamerStatus.value = streamerResp.data;
    proactiveEnabled.value = streamerResp.data.config?.proactive_enabled ?? false;
    rundownState.value = rundownResp.data;
    sessions.value = sessionsResp.data;
  } catch {
    // 任一接口失败都保留旧值；结论条自然按缺失数据降级（直播中/降级/空闲）
  }

  // 观众数字独立取数：失败只保留旧值，不拖累上方整体快照
  try {
    // total 为全量观众数
    const viewersResp = await viewersApi.list({ limit: 1 });
    viewerCount.value = viewersResp.data.total;
  } catch {
    // 观众接口失败时保留旧值（显示 0）
  }

  // 记忆台账与候选待办计数（未装配返回 503 时静默略过，不影响首页）
  const [settleRes, viewerCandRes, playerCandRes] = await Promise.allSettled([
    commitmentsApi.getSettleState(),
    commitmentsApi.listCandidates('pending'),
    playersApi.listCandidates('pending'),
  ]);
  if (settleRes.status === 'fulfilled') {
    settleState.value = settleRes.value.data;
  }
  const viewerPending =
    viewerCandRes.status === 'fulfilled' ? viewerCandRes.value.data.pending_count : 0;
  const playerPending =
    playerCandRes.status === 'fulfilled' ? playerCandRes.value.data.pending_count : 0;
  if (viewerCandRes.status === 'fulfilled' || playerCandRes.status === 'fulfilled') {
    pendingCandidateTotal.value = viewerPending + playerPending;
  }
}

useKeepAlivePolling(() => void refreshSnapshot(), 12000);

// 收到 rundown.changed 时立即刷新流程单快照（避免等下个 12s tick）
watch(
  () => eventsStore.events[eventsStore.events.length - 1]?.type,
  type => {
    if (type === EVENT.rundownChanged)
      void rundownApi.getState().then(r => (rundownState.value = r.data));
  },
);

// 工具函数

function goEventLog(): void {
  router.push('/eventlog');
}

// 生命周期

onMounted(async () => {
  await systemStore.fetchStatus();
  void eventsStore.backfill();
  await refreshSnapshot();
  void fetchLLM();
});

// keep-alive 全路由下 onUnmounted 不会触发：1s 系统轮询在此手动启停
//（引用计数共享语义在 systemStore 内），12s 快照轮询已由 useKeepAlivePolling 声明
onActivated(() => {
  systemStore.startPolling(1000);
});

onDeactivated(() => {
  systemStore.stopPolling();
});
</script>

<style scoped>
.dashboard {
  max-width: 1600px;
  margin: 0 auto;
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}

/* 共享卡片骨架 */
.card {
  background: var(--bg-card);
  border-radius: var(--radius-lg);
  border: 1px solid var(--border-color-light);
  padding: var(--spacing-md) var(--spacing-lg);
  display: flex;
  flex-direction: column;
  min-height: 0;
}
.card-head {
  display: flex;
  align-items: baseline;
  gap: var(--spacing-sm);
  margin-bottom: var(--spacing-md);
}
.card-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
  margin: 0;
}
.card-hint {
  font-size: 11px;
  color: var(--text-placeholder);
}
.card-link {
  font-size: 12px;
  font-weight: 500;
  color: var(--color-primary);
  cursor: pointer;
}
.card-link:hover {
  color: var(--color-primary-light);
}
/* 致命模型故障醒目告警 */
.fatal-fault-banner {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  padding: var(--spacing-md) var(--spacing-lg);
  background: var(--color-danger-bg);
  border: 2px solid var(--color-danger);
  border-radius: var(--radius-lg);
}
.fatal-fault-head {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  flex-wrap: wrap;
}
.fatal-fault-badge {
  display: inline-flex;
  align-items: center;
  padding: 2px 10px;
  border-radius: var(--radius-sm);
  background: var(--color-danger);
  color: #fff;
  font-size: 13px;
  font-weight: 700;
}
.fatal-fault-hint {
  font-size: 12px;
  color: var(--text-secondary);
}
.fatal-fault-list {
  margin: 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.fatal-fault-item {
  display: flex;
  align-items: baseline;
  gap: var(--spacing-md);
  flex-wrap: wrap;
}
.fatal-fault-summary {
  font-size: 15px;
  font-weight: 700;
  color: var(--color-danger);
}
.fatal-fault-models {
  font-size: 12px;
  color: var(--text-secondary);
}

/* 记忆整理与审核一行提醒 */
.memory-reminder-strip {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  padding: var(--spacing-sm) var(--spacing-lg);
  background: var(--bg-card);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-md);
  flex-wrap: wrap;
}
.memory-reminder-strip.is-warn {
  background: var(--color-warning-bg);
  border-color: var(--color-warning);
}
.memory-reminder-tag {
  font-size: 12px;
  font-weight: 600;
  padding: 1px 8px;
  border-radius: var(--radius-sm);
  background: var(--bg-elevated);
  color: var(--text-secondary);
}
.memory-reminder-strip.is-warn .memory-reminder-tag {
  background: var(--color-warning);
  color: #fff;
}
.memory-reminder-text {
  font-size: 13px;
  color: var(--text-primary);
}

/* 行 1：结论条 */
.verdict-bar {
  display: flex;
  align-items: center;
  gap: var(--spacing-md);
  padding: var(--spacing-md) var(--spacing-lg);
  background: var(--bg-card);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-lg);
  flex-wrap: wrap;
}
.verdict-lamp {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  flex: 1;
  min-width: 0;
}
.verdict-dot {
  width: 10px;
  height: 10px;
  border-radius: 50%;
  display: inline-block;
  background: var(--text-placeholder);
  flex-shrink: 0;
}
.verdict-bar.is-live .verdict-dot {
  background: var(--color-success);
  box-shadow: 0 0 0 4px var(--color-success-bg);
  animation: pulse 2s ease-in-out infinite;
}
.verdict-bar.is-error .verdict-dot {
  background: var(--color-danger);
  box-shadow: 0 0 0 4px var(--color-danger-bg);
}
.verdict-bar.is-warn .verdict-dot {
  background: var(--color-warning);
  box-shadow: 0 0 0 4px var(--color-warning-bg);
}
.verdict-bar.is-idle .verdict-dot {
  background: var(--color-info);
}
.verdict-label {
  font-size: 16px;
  font-weight: 700;
  color: var(--text-primary);
}
.verdict-bar.is-live .verdict-label {
  color: var(--color-success);
}
.verdict-bar.is-error .verdict-label {
  color: var(--color-danger);
}
.verdict-bar.is-warn .verdict-label {
  color: var(--color-warning);
}
.verdict-detail {
  font-size: 13px;
  color: var(--text-secondary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.verdict-meta {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  flex-shrink: 0;
  flex-wrap: wrap;
}
.verdict-proactive {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.verdict-meta-item {
  font-size: 12px;
  color: var(--text-secondary);
}
.verdict-meta-sub {
  font-size: 11px;
  color: var(--text-placeholder);
  margin-left: 2px;
}
.verdict-meta-sep {
  color: var(--text-placeholder);
  font-size: 12px;
}
.verdict-eventlog {
  margin-left: var(--spacing-sm);
}

@keyframes pulse {
  0%,
  100% {
    opacity: 1;
    transform: scale(1);
  }
  50% {
    opacity: 0.55;
    transform: scale(0.85);
  }
}

/* 行 2：主网格 */
.main-grid {
  display: grid;
  grid-template-columns: 2fr 1fr;
  gap: var(--spacing-lg);
  min-height: 0;
}

.feed-card {
  min-height: 460px;
}
.feed-scroll {
  flex: 1;
  min-height: 0;
  max-height: 460px;
  overflow-y: auto;
  margin: 0 calc(var(--spacing-sm) * -1);
  padding: 0 var(--spacing-sm);
}

.side-column {
  display: grid;
  grid-template-rows: auto auto;
  gap: var(--spacing-lg);
  min-height: 0;
}

/* 主播体征 */
.vitals-card {
  min-height: 200px;
}
.vitals-empty {
  flex: 1;
  display: grid;
  place-items: center;
  color: var(--text-placeholder);
  font-size: 13px;
  padding: var(--spacing-xl) 0;
}
.vitals-body {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}
.heartbeat-row {
  display: flex;
  align-items: center;
  gap: var(--spacing-md);
}
.heartbeat-label {
  font-size: 12px;
  color: var(--text-secondary);
}
.heartbeat-time {
  font-size: 14px;
  font-weight: 600;
  padding: 2px 10px;
  border-radius: var(--radius-sm);
}
.heartbeat-time.tone-live {
  background: var(--color-success-bg);
  color: var(--color-success);
}
.heartbeat-time.tone-fresh {
  background: var(--color-warning-bg);
  color: var(--color-warning);
}
.heartbeat-time.tone-stale {
  background: var(--color-danger-bg);
  color: var(--color-danger);
}
.heartbeat-time.tone-silent {
  background: var(--bg-hover);
  color: var(--text-placeholder);
}
.funnel-row,
.fail-row {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}
.fail-row {
  gap: var(--spacing-lg);
  padding-top: var(--spacing-xs);
  border-top: 1px dashed var(--border-color-light);
}
.funnel-row {
  flex-wrap: wrap;
}
.funnel-step {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 56px;
}
.funnel-value {
  font-size: 20px;
  font-weight: 700;
  color: var(--text-primary);
}
.funnel-label,
.fail-label {
  font-size: 11px;
  color: var(--text-secondary);
}
.funnel-arrow {
  color: var(--text-placeholder);
  font-size: 16px;
  align-self: center;
  padding-bottom: 12px;
}
.funnel-rate {
  margin-left: auto;
  font-size: 12px;
  color: var(--text-secondary);
}
.fail-item {
  display: flex;
  align-items: baseline;
  gap: 6px;
}
.fail-value {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-secondary);
}
.fail-value.is-warn {
  color: var(--color-danger);
}

/* 行 3：今日统计条 */
.stats-strip {
  display: flex;
  align-items: stretch;
  gap: var(--spacing-md);
  padding: var(--spacing-md) var(--spacing-lg);
  background: var(--bg-card);
  border-radius: var(--radius-lg);
  border: 1px solid var(--border-color-light);
  flex-wrap: wrap;
}
.stat-block {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 2px;
  min-width: 64px;
}
.stat-num {
  font-size: 18px;
  font-weight: 700;
  color: var(--text-primary);
  line-height: 1.2;
}
.stat-key {
  font-size: 11px;
  color: var(--text-secondary);
}
.stat-cap {
  font-size: 11px;
  color: var(--text-placeholder);
}
.stat-divider {
  width: 1px;
  align-self: stretch;
  background: var(--border-color-light);
}
.stat-strip-tail {
  margin-left: auto;
  align-self: center;
  font-size: 11px;
  color: var(--text-placeholder);
}

/* 行 4：基座一行 */
.infra-row {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  padding: var(--spacing-sm) var(--spacing-md);
  font-size: 12px;
  color: var(--text-secondary);
}
.infra-link {
  display: inline-flex;
  align-items: baseline;
  gap: 6px;
  color: var(--text-regular);
  cursor: pointer;
  padding: 2px 6px;
  border-radius: var(--radius-sm);
  transition: background var(--transition-fast);
}
.infra-link:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}
.infra-link.is-disabled,
.infra-idle,
.infra-sep {
  color: var(--text-placeholder);
}
.infra-idle {
  font-size: 11px;
}
.infra-link .mono.is-warn {
  color: var(--color-danger);
  font-weight: 700;
}

/* 响应式 */
@media (max-width: 1200px) {
  .main-grid {
    grid-template-columns: 1fr;
  }
  .feed-card,
  .feed-scroll {
    max-height: none;
    min-height: 0;
  }
  .feed-scroll {
    max-height: 420px;
  }
}
@media (max-width: 768px) {
  .verdict-bar {
    flex-direction: column;
    align-items: flex-start;
  }
  .verdict-meta {
    width: 100%;
  }
  .stats-strip {
    gap: var(--spacing-sm);
  }
  .stat-divider {
    display: none;
  }
}
</style>
