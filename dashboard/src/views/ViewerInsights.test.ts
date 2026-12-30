// @vitest-environment happy-dom
// 互动分析页（ViewerInsights.vue）的挂载级测试
//
// 覆盖主请求（insights 聚合）的错误可见性：Promise.allSettled 会吞掉 rejection，
// 此前失败静默、只落到"互动数据不可用（存储未装配？）"的误导文案；现在失败
// 进持久错误横幅。Top 榜两次请求按既有设计静默，不在覆盖范围。
// 另锁两条页面口径：弹幕量回看天数固定 30（页头无天数下拉）；Top 榜请求排除
// 模拟观众。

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

describe('ViewerInsights 口径（天数固定 / Top 榜排除模拟观众）', () => {
  let wrapper: VueWrapper | null = null;

  afterEach(() => {
    wrapper?.unmount();
    wrapper = null;
    vi.resetAllMocks();
  });

  function mountInsights(): VueWrapper {
    wrapper = mount(ViewerInsights, {
      global: {
        plugins: [createPinia()],
        components: { ElAlert },
        stubs: { RouterLink: true },
      },
    });
    return wrapper;
  }

  it('页头无天数下拉，insights 请求天数固定 30', async () => {
    api.viewersApi.insights.mockResolvedValue({ data: insightsPayload });
    api.viewersApi.list.mockResolvedValue({ data: { items: [], total: 0 } });
    const w = mountInsights();
    await flushPromises();

    expect(w.find('.days-select').exists()).toBe(false);
    expect(api.viewersApi.insights.mock.calls).toHaveLength(1);
    expect(api.viewersApi.insights.mock.calls[0][0]).toEqual({ days: 30 });
  });

  it('两处 Top5 榜请求都排除模拟观众', async () => {
    api.viewersApi.insights.mockResolvedValue({ data: insightsPayload });
    api.viewersApi.list.mockResolvedValue({ data: { items: [], total: 0 } });
    mountInsights();
    await flushPromises();

    expect(api.viewersApi.list.mock.calls).toHaveLength(2);
    expect(api.viewersApi.list.mock.calls.every(call => call[0]?.exclude_simulated === true)).toBe(
      true,
    );
  });

  it('覆盖率英雄数字渲染正确（3 人里 2 人被回复 = 67%）', async () => {
    api.viewersApi.insights.mockResolvedValue({ data: insightsPayload });
    api.viewersApi.list.mockResolvedValue({ data: { items: [], total: 0 } });
    const w = mountInsights();
    await flushPromises();

    expect(w.find('.hero-value').text()).toBe('67%');
    expect(w.findAll('.hero-stat-value')[0].text()).toBe('3');
  });
});
