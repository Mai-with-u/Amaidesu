// useTimelineSources.ts 时间线模式感知数据源的测试
//
// 覆盖：三态分派（实时读事件缓冲 / 回看读归档 / 放映按游标前缀截断）、
// 放映优先于场次模式、放映挂起接线（进入放映与切回看同批写入不重复拉
// 归档，退出放映补触发）、会话主键与环节边界随三态取源。
//
// 组合式内注册了 keep-alive 生命周期（回放失活停表），脱离组件上下文挂载
// 会丢激活态语义，按 useClips.test.ts 的形态挂在 KeepAlive 内验证。

// @vitest-environment happy-dom
/* eslint-disable vue/one-component-per-file -- 测试需要 KeepAlive 宿主与消费组件 */
import { computed, defineComponent, h, KeepAlive, ref, type Ref } from 'vue';
import { mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { liveSessionsApi } from '@/api';
import { useEventsStore, useWebSocketStore } from '@/stores';
import { useTimelineSources } from '@/views/live-console/useTimelineSources';
import type { ShowEntry } from '@/utils/liveFeed';
import type {
  LiveSessionItem,
  SessionTimelineItem,
  WebSocketMessage,
  WsMessageType,
} from '@/types';

vi.mock('@/api/websocket', () => ({
  wsClient: {
    onConnect: vi.fn(),
    onDisconnect: vi.fn(),
    onMessage: vi.fn(),
    subscribe: vi.fn(),
    unsubscribe: vi.fn(),
    connect: vi.fn().mockResolvedValue(undefined),
    disconnect: vi.fn(),
    isConnected: vi.fn(() => false),
  },
}));

vi.mock('@/api', async importOriginal => ({
  ...(await importOriginal<object>()),
  liveSessionsApi: {
    list: vi.fn(),
    open: vi.fn(),
    close: vi.fn(),
    remove: vi.fn(),
    timeline: vi.fn(),
    rundownExecution: vi.fn(),
  },
}));

vi.mock('element-plus', () => ({
  ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
  ElMessageBox: { prompt: vi.fn(), confirm: vi.fn() },
}));

const timelineMock = vi.mocked(liveSessionsApi.timeline);
const rundownExecutionMock = vi.mocked(liveSessionsApi.rundownExecution);

function event(
  id: string,
  type: string,
  tsMs: number,
  data: Record<string, unknown> = {},
): WebSocketMessage & { id: string } {
  return { id, type: type as WsMessageType, timestamp_ms: tsMs, data };
}

function danmakuEvent(
  id: string,
  tsMs: number,
  content = 'hello',
): WebSocketMessage & { id: string } {
  return event(id, 'room.message', tsMs, {
    message_type: 'danmaku',
    content,
    user: { nickname: '观众' },
  });
}

function danmakuItem(tsMs: number, content: string): SessionTimelineItem {
  return { kind: 'danmaku', ts_ms: tsMs, user_name: '观众', content };
}

/** kind=event 的归档条目：任务事实的取源数据（实时侧同形状载荷走 WebSocketMessage） */
function taskChangedItem(tsMs: number, taskId: string, status: string): SessionTimelineItem {
  return {
    kind: 'event',
    ts_ms: tsMs,
    event_type: 'task.changed',
    data: { task_id: taskId, status },
  };
}

function timelineResponse(items: SessionTimelineItem[]): never {
  // 仅 data 参与断言与消费，AxiosResponse 其余字段与本测试无关（同 useLiveTimeline.test.ts 的 as never 口径）
  return {
    data: { live_session_id: 7, items, has_more: false, events_pruned: false },
  } as never;
}

function sessionItem(id: number): LiveSessionItem {
  return {
    live_session_id: id,
    source: 'manual',
    kind: 'live',
    title: '测试场次',
    room_id: 'room',
    platform: 'simulator',
    started_at_ms: 1,
    ended_at_ms: 2,
    message_count: 1,
    is_active: false,
    notes: null,
    settled_at_ms: null,
    settle_attempts: 0,
    reviewed_at_ms: null,
    overview: null,
    state: 'settled',
    settle_failure: null,
  };
}

describe('useTimelineSources', () => {
  let wrapper: VueWrapper | null = null;
  let rawThinkingRows: Ref<ShowEntry[]>;
  /** 模拟真实注入形状：useThinkingStream.liveThinkingRows 已按游标自过滤 */
  let thinkingRows: Ref<ShowEntry[]>;
  let hiddenCursor: Ref<number>;
  let sessionMode: Ref<'live' | 'replay'>;
  let selectedSession: Ref<LiveSessionItem | null>;
  let activeSessionId: Ref<number | null>;

  beforeEach(() => {
    setActivePinia(createPinia());
    vi.useFakeTimers();
    useWebSocketStore();
    rawThinkingRows = ref([]);
    hiddenCursor = ref(0);
    thinkingRows = computed(() =>
      rawThinkingRows.value.filter(row => row.tsMs > hiddenCursor.value),
    );
    sessionMode = ref('live');
    selectedSession = ref(null);
    activeSessionId = ref(null);
    timelineMock.mockReset();
    rundownExecutionMock.mockReset();
    rundownExecutionMock.mockResolvedValue({ data: { segments: [] } } as never);
  });

  afterEach(() => {
    wrapper?.unmount();
    wrapper = null;
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  /** 在 KeepAlive 内挂载消费组件（生命周期语义与生产一致），取数据源实例 */
  function mountSources(): ReturnType<typeof useTimelineSources> {
    let api!: ReturnType<typeof useTimelineSources>;
    const Consumer = defineComponent({
      setup() {
        api = useTimelineSources({
          liveThinkingRows: thinkingRows,
          thinkingHiddenBeforeMs: hiddenCursor,
          sessionMode,
          selectedSession,
          activeSessionId,
        });
        return () => h('div');
      },
    });
    const Host = defineComponent({
      setup() {
        return () => h(KeepAlive, () => h(Consumer));
      },
    });
    wrapper = mount(Host);
    return api;
  }

  it('实时态：条目读事件缓冲、任务事实读实时事件、无环节边界、会话主键取进行中场次', async () => {
    activeSessionId.value = 3;
    const sources = mountSources();
    const store = useEventsStore();
    store.events = [
      danmakuEvent('e1', 1000),
      event('e2', 'task.changed', 1200, { task_id: 't1', status: 'accepted' }),
      event('e3', 'task.changed', 2000, { task_id: 't1', status: 'succeeded' }),
    ];
    await vi.advanceTimersByTimeAsync(250);
    expect(sources.mode.value).toBe('live');
    expect(sources.displayEntries.value.some(entry => entry.kind === 'danmaku')).toBe(true);
    expect(sources.taskFacts.value).toEqual([
      { taskId: 't1', status: 'accepted', tsMs: 1200 },
      { taskId: 't1', status: 'succeeded', tsMs: 2000 },
    ]);
    expect(sources.laneBoundaries.value).toBeUndefined();
    expect(sources.searchSessionId.value).toBe(3);
    expect(sources.rundownSessionId.value).toBe(3);
  });

  it('回看态：条目读该场归档、任务事实读归档原始明细、边界按场次查、会话主键取所选场次', async () => {
    const sources = mountSources();
    timelineMock.mockResolvedValueOnce(
      timelineResponse([danmakuItem(1000, '一'), taskChangedItem(1200, 't1', 'accepted')]),
    );
    rundownExecutionMock.mockResolvedValueOnce({
      data: {
        segments: [{ seg_id: 's1', seg_title: '开场', entered_at_ms: 500, left_at_ms: 1500 }],
      },
    } as never);
    sessionMode.value = 'replay';
    selectedSession.value = sessionItem(5);
    await vi.advanceTimersByTimeAsync(0);
    expect(sources.mode.value).toBe('browse');
    expect(sources.displayEntries.value.map(entry => entry.text)).toContain('一');
    // 回看没有放映游标：任务事实取整场原始明细，不按前缀截断
    expect(sources.taskFacts.value).toEqual([{ taskId: 't1', status: 'accepted', tsMs: 1200 }]);
    expect(sources.laneBoundaries.value).toEqual([{ title: '开场', startMs: 500, endMs: 1500 }]);
    expect(sources.searchSessionId.value).toBe(5);
    expect(sources.rundownSessionId.value).toBe(5);
  });

  it('放映态：条目、任务事实、环节边界都按游标前缀截断，随步进推进', async () => {
    const sources = mountSources();
    timelineMock.mockResolvedValue(
      timelineResponse([
        danmakuItem(1000, '一'),
        taskChangedItem(1200, 't1', 'accepted'),
        danmakuItem(2000, '二'),
        taskChangedItem(2800, 't1', 'succeeded'),
        danmakuItem(3000, '三'),
      ]),
    );
    rundownExecutionMock.mockResolvedValue({
      data: {
        segments: [
          { seg_id: 's1', seg_title: '开场', entered_at_ms: 500, left_at_ms: 1500 },
          { seg_id: 's2', seg_title: '正题', entered_at_ms: 1500, left_at_ms: null },
        ],
      },
    } as never);
    await sources.start(sessionItem(7));
    expect(sources.mode.value).toBe('showing');
    // 游标在第 1 条（ts 1000）：只可见第一条弹幕，任务事实为空，边界只含已进入的环节
    expect(sources.displayEntries.value.map(entry => entry.text)).toEqual(['一']);
    expect(sources.taskFacts.value).toEqual([]);
    expect(sources.laneBoundaries.value).toEqual([{ title: '开场', startMs: 500, endMs: 1500 }]);

    sources.stepForward();
    expect(sources.cursorTsMs.value).toBe(2000);
    expect(sources.taskFacts.value).toEqual([{ taskId: 't1', status: 'accepted', tsMs: 1200 }]);
    expect(sources.displayEntries.value.map(entry => entry.text)).toEqual(['一', '二']);

    sources.stepForward();
    expect(sources.cursorTsMs.value).toBe(3000);
    // 游标后的受理/终态对不提前出现；游标追上后区间完整
    expect(sources.taskFacts.value).toEqual([
      { taskId: 't1', status: 'accepted', tsMs: 1200 },
      { taskId: 't1', status: 'succeeded', tsMs: 2800 },
    ]);
    expect(sources.laneBoundaries.value).toEqual([
      { title: '开场', startMs: 500, endMs: 1500 },
      { title: '正题', startMs: 1500, endMs: null },
    ]);
    // 放映态可检索场次指向回放场次；环节横幅不随放映特判（沿用场次模式口径）
    expect(sources.searchSessionId.value).toBe(7);
    expect(sources.rundownSessionId.value).toBeNull();
  });

  it('放映优先于场次模式：放映期间改选场次只动场次模式，数据仍按放映态取', async () => {
    const sources = mountSources();
    timelineMock.mockResolvedValue(timelineResponse([danmakuItem(1000, '一')]));
    const item = sessionItem(7);
    sessionMode.value = 'replay';
    selectedSession.value = item;
    await sources.start(item);

    sessionMode.value = 'live';
    selectedSession.value = null;
    expect(sources.mode.value).toBe('showing');
    expect(sources.displayEntries.value.map(entry => entry.text)).toEqual(['一']);

    sources.exit();
    expect(sources.mode.value).toBe('live');
    expect(sources.displayEntries.value).toEqual([]);
  });

  it('放映挂起接线：进入放映与切回看同批写入不重复拉归档，退出放映后补触发', async () => {
    const sources = mountSources();
    timelineMock.mockResolvedValue(timelineResponse([danmakuItem(1000, '一')]));
    const item = sessionItem(9);
    // 复刻页面入口 enterReplay 的写入批：selectSession（切回看 + 选中场次）与 startReplay 同批
    sessionMode.value = 'replay';
    selectedSession.value = item;
    await sources.start(item);
    // 放映状态机拉全量归档；回看加载被挂起开关拦住，不发同场第二笔
    expect(timelineMock).toHaveBeenCalledTimes(1);
    expect(sources.displayEntries.value.map(entry => entry.text)).toEqual(['一']);

    sources.exit();
    await vi.advanceTimersByTimeAsync(0);
    // 退出放映：挂起翻假，回看加载补触发，落回看视图
    expect(timelineMock).toHaveBeenCalledTimes(2);
    expect(sources.mode.value).toBe('browse');
    expect(sources.displayEntries.value.map(entry => entry.text)).toEqual(['一']);
  });
});
