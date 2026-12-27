/**
 * 滚动容器贴底跟随的核心基元（全站共享的单一事实源）
 *
 * 三件套：
 * - 贴底判定 isNearBottom：距底不超过阈值视为"在底部"；
 * - 新内容计数：utils/liveFeed 的 countAddedEntries，调用方据此算出一批
 *   新增条数后交给通道记账；
 * - 跟随通道 createScrollFollowChannel：每个滚动容器一个，记录"是否贴底
 *   跟随"与"没跟随时落下的条数"，滚动判定、停止/恢复、未读累加与清零都走它。
 *
 * useScrollFollow / useAutoScrollFollow / useTimelineScroll / useLaneScroll
 * 都基于这些基元组装；闸门策略（暂停/历史浏览/滚轮宽限/RAF 节流）是页面
 * 域知识，留在各自的组合式里。
 */

import { nextTick, ref, watch, type Ref } from 'vue';

/** 距底多少像素内视为"在底部"（全站统一默认阈值） */
export const SCROLL_BOTTOM_THRESHOLD_PX = 32;

/** 距底多少像素内视为贴底；口径特殊的容器传自有阈值（如双轨列的 120） */
export function isNearBottom(
  el: HTMLElement,
  thresholdPx: number = SCROLL_BOTTOM_THRESHOLD_PX,
): boolean {
  return el.scrollHeight - el.scrollTop - el.clientHeight <= thresholdPx;
}

/** 跟随通道的构造参数 */
export interface ScrollFollowChannelOptions {
  /** 距底多少像素内视为贴底；缺省用全站统一阈值 */
  thresholdPx?: number;
}

/** 单个滚动容器的跟随状态：是否贴底跟随 + 没跟随时落下的条数 */
export interface ScrollFollowChannel {
  /**
   * 是否处于贴底跟随。既是滚动事件的判定结果，也是跟随开关：
   * stop 显式关断后，几何上回到底部之前不会再跟随。
   */
  atBottom: Ref<boolean>;
  /** 没在跟随时落下的新内容条数；回到贴底或恢复跟随时清零 */
  pending: Ref<number>;
  /** 滚动事件后调用：按容器几何更新贴底判定，回到贴底即清空未读 */
  noteScroll: (el: HTMLElement) => void;
  /** 用户明确停止跟随（如页面提供"去看某一条"的动作） */
  stop: () => void;
  /** 恢复贴底跟随并清空未读（"回到最新"类动作） */
  resume: () => void;
  /** 一批没被跟随着的新条目计入未读（是否跟随由调用方先行决定） */
  addPending: (added: number) => void;
  /** 只清未读，不动跟随开关（时间线被清空等动作后没有"新内容"可回） */
  clearPending: () => void;
}

/** 建一个跟随通道；同一滚动容器的滚动判定与未读记账都走同一个通道 */
export function createScrollFollowChannel(
  options?: ScrollFollowChannelOptions,
): ScrollFollowChannel {
  const thresholdPx = options?.thresholdPx ?? SCROLL_BOTTOM_THRESHOLD_PX;
  const atBottom = ref(true);
  const pending = ref(0);

  return {
    atBottom,
    pending,
    noteScroll(el: HTMLElement): void {
      atBottom.value = isNearBottom(el, thresholdPx);
      // 回到底部即表示落下的内容已经看完
      if (atBottom.value) pending.value = 0;
    },
    stop(): void {
      atBottom.value = false;
    },
    resume(): void {
      atBottom.value = true;
      pending.value = 0;
    },
    addPending(added: number): void {
      pending.value += added;
    },
    clearPending(): void {
      pending.value = 0;
    },
  };
}

/**
 * 简单页面的贴底跟随：新条目到达时仅当用户贴底才自动跟随，向上滚动过则
 * 不强制（Agents/Collectors 一类"有新内容就往下走"的只读流）。
 */
export function useScrollFollow(source?: Ref<unknown>) {
  const scrollRef = ref<HTMLElement | null>(null);
  const channel = createScrollFollowChannel();

  /** 模板 @scroll.passive 绑定；维护 atBottom 状态 */
  function onScroll(): void {
    const el = scrollRef.value;
    if (el) channel.noteScroll(el);
  }

  function scrollToBottom(): void {
    const el = scrollRef.value;
    if (el) el.scrollTop = el.scrollHeight;
  }

  if (source) {
    watch(source, async () => {
      await nextTick();
      const el = scrollRef.value;
      if (!el) return;
      // 用户滚到底 → 跟到底；用户向上滚动则不强制。
      if (isNearBottom(el)) {
        el.scrollTop = el.scrollHeight;
      }
    });
  }

  return { scrollRef, atBottom: channel.atBottom, onScroll, scrollToBottom };
}
