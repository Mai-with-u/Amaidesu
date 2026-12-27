/**
 * 页码型分页状态机：loading / items / total / page 四件的接线。
 *
 * 收敛页面各自手写的"页码 + 每页条数换算 offset、loading 开合、items/total
 * 落位、失败处置"近拷贝（观众列表页与待确认观众页）。页面提供拉一页的函数
 * （返回该页条目与总数）与失败处置，组合式持有状态并给出拉当前页 / 跳页两个
 * 动作；筛选变化想回第一页时直接给 page 赋 1 再调 load。
 *
 * 并发只认最后一次发起的响应：快速翻页时旧页的迟到响应不覆盖新页，loading
 * 以最后一次请求为准。错误经 onError 交给页面（错误条或轻提示），列表保留
 * 旧数据不抛出。
 *
 * 不含定时器、事件订阅或 WebSocket，无 keep-alive 启停语义。
 */

import { ref, type Ref } from 'vue';

/** 一页的结果：条目与过滤后的总数 */
export interface PagedPage<T> {
  items: T[];
  total: number;
}

export interface UsePagedListOptions<T> {
  /** 拉一页：offset 为该页首条的全局序号，limit 为每页条数 */
  fetch: (offset: number, limit: number) => Promise<PagedPage<T>>;
  /** 每页条数（固定值，页码型分页不变页大小） */
  pageSize: number;
  /** 加载失败的处置（页面错误条或轻提示）；列表保留旧数据 */
  onError: (error: unknown) => void;
}

export interface PagedList<T> {
  /** 当前页条目 */
  items: Ref<T[]>;
  /** 过滤后的总条数 */
  total: Ref<number>;
  /** 当前页请求进行中 */
  loading: Ref<boolean>;
  /** 当前页码（从 1 起）；回第一页直接赋 1 再调 load */
  page: Ref<number>;
  /** 拉当前页 */
  load: () => Promise<void>;
  /** 跳页并拉取（接 el-pagination 的 current-change） */
  goToPage: (next: number) => Promise<void>;
}

export function usePagedList<T>(options: UsePagedListOptions<T>): PagedList<T> {
  const items = ref<T[]>([]) as Ref<T[]>;
  const total = ref(0);
  const loading = ref(false);
  const page = ref(1);
  /** 请求序号：并发时只认最后发起的那次响应 */
  let seq = 0;

  async function load(): Promise<void> {
    const current = ++seq;
    loading.value = true;
    try {
      const result = await options.fetch((page.value - 1) * options.pageSize, options.pageSize);
      if (current !== seq) return;
      items.value = result.items;
      total.value = result.total;
    } catch (error) {
      if (current !== seq) return;
      options.onError(error);
    } finally {
      if (current === seq) loading.value = false;
    }
  }

  async function goToPage(next: number): Promise<void> {
    page.value = next;
    await load();
  }

  return { items, total, loading, page, load, goToPage };
}
