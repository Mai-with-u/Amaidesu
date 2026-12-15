/**
 * 候场倒计时与直播中临时维护的控制组合式（直播控制台）。
 *
 * 轮询 `GET /live-sessions/prelive` 获取当前阶段，本地插值倒数；收到 WebSocket
 * `live.prelive.changed` / `live.maintenance.*` 事件时即时刷新，并仅在候场激活态
 * 聚合 6 项开播前连接自检红绿灯（组件、OBS 及三场景存在性、皮套、TTS、LLM、MaiGO）。
 * 轮询与事件监听均按 keep-alive 激活态启停（onActivated / onDeactivated + onScopeDispose 兜底），
 * 非激活页面不产生请求。
 */

import { computed, onActivated, onDeactivated, onScopeDispose, ref, watch, type Ref } from 'vue';
import { storeToRefs } from 'pinia';

import { liveSessionsApi, studioApi, systemApi } from '@/api';
import { maigoSyncApi } from '@/api/maigoSync';
import { useComponentsStore, useEventsStore } from '@/stores';
import type { ObsSceneState, PreliveGoLiveResponse, PreliveState, SystemHealthItem } from '@/types';
import { EVENT } from '@/types/events';
import { getApiErrorMessage } from '@/utils/apiError';

const POLL_MS = 2_000;
const TICK_MS = 250;
const CHECKLIST_POLL_MS = 5_000;

export type PreliveCheckLevel = 'ok' | 'warn' | 'error' | 'idle';

export interface PreliveCheckItem {
  key: 'components' | 'obs' | 'avatar' | 'tts' | 'llm' | 'maigo';
  label: string;
  level: PreliveCheckLevel;
  summary: string;
  detail: string;
}

function worstHealthLevel(
  items: SystemHealthItem[],
  emptySummary: string,
): {
  level: PreliveCheckLevel;
  summary: string;
  detail: string;
} {
  if (items.length === 0) {
    return { level: 'idle', summary: emptySummary, detail: emptySummary };
  }
  const active = items.filter(i => i.state !== 'disabled');
  if (active.length === 0) {
    return { level: 'idle', summary: '未启用', detail: items[0].detail || '配置未启用' };
  }
  const offline = active.filter(i => i.state === 'offline');
  if (offline.length > 0) {
    const first = offline[0];
    return {
      level: 'error',
      summary: `${first.name} 未连接`,
      detail: first.last_error || first.detail || '连接断开',
    };
  }
  const degraded = active.filter(i => i.state === 'degraded' || i.state === 'unknown');
  if (degraded.length > 0) {
    const first = degraded[0];
    return {
      level: 'warn',
      summary: `${first.name} ${first.detail || '降级'}`,
      detail: first.last_error || first.detail || '状态降级',
    };
  }
  return {
    level: 'ok',
    summary: active.length === 1 ? active[0].detail || '已连接' : `${active.length} 项就绪`,
    detail: active.map(i => `${i.name}: ${i.detail}`).join('；'),
  };
}

export function usePreliveControl(): {
  state: Ref<PreliveState | null>;
  active: Ref<boolean>;
  maintenance: Ref<boolean>;
  visible: Ref<boolean>;
  remainingMs: Ref<number>;
  display: Ref<string>;
  title: Ref<string>;
  lastError: Ref<string>;
  checks: Ref<PreliveCheckItem[]>;
  checksLoading: Ref<boolean>;
  refresh: () => Promise<void>;
  refreshChecklist: () => Promise<void>;
  extendMinutes: (minutes: number) => Promise<boolean>;
  setRemainingSeconds: (seconds: number) => Promise<boolean>;
  goLiveNow: () => Promise<PreliveGoLiveResponse | null>;
  cancelPrelive: () => Promise<boolean>;
  enterMaintenance: () => Promise<boolean>;
  exitMaintenance: () => Promise<boolean>;
} {
  const { events } = storeToRefs(useEventsStore());
  const componentsStore = useComponentsStore();

  const state = ref<PreliveState | null>(null);
  const lastError = ref('');
  const nowTick = ref(Date.now());
  /** 把服务器给的剩余时长换算成本地截止时刻，避免客户端时钟偏差 */
  const deadlineLocalMs = ref(0);
  const checks = ref<PreliveCheckItem[]>([]);
  const checksLoading = ref(false);

  function applyState(next: PreliveState | null): void {
    const wasActive = state.value?.active === true;
    state.value = next;
    const remaining = Number(next?.remaining_ms ?? 0);
    deadlineLocalMs.value = remaining > 0 ? Date.now() + remaining : 0;
    if (next?.active && !wasActive) {
      void refreshChecklist();
    } else if (!next?.active && wasActive) {
      checks.value = [];
    }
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

  // 维护暂停态返回服务端冻结的剩余毫秒，供「修改时间」弹框回显当前冻结秒数；
  // 倒计时运行中按本地截止时刻平滑递减
  const remainingMs = computed(() => {
    if (!active.value) return 0;
    if (maintenance.value) return Math.max(0, Number(state.value?.remaining_ms ?? 0));
    return deadlineLocalMs.value > 0 ? Math.max(0, deadlineLocalMs.value - nowTick.value) : 0;
  });

  const display = computed(() => {
    const total = Math.ceil(remainingMs.value / 1000);
    const minutes = Math.floor(total / 60);
    const seconds = total % 60;
    return `${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`;
  });

  function evaluateObsCheck(obs: ObsSceneState | null): PreliveCheckItem {
    if (!obs) {
      return { key: 'obs', label: 'OBS', level: 'warn', summary: '状态不可读', detail: '查询失败' };
    }
    if (!obs.assembled) {
      return {
        key: 'obs',
        label: 'OBS',
        level: 'idle',
        summary: '未启用',
        detail: obs.detail || '未启用 OBS 演播控制',
      };
    }
    if (!obs.connected) {
      return {
        key: 'obs',
        label: 'OBS',
        level: 'error',
        summary: '未连接',
        detail: obs.detail || 'OBS WebSocket 未连接',
      };
    }
    const roles: Array<[string, string]> = [
      ['候场', obs.countdown_scene],
      ['正式', obs.live_scene],
      ['维护', obs.maintenance_scene],
    ];
    const configured = roles.filter(([, name]) => name.trim().length > 0);
    const missing = configured
      .filter(([, name]) => !obs.scenes.includes(name))
      .map(([role, name]) => `${role}「${name}」`);
    if (missing.length > 0) {
      return {
        key: 'obs',
        label: 'OBS',
        level: 'error',
        summary: `缺场景：${missing.join('、')}`,
        detail: `OBS 中找不到已标注场景：${missing.join('、')}`,
      };
    }
    if (configured.length < 3) {
      const unmapped = roles.filter(([, name]) => !name.trim()).map(([role]) => role);
      return {
        key: 'obs',
        label: 'OBS',
        level: 'warn',
        summary: `已连 · ${unmapped.join('/')}未标注`,
        detail: `OBS 已连接（共 ${obs.scenes.length} 个场景），未标注：${unmapped.join('、')}`,
      };
    }
    return {
      key: 'obs',
      label: 'OBS',
      level: 'ok',
      summary: '已连 · 三场景齐',
      detail: `当前：${obs.current_scene || '未知'}（候场=${obs.countdown_scene} / 正式=${obs.live_scene} / 维护=${obs.maintenance_scene}）`,
    };
  }

  async function refreshChecklist(): Promise<void> {
    if (!active.value) return;
    checksLoading.value = true;
    try {
      const [, healthRes, obsRes, maigoRes] = await Promise.all([
        componentsStore.fetchComponents(true).catch(() => null),
        systemApi.fetchSystemHealth().catch(() => null),
        studioApi.getObsScenes().catch(() => null),
        maigoSyncApi.getStatus().catch(() => null),
      ]);

      const enabledCollectors = (componentsStore.components?.collectors ?? []).filter(
        c => c.is_enabled,
      );
      const enabledAgents = (componentsStore.components?.agents ?? []).filter(a => a.is_enabled);
      const enabledAll = [...enabledCollectors, ...enabledAgents];
      const notStarted = enabledAll.filter(c => !c.is_started);
      const compItem: PreliveCheckItem =
        enabledAll.length === 0
          ? {
              key: 'components',
              label: '组件',
              level: 'warn',
              summary: '无启用组件',
              detail: '未启用采集器或 Agent',
            }
          : notStarted.length > 0
            ? {
                key: 'components',
                label: '组件',
                level: 'error',
                summary: `${notStarted.length} 项未运行`,
                detail: `未运行：${notStarted.map(c => c.name).join('、')}`,
              }
            : {
                key: 'components',
                label: '组件',
                level: 'ok',
                summary: `${enabledAll.length} 项运行中`,
                detail: enabledAll.map(c => c.name).join('、'),
              };

      const obsItem = evaluateObsCheck(obsRes?.data ?? null);
      const domains = healthRes?.data.domains ?? {};
      const avatarHealth = worstHealthLevel(domains.avatar ?? [], '未配置');
      const ttsHealth = worstHealthLevel(domains.tts ?? [], '未配置');
      const llmHealth = worstHealthLevel(domains.llm ?? [], '未配置');

      const maigo = maigoRes?.data ?? null;
      let maigoItem: PreliveCheckItem;
      if (!maigo) {
        maigoItem = {
          key: 'maigo',
          label: 'MaiGO',
          level: 'warn',
          summary: '查询失败',
          detail: '读取同步状态失败',
        };
      } else if (!maigo.assembled) {
        maigoItem = {
          key: 'maigo',
          label: 'MaiGO',
          level: 'idle',
          summary: '未启用',
          detail: '[maigo_sync] 未启用',
        };
      } else if (maigo.last_error) {
        maigoItem = {
          key: 'maigo',
          label: 'MaiGO',
          level: 'error',
          summary: '同步异常',
          detail: maigo.last_error,
        };
      } else if (maigo.live && maigo.checkout_id) {
        maigoItem = {
          key: 'maigo',
          label: 'MaiGO',
          level: 'ok',
          summary: `已预同步（${maigo.topic_cards.total} 话头）`,
          detail: `checkout=${maigo.checkout_id}，话头卡 ${maigo.topic_cards.total} 张`,
        };
      } else {
        maigoItem = {
          key: 'maigo',
          label: 'MaiGO',
          level: 'warn',
          summary: '未预签出',
          detail: '本地单机候场（服务端离线或尚未签出）',
        };
      }

      checks.value = [
        compItem,
        obsItem,
        { key: 'avatar', label: '皮套', ...avatarHealth },
        { key: 'tts', label: 'TTS', ...ttsHealth },
        { key: 'llm', label: 'LLM', ...llmHealth },
        maigoItem,
      ];
    } finally {
      checksLoading.value = false;
    }
  }

  async function runAction(
    action: () => Promise<{ data: PreliveState }>,
    fallbackMessage: string,
  ): Promise<boolean> {
    try {
      const { data } = await action();
      applyState(data);
      lastError.value = '';
      return true;
    } catch (error) {
      lastError.value = getApiErrorMessage(error, fallbackMessage);
      return false;
    }
  }

  async function extendMinutes(minutes: number): Promise<boolean> {
    return runAction(
      () => liveSessionsApi.extendPrelive(Math.round(minutes * 60_000)),
      '候场加时失败',
    );
  }

  async function setRemainingSeconds(seconds: number): Promise<boolean> {
    return runAction(
      () => liveSessionsApi.setPreliveRemaining(Math.max(0, Math.round(seconds * 1000))),
      '修改候场时间失败',
    );
  }

  async function goLiveNow(): Promise<PreliveGoLiveResponse | null> {
    try {
      const { data } = await liveSessionsApi.goLiveNow();
      await refresh();
      return data;
    } catch (error) {
      lastError.value = getApiErrorMessage(error, '立即开播失败');
      return null;
    }
  }

  async function cancelPrelive(): Promise<boolean> {
    return runAction(() => liveSessionsApi.cancelPrelive(), '取消候场失败');
  }

  async function enterMaintenance(): Promise<boolean> {
    try {
      await liveSessionsApi.setMaintenance(true);
      await refresh();
      return true;
    } catch (error) {
      lastError.value = getApiErrorMessage(error, '进入维护失败');
      return false;
    }
  }

  async function exitMaintenance(): Promise<boolean> {
    try {
      await liveSessionsApi.setMaintenance(false);
      await refresh();
      return true;
    } catch (error) {
      lastError.value = getApiErrorMessage(error, '结束维护失败');
      return false;
    }
  }

  let pollTimer: ReturnType<typeof setInterval> | null = null;
  let tickTimer: ReturnType<typeof setInterval> | null = null;
  let checkTimer: ReturnType<typeof setInterval> | null = null;
  let activated = false;

  // WebSocket 实时事件驱动：候场状态变更、维护切入/退出或场次开播/下播时立即刷新
  watch(events, list => {
    if (!activated) return;
    for (let i = list.length - 1; i >= Math.max(0, list.length - 5); i -= 1) {
      const type = list[i].type;
      if (
        type === EVENT.livePreliveChanged ||
        type === EVENT.liveMaintenanceStarted ||
        type === EVENT.liveMaintenanceEnded ||
        type === EVENT.liveStarted ||
        type === EVENT.liveEnded
      ) {
        void refresh();
        break;
      }
    }
  });

  function start(): void {
    activated = true;
    if (pollTimer) return;
    void refresh();
    pollTimer = setInterval(() => void refresh(), POLL_MS);
    tickTimer = setInterval(() => {
      nowTick.value = Date.now();
    }, TICK_MS);
    checkTimer = setInterval(() => {
      if (active.value) void refreshChecklist();
    }, CHECKLIST_POLL_MS);
  }

  function stop(): void {
    activated = false;
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
    if (tickTimer) {
      clearInterval(tickTimer);
      tickTimer = null;
    }
    if (checkTimer) {
      clearInterval(checkTimer);
      checkTimer = null;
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
    checks,
    checksLoading,
    refresh,
    refreshChecklist,
    extendMinutes,
    setRemainingSeconds,
    goLiveNow,
    cancelPrelive,
    enterMaintenance,
    exitMaintenance,
  };
}
