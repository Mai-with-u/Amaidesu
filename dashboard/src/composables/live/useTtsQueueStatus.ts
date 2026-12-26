/**
 * TTS 队列状态：聚合 tts.utterance.started/finished/failed/dropped 四事件，
 * 回答"引擎此刻出声了吗、等了多久、坏了几句"。
 *
 * 警戒判读口径（历史实测沉淀）：每句约 2.5s 静默属正常句间节奏（上一句
 * 播完到下一句开始出声的编排间隔）；静默超过 3s 过警戒线，提示语音合成
 * 可能跟不上（合成排队/服务不可达）。静默 = 距最近一句 settled（finished、
 * failed 或 dropped——被丢弃/打断的语句同样结束了发声占用）经过的毫秒数；
 * 存在出声中的句子（已 started 未 settled）即视为正在出声，静默记 0。
 *
 * 生命周期：本组合式无自有定时器与订阅——事件序列读全局 events store
 * （WS 连接与缓冲归 store），逐秒刷新读共享 useNowTick 时钟（引用计数
 * 启停、keep-alive 激活态持有，隐藏即停走）。所有状态均为派生计算，无
 * 需启停，离开页面自然静止。
 *
 * 计数口径：events store 为有界缓冲（约千条窗口），合成失败/发言计数是
 * "近期窗口"口径而非整场累计——窗口滚动后早期事件不再计入。
 */
import { computed } from 'vue';
import { storeToRefs } from 'pinia';
import { useEventsStore } from '@/stores';
import { EVENT } from '@/types/events';
import { useNowTick } from '@/composables/useNowTick';
import type { WebSocketMessage } from '@/types';

/** 正常句间节奏静默：约 2.5s（编排间隔的历史实测值，仅作 UI 提示口径） */
export const NORMAL_GAP_MS = 2500;
/** 警戒线静默：超过 3s 提示语音合成可能跟不上 */
export const WARN_GAP_MS = 3000;

/** TTS 队列状态快照（纯派生，无副作用） */
export interface TtsQueueSnapshot {
  /** 出声中句数：已 started 且未 settled（finished/failed/dropped）的发声实例 */
  inFlightCount: number;
  /** 合成失败句数（近期事件窗口内 tts.utterance.failed 计数；dropped 是被打断，
   *  不算合成失败，不计入） */
  failureCount: number;
  /** 最近静默毫秒：距最近一句 settled 的时间；正在出声时为 0；窗口内尚无 settled 事件为 null */
  gapMs: number | null;
}

interface AggState {
  inFlight: Set<string>;
  failureCount: number;
  lastSettledMs: number | null;
}

function settled(state: AggState, message: WebSocketMessage): void {
  const utteranceId = message.data.utterance_id;
  if (typeof utteranceId === 'string') state.inFlight.delete(utteranceId);
  state.lastSettledMs = message.timestamp_ms;
}

/** 事件序列 → 队列状态聚合（纯函数，测试与派生计算共用） */
export function aggregateTtsQueueSnapshot(
  events: WebSocketMessage[],
  nowMs: number,
): TtsQueueSnapshot {
  const state: AggState = { inFlight: new Set(), failureCount: 0, lastSettledMs: null };
  for (const message of events) {
    if (message.type === EVENT.ttsUtteranceStarted) {
      const utteranceId = message.data.utterance_id;
      if (typeof utteranceId === 'string') state.inFlight.add(utteranceId);
    } else if (message.type === EVENT.ttsUtteranceFinished) {
      settled(state, message);
    } else if (message.type === EVENT.ttsUtteranceFailed) {
      settled(state, message);
      state.failureCount += 1;
    } else if (message.type === EVENT.ttsUtteranceDropped) {
      // 被丢弃（被高优打断/过期作废等，见 UtteranceDroppedPayload.reason）：同样结束了发声占用，但不是合成失败
      settled(state, message);
    }
  }
  const gapMs =
    state.inFlight.size > 0 ? 0 : state.lastSettledMs === null ? null : nowMs - state.lastSettledMs;
  return { inFlightCount: state.inFlight.size, failureCount: state.failureCount, gapMs };
}

/** 静默是否过警戒线（null = 无从判定，不算警戒） */
export function isGapWarning(gapMs: number | null): boolean {
  return gapMs !== null && gapMs > WARN_GAP_MS;
}

export function useTtsQueueStatus() {
  const { events } = storeToRefs(useEventsStore());
  const nowTick = useNowTick();

  const queueStatus = computed<TtsQueueSnapshot>(() =>
    aggregateTtsQueueSnapshot(events.value, nowTick.value),
  );
  const warning = computed(() => isGapWarning(queueStatus.value.gapMs));

  return { queueStatus, warning };
}
