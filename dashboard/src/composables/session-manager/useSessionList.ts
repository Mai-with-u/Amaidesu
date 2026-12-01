/**
 * 场次管理页：清单侧的取数与筛选状态。
 *
 * 数据流（各请求互不依赖，互不阻塞）：
 * - 主清单 `GET /live-sessions`：服务端筛选（搜索关键字 / 类型 / 开播区间 / 状态），
 *   一次取 200 条，total 大于已取条数时底部"加载更多"续取；
 * - 需处理清单：`state=needs_attention` 单独取一份，total 就是"需处理"的数量；
 * - 未筛选汇总 `GET /live-sessions/summary`：不带筛选条件，给筛选片计数、月份
 *   导航与"投入统计"用——带筛选会让计数跟着筛选走，筛选片的数字就失去参照意义。
 *
 * 筛选状态写回 URL（q / kind / from / to / state，replace 不产生历史记录），清单
 * 视图可以直接分享；进场时从 URL 还原，非法值忽略落回默认。
 *
 * keep-alive 生命周期语义：本组合式不注册 onMounted / onActivated，也不含定时器
 * 与订阅（筛选防抖的 setTimeout 随作用域销毁自然失效）；切回页面时由页面层调用
 * `refreshAll()` 刷新清单与需处理清单。
 */
import { computed, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { ElMessage } from 'element-plus';
import { liveSessionsApi } from '@/api';
import { getApiErrorMessage } from '@/utils/apiError';
import {
  SESSION_FILTER_ALL,
  type HeatmapDay,
  type SessionLedgerSummary,
} from '@/utils/sessionManager';
import type { LiveSessionItem, SessionKind } from '@/types';
import type { SessionStateFilter } from '@/types/session';

/** 主清单一次取多少条（"加载更多"按这个步长续取） */
const PAGE_SIZE = 200;

/** 需处理清单一次取多少条（数量超出时以 total 为准） */
const ATTENTION_LIMIT = 50;

/** 筛选状态在 URL 上的键（可分享的清单视图） */
const QUERY_KEYS = {
  q: 'q',
  kind: 'kind',
  from: 'from',
  to: 'to',
  state: 'state',
} as const;

/** 合法的 URL 状态筛选取值（八个后端状态 + 聚合的 needs_attention） */
const STATE_FILTER_VALUES: readonly string[] = [
  'needs_attention',
  'active',
  'residual',
  'rehearsal',
  'settling',
  'retries_exhausted',
  'settled',
  'migration_marked',
  'reviewed',
];

/** 一天的开头与末尾（毫秒）：开播日期区间按自然日取，含首尾两天 */
function startOfDay(at: Date): number {
  return new Date(at.getFullYear(), at.getMonth(), at.getDate()).getTime();
}

function endOfDay(at: Date): number {
  return startOfDay(at) + 86_400_000 - 1;
}

/** 当前筛选条件（主清单请求参数；汇总请求不带这些条件） */
export interface SessionFilterParams {
  q?: string;
  kind?: SessionKind;
  started_after_ms?: number;
  started_before_ms?: number;
  state?: SessionStateFilter;
}

/** 未筛选汇总的视图形状（数值由服务端对全集算出，kindCounts 补齐零值） */
const EMPTY_SUMMARY: SessionLedgerSummary = {
  count: 0,
  totalDurationMs: 0,
  averageDurationMs: 0,
  longestDurationMs: 0,
  messageTotal: 0,
  kindCounts: { live: 0, rehearsal: 0 },
  sourceCounts: {},
};

export function useSessionList() {
  const route = useRoute();
  const router = useRouter();

  // -------------------- 筛选状态 --------------------

  const query = ref('');
  const kindFilter = ref<SessionKind | typeof SESSION_FILTER_ALL>(SESSION_FILTER_ALL);
  const dateRange = ref<[Date, Date] | null>(null);
  const stateFilter = ref<SessionStateFilter | typeof SESSION_FILTER_ALL>(SESSION_FILTER_ALL);

  function filterParams(): SessionFilterParams {
    return {
      q: query.value.trim() || undefined,
      kind: kindFilter.value === SESSION_FILTER_ALL ? undefined : kindFilter.value,
      started_after_ms: dateRange.value ? startOfDay(dateRange.value[0]) : undefined,
      started_before_ms: dateRange.value ? endOfDay(dateRange.value[1]) : undefined,
      state: stateFilter.value === SESSION_FILTER_ALL ? undefined : stateFilter.value,
    };
  }

  // -------------------- 主清单（分页续取） --------------------

  const items = ref<LiveSessionItem[]>([]);
  const total = ref(0);
  const maxSettleAttempts = ref(3);
  const loading = ref(false);
  const offset = ref(0);

  const hasMore = computed(() => items.value.length < total.value);

  /** 取主清单：replace=false 续取追加（加载更多），true 重取第一页 */
  async function load(replace: boolean): Promise<void> {
    loading.value = true;
    const seq = ++loadSeq;
    try {
      const response = await liveSessionsApi.list({
        ...filterParams(),
        limit: PAGE_SIZE,
        offset: replace ? 0 : offset.value,
      });
      if (seq !== loadSeq) return;
      if (replace) {
        items.value = response.data.items;
        offset.value = response.data.items.length;
      } else {
        items.value = [...items.value, ...response.data.items];
        offset.value = items.value.length;
      }
      total.value = response.data.total;
      maxSettleAttempts.value = response.data.max_settle_attempts;
    } catch (error) {
      if (seq === loadSeq) ElMessage.error(getApiErrorMessage(error, '场次清单加载失败'));
    } finally {
      if (seq === loadSeq) loading.value = false;
    }
  }

  let loadSeq = 0;

  async function loadMore(): Promise<void> {
    if (!hasMore.value || loading.value) return;
    await load(false);
  }

  // -------------------- 需处理清单 --------------------

  const attentionItems = ref<LiveSessionItem[]>([]);
  const attentionTotal = ref(0);

  async function loadAttention(): Promise<void> {
    try {
      const response = await liveSessionsApi.list({
        state: 'needs_attention',
        limit: ATTENTION_LIMIT,
      });
      attentionItems.value = response.data.items;
      attentionTotal.value = response.data.total;
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '需处理清单加载失败'));
    }
  }

  // -------------------- 未筛选汇总与按日分布 --------------------

  const summary = ref<SessionLedgerSummary>({ ...EMPTY_SUMMARY });
  const dailyBuckets = ref<HeatmapDay[]>([]);

  async function loadSummary(): Promise<void> {
    try {
      const response = await liveSessionsApi.summary({ now_ms: Date.now() });
      const data = response.data;
      summary.value = {
        count: data.total,
        totalDurationMs: data.total_duration_ms,
        averageDurationMs: data.average_duration_ms,
        longestDurationMs: data.longest_duration_ms,
        messageTotal: data.message_total,
        kindCounts: {
          live: data.kind_counts['live'] ?? 0,
          rehearsal: data.kind_counts['rehearsal'] ?? 0,
        },
        sourceCounts: data.source_counts,
      };
      dailyBuckets.value = data.daily.map(day => ({
        date: day.date,
        count: day.count,
        durationMs: day.duration_ms,
      }));
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '场次汇总加载失败'));
    }
  }

  /** 全量刷新：清单重取第一页 + 需处理清单 + 未筛选汇总（处置动作与切回页面后走这里） */
  async function refreshAll(): Promise<void> {
    await Promise.all([load(true), loadAttention(), loadSummary()]);
  }

  // -------------------- 多选（批量处置用） --------------------

  const selectedIds = ref<number[]>([]);

  function setSelection(ids: number[]): void {
    selectedIds.value = ids;
  }

  function toggleSelection(id: number): void {
    selectedIds.value = selectedIds.value.includes(id)
      ? selectedIds.value.filter(selected => selected !== id)
      : [...selectedIds.value, id];
  }

  function clearSelection(): void {
    selectedIds.value = [];
  }

  // -------------------- 筛选变化 → 重取 + 写回 URL --------------------

  function writeQueryToUrl(): void {
    const next: Record<string, string> = {};
    if (query.value.trim()) next[QUERY_KEYS.q] = query.value.trim();
    if (kindFilter.value !== SESSION_FILTER_ALL) next[QUERY_KEYS.kind] = kindFilter.value;
    if (dateRange.value) {
      next[QUERY_KEYS.from] = dateRange.value[0].toISOString().slice(0, 10);
      next[QUERY_KEYS.to] = dateRange.value[1].toISOString().slice(0, 10);
    }
    if (stateFilter.value !== SESSION_FILTER_ALL) next[QUERY_KEYS.state] = stateFilter.value;
    void router.replace({ query: next });
  }

  /** 搜索框防抖：关键字 250ms 内连续输入只取最后一次；其余筛选立即生效 */
  let debounceTimer: ReturnType<typeof setTimeout> | null = null;

  watch([kindFilter, dateRange, stateFilter], () => {
    writeQueryToUrl();
    void load(true);
  });

  watch(query, () => {
    if (debounceTimer) clearTimeout(debounceTimer);
    debounceTimer = setTimeout(() => {
      debounceTimer = null;
      writeQueryToUrl();
      void load(true);
    }, 250);
  });

  /** 从 URL 还原筛选（进场时一次）：非法值一律忽略，落回默认 */
  function applyQueryFromUrl(): void {
    const q = String(route.query[QUERY_KEYS.q] ?? '').trim();
    if (q) query.value = q;
    const kind = String(route.query[QUERY_KEYS.kind] ?? '');
    if (kind === 'live' || kind === 'rehearsal') kindFilter.value = kind;
    const state = String(route.query[QUERY_KEYS.state] ?? '');
    if (STATE_FILTER_VALUES.includes(state)) stateFilter.value = state as SessionStateFilter;
    const from = String(route.query[QUERY_KEYS.from] ?? '');
    const to = String(route.query[QUERY_KEYS.to] ?? '');
    if (from && to) {
      const start = new Date(from);
      const end = new Date(to);
      if (!Number.isNaN(start.getTime()) && !Number.isNaN(end.getTime())) {
        dateRange.value = [start, end];
      }
    }
  }

  return {
    query,
    kindFilter,
    dateRange,
    stateFilter,
    items,
    total,
    maxSettleAttempts,
    loading,
    hasMore,
    attentionItems,
    attentionTotal,
    summary,
    dailyBuckets,
    selectedIds,
    applyQueryFromUrl,
    refreshAll,
    loadMore,
    setSelection,
    toggleSelection,
    clearSelection,
  };
}
