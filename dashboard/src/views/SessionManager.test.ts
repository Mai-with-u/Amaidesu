// @vitest-environment happy-dom
// 场次管理页（SessionManager.vue）的挂载级测试
//
// 使用真实 Vue Router（/sessions 与 /sessions/:id 两条路由指向同一组件）与真实的
// 列表 / 详情 / 需处理条组件：验证深链进单场、无 id 自动选第一行、需处理条的
// 有/无两态、状态词来自后端字段、"标记已审"在本页不出现。

import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createMemoryHistory, createRouter, type Router } from 'vue-router';
import { ElButton, ElCheckbox, ElInput, ElSkeleton, ElTooltip } from 'element-plus';
import SessionManager from './SessionManager.vue';
import type { LiveSessionItem, SessionRecordResponse } from '@/types';

// 清单 / 汇总 / 逐场处置走 liveSessionsApi，单场记录与批量走 sessionsApi
const api = vi.hoisted(() => ({
  liveSessionsApi: {
    list: vi.fn(),
    summary: vi.fn(),
    update: vi.fn(),
    setKind: vi.fn(),
    remove: vi.fn(),
    discardResidual: vi.fn(),
  },
  commitmentsApi: { resettle: vi.fn() },
  reviewApi: {
    exportUrl: vi.fn((ids: number[]) => `/api/v1/review/export?ids=${ids.join(',')}`),
  },
  sessionsApi: {
    record: vi.fn(),
    batchSetKind: vi.fn(),
    batchDelete: vi.fn(),
  },
}));

vi.mock('@/api', () => api);
vi.mock('@/api/sessions', () => ({ sessionsApi: api.sessionsApi }));

function sessionItem(partial: Partial<LiveSessionItem>): LiveSessionItem {
  return {
    live_session_id: 1,
    source: 'manual',
    kind: 'live',
    title: null,
    notes: null,
    room_id: 'room',
    platform: 'bilibili',
    started_at_ms: new Date(2026, 11, 1, 20, 10).getTime(),
    ended_at_ms: new Date(2026, 11, 1, 21, 33).getTime(),
    message_count: 81,
    is_active: false,
    settled_at_ms: null,
    settle_attempts: 0,
    reviewed_at_ms: null,
    overview: '12月1日开播的一场。',
    state: 'settled',
    settle_failure: null,
    ...partial,
  };
}

function recordResponse(item: LiveSessionItem): { data: SessionRecordResponse } {
  return {
    data: {
      item,
      max_settle_attempts: 3,
      counts: {
        danmaku: 81,
        speech: 412,
        gift: 0,
        super_chat: 0,
        gift_total_cny: null,
        archive_lines: 6,
        commitments: 1,
        clip_segments: 2,
        clip_done: 2,
        llm_calls: 1204,
        llm_cost: 2.14,
        llm_failed: 0,
      },
      settle_report: null,
    },
  };
}

const wrappers: VueWrapper[] = [];
let router: Router;

/**
 * 把日期块的日历翻到目标月份：日历默认落在挂载时的当前月，而测试桩里的按日桶
 * 固定在 2026-12，与跑测试那天的真实日期无关。‹ › 按钮翻月，› 在当前月被禁用。
 */
async function navigateCalendarTo(
  wrapper: VueWrapper,
  target: string,
  maxSteps = 48,
): Promise<void> {
  for (let step = 0; step < maxSteps; step += 1) {
    const label = wrapper.find('.cal-month').text();
    if (label === target) return;
    const goPrev = label > target;
    await wrapper
      .find(goPrev ? '[aria-label="上一个月"]' : '[aria-label="下一个月"]')
      .trigger('click');
  }
  throw new Error(
    `日历没能在 ${maxSteps} 步内翻到「${target}」（当前：${wrapper.find('.cal-month').text()}）`,
  );
}

/**
 * 声明测试视口是宽屏还是窄屏：happy-dom 的 matchMedia 恒按它自己的窄视口回答，
 * 页面的两栏 / 单栏切换依赖这个判断，所以按用例需要显式给出。
 */
function stubViewport(narrow: boolean): void {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    writable: true,
    value: (query: string) => ({
      matches: narrow,
      media: query,
      onchange: null,
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
      addListener: () => undefined,
      removeListener: () => undefined,
      dispatchEvent: () => false,
    }),
  });
}

beforeEach(() => {
  vi.resetAllMocks();
  stubViewport(false);
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/sessions', name: 'sessions', component: SessionManager },
      { path: '/sessions/:sessionId(\\d+)', name: 'session-detail', component: SessionManager },
      { path: '/memory', name: 'memory', component: { template: '<div />' } },
      { path: '/review', name: 'review', component: { template: '<div />' } },
      // 详情面板"接着做"的跳转目标：不注册会在输出里留 Vue Router 警告
      { path: '/clips', name: 'clips', component: { template: '<div />' } },
      { path: '/live', name: 'live', component: { template: '<div />' } },
      { path: '/llm/history', name: 'llm-history', component: { template: '<div />' } },
    ],
  });
  // 默认桩：两场已整理的正式场，需处理清单为空
  api.liveSessionsApi.list.mockImplementation(async params => {
    if (params?.state === 'needs_attention') {
      return { data: { items: [], active_session_id: null, total: 0, max_settle_attempts: 3 } };
    }
    return {
      data: {
        items: [sessionItem({ live_session_id: 42 }), sessionItem({ live_session_id: 41 })],
        active_session_id: null,
        total: 2,
        max_settle_attempts: 3,
      },
    };
  });
  api.liveSessionsApi.summary.mockResolvedValue({
    data: {
      total: 2,
      total_duration_ms: 4_978_000,
      average_duration_ms: 2_489_000,
      longest_duration_ms: 4_978_000,
      message_total: 162,
      kind_counts: { live: 2, rehearsal: 0 },
      source_counts: { manual: 2 },
      daily: [{ date: '2026-12-01', count: 2, duration_ms: 4_978_000 }],
    },
  } as never);
  api.sessionsApi.record.mockImplementation(async (id: number) =>
    recordResponse(sessionItem({ live_session_id: id })),
  );
});

afterEach(() => {
  wrappers.splice(0).forEach(wrapper => wrapper.unmount());
});

async function mountPage(initialPath: string): Promise<VueWrapper> {
  await router.replace(initialPath);
  await router.isReady();
  const wrapper = mount(SessionManager, {
    // 挂到真实文档上：抽屉这类传送到 body 的内容才能在 document.body 里查到
    attachTo: document.body,
    global: {
      plugins: [router],
      components: {
        ElButton,
        ElCheckbox,
        ElInput,
        ElSkeleton,
        ElTooltip,
      },
      directives: { loading: () => undefined },
    },
  });
  wrappers.push(wrapper);
  await flushPromises();
  return wrapper;
}

describe('SessionManager 页面', () => {
  it('深链 /sessions/42：选中并展示那场的详情（状态词来自后端 state）', async () => {
    api.sessionsApi.record.mockResolvedValue(
      recordResponse(sessionItem({ live_session_id: 42, state: 'migration_marked' })),
    );
    const wrapper = await mountPage('/sessions/42');
    const text = wrapper.text();
    expect(text).toContain('未整理（升级前的场次）');
    expect(api.sessionsApi.record).toHaveBeenCalledWith(42);
  });

  it('进 /sessions 没有 id：清单取回后自动选中第一行（replace 到 /sessions/42）', async () => {
    await mountPage('/sessions');
    await flushPromises();
    expect(router.currentRoute.value.path).toBe('/sessions/42');
    expect(api.sessionsApi.record).toHaveBeenCalledWith(42);
  });

  it('详情头部：未命名的场次开播时刻只出现一次；有名字的场次标题在上', async () => {
    const unnamed = await mountPage('/sessions/42');
    const unnamedHead = unnamed.find('.session-detail-panel .detail-head').text();
    expect(unnamedHead.match(/20:10/g)).toHaveLength(1);
    expect(unnamedHead).not.toContain('2026-12-01');
    expect(unnamedHead).toContain('给这场起个名字');

    api.sessionsApi.record.mockResolvedValue(
      recordResponse(sessionItem({ live_session_id: 42, title: '周年场' })),
    );
    const named = await mountPage('/sessions/42');
    const namedHead = named.find('.session-detail-panel .detail-head');
    expect(namedHead.find('.detail-title').text()).toBe('周年场');
    expect(namedHead.text().match(/20:10/g)).toHaveLength(1);
    expect(namedHead.text()).not.toContain('给这场起个名字');
  });

  it('给这场起个名字：点开就地输入框，保存落到 update 端点', async () => {
    const wrapper = await mountPage('/sessions/42');
    expect(wrapper.find('.title-edit').exists()).toBe(false);
    await wrapper.find('.detail-head button').trigger('click');
    const input = wrapper.find('.title-edit input');
    expect(input.exists()).toBe(true);
    await input.setValue('周年场');
    await wrapper.findAll('.title-edit button').at(-1)!.trigger('click');
    await flushPromises();
    expect(api.liveSessionsApi.update).toHaveBeenCalledWith(42, { title: '周年场' });
    expect(wrapper.find('.title-edit').exists()).toBe(false);
  });

  it('窄屏：进 /sessions 停在清单不自动选中；点一行后详情替换清单，返回回到清单', async () => {
    stubViewport(true);
    const wrapper = await mountPage('/sessions');
    await flushPromises();
    expect(router.currentRoute.value.path).toBe('/sessions');
    expect(wrapper.find('.session-list-panel').isVisible()).toBe(true);

    await wrapper.find('.session-row').trigger('click');
    await flushPromises();
    expect(router.currentRoute.value.path).toBe('/sessions/42');
    expect(wrapper.find('.session-list-panel').isVisible()).toBe(false);
    expect(wrapper.find('.session-detail-panel').isVisible()).toBe(true);
    expect(wrapper.find('.detail-back').exists()).toBe(true);

    await wrapper.find('.detail-back button').trigger('click');
    await flushPromises();
    expect(router.currentRoute.value.path).toBe('/sessions');
    expect(wrapper.find('.session-list-panel').isVisible()).toBe(true);
  });

  it('需处理条：有待处理时显示标题、原因与动作', async () => {
    api.liveSessionsApi.list.mockImplementation(async params => {
      if (params?.state === 'needs_attention') {
        return {
          data: {
            items: [
              sessionItem({
                live_session_id: 8,
                state: 'retries_exhausted',
                settle_attempts: 3,
                settle_failure: '模型输出超长',
              }),
            ],
            active_session_id: null,
            total: 1,
            max_settle_attempts: 3,
          },
        };
      }
      return {
        data: {
          items: [sessionItem({ live_session_id: 42 })],
          active_session_id: null,
          total: 1,
          max_settle_attempts: 3,
        },
      };
    });
    const wrapper = await mountPage('/sessions');
    const text = wrapper.text();
    expect(text).toContain('1 场需要你处理');
    expect(text).toContain('整理重试 3 次用尽');
    expect(text).toContain('模型输出超长');
    expect(text).toContain('重新整理');
  });

  it('需处理条：没有待处理时整条不渲染（加载与空态都不出"没有"的结论）', async () => {
    const wrapper = await mountPage('/sessions');
    expect(wrapper.find('.attention-bar').exists()).toBe(false);
    expect(wrapper.text()).not.toContain('需要你处理');
  });

  it('"标记已审"在本页不出现', async () => {
    const wrapper = await mountPage('/sessions');
    expect(wrapper.text()).not.toContain('标记已审');
  });

  it('离开本页（去复盘 / 去切片等出口）：导航不被"自动选中第一行"改写回本页', async () => {
    await mountPage('/sessions');
    await flushPromises();
    expect(router.currentRoute.value.path).toBe('/sessions/42');
    await router.push('/memory?tab=archive&session=42');
    await flushPromises();
    expect(router.currentRoute.value.path).toBe('/memory');
    expect(router.currentRoute.value.query).toEqual({ tab: 'archive', session: '42' });
  });

  it('筛选片与月份导航使用未筛选汇总的计数', async () => {
    const wrapper = await mountPage('/sessions');
    const text = wrapper.text();
    expect(text).toContain('全部 2');
    expect(text).toContain('12月 2');
  });

  describe('列表行与详情按备注优先规则显示', () => {
    /** 挂一个只有单场（给定字段）的清单页 */
    async function mountSingleSession(partial: Partial<LiveSessionItem>): Promise<VueWrapper> {
      api.liveSessionsApi.list.mockImplementation(async params => {
        if (params?.state === 'needs_attention') {
          return { data: { items: [], active_session_id: null, total: 0, max_settle_attempts: 3 } };
        }
        return {
          data: {
            items: [sessionItem({ live_session_id: 42, ...partial })],
            active_session_id: null,
            total: 1,
            max_settle_attempts: 3,
          },
        };
      });
      return mountPage('/sessions');
    }

    it('列表行：有内容标题的场次标题在上、开播时刻只出现一次、下面是概要', async () => {
      const wrapper = await mountSingleSession({ title: '周年场' });
      const row = wrapper.find('.session-list-panel .session-row');
      expect(row.find('.row-title').text()).toBe('周年场');
      expect(row.find('.row-when').exists()).toBe(true);
      expect(row.text().match(/20:10/g)).toHaveLength(1);
      expect(row.text()).toContain('12月1日开播的一场。');
      expect(row.text()).not.toContain('没有概览');
    });

    it('列表行：有备注时显示备注并带备注标（标只在有标题的行出现），不显示概要', async () => {
      const titled = await mountSingleSession({ title: '周年场', notes: '手写备注一句' });
      const titledRow = titled.find('.session-list-panel .session-row');
      expect(titledRow.text()).toContain('手写备注一句');
      expect(titledRow.find('.meta-chip').text()).toBe('备注');
      expect(titledRow.text()).not.toContain('12月1日开播的一场。');

      // 无标题的行第二行只有概要（备注优先），时刻只在首行出现一次，不带备注标
      const untitled = await mountSingleSession({ notes: '手写备注一句' });
      const untitledRow = untitled.find('.session-list-panel .session-row');
      expect(untitledRow.text()).toContain('手写备注一句');
      expect(untitledRow.find('.meta-chip').exists()).toBe(false);
      expect(untitledRow.text()).not.toContain('12月1日开播的一场。');
      expect(untitledRow.text().match(/20:10/g)).toHaveLength(1);
    });

    it('列表行：默认时间标题的场次开播时刻只出现一次，没有概览时显示"没有概览"', async () => {
      const wrapper = await mountSingleSession({
        title: null,
        overview: null,
      });
      const row = wrapper.find('.session-list-panel .session-row');
      expect(row.find('.row-title').exists()).toBe(false);
      expect(row.text().match(/20:10/g)).toHaveLength(1);
      expect(row.text()).toContain('没有概览');
    });

    it('列表行：标题被清空的场次开播时刻当首行', async () => {
      const wrapper = await mountSingleSession({ title: '' });
      const row = wrapper.find('.session-list-panel .session-row');
      expect(row.find('.row-title').exists()).toBe(false);
      expect(row.find('.row-when').exists()).toBe(true);
    });

    it('详情：有备注时"这场发生了什么"显示备注并带备注标', async () => {
      api.sessionsApi.record.mockResolvedValue(
        recordResponse(sessionItem({ live_session_id: 42, notes: '手写备注一句' })),
      );
      const wrapper = await mountPage('/sessions/42');
      const block = wrapper
        .findAll('.session-detail-panel .detail-block')
        .find(el => el.text().includes('这场发生了什么'))!;
      expect(block.text()).toContain('手写备注一句');
      expect(block.find('.meta-chip').text()).toBe('备注');
      expect(block.text()).not.toContain('12月1日开播的一场。');
    });
  });

  it('日期块：默认日历视图显示月历与统计行；投入统计抽屉已退役', async () => {
    const wrapper = await mountPage('/sessions');
    expect(wrapper.find('.session-date-panel').exists()).toBe(true);
    expect(wrapper.find('.cal-grid').exists()).toBe(true);
    // 统计行来自未筛选汇总
    expect(wrapper.find('.date-stats').text()).toContain('2 场');
    expect(wrapper.find('.date-stats').text()).toContain('正式 2');
    // 抽屉形态的入口与热力图默认都不在
    expect(wrapper.find('[data-test="open-stats"]').exists()).toBe(false);
    expect(wrapper.find('.heat-grid').exists()).toBe(false);
  });

  it('日期块：点有场次的日历格子按那天筛清单，格子进入选中态；再点一次取消', async () => {
    const wrapper = await mountPage('/sessions');
    await navigateCalendarTo(wrapper, '2026 年 12 月');
    const cell = wrapper.find('.cal-cell.is-clickable');
    expect(cell.exists()).toBe(true);
    await cell.trigger('click');
    await flushPromises();
    // 按当天筛：区间起点 = 那天零点（本地时区）
    expect(api.liveSessionsApi.list).toHaveBeenCalledWith(
      expect.objectContaining({
        started_after_ms: new Date(2026, 11, 1).getTime(),
        started_before_ms: new Date(2026, 11, 1).getTime() + 86_400_000 - 1,
      }),
    );
    expect(wrapper.find('.cal-cell.is-selected').exists()).toBe(true);

    await wrapper.find('.cal-cell.is-selected').trigger('click');
    await flushPromises();
    expect(wrapper.find('.cal-cell.is-selected').exists()).toBe(false);
  });

  it('日期块：热力图页签显示按周网格，格子在日历视图下不出现', async () => {
    const wrapper = await mountPage('/sessions');
    await wrapper.findAll('.date-tab')[1]!.trigger('click');
    expect(wrapper.find('.heat-grid').exists()).toBe(true);
    expect(wrapper.find('.cal-grid').exists()).toBe(false);
  });
});
