/**
 * 控制台实时计分板：当前场次与进程累计的胶囊数据
 * （时长/发言数/弹幕数/礼物折算¥/进场/点赞/花费 + tokens/缓存命中率）。
 *
 * 数据源口径：
 * - 时长：实时态为进行中场次 started_at_ms → 当前时刻（共享秒级时钟刷新），
 *   无进行中场次时为 null（胶囊显示占位）；回看态为所选场次的固定时长
 *   ended_at_ms - started_at_ms，无结束时刻（未正常下播）时为 null。
 * - 发言数/弹幕数/礼物折算/进场/点赞/花费：该场累计口径，读后端权威统计——
 *   场次列表接口（GET /live-sessions）对响应页内条目回填的 speech_count /
 *   danmaku_count / gift_cny / visitor_count / like_total / llm_cost（聚合自
 *   SQLite live_chat / gifts / super_chats / viewer_visits / viewer_likes /
 *   llm_usage，弹幕与观众互动排除模拟注入；无可折算付费时 gift_cny 为
 *   null）。实时态读轮询到的进行中场次条目；回看态直接读所选场次条目
 *   （该条目不在已加载列表页内时字段为 null，胶囊显示占位），不发额外
 *   请求。前端不再从事件缓冲计数——events store 是有界近期窗口，滚过即
 *   归零，与"本场累计"不符（历史缺陷）。
 * - 礼物折算人民币：后端按 B 站金瓜子 1000 = 1 元（口径同
 *   src/modules/types/currency.py 的 to_cny）折算并合并 Super Chat 金额。
 * - 花费：该场 llm_usage 花费求和——按 model.toml 所配单价折算的估算值，
 *   非服务商实际扣费。
 * - tokens/缓存命中率：GET /llm/usage/summary 汇总（进程累计口径，汇总
 *   接口聚合全表、不按场次切分）；命中率取 hit/prompt_tokens（与
 *   useRoundTokenStats 同口径，OpenAI 风格只报 cached_tokens，聚合的
 *   hit/(hit+miss) 会算出假满值）。
 *
 * 生命周期：轮询定时器按 keep-alive 激活态启停——onActivated 启动、
 * onDeactivated 停止、组件卸载兜底清理；激活时立即拉一次。计数 15s
 * 一轮（直播中计数至多 ~15 秒更新一次），token 汇总维持 30s 一轮；
 * 回看态的计数轮询暂停（数据来自所选场次条目，不随时间变化），切回
 * 实时态立即补拉一次。
 */
import { computed, ref, watch, type Ref } from 'vue';
import { llmApi, liveSessionsApi } from '@/api';
import { useKeepAlivePolling } from '@/composables/useKeepAlivePolling';
import { useNowTick } from '@/composables/useNowTick';
import type { LiveSessionItem } from '@/types';

/** 计数轮询间隔：直播中计数至多 ~15 秒更新一次 */
const FEED_POLL_MS = 15_000;

/** summary 轮询间隔：token 汇总为低频运营指标，30s 足够 */
const SUMMARY_POLL_MS = 30_000;

/** 计分板计数快照（该场累计口径；来自场次列表接口的条目回填字段） */
export interface FeedCounts {
  speechCount: number;
  danmakuCount: number;
  /** 礼物折算人民币合计（元）；无可折算付费为 null（与"0 元"区分） */
  giftCny: number | null;
  /** 该场进过直播间的去重人数；条目未回填为 null（显示占位） */
  visitorCount: number | null;
  /** 该场观众点赞总次数；条目未回填为 null（显示占位） */
  likeTotal: number | null;
  /** 该场 LLM 调用花费（元，按所配单价折算的估算值）；条目未回填为 null（显示占位） */
  llmCost: number | null;
}

const EMPTY_COUNTS: FeedCounts = {
  speechCount: 0,
  danmakuCount: 0,
  giftCny: null,
  visitorCount: null,
  likeTotal: null,
  llmCost: null,
};

/** 场次条目 → 计分板计数（纯函数；无条目或字段未回填时归零/置 null） */
export function feedCountsOf(item: LiveSessionItem | null | undefined): FeedCounts {
  if (!item) return EMPTY_COUNTS;
  return {
    speechCount: item.speech_count ?? 0,
    danmakuCount: item.danmaku_count ?? 0,
    giftCny: item.gift_cny ?? null,
    visitorCount: item.visitor_count ?? null,
    likeTotal: item.like_total ?? null,
    llmCost: item.llm_cost ?? null,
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

/** 计分板数据源：实时态的进行中场次与回看态的所选场次（含模式） */
export interface LiveScoreboardSource {
  /** 实时态的进行中场次条目（null = 无进行中场次，时长胶囊显示占位） */
  activeSession: Ref<LiveSessionItem | null>;
  /** 回看态的所选场次条目（不在已加载列表页内时回填字段为 null） */
  selectedSession: Ref<LiveSessionItem | null>;
  /** live=实时 / replay=回看（含回放放映态） */
  sessionMode: Ref<'live' | 'replay'>;
}

export function useLiveScoreboard(source: LiveScoreboardSource) {
  const nowTick = useNowTick();

  /** 回看态：第一组胶囊读所选场次条目，计数轮询暂停 */
  const replayMode = computed(() => source.sessionMode.value === 'replay');

  /** 实时态轮询到的进行中场次计数（回看态的 counts 由下方 computed 换源） */
  const polledCounts = ref<FeedCounts>({ ...EMPTY_COUNTS });

  /** 该场计数：实时态读轮询结果，回看态直接读所选场次条目的回填字段 */
  const counts = computed<FeedCounts>(() =>
    replayMode.value ? feedCountsOf(source.selectedSession.value) : polledCounts.value,
  );

  /** 拉取进行中场次的本场累计计数（按状态筛选只取一场，响应轻量；回看态不请求） */
  async function refreshCounts(): Promise<void> {
    if (replayMode.value) return;
    try {
      const response = await liveSessionsApi.list({ state: 'active', limit: 1 });
      polledCounts.value = feedCountsOf(response.data.items.find(item => item.is_active));
    } catch {
      /* 场次面不可用时计数保持上次值，不打断计分板 */
    }
  }

  // 回看期间计数轮询暂停（所选场次条目是静态快照，轮询无意义）；
  // 切回实时态立即补拉一次，不等首个 15s 周期
  watch(replayMode, isReplay => {
    if (!isReplay) void refreshCounts();
  });

  /** 已播/总时长毫秒：实时态为进行中场次已播时长；回看态为所选场次固定时长 */
  const durationMs = computed<number | null>(() => {
    if (replayMode.value) {
      const session = source.selectedSession.value;
      if (!session || session.ended_at_ms === null) return null;
      return Math.max(0, session.ended_at_ms - session.started_at_ms);
    }
    const session = source.activeSession.value;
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

  // 轮询按 keep-alive 激活态启停；激活即各拉一次保证切回页面数据新鲜
  // （fireOnActivate），非 keep-alive 消费方（测试/直挂）由 stopOnDispose 兜底
  useKeepAlivePolling(() => refreshCounts(), FEED_POLL_MS, {
    fireOnActivate: true,
    stopOnDispose: true,
    paused: replayMode,
  });
  useKeepAlivePolling(() => refreshSummary(), SUMMARY_POLL_MS, {
    fireOnActivate: true,
    stopOnDispose: true,
  });

  return { counts, durationMs, llmTotals, refreshCounts, refreshSummary };
}
