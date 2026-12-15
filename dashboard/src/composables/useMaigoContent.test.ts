// useMaigoContent.ts 同步内容页签查询接口的测试
//
// 覆盖：ensureLoaded 只在首次拉全量、refresh 重拉、单源失败写 loadError 其余源落位、
// 内容源按场次与存档级分桶、场次源条目按类型分流、L0 明细懒取缓存、
// 接收留档类型过滤只重拉该列表、留档源在有内容时才出现。
// 惯例：vi.mock 掉 @/api/maigoSync 的七个端点。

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
    items: [
      {
        idempotency_key: 'k1',
        source: 'archive_line',
        kind: 'milestone',
        occurred_at_ms: 1000,
        summary: '砂岩样板编好',
        verbatim: '编好了',
        save_id: 's1',
        live_session_id: 84,
        highlight: true,
        promise_action: null,
        missing: false,
      },
      {
        idempotency_key: 'k2',
        source: 'commitment',
        kind: 'promise_update',
        occurred_at_ms: 2000,
        summary: '下周铺铁路',
        verbatim: '一定铺完',
        save_id: 's1',
        live_session_id: 84,
        highlight: false,
        promise_action: 'open',
        missing: false,
      },
    ],
    total: 2,
    available: true,
  });
  listL0SessionsMock.mockResolvedValue({
    items: [
      {
        id: 84,
        title: '2026-12-01 周二 20:10',
        platform: 'bilibili',
        started_at_ms: 1000,
        ended_at_ms: 2000,
        record_count: 5,
      },
      {
        id: 82,
        title: '2026-11-30 周一 20:10',
        platform: 'bilibili',
        started_at_ms: 500,
        ended_at_ms: 900,
        record_count: 0,
      },
    ],
    total: 2,
    available: true,
  });
  // listPushedL2 在 api 层已逐页拉全并拍平为三桶数组 + 各桶 total + truncated
  listL2Mock.mockResolvedValue({
    available: true,
    interactions: [
      {
        interaction_id: 7,
        live_session_id: 84,
        player_name: '好友甲',
        game: 'minecraft',
        kind: 'gift',
        fact_text: '好友甲：送了面包',
        occurred_at_ms: 1500,
        save_id: 's1',
        missing: false,
      },
    ],
    interactionsTotal: 1,
    socialFacts: [
      {
        fact_id: 3,
        game: 'minecraft',
        save_id: 's1',
        save_name: '麦麦小窝',
        kind: 'works',
        text: '灯塔建好了',
        quote: '',
        status: 'active',
        occurred_at_ms: 1200,
        missing: false,
      },
    ],
    socialFactsTotal: 1,
    world: [
      {
        idempotency_key: 'w1',
        record_type: 'work_doc',
        occurred_at_ms: 1100,
        title: '存档工作笔记（麦麦小窝）',
        content: '高炉配料表',
        save_id: 's1',
        metadata: {},
        missing: false,
      },
    ],
    worldTotal: 1,
    truncated: false,
  });
  listCheckinsMock.mockResolvedValue({ items: [], total: 0, available: true });
  listReceivedMock.mockResolvedValue({ items: [], total: 0, available: true });
  // 默认选中第一个场次会懒取该场原件明细
  getL0RecordsMock.mockResolvedValue({
    data: { available: true, in_backfill: true, session: null, records: [], total: 0 },
  });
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
    expect(refs.available.value).toBe(true);
    expect(refs.loadError.value).toBe('');

    await refs.ensureLoaded();
    expect(listL1Mock).toHaveBeenCalledTimes(1);
  });

  it('refresh 强制重拉全部列表', async () => {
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
    expect(refs.sources.value.length).toBeGreaterThan(0);
  });

  it('内容源按场次与存档级分桶，场次按开播时刻倒序', async () => {
    stubLists();
    const refs = useMaigoContent();
    await refs.ensureLoaded();

    const sessions = refs.sources.value.filter(s => s.group === 'session');
    expect(sessions.map(s => s.liveSessionId)).toEqual([84, 82]); // 84 开播更晚
    const buckets = refs.sources.value.filter(s => s.group === 'bucket');
    expect(buckets.map(s => s.label)).toEqual(['主线事件全量', '社交事实', '世界笔记与同伴']);
    // 默认选中第一个有内容的场次
    expect(refs.selectedSourceKey.value).toBe('session:84');
  });

  it('场次源条目按类别分页签，默认落在档案行', async () => {
    stubLists();
    getL0RecordsMock.mockResolvedValue({
      data: {
        available: true,
        in_backfill: true,
        session: null,
        records: [
          {
            idempotency_key: 'r1',
            record_type: 'speech',
            actor_role: 'self',
            occurred_at_ms: 1700,
            save_id: 's1',
            title: '主播原话',
            content: '高炉终于亮起来了',
            verbatim: '高炉终于亮起来了',
            metadata: {},
            missing: false,
          },
          {
            idempotency_key: 'r2',
            record_type: 'archive_line',
            actor_role: 'self',
            occurred_at_ms: 1800,
            save_id: 's1',
            title: 'Minecraft：灯塔建好了',
            content: '灯塔建好了',
            verbatim: '',
            metadata: {},
            missing: false,
          },
        ],
        total: 2,
      },
    });
    const refs = useMaigoContent();
    await refs.ensureLoaded();
    await vi.waitFor(() => {
      expect(getL0RecordsMock).toHaveBeenCalledWith(84);
    });

    // 全集含承诺、互动与原件明细
    await vi.waitFor(() => {
      expect(refs.allEntries.value.length).toBe(4);
    });
    const kinds = refs.allEntries.value.map(e => e.kind);
    expect(kinds).toContain('promise');
    expect(kinds).toContain('interaction');
    expect(kinds).toContain('speech');
    expect(kinds).toContain('archive_line');

    // 类别页签按条数排序，档案行在前（结论优先于流水）
    expect(refs.kindTabs.value.map(t => t.kind)).toEqual([
      'archive_line',
      'speech',
      'promise',
      'interaction',
    ]);
    // 默认展示首个类别
    expect(refs.entries.value.every(e => e.kind === 'archive_line')).toBe(true);
    // 承诺条目带状态说明
    const promise = refs.allEntries.value.find(e => e.kind === 'promise');
    expect(promise?.meta).toBe('进行中');
  });

  it('切类别页签只给该类条目', async () => {
    stubLists();
    const refs = useMaigoContent();
    await refs.ensureLoaded();

    refs.selectKind('promise');
    expect(refs.entries.value.every(e => e.kind === 'promise')).toBe(true);
    expect(refs.entries.value.length).toBeGreaterThan(0);
  });

  it('存档级桶只给该类条目', async () => {
    stubLists();
    const refs = useMaigoContent();
    await refs.ensureLoaded();

    refs.selectSource('bucket:social_facts');
    expect(refs.entries.value).toHaveLength(1);
    expect(refs.entries.value[0]?.kind).toBe('social_fact');

    refs.selectSource('bucket:world');
    expect(refs.entries.value[0]?.kind).toBe('work_doc');
  });

  it('L0 明细懒取并缓存，失败落 null 不残留旧数据', async () => {
    stubLists();
    getL0RecordsMock.mockRejectedValue(new Error('读取失败'));
    const refs = useMaigoContent();
    await refs.ensureLoaded();
    await vi.waitFor(() => {
      expect(refs.detailError.value).not.toBe('');
    });
    expect(getL0RecordsMock).toHaveBeenCalledWith(84);
    expect(refs.l0RecordsBySid.value[84]).toBeNull();
    // 明细级失败只写 detailError，不盖住整页的列表级错误
    expect(refs.loadError.value).toBe('');
  });

  it('明细失败按场次隔离：另一场选中时看不到错误', async () => {
    stubLists();
    getL0RecordsMock.mockRejectedValue(new Error('读取失败'));
    const refs = useMaigoContent();
    await refs.ensureLoaded();
    await vi.waitFor(() => {
      expect(refs.detailError.value).not.toBe('');
    });

    refs.selectSource('session:82');
    await vi.waitFor(() => {
      // 82 场懒取也失败，但两场各自记录，82 场显示自己的错误
      expect(refs.detailError.value).not.toBe('');
    });
    const messages = Object.values(refs.detailErrorBySid.value);
    expect(messages).toHaveLength(2); // 每场各一条，互不覆盖
  });

  it('retryDetail 清掉失败场的缓存与错误后重拉', async () => {
    stubLists();
    getL0RecordsMock.mockRejectedValueOnce(new Error('读取失败'));
    const refs = useMaigoContent();
    await refs.ensureLoaded();
    await vi.waitFor(() => {
      expect(refs.detailError.value).not.toBe('');
    });

    getL0RecordsMock.mockResolvedValue({
      data: {
        available: true,
        in_backfill: true,
        session: null,
        records: [
          {
            idempotency_key: 'r1',
            record_type: 'archive_line',
            actor_role: 'self',
            occurred_at_ms: 1800,
            save_id: 's1',
            title: '灯塔建好了',
            content: '灯塔建好了',
            verbatim: '',
            metadata: {},
            missing: false,
          },
        ],
        total: 1,
      },
    });
    await refs.retryDetail();
    await vi.waitFor(() => {
      expect(getL0RecordsMock).toHaveBeenCalledTimes(2);
      expect(refs.detailError.value).toBe('');
      expect(refs.l0RecordsBySid.value[84]).toHaveLength(1);
    });
  });

  it('场次计数含后端 record_count，左列数与该场条目总数同口径', async () => {
    stubLists();
    const refs = useMaigoContent();
    await refs.ensureLoaded();

    const session84 = refs.sources.value.find(s => s.liveSessionId === 84);
    // 承诺 1 + 玩家互动 1 + record_count 5 = 7；82 场无 L1/L2 条目且 record_count 为 0
    expect(session84?.count).toBe(7);
    const session82 = refs.sources.value.find(s => s.liveSessionId === 82);
    expect(session82?.count).toBe(0);
  });

  it('列表未取齐时 selectedSourceCutoff 给出截断情况，取齐返回 null', async () => {
    stubLists();
    const refs = useMaigoContent();
    await refs.ensureLoaded();

    // 场次源无分页上限，恒不截断
    expect(refs.selectedSourceCutoff.value).toBeNull();

    // 构造 L1 已取 1 条、服务端 total 4：选中该源时应报截断
    listL1Mock.mockResolvedValue({
      items: [
        {
          idempotency_key: 'k1',
          source: 'archive_line',
          kind: 'milestone',
          occurred_at_ms: 1000,
          summary: '砂岩样板编好',
          verbatim: '编好了',
          save_id: 's1',
          live_session_id: 84,
          highlight: true,
          promise_action: null,
          missing: false,
        },
      ],
      total: 4,
      available: true,
    });
    await refs.refresh();
    refs.selectSource('bucket:l1');
    expect(refs.selectedSourceCutoff.value).toEqual({ shown: 1, total: 4 });

    listL1Mock.mockResolvedValue({ items: [], total: 0, available: true });
    await refs.refresh();
    expect(refs.selectedSourceCutoff.value).toBeNull();
  });

  it('接收留档类型过滤只重拉该列表', async () => {
    stubLists();
    const refs = useMaigoContent();
    await refs.ensureLoaded();
    expect(listReceivedMock).toHaveBeenCalledWith('');

    listReceivedMock.mockResolvedValue({
      items: [{ kind: 'signal', live_session_id: 84, received_at_ms: 1, content: '看看封面' }],
      total: 1,
      available: true,
    });
    await refs.filterReceived('signal');
    expect(listReceivedMock).toHaveBeenLastCalledWith('signal');
    expect(refs.receivedKind.value).toBe('signal');
    expect(listL1Mock).toHaveBeenCalledTimes(1); // 其他列表不受过滤影响
  });

  it('留档源在有内容时才出现在左列', async () => {
    stubLists();
    const refs = useMaigoContent();
    await refs.ensureLoaded();
    expect(refs.sources.value.filter(s => s.group === 'journal')).toHaveLength(0);

    listCheckinsMock.mockResolvedValue({
      items: [
        {
          live_session_id: 84,
          title: '2026-12-01 周二 20:10',
          checkout_id: 'chk-84',
          sent_at_ms: 3000,
          discarded: false,
          archive_line_count: 8,
          record_count: 352,
          promise_count: 3,
          interaction_count: 5,
          social_fact_count: 1,
        },
      ],
      total: 1,
      available: true,
    });
    await refs.refresh();
    const journal = refs.sources.value.find(s => s.group === 'journal');
    expect(journal?.label).toBe('签入留档');
    expect(journal?.count).toBe(1);
  });
});
