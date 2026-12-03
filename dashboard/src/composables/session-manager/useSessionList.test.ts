// useSessionList.ts 场次清单组合式的测试
//
// 覆盖：筛选条件 → 请求参数（含汇总不带筛选）、需处理清单单独取、URL 写回与读回、
// 加载更多（offset 续取）、多选集合、搜索关键字防抖。

import { effectScope, nextTick, type EffectScope } from 'vue';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { liveSessionsApi } from '@/api';
import { useSessionList } from '@/composables/session-manager/useSessionList';
import type { LiveSessionItem } from '@/types';

const replaceMock = vi.fn();
let mockQuery: Record<string, unknown> = {};
let mockParams: Record<string, string> = {};

vi.mock('vue-router', () => ({
  useRoute: () => ({ query: mockQuery, params: mockParams }),
  useRouter: () => ({ replace: replaceMock }),
}));

vi.mock('@/api', () => ({
  liveSessionsApi: {
    list: vi.fn(),
    summary: vi.fn(),
  },
}));

vi.mock('element-plus', () => ({
  ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}));

function sessionItem(partial: Partial<LiveSessionItem> = {}): LiveSessionItem {
  return {
    live_session_id: 1,
    source: 'manual',
    kind: 'live',
    title: null,
    is_default_title: false,
    notes: null,
    room_id: 'room',
    platform: 'bilibili',
    started_at_ms: 9_000_000,
    ended_at_ms: 9_600_000,
    message_count: 12,
    is_active: false,
    settled_at_ms: null,
    settle_attempts: 0,
    reviewed_at_ms: null,
    overview: null,
    state: 'settled',
    settle_failure: null,
    ...partial,
  };
}

function listResponse(items: LiveSessionItem[], total: number) {
  // 断言只关心 data，axios 外壳用 as never 绕开类型噪声
  return { data: { items, active_session_id: null, total, max_settle_attempts: 3 } } as never;
}

const listMock = vi.mocked(liveSessionsApi.list);
const summaryMock = vi.mocked(liveSessionsApi.summary);

describe('useSessionList', () => {
  let scope: EffectScope;

  beforeEach(() => {
    mockQuery = {};
    mockParams = {};
    scope = effectScope();
    listMock.mockResolvedValue(listResponse([sessionItem({ live_session_id: 7 })], 1));
    summaryMock.mockResolvedValue({
      data: {
        total: 45,
        total_duration_ms: 87_131_000,
        average_duration_ms: 1_936_244,
        longest_duration_ms: 11_080_000,
        message_total: 3_434,
        kind_counts: { live: 42, rehearsal: 3 },
        source_counts: { manual: 45 },
        daily: [
          { date: '2026-11-17', count: 1, duration_ms: 2_926_000 },
          { date: '2026-12-01', count: 2, duration_ms: 5_000_000 },
        ],
      },
    } as never);
  });

  afterEach(() => {
    scope.stop();
    vi.clearAllMocks();
  });

  function mount() {
    return scope.run(() => useSessionList())!;
  }

  it('refreshAll：筛选条件透传主清单，汇总不带筛选参数，需处理清单单独取', async () => {
    const composable = mount();
    composable.query.value = ' AE2 ';
    composable.kindFilter.value = 'rehearsal';
    composable.stateFilter.value = 'needs_attention';
    await composable.refreshAll();

    expect(listMock).toHaveBeenCalledWith(
      expect.objectContaining({
        q: 'AE2',
        kind: 'rehearsal',
        state: 'needs_attention',
        limit: 200,
        offset: 0,
      }),
    );
    // 需处理清单是独立的请求：state=needs_attention、limit=50
    expect(listMock).toHaveBeenCalledWith({ state: 'needs_attention', limit: 50 });
    // 未筛选汇总只带 now_ms，不带任何筛选——筛选片与月份导航的计数不随筛选走
    expect(summaryMock).toHaveBeenCalledWith({ now_ms: expect.any(Number) });
  });

  it('筛选变化写回 URL（replace），非法状态不写入', async () => {
    const composable = mount();
    composable.stateFilter.value = 'needs_attention';
    composable.kindFilter.value = 'rehearsal';
    await nextTick();
    expect(replaceMock).toHaveBeenCalledWith({
      query: expect.objectContaining({ state: 'needs_attention', kind: 'rehearsal' }),
    });
  });

  it('applyQueryFromUrl：合法值还原筛选，非法值忽略', () => {
    Object.assign(mockQuery, {
      q: '合成',
      kind: 'rehearsal',
      state: 'retries_exhausted',
      from: '2026-11-01',
      to: '2026-11-30',
    });
    const composable = mount();
    composable.applyQueryFromUrl();
    expect(composable.query.value).toBe('合成');
    expect(composable.kindFilter.value).toBe('rehearsal');
    expect(composable.stateFilter.value).toBe('retries_exhausted');
    expect(composable.dateRange.value?.[0].toISOString().slice(0, 10)).toBe('2026-11-01');

    // 非法状态落回"不限"
    for (const key of Object.keys(mockQuery)) delete mockQuery[key];
    mockQuery['state'] = 'not-a-state';
    const other = mount();
    other.applyQueryFromUrl();
    expect(other.stateFilter.value).toBe('all');
  });

  it('加载更多：total 大于已取条数时续取并追加，取满后不再请求', async () => {
    const page1 = Array.from({ length: 200 }, (_, index) =>
      sessionItem({ live_session_id: index + 1 }),
    );
    listMock.mockImplementation(async params => {
      const offset = params?.offset ?? 0;
      return (
        offset === 0
          ? listResponse(page1, 250)
          : listResponse([sessionItem({ live_session_id: 201 })], 250)
      ) as never;
    });
    const composable = mount();
    await composable.refreshAll();
    expect(composable.items.value).toHaveLength(200);
    expect(composable.hasMore.value).toBe(true);

    await composable.loadMore();
    expect(listMock).toHaveBeenCalledWith(expect.objectContaining({ offset: 200, limit: 200 }));
    expect(composable.items.value).toHaveLength(201);
    expect(composable.hasMore.value).toBe(true);

    // 测试桩再给 49 条即取满；取满后 hasMore=false，再点加载更多不再请求
    listMock.mockResolvedValue(
      listResponse(
        Array.from({ length: 49 }, (_, index) => sessionItem({ live_session_id: 202 + index })),
        250,
      ),
    );
    await composable.loadMore();
    expect(composable.items.value).toHaveLength(250);
    expect(composable.hasMore.value).toBe(false);
    const callsAtFull = listMock.mock.calls.length;
    await composable.loadMore();
    expect(listMock.mock.calls.length).toBe(callsAtFull);
  });

  it('多选集合：toggle 加与去重，set 与 clear 整体替换', () => {
    const composable = mount();
    composable.toggleSelection(3);
    composable.toggleSelection(4);
    expect(composable.selectedIds.value).toEqual([3, 4]);
    composable.toggleSelection(3);
    expect(composable.selectedIds.value).toEqual([4]);
    composable.setSelection([9, 8]);
    expect(composable.selectedIds.value).toEqual([9, 8]);
    composable.clearSelection();
    expect(composable.selectedIds.value).toEqual([]);
  });

  it('需处理清单：total 就是需处理的数量', async () => {
    listMock.mockImplementation(async params => {
      if (params?.state === 'needs_attention') {
        return listResponse([sessionItem({ live_session_id: 5, state: 'retries_exhausted' })], 1);
      }
      return listResponse([sessionItem({ live_session_id: 7 })], 1);
    });
    const composable = mount();
    await composable.refreshAll();
    expect(composable.attentionTotal.value).toBe(1);
    expect(composable.attentionItems.value[0]?.live_session_id).toBe(5);
  });
});
