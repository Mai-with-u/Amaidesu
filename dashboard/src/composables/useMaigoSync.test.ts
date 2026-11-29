// useMaigoSync.ts 同步页数据面的测试
//
// 覆盖：挂载即拉四源并聚合、单源失败写 loadError 其余源照常落位、
// 显式 refresh(false) 置 loading（轮询静默路径不置）。
// 惯例：vi.mock 掉 @/api/maigoSync 四端点；effectScope 挂起组合式。

import { afterEach, describe, expect, it, vi } from 'vitest';
import { effectScope, type EffectScope } from 'vue';

import { useMaigoSync } from '@/composables/useMaigoSync';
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
});
