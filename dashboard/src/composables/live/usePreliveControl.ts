/**
 * 候场倒计时与直播中临时维护的控制组合式（直播控制台）。
 *
 * 轮询 `GET /live-sessions/prelive` 获取当前阶段，本地插值倒数；提供加时、
 * 改剩余时长、立即开播、取消候场与维护切换动作。轮询按 keep-alive 激活态
 * 启停（onActivated 立即拉一次、onDeactivated 停止，onScopeDispose 兜底），
 * 非激活页面不产生请求。
 */

import { computed, onActivated, onDeactivated, onScopeDispose, ref, type Ref } from 'vue';

import { liveSessionsApi } from '@/api';
import type { PreliveGoLiveResponse, PreliveState } from '@/types';

const POLL_MS = 2_000;
const TICK_MS = 250;

export function usePreliveControl(): {
  state: Ref<PreliveState | null>;
  active: Ref<boolean>;
  maintenance: Ref<boolean>;
  visible: Ref<boolean>;
  remainingMs: Ref<number>;
  display: Ref<string>;
  title: Ref<string>;
  lastError: Ref<string>;
  refresh: () => Promise<void>;
  extendMinutes: (minutes: number) => Promise<boolean>;
  setRemainingSeconds: (seconds: number) => Promise<boolean>;
  goLiveNow: () => Promise<PreliveGoLiveResponse | null>;
  cancelPrelive: () => Promise<boolean>;
  enterMaintenance: () => Promise<boolean>;
  exitMaintenance: () => Promise<boolean>;
} {
  const state = ref<PreliveState | null>(null);
  const lastError = ref('');
  const nowTick = ref(Date.now());
  /** 把服务器给的剩余时长换算成本地截止时刻，避免客户端时钟偏差 */
  const deadlineLocalMs = ref(0);

  function applyState(next: PreliveState | null): void {
    state.value = next;
    const remaining = Number(next?.remaining_ms ?? 0);
    deadlineLocalMs.value = remaining > 0 ? Date.now() + remaining : 0;
  }

  async function refresh(): Promise<void> {
    try {
      const { data } = await liveSessionsApi.prelive();
      applyState(data);
      lastError.value = '';
    } catch {
      /* 状态不可用时保留上一次快照，不打断控制台 */
    }
  }

  const active = computed(() => state.value?.active === true);
  const maintenance = computed(() => state.value?.maintenance === true);
  const visible = computed(() => active.value || maintenance.value);
  const title = computed(() => state.value?.title ?? '');

  const remainingMs = computed(() =>
    active.value && !maintenance.value && deadlineLocalMs.value > 0
      ? Math.max(0, deadlineLocalMs.value - nowTick.value)
      : 0,
  );

  const display = computed(() => {
    const total = Math.ceil(remainingMs.value / 1000);
    const minutes = Math.floor(total / 60);
    const seconds = total % 60;
    return `${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`;
  });

  async function runAction(action: () => Promise<{ data: PreliveState }>): Promise<boolean> {
    try {
      const { data } = await action();
      applyState(data);
      lastError.value = '';
      return true;
    } catch (error) {
      lastError.value = '操作未成功（详见错误提示）';
      console.error('候场/维护操作失败', error);
      return false;
    }
  }

  async function extendMinutes(minutes: number): Promise<boolean> {
    return runAction(() => liveSessionsApi.extendPrelive(Math.round(minutes * 60_000)));
  }

  async function setRemainingSeconds(seconds: number): Promise<boolean> {
    return runAction(() =>
      liveSessionsApi.setPreliveRemaining(Math.max(0, Math.round(seconds * 1000))),
    );
  }

  async function goLiveNow(): Promise<PreliveGoLiveResponse | null> {
    try {
      const { data } = await liveSessionsApi.goLiveNow();
      await refresh();
      return data;
    } catch (error) {
      lastError.value = '立即开播失败';
      console.error('立即开播失败', error);
      return null;
    }
  }

  async function cancelPrelive(): Promise<boolean> {
    return runAction(() => liveSessionsApi.cancelPrelive());
  }

  async function enterMaintenance(): Promise<boolean> {
    try {
      await liveSessionsApi.setMaintenance(true);
      await refresh();
      return true;
    } catch (error) {
      lastError.value = '进入维护失败';
      console.error('进入维护失败', error);
      return false;
    }
  }

  async function exitMaintenance(): Promise<boolean> {
    try {
      await liveSessionsApi.setMaintenance(false);
      await refresh();
      return true;
    } catch (error) {
      lastError.value = '结束维护失败';
      console.error('结束维护失败', error);
      return false;
    }
  }

  let pollTimer: ReturnType<typeof setInterval> | null = null;
  let tickTimer: ReturnType<typeof setInterval> | null = null;

  function start(): void {
    if (pollTimer) return;
    void refresh();
    pollTimer = setInterval(() => void refresh(), POLL_MS);
    tickTimer = setInterval(() => {
      nowTick.value = Date.now();
    }, TICK_MS);
  }

  function stop(): void {
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
    if (tickTimer) {
      clearInterval(tickTimer);
      tickTimer = null;
    }
  }

  onActivated(start);
  onDeactivated(stop);
  onScopeDispose(stop);

  return {
    state,
    active,
    maintenance,
    visible,
    remainingMs,
    display,
    title,
    lastError,
    refresh,
    extendMinutes,
    setRemainingSeconds,
    goLiveNow,
    cancelPrelive,
    enterMaintenance,
    exitMaintenance,
  };
}
