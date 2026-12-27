// @vitest-environment happy-dom
// LLM 历史页（LLMHistory.vue）的挂载级行为测试
//
// 覆盖三件易回归的事：深链筛选在首拉就带上；筛选子组件整对象回传的更新真的
// 写进查询参数（queryParams 曾是 reactive 常量，模板 v-model 赋值是静默空操作，
// 筛选与翻页整条失效——回归保护）；筛选变化防抖后重查并回写地址栏。
// 子组件以同名空渲染桩替身，经 $emit 驱动；路由用真实 memory history。

import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { nextTick } from 'vue';
import { createMemoryHistory, createRouter, type Router } from 'vue-router';
import LLMHistory from './LLMHistory.vue';

const api = vi.hoisted(() => ({
  llmApi: {
    getHistory: vi.fn(),
    getStatistics: vi.fn(),
    getHistoryModels: vi.fn(),
    getHistoryProfiles: vi.fn(),
    getRequestById: vi.fn(),
  },
}));

vi.mock('@/api', () => api);
vi.mock('element-plus', () => ({
  ElMessage: { error: vi.fn(), warning: vi.fn(), success: vi.fn() },
}));

// 空渲染桩（props/emits 与真件同名，测试经 $emit 驱动页面反应）；
// 工厂在导入期执行，用纯对象定义组件，不引用本文件变量
vi.mock('@/components/llm-history/HistoryFilter.vue', () => ({
  default: {
    name: 'HistoryFilter',
    props: ['queryParams', 'availableModels', 'availableProfiles', 'dateRange'],
    emits: ['update:queryParams', 'update:dateRange', 'reset', 'filter-change'],
    render: () => null,
  },
}));

vi.mock('@/components/llm-history/HistoryTable.vue', () => ({
  default: {
    name: 'HistoryTable',
    props: ['loading', 'historyData', 'totalRecords', 'queryParams'],
    emits: ['update:queryParams', 'show-detail', 'page-change'],
    render: () => null,
  },
}));

vi.mock('@/components/llm-history/HistoryDetail.vue', () => ({
  default: {
    name: 'HistoryDetail',
    props: ['visible', 'detail', 'showNav', 'hasPrev', 'hasNext'],
    emits: ['update:visible', 'prev', 'next'],
    render: () => null,
  },
}));

let wrapper: VueWrapper | null = null;
let router: Router;

/** 挂页面；initialQuery 模拟带深链跳入 */
async function mountPage(initialQuery: Record<string, string> = {}): Promise<void> {
  router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/llm-history', component: LLMHistory }],
  });
  await router.push({ path: '/llm-history', query: initialQuery });
  await router.isReady();
  wrapper = mount(LLMHistory, { global: { plugins: [router] } });
  await flushPromises();
}

/** 空成功响应桩：历史/统计/候选三路请求都不抛；统计带全字段（页头聚合条要读） */
function stubApiSuccess(): void {
  api.llmApi.getHistory.mockResolvedValue({ data: { items: [], total: 0 } });
  api.llmApi.getStatistics.mockResolvedValue({
    data: {
      success_rate: 1,
      avg_latency_ms: 120,
      total_tokens: 1000,
      cache_hit_tokens: 0,
      cache_hit_rate: null,
    },
  });
  api.llmApi.getHistoryModels.mockResolvedValue({ data: [] });
  api.llmApi.getHistoryProfiles.mockResolvedValue({ data: [] });
}

function filterStub(): VueWrapper {
  return wrapper!.findComponent({ name: 'HistoryFilter' });
}

function tableStub(): VueWrapper {
  return wrapper!.findComponent({ name: 'HistoryTable' });
}

beforeEach(() => {
  vi.resetAllMocks();
  stubApiSuccess();
});

afterEach(() => {
  wrapper?.unmount();
  wrapper = null;
  vi.useRealTimers();
});

describe('LLMHistory 深链与筛选接线', () => {
  it('带 ?model_name= 跳入：首拉请求就带上模型筛选', async () => {
    await mountPage({ model_name: 'm2' });

    expect(api.llmApi.getHistory).toHaveBeenCalled();
    expect(api.llmApi.getHistory.mock.calls[0]?.[0]).toMatchObject({ model_name: 'm2' });
    expect(router.currentRoute.value.query.model_name).toBe('m2');
  });

  it('翻页：表格子组件整对象回传的 page 真的写进下一次请求', async () => {
    await mountPage();
    const callsBefore = api.llmApi.getHistory.mock.calls.length;

    tableStub().vm.$emit('update:queryParams', {
      ...api.llmApi.getHistory.mock.calls[callsBefore - 1]?.[0],
      page: 2,
    });
    tableStub().vm.$emit('page-change');
    await flushPromises();

    expect(api.llmApi.getHistory).toHaveBeenCalledTimes(callsBefore + 1);
    expect(api.llmApi.getHistory).toHaveBeenLastCalledWith(expect.objectContaining({ page: 2 }));
  });

  it('筛选变化：防抖 300ms 后带新筛选重查，地址栏同步回写', async () => {
    vi.useFakeTimers();
    await mountPage();
    const firstParams = api.llmApi.getHistory.mock.calls[0]?.[0] as Record<string, unknown>;

    filterStub().vm.$emit('update:queryParams', { ...firstParams, model_name: 'm3', page: 1 });
    filterStub().vm.$emit('filter-change');
    // 防抖窗口内不发请求
    await nextTick();
    await vi.advanceTimersByTimeAsync(200);
    expect(api.llmApi.getHistory).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(200);
    await flushPromises();

    expect(api.llmApi.getHistory).toHaveBeenCalledTimes(2);
    expect(api.llmApi.getHistory).toHaveBeenLastCalledWith(
      expect.objectContaining({ model_name: 'm3', page: 1 }),
    );
    expect(router.currentRoute.value.query.model_name).toBe('m3');
  });
});
