// usePagedList 组合式的测试
//
// 覆盖：拉当前页的 offset 换算、goToPage 跳页、loading 开合、失败走 onError
// 且旧数据保留、并发只认最后一次发起的响应。组合式不含生命周期钩子，
// node 环境直接调用即可（无需 DOM）。

import { describe, expect, it, vi } from 'vitest';

import { usePagedList, type PagedPage } from '@/composables/usePagedList';

interface Row {
  id: number;
}

function deferred<T>(): {
  promise: Promise<T>;
  resolve: (value: T) => void;
  reject: (reason?: unknown) => void;
} {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

describe('usePagedList', () => {
  it('拉当前页：首页 offset 为 0，条目与总数落位，loading 开合', async () => {
    const fetch = vi.fn(async (): Promise<PagedPage<Row>> => ({ items: [{ id: 1 }], total: 42 }));
    const onError = vi.fn();
    const list = usePagedList<Row>({ fetch, pageSize: 20, onError });

    const done = list.load();
    expect(list.loading.value).toBe(true);
    await done;

    expect(fetch).toHaveBeenCalledWith(0, 20);
    expect(list.loading.value).toBe(false);
    expect(list.items.value).toEqual([{ id: 1 }]);
    expect(list.total.value).toBe(42);
    expect(onError).not.toHaveBeenCalled();
  });

  it('goToPage 跳页并按页码换算 offset', async () => {
    const fetch = vi.fn(async (): Promise<PagedPage<Row>> => ({ items: [], total: 0 }));
    const list = usePagedList<Row>({ fetch, pageSize: 20, onError: vi.fn() });

    await list.goToPage(3);

    expect(list.page.value).toBe(3);
    expect(fetch).toHaveBeenCalledWith(40, 20);
  });

  it('加载失败：交 onError 处置，旧数据保留，loading 复位', async () => {
    const fetch = vi.fn(async (): Promise<PagedPage<Row>> => ({ items: [{ id: 1 }], total: 1 }));
    const onError = vi.fn();
    const list = usePagedList<Row>({ fetch, pageSize: 20, onError });
    await list.load();

    fetch.mockRejectedValueOnce(new Error('数据库不可用'));
    await list.load();

    expect(onError).toHaveBeenCalledTimes(1);
    expect(list.items.value).toEqual([{ id: 1 }]);
    expect(list.loading.value).toBe(false);
  });

  it('并发只认最后一次发起的响应：旧页迟到不覆盖新页', async () => {
    const first = deferred<PagedPage<Row>>();
    const second = deferred<PagedPage<Row>>();
    const fetch = vi
      .fn<(offset: number, limit: number) => Promise<PagedPage<Row>>>()
      .mockImplementationOnce(() => first.promise)
      .mockImplementationOnce(() => second.promise);
    const list = usePagedList<Row>({ fetch, pageSize: 20, onError: vi.fn() });

    const firstLoad = list.load();
    void list.goToPage(2);

    second.resolve({ items: [{ id: 2 }], total: 60 });
    await Promise.resolve();
    // 最新一页已落位：loading 以最后一次请求为准复位，旧页还在路上也不该转圈
    expect(list.items.value).toEqual([{ id: 2 }]);
    expect(list.loading.value).toBe(false);

    first.resolve({ items: [{ id: 1 }], total: 42 });
    await firstLoad;

    expect(list.items.value).toEqual([{ id: 2 }]);
    expect(list.total.value).toBe(60);
    expect(list.page.value).toBe(2);
    expect(list.loading.value).toBe(false);
  });
});
