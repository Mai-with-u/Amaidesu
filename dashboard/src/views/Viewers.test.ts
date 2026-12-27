// @vitest-environment happy-dom
// 观众列表页（Viewers.vue）的挂载级测试
//
// 覆盖主列表加载的错误可见性：失败时页面出现持久错误横幅（回归保护——此前
// 失败静默、无任何提示）。待确认数 / 不记录名单条数两个次要请求给成成功桩，
// 让用例聚焦主列表的成功与失败。

import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ElAlert } from 'element-plus';
import Viewers from './Viewers.vue';

const api = vi.hoisted(() => ({
  viewersApi: {
    list: vi.fn(),
    pending: vi.fn(),
    getForgetListCount: vi.fn(),
    removeFromForgetList: vi.fn(),
    merge: vi.fn(),
    keepSeparate: vi.fn(),
  },
}));

vi.mock('@/api', () => api);
vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }) }));

/** 次要计数请求给成默认成功桩 */
function stubSecondaryCounts(): void {
  api.viewersApi.pending.mockResolvedValue({ data: { total: 0 } });
  api.viewersApi.getForgetListCount.mockResolvedValue({ data: { count: 0 } });
}

describe('Viewers 主列表加载错误态', () => {
  let wrapper: VueWrapper | null = null;

  afterEach(() => {
    wrapper?.unmount();
    wrapper = null;
    vi.resetAllMocks();
  });

  function mountViewers(): VueWrapper {
    wrapper = mount(Viewers, {
      global: {
        // 只登记断言所需的 ElAlert；el-table 未解析时作用域槽仍会被调用而崩，
        // 替成空渲染桩（表格行不参与错误态断言）
        components: {
          ElAlert,
          ElTable: { name: 'ElTable', render: () => null },
        },
      },
    });
    return wrapper;
  }

  it('主列表请求失败时显示错误横幅，文案取后端 detail', async () => {
    api.viewersApi.list.mockRejectedValue({
      response: { data: { detail: '数据库不可用' } },
    });
    stubSecondaryCounts();
    const w = mountViewers();
    await flushPromises();

    expect(w.find('.el-alert').exists()).toBe(true);
    expect(w.find('.el-alert__title').text()).toBe('数据库不可用');
  });

  it('主列表请求成功后不显示错误横幅', async () => {
    api.viewersApi.list.mockResolvedValue({ data: { items: [], total: 0 } });
    stubSecondaryCounts();
    const w = mountViewers();
    await flushPromises();

    expect(w.find('.el-alert').exists()).toBe(false);
  });
});
