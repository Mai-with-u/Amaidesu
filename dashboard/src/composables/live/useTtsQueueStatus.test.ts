// useTtsQueueStatus.ts 的事件聚合与在途卡住警戒判定测试
//
// 覆盖：started/finished/failed/dropped 聚合（出声中配对、合成失败计数、
// 打断丢弃不计入合成失败）、静默口径（出声中=0 / 无 settled=null /
// 距最近 settled）、在途卡住警戒（30s 阈值边界、进度心跳重置计时、
// settle 解除、空闲期不警戒、缺 started 的零散进度事件不计入）。

import { effectScope, type EffectScope } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { useEventsStore, useWebSocketStore } from '@/stores';
import {
  aggregateTtsQueueSnapshot,
  isStuckWarning,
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
  it('无事件：出声中/合成失败为 0，静默与在途卡住均为 null（无从判定）', () => {
    expect(aggregateTtsQueueSnapshot([], 10_000)).toEqual({
      inFlightCount: 0,
      failureCount: 0,
      gapMs: null,
      inFlightStalledMs: null,
    });
  });

  it('started 未 settled：计出声中，静默记 0，在途卡住 = now - started', () => {
    const events = [
      event('1', 'tts.utterance.started', 8_000, { utterance_id: 'utt_a' }),
      event('2', 'tts.utterance.finished', 9_000, { utterance_id: 'utt_a' }),
      event('3', 'tts.utterance.started', 9_500, { utterance_id: 'utt_b' }),
    ];
    expect(aggregateTtsQueueSnapshot(events, 10_000)).toEqual({
      inFlightCount: 1,
      failureCount: 0,
      gapMs: 0,
      inFlightStalledMs: 500,
    });
  });

  it('playback_started / sentence_boundary 刷新该句最近进度时刻', () => {
    const events = [
      event('1', 'tts.utterance.started', 8_000, { utterance_id: 'utt_a' }),
      event('2', 'tts.utterance.playback_started', 9_000, { utterance_id: 'utt_a' }),
      event('3', 'tts.utterance.sentence_boundary', 12_000, { utterance_id: 'utt_a' }),
    ];
    // 句子仍在途，最近进度停在 12s 的句间停顿结束点
    expect(aggregateTtsQueueSnapshot(events, 20_000).inFlightStalledMs).toBe(8_000);
  });

  it('多句同时在途：取距最近进度事件最久的那句计算在途卡住', () => {
    const events = [
      event('1', 'tts.utterance.started', 8_000, { utterance_id: 'utt_a' }),
      event('2', 'tts.utterance.started', 20_000, { utterance_id: 'utt_b' }),
    ];
    expect(aggregateTtsQueueSnapshot(events, 30_000).inFlightStalledMs).toBe(22_000);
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
      inFlightStalledMs: null,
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
      inFlightStalledMs: null,
    });
  });

  it('静默 = now - 最近一句 settled（finished 刷新起点）', () => {
    const events = [
      event('1', 'tts.utterance.finished', 7_000, { utterance_id: 'utt_a' }),
      event('2', 'tts.utterance.finished', 9_000, { utterance_id: 'utt_b' }),
    ];
    expect(aggregateTtsQueueSnapshot(events, 10_000).gapMs).toBe(1_000);
  });

  it('缺 started 的零散进度事件不制造在途句（started 被窗口滚出后不误报）', () => {
    const events = [
      event('1', 'tts.utterance.playback_started', 8_000, { utterance_id: 'utt_a' }),
      event('2', 'tts.utterance.sentence_boundary', 9_000, { utterance_id: 'utt_b' }),
    ];
    expect(aggregateTtsQueueSnapshot(events, 60_000)).toEqual({
      inFlightCount: 0,
      failureCount: 0,
      gapMs: null,
      inFlightStalledMs: null,
    });
  });
});

describe('isStuckWarning', () => {
  it('在途卡住 >30s 警戒；≤30s 或 null（无在途句）不警戒', () => {
    expect(isStuckWarning(29_900)).toBe(false);
    expect(isStuckWarning(30_000)).toBe(false);
    expect(isStuckWarning(30_001)).toBe(true);
    expect(isStuckWarning(null)).toBe(false);
  });
});

describe('在途卡住警戒场景（aggregate + isStuckWarning 联用）', () => {
  it('在途句 29.9s 无进度：阈值内不警戒', () => {
    const events = [event('1', 'tts.utterance.started', 0, { utterance_id: 'utt_a' })];
    const snapshot = aggregateTtsQueueSnapshot(events, 29_900);
    expect(snapshot.inFlightStalledMs).toBe(29_900);
    expect(isStuckWarning(snapshot.inFlightStalledMs)).toBe(false);
  });

  it('在途句超 30s 无进度：警戒', () => {
    const events = [event('1', 'tts.utterance.started', 0, { utterance_id: 'utt_a' })];
    const snapshot = aggregateTtsQueueSnapshot(events, 30_100);
    expect(snapshot.inFlightStalledMs).toBe(30_100);
    expect(isStuckWarning(snapshot.inFlightStalledMs)).toBe(true);
  });

  it('进度心跳重置计时：playback_started 后从该时刻重计 30s', () => {
    const events = [
      event('1', 'tts.utterance.started', 0, { utterance_id: 'utt_a' }),
      event('2', 'tts.utterance.playback_started', 25_000, { utterance_id: 'utt_a' }),
    ];
    // started 后 35s，但 25s 处有首块出声心跳，卡住只计 10s
    const snapshot = aggregateTtsQueueSnapshot(events, 35_000);
    expect(snapshot.inFlightStalledMs).toBe(10_000);
    expect(isStuckWarning(snapshot.inFlightStalledMs)).toBe(false);
  });

  it('进度心跳重置计时：sentence_boundary 后从该时刻重计 30s', () => {
    const events = [
      event('1', 'tts.utterance.started', 0, { utterance_id: 'utt_a' }),
      event('2', 'tts.utterance.sentence_boundary', 25_000, { utterance_id: 'utt_a' }),
    ];
    const snapshot = aggregateTtsQueueSnapshot(events, 35_000);
    expect(snapshot.inFlightStalledMs).toBe(10_000);
    expect(isStuckWarning(snapshot.inFlightStalledMs)).toBe(false);
  });

  it('空闲回归锚：无在途句、已静默 174s 不警戒（警戒对象是在途卡住而非静默）', () => {
    const events = [
      event('1', 'tts.utterance.started', 0, { utterance_id: 'utt_a' }),
      event('2', 'tts.utterance.finished', 10_000, { utterance_id: 'utt_a' }),
    ];
    const snapshot = aggregateTtsQueueSnapshot(events, 184_000);
    expect(snapshot.gapMs).toBe(174_000);
    expect(snapshot.inFlightStalledMs).toBeNull();
    expect(isStuckWarning(snapshot.inFlightStalledMs)).toBe(false);
  });

  it('failed 出清在途：不再警戒', () => {
    const events = [
      event('1', 'tts.utterance.started', 0, { utterance_id: 'utt_a' }),
      event('2', 'tts.utterance.failed', 10_000, { utterance_id: 'utt_a' }),
    ];
    const snapshot = aggregateTtsQueueSnapshot(events, 100_000);
    expect(snapshot.inFlightStalledMs).toBeNull();
    expect(isStuckWarning(snapshot.inFlightStalledMs)).toBe(false);
  });

  it('dropped 出清在途：不再警戒', () => {
    const events = [
      event('1', 'tts.utterance.started', 0, { utterance_id: 'utt_a' }),
      event('2', 'tts.utterance.dropped', 10_000, { utterance_id: 'utt_a', reason: 'interrupted' }),
    ];
    const snapshot = aggregateTtsQueueSnapshot(events, 100_000);
    expect(snapshot.inFlightStalledMs).toBeNull();
    expect(isStuckWarning(snapshot.inFlightStalledMs)).toBe(false);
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

  it('从 events store 派生警戒：在途句最近进度在 30s 内不警戒', () => {
    const store = useEventsStore();
    store.events = [
      event('1', 'tts.utterance.started', Date.now() - 1_000, { utterance_id: 'utt_a' }),
    ];
    const { queueStatus, warning } = scope.run(() => useTtsQueueStatus())!;
    expect(queueStatus.value.inFlightStalledMs).not.toBeNull();
    expect(warning.value).toBe(false);
  });
});
