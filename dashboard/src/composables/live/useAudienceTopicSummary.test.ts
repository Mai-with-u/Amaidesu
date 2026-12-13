// useAudienceTopicSummary.ts 话题行数据源组合式的测试
//
// 覆盖：事件投影取最新一条、REST 首屏回填与空态、事件优先于 REST、事件 text
// 为空串表示清空回空态、REST 失败静默保留旧值。

import { effectScope, type EffectScope } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { streamerApi } from '@/api';
import { useEventsStore, useWebSocketStore } from '@/stores';
import {
  useAudienceTopicSummary,
  topicSummaryOf,
} from '@/composables/live/useAudienceTopicSummary';
import type { WebSocketMessage, WsMessageType } from '@/types';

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
  streamerApi: {
    getStatus: vi.fn(),
    getAudienceTopicSummary: vi.fn(),
    toggleProactive: vi.fn(),
    testDecision: vi.fn(),
    triggerProactive: vi.fn(),
  },
}));

const getSummaryMock = vi.mocked(streamerApi.getAudienceTopicSummary);

function event(
  id: string,
  type: string,
  tsMs: number,
  data: Record<string, unknown>,
): WebSocketMessage & { id: string } {
  return { id, type: type as WsMessageType, timestamp_ms: tsMs, data };
}

describe('topicSummaryOf', () => {
  it('非数值 updated_ms 归一为 null，缺失 text 归一为空串', () => {
    expect(topicSummaryOf({ text: '在聊考试', updated_ms: 1234 })).toEqual({
      text: '在聊考试',
      updatedMs: 1234,
    });
    expect(topicSummaryOf(undefined)).toEqual({ text: '', updatedMs: null });
  });
});

describe('useAudienceTopicSummary', () => {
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

  function mount() {
    return scope.run(() => useAudienceTopicSummary())!;
  }

  it('无事件且未回填时 summary 为 null', () => {
    const { summary } = mount();
    expect(summary.value).toBeNull();
  });

  it('事件投影取缓冲中最新一条；text 为空串表示清空', () => {
    const { summary } = mount();
    const store = useEventsStore();
    store.events = [
      event('1', 'streamer.audience_topic_summary', 1000, { text: '在聊考试', updated_ms: 1000 }),
      event('2', 'streamer.audience_topic_summary', 2000, { text: '', updated_ms: 2000 }),
    ];
    expect(summary.value).toEqual({ text: '', updatedMs: 2000 });
  });

  it('REST 回填供首屏使用；事件存在时优先于 REST 快照', async () => {
    getSummaryMock.mockResolvedValue({
      data: { has_summary: true, live_session_id: 7, summary: '在聊考试', updated_ms: 500 },
    } as never);
    const { summary, loadLatest } = mount();
    await loadLatest();
    expect(summary.value).toEqual({ text: '在聊考试', updatedMs: 500 });

    const store = useEventsStore();
    store.events = [
      event('1', 'streamer.audience_topic_summary', 9000, { text: '事件更新', updated_ms: 9000 }),
    ];
    expect(summary.value).toEqual({ text: '事件更新', updatedMs: 9000 });
  });

  it('REST 空态（has_summary=false）回填为无摘要状态', async () => {
    getSummaryMock.mockResolvedValue({ data: { has_summary: false } } as never);
    const { summary, loadLatest } = mount();
    await loadLatest();
    expect(summary.value).toEqual({ text: '', updatedMs: null });
  });

  it('REST 失败静默保留旧值', async () => {
    getSummaryMock.mockRejectedValueOnce(new Error('503'));
    const { summary, loadLatest } = mount();
    await loadLatest();
    expect(summary.value).toBeNull();

    getSummaryMock.mockResolvedValue({
      data: { has_summary: true, live_session_id: 7, summary: '在聊考试', updated_ms: 500 },
    } as never);
    await loadLatest();
    expect(summary.value).toEqual({ text: '在聊考试', updatedMs: 500 });
  });
});
