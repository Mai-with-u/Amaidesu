/**
 * 控制台实时计分板：当前场次的六胶囊数据（时长/发言数/弹幕数/礼物折算¥/
 * tokens/缓存命中率）。
 *
 * 数据源口径：
 * - 时长：进行中场次 started_at_ms → 当前时刻（共享秒级时钟刷新）；无进行
 *   中场次时为 null（胶囊显示占位）。
 * - 发言数/弹幕数/礼物折算：本场累计口径，读后端权威账目——场次列表接口
 *   （GET /live-sessions）对进行中场次条目回填的 speech_count /
 *   danmaku_count / gift_cny（聚合自 SQLite live_chat / gifts /
 *   super_chats，弹幕排除模拟注入；无可折算付费时 gift_cny 为 null）。
 *   前端不再从事件缓冲计数——events store 是有界近期窗口，滚过即归零，
 *   与"本场累计"不符（历史缺陷）。
 * - 礼物折算人民币：后端按 B 站金瓜子 1000 = 1 元（口径同
 *   src/modules/types/currency.py 的 to_cny）折算并合并 Super Chat 金额。
 * - tokens/缓存命中率：GET /llm/usage/summary 汇总（进程累计口径，非本场
 *   截断——用量表无场次维度）；命中率取 hit/prompt_tokens（与
 *   useRoundTokenStats 同口径，OpenAI 风格只报 cached_tokens，聚合的
 *   hit/(hit+miss) 会算出假满值）。
 *
 * 生命周期：轮询定时器按 keep-alive 激活态启停——onActivated 启动、
 * onDeactivated 停止、组件卸载兜底清理；激活时立即拉一次。账目计数 15s
 * 一轮（直播中计数至多 ~15 秒更新一次），token 汇总维持 30s 一轮。
 */
import { computed, onActivated, onDeactivated, onScopeDispose, ref, type Ref } from 'vue';
import { llmApi, liveSessionsApi } from '@/api';
import { useNowTick } from '@/composables/useNowTick';
import type { LiveSessionItem } from '@/types';

/** 账目计数轮询间隔：直播中计数至多 ~15 秒更新一次 */
const FEED_POLL_MS = 15_000;

/** summary 轮询间隔：token 汇总为低频运营指标，30s 足够 */
const SUMMARY_POLL_MS = 30_000;

/** 计分板账目计数快照（本场累计口径；来自场次列表接口的进行中场次条目） */
export interface FeedCounts {
  speechCount: number;
  danmakuCount: number;
  /** 礼物折算人民币合计（元）；无可折算付费为 null（与"0 元"区分） */
  giftCny: number | null;
}

const EMPTY_COUNTS: FeedCounts = { speechCount: 0, danmakuCount: 0, giftCny: null };

/** 进行中场次条目 → 计分板账目计数（纯函数；无进行中场次或字段未回填时归零/置 null） */
export function feedCountsOf(item: LiveSessionItem | null | undefined): FeedCounts {
  if (!item) return EMPTY_COUNTS;
  return {
    speechCount: item.speech_count ?? 0,
    danmakuCount: item.danmaku_count ?? 0,
    giftCny: item.gift_cny ?? null,
  };
}

/** LLM 汇总指标（summary 接口派生；null = 上游未上报或未取到） */
export interface LlmTotals {
  totalTokens: number | null;
  /** 缓存命中率：hit/prompt_tokens 口径（0-1）；无 prompt 用量为 null */
  cacheHitRate: number | null;
}

/** usage summary → tokens/缓存命中率（纯函数） */
export function llmTotalsOf(
  summary: {
    total_tokens?: number;
    total_prompt_tokens?: number;
    cache_hit_tokens?: number;
  } | null,
): LlmTotals {
  if (!summary) return { totalTokens: null, cacheHitRate: null };
  const promptTokens = summary.total_prompt_tokens ?? 0;
  return {
    totalTokens: summary.total_tokens ?? null,
    cacheHitRate: promptTokens > 0 ? (summary.cache_hit_tokens ?? 0) / promptTokens : null,
  };
}

export function useLiveScoreboard(activeSession: Ref<LiveSessionItem | null>) {
  const nowTick = useNowTick();

  /** 本场累计账目计数（轮询后端权威账目，非前端事件缓冲） */
  const counts = ref<FeedCounts>({ ...EMPTY_COUNTS });

  /** 拉取进行中场次的本场累计三计数（按状态筛选只取一场，响应轻量） */
  async function refreshCounts(): Promise<void> {
    try {
      const response = await liveSessionsApi.list({ state: 'active', limit: 1 });
      counts.value = feedCountsOf(response.data.items.find(item => item.is_active));
    } catch {
      /* 场次面不可用时计数保持上次值，不打断计分板 */
    }
  }

  /** 进行中场次已播时长毫秒；无进行中场次为 null */
  const durationMs = computed<number | null>(() => {
    const session = activeSession.value;
    if (!session) return null;
    return Math.max(0, nowTick.value - session.started_at_ms);
  });

  const summary = ref<{
    total_tokens?: number;
    total_prompt_tokens?: number;
    cache_hit_tokens?: number;
  } | null>(null);
  const llmTotals = computed<LlmTotals>(() => llmTotalsOf(summary.value));

  async function refreshSummary(): Promise<void> {
    try {
      const response = await llmApi.getUsageSummary();
      summary.value = response.data;
    } catch {
      /* 汇总不可用时胶囊保持占位，不打断计分板 */
    }
  }

  // 轮询按 keep-alive 激活态启停；激活即拉一次保证切回页面数据新鲜
  let feedTimer: ReturnType<typeof setInterval> | null = null;
  let pollTimer: ReturnType<typeof setInterval> | null = null;

  function startPolling(): void {
    if (!feedTimer) {
      void refreshCounts();
      feedTimer = setInterval(() => void refreshCounts(), FEED_POLL_MS);
    }
    if (!pollTimer) {
      void refreshSummary();
      pollTimer = setInterval(() => void refreshSummary(), SUMMARY_POLL_MS);
    }
  }

  function stopPolling(): void {
    if (feedTimer) {
      clearInterval(feedTimer);
      feedTimer = null;
    }
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  onActivated(startPolling);
  onDeactivated(stopPolling);
  // 非 keep-alive 消费方（测试/直挂）兜底：作用域销毁即停
  onScopeDispose(stopPolling);

  return { counts, durationMs, llmTotals, refreshCounts, refreshSummary };
}
