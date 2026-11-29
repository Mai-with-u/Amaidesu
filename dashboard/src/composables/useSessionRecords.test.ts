/**
 * useSessionRecords 组合式测试：mock 回看端点驱动，验证开场自动向前翻页拼接
 * 保持升序、游标取最旧条目、切场竞态守卫、加载更早与搜索态切换。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
  timeline: vi.fn(),
  search: vi.fn(),
  ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}));

vi.mock('@/api', () => ({
  liveSessionsApi: { timeline: mocks.timeline, search: mocks.search },
}));
vi.mock('element-plus', () => ({ ElMessage: mocks.ElMessage }));

import { useSessionRecords } from '@/composables/useSessionRecords';

function page(tsList: number[], hasMore = false) {
  return {
    data: {
      live_session_id: 7,
      has_more: hasMore,
      events_pruned: false,
      items: tsList.map(ts => ({
        kind: 'danmaku',
        ts_ms: ts,
        user_name: 'x',
        content: `c${ts}`,
      })),
    },
  };
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe('useSessionRecords', () => {
  it('开场自动向前翻页并保持升序；has_more 为假时停', async () => {
    mocks.timeline
      .mockResolvedValueOnce(page([5000, 6000], true))
      .mockResolvedValueOnce(page([3000, 4000], true))
      .mockResolvedValueOnce(page([1000, 2000], false));
    const recs = useSessionRecords();
    await recs.openSession(7);
    expect(mocks.timeline).toHaveBeenCalledTimes(3);
    expect(recs.records.value.map(r => r.tsMs)).toEqual([1000, 2000, 3000, 4000, 5000, 6000]);
    expect(recs.hasMoreOlder.value).toBe(false);
    expect(recs.loading.value).toBe(false);
  });

  it('翻页游标取已返回最旧条目时刻', async () => {
    mocks.timeline
      .mockResolvedValueOnce(page([5000, 6000], true))
      .mockResolvedValueOnce(page([3000], false));
    const recs = useSessionRecords();
    await recs.openSession(7);
    expect(mocks.timeline).toHaveBeenNthCalledWith(1, 7, { limit: 400 });
    expect(mocks.timeline).toHaveBeenNthCalledWith(2, 7, { limit: 400, before_timestamp_ms: 5000 });
  });

  it('自动翻页到上限仍有更早内容时停下，hasMoreOlder 置真', async () => {
    for (let i = 0; i < 5; i++) {
      mocks.timeline.mockResolvedValueOnce(page([(5 - i) * 100], true));
    }
    const recs = useSessionRecords();
    await recs.openSession(7);
    expect(mocks.timeline).toHaveBeenCalledTimes(5);
    expect(recs.hasMoreOlder.value).toBe(true);
    expect(recs.records.value.map(r => r.tsMs)).toEqual([100, 200, 300, 400, 500]);
  });

  it('加载更早以当前最旧记录为游标向前拼接', async () => {
    mocks.timeline
      .mockResolvedValueOnce(page([5000, 6000], true))
      .mockResolvedValueOnce(page([3000, 4000], false));
    const recs = useSessionRecords();
    await recs.openSession(7);
    await recs.loadOlder();
    expect(mocks.timeline).toHaveBeenLastCalledWith(7, { limit: 400, before_timestamp_ms: 5000 });
    expect(recs.records.value.map(r => r.tsMs)).toEqual([3000, 4000, 5000, 6000]);
    expect(recs.hasMoreOlder.value).toBe(false);
  });

  it('切场竞态：先开的慢响应不得覆盖新场次', async () => {
    let resolveSlow: (value: ReturnType<typeof page>) => void = () => undefined;
    const slow = new Promise<ReturnType<typeof page>>(resolve => {
      resolveSlow = resolve;
    });
    mocks.timeline.mockImplementationOnce(() => slow);
    mocks.timeline.mockResolvedValueOnce(page([7000], false));
    const recs = useSessionRecords();
    const first = recs.openSession(1);
    const second = recs.openSession(2);
    resolveSlow(page([1000], false));
    await Promise.all([first, second]);
    // 旧场响应到达时 openSeq 已过期：记录保持新场内容
    expect(recs.records.value.map(r => r.tsMs)).toEqual([7000]);
  });

  it('搜索态：整场检索结果进 searchResults，退出清空，空查询不发起', async () => {
    mocks.search.mockResolvedValueOnce({
      data: {
        live_session_id: 7,
        has_more: false,
        events_pruned: false,
        items: [{ kind: 'speech', ts_ms: 100, text: '提到那个梗了' }],
      },
    });
    const recs = useSessionRecords();
    await recs.openSession(7);
    await recs.runSearch('梗');
    expect(mocks.search).toHaveBeenCalledTimes(1);
    expect(recs.searchResults.value).toHaveLength(1);
    recs.exitSearch();
    expect(recs.searchResults.value).toBeNull();
    await recs.runSearch('   ');
    expect(mocks.search).toHaveBeenCalledTimes(1); // 空白查询不发起
  });

  it('素材标记只含礼物/醒目留言/上舰/游戏事件，随已加载记录投影', async () => {
    mocks.timeline.mockResolvedValueOnce({
      data: {
        live_session_id: 7,
        has_more: false,
        events_pruned: false,
        items: [
          { kind: 'danmaku', ts_ms: 100, user_name: 'x', content: 'a' },
          { kind: 'gift', ts_ms: 200, user_name: 'x', gift_name: '小花花', gift_count: 1 },
          { kind: 'speech', ts_ms: 300, text: '台词' },
        ],
      },
    });
    const recs = useSessionRecords();
    await recs.openSession(7);
    expect(recs.materialMarkers.value.map(r => r.type)).toEqual(['gift']);
  });
});
