// @vitest-environment happy-dom
// 记忆页"场次档案"面板的挂载级测试：地址栏 ?session= 深链（场次管理页"看记忆产物"跳来）。

import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { reactive } from 'vue';
import { commitmentsApi, liveSessionsApi } from '@/api';
import type { LiveSessionItem } from '@/types';
import ArchivePanel from './ArchivePanel.vue';

const mockQuery = reactive<Record<string, string>>({});

vi.mock('vue-router', () => ({
  useRoute: () => ({ query: mockQuery }),
}));

vi.mock('@/api', () => ({
  liveSessionsApi: { list: vi.fn() },
  commitmentsApi: { listArchive: vi.fn() },
}));

function session(id: number): LiveSessionItem {
  return {
    live_session_id: id,
    source: 'manual',
    kind: 'live',
    state: 'settled',
    settle_failure: null,
    title: null,
    notes: null,
    room_id: '',
    platform: 'bilibili',
    started_at_ms: 1_000 * id,
    ended_at_ms: 60_000 * id,
    message_count: 0,
    is_active: false,
    settled_at_ms: 61_000 * id,
    settle_attempts: 0,
    reviewed_at_ms: null,
    overview: null,
  };
}

const wrappers: VueWrapper[] = [];

async function mountPanel(): Promise<VueWrapper> {
  const wrapper = mount(ArchivePanel, {
    global: {
      stubs: {
        ElSelect: true,
        ElOption: true,
        ElButton: true,
        ArchiveLineAddDialog: true,
        ArchiveLineList: true,
      },
    },
  });
  wrappers.push(wrapper);
  await flushPromises();
  return wrapper;
}

beforeEach(() => {
  vi.clearAllMocks();
  for (const key of Object.keys(mockQuery)) delete mockQuery[key];
  vi.mocked(liveSessionsApi.list).mockResolvedValue({
    data: {
      items: [session(7), session(42)],
      active_session_id: null,
      total: 2,
      max_settle_attempts: 3,
    },
  } as never);
  vi.mocked(commitmentsApi.listArchive).mockResolvedValue({ data: { items: [] } } as never);
});

afterEach(() => {
  wrappers.splice(0).forEach(wrapper => wrapper.unmount());
});

describe('ArchivePanel 地址栏 ?session= 深链', () => {
  it('没有深链：默认停在清单里的第一场', async () => {
    await mountPanel();
    expect(commitmentsApi.listArchive).toHaveBeenCalledWith(7);
  });

  it('地址指着清单里的某一场：选中那一场，且只为它发一次加载', async () => {
    mockQuery.session = '42';
    await mountPanel();
    expect(commitmentsApi.listArchive).toHaveBeenCalledTimes(1);
    expect(commitmentsApi.listArchive).toHaveBeenCalledWith(42);
  });

  it('地址指向清单里没有的场次：当作没指，落回第一场', async () => {
    mockQuery.session = '999';
    await mountPanel();
    expect(commitmentsApi.listArchive).toHaveBeenCalledWith(7);
  });

  it('页面存活期间地址换了场次：跟过去；换回同一条不再重复加载', async () => {
    await mountPanel();
    expect(commitmentsApi.listArchive).toHaveBeenLastCalledWith(7);

    mockQuery.session = '42';
    await flushPromises();
    expect(commitmentsApi.listArchive).toHaveBeenLastCalledWith(42);

    const callsAfterApply = vi.mocked(commitmentsApi.listArchive).mock.calls.length;
    mockQuery.session = '42';
    await flushPromises();
    expect(commitmentsApi.listArchive).toHaveBeenCalledTimes(callsAfterApply);
  });
});
