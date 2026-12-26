// @vitest-environment happy-dom
// useLiveScoreboard.ts 的计数映射与 LLM 汇总派生测试
//
// 覆盖：该场六计数（含花费 llm_cost）从场次列表条目回填（无回填字段时
// 归零/置 null）、实时态轮询与回看态读所选场次条目两路取数、拉取失败
// 静默保持上次值、token 汇总与 hit/prompt_tokens 缓存命中率（summary 的
// total_cost 不再进入计分板——花费走场次条目）、keep-alive 激活态下的
// 轮询接线（激活即拉一次、周期保鲜、失活停止、回看态暂停计数轮询）。
// 礼物折算口径（金瓜子 1000=1 元、SC 并入）已收敛到后端 to_cny /
// cny_total，前端不再折算。

import { ref } from 'vue';
import {
  defineComponent,
  effectScope,
  h,
  KeepAlive,
  nextTick,
  type EffectScope,
  type Ref,
} from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import { mount } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { llmApi, liveSessionsApi } from '@/api';
import { useWebSocketStore } from '@/stores';
import {
  feedCountsOf,
  llmTotalsOf,
  useLiveScoreboard,
  type LiveScoreboardSource,
} from '@/composables/live/useLiveScoreboard';
import type { LiveSessionItem, LiveSessionListResponse } from '@/types';

vi.mock('@/api/websocket', () => ({
  wsClient: {
    onConnect: vi.fn(),
    onDisconnect: vi.fn(),
    onMessage: vi.fn(),
    subscribe: vi.fn(),
    unsubscribe: vi.fn(),
    connect: vi.fn().mockResolvedValue(undefined),
    disconnect: vi.fn(),
    isConnected: vi.fn(() => false),
  },
}));

vi.mock('@/api', async importOriginal => ({
  ...(await importOriginal<object>()),
  llmApi: { getUsageSummary: vi.fn() },
  liveSessionsApi: { list: vi.fn() },
}));

const getUsageSummaryMock = vi.mocked(llmApi.getUsageSummary);
const listSessionsMock = vi.mocked(liveSessionsApi.list);

/** 轮询任务为发后不管的异步函数：把微任务与组件更新排干后再断言 */
async function flushMicrotasks(): Promise<void> {
  await Promise.resolve();
  await Promise.resolve();
  await nextTick();
}

function sessionItem(partial: Partial<LiveSessionItem> = {}): LiveSessionItem {
  return {
    live_session_id: 1,
    source: 'manual',
    kind: 'live',
    title: null,
    room_id: 'r',
    platform: 'bilibili',
    started_at_ms: 1_000,
    ended_at_ms: null,
    message_count: 0,
    is_active: true,
    notes: null,
    settled_at_ms: null,
    settle_attempts: 0,
    reviewed_at_ms: null,
    overview: null,
    state: 'active',
    settle_failure: null,
    speech_count: null,
    danmaku_count: null,
    gift_cny: null,
    visitor_count: null,
    like_total: null,
    llm_cost: null,
    ...partial,
  };
}

function listResponse(items: LiveSessionItem[]): LiveSessionListResponse {
  return {
    items,
    active_session_id: items.length > 0 ? items[0]!.live_session_id : null,
    wrapup_active_session_id: null,
    total: items.length,
    max_settle_attempts: 3,
  };
}

function sourceOf(
  activeSession: Ref<LiveSessionItem | null> = ref(null),
  selectedSession: Ref<LiveSessionItem | null> = ref(null),
  sessionMode: Ref<'live' | 'replay'> = ref('live'),
): LiveScoreboardSource {
  return { activeSession, selectedSession, sessionMode };
}

describe('feedCountsOf', () => {
  it('条目回填 → 该场六计数', () => {
    expect(
      feedCountsOf(
        sessionItem({
          speech_count: 2,
          danmaku_count: 7,
          gift_cny: 31.5,
          visitor_count: 12,
          like_total: 340,
          llm_cost: 2.4,
        }),
      ),
    ).toEqual({
      speechCount: 2,
      danmakuCount: 7,
      giftCny: 31.5,
      visitorCount: 12,
      likeTotal: 340,
      llmCost: 2.4,
    });
  });

  it('无条目或字段未回填时归零/置 null（与 0 元、0 人区分未回填）', () => {
    expect(feedCountsOf(null)).toEqual({
      speechCount: 0,
      danmakuCount: 0,
      giftCny: null,
      visitorCount: null,
      likeTotal: null,
      llmCost: null,
    });
    expect(feedCountsOf(sessionItem())).toEqual({
      speechCount: 0,
      danmakuCount: 0,
      giftCny: null,
      visitorCount: null,
      likeTotal: null,
      llmCost: null,
    });
    // 后端明确给了 0 元付费合计（有付费记录但都不可折算）时如实显示 0
    expect(feedCountsOf(sessionItem({ gift_cny: 0 })).giftCny).toBe(0);
    // 后端明确给了 0 花费（该场无计费调用）时如实显示 0
    expect(feedCountsOf(sessionItem({ llm_cost: 0 })).llmCost).toBe(0);
  });
});

describe('llmTotalsOf', () => {
  it('命中率取 hit/prompt_tokens 口径', () => {
    expect(
      llmTotalsOf({
        total_tokens: 1500,
        total_prompt_tokens: 1000,
        cache_hit_tokens: 800,
      }),
    ).toEqual({ totalTokens: 1500, cacheHitRate: 0.8 });
  });

  it('无 prompt 用量或无 summary 时命中率为 null', () => {
    expect(
      llmTotalsOf({
        total_tokens: 10,
        total_prompt_tokens: 0,
        cache_hit_tokens: 0,
      }),
    ).toEqual({ totalTokens: 10, cacheHitRate: null });
    expect(llmTotalsOf(null)).toEqual({ totalTokens: null, cacheHitRate: null });
  });
});

describe('useLiveScoreboard（接口接线）', () => {
  let scope: EffectScope;

  beforeEach(() => {
    setActivePinia(createPinia());
    useWebSocketStore();
    scope = effectScope();
  });

  afterEach(() => {
    scope.stop();
    vi.clearAllMocks();
  });

  it('实时态 refreshCounts 从场次列表回填进行中场次计数；无进行中场次归零', async () => {
    const { counts, refreshCounts } = scope.run(() => useLiveScoreboard(sourceOf()))!;
    listSessionsMock.mockResolvedValue({
      data: listResponse([
        sessionItem({
          speech_count: 3,
          danmaku_count: 9,
          gift_cny: 12.5,
          visitor_count: 5,
          like_total: 40,
          llm_cost: 3.2,
        }),
      ]),
    } as never);
    await refreshCounts();
    expect(counts.value).toEqual({
      speechCount: 3,
      danmakuCount: 9,
      giftCny: 12.5,
      visitorCount: 5,
      likeTotal: 40,
      llmCost: 3.2,
    });

    // 下播后列表里没有进行中场次：计数归零、礼物回 null
    listSessionsMock.mockResolvedValue({ data: listResponse([]) } as never);
    await refreshCounts();
    expect(counts.value).toEqual({
      speechCount: 0,
      danmakuCount: 0,
      giftCny: null,
      visitorCount: null,
      likeTotal: null,
      llmCost: null,
    });
  });

  it('refreshCounts 失败静默，保持上次值', async () => {
    const { counts, refreshCounts } = scope.run(() => useLiveScoreboard(sourceOf()))!;
    listSessionsMock.mockResolvedValue({
      data: listResponse([sessionItem({ speech_count: 1, danmaku_count: 2, gift_cny: null })]),
    } as never);
    await refreshCounts();
    listSessionsMock.mockRejectedValue(new Error('down'));
    await refreshCounts();
    expect(counts.value).toEqual({
      speechCount: 1,
      danmakuCount: 2,
      giftCny: null,
      visitorCount: null,
      likeTotal: null,
      llmCost: null,
    });
  });

  it('回看态计数与时长直接读所选场次条目，不发列表请求', async () => {
    const selected = ref(
      sessionItem({
        is_active: false,
        started_at_ms: 1_000,
        ended_at_ms: 61_000,
        speech_count: 4,
        danmaku_count: 12,
        gift_cny: 3.5,
        visitor_count: 7,
        like_total: 88,
        llm_cost: 0.8,
      }),
    );
    const { counts, durationMs, refreshCounts } = scope.run(() =>
      useLiveScoreboard(sourceOf(ref(null), selected, ref('replay'))),
    )!;
    await refreshCounts(); // 回看态守卫：不发请求
    expect(listSessionsMock).not.toHaveBeenCalled();
    expect(counts.value).toEqual({
      speechCount: 4,
      danmakuCount: 12,
      giftCny: 3.5,
      visitorCount: 7,
      likeTotal: 88,
      llmCost: 0.8,
    });
    // 时长 = ended_at_ms - started_at_ms 固定值
    expect(durationMs.value).toBe(60_000);

    // 未正常下播的场次（无结束时刻）时长占位
    selected.value = sessionItem({ is_active: false, started_at_ms: 1_000, ended_at_ms: null });
    expect(durationMs.value).toBeNull();
    // 所选条目不在列表页内（回填字段为 null）：计数占位
    selected.value = sessionItem({
      is_active: false,
      speech_count: null,
      danmaku_count: null,
      gift_cny: null,
      visitor_count: null,
      like_total: null,
      llm_cost: null,
    });
    expect(counts.value).toEqual({
      speechCount: 0,
      danmakuCount: 0,
      giftCny: null,
      visitorCount: null,
      likeTotal: null,
      llmCost: null,
    });
  });

  it('回看切回实时态：计数换回轮询源并立即补拉一次', async () => {
    listSessionsMock.mockResolvedValue({
      data: listResponse([sessionItem({ speech_count: 8, danmaku_count: 20, gift_cny: 1 })]),
    } as never);
    const mode = ref<'live' | 'replay'>('replay');
    const { counts, refreshCounts } = scope.run(() =>
      useLiveScoreboard(sourceOf(ref(null), ref(sessionItem({ is_active: false })), mode)),
    )!;

    mode.value = 'live'; // watch 触发立即补拉，不等首个 15s 周期
    await flushMicrotasks();
    expect(listSessionsMock).toHaveBeenCalledTimes(1);
    expect(counts.value).toEqual({
      speechCount: 8,
      danmakuCount: 20,
      giftCny: 1,
      visitorCount: null,
      likeTotal: null,
      llmCost: null,
    });
    // 手动刷新照常工作（实时态守卫放行）
    await refreshCounts();
    expect(listSessionsMock).toHaveBeenCalledTimes(2);
  });

  it('refreshSummary 拉取汇总；失败静默保持上次值', async () => {
    // summary 仍带 total_cost（接口字段未变），但计分板花费已改走场次条目、不再消费它
    getUsageSummaryMock.mockResolvedValue({
      data: {
        total_tokens: 2000,
        total_prompt_tokens: 1000,
        cache_hit_tokens: 500,
        total_cost: 2.5,
      },
    } as never);
    const { llmTotals, refreshSummary } = scope.run(() => useLiveScoreboard(sourceOf()))!;
    await refreshSummary();
    expect(llmTotals.value).toEqual({ totalTokens: 2000, cacheHitRate: 0.5 });

    getUsageSummaryMock.mockRejectedValue(new Error('down'));
    await refreshSummary();
    expect(llmTotals.value).toEqual({ totalTokens: 2000, cacheHitRate: 0.5 });
  });
});

describe('useLiveScoreboard（keep-alive 轮询接线）', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    useWebSocketStore();
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  /** 消费组件挂在 <KeepAlive> 内，动态显隐触发激活/失活钩子 */
  function mountInKeepAlive(source: LiveScoreboardSource) {
    let apiRef!: ReturnType<typeof useLiveScoreboard>;
    const Child = defineComponent({
      setup() {
        apiRef = useLiveScoreboard(source);
        return () => h('div');
      },
    });
    const Host = defineComponent({
      props: { show: { type: Boolean, default: true } },
      setup(props) {
        return () => h(KeepAlive, () => (props.show ? h(Child) : null));
      },
    });
    const wrapper = mount(Host);
    return {
      api: apiRef,
      setActive: async (show: boolean) => {
        await wrapper.setProps({ show });
      },
      unmount: () => wrapper.unmount(),
    };
  }

  it('激活即各拉一次计数与汇总，之后按 15s/30s 周期保鲜', async () => {
    listSessionsMock.mockResolvedValue({
      data: listResponse([
        sessionItem({ speech_count: 3, danmaku_count: 9, gift_cny: 12.5, llm_cost: 1.2 }),
      ]),
    } as never);
    getUsageSummaryMock.mockResolvedValue({
      data: { total_tokens: 2000, total_prompt_tokens: 1000, cache_hit_tokens: 500 },
    } as never);

    const { api, unmount } = mountInKeepAlive(sourceOf());
    // keep-alive 首次挂载即激活：两路立即各拉一次（不依赖定时器推进）
    await flushMicrotasks();
    expect(listSessionsMock).toHaveBeenCalledTimes(1);
    expect(getUsageSummaryMock).toHaveBeenCalledTimes(1);
    expect(api.counts.value).toEqual({
      speechCount: 3,
      danmakuCount: 9,
      giftCny: 12.5,
      visitorCount: null,
      likeTotal: null,
      llmCost: 1.2,
    });
    expect(api.llmTotals.value).toEqual({ totalTokens: 2000, cacheHitRate: 0.5 });

    await vi.advanceTimersByTimeAsync(15_000);
    await flushMicrotasks();
    expect(listSessionsMock).toHaveBeenCalledTimes(2);
    expect(getUsageSummaryMock).toHaveBeenCalledTimes(1); // 30s 周期未到

    await vi.advanceTimersByTimeAsync(15_000);
    await flushMicrotasks();
    expect(listSessionsMock).toHaveBeenCalledTimes(3);
    expect(getUsageSummaryMock).toHaveBeenCalledTimes(2);

    unmount();
  });

  it('失活后两路轮询都停止', async () => {
    listSessionsMock.mockResolvedValue({ data: listResponse([]) } as never);
    getUsageSummaryMock.mockResolvedValue({ data: {} } as never);

    const { setActive, unmount } = mountInKeepAlive(sourceOf());
    await flushMicrotasks();
    await setActive(false);
    const listCalls = listSessionsMock.mock.calls.length;
    const summaryCalls = getUsageSummaryMock.mock.calls.length;
    await vi.advanceTimersByTimeAsync(60_000);
    await flushMicrotasks();
    expect(listSessionsMock.mock.calls.length).toBe(listCalls);
    expect(getUsageSummaryMock.mock.calls.length).toBe(summaryCalls);

    unmount();
  });

  it('回看态计数轮询暂停（激活与周期都不发列表请求），切回实时态立即补拉', async () => {
    listSessionsMock.mockResolvedValue({
      data: listResponse([sessionItem({ speech_count: 1, danmaku_count: 2, gift_cny: 0.5 })]),
    } as never);
    getUsageSummaryMock.mockResolvedValue({ data: {} } as never);
    const mode = ref<'live' | 'replay'>('replay');
    const { api, unmount } = mountInKeepAlive(
      sourceOf(ref(null), ref(sessionItem({ is_active: false })), mode),
    );

    // 激活即拉被回看态守卫拦下：计数读所选场次条目，无列表请求
    await flushMicrotasks();
    expect(listSessionsMock).not.toHaveBeenCalled();
    expect(api.counts.value).toEqual({
      speechCount: 0,
      danmakuCount: 0,
      giftCny: null,
      visitorCount: null,
      likeTotal: null,
      llmCost: null,
    });

    // 周期轮询在回看态被暂停
    await vi.advanceTimersByTimeAsync(60_000);
    await flushMicrotasks();
    expect(listSessionsMock).not.toHaveBeenCalled();

    // 切回实时态：立即补拉一次，之后恢复周期轮询
    mode.value = 'live';
    await flushMicrotasks();
    expect(listSessionsMock).toHaveBeenCalledTimes(1);
    expect(api.counts.value).toEqual({
      speechCount: 1,
      danmakuCount: 2,
      giftCny: 0.5,
      visitorCount: null,
      likeTotal: null,
      llmCost: null,
    });
    await vi.advanceTimersByTimeAsync(15_000);
    await flushMicrotasks();
    expect(listSessionsMock).toHaveBeenCalledTimes(2);

    unmount();
  });
});
