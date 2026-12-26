// useTtsQueueStatus.ts 的事件聚合与静默警戒判定测试
//
// 覆盖：started/finished/failed/dropped 聚合（出声中配对、合成失败计数、
// 打断丢弃不计入合成失败）、静默口径（出声中=0 / 无 settled=null /
// 距最近 settled）、2.5s 正常与 3s 警戒线判定。

import { effectScope, type EffectScope } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { useEventsStore, useWebSocketStore } from '@/stores';
import {
  aggregateTtsQueueSnapshot,
  isGapWarning,
  useTtsQueueStatus,
} from '@/composables/live/useTtsQueueStatus';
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

function event(
  id: string,
  type: string,
  tsMs: number,
  data: Record<string, unknown> = {},
): WebSocketMessage & { id: string } {
  return { id, type: type as WsMessageType, timestamp_ms: tsMs, data };
}

describe('aggregateTtsQueueSnapshot', () => {
  it('无事件：出声中/合成失败为 0，静默为 null（无从判定）', () => {
    expect(aggregateTtsQueueSnapshot([], 10_000)).toEqual({
      inFlightCount: 0,
      failureCount: 0,
      gapMs: null,
    });
  });

  it('started 未 settled：计出声中，静默记 0（正在出声）', () => {
    const events = [
      event('1', 'tts.utterance.started', 8_000, { utterance_id: 'utt_a' }),
      event('2', 'tts.utterance.finished', 9_000, { utterance_id: 'utt_a' }),
      event('3', 'tts.utterance.started', 9_500, { utterance_id: 'utt_b' }),
    ];
    expect(aggregateTtsQueueSnapshot(events, 10_000)).toEqual({
      inFlightCount: 1,
      failureCount: 0,
      gapMs: 0,
    });
  });

  it('failed 同样使出声中出清并计入合成失败、刷新静默起点', () => {
    const events = [
      event('1', 'tts.utterance.started', 8_000, { utterance_id: 'utt_a' }),
      event('2', 'tts.utterance.failed', 8_500, { utterance_id: 'utt_a' }),
    ];
    expect(aggregateTtsQueueSnapshot(events, 10_000)).toEqual({
      inFlightCount: 0,
      failureCount: 1,
      gapMs: 1_500,
    });
  });

  it('dropped 同样使出声中出清并刷新静默起点，但不计入合成失败（被打断≠合成失败）', () => {
    const events = [
      event('1', 'tts.utterance.started', 8_000, { utterance_id: 'utt_a' }),
      event('2', 'tts.utterance.dropped', 8_500, { utterance_id: 'utt_a', reason: 'interrupted' }),
    ];
    expect(aggregateTtsQueueSnapshot(events, 10_000)).toEqual({
      inFlightCount: 0,
      failureCount: 0,
      gapMs: 1_500,
    });
  });

  it('静默 = now - 最近一句 settled（finished 刷新起点）', () => {
    const events = [
      event('1', 'tts.utterance.finished', 7_000, { utterance_id: 'utt_a' }),
      event('2', 'tts.utterance.finished', 9_000, { utterance_id: 'utt_b' }),
    ];
    expect(aggregateTtsQueueSnapshot(events, 10_000).gapMs).toBe(1_000);
  });
});

describe('isGapWarning', () => {
  it('2.5s 正常句间节奏不警戒；>3s 警戒；null 不警戒', () => {
    expect(isGapWarning(2_500)).toBe(false);
    expect(isGapWarning(3_000)).toBe(false);
    expect(isGapWarning(3_001)).toBe(true);
    expect(isGapWarning(null)).toBe(false);
  });
});

describe('useTtsQueueStatus（store 接线）', () => {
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

  it('从 events store 派生出声中与合成失败计数', () => {
    const store = useEventsStore();
    store.events = [
      event('1', 'tts.utterance.started', 1_000, { utterance_id: 'utt_a' }),
      event('2', 'tts.utterance.failed', 2_000, { utterance_id: 'utt_b' }),
      event('3', 'tts.utterance.started', 3_000, { utterance_id: 'utt_c' }),
    ];
    const { queueStatus } = scope.run(() => useTtsQueueStatus())!;
    expect(queueStatus.value.inFlightCount).toBe(2);
    expect(queueStatus.value.failureCount).toBe(1);
  });
});
