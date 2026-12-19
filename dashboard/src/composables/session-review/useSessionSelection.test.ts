// @vitest-environment happy-dom
// useSessionSelection 的测试：选场器选项文案与下拉搜索过滤
//
// 状态机行为（默认选中、深链、keep-alive 刷新、换班）在页面级测试
// views/SessionReview.test.ts 覆盖；这里只锁选项拼装与过滤两块纯逻辑：
// 选项第一行开播时间（定长到分）在前、标题在后（彩排/进行中标注保留），
// 下拉搜索按 时间 + 标题 + 备注/概览 文本匹配。

import { flushPromises, mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, h, ref } from 'vue';

import { liveSessionsApi } from '@/api';
import type { LiveSessionItem } from '@/types';
import { useSessionSelection } from './useSessionSelection';

vi.mock('@/api', () => ({
  liveSessionsApi: { list: vi.fn(), rundownExecution: vi.fn() },
}));

vi.mock('vue-router', () => ({
  useRoute: () => ({ query: {} }),
}));

const listMock = vi.mocked(liveSessionsApi.list);

function makeSession(
  id: number,
  options: {
    title?: string;
    kind?: 'live' | 'rehearsal';
    ended?: boolean;
    notes?: string | null;
    overview?: string | null;
  } = {},
): LiveSessionItem {
  const startedAt = 1_700_000_000_000 + id * 3_600_000;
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

type Selection = ReturnType<typeof useSessionSelection>;

/** 挂一个宿主组件承载组合式（onMounted 里的列表装载），返回组合式返回值 */
async function mountSelection(items: LiveSessionItem[]): Promise<Selection> {
  listMock.mockResolvedValue({ data: { items } } as never);
  let selection!: Selection;
  const host = defineComponent({
    setup() {
      selection = useSessionSelection({ errorMessage: ref('') });
      return () => h('div');
    },
  });
  const wrapper = mount(host);
  await flushPromises();
  wrapper.unmount();
  return selection;
}

beforeEach(() => {
  vi.resetAllMocks();
});

describe('useSessionSelection 选项文案', () => {
  it('第一行开播时间在前（定长到分）、标题在后，时长列各选项对齐', async () => {
    const { sessionLabel } = await mountSelection([makeSession(77)]);
    const label = sessionLabel(makeSession(77));
    // 开播时间定长 yyyy/MM/dd HH:mm 打头，保证多行选项的时间列参差问题不再出现
    expect(label).toMatch(/^\d{4}\/\d{2}\/\d{2}[ T\u202F]\d{2}:\d{2} · 第 77 场$/);
  });

  it.each([
    { kind: 'rehearsal' as const, marker: '彩排 · ' },
    { kind: 'live' as const, marker: '' },
  ])('彩排标注保留在标题前（kind=$kind）', async ({ kind, marker }) => {
    const { sessionLabel } = await mountSelection([makeSession(77, { kind })]);
    const label = sessionLabel(makeSession(77, { kind }));
    expect(label).toMatch(
      new RegExp(`^\\d{4}/\\d{2}/\\d{2}[ T\\u202F]\\d{2}:\\d{2} · ${marker}第 77 场$`),
    );
  });

  it('进行中场次带（进行中）标注，仍在标题附近', async () => {
    const { sessionLabel } = await mountSelection([makeSession(78, { ended: false })]);
    const label = sessionLabel(makeSession(78, { ended: false }));
    expect(label).toMatch(/^\d{4}\/\d{2}\/\d{2}[ T\u202F]\d{2}:\d{2} · 第 78 场（进行中）$/);
  });
});

describe('useSessionSelection 选项概览行取值', () => {
  it('备注优先于模型概览；双空为空串（该行不渲染）', async () => {
    const { sessionOverviewText } = await mountSelection([
      makeSession(77, { notes: '手写备注', overview: '模型概览' }),
      makeSession(76, { overview: '模型概览' }),
      makeSession(75),
    ]);
    expect(sessionOverviewText(makeSession(77, { notes: '手写备注', overview: '模型概览' }))).toBe(
      '手写备注',
    );
    expect(sessionOverviewText(makeSession(76, { overview: '模型概览' }))).toBe('模型概览');
    expect(sessionOverviewText(makeSession(75))).toBe('');
  });
});

describe('useSessionSelection 下拉搜索过滤', () => {
  it('按标题匹配', async () => {
    const { filteredSessions, filterSessions } = await mountSelection([
      makeSession(77, { title: '周年庆' }),
      makeSession(76, { title: '日常闲聊' }),
    ]);
    filterSessions('周年');
    expect(filteredSessions.value.map(item => item.live_session_id)).toEqual([77]);
  });

  it('按备注/概览文本匹配（标题不含关键词也能命中）', async () => {
    const { filteredSessions, filterSessions } = await mountSelection([
      makeSession(77, { title: '日常闲聊', overview: '挑战游戏副本' }),
      makeSession(76, { title: '日常闲聊' }),
    ]);
    filterSessions('副本');
    expect(filteredSessions.value.map(item => item.live_session_id)).toEqual([77]);
  });

  it('按开播时间匹配（定长时间段可作搜索入口）', async () => {
    const { filteredSessions, filterSessions } = await mountSelection([
      makeSession(77, { title: '甲' }),
      makeSession(76, { title: '乙' }),
    ]);
    // 1_700_000_000_000 均落在 2023 年：按年份搜，两场的开播时间都应命中
    filterSessions('2023');
    expect(filteredSessions.value.length).toBe(2);
    filterSessions('');
    expect(filteredSessions.value.length).toBe(2);
  });

  it('空白关键词（含下拉打开时的重置）展示全部', async () => {
    const { filteredSessions, filterSessions } = await mountSelection([
      makeSession(77),
      makeSession(76),
    ]);
    filterSessions('第 77');
    expect(filteredSessions.value.length).toBe(1);
    filterSessions('   ');
    expect(filteredSessions.value.length).toBe(2);
  });
});
