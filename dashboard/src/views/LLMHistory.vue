<template>
  <div class="llm-history">
    <!-- 页面标题 -->
    <header class="page-header">
      <div class="header-left">
        <h1 class="page-title">LLM 请求历史</h1>
        <p class="page-subtitle">查看和分析 LLM 请求记录</p>
      </div>
      <div class="header-actions">
        <!-- 紧凑统计条：statistics 按时间窗聚合，与表格筛选口径不同，故不放请求数 -->
        <div class="stats-strip">
          <div class="stat-item">
            <span class="stat-label">成功率</span>
            <span class="stat-value">{{ successRateText }}</span>
          </div>
          <div class="stat-item">
            <span class="stat-label">平均延迟</span>
            <span class="stat-value">{{ statsAvgLatencyText }}</span>
          </div>
          <div class="stat-item">
            <span class="stat-label">总 tokens</span>
            <span class="stat-value">{{ statsTokensText }}</span>
          </div>
          <div class="stat-item">
            <span class="stat-label">缓存命中率</span>
            <span class="stat-value">{{ cacheHitRateText }}</span>
          </div>
        </div>
        <el-tooltip
          content="缓存命中来自上游上报，0 可能代表「未上报」而非真实零命中"
          placement="bottom"
        >
          <el-tag type="warning" effect="plain" size="small">
            缓存命中 {{ formatCacheTokens(statistics?.cache_hit_tokens ?? 0) }}
          </el-tag>
        </el-tooltip>
        <el-tag type="info" effect="plain" size="small"> 共 {{ totalRecords }} 条记录 </el-tag>
        <!-- 深链带入的耗时下限在筛选栏没有对应控件，用可关闭标签显性呈现 -->
        <el-tag
          v-if="queryParams.latency_gt_ms !== undefined"
          closable
          type="warning"
          effect="plain"
          size="small"
          @close="clearLatencyFilter"
        >
          耗时 &gt; {{ queryParams.latency_gt_ms }}ms
        </el-tag>
      </div>
    </header>

    <!-- 筛选工具栏 -->
    <HistoryFilter
      v-model:query-params="queryParams"
      v-model:date-range="dateRange"
      :available-models="availableModels"
      :available-profiles="availableProfiles"
      @reset="handleReset"
      @filter-change="debouncedFetchHistory"
    />

    <!-- 请求历史表格 -->
    <HistoryTable
      :loading="loading"
      :history-data="historyData"
      :total-records="totalRecords"
      :query-params="queryParams"
      @update:query-params="queryParams = $event"
      @show-detail="showDetail"
      @page-change="fetchHistory"
    />

    <!-- 请求详情弹窗 -->
    <HistoryDetail
      v-model:visible="detailVisible"
      :detail="currentDetail"
      :show-nav="currentRowExists"
      :has-prev="hasPrev"
      :has-next="hasNext"
      @prev="showPrevDetail"
      @next="showNextDetail"
    />
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, watch } from 'vue';
import { useRoute } from 'vue-router';
import { ElMessage } from 'element-plus';
import { llmApi } from '@/api';
import { parseSessionDeepLink } from '@/utils/sessionDeepLink';
import type {
  LLMRequestHistory,
  LLMRequestHistorySummary,
  LLMHistoryQueryParams,
  LLMHistoryStatistics,
} from '@/types';
import { getApiErrorMessage } from '@/utils/apiError';
import { formatLatency, formatNumber, formatNumber as formatCacheTokens } from '@/utils/format';
import { useQueryState } from '@/composables/useQueryState';
import { useDebounceFn } from '@/composables/useDebounceFn';
import HistoryFilter from '@/components/llm-history/HistoryFilter.vue';
import HistoryTable from '@/components/llm-history/HistoryTable.vue';
import HistoryDetail from '@/components/llm-history/HistoryDetail.vue';

// 状态
const loading = ref(false);
const historyData = ref<LLMRequestHistorySummary[]>([]);
const totalRecords = ref(0);
const detailVisible = ref(false);
const currentDetail = ref<LLMRequestHistory | null>(null);
const availableModels = ref<string[]>([]);
/** 用途筛选候选：历史里出现过的用途名（去重升序，后端 distinct 查询给出） */
const availableProfiles = ref<string[]>([]);
// 统计视图数据：页头展示当前时间窗内的聚合指标（随筛选联动）
const statistics = ref<LLMHistoryStatistics | null>(null);

// 统计条文案：statistics 拉取失败（null）时各项降级为 "—"
const successRateText = computed<string>(() => {
  if (!statistics.value) return '—';
  return `${(statistics.value.success_rate * 100).toFixed(1)}%`;
});

const statsAvgLatencyText = computed<string>(() => {
  if (!statistics.value) return '—';
  return formatLatency(statistics.value.avg_latency_ms);
});

const statsTokensText = computed<string>(() => {
  if (!statistics.value) return '—';
  return formatNumber(statistics.value.total_tokens);
});

// 命中率为 null 表示窗口内上游未上报缓存用量（≠真实零命中），显示 "—"
const cacheHitRateText = computed<string>(() => {
  const rate = statistics.value?.cache_hit_rate;
  return rate === null || rate === undefined ? '—' : `${(rate * 100).toFixed(1)}%`;
});

async function fetchStatistics() {
  try {
    const params =
      queryParams.value.start_time !== undefined ||
      queryParams.value.end_time !== undefined ||
      queryParams.value.live_session_id !== undefined
        ? {
            start_time: queryParams.value.start_time,
            end_time: queryParams.value.end_time,
            live_session_id: queryParams.value.live_session_id,
          }
        : undefined;
    const response = await llmApi.getStatistics(params);
    statistics.value = response.data;
  } catch {
    // 统计仅是辅助信息，拉取失败不打断历史列表主流程
    statistics.value = null;
  }
}
const dateRange = ref<[number, number] | null>(null);

const route = useRoute();

// 查询参数（ref 而非 reactive：筛选子组件以 update:queryParams 整对象回传，
// 模板 v-model 赋值要求可整体替换）
const queryParams = ref<LLMHistoryQueryParams>({
  page: 1,
  page_size: 20,
  model_name: undefined,
  profile_name: undefined,
  start_time: undefined,
  end_time: undefined,
  success_only: undefined,
  live_session_id: undefined,
});

// ---- 直达筛选深链：每个筛选一个 useQueryState 实例（绑定模式挂到上面的状态）----
// 外部页面（LLM 用量表、场次复盘、场次管理等）经 URL 查询参数跳入时预置筛选，
// 在 setup 期（首拉之前）写进状态；筛选变化回写 URL（replace 不产生历史记录，
// 默认态删键），前进/后退与带新深链切回时恢复状态，防回环由契约承担

useQueryState<string | undefined>({
  keys: 'model_name',
  parse: query => {
    const value = String(query.model_name ?? '').trim();
    return value || undefined;
  },
  serialize: value => (value === undefined ? {} : { model_name: value }),
  get: () => queryParams.value.model_name,
  set: value => {
    queryParams.value.model_name = value;
  },
});

useQueryState<string | undefined>({
  keys: 'profile',
  parse: query => {
    const value = String(query.profile ?? '').trim();
    return value || undefined;
  },
  serialize: value => (value === undefined ? {} : { profile: value }),
  get: () => queryParams.value.profile_name,
  set: value => {
    queryParams.value.profile_name = value;
  },
});

// 场次复盘页经 ?start_time=&end_time=（Unix 毫秒）跳入的时间窗：两键联合校验
// （成对有效且 end 晚于 start 才算数），同步到日期选择器（ui 显示与查询口径一致）
useQueryState<[number, number] | null>({
  keys: ['start_time', 'end_time'],
  parse: query => {
    const start = Number(query.start_time ?? '');
    const end = Number(query.end_time ?? '');
    return Number.isFinite(start) && Number.isFinite(end) && end > start ? [start, end] : null;
  },
  serialize: value =>
    value === null ? {} : { start_time: String(value[0]), end_time: String(value[1]) },
  equals: (a, b) => a === b || (a !== null && b !== null && a[0] === b[0] && a[1] === b[1]),
  get: () => dateRange.value,
  set: value => {
    dateRange.value = value;
  },
});

useQueryState<boolean | undefined>({
  keys: 'success_only',
  parse: query => {
    const raw = String(query.success_only ?? '').trim();
    return raw === 'true' ? true : raw === 'false' ? false : undefined;
  },
  serialize: value => (value === undefined ? {} : { success_only: String(value) }),
  get: () => queryParams.value.success_only,
  set: value => {
    queryParams.value.success_only = value;
  },
});

useQueryState<number | undefined>({
  keys: 'latency_gt_ms',
  parse: query => {
    const value = Number(query.latency_gt_ms ?? '');
    return Number.isFinite(value) && value > 0 ? value : undefined;
  },
  serialize: value => (value === undefined ? {} : { latency_gt_ms: String(value) }),
  get: () => queryParams.value.latency_gt_ms,
  set: value => {
    queryParams.value.latency_gt_ms = value;
  },
});

// 场次管理页"模型调用"带着 ?session=（场次主键）跳入的场次筛选，与全站深链
// 格式一致（utils/sessionDeepLink）
useQueryState<number | undefined>({
  keys: 'session',
  parse: query => parseSessionDeepLink(query.session)[0],
  serialize: value => (value === undefined ? {} : { session: String(value) }),
  get: () => queryParams.value.live_session_id,
  set: value => {
    queryParams.value.live_session_id = value;
  },
});

// 获取历史数据
async function fetchHistory() {
  loading.value = true;
  try {
    // 处理日期范围（时间选择器即毫秒，后端按毫秒比较，无需换算）
    if (dateRange.value && dateRange.value.length === 2) {
      queryParams.value.start_time = dateRange.value[0];
      queryParams.value.end_time = dateRange.value[1];
    } else {
      queryParams.value.start_time = undefined;
      queryParams.value.end_time = undefined;
    }

    const response = await llmApi.getHistory(queryParams.value);
    historyData.value = response.data.items;
    totalRecords.value = response.data.total;

    // 历史列表与统计共用筛选时间窗，列表刷新后同步刷新统计
    void fetchStatistics();

    // 提取本页出现过的模型（兜底）：候选全量来自 /history/models，接口不可用时仍可筛当前页
    const models = new Set<string>(availableModels.value);
    response.data.items.forEach(item => {
      if (item.model_name) {
        models.add(item.model_name);
      }
    });
    availableModels.value = Array.from(models);

    // 用途候选同理兜底：全量来自 /history/profiles，本页出现过的补进来
    const profiles = new Set<string>(availableProfiles.value);
    response.data.items.forEach(item => {
      if (item.profile_name) {
        profiles.add(item.profile_name);
      }
    });
    availableProfiles.value = Array.from(profiles).sort();
  } catch (error) {
    ElMessage.error(getApiErrorMessage(error, '获取历史记录失败'));
  } finally {
    loading.value = false;
  }
}

// 重置
function handleReset() {
  queryParams.value.model_name = undefined;
  queryParams.value.profile_name = undefined;
  queryParams.value.start_time = undefined;
  queryParams.value.end_time = undefined;
  queryParams.value.success_only = undefined;
  queryParams.value.latency_gt_ms = undefined;
  queryParams.value.live_session_id = undefined;
  queryParams.value.page = 1;
  dateRange.value = null;
  fetchHistory();
}

/** 撤掉耗时下限筛选：值变更由筛选 watcher 统一重查并回写 URL */
function clearLatencyFilter(): void {
  queryParams.value.latency_gt_ms = undefined;
  queryParams.value.page = 1;
}

// 详情加载统一入口：行点击、上一条/下一条都按 request_id 拉完整详情；
// 加载失败抛错给调用方，调用方决定提示方式且不改动当前详情
async function loadDetail(requestId: string): Promise<LLMRequestHistory> {
  const response = await llmApi.getRequestById(requestId);
  return response.data;
}

// 显示详情（行只带摘要，完整内容按 request_id 拉取）
async function showDetail(row: LLMRequestHistorySummary): Promise<void> {
  try {
    currentDetail.value = await loadDetail(row.request_id);
    detailVisible.value = true;
  } catch (error) {
    ElMessage.error(getApiErrorMessage(error, '获取详情失败'));
  }
}

// 详情导航：以当前列表页 historyData 的顺序（时间倒序）为准。
// 经 ?request_id= 直达而该行不在当前列表数据里时，currentRowExists 为 false，两按钮隐藏
const currentRowIndex = computed<number>(() => {
  const id = currentDetail.value?.request_id;
  if (!id) return -1;
  return historyData.value.findIndex(item => item.request_id === id);
});

const currentRowExists = computed<boolean>(() => currentRowIndex.value >= 0);
const hasPrev = computed<boolean>(() => currentRowIndex.value > 0);
const hasNext = computed<boolean>(
  () => currentRowIndex.value >= 0 && currentRowIndex.value < historyData.value.length - 1,
);

async function switchDetail(offset: number): Promise<void> {
  const target = historyData.value[currentRowIndex.value + offset];
  if (!target) return;
  try {
    currentDetail.value = await loadDetail(target.request_id);
  } catch (error) {
    // 切换失败保持当前详情不变，仅提示
    ElMessage.error(getApiErrorMessage(error, '获取详情失败'));
  }
}

function showPrevDetail(): void {
  void switchDetail(-1);
}

function showNextDetail(): void {
  void switchDetail(1);
}

// 直达详情：外部页面（如直播控制台决策卡）经 ?request_id= 跳入时自动打开
async function openFromQuery() {
  const requestId = String(route.query.request_id ?? '').trim();
  if (!requestId) return;
  try {
    const response = await llmApi.getRequestById(requestId);
    if (response.data) {
      currentDetail.value = response.data;
      detailVisible.value = true;
    } else {
      ElMessage.warning(`未找到请求: ${requestId}`);
    }
  } catch (error) {
    ElMessage.error(getApiErrorMessage(error, '获取详情失败'));
  }
}

// 模型筛选候选：全量来自后端 distinct 查询（与当前页内容无关），失败静默由页内提取兜底
async function fetchAvailableModels() {
  try {
    const response = await llmApi.getHistoryModels();
    availableModels.value = response.data;
  } catch {
    // 候选拉取失败不打断主流程：fetchHistory 的页内提取会补齐当前页出现过的模型
  }
}

// 用途筛选候选：同样来自后端 distinct 查询（含早期记录里的旧用途名）
async function fetchAvailableProfiles() {
  try {
    const response = await llmApi.getHistoryProfiles();
    availableProfiles.value = response.data;
  } catch {
    // 候选拉取失败不打断主流程：fetchHistory 的页内提取会补齐当前页出现过的用途
  }
}

onMounted(() => {
  void fetchAvailableModels();
  void fetchAvailableProfiles();
  void openFromQuery();
});

// 筛选防抖：连续变化 300ms 内只取最后一次重查，且回到第一页
const debouncedFetchHistory = useDebounceFn(() => {
  queryParams.value.page = 1;
  void fetchHistory();
}, 300);

// 监听筛选条件变化，自动触发搜索；URL 回写由 useQueryState 承担
watch(
  [
    () => queryParams.value.model_name,
    () => queryParams.value.profile_name,
    dateRange,
    () => queryParams.value.success_only,
    () => queryParams.value.latency_gt_ms,
    () => queryParams.value.live_session_id,
  ],
  () => {
    debouncedFetchHistory();
  },
);

// 初始化
onMounted(() => {
  fetchHistory();
});
</script>

<style scoped>
.llm-history {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

/* 页面标题 */
.page-header {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
}

.header-left {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.header-actions {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

/* 紧凑统计条：纵排标签+数值的并排小单元 */
.stats-strip {
  display: flex;
  align-items: center;
  gap: var(--spacing-md);
  padding: 4px var(--spacing-md);
  background: var(--bg-card);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-md);
}

.stat-item {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  line-height: 1.3;
}

.stat-label {
  font-size: 11px;
  color: var(--text-secondary);
}

.stat-value {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
  font-variant-numeric: tabular-nums;
}

@media (max-width: 768px) {
  .page-header {
    flex-direction: column;
    gap: var(--spacing-sm);
  }

  .header-actions {
    width: 100%;
    justify-content: flex-end;
  }

  .stats-strip {
    width: 100%;
    justify-content: space-between;
  }
}
</style>
