// @vitest-environment happy-dom
// 互动分析页（ViewerInsights.vue）的挂载级测试
//
// 覆盖主请求（insights 聚合）的错误可见性：Promise.allSettled 会吞掉 rejection，
// 此前失败静默、只落到"互动数据不可用（存储未装配？）"的误导文案；现在失败
// 进持久错误横幅。Top 榜两次请求按既有设计静默，不在覆盖范围。

import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ElAlert } from 'element-plus';
import { createPinia } from 'pinia';
import ViewerInsights from './ViewerInsights.vue';

const api = vi.hoisted(() => ({
  viewersApi: {
    insights: vi.fn(),
    list: vi.fn(),
    pending: vi.fn(),
    getForgetListCount: vi.fn(),
    removeFromForgetList: vi.fn(),
    merge: vi.fn(),
    keepSeparate: vi.fn(),
  },
}));

vi.mock('@/api', () => api);
// PulseChart 挂载时会 init echarts，与错误态断言无关，替成空渲染桩
vi.mock('@/components/dashboard/PulseChart.vue', () => ({
  default: { name: 'PulseChart', render: () => null },
}));

const insightsPayload = {
  total_viewers: 3,
  active_today: 1,
  active_week: 2,
  active_month: 3,
  active_older: 0,
  never_replied: 1,
  gift_viewers: 1,
  daily_danmaku: [{ day: '2026-12-27', count: 42 }],
};

describe('ViewerInsights 主请求错误态', () => {
  let wrapper: VueWrapper | null = null;

  afterEach(() => {
    wrapper?.unmount();
    wrapper = null;
    vi.resetAllMocks();
  });

  function mountInsights(): VueWrapper {
    wrapper = mount(ViewerInsights, {
      global: {
        // useChartPalette 依赖主题 store，装上真实 Pinia；RouterLink 未装路由，
        // 用 VTU 内置桩
        plugins: [createPinia()],
        components: { ElAlert },
        stubs: { RouterLink: true },
      },
    });
    return wrapper;
  }

  it('insights 聚合失败时显示错误横幅，文案取后端 detail', async () => {
    api.viewersApi.insights.mockRejectedValue({
      response: { data: { detail: '聚合查询失败' } },
    });
    api.viewersApi.list.mockResolvedValue({ data: { items: [], total: 0 } });
    const w = mountInsights();
    await flushPromises();

    expect(w.find('.el-alert').exists()).toBe(true);
    expect(w.find('.el-alert__title').text()).toBe('聚合查询失败');
  });

  it('insights 聚合成功后不显示错误横幅', async () => {
    api.viewersApi.insights.mockResolvedValue({ data: insightsPayload });
    api.viewersApi.list.mockResolvedValue({ data: { items: [], total: 0 } });
    const w = mountInsights();
    await flushPromises();

    expect(w.find('.el-alert').exists()).toBe(false);
  });
});
