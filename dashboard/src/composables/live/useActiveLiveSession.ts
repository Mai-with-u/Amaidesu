/**
 * 进行中场次的全局信号：给不在直播控制台的消费方（Agent 页干预输入条、
 * 全局命令面板）判断"现在是否直播中"。数据源与控制台侧边栏、计分板同一
 * 接口（GET /live-sessions?state=active），场次生命周期归后端
 * LiveSessionManager；刷新由两条路驱动——场次生命周期事件到达即拉一次
 * （开播/下播秒级生效），周期轮询兜底（页面加载首拉与断线补捞）。
 *
 * 直播控制台不用本组合式：该页的 useLiveSessions 已持有同一份状态，
 * 直接传入，避免同一页两处拉取。
 */
import { computed, ref, watch, type ComputedRef, type Ref } from 'vue';
import { storeToRefs } from 'pinia';
import { liveSessionsApi } from '@/api';
import { useKeepAlivePolling } from '@/composables/useKeepAlivePolling';
import { useEventsStore } from '@/stores';
import { EVENT } from '@/types/events';
import type { LiveSessionItem } from '@/types';

/** 轮询间隔：事件驱动为主，轮询只兜底（断线期间漏掉的生命周期事件靠它补上） */
const POLL_MS = 30_000;

export function useActiveLiveSession(): {
  /** 进行中的场次条目；没有则为 null */
  activeSession: Ref<LiveSessionItem | null>;
  /** 是否存在进行中场次（直播中标志） */
  hasActiveSession: ComputedRef<boolean>;
  /** 立即拉一次进行中场次 */
  refresh: () => Promise<void>;
} {
  const activeSession = ref<LiveSessionItem | null>(null);

  async function refresh(): Promise<void> {
    try {
      const response = await liveSessionsApi.list({ state: 'active', limit: 1 });
      activeSession.value = response.data.items.find(item => item.is_active) ?? null;
    } catch {
      /* 场次面不可用时保持上次值，不打断消费方的门控判断 */
    }
  }

  // 场次生命周期事件到达即刷新（与 useLiveSessions 侧边栏同一事件集）
  const { events } = storeToRefs(useEventsStore());
  watch(events, list => {
    for (let i = list.length - 1; i >= Math.max(0, list.length - 5); i -= 1) {
      const type = list[i].type;
      if (
        type === EVENT.liveStarted ||
        type === EVENT.liveEnded ||
        type === EVENT.liveWrapupStarted ||
        type === EVENT.liveWrapupCancelled ||
        type === EVENT.livePreliveChanged ||
        type === EVENT.liveMaintenanceStarted ||
        type === EVENT.liveMaintenanceEnded
      ) {
        void refresh();
        break;
      }
    }
  });

  // 消费方既有 keep-alive 页面（Agent 页）也有 keep-alive 之外的常挂组件
  // （命令面板）：setup 即启动，激活时补拉一次保证切回页面数据新鲜，
  // 卸载兜底清理
  useKeepAlivePolling(refresh, POLL_MS, {
    startOnSetup: true,
    fireOnActivate: true,
    stopOnDispose: true,
  });

  const hasActiveSession = computed(() => activeSession.value !== null);

  return { activeSession, hasActiveSession, refresh };
}
