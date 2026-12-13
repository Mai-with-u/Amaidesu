// maigoSync.ts API 客户端分页拉全逻辑的测试
//
// 覆盖：fetchAll 到页数上限仍未取齐时透出 truncated、
// L2 三桶共用分页时逐页拉全且任一桶不足即报 truncated。
// 惯例：vi.mock 掉共享 axios 实例，按调用序返回编排好的页。

import { afterEach, describe, expect, it, vi } from 'vitest';

import { maigoSyncApi } from '@/api/maigoSync';

const { axiosGetMock } = vi.hoisted(() => ({ axiosGetMock: vi.fn() }));

vi.mock('@/api', () => ({ default: { get: axiosGetMock } }));

afterEach(() => {
  vi.clearAllMocks();
});

/** 构造一页 items 响应（total 为全集条数） */
function page(items: number[], total: number, offset: number) {
  return {
    data: {
      items: items.map(n => ({ id: n })),
      total,
      available: true,
    },
    // 供断言取请求参数
    _requested: offset,
  };
}

describe('maigoSyncApi 分页拉全', () => {
  it('单列表到页数上限仍未取齐时 truncated 为 true', async () => {
    // 每页 200、total 400：两页即可取齐，不截断
    axiosGetMock
      .mockResolvedValueOnce(
        page(
          Array.from({ length: 200 }, (_, i) => i),
          400,
          0,
        ),
      )
      .mockResolvedValueOnce(
        page(
          Array.from({ length: 200 }, (_, i) => 200 + i),
          400,
          200,
        ),
      );
    const ok = await maigoSyncApi.listPushedL1();
    expect(ok.truncated).toBe(false);
    expect(ok.items).toHaveLength(400);
    expect(axiosGetMock).toHaveBeenCalledTimes(2);

    // total 虚高于实际（第 2 页只回了 50 条后就空页）: 空页停循环 → 截断
    axiosGetMock
      .mockResolvedValueOnce(
        page(
          Array.from({ length: 200 }, (_, i) => i),
          400,
          0,
        ),
      )
      .mockResolvedValueOnce(
        page(
          Array.from({ length: 50 }, (_, i) => 200 + i),
          400,
          200,
        ),
      )
      .mockResolvedValueOnce(page([], 400, 400));
    const cut = await maigoSyncApi.listPushedL1();
    expect(cut.items).toHaveLength(250);
    expect(cut.truncated).toBe(true);
  });

  it('L2 三桶共用分页时逐页推进，全部取齐不截断', async () => {
    // 第 1 页：互动 200 / 事实 100 / 世界 1（世界一页取齐）；第 2 页补互动与事实
    axiosGetMock
      .mockResolvedValueOnce({
        data: {
          available: true,
          interactions: Array.from({ length: 200 }, (_, i) => ({ interaction_id: i })),
          interactions_total: 250,
          social_facts: Array.from({ length: 100 }, (_, i) => ({ fact_id: i })),
          social_facts_total: 100,
          world: [{ idempotency_key: 'w1' }],
          world_total: 1,
        },
      })
      .mockResolvedValueOnce({
        data: {
          available: true,
          interactions: Array.from({ length: 50 }, (_, i) => ({ interaction_id: 200 + i })),
          interactions_total: 250,
          social_facts: [],
          social_facts_total: 100,
          world: [],
          world_total: 1,
        },
      });

    const result = await maigoSyncApi.listPushedL2();
    expect(result.interactions).toHaveLength(250);
    expect(result.socialFacts).toHaveLength(100);
    expect(result.world).toHaveLength(1);
    expect(result.interactionsTotal).toBe(250);
    expect(result.socialFactsTotal).toBe(100);
    expect(result.worldTotal).toBe(1);
    expect(result.truncated).toBe(false);
    expect(axiosGetMock).toHaveBeenCalledTimes(2);
    expect(axiosGetMock.mock.calls[1]?.[1]?.params).toEqual({ limit: 200, offset: 200 });
  });

  it('L2 任一桶未取齐时 truncated 为 true', async () => {
    // 服务端宣称互动有 300 条但翻页后空页：整页三桶全空停循环并报截断
    axiosGetMock
      .mockResolvedValueOnce({
        data: {
          available: true,
          interactions: Array.from({ length: 200 }, (_, i) => ({ interaction_id: i })),
          interactions_total: 300,
          social_facts: [],
          social_facts_total: 0,
          world: [],
          world_total: 0,
        },
      })
      .mockResolvedValueOnce({
        data: {
          available: true,
          interactions: [],
          interactions_total: 300,
          social_facts: [],
          social_facts_total: 0,
          world: [],
          world_total: 0,
        },
      });

    const result = await maigoSyncApi.listPushedL2();
    expect(result.interactions).toHaveLength(200);
    expect(result.truncated).toBe(true);
  });
});
