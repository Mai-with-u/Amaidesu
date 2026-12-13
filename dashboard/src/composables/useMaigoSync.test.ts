/* @vitest-environment happy-dom */
// useMaigoSync.ts 同步页数据面的测试
//
// 覆盖：挂载即拉四源并聚合、单源失败写 loadError 其余源照常落位、
// 显式 refresh(false) 置 loading（轮询静默路径不置）、远端失败走 remote.ok=false
// 不进 loadError、KeepAlive 内核心三源 3s 与远端 30s 快慢轮询及 paused 挂起。
// 惯例：vi.mock 掉 @/api/maigoSync 端点；快慢路用例以真实组件挂在 <KeepAlive> 内验证。

import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  defineComponent,
  effectScope,
  h,
  KeepAlive,
  ref,
  type EffectScope,
  type Ref,
} from 'vue';
import { mount as mountComponent, type VueWrapper } from '@vue/test-utils';

import {
  MAIGO_REMOTE_POLL_INTERVAL_MS,
  MAIGO_SYNC_POLL_INTERVAL_MS,
  useMaigoSync,
} from '@/composables/useMaigoSync';
import type { MaigoSyncStatus } from '@/types/maigoSync';

const { getStatusMock, getBackfillMock, listPendingMock, getRemoteMock } = vi.hoisted(() => ({
  getStatusMock: vi.fn(),
  getBackfillMock: vi.fn(),
  listPendingMock: vi.fn(),
  getRemoteMock: vi.fn(),
}));

vi.mock('@/api/maigoSync', () => ({
  maigoSyncApi: {
    getStatus: getStatusMock,
    getBackfill: getBackfillMock,
    listPending: listPendingMock,
    getRemoteOverview: getRemoteMock,
  },
}));

/** 一条契约完整的桥接器快照（缺省=已装配、未开播） */
function statusRow(overrides: Partial<MaigoSyncStatus> = {}): MaigoSyncStatus {
  return {
    assembled: true,
    branch_id: 'amaidesu',
    base_url: 'http://127.0.0.1:8768',
    live: false,
    live_session_id: null,
    session_title: '',
    segment_title: '',
    started_at_ms: null,
    save_id: null,
    checkout_id: '',
    brief_etag: '',
    checkout_failed_sessions: [],
    topic_cards: { total: 0, used: 0 },
    consumed_seed_count: 0,
    pending_seed_count: 0,
    open_signals: [],
    heartbeat_interval_ms: 20_000,
    heartbeat_loop_alive: false,
    sse_loop_alive: false,
    last_heartbeat_ok_ms: 0,
    last_error: '',
    sessions_pending_checkin: [],
    ...overrides,
  };
}

/** 挂起组合式并等首屏四源落定 */
async function mount(): Promise<{
  scope: EffectScope;
  refs: ReturnType<typeof useMaigoSync>;
}> {
  let refs: ReturnType<typeof useMaigoSync> | null = null;
  const scope = effectScope();
  scope.run(() => {
    refs = useMaigoSync();
  });
  await vi.waitFor(() => {
    expect(getStatusMock).toHaveBeenCalled();
  });
  return { scope, refs: refs as unknown as ReturnType<typeof useMaigoSync> };
}

afterEach(() => {
  vi.clearAllMocks();
  vi.useRealTimers();
});

describe('useMaigoSync', () => {
  it('挂载即静默拉取四源并聚合', async () => {
    getStatusMock.mockResolvedValue({ data: statusRow() });
    getBackfillMock.mockResolvedValue({ data: { available: true, running: false } });
    listPendingMock.mockResolvedValue({ data: { items: [{ checkout_id: 'chk-9' }] } });
    getRemoteMock.mockResolvedValue({
      data: { ok: true, error: '', branches: [], recent_sessions: [] },
    });

    const { refs } = await mount();
    await Promise.resolve();
    expect(refs.status.value?.assembled).toBe(true);
    expect(refs.backfill.value?.available).toBe(true);
    expect(refs.pending.value.map(item => item.checkout_id)).toEqual(['chk-9']);
    expect(refs.remote.value?.ok).toBe(true);
    expect(refs.loadError.value).toBe('');
    // 首屏走静默路径，不进 loading 态
    expect(refs.loading.value).toBe(false);
  });

  it('单源失败写 loadError，其余源照常落位', async () => {
    getStatusMock.mockRejectedValue(new Error('状态读取失败'));
    getBackfillMock.mockResolvedValue({ data: { available: false } });
    listPendingMock.mockResolvedValue({ data: { items: [] } });
    getRemoteMock.mockResolvedValue({
      data: { ok: false, error: '离线', branches: [], recent_sessions: [] },
    });

    const { refs } = await mount();
    await vi.waitFor(() => {
      expect(refs.loadError.value).not.toBe('');
    });
    expect(refs.status.value).toBeNull();
    expect(refs.backfill.value?.available).toBe(false);
    expect(refs.remote.value?.error).toBe('离线');
  });

  it('显式 refresh(false) 期间置 loading，结束后复位', async () => {
    let release!: (value: { data: MaigoSyncStatus }) => void;
    getStatusMock.mockImplementation(
      () =>
        new Promise<{ data: MaigoSyncStatus }>(resolve => {
          release = resolve;
        }),
    );
    getBackfillMock.mockResolvedValue({ data: { available: false } });
    listPendingMock.mockResolvedValue({ data: { items: [] } });
    getRemoteMock.mockResolvedValue({
      data: { ok: true, error: '', branches: [], recent_sessions: [] },
    });

    const { refs } = await mount();
    // 首屏 getStatus 挂起中（静默，不置 loading）
    expect(refs.loading.value).toBe(false);

    const pending = refs.refresh(false);
    expect(refs.loading.value).toBe(true);
    release({ data: statusRow({ live: true, session_title: '观测场' }) });
    await pending;
    expect(refs.loading.value).toBe(false);
    expect(refs.status.value?.live).toBe(true);
  });

  it('远端在线态查询失败不进 loadError，落 remote.ok=false 的离线展示', async () => {
    getStatusMock.mockResolvedValue({ data: statusRow() });
    getBackfillMock.mockResolvedValue({ data: { available: false } });
    listPendingMock.mockResolvedValue({ data: { items: [] } });
    getRemoteMock.mockRejectedValue(new Error('连接超时'));

    const { refs } = await mount();
    await vi.waitFor(() => {
      expect(refs.remote.value).not.toBeNull();
    });
    expect(refs.loadError.value).toBe('');
    expect(refs.remote.value?.ok).toBe(false);
    expect(refs.remote.value?.error).toBe('连接超时');
  });

  it('远端轮询间隔常量为 30s（快慢路拆分契约）', () => {
    expect(MAIGO_SYNC_POLL_INTERVAL_MS).toBe(3_000);
    expect(MAIGO_REMOTE_POLL_INTERVAL_MS).toBe(30_000);
  });
});

describe('useMaigoSync（KeepAlive 内轮询快慢路）', () => {
  let wrapper: VueWrapper | null = null;

  afterEach(() => {
    wrapper?.unmount();
    wrapper = null;
  });

  /** 组合式挂在 <KeepAlive> 内真实组件里，配合假时钟验证轮询频率与 paused 挂起 */
  async function mountInKeepAlive(paused?: Ref<boolean>) {
    let refs: ReturnType<typeof useMaigoSync> | null = null;
    const Consumer = defineComponent({
      setup() {
        refs = useMaigoSync(paused ? { paused } : undefined);
        return () => h('div');
      },
    });
    const Host = defineComponent({
      setup() {
        return () => h(KeepAlive, () => h(Consumer));
      },
    });
    wrapper = mountComponent(Host);
    await vi.waitFor(() => {
      expect(getStatusMock).toHaveBeenCalled();
    });
    return { refs: refs as unknown as ReturnType<typeof useMaigoSync> };
  }

  function mockAllResolved(): void {
    getStatusMock.mockResolvedValue({ data: statusRow() });
    getBackfillMock.mockResolvedValue({ data: { available: false } });
    listPendingMock.mockResolvedValue({ data: { items: [] } });
    getRemoteMock.mockResolvedValue({ data: { ok: true, error: '', branches: [], recent_sessions: [] } });
  }

  it('核心三源 3s 轮询、远端在线态 30s 独立轮询', async () => {
    vi.useFakeTimers();
    mockAllResolved();
    await mountInKeepAlive();
    // 首屏各 1 次；9s 内核心三源再刷 3 次，远端不动
    await vi.advanceTimersByTimeAsync(9_000);
    expect(getStatusMock).toHaveBeenCalledTimes(4);
    expect(getRemoteMock).toHaveBeenCalledTimes(1);
    // 累计 30s：远端第一次周期触发；核心三源为首屏 + t=3,6,…,30 共 10 个周期 = 11 次
    await vi.advanceTimersByTimeAsync(21_000);
    expect(getRemoteMock).toHaveBeenCalledTimes(2);
    expect(getStatusMock).toHaveBeenCalledTimes(11);
  });

  it('paused=true 挂起轮询，恢复 false 后继续', async () => {
    vi.useFakeTimers();
    mockAllResolved();
    const paused = ref(false);
    await mountInKeepAlive(paused);
    await vi.advanceTimersByTimeAsync(3_000);
    expect(getStatusMock).toHaveBeenCalledTimes(2);

    paused.value = true;
    await vi.advanceTimersByTimeAsync(9_000);
    expect(getStatusMock).toHaveBeenCalledTimes(2); // 暂停期间不轮询
    expect(getRemoteMock).toHaveBeenCalledTimes(1);

    paused.value = false;
    await vi.advanceTimersByTimeAsync(3_000);
    expect(getStatusMock).toHaveBeenCalledTimes(3);
  });
});
