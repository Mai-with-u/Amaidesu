// useActiveLiveSession.ts 进行中场次全局信号的测试
//
// 覆盖：active 接口拉取与进行中场次判定、无场次/接口失败时的降级保持、
// 场次生命周期事件到达即刷新、周期轮询兜底。
// 直播控制台不用本组合式（该页 useLiveSessions 已持有同一状态），消费方是
// Agent 页与全局命令面板。

import { effectScope, nextTick, type EffectScope } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { liveSessionsApi } from '@/api';
import { useEventsStore, useWebSocketStore } from '@/stores';
import { useActiveLiveSession } from '@/composables/live/useActiveLiveSession';
import type { LiveSessionItem } from '@/types';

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
  liveSessionsApi: {
    list: vi.fn(),
  },
}));

function sessionItem(partial: Partial<LiveSessionItem>): LiveSessionItem {
  return {
    live_session_id: 1,
    source: 'manual',
    kind: 'live',
    title: null,
    notes: null,
    room_id: 'room',
    platform: 'simulator',
    started_at_ms: 9_000_000,
    ended_at_ms: null,
    message_count: 3,
    is_active: false,
    settled_at_ms: null,
    settle_attempts: 0,
    reviewed_at_ms: null,
    overview: null,
    state: 'settled',
    settle_failure: null,
    ...partial,
  };
}

const listMock = vi.mocked(liveSessionsApi.list);

describe('useActiveLiveSession', () => {
  let scope: EffectScope;

  beforeEach(() => {
    setActivePinia(createPinia());
    vi.useFakeTimers();
    // 生命周期事件 → 刷新的 watch 依赖 events store
    useWebSocketStore();
    scope = effectScope();
    listMock.mockResolvedValue({
      data: { items: [], active_session_id: null, total: 0 },
    } as never);
  });

  afterEach(() => {
    scope.stop();
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  function mount() {
    return scope.run(() => useActiveLiveSession())!;
  }

  it('refresh：拉到进行中场次，hasActiveSession 为真', async () => {
    const composable = mount();
    listMock.mockResolvedValue({
      data: { items: [sessionItem({ live_session_id: 7, is_active: true })], total: 1 },
    } as never);
    await composable.refresh();
    expect(listMock).toHaveBeenCalledWith({ state: 'active', limit: 1 });
    expect(composable.activeSession.value?.live_session_id).toBe(7);
    expect(composable.hasActiveSession.value).toBe(true);
  });

  it('无进行中场次时 activeSession 为 null', async () => {
    const composable = mount();
    await composable.refresh();
    expect(composable.activeSession.value).toBeNull();
    expect(composable.hasActiveSession.value).toBe(false);
  });

  it('接口失败时保持上次值不置空', async () => {
    const composable = mount();
    listMock.mockResolvedValue({
      data: { items: [sessionItem({ live_session_id: 3, is_active: true })], total: 1 },
    } as never);
    await composable.refresh();
    expect(composable.hasActiveSession.value).toBe(true);

    listMock.mockRejectedValue(new Error('network'));
    await composable.refresh();
    expect(composable.activeSession.value?.live_session_id).toBe(3);
  });

  it('live.started 生命周期事件到达即刷新', async () => {
    mount();
    const store = useEventsStore();
    await nextTick();
    listMock.mockClear();

    store.events = [{ id: '1', type: 'live.started', timestamp_ms: 1, data: {} }];
    await nextTick();
    await vi.advanceTimersByTimeAsync(0);
    expect(listMock).toHaveBeenCalled();
  });

  it('周期轮询兜底：到间隔即重拉', async () => {
    mount();
    // 启动只建定时器不立即首拉（首拉由消费方激活态/显式 refresh 负责）
    expect(listMock).toHaveBeenCalledTimes(0);

    await vi.advanceTimersByTimeAsync(30_000);
    expect(listMock).toHaveBeenCalledTimes(1);
  });
});
