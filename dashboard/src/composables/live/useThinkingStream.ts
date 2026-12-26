/**
 * 思考流（WS kind="stream"；best-effort 观测通道）的视图层消费。
 *
 * 只在视图层合成：按 (round_id, phase, step) 累积思考段，再合成 kind='thinking'
 * 的时间线行与事件条目按时间归并（不进 events store、不落库、不回看）。
 * 状态是模块级单例——思考流不落库，但同一访问内切页再回来时时间线事件行
 * （全局 store）不丢，思考行不应因页面切换单独消失；常驻内存靠轮数/步数
 * 上限保尾约束。
 *
 * keep-alive 生命周期语义：WS 订阅、合批定时器与 ticker 均不随页面激活态启停。
 * WS 订阅在首次使用时挂接一次，随应用生命周期存在——页面失活期间思考增量
 * 照常接收并累积，切页回来不丢，这正是单例设计的目的；合批定时器与 ticker
 * 都是短生命周期、由数据驱动的定时器（ticker 仅在存在未结束段时运行），
 * 与激活态无关。
 *
 * 段的接收状态：后端在 LLM 流式响应收尾补发显式结束信号（thinking.end），
 * 前端据此把"接收中"翻成"已结束"；LLM 失败重试时结束信号后可能继续来增量，
 * 此时段重新打开（接收中），直到下一次结束信号。
 */

import { computed, reactive, ref } from 'vue';
import { useWebSocketStore } from '@/stores';
import {
  buildThinkingRow,
  type ShowEntry,
  type ThinkingSegmentInput,
  type ThinkingStep,
} from '@/utils/liveFeed';
import type { ThinkingDelta, ThinkingStreamEnd, WebSocketMessage } from '@/types';
import { STREAM } from '@/types/events';

const THINKING_ROUNDS_MAX = 20;
/** 单轮步骤上限：ReAct 步数无理论上限，长任务期间会无限累积推高渲染面；
 *  超限淘汰最旧段（上限保尾，与轮数上限同语义） */
const THINKING_STEPS_PER_ROUND_MAX = 100;

/** 静默兜底窗口：正常结束有显式信号（thinking.end），此窗只在 WS 断流丢帧时
 *  兜底——超过该时长没有新增量的未结束段视为已结束，避免时长一直跳动 */
const QUIET_WINDOW_MS = 120_000;
/** ticker 周期：更新共享时钟 ref + 扫描静默过期段 */
const TICKER_INTERVAL_MS = 1_000;

/** 每决策轮的思考聚合：planner 与 minecraft 共用按步分段（与工具卡时间交织），
 *  段携带自身 phase——两边步骤号各自从头计数，只按步号查找会互相踩段；
 *  replier 独立一段 */
interface ThinkingStepSeg extends ThinkingStep {
  /** 段归属：planner（主播 ReAct）/ minecraft（游戏 Agent ReAct） */
  phase: string;
  /** 最近一次增量到达时刻（Unix 毫秒；静默兜底的计时起点） */
  lastDeltaMs: number;
  /** 是否已收到结束信号；结束后再收到增量会重新打开（LLM 失败重试的连续追加） */
  ended: boolean;
}

interface ThinkingRound {
  steps: ThinkingStepSeg[];
  replierText: string;
  /** replier 段首增量到达时刻（Unix 毫秒；0 = 尚未开始） */
  replierTsMs: number;
  /** replier 段最近一次增量到达时刻（0 = 尚未开始） */
  replierLastDeltaMs: number;
  /** replier 段是否已收到结束信号（重开语义与分段段相同） */
  replierEnded: boolean;
}

// ==== 模块级单例状态（跨页面共享，生命周期与应用一致）====
const thinkingRounds = reactive(new Map<string, ThinkingRound>());

/** 思考行隐藏游标（过滤上限时间戳）：清空时间线时记下当前思考行最大时刻，此前的思考行一并隐藏
 *  （思考行不进 hiddenIds 体系——它不是事件，没有事件 id） */
const thinkingHiddenBeforeMs = ref(0);

/** 共享时钟（Unix 毫秒）：接收中思考行的已用时长由卡片现算，数值不进时间线合成，
 *  整条时间线不因时钟跳动重算 */
const nowMs = ref(Date.now());

/** 思考流增量合批：WS 每消息触发一次落状态会带起整条时间线重渲染，复杂任务期间
 *  思考增量高频涌入时把页面拖死——先缓冲，按固定间隔一次性落进 reactive 状态，
 *  渲染频率与消息频率解耦；缓冲条目携带信封时间戳（段首定位用）。
 *  结束帧走同一缓冲排队：保证同段先落全文本再翻已结束 */
const THINKING_FLUSH_INTERVAL_MS = 150;
type PendingThinkingItem =
  | { kind: 'delta'; delta: ThinkingDelta; tsMs: number }
  | { kind: 'end'; end: ThinkingStreamEnd };
const pendingItems: PendingThinkingItem[] = [];
let thinkingFlushTimer: ReturnType<typeof setTimeout> | null = null;
let wsAttached = false;

/** ticker：仅存在未结束段时运行（不空转）——每秒更新共享时钟 ref，
 *  并把静默超过兜底窗口的未结束段翻已结束 */
let tickerTimer: ReturnType<typeof setInterval> | null = null;

function hasOpenSegments(): boolean {
  for (const round of thinkingRounds.values()) {
    if (round.replierText && !round.replierEnded) return true;
    for (const step of round.steps) {
      if (!step.ended) return true;
    }
  }
  return false;
}

function stopTickerIfIdle(): void {
  if (tickerTimer !== null && !hasOpenSegments()) {
    clearInterval(tickerTimer);
    tickerTimer = null;
  }
}

function tickerTick(): void {
  nowMs.value = Date.now();
  for (const round of thinkingRounds.values()) {
    if (
      !round.replierEnded &&
      round.replierLastDeltaMs > 0 &&
      nowMs.value - round.replierLastDeltaMs > QUIET_WINDOW_MS
    ) {
      round.replierEnded = true;
    }
    for (const step of round.steps) {
      if (!step.ended && nowMs.value - step.lastDeltaMs > QUIET_WINDOW_MS) {
        step.ended = true;
      }
    }
  }
  stopTickerIfIdle();
}

function ensureTicker(): void {
  // 先刷新时钟：ticker 重挂瞬间（如页面打开后首个思考段）上一拍时钟还是旧值，
  // 不刷新的话第一秒的已用时长会从模块加载时刻起算
  nowMs.value = Date.now();
  if (tickerTimer !== null) return;
  tickerTimer = setInterval(tickerTick, TICKER_INTERVAL_MS);
}

function handleThinkingMessage(message: WebSocketMessage): void {
  if (message.kind !== 'stream') return;
  if (message.type === STREAM.thinkingDelta) {
    const deltas = (message.data.deltas ?? []) as ThinkingDelta[];
    for (const delta of deltas)
      pendingItems.push({ kind: 'delta', delta, tsMs: message.timestamp_ms });
  } else if (message.type === STREAM.thinkingEnd) {
    pendingItems.push({ kind: 'end', end: message.data as unknown as ThinkingStreamEnd });
  } else {
    return;
  }
  if (thinkingFlushTimer) return;
  thinkingFlushTimer = setTimeout(() => {
    thinkingFlushTimer = null;
    applyThinkingItems(pendingItems.splice(0, pendingItems.length));
  }, THINKING_FLUSH_INTERVAL_MS);
}

/** 标记段已结束：找到段翻 ended，找不到忽略（段被上限淘汰的极端情况） */
function markSegmentEnded(end: ThinkingStreamEnd): void {
  const round = thinkingRounds.get(end.round_id);
  if (!round) return;
  if (end.phase === 'replier') {
    if (round.replierText) round.replierEnded = true;
    return;
  }
  const seg = round.steps.find(s => s.phase === end.phase && s.step === end.step);
  if (seg) seg.ended = true;
}

function applyThinkingItems(batch: PendingThinkingItem[]): void {
  let sawDelta = false;
  for (const item of batch) {
    if (item.kind === 'end') {
      markSegmentEnded(item.end);
      continue;
    }
    sawDelta = true;
    const { delta, tsMs } = item;
    let round = thinkingRounds.get(delta.round_id);
    if (!round) {
      round = reactive({
        steps: [],
        replierText: '',
        replierTsMs: 0,
        replierLastDeltaMs: 0,
        replierEnded: false,
      });
      thinkingRounds.set(delta.round_id, round);
      // 上限保尾：只保留最近 N 轮供时间线回看，更早的文本随轮淘汰
      while (thinkingRounds.size > THINKING_ROUNDS_MAX) {
        const oldest = thinkingRounds.keys().next().value;
        if (oldest === undefined) break;
        thinkingRounds.delete(oldest);
      }
    }
    if (delta.phase === 'replier') {
      if (!round.replierTsMs) round.replierTsMs = tsMs;
      // 结束后再收到增量 = LLM 失败重试的连续追加：重新打开接收中状态
      round.replierEnded = false;
      round.replierLastDeltaMs = tsMs;
      round.replierText += delta.text_delta;
    } else {
      // planner 与 minecraft 各按 (phase, step) 分段累积：步骤号两边独立计数，
      // 段归属（含时间线分组与行标签）随 phase 一路传递
      let seg = round.steps.find(s => s.phase === delta.phase && s.step === delta.step);
      if (!seg) {
        seg = reactive({
          phase: delta.phase,
          step: delta.step,
          text: '',
          tsMs,
          lastDeltaMs: tsMs,
          ended: false,
        });
        round.steps.push(seg);
        while (round.steps.length > THINKING_STEPS_PER_ROUND_MAX) {
          round.steps.shift();
        }
      }
      // 结束后再收到增量 = LLM 失败重试的连续追加：重新打开接收中状态
      seg.ended = false;
      seg.lastDeltaMs = tsMs;
      seg.text += delta.text_delta;
    }
  }
  if (sawDelta) ensureTicker();
  stopTickerIfIdle();
}

/** 当前全部思考行（buildThinkingRow 内 id 稳定，流式增量原地刷新；升序交给归并函数）。
 *  仅实时模式使用——思考流不落库，回看场次的 REST 时间线没有思考数据 */
const liveThinkingRows = computed<ShowEntry[]>(() => {
  const hiddenCursorMs = thinkingHiddenBeforeMs.value;
  const segments: ThinkingSegmentInput[] = [];
  for (const [roundId, round] of thinkingRounds) {
    for (const step of round.steps) {
      if (!step.text || step.tsMs <= hiddenCursorMs) continue;
      segments.push({
        roundId,
        phase: step.phase,
        step: step.step,
        tsMs: step.tsMs,
        text: step.text,
        ended: step.ended,
      });
    }
    if (round.replierText && round.replierTsMs > hiddenCursorMs) {
      segments.push({
        roundId,
        phase: 'replier',
        step: 1,
        tsMs: round.replierTsMs,
        text: round.replierText,
        ended: round.replierEnded,
      });
    }
  }
  return segments.map(buildThinkingRow);
});

export function useThinkingStream() {
  if (!wsAttached) {
    const wsStore = useWebSocketStore();
    wsStore.subscribe(handleThinkingMessage);
    wsAttached = true;
  }

  return { liveThinkingRows, thinkingHiddenBeforeMs, nowMs };
}
