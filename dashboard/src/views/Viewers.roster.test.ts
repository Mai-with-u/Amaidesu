// @vitest-environment happy-dom
// 观众页名册原型（Viewers.vue + ViewersRoster.vue）挂载级测试
//
// 锁四件事：名册默认渲染三个活跃分档组头（今天来了 / 近 7 天 / 更早）；模拟
// 观众默认随请求排除（不出卡）、"显示模拟观众"开关打开后重新请求并出卡（卡上
// 带"模拟"标记）；头部排序选具体排序即切换到展平表格模式（请求带同一排除口径）；
// 尾部组首页全是上方档行时自动续拉、不显示与组计数矛盾的空态。API 桩按请求参数
// 实现后端契约（exclude_simulated=true 只回真实观众），断言落在"页面发什么请求、
// 收到什么渲染什么"的真实链路上。展平表格本体用桩替（表格行不参与断言），其余
// Element Plus 组件全量装配（与 IssueDraftDialog.test.ts 同基建）。

import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { h } from 'vue';
import ElementPlus from 'element-plus';
import Viewers from './Viewers.vue';
import type { ViewerListItem } from '@/types';

const api = vi.hoisted(() => ({
  viewersApi: {
    list: vi.fn(),
    insights: vi.fn(),
    pending: vi.fn(),
    getForgetListCount: vi.fn(),
    removeFromForgetList: vi.fn(),
    merge: vi.fn(),
    keepSeparate: vi.fn(),
  },
}));

vi.mock('@/api', () => api);
vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }) }));

function makeRow(overrides: Partial<ViewerListItem>): ViewerListItem {
  return {
    viewer_id: 0,
    platform: 'bilibili',
    user_id: '',
    user_name: '',
    avatar_url: '',
    link_status: 'confirmed',
    simulated: false,
    message_count: 0,
    gift_count: 0,
    replied_count: 0,
    interaction_count: 0,
    paid_count: 0,
    paid_amount: 0,
    last_active_ms: Date.now(),
    sessions_count: 0,
    forget_requested_at_ms: null,
    ...overrides,
  };
}

const REAL_ROW = makeRow({ viewer_id: 1, user_id: 'u1', user_name: '真实观众', message_count: 5 });
const SIM_ROW = makeRow({ viewer_id: 2, user_id: 'sim-1', user_name: '测试观众', simulated: true });

/** 契约桩：exclude_simulated=true 只回真实观众；两行都在今日档，分档计数随之联动 */
function stubList(): void {
  api.viewersApi.list.mockImplementation(async (params?: { exclude_simulated?: boolean }) => ({
    data: {
      items: params?.exclude_simulated ? [REAL_ROW] : [REAL_ROW, SIM_ROW],
      total: params?.exclude_simulated ? 1 : 2,
    },
  }));
}

/** 次要计数请求给成默认成功桩：更多菜单徽标与头部"今日活跃" */
function stubSecondaryCounts(): void {
  api.viewersApi.pending.mockResolvedValue({ data: { total: 0 } });
  api.viewersApi.getForgetListCount.mockResolvedValue({ data: { count: 0 } });
  api.viewersApi.insights.mockResolvedValue({
    data: {
      total_viewers: 2,
      active_today: 2,
      active_week: 0,
      active_month: 0,
      active_older: 0,
      never_replied: 0,
      gift_viewers: 0,
      daily_danmaku: [],
    },
  });
}

// 表格桩：展平模式只断言"表格区出现"，表格行不参与断言
const ElTableStub = { name: 'ElTable', render: () => h('div', { class: 'stub-table' }) };

async function mountViewers(): Promise<VueWrapper> {
  const wrapper = mount(Viewers, {
    global: {
      plugins: [ElementPlus],
      components: { ElTable: ElTableStub },
    },
  });
  await flushPromises();
  return wrapper;
}

describe('观众页名册原型', () => {
  let wrapper: VueWrapper | null = null;

  afterEach(() => {
    wrapper?.unmount();
    wrapper = null;
    vi.resetAllMocks();
  });

  it('默认渲染三个活跃分档组头（今天来了 / 近 7 天 / 更早）', async () => {
    stubList();
    stubSecondaryCounts();
    wrapper = await mountViewers();

    const text = wrapper.text();
    expect(text).toContain('今天来了');
    expect(text).toContain('近 7 天');
    expect(text).toContain('更早');
  });

  it('模拟观众默认随请求排除不出卡，开关打开后重新请求并显示', async () => {
    stubList();
    stubSecondaryCounts();
    wrapper = await mountViewers();

    // 默认开关关闭：名册的所有请求都带 exclude_simulated=true，模拟观众不出卡
    expect(api.viewersApi.list.mock.calls.length).toBeGreaterThan(0);
    expect(api.viewersApi.list.mock.calls.every(call => call[0]?.exclude_simulated === true)).toBe(
      true,
    );
    expect(wrapper.findAll('.viewer-card')).toHaveLength(1);
    expect(wrapper.text()).not.toContain('测试观众');
    expect(wrapper.find('.sim-tag').exists()).toBe(false);

    // 打开开关：整册重拉且不再排除，模拟观众出卡，卡上带"模拟"标记
    wrapper.findComponent({ name: 'ElSwitch' }).vm.$emit('update:modelValue', true);
    await flushPromises();
    const lastParams = api.viewersApi.list.mock.calls.at(-1)?.[0];
    expect(lastParams?.exclude_simulated).toBeUndefined();
    expect(wrapper.findAll('.viewer-card')).toHaveLength(2);
    const simCard = wrapper.findAll('.viewer-card').find(card => card.text().includes('测试观众'));
    expect(simCard).toBeDefined();
    expect(simCard?.find('.sim-tag').exists()).toBe(true);
  });

  it('头部分段控件切到表格视图，名册收起', async () => {
    stubList();
    stubSecondaryCounts();
    wrapper = await mountViewers();

    wrapper.findComponent({ name: 'ElRadioGroup' }).vm.$emit('update:modelValue', 'flat');
    await flushPromises();

    expect(wrapper.text()).not.toContain('今天来了');
    expect(wrapper.find('.stub-table').exists()).toBe(true);
    // 表格视图维持既有默认排序（按发言降序）与口径（开关默认关闭带排除参数）
    const flatParams = api.viewersApi.list.mock.calls.at(-1)?.[0];
    expect(flatParams?.order_by).toBe('message_count');
    expect(flatParams?.exclude_simulated).toBe(true);
  });

  it('名册工具条选排序仍留名册，重拉请求换排序键', async () => {
    stubList();
    stubSecondaryCounts();
    wrapper = await mountViewers();

    // 名册工具条的排序下拉（名册模式下页面唯一的 el-select）
    wrapper.findComponent({ name: 'ElSelect' }).vm.$emit('update:modelValue', 'message');
    await flushPromises();

    // 仍在名册视图：组头还在、无表格桩；重拉请求按所选列排序（最后一次是 week 组首页）
    expect(wrapper.text()).toContain('今天来了');
    expect(wrapper.find('.stub-table').exists()).toBe(false);
    const sortParams = api.viewersApi.list.mock.calls.at(-1)?.[0];
    expect(sortParams?.order_by).toBe('message_count');
    expect(sortParams?.active_within).toBe('week');
  });

  it('更早组首页全是上方档行时自动续拉，直到翻出本档卡片', async () => {
    // 无过滤查询第一页回今日档行（会被分拣去重进今天组），第二页才回更早档行；
    // 更早组展开后应自动续页出卡，而不是显示"没有更早的观众"与组计数(1)自相矛盾
    const TODAY_A = makeRow({ viewer_id: 4, user_id: 'today-a', user_name: '今日甲' });
    const TODAY_B = makeRow({ viewer_id: 5, user_id: 'today-b', user_name: '今日乙' });
    const OLD_ROW = makeRow({
      viewer_id: 3,
      user_id: 'old-1',
      user_name: '老观众',
      last_active_ms: 1_700_000_000_000, // 2023 年锚点，必落更早档
    });
    api.viewersApi.list.mockImplementation(
      async (params?: {
        active_within?: 'today' | 'week';
        exclude_simulated?: boolean;
        limit?: number;
        offset?: number;
      }) => {
        if (params?.active_within) {
          return { data: { items: [TODAY_A, TODAY_B], total: 2 } };
        }
        if ((params?.limit ?? 20) === 1) {
          return { data: { items: [], total: 3 } }; // 三路计数里的无过滤 total
        }
        if ((params?.offset ?? 0) === 0) {
          return { data: { items: [TODAY_A, TODAY_B], total: 3 } };
        }
        return { data: { items: [OLD_ROW], total: 3 } };
      },
    );
    stubSecondaryCounts();
    wrapper = await mountViewers();

    const olderSection = wrapper
      .findAll('.roster-group')
      .find(section => section.text().includes('更早'));
    expect(olderSection).toBeDefined();
    await olderSection?.find('button').trigger('click');
    await flushPromises();

    // 自动续拉后更早组出卡（第二页的更早档行），不显示空态
    expect(olderSection?.text()).toContain('老观众');
    expect(olderSection?.text()).not.toContain('没有更早的观众');
    // 首页的今日档行不重复出卡：全册 3 张卡（今日甲/乙 + 老观众）
    expect(wrapper.findAll('.viewer-card')).toHaveLength(3);
  });

  it('初始加载后近 7 天组已默认展开并拉取首页', async () => {
    const TODAY = makeRow({ viewer_id: 6, user_id: 'today-1', user_name: '今日观众' });
    const WEEK = makeRow({
      viewer_id: 7,
      user_id: 'week-1',
      user_name: '本周观众',
      last_active_ms: Date.now() - 3 * 86_400_000, // 3 天前，必落近 7 天档
    });
    api.viewersApi.list.mockImplementation(
      async (params?: {
        active_within?: 'today' | 'week';
        exclude_simulated?: boolean;
        limit?: number;
        offset?: number;
      }) => {
        if (params?.active_within === 'today') {
          return { data: { items: [TODAY], total: 1 } };
        }
        if (params?.active_within === 'week') {
          // week 查询的 total 含今日档行：近 7 天组计数 = 2 - 1 = 1 位
          return { data: { items: [TODAY, WEEK], total: 2 } };
        }
        if ((params?.limit ?? 20) === 1) {
          return { data: { items: [], total: 3 } }; // 无过滤 total（更早 = 3 - 2 = 1）
        }
        return { data: { items: [TODAY], total: 3 } };
      },
    );
    stubSecondaryCounts();
    wrapper = await mountViewers();

    // 默认展开：无需点击就有本档卡片（week 首页的今日档行被分拣去重进今天组）
    const weekSection = wrapper
      .findAll('.roster-group')
      .find(section => section.text().includes('近 7 天'));
    expect(weekSection).toBeDefined();
    expect(weekSection?.text()).toContain('本周观众');
    // 全册 2 张卡：今天组 1 + 近 7 天组 1（TODAY 在 week 首页重复出现但不重复出卡）
    expect(wrapper.findAll('.viewer-card')).toHaveLength(2);
  });
});
