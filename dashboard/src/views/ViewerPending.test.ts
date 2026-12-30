// @vitest-environment happy-dom
// 待确认观众页（ViewerPending.vue）挂载级薄测试
//
// 一条用例锁比对卡的视觉结构：两侧各一个圆徽（新出现 / 建议并入）、三个处理
// 控件齐全（同意并入 / 改选选择器 / 保持新建）、统计行只渲染非零项。合并与
// 保持新建的确认框交互不在此覆盖（逻辑层零改动）。Element Plus 组件全量装配
// （与 Viewers.roster.test.ts 同基建）。

import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, describe, expect, it, vi } from 'vitest';
import ElementPlus from 'element-plus';
import ViewerPending from './ViewerPending.vue';
import type { PendingViewerItem } from '@/types';

const api = vi.hoisted(() => ({
  viewersApi: {
    pending: vi.fn(),
    merge: vi.fn(),
    keepSeparate: vi.fn(),
  },
}));

vi.mock('@/api', () => api);
vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }) }));

const PENDING_ROW: PendingViewerItem = {
  viewer_id: 30,
  platform: 'bilibili',
  user_name: '新人同名',
  avatar_url: '',
  account_id: '3001',
  open_id: null,
  message_count: 2,
  interaction_count: 2,
  paid_amount: 0,
  last_active_ms: Date.now(),
  candidate: { viewer_id: 5, user_name: '老观众' },
  candidate_account_id: '1001',
  candidate_open_id: null,
  candidate_avatar_url: null,
  candidate_name_seen_ms: Date.now() - 86_400_000,
  candidate_message_count: 9,
  candidate_interaction_count: 12,
  candidate_paid_amount: 3000,
  candidate_last_active_ms: Date.now() - 3_600_000,
  candidate_names: ['老观众', '曾用名'],
};

async function mountPending(): Promise<VueWrapper> {
  const wrapper = mount(ViewerPending, {
    global: { plugins: [ElementPlus] },
  });
  await flushPromises();
  return wrapper;
}

describe('待确认观众页比对卡', () => {
  let wrapper: VueWrapper | null = null;

  afterEach(() => {
    wrapper?.unmount();
    wrapper = null;
    vi.resetAllMocks();
  });

  it('两侧圆徽渲染、处理控件齐全、统计行只渲染非零项', async () => {
    api.viewersApi.pending.mockResolvedValue({ data: { total: 1, items: [PENDING_ROW] } });
    wrapper = await mountPending();

    // 两侧各一个圆徽（新出现 + 建议并入）
    expect(wrapper.findAll('.viewer-disc')).toHaveLength(2);
    // 处理动作：同意并入 / 改选选择器 + 并入所选 / 保持新建
    expect(wrapper.text()).toContain('是同一个人，并入');
    expect(wrapper.findComponent({ name: 'ElSelect' }).exists()).toBe(true);
    expect(wrapper.text()).toContain('改为并入所选观众');
    expect(wrapper.text()).toContain('不是，保持新建');
    // 非零统计渲染，零值项不出现（新人 paid_amount=0 不显示 ¥0.00）
    expect(wrapper.text()).toContain('发言 2');
    expect(wrapper.text()).not.toContain('¥0.00');
  });
});
