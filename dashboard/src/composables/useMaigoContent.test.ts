// useMaigoContent.ts 同步内容页签数据面的测试
//
// 覆盖：ensureLoaded 只在首次拉全量、refresh 重拉、单源失败写 loadError 其余源落位、
// filterReceived 只重拉接收列表、L0 明细懒取缓存、service 未装配写 available=false。
// 惯例：vi.mock 掉 @/api/maigoSync 七端点。

import { afterEach, describe, expect, it, vi } from 'vitest';

import { useMaigoContent } from '@/composables/useMaigoContent';

const {
  listL1Mock,
  listL0SessionsMock,
  getL0RecordsMock,
  listL2Mock,
  listCheckinsMock,
  getCheckinMock,
  listReceivedMock,
} = vi.hoisted(() => ({
  listL1Mock: vi.fn(),
  listL0SessionsMock: vi.fn(),
  getL0RecordsMock: vi.fn(),
  listL2Mock: vi.fn(),
  listCheckinsMock: vi.fn(),
  getCheckinMock: vi.fn(),
  listReceivedMock: vi.fn(),
}));

vi.mock('@/api/maigoSync', () => ({
  maigoSyncApi: {
    listPushedL1: listL1Mock,
    listPushedL0Sessions: listL0SessionsMock,
    getPushedL0Records: getL0RecordsMock,
    listPushedL2: listL2Mock,
    listCheckins: listCheckinsMock,
    getCheckin: getCheckinMock,
    listReceived: listReceivedMock,
  },
}));

function stubLists(): void {
  listL1Mock.mockResolvedValue({
    data: {
      available: true,
      total: 1,
      items: [{ idempotency_key: 'k1', summary: '档案行', missing: false }],
    },
  });
  listL0SessionsMock.mockResolvedValue({
    data: {
      available: true,
      total: 1,
      items: [{ id: 48, title: '场次', platform: 'bilibili', started_at_ms: 1, ended_at_ms: null }],
    },
  });
  listL2Mock.mockResolvedValue({
    data: {
      available: true,
      interactions: [],
      interactions_total: 0,
      social_facts: [],
      social_facts_total: 0,
      world: [],
      world_total: 0,
    },
  });
  listCheckinsMock.mockResolvedValue({ data: { available: true, total: 0, items: [] } });
  listReceivedMock.mockResolvedValue({ data: { available: true, total: 0, items: [] } });
}

afterEach(() => {
  vi.clearAllMocks();
});

describe('useMaigoContent', () => {
  it('ensureLoaded 首次拉全量，重复调用不重拉', async () => {
    stubLists();
    const refs = useMaigoContent();

    await refs.ensureLoaded();
    await vi.waitFor(() => {
      expect(listL1Mock).toHaveBeenCalledTimes(1);
    });
    expect(refs.l1Total.value).toBe(1);
    expect(refs.l1Items.value[0]?.summary).toBe('档案行');
    expect(refs.available.value).toBe(true);
    expect(refs.loadError.value).toBe('');

    await refs.ensureLoaded();
    expect(listL1Mock).toHaveBeenCalledTimes(1); // 已加载过，不重复拉
  });

  it('refresh 强制重拉五个列表', async () => {
    stubLists();
    const refs = useMaigoContent();
    await refs.ensureLoaded();
    await refs.refresh();
    expect(listL1Mock).toHaveBeenCalledTimes(2);
    expect(listReceivedMock).toHaveBeenCalledTimes(2);
  });

  it('单源失败写 loadError，其余源照常落位', async () => {
    stubLists();
    listCheckinsMock.mockRejectedValue(new Error('签入留档读取失败'));
    const refs = useMaigoContent();

    await refs.ensureLoaded();
    await vi.waitFor(() => {
      expect(refs.loadError.value).not.toBe('');
    });
    expect(refs.l1Total.value).toBe(1);
    expect(refs.checkinsTotal.value).toBe(0);
  });

  it('服务未装配时 available=false 且各列表为空', async () => {
    listL1Mock.mockResolvedValue({ data: { available: false, total: 0, items: [] } });
    listL0SessionsMock.mockResolvedValue({ data: { available: false, total: 0, items: [] } });
    listL2Mock.mockResolvedValue({
      data: {
        available: false,
        interactions: [],
        interactions_total: 0,
        social_facts: [],
        social_facts_total: 0,
        world: [],
        world_total: 0,
      },
    });
    listCheckinsMock.mockResolvedValue({ data: { available: false, total: 0, items: [] } });
    listReceivedMock.mockResolvedValue({ data: { available: false, total: 0, items: [] } });

    const refs = useMaigoContent();
    await refs.ensureLoaded();
    expect(refs.available.value).toBe(false);
  });

  it('filterReceived 只重拉接收列表并带入 kind', async () => {
    stubLists();
    const refs = useMaigoContent();
    await refs.ensureLoaded();
    expect(listReceivedMock).toHaveBeenCalledWith(50, 0, '');

    listReceivedMock.mockResolvedValue({
      data: {
        available: true,
        total: 1,
        items: [{ kind: 'signal', live_session_id: 48, received_at_ms: 1 }],
      },
    });
    await refs.filterReceived('signal');
    expect(listReceivedMock).toHaveBeenLastCalledWith(50, 0, 'signal');
    expect(refs.receivedTotal.value).toBe(1);
    expect(listL1Mock).toHaveBeenCalledTimes(1); // 其他列表不受过滤影响
  });

  it('L0 明细懒取并缓存到对应场次', async () => {
    stubLists();
    getL0RecordsMock.mockResolvedValue({
      data: {
        available: true,
        in_backfill: true,
        session: null,
        records: [{ idempotency_key: 'r1', record_type: 'speech', content: '遮名台词' }],
        total: 1,
      },
    });
    const refs = useMaigoContent();

    await refs.loadL0Records(48);
    expect(getL0RecordsMock).toHaveBeenCalledWith(48);
    expect(refs.l0RecordsBySid.value[48]?.[0]?.content).toBe('遮名台词');

    getL0RecordsMock.mockRejectedValue(new Error('读取失败'));
    await refs.loadL0Records(49);
    expect(refs.l0RecordsBySid.value[49]).toBeNull(); // 失败落 null，不残留旧数据
    expect(refs.loadError.value).not.toBe('');
  });

  it('签入明细懒取并缓存', async () => {
    stubLists();
    getCheckinMock.mockResolvedValue({
      data: {
        available: true,
        found: true,
        live_session_id: 48,
        title: '早场',
        checkout_id: 'chk-48',
        sent_at_ms: 1,
        discarded: false,
        payload: { archive_lines: [{ text: '行' }] },
      },
    });
    const refs = useMaigoContent();

    await refs.loadCheckinDetail(48);
    expect(refs.checkinDetailBySid.value[48]?.found).toBe(true);
    expect(getCheckinMock).toHaveBeenCalledWith(48);
  });
});
