// @vitest-environment happy-dom
// usePreliveControl.ts 候场与维护控制组合式测试：
// 加时毫秒换算（防 60x 单位回归）、维护态保留冻结剩余秒、6 项自检红绿灯（含 OBS 缺失场景）、
// keep-alive 失活停止轮询、以及 LiveObserver 按钮传参单位合约校验。

import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { defineComponent, h, KeepAlive, nextTick } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import { mount } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { liveSessionsApi, studioApi, systemApi } from '@/api';
import { maigoSyncApi } from '@/api/maigoSync';
import { usePreliveControl } from '@/views/live-console/usePreliveControl';
import { useComponentsStore } from '@/stores';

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
    prelive: vi.fn(),
    extendPrelive: vi.fn(),
    setPreliveRemaining: vi.fn(),
    goLiveNow: vi.fn(),
    cancelPrelive: vi.fn(),
    setMaintenance: vi.fn(),
  },
  studioApi: { getObsScenes: vi.fn() },
  systemApi: { fetchSystemHealth: vi.fn() },
}));

vi.mock('@/api/maigoSync', () => ({
  maigoSyncApi: { getStatus: vi.fn() },
}));

const preliveMock = vi.mocked(liveSessionsApi.prelive);
const extendMock = vi.mocked(liveSessionsApi.extendPrelive);
const obsMock = vi.mocked(studioApi.getObsScenes);
const healthMock = vi.mocked(systemApi.fetchSystemHealth);
const maigoStatusMock = vi.mocked(maigoSyncApi.getStatus);

function basePrelive(overrides: Record<string, unknown> = {}) {
  return {
    active: true,
    kind: 'live' as const,
    title: '周五杂谈',
    stream_url: 'https://live.bilibili.com/1',
    ends_at_ms: 0,
    remaining_ms: 180_000,
    duration_ms: 300_000,
    maintenance: false,
    maintenance_live_pk: null,
    ...overrides,
  };
}

async function flushMicrotasks(): Promise<void> {
  await Promise.resolve();
  await Promise.resolve();
  await nextTick();
}

describe('usePreliveControl', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    setActivePinia(createPinia());
    vi.clearAllMocks();

    const componentsStore = useComponentsStore();
    vi.spyOn(componentsStore, 'fetchComponents').mockResolvedValue(undefined as never);
    componentsStore.components = {
      collectors: [
        {
          name: 'bili_danmaku',
          group: 'collectors',
          type: 'collector',
          is_enabled: true,
          is_started: true,
        },
      ],
      agents: [
        {
          name: 'streamer',
          group: 'agents',
          type: 'agent',
          is_enabled: true,
          is_started: true,
        },
      ],
    } as never;

    obsMock.mockResolvedValue({
      data: {
        assembled: true,
        connected: true,
        current_scene: '候场场景',
        scenes: ['候场场景', '正式场景'],
        countdown_scene: '候场场景',
        live_scene: '正式场景',
        maintenance_scene: '维护场景_不存在',
        detail: '',
      },
    } as never);

    healthMock.mockResolvedValue({
      data: {
        status: 'ok',
        timestamp_ms: 0,
        checked_at_ms: 0,
        domains: {
          avatar: [
            {
              name: 'vts',
              state: 'ok',
              detail: '已连接',
              last_error: '',
              supports_reconnect: true,
            },
          ],
          tts: [
            {
              name: 'qwen',
              state: 'ok',
              detail: '已连接',
              last_error: '',
              supports_reconnect: false,
            },
          ],
          llm: [
            {
              name: 'replier',
              state: 'ok',
              detail: '主 model',
              last_error: '',
              supports_reconnect: false,
            },
          ],
        },
      },
    } as never);

    maigoStatusMock.mockResolvedValue({
      data: {
        assembled: true,
        live: true,
        checkout_id: 'chk-pre-1',
        topic_cards: { total: 4, used: 0 },
        last_error: '',
      },
    } as never);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  function mountInKeepAlive() {
    let apiRef!: ReturnType<typeof usePreliveControl>;
    const Child = defineComponent({
      setup() {
        apiRef = usePreliveControl();
        return () => h('div');
      },
    });
    const show = { value: true };
    const Host = defineComponent({
      setup() {
        return () => h(KeepAlive, null, show.value ? [h(Child)] : []);
      },
    });
    const wrapper = mount(Host);
    return {
      api: apiRef,
      deactivate: async () => {
        show.value = false;
        wrapper.vm.$forceUpdate();
        await flushMicrotasks();
      },
      unmount: () => wrapper.unmount(),
    };
  }

  it('extendMinutes 按分钟换算毫秒，维护暂停态保留冻结剩余时长并正确产出 6 项自检（缺场景亮红灯）', async () => {
    preliveMock.mockResolvedValue({
      data: basePrelive({ maintenance: true, remaining_ms: 145_000 }),
    } as never);
    extendMock.mockResolvedValue({ data: basePrelive({ remaining_ms: 205_000 }) } as never);

    const { api, deactivate, unmount } = mountInKeepAlive();
    await flushMicrotasks();

    // 维护暂停态：remainingMs 返回冻结的 145_000（而非 0），供「修改时间」弹窗回显
    expect(api.active.value).toBe(true);
    expect(api.maintenance.value).toBe(true);
    expect(api.remainingMs.value).toBe(145_000);

    // 6 项自检：OBS 缺失「维护场景_不存在」必须亮红灯，其余就绪为 ok
    const byKey = Object.fromEntries(api.checks.value.map(c => [c.key, c]));
    expect(byKey.components.level).toBe('ok');
    expect(byKey.obs.level).toBe('error');
    expect(byKey.obs.summary).toContain('维护场景_不存在');
    expect(byKey.avatar.level).toBe('ok');
    expect(byKey.tts.level).toBe('ok');
    expect(byKey.llm.level).toBe('ok');
    expect(byKey.maigo.level).toBe('ok');

    // +1 分钟必须只传 60_000 ms
    expect(await api.extendMinutes(1)).toBe(true);
    expect(extendMock).toHaveBeenCalledWith(60_000);

    // keep-alive 失活后不再发轮询请求
    const callsBefore = preliveMock.mock.calls.length;
    await deactivate();
    vi.advanceTimersByTime(6_000);
    await flushMicrotasks();
    expect(preliveMock.mock.calls.length).toBe(callsBefore);

    unmount();
  });

  it('激活即拉一次候场状态，之后按 2s 周期；失活后自检轮询不再发出', async () => {
    preliveMock.mockResolvedValue({ data: basePrelive() } as never);

    const { deactivate, unmount } = mountInKeepAlive();
    // keep-alive 首次挂载即激活：状态轮询立即执行一次（不依赖定时器推进）
    await flushMicrotasks();
    expect(preliveMock).toHaveBeenCalledTimes(1);

    // 一个轮询周期后再拉一次
    vi.advanceTimersByTime(2_000);
    await flushMicrotasks();
    expect(preliveMock).toHaveBeenCalledTimes(2);

    // 失活后状态轮询停止
    const callsBefore = preliveMock.mock.calls.length;
    await deactivate();
    vi.advanceTimersByTime(6_000);
    await flushMicrotasks();
    expect(preliveMock.mock.calls.length).toBe(callsBefore);

    unmount();
  });

  it('候场加时按钮按分钟传参（1 / 3），不按秒误传 60 / 180', () => {
    // 候场维护条已外移为 components/live/PreliveBar.vue，按钮的传参随组件走
    const here = dirname(fileURLToPath(import.meta.url));
    const vueText = readFileSync(resolve(here, '../../components/live/PreliveBar.vue'), 'utf-8');
    expect(vueText).toContain('onExtendPrelive(1)');
    expect(vueText).toContain('onExtendPrelive(3)');
    expect(vueText).not.toContain('onExtendPrelive(60)');
    expect(vueText).not.toContain('onExtendPrelive(180)');
  });
});
