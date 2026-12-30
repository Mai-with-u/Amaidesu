// @vitest-environment happy-dom
// 观众档案页（ViewerDetail.vue + ViewerTimeline.vue）挂载级测试
//
// 一条用例锁阶段一时间线的三件事：档案头摘要行只渲染非零项（零值项与"暂无
// 互动记录"不出现）；时间线在相邻消息的场次号变化处插组头（#场次号 · 标题，
// null 场次号的消息不插组头）；贡献/场次明细是默认收起的折叠区且贡献懒加载
// （未展开不发请求）。API 桩按真实接口形状回数，Element Plus 组件全量装配
// （与 Viewers.roster.test.ts 同基建）。

import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, describe, expect, it, vi } from 'vitest';
import ElementPlus from 'element-plus';
import ViewerDetail from './ViewerDetail.vue';
import type {
  ViewerContributions,
  ViewerDetail as ViewerDetailRow,
  ViewerDialogueItem,
  ViewerSessionItem,
} from '@/types';

const api = vi.hoisted(() => ({
  viewersApi: {
    detail: vi.fn(),
    messages: vi.fn(),
    sessions: vi.fn(),
    contributions: vi.fn(),
    getActivityDays: vi.fn(),
    retractForget: vi.fn(),
    remove: vi.fn(),
    merge: vi.fn(),
    keepSeparate: vi.fn(),
    unlink: vi.fn(),
  },
}));

vi.mock('@/api', () => api);
vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }) }));

const DETAIL_ROW: ViewerDetailRow = {
  viewer_id: 7,
  platform: 'bilibili',
  user_id: 'u7',
  account_id: 'u7',
  open_id: null,
  open_app_id: null,
  user_name: '观众七',
  avatar_url: '',
  names: [],
  link_status: 'confirmed',
  link_candidate: null,
  message_count: 3,
  gift_count: 1,
  replied_count: 1,
  interaction_count: 5,
  paid_count: 1,
  paid_amount: 2000,
  last_active_ms: 1_700_000_600_000,
  first_seen_ms: 1_700_000_000_000,
  gift_total_count: 2,
  sc_total_amount: 0,
  sc_total_count: 0,
  session_count: 2,
  sessions_count: 2,
  forget_requested_at_ms: null,
  forget_due_at_ms: null,
  linked_players: [],
};

const MESSAGE_ROWS: ViewerDialogueItem[] = [
  {
    id: 1,
    kind: 'viewer',
    content: '第一条',
    timestamp_ms: 1_700_000_100_000,
    live_session_id: 1,
    message_type: 'danmaku',
    message_id: 'm1',
    reply_to_message_id: null,
    simulated: false,
  },
  {
    // 主播回复行：场次号为 null，不应插入组头、也不打断同场归组
    id: 2,
    kind: 'reply',
    content: '欢迎',
    timestamp_ms: 1_700_000_200_000,
    live_session_id: null,
    message_type: null,
    message_id: null,
    reply_to_message_id: 'm1',
    simulated: false,
  },
  {
    id: 3,
    kind: 'viewer',
    content: '第二条',
    timestamp_ms: 1_700_000_300_000,
    live_session_id: 2,
    message_type: 'danmaku',
    message_id: 'm2',
    reply_to_message_id: null,
    simulated: false,
  },
];

const SESSION_ROWS: ViewerSessionItem[] = [
  {
    live_session_id: 1,
    title: '夜场',
    message_count: 1,
    first_ms: 1_700_000_100_000,
    last_ms: 1_700_000_200_000,
  },
  {
    live_session_id: 2,
    title: null,
    message_count: 1,
    first_ms: 1_700_000_300_000,
    last_ms: 1_700_000_300_000,
  },
];

const CONTRIB_ROWS: ViewerContributions = {
  gift_total_count: 2,
  sc_total_amount: 0,
  sc_total_count: 0,
  gifts: [],
  super_chats: [],
};

function stubApis(): void {
  api.viewersApi.detail.mockResolvedValue({ data: DETAIL_ROW });
  api.viewersApi.messages.mockResolvedValue({ data: { items: MESSAGE_ROWS, next_before: null } });
  api.viewersApi.sessions.mockResolvedValue({ data: { items: SESSION_ROWS } });
  api.viewersApi.contributions.mockResolvedValue({ data: CONTRIB_ROWS });
  api.viewersApi.getActivityDays.mockResolvedValue({ data: { days: 90, items: [] } });
}

async function mountDetail(): Promise<VueWrapper> {
  const wrapper = mount(ViewerDetail, {
    props: { viewerId: 7 },
    global: { plugins: [ElementPlus] },
  });
  await flushPromises();
  return wrapper;
}

describe('观众档案页交往时间线（阶段一）', () => {
  let wrapper: VueWrapper | null = null;

  afterEach(() => {
    wrapper?.unmount();
    wrapper = null;
    vi.resetAllMocks();
  });

  it('摘要条只渲染非零项，时间线按场次变化插组头，明细是默认收起的懒加载折叠区', async () => {
    stubApis();
    wrapper = await mountDetail();

    // 档案头摘要行：SC 计数为 0 不渲染；发言/被回复/付费/参与/首次/最后活跃照常；全零文案不出现
    const summary = wrapper.find('.summary-line');
    expect(summary.exists()).toBe(true);
    expect(summary.text()).toContain('发言 3');
    expect(summary.text()).toContain('被回复 1');
    expect(summary.text()).toContain('礼物 2 件');
    expect(summary.text()).toContain('付费 ¥2.00（1 次）');
    expect(summary.text()).toContain('参与 2 场');
    expect(summary.text()).toContain('首次');
    expect(summary.text()).toContain('最后活跃');
    expect(summary.text()).not.toContain('SC');
    expect(summary.text()).not.toContain('暂无互动记录');
    // 头部结构：圆徽身份 + 11px ID 行
    expect(wrapper.find('.viewer-disc').exists()).toBe(true);
    expect(wrapper.find('.id-line').text()).toContain('#7 · u7');

    // 时间线组头：场次 1 → 2 变化处各插一个；null 场次号的回复行不插
    const heads = wrapper.findAll('.session-head');
    expect(heads).toHaveLength(2);
    expect(heads[0].text()).toContain('#1 · 夜场');
    expect(heads[1].text()).toContain('#2 · （无标题）');
    expect(wrapper.findAll('.session-range')).toHaveLength(2);
    // 气泡主轴三行都在（含无场次号的回复行）
    expect(wrapper.findAll('.bubble-row')).toHaveLength(3);

    // 明细折叠区：默认收起两项；贡献未展开不发请求（懒加载保留）
    expect(wrapper.findAll('.el-collapse-item')).toHaveLength(2);
    expect(wrapper.text()).toContain('参与场次（2 场）');
    expect(api.viewersApi.contributions).not.toHaveBeenCalled();
  });
});
