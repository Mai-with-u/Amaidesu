// useLiveScoreboard.ts 的账目计数映射与 LLM 汇总派生测试
//
// 覆盖：本场累计三计数从场次列表接口回填（无回填字段时归零/置 null）、
// 拉取失败静默保持上次值、token 汇总与 hit/prompt_tokens 缓存命中率。
// 礼物折算口径（金瓜子 1000=1 元、SC 并入）已收敛到后端 to_cny /
// cny_total，前端不再折算。

import { ref } from 'vue';
import { effectScope, type EffectScope } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { llmApi, liveSessionsApi } from '@/api';
import { useWebSocketStore } from '@/stores';
import { feedCountsOf, llmTotalsOf, useLiveScoreboard } from '@/composables/live/useLiveScoreboard';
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

describe('feedCountsOf', () => {
  it('进行中场次条目 → 本场累计三计数', () => {
    expect(
      feedCountsOf(sessionItem({ speech_count: 2, danmaku_count: 7, gift_cny: 31.5 })),
    ).toEqual({ speechCount: 2, danmakuCount: 7, giftCny: 31.5 });
  });

  it('无条目或字段未回填时归零、无可折算付费为 null（与 0 元区分）', () => {
    expect(feedCountsOf(null)).toEqual({ speechCount: 0, danmakuCount: 0, giftCny: null });
    expect(feedCountsOf(sessionItem())).toEqual({ speechCount: 0, danmakuCount: 0, giftCny: null });
    // 历史条目（非进行中场次）三字段为 null，同样归零
    expect(
      feedCountsOf(
        sessionItem({ is_active: false, speech_count: null, danmaku_count: null, gift_cny: null }),
      ),
    ).toEqual({ speechCount: 0, danmakuCount: 0, giftCny: null });
    // 后端明确给了 0 元付费合计（有付费记录但都不可折算）时如实显示 0
    expect(feedCountsOf(sessionItem({ gift_cny: 0 })).giftCny).toBe(0);
  });
});

describe('llmTotalsOf', () => {
  it('命中率取 hit/prompt_tokens 口径', () => {
    expect(
      llmTotalsOf({ total_tokens: 1500, total_prompt_tokens: 1000, cache_hit_tokens: 800 }),
    ).toEqual({ totalTokens: 1500, cacheHitRate: 0.8 });
  });

  it('无 prompt 用量或无 summary 时命中率为 null', () => {
    expect(llmTotalsOf({ total_tokens: 10, total_prompt_tokens: 0, cache_hit_tokens: 0 })).toEqual({
      totalTokens: 10,
      cacheHitRate: null,
    });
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

  it('refreshCounts 从场次列表回填进行中场次的本场累计计数；无进行中场次归零', async () => {
    const { counts, refreshCounts } = scope.run(() => useLiveScoreboard(ref(null)))!;
    listSessionsMock.mockResolvedValue({
      data: listResponse([sessionItem({ speech_count: 3, danmaku_count: 9, gift_cny: 12.5 })]),
    } as never);
    await refreshCounts();
    expect(counts.value).toEqual({ speechCount: 3, danmakuCount: 9, giftCny: 12.5 });

    // 下播后列表里没有进行中场次：计数归零、礼物回 null
    listSessionsMock.mockResolvedValue({ data: listResponse([]) } as never);
    await refreshCounts();
    expect(counts.value).toEqual({ speechCount: 0, danmakuCount: 0, giftCny: null });
  });

  it('refreshCounts 失败静默，保持上次值', async () => {
    const { counts, refreshCounts } = scope.run(() => useLiveScoreboard(ref(null)))!;
    listSessionsMock.mockResolvedValue({
      data: listResponse([sessionItem({ speech_count: 1, danmaku_count: 2, gift_cny: null })]),
    } as never);
    await refreshCounts();
    listSessionsMock.mockRejectedValue(new Error('down'));
    await refreshCounts();
    expect(counts.value).toEqual({ speechCount: 1, danmakuCount: 2, giftCny: null });
  });

  it('refreshSummary 拉取汇总；失败静默保持上次值', async () => {
    getUsageSummaryMock.mockResolvedValue({
      data: { total_tokens: 2000, total_prompt_tokens: 1000, cache_hit_tokens: 500 },
    } as never);
    const { llmTotals, refreshSummary } = scope.run(() => useLiveScoreboard(ref(null)))!;
    await refreshSummary();
    expect(llmTotals.value).toEqual({ totalTokens: 2000, cacheHitRate: 0.5 });

    getUsageSummaryMock.mockRejectedValue(new Error('down'));
    await refreshSummary();
    expect(llmTotals.value).toEqual({ totalTokens: 2000, cacheHitRate: 0.5 });
  });
});
