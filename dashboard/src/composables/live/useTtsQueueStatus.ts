/**
 * TTS 队列状态：聚合 tts.utterance.started / playback_started /
 * sentence_boundary / finished / failed / dropped 六事件，回答"引擎此刻
 * 出声了吗、等了多久、坏了几句、有没有句子卡住"。
 *
 * 警戒判读口径：警戒对象是"在途句卡住"，不是"静默过久"。流式合成引擎在
 * 合成开始之前就发布 started（首块音频尚未到手），合成排队或挂死期间句子
 * 一直处于"已 started 未 settled"的在途态且没有任何播放进度——按静默判
 * 警戒此时反而记 0、永远不亮；而空闲期（主播本来没在说话）静默天然很长，
 * 按静默判警戒则必然常亮成噪音。因此在途判定：存在出声中的句子，且该句
 * 距最近一个前端可观测的进度事件（started / playback_started /
 * sentence_boundary 之一）超过 WARN_STUCK_MS 才亮警戒。空闲期无在途句，
 * 永不亮；正常长句播放中有进度心跳刷新计时，不误报。
 *
 * 已静默口径（中性提示，不参与警戒）：每句约 2.5s 静默属正常句间节奏
 * （上一句播完到下一句开始出声的编排间隔）。静默 = 距最近一句 settled
 * （finished、failed 或 dropped——被丢弃/打断的语句同样结束了发声占用）
 * 经过的毫秒数；存在出声中的句子即视为正在出声，静默记 0。
 *
 * 生命周期：本组合式无自有定时器与订阅——事件序列读全局 events store
 * （WS 连接与缓冲归 store），逐秒刷新读共享 useNowTick 时钟（引用计数
 * 启停、keep-alive 激活态持有，隐藏即停走）。所有状态均为派生计算，无
 * 需启停，离开页面自然静止。
 *
 * 计数口径：events store 为有界缓冲（约千条窗口），合成失败/发言计数是
 * "近期窗口"口径而非整场累计——窗口滚动后早期事件不再计入；某句的
 * started 事件被窗口滚出后该在途句整体不可见（计数与卡住计时一并消失），
 * 与整体"近期窗口"口径一致。
 */
import { computed } from 'vue';
import { storeToRefs } from 'pinia';
import { useEventsStore } from '@/stores';
import { EVENT } from '@/types/events';
import { useNowTick } from '@/composables/useNowTick';
import type { WebSocketMessage } from '@/types';

/** 正常句间节奏静默：约 2.5s（编排间隔的历史实测值，仅作"已静默"胶囊的 UI 提示口径，与警戒无关） */
export const NORMAL_GAP_MS = 2500;
/**
 * 在途卡住警戒线：出声中的句子距最近一个进度事件超过 30s 判为卡住。
 * 校准依据：2026-12-27 用 12-23~12-27 五天事件日志实测 550 句，句内相邻
 * 进度事件间隔 p99=5.2s、最大 8.1s（一个超长顺滑句），30s 约留 3.7 倍余量。
 * 已知取舍：若某引擎的播放路径不发 playback_started / sentence_boundary
 * 两个进度事件，只有 started→finished 两事件的长句可能在此阈值下误报；
 * 现行流式引擎两类进度事件齐全。
 */
export const WARN_STUCK_MS = 30_000;

/** TTS 队列状态快照（纯派生，无副作用） */
export interface TtsQueueSnapshot {
  /** 出声中句数：已 started 且未 settled（finished/failed/dropped）的发声实例 */
  inFlightCount: number;
  /** 合成失败句数（近期事件窗口内 tts.utterance.failed 计数；dropped 是被打断，
   *  不算合成失败，不计入） */
  failureCount: number;
  /** 最近静默毫秒：距最近一句 settled 的时间；正在出声时为 0；窗口内尚无 settled 事件为 null */
  gapMs: number | null;
  /** 在途卡住毫秒：出声中各句距其最近进度事件（started/playback_started/
   *  sentence_boundary）的间隔里最久的一个（多句同时在途取最久那句）；
   *  无在途句时为 null */
  inFlightStalledMs: number | null;
}

interface AggState {
  /** 在途句 → 该句最近一次进度事件的时刻（键集合即在途句集合） */
  inFlight: Map<string, number>;
  failureCount: number;
  lastSettledMs: number | null;
}

function settled(state: AggState, message: WebSocketMessage): void {
  const utteranceId = message.data.utterance_id;
  if (typeof utteranceId === 'string') state.inFlight.delete(utteranceId);
  state.lastSettledMs = message.timestamp_ms;
}

/** 进度事件只对已 started 的在途句刷新计时；缺 started 的零散进度事件不制造在途句 */
function progressed(state: AggState, message: WebSocketMessage): void {
  const utteranceId = message.data.utterance_id;
  if (typeof utteranceId === 'string' && state.inFlight.has(utteranceId)) {
    state.inFlight.set(utteranceId, message.timestamp_ms);
  }
}

/** 事件序列 → 队列状态聚合（纯函数，测试与派生计算共用） */
export function aggregateTtsQueueSnapshot(
  events: WebSocketMessage[],
  nowMs: number,
): TtsQueueSnapshot {
  const state: AggState = { inFlight: new Map(), failureCount: 0, lastSettledMs: null };
  for (const message of events) {
    if (message.type === EVENT.ttsUtteranceStarted) {
      const utteranceId = message.data.utterance_id;
      if (typeof utteranceId === 'string') state.inFlight.set(utteranceId, message.timestamp_ms);
    } else if (message.type === EVENT.ttsUtterancePlaybackStarted) {
      progressed(state, message);
    } else if (message.type === EVENT.ttsUtteranceSentenceBoundary) {
      progressed(state, message);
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
  const oldestProgressMs = state.inFlight.size > 0 ? Math.min(...state.inFlight.values()) : null;
  return {
    inFlightCount: state.inFlight.size,
    failureCount: state.failureCount,
    gapMs,
    inFlightStalledMs: oldestProgressMs === null ? null : nowMs - oldestProgressMs,
  };
}

/** 在途卡住是否过警戒线（null = 无在途句，无从卡起，不警戒） */
export function isStuckWarning(inFlightStalledMs: number | null): boolean {
  return inFlightStalledMs !== null && inFlightStalledMs > WARN_STUCK_MS;
}

export function useTtsQueueStatus() {
  const { events } = storeToRefs(useEventsStore());
  const nowTick = useNowTick();

  const queueStatus = computed<TtsQueueSnapshot>(() =>
    aggregateTtsQueueSnapshot(events.value, nowTick.value),
  );
  const warning = computed(() => isStuckWarning(queueStatus.value.inFlightStalledMs));

  return { queueStatus, warning };
}
