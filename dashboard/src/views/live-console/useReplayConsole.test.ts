// @vitest-environment happy-dom
// useReplayConsole.ts 回放周边页面体验的测试：错过计数快照（进入回放取缓冲长度、
// 退出归零）、回放位置深链还原的时序（游标时刻先取后 await：startReplay 载入
// 期间 URL 回写钩子删掉 rpt 也不丢跳转目标）与返回值（命中=true 已进回放、
// rp 缺失或没命中可回放场次=false）、退出确认流程。

import { defineComponent, h, nextTick, reactive, ref, type Component, type Ref } from 'vue';
import { mount, type VueWrapper } from '@vue/test-utils';
import { vi, describe, expect, it, beforeEach, afterEach } from 'vitest';

import { useReplayConsole } from '@/views/live-console/useReplayConsole';
import type { LiveSessionItem } from '@/types';

// 事件缓冲与路由都是页面级依赖：就地给最小桩（只读 events.length 与 query/replace）。
// 缓冲数组必须是响应式的：错过量是 computed，读的是 length，非响应式数组不会触发重算
const eventsStub = reactive<Array<{ type: string }>>([]);
const routeStub: { query: Record<string, string> } = { query: {} };
const replaceSpy = vi.fn();

vi.mock('@/stores', () => ({
  useEventsStore: () => ({ events: eventsStub }),
}));

vi.mock('vue-router', () => ({
  useRoute: () => routeStub,
  useRouter: () => ({ replace: replaceSpy }),
}));

vi.mock('@/utils/confirmAction', () => ({
  confirmAction: vi.fn(),
}));

vi.mock('element-plus', () => ({
  ElMessage: { info: vi.fn(), error: vi.fn(), success: vi.fn() },
}));

import { confirmAction } from '@/utils/confirmAction';
import { ElMessage } from 'element-plus';

function session(id: number, isActive = false): LiveSessionItem {
  // 只填组合式关心的字段，其余按类型缺省（深链与计数逻辑不读它们）
  return {
    live_session_id: id,
    title: `场次${id}`,
    is_active: isActive,
  } as unknown as LiveSessionItem;
}

interface Exposed {
  bufferedCount: Ref<number>;
  announcement: Ref<string>;
  exitReplay: () => Promise<void>;
  restoreReplayFromQuery: () => Promise<boolean>;
}

function makeHost(
  options: Parameters<typeof useReplayConsole>[0],
  out: Partial<Exposed>,
): Component {
  return defineComponent({
    setup() {
      Object.assign(out, useReplayConsole(options));
      return () => h('div');
    },
  });
}

describe('useReplayConsole', () => {
  let wrapper: VueWrapper | null = null;
  let out: Partial<Exposed>;

  beforeEach(() => {
    vi.clearAllMocks();
    eventsStub.length = 0;
    routeStub.query = {};
    out = {};
  });

  afterEach(() => {
    wrapper?.unmount();
    wrapper = null;
  });

  function mountWith(
    overrides: Partial<Parameters<typeof useReplayConsole>[0]> = {},
  ): Partial<Exposed> {
    const replayActive = overrides.replayActive ?? ref(false);
    const sessions = overrides.sessions ?? ref([session(5)]);
    const options: Parameters<typeof useReplayConsole>[0] = {
      replayActive,
      replaySession: overrides.replaySession ?? ref(null),
      replayCursorTsMs: overrides.replayCursorTsMs ?? ref(null),
      sessionMode: overrides.sessionMode ?? ref('live'),
      sessions,
      sessionTitle: item => (item ? `回放 · ${item.title}` : ''),
      startReplay: overrides.startReplay ?? vi.fn().mockResolvedValue(undefined),
      exitReplayState: overrides.exitReplayState ?? vi.fn(),
      jumpToTime: overrides.jumpToTime ?? vi.fn(),
      ...overrides,
    };
    wrapper = mount(makeHost(options, out));
    return out;
  }

  it('进入回放时快照事件缓冲长度，错过量随缓冲增长，退出后归零', async () => {
    eventsStub.push({ type: 'a' }, { type: 'b' }, { type: 'c' }, { type: 'd' }, { type: 'e' });
    const replayActive = ref(false);
    const api = mountWith({ replayActive });
    expect(api.bufferedCount!.value).toBe(0);

    replayActive.value = true;
    await nextTick();
    // 快照在进入回放那一刻取：此前缓冲的 5 条不计错过
    expect(api.bufferedCount!.value).toBe(0);

    eventsStub.push({ type: 'f' }, { type: 'g' });
    await nextTick();
    expect(api.bufferedCount!.value).toBe(2);

    replayActive.value = false;
    await nextTick();
    expect(api.bufferedCount!.value).toBe(0);
  });

  it('读屏播报随回放态切换，带场次标题', async () => {
    const replayActive = ref(false);
    const replaySession = ref<LiveSessionItem | null>(null);
    const api = mountWith({ replayActive, replaySession });

    replaySession.value = session(5);
    replayActive.value = true;
    await nextTick();
    expect(api.announcement!.value).toBe('进入回放：回放 · 场次5');

    replayActive.value = false;
    await nextTick();
    expect(api.announcement!.value).toBe('已退出回放');
  });

  it('深链还原时游标时刻在 await 之前取：载归档期间被删的 rpt 不丢跳转目标', async () => {
    // 复现竞态现场：startReplay 载入归档期间游标为空，URL 回写钩子把 rpt 删掉
    routeStub.query = { rp: '5', rpt: '12345' };
    const order: string[] = [];
    const startReplay = vi.fn().mockImplementation(async () => {
      order.push('startReplay:begin');
      delete routeStub.query.rpt;
      order.push('startReplay:end');
    });
    const jumpToTime = vi.fn(ts => order.push(`jumpToTime:${ts}`));

    const restored = await mountWith({ startReplay, jumpToTime }).restoreReplayFromQuery!();

    // 命中可回放场次：已进入回放（含选中场次）
    expect(restored).toBe(true);
    expect(startReplay).toHaveBeenCalledTimes(1);
    expect(startReplay.mock.calls[0]![0]!.live_session_id).toBe(5);
    // 跳转仍发生且带原时刻（不因 query 被清而丢失），并发生在载入完成之后
    expect(jumpToTime).toHaveBeenCalledTimes(1);
    expect(jumpToTime).toHaveBeenCalledWith(12_345);
    expect(order).toEqual(['startReplay:begin', 'startReplay:end', 'jumpToTime:12345']);
  });

  it('无效深链不进回放返回 false：rp 缺失、指向不存在场次或进行中场次都不调 startReplay', async () => {
    const startReplay = vi.fn().mockResolvedValue(undefined);

    routeStub.query = { rp: 'abc' };
    expect(await mountWith({ startReplay }).restoreReplayFromQuery!()).toBe(false);
    expect(startReplay).not.toHaveBeenCalled();

    // rp 指向列表里不存在的场次
    routeStub.query = { rp: '99' };
    expect(await mountWith({ startReplay }).restoreReplayFromQuery!()).toBe(false);
    expect(startReplay).not.toHaveBeenCalled();

    routeStub.query = { rp: '5' };
    expect(
      await mountWith({
        startReplay,
        sessions: ref([session(5, true)]),
      }).restoreReplayFromQuery!(),
    ).toBe(false);
    expect(startReplay).not.toHaveBeenCalled();
  });

  it('深链命中可回放场次：返回 true 且 startReplay 收到目标场次', async () => {
    routeStub.query = { rp: '5', rpt: '3000' };
    const startReplay = vi.fn().mockResolvedValue(undefined);
    const jumpToTime = vi.fn();

    const restored = await mountWith({
      startReplay,
      jumpToTime,
      sessions: ref([session(5), session(6, true)]),
    }).restoreReplayFromQuery!();

    expect(restored).toBe(true);
    expect(startReplay).toHaveBeenCalledTimes(1);
    expect(startReplay.mock.calls[0]![0]!.live_session_id).toBe(5);
    expect(jumpToTime).toHaveBeenCalledWith(3_000);
  });

  it('退出回放：确认通过才退状态机，有错过量时提示它们的位置', async () => {
    vi.mocked(confirmAction).mockResolvedValue(true);
    eventsStub.push({ type: 'a' });
    const replayActive = ref(false);
    const exitReplayState = vi.fn();
    const api = mountWith({ replayActive, exitReplayState });

    replayActive.value = true;
    await nextTick();
    eventsStub.push({ type: 'b' }, { type: 'c' });

    await api.exitReplay!();
    expect(exitReplayState).toHaveBeenCalledTimes(1);
    expect(vi.mocked(ElMessage.info)).toHaveBeenCalledWith(
      '已退出回放，缓冲中的 2 条实时事件在切回实时流后可见',
    );

    // 拒绝确认则停在回放态
    vi.mocked(confirmAction).mockResolvedValue(false);
    await api.exitReplay!();
    expect(exitReplayState).toHaveBeenCalledTimes(1);
  });
});
