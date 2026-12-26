// @vitest-environment happy-dom
// 场次复盘页（SessionReview.vue）的选场器与布局测试（仅单场分析形态）
//
// 使用真实 Vue Router 与 <KeepAlive> 包裹复盘页和占位页：切走再切回真正触发
// onDeactivated / onActivated，验证场次列表静默刷新、自动跟进更新的已结束场次、
// 尊重用户手动选择与深链参数、上一场/下一场/回到最新换班，以及工具栏「刷新」
// 按钮防重复点击语义；另锁记分板/体检结论条/材料段的关键布局结构。

import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, h, KeepAlive, nextTick } from 'vue';
import { createMemoryHistory, createRouter, RouterView, type Router } from 'vue-router';
import {
  ElAlert,
  ElButton,
  ElEmpty,
  ElInput,
  ElOption,
  ElSelect,
  ElTabPane,
  ElTabs,
  ElTag,
} from 'element-plus';
import SessionReview from './SessionReview.vue';
import type { LiveSessionItem, SessionKind, SessionReviewResponse } from '@/types';

const api = vi.hoisted(() => ({
  liveSessionsApi: {
    list: vi.fn(),
    rundownExecution: vi.fn(),
  },
  reviewApi: {
    get: vi.fn(),
    listSpeech: vi.fn(),
    deleteSpeech: vi.fn(),
    listCues: vi.fn(),
    exportUrl: vi.fn((sessionId?: number) =>
      sessionId != null ? `/api/v1/review/export?session_id=${sessionId}` : '/api/v1/review/export',
    ),
  },
  commitmentsApi: {
    listArchive: vi.fn(),
    deleteArchiveLine: vi.fn(),
  },
}));

vi.mock('@/api', () => api);

// ECharts 图表组合式在 happy-dom 中不依赖真实 canvas 渲染，用空实现隔离
vi.mock('@/composables/useECharts', () => ({
  useChartPalette: () => ({
    value: {
      textColor: '#333',
      borderColor: '#ddd',
      borderColorLight: '#eee',
      monoFont: 'monospace',
    },
  }),
  useECharts: vi.fn(),
}));

const OtherPage = {
  name: 'OtherPage',
  render: () => h('div', { class: 'other-page' }, '其他页面'),
};

const KeepAliveHost = defineComponent({
  name: 'KeepAliveHost',
  setup() {
    return () =>
      h(RouterView, null, {
        default: ({ Component }: { Component?: unknown }) =>
          h(KeepAlive, null, Component ? [h(Component as never)] : []),
      });
  },
});

function makeSession(
  id: number,
  options: {
    title?: string;
    ended?: boolean;
    startedAtMs?: number;
    kind?: SessionKind;
    notes?: string | null;
    overview?: string | null;
  } = {},
): LiveSessionItem {
  const startedAt = options.startedAtMs ?? 1_700_000_000_000 + id * 3_600_000;
  return {
    live_session_id: id,
    source: 'manual',
    kind: options.kind ?? 'live',
    title: options.title ?? `第 ${id} 场`,
    notes: options.notes ?? null,
    room_id: 'room-1',
    platform: 'bilibili',
    started_at_ms: startedAt,
    ended_at_ms: options.ended === false ? null : startedAt + 1_800_000,
    message_count: 12,
    is_active: options.ended === false,
    settled_at_ms: options.ended === false ? null : startedAt + 1_900_000,
    settle_attempts: 0,
    reviewed_at_ms: null,
    overview: options.overview ?? null,
    state: 'settled',
    settle_failure: null,
  };
}

/** 与 P2 后端契约同形的单场聚合响应（测试只填判定所需的最小字段，其余缺省） */
function makeReview(sessionId: number): SessionReviewResponse {
  return {
    session: {
      live_session_id: sessionId,
      title: `第 ${sessionId} 场`,
      source: 'manual',
      started_at_ms: 1_700_000_000_000,
      ended_at_ms: 1_700_001_800_000,
      duration_ms: 1_800_000,
      heat: 10,
      viewer_count: 0,
      audience_total: 5,
    },
    window_start_ms: 1_700_000_000_000,
    window_end_ms: 1_700_001_800_000,
    degraded: false,
    report_file: null,
    chips: {
      danmaku_count: 10,
      enter_count: 2,
      distinct_visitor_count: 3,
      gift_count: 0,
      super_chat_count: 0,
      gift_total_cny: null,
      super_chat_total_cny: null,
    },
    speech: {
      count: 12,
      rate_per_min: 1.2,
      longest_silence_ms: 15_000,
      longest_silence_start_ms: null,
    },
    decisions: {
      total: 5,
      distribution: { danmaku: 5 },
      silent_count: 0,
      failed_count: 0,
      latency: { p50_ms: 1000, p90_ms: 2000, max_ms: 3000, max_at_ms: null, sample_count: 5 },
    },
    llm: {
      overall: {
        profile_name: '',
        calls: 5,
        slow_calls: 0,
        failed_calls: 0,
        prompt_tokens: 1000,
        completion_tokens: 200,
        cache_hit_rate: 0.5,
        cost: 0.01,
        max_prompt_tokens: 0,
      },
      by_profile: [],
      slow_thresholds: {},
    },
    default_slow_threshold_ms: 15_000,
    input_token_series: [],
    game: {
      total: 0,
      by_type: {},
      items: [],
      truncated: false,
      died_count: 0,
      dimension_changed_count: 0,
    },
    viewers: null,
    tasks: {
      total: 0,
      succeeded_count: 0,
      partial_count: 0,
      failed_count: 0,
      cancelled_count: 0,
      timeout_count: 0,
      undelivered_count: 0,
      closed_by_initiator_count: 0,
      status_counts: {},
      failure_reasons: {},
    },
    tts: {
      utterance_count: 0,
      failed_count: 0,
      dropped_count: 0,
      speak_latency: { sample_count: 0, p50_ms: null, p90_ms: null, max_ms: null },
    },
    tools: { total: 0, by_side: [], by_tool: [], unknown_tool_names: [] },
    compare: null,
    gaps: { threshold_ms: 60_000, count: 0, segments: [] },
  };
}

let mountedWrappers: VueWrapper[] = [];

async function flush(): Promise<void> {
  await flushPromises();
  await nextTick();
  await flushPromises();
  await nextTick();
}

async function mountInKeepAlive(
  initialQuery: Record<string, string> = {},
): Promise<{ wrapper: VueWrapper; router: Router }> {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/review', name: 'review', component: SessionReview },
      { path: '/other', name: 'other', component: OtherPage },
      { path: '/memory', name: 'memory', component: OtherPage },
      { path: '/live', name: 'live', component: OtherPage },
      { path: '/llm/history', name: 'llm-history', component: OtherPage },
    ],
  });
  await router.replace({ path: '/review', query: initialQuery });
  await router.isReady();
  const wrapper = mount(KeepAliveHost, {
    global: {
      plugins: [router],
      components: {
        ElAlert,
        ElButton,
        ElEmpty,
        ElInput,
        ElOption,
        ElSelect,
        ElTabPane,
        ElTabs,
        ElTag,
      },
      directives: { loading: () => undefined },
      stubs: { ArchiveLineList: true },
    },
  });
  mountedWrappers.push(wrapper);
  await flush();
  return { wrapper, router };
}

/** 经页头下拉手动改选场次（页面绑定 update:model-value → select） */
async function selectSession(wrapper: VueWrapper, id: number): Promise<void> {
  const select = wrapper.findComponent(ElSelect);
  await select.vm.$emit('update:modelValue', id);
  await flush();
}

beforeEach(() => {
  vi.resetAllMocks();
  api.liveSessionsApi.rundownExecution.mockRejectedValue(new Error('no rundown'));
  api.commitmentsApi.listArchive.mockResolvedValue({ data: { items: [] } });
  api.reviewApi.listSpeech.mockResolvedValue({ data: { items: [] } });
  api.reviewApi.listCues.mockResolvedValue({ data: { items: [] } });
  api.reviewApi.get.mockImplementation(async (sessionId?: number) => ({
    data: makeReview(sessionId ?? 1),
  }));
});

afterEach(() => {
  for (const wrapper of mountedWrappers) wrapper.unmount();
  mountedWrappers = [];
});

describe('SessionReview 选场器：默认选中与 keep-alive 刷新', () => {
  it('首次挂载拉一次列表并默认选中最新已结束场次，不因首次 onActivated 重复请求', async () => {
    api.liveSessionsApi.list.mockResolvedValue({
      data: {
        items: [
          makeSession(79, { title: '进行中场次', ended: false }),
          makeSession(78, { title: '最新已结束场次', ended: true }),
          makeSession(77, { title: '旧场次', ended: true }),
        ],
      },
    });

    await mountInKeepAlive();

    expect(api.liveSessionsApi.list).toHaveBeenCalledTimes(1);
    expect(api.reviewApi.get).toHaveBeenCalledTimes(1);
    expect(api.reviewApi.get).toHaveBeenLastCalledWith(78);
  });

  it('切走再切回页面：停在自动默认旧场次且出现更新已结束场次时，自动切换并重拉复盘数据', async () => {
    api.liveSessionsApi.list
      .mockResolvedValueOnce({
        data: {
          items: [
            makeSession(78, { title: '场次 78', ended: false }),
            makeSession(77, { title: '场次 77', ended: true }),
          ],
        },
      })
      .mockResolvedValueOnce({
        data: {
          items: [
            makeSession(78, { title: '场次 78', ended: true }),
            makeSession(77, { title: '场次 77', ended: true }),
          ],
        },
      });

    const { router } = await mountInKeepAlive();
    expect(api.reviewApi.get).toHaveBeenLastCalledWith(77);

    // 切去其他页面再切回：场次 78 已结束，应自动切到 78 并重拉复盘聚合
    await router.push('/other');
    await flush();
    await router.push('/review');
    await flush();

    expect(api.liveSessionsApi.list).toHaveBeenCalledTimes(2);
    expect(api.reviewApi.get).toHaveBeenCalledTimes(2);
    expect(api.reviewApi.get).toHaveBeenLastCalledWith(78);
  });

  it('切走再切回页面：用户手动选定特定场次时只刷新列表，不覆盖用户选择', async () => {
    api.liveSessionsApi.list.mockResolvedValue({
      data: {
        items: [
          makeSession(77, { title: '场次 77', ended: true }),
          makeSession(76, { title: '场次 76', ended: true }),
        ],
      },
    });

    const { wrapper, router } = await mountInKeepAlive();
    expect(api.reviewApi.get).toHaveBeenLastCalledWith(77);

    await selectSession(wrapper, 76);
    expect(api.reviewApi.get).toHaveBeenLastCalledWith(76);

    // 切走再切回：新场次未变（列表无更新已结束场），用户选择保留
    await router.push('/other');
    await flush();
    await router.push('/review');
    await flush();

    expect(api.liveSessionsApi.list).toHaveBeenCalledTimes(2);
    expect(api.reviewApi.get).toHaveBeenLastCalledWith(76);
    expect(api.reviewApi.get).toHaveBeenCalledTimes(2);
  });

  it('带 ?session= 深链进入后切走再切回不覆盖深链选中；带新 ?session= 切回则切到新深链', async () => {
    api.liveSessionsApi.list.mockResolvedValue({
      data: {
        items: [
          makeSession(78, { title: '场次 78', ended: true }),
          makeSession(77, { title: '场次 77', ended: true }),
          makeSession(76, { title: '场次 76', ended: true }),
        ],
      },
    });

    const { router } = await mountInKeepAlive({ session: '76' });
    expect(api.reviewApi.get).toHaveBeenLastCalledWith(76);

    // 原样切走再切回同深链：保留 76
    await router.push('/other');
    await flush();
    await router.push({ path: '/review', query: { session: '76' } });
    await flush();
    expect(api.reviewApi.get).toHaveBeenLastCalledWith(76);
    expect(api.reviewApi.get).toHaveBeenCalledTimes(1);

    // 切走后带着新深链 ?session=77 返回：切到 77 并重拉
    await router.push('/other');
    await flush();
    await router.push({ path: '/review', query: { session: '77' } });
    await flush();
    expect(api.reviewApi.get).toHaveBeenLastCalledWith(77);
    expect(api.reviewApi.get).toHaveBeenCalledTimes(2);
  });

  it('默认选中跳过彩排场，取最新已结束的正式场', async () => {
    api.liveSessionsApi.list.mockResolvedValue({
      data: {
        items: [
          makeSession(79, { title: '彩排场', ended: true, kind: 'rehearsal' }),
          makeSession(78, { title: '正式场', ended: true }),
        ],
      },
    });

    await mountInKeepAlive();

    expect(api.reviewApi.get).toHaveBeenLastCalledWith(78);
  });

  it('手动选中彩排场时页头出警示条，选正式场时不出', async () => {
    api.liveSessionsApi.list.mockResolvedValue({
      data: {
        items: [
          makeSession(78, { title: '正式场', ended: true }),
          makeSession(77, { title: '彩排场', ended: true, kind: 'rehearsal' }),
        ],
      },
    });

    const { wrapper } = await mountInKeepAlive();
    expect(wrapper.text()).not.toContain('选中彩排场');

    await selectSession(wrapper, 77);
    expect(wrapper.text()).toContain('选中彩排场');
  });
});

describe('SessionReview 选场器：上一场 / 下一场 / 回到最新', () => {
  beforeEach(() => {
    // 场次列表接口按新场在前返回（与后端现行排序一致）
    api.liveSessionsApi.list.mockResolvedValue({
      data: {
        items: [
          makeSession(79, { title: '场次 79', ended: true, startedAtMs: 1_700_007_200_000 }),
          makeSession(78, { title: '场次 78', ended: true, startedAtMs: 1_700_003_600_000 }),
          makeSession(77, { title: '场次 77', ended: true, startedAtMs: 1_700_000_000_000 }),
        ],
      },
    });
  });

  it('默认在最新场：上一场可用、下一场禁用，点上一场换到前一场', async () => {
    const { wrapper } = await mountInKeepAlive();
    expect(api.reviewApi.get).toHaveBeenLastCalledWith(79);

    const buttons = wrapper.findAll('button');
    const prevBtn = buttons.find(b => b.text().includes('上一场'))!;
    const nextBtn = buttons.find(b => b.text().includes('下一场'))!;
    expect(prevBtn.attributes('disabled')).toBeUndefined();
    expect(nextBtn.attributes('disabled')).toBeDefined();

    await prevBtn.trigger('click');
    await flush();
    expect(api.reviewApi.get).toHaveBeenLastCalledWith(78);
  });

  it('在场次序列中间时两侧都可用；「回到最新」回到默认口径的最新已结束场', async () => {
    const { wrapper } = await mountInKeepAlive();
    await selectSession(wrapper, 78);

    const prevBtn = wrapper.findAll('button').find(b => b.text().includes('上一场'))!;
    const nextBtn = wrapper.findAll('button').find(b => b.text().includes('下一场'))!;
    expect(prevBtn.attributes('disabled')).toBeUndefined();
    expect(nextBtn.attributes('disabled')).toBeUndefined();

    await nextBtn.trigger('click');
    await flush();
    expect(api.reviewApi.get).toHaveBeenLastCalledWith(79);

    const latestBtn = wrapper.findAll('button').find(b => b.text().includes('回到最新'))!;
    await prevBtn.trigger('click');
    await flush();
    await latestBtn.trigger('click');
    await flush();
    expect(api.reviewApi.get).toHaveBeenLastCalledWith(79);
  });

  it('进行中场次不参与换班：下一场不会跳进未结束场次', async () => {
    api.liveSessionsApi.list.mockResolvedValue({
      data: {
        items: [
          makeSession(78, { title: '场次 78', ended: true, startedAtMs: 1_700_000_000_000 }),
          makeSession(79, { title: '进行中', ended: false, startedAtMs: 1_700_003_600_000 }),
        ],
      },
    });

    const { wrapper } = await mountInKeepAlive();
    // 默认最新已结束 = 78；进行中的 79 不在换班序列里，下一场禁用
    expect(api.reviewApi.get).toHaveBeenLastCalledWith(78);
    const nextBtn = wrapper.findAll('button').find(b => b.text().includes('下一场'))!;
    expect(nextBtn.attributes('disabled')).toBeDefined();
  });
});

describe('SessionReview 布局结构（记分板/体检结论/明细/材料）', () => {
  beforeEach(() => {
    api.liveSessionsApi.list.mockResolvedValue({
      data: { items: [makeSession(78, { ended: true }), makeSession(77, { ended: true })] },
    });
  });

  it('渲染记分板五组与体检结论条，时间条面板不再出现', async () => {
    const { wrapper } = await mountInKeepAlive();
    expect(wrapper.find('[aria-label="记分板"]').exists()).toBe(true);
    expect(wrapper.text()).toContain('内容');
    expect(wrapper.text()).toContain('链路与工具');
    expect(wrapper.find('[aria-label="体检结论"]').exists()).toBe(true);
    expect(wrapper.find('[aria-label="场次时间条"]').exists()).toBe(false);
  });

  it('体检全正常时显示「全部正常」；命中阈值检查时出独立条目', async () => {
    const { wrapper } = await mountInKeepAlive();
    // 默认 mock 数据全绿
    expect(wrapper.text()).toContain('全部正常');

    // 最长沉默超 300s → 红"异常"条目
    api.reviewApi.get.mockImplementation(async (sessionId?: number) => {
      const data = makeReview(sessionId ?? 78);
      data.speech.longest_silence_ms = 310_000;
      data.speech.longest_silence_start_ms = 1_700_000_900_000;
      return { data };
    });
    await selectSession(wrapper, 77);
    expect(wrapper.text()).toContain('异常');
    expect(wrapper.text()).toContain('发言间隔');
    expect(wrapper.text()).toContain('其余');
    expect(wrapper.text()).toContain('项检查正常');
  });

  it('材料段 tab 组渲染（档案/台词/线索）', async () => {
    const { wrapper } = await mountInKeepAlive();
    expect(wrapper.find('.material-tabs').exists()).toBe(true);
    expect(wrapper.text()).toContain('场次档案');
  });

  it('1280 宽形态：记分板容器为 flex wrap 五组（结构锁，不截图）', async () => {
    const { wrapper } = await mountInKeepAlive();
    const board = wrapper.find('[aria-label="记分板"]');
    expect(board.classes()).toContain('score-board');
    expect(board.findAll('.score-group')).toHaveLength(5);
  });
});

describe('SessionReview 选场器选项与页头概览', () => {
  it('下拉选项第一行开播时间（定长）在前、标题在后', async () => {
    api.liveSessionsApi.list.mockResolvedValue({
      data: { items: [makeSession(78, { title: '最新已结束场次', ended: true })] },
    });

    const { wrapper } = await mountInKeepAlive();
    const option = wrapper.findComponent(ElOption);
    expect(String(option.props('label'))).toMatch(
      /^\d{4}\/\d{2}\/\d{2}[ T\u202F]\d{2}:\d{2} · 最新已结束场次$/,
    );
  });

  it('下拉面板锁宽：el-select 带 fit-input-width，面板不随长概览选项撑到视口宽', async () => {
    api.liveSessionsApi.list.mockResolvedValue({
      data: { items: [makeSession(78, { title: '任意场次', ended: true })] },
    });

    const { wrapper } = await mountInKeepAlive();
    const select = wrapper.findComponent(ElSelect);
    expect(select.props('fitInputWidth')).toBe(true);
  });

  it('下拉选项两行制：有概览时第二行渲染备注/概览文本，无概览时只有一行', async () => {
    api.liveSessionsApi.list.mockResolvedValue({
      data: {
        items: [
          makeSession(78, {
            title: '有概览场',
            ended: true,
            notes: '运营备注',
            overview: '模型概览',
          }),
          makeSession(77, { title: '无概览场', ended: true }),
        ],
      },
    });

    const { wrapper } = await mountInKeepAlive();
    const options = wrapper.findAllComponents(ElOption);
    expect(options).toHaveLength(2);

    // 选项 slot 由 SessionSelectOption 承载（popper 未展开也持有 vnode）；
    // 两行渲染/无概览不渲染第二行的行为在组件自己的测试里覆盖
    const slotVnodesOf = (option: VueWrapper) =>
      ((option.vm.$slots.default as () => unknown[])?.() ?? []) as { props?: { item?: unknown } }[];
    const first = slotVnodesOf(options[0]);
    expect(
      first.some(v => (v.props?.item as { live_session_id?: number })?.live_session_id === 78),
    ).toBe(true);
    const second = slotVnodesOf(options[1]);
    expect(
      second.some(v => (v.props?.item as { live_session_id?: number })?.live_session_id === 77),
    ).toBe(true);
  });

  it('下拉面板 popper-class 在位（选项高度覆盖样式的挂载点）', async () => {
    api.liveSessionsApi.list.mockResolvedValue({
      data: { items: [makeSession(78, { ended: true })] },
    });

    const { wrapper } = await mountInKeepAlive();
    const select = wrapper.findComponent(ElSelect);
    expect(select.props('popperClass')).toBe('review-session-select-popper');
  });

  it('页头概览行：备注优先带「备注」小标', async () => {
    api.liveSessionsApi.list.mockResolvedValue({
      data: {
        items: [makeSession(78, { ended: true, notes: '手写备注', overview: '模型概览' })],
      },
    });

    const { wrapper } = await mountInKeepAlive();
    const line = wrapper.find('.review-head-overview');
    expect(line.exists()).toBe(true);
    expect(line.text()).toContain('手写备注');
    expect(line.find('.review-overview-chip').text()).toBe('备注');
    expect(line.text()).not.toContain('模型概览');
  });

  it('页头概览行：无备注时兜底显示模型概览，无小标', async () => {
    api.liveSessionsApi.list.mockResolvedValue({
      data: { items: [makeSession(78, { ended: true, overview: '模型概览' })] },
    });

    const { wrapper } = await mountInKeepAlive();
    const line = wrapper.find('.review-head-overview');
    expect(line.exists()).toBe(true);
    expect(line.text()).toContain('模型概览');
    expect(line.find('.review-overview-chip').exists()).toBe(false);
  });

  it('页头概览行：备注与概览双空时整行不显示', async () => {
    api.liveSessionsApi.list.mockResolvedValue({
      data: { items: [makeSession(78, { ended: true })] },
    });

    const { wrapper } = await mountInKeepAlive();
    expect(wrapper.find('.review-head-overview').exists()).toBe(false);
  });
});

describe('SessionReview 工具栏「刷新」按钮与错误提示', () => {
  it('点击「刷新」重拉列表与当前复盘数据，并在请求未完成前防重复点击', async () => {
    api.liveSessionsApi.list.mockResolvedValueOnce({
      data: { items: [makeSession(78, { title: '场次 78', ended: true })] },
    });

    const { wrapper } = await mountInKeepAlive();
    expect(api.liveSessionsApi.list).toHaveBeenCalledTimes(1);
    expect(api.reviewApi.get).toHaveBeenCalledTimes(1);

    let finishList!: () => void;
    api.liveSessionsApi.list.mockImplementationOnce(
      () =>
        new Promise(resolve => {
          finishList = () =>
            resolve({ data: { items: [makeSession(78, { title: '场次 78', ended: true })] } });
        }),
    );

    const refreshBtn = wrapper.find('.review-refresh-btn');
    await refreshBtn.trigger('click');
    await nextTick();
    // 加载态下连点第二次被拦截
    await refreshBtn.trigger('click');
    expect(api.liveSessionsApi.list).toHaveBeenCalledTimes(2);

    finishList();
    await flush();

    expect(api.reviewApi.get).toHaveBeenCalledTimes(2);
    expect(api.reviewApi.get).toHaveBeenLastCalledWith(78);
  });

  it('列表接口失败时经 getApiErrorMessage 展示错误提示，再次刷新成功后清空错误', async () => {
    api.liveSessionsApi.list
      .mockRejectedValueOnce({
        response: { data: { detail: '后端场次接口暂时不可用' } },
      })
      .mockResolvedValueOnce({
        data: { items: [makeSession(78, { title: '场次 78', ended: true })] },
      });

    const { wrapper } = await mountInKeepAlive();

    expect(wrapper.text()).toContain('后端场次接口暂时不可用');

    await wrapper.find('.review-refresh-btn').trigger('click');
    await flush();

    expect(wrapper.text()).not.toContain('后端场次接口暂时不可用');
    expect(api.reviewApi.get).toHaveBeenLastCalledWith(78);
  });
});
