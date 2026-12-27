// useLiveTimeline.ts 时间线内容合成的测试
//
// 覆盖：实时条目重建节流、暂停冻结、清空游标（事件 id + 思考行时间游标）、
// Agent 组过滤（room 组始终可见）、回看加载触发与失败提示、
// 回放放映挂起（browseDeferred 开关 getter 挂起不拉归档、翻假后补触发、
// 与切回看同批写入的竞态）、统一 entries 出口。

import { computed, effectScope, ref, type EffectScope, type Ref } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { liveSessionsApi } from '@/api';
import { ElMessage } from 'element-plus';
import { useEventsStore, useWebSocketStore } from '@/stores';
import { useLiveTimeline } from '@/views/live-console/useLiveTimeline';
import { makeEntry, type AgentGroup, type ShowEntry } from '@/utils/liveFeed';
import type { LiveSessionItem, WebSocketMessage, WsMessageType } from '@/types';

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
  ElMessageBox: { prompt: vi.fn() },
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

function thinkingRow(id: string, tsMs: number): ShowEntry {
  return makeEntry({ id, kind: 'thinking', tsMs, actor: '思考', text: id });
}

describe('useLiveTimeline', () => {
  let scope: EffectScope;
  let rawThinkingRows: Ref<ShowEntry[]>;
  /** 模拟真实注入形状：useThinkingStream.liveThinkingRows 已按游标自过滤 */
  let thinkingRows: Ref<ShowEntry[]>;
  let hiddenCursor: Ref<number>;
  let sessionMode: Ref<'live' | 'replay'>;
  let selectedSession: Ref<LiveSessionItem | null>;
  /** 来源过滤是注入态（生产接线在 useTimelineSources 持有共享份） */
  let agentFilter: Ref<'all' | AgentGroup>;

  beforeEach(() => {
    setActivePinia(createPinia());
    vi.useFakeTimers();
    useWebSocketStore();
    scope = effectScope();
    rawThinkingRows = ref([]);
    hiddenCursor = ref(0);
    thinkingRows = computed(() =>
      rawThinkingRows.value.filter(row => row.tsMs > hiddenCursor.value),
    );
    sessionMode = ref('live');
    selectedSession = ref(null);
    agentFilter = ref('all');
    timelineMock.mockResolvedValue({ data: { live_session_id: 1, items: [] } } as never);
    rundownExecutionMock.mockResolvedValue({ data: { segments: [] } } as never);
  });

  afterEach(() => {
    scope.stop();
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  function mount(browseDeferred?: () => boolean) {
    return scope.run(() =>
      useLiveTimeline({
        liveThinkingRows: thinkingRows,
        thinkingHiddenBeforeMs: hiddenCursor,
        sessionMode,
        selectedSession,
        agentFilter,
        browseDeferred,
      }),
    )!;
  }

  it('实时条目经节流重建：事件到达后 250ms 内落地', async () => {
    const composable = mount();
    const store = useEventsStore();
    store.events = [danmakuEvent('e1', 1000)];
    await vi.advanceTimersByTimeAsync(250);
    expect(composable.entries.value.some(entry => entry.kind === 'danmaku')).toBe(true);
  });

  it('暂停期不重建（冻结）；恢复后追平', async () => {
    const composable = mount();
    const store = useEventsStore();
    store.events = [danmakuEvent('e1', 1000)];
    await vi.advanceTimersByTimeAsync(250);
    const frozenCount = composable.entries.value.length;
    expect(frozenCount).toBeGreaterThan(0);

    composable.togglePause();
    store.events = [...store.events, danmakuEvent('e2', 2000)];
    await vi.advanceTimersByTimeAsync(500);
    expect(composable.entries.value.length).toBe(frozenCount);

    composable.togglePause();
    await vi.advanceTimersByTimeAsync(250);
    expect(composable.entries.value.length).toBe(frozenCount + 1);
  });

  it('归并封顶：事件+思考行合计超 MAX_ENTRIES 时限长保尾', async () => {
    const composable = mount();
    const store = useEventsStore();
    store.events = [danmakuEvent('e1', 0)];
    // 450 条思考行（ts 1..450），事件条目在 ts 0；归并共 451 条
    const rows: ShowEntry[] = [];
    for (let ts = 1; ts <= 450; ts += 1) {
      rows.push(thinkingRow(`think-${ts}`, ts));
    }
    rawThinkingRows.value = rows;
    await vi.advanceTimersByTimeAsync(250);
    expect(composable.entries.value).toHaveLength(400);
    // 保尾：最旧的 ts 0..50（事件 + 前 50 条思考行）被淘汰，首条为 ts 51
    expect(composable.entries.value[0].tsMs).toBe(51);
    expect(composable.entries.value[399].tsMs).toBe(450);
  });

  it('clearTimeline：事件按 id 隐藏、思考行按时间游标隐藏，新事件仍会进入', async () => {
    const composable = mount();
    const store = useEventsStore();
    store.events = [danmakuEvent('e1', 1000)];
    await vi.advanceTimersByTimeAsync(250);
    expect(composable.entries.value.length).toBeGreaterThan(0);

    rawThinkingRows.value = [thinkingRow('think-1', 5000)];
    composable.clearTimeline();
    expect(composable.entries.value).toHaveLength(0);
    expect(hiddenCursor.value).toBe(5000);

    // 清空后新事件不带走旧 id，照常入列
    store.events = [...store.events, danmakuEvent('e2', 6000)];
    await vi.advanceTimersByTimeAsync(250);
    expect(composable.entries.value.some(entry => entry.id === 'e2')).toBe(true);
  });

  it('agent 过滤：只影响 Agent 组卡片，观众消息（room 组）始终可见', async () => {
    const composable = mount();
    const store = useEventsStore();
    store.events = [
      danmakuEvent('e1', 1000),
      event('e2', 'streamer.stage', 2000, { stage: 'planning', agent_state: 'running' }),
    ];
    await vi.advanceTimersByTimeAsync(250);
    expect(composable.entries.value.length).toBe(2);

    composable.handleAgentChip('game', true);
    const filtered = composable.entries.value;
    expect(filtered.some(entry => entry.kind === 'danmaku')).toBe(true);
    expect(filtered.some(entry => entry.kind === 'stage')).toBe(false);
  });

  it('回看模式：选中历史场次即拉取 REST 时间线；失败提示并清空', async () => {
    const composable = mount();
    const replayItem: LiveSessionItem = {
      live_session_id: 5,
      source: 'manual',
      kind: 'live',
      title: '回看场',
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
    timelineMock.mockResolvedValueOnce({
      data: {
        live_session_id: 5,
        items: [{ kind: 'danmaku', ts_ms: 100, user_name: '小明', content: '回放弹幕' }],
      },
    } as never);
    sessionMode.value = 'replay';
    selectedSession.value = replayItem;
    await vi.advanceTimersByTimeAsync(0);
    expect(timelineMock).toHaveBeenCalledWith(5);
    expect(composable.entries.value).toHaveLength(1);
    expect(composable.entries.value[0]).toMatchObject({ kind: 'danmaku', text: '回放弹幕' });

    timelineMock.mockRejectedValueOnce(new Error('gone'));
    selectedSession.value = { ...replayItem, live_session_id: 6 };
    await vi.advanceTimersByTimeAsync(0);
    expect(ElMessage.error).toHaveBeenCalledWith('gone');
    expect(composable.entries.value).toEqual([]);
  });

  it('回看加载环节执行事实：环节名与起止时刻透出给分节头', async () => {
    const composable = mount();
    const replayItem: LiveSessionItem = {
      live_session_id: 7,
      source: 'manual',
      kind: 'live',
      title: '回看场',
      room_id: 'room',
      platform: 'simulator',
      started_at_ms: 1,
      ended_at_ms: 2,
      message_count: 0,
      is_active: false,
      notes: null,
      settled_at_ms: null,
      settle_attempts: 0,
      reviewed_at_ms: null,
      overview: null,
      state: 'settled',
      settle_failure: null,
    };
    rundownExecutionMock.mockResolvedValueOnce({
      data: {
        segments: [
          { seg_id: 's1', seg_title: '开场交代', entered_at_ms: 100, left_at_ms: 900 },
          { seg_id: 's2', seg_title: '打怪', entered_at_ms: 900, left_at_ms: null },
        ],
      },
    } as never);
    sessionMode.value = 'replay';
    selectedSession.value = replayItem;
    await vi.advanceTimersByTimeAsync(0);

    expect(rundownExecutionMock).toHaveBeenCalledWith(7);
    expect(composable.replaySegmentBoundaries.value).toEqual([
      { title: '开场交代', startMs: 100, endMs: 900 },
      { title: '打怪', startMs: 900, endMs: null },
    ]);
  });

  it('环节执行事实接口失败时降级为空边界，不影响时间线加载', async () => {
    const composable = mount();
    const replayItem: LiveSessionItem = {
      live_session_id: 8,
      source: 'manual',
      kind: 'live',
      title: '回看场',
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
    rundownExecutionMock.mockRejectedValueOnce(new Error('down'));
    timelineMock.mockResolvedValueOnce({
      data: {
        live_session_id: 8,
        items: [{ kind: 'danmaku', ts_ms: 100, user_name: '小明', content: '回放弹幕' }],
      },
    } as never);
    sessionMode.value = 'replay';
    selectedSession.value = replayItem;
    await vi.advanceTimersByTimeAsync(0);

    expect(composable.replaySegmentBoundaries.value).toEqual([]);
    expect(composable.entries.value).toHaveLength(1);
  });

  it('回放放映挂起：开关先置真再切回看模式不拉归档，翻假后补触发', async () => {
    const browseDeferred = ref(false);
    const composable = mount(() => browseDeferred.value);
    // 只填组合式关心的字段（加载触发只读 live_session_id）
    const replayItem = { live_session_id: 9 } as unknown as LiveSessionItem;
    timelineMock.mockResolvedValueOnce({
      data: {
        live_session_id: 9,
        items: [{ kind: 'danmaku', ts_ms: 100, user_name: '小明', content: '回放弹幕' }],
      },
    } as never);

    browseDeferred.value = true;
    sessionMode.value = 'replay';
    selectedSession.value = replayItem;
    await vi.advanceTimersByTimeAsync(0);
    // 放映挂起期间：回看归档不拉（放映状态机自己拉全量，避免同场两轮请求）
    expect(timelineMock).not.toHaveBeenCalled();
    expect(composable.entries.value).toEqual([]);

    browseDeferred.value = false;
    await vi.advanceTimersByTimeAsync(0);
    // 退出放映：挂起翻假，watch 补触发加载，落回看视图
    expect(timelineMock).toHaveBeenCalledTimes(1);
    expect(timelineMock).toHaveBeenCalledWith(9);
    expect(composable.entries.value).toHaveLength(1);
  });

  it('放映挂起与切回看同批写入：watch 派发时现读开关，不拉归档，翻假后补触发一次', async () => {
    const browseDeferred = ref(false);
    const composable = mount(() => browseDeferred.value);
    const replayItem = { live_session_id: 9 } as unknown as LiveSessionItem;
    timelineMock.mockResolvedValueOnce({
      data: {
        live_session_id: 9,
        items: [{ kind: 'danmaku', ts_ms: 100, user_name: '小明', content: '回放弹幕' }],
      },
    } as never);

    // 竞态回归：三个写入发生在同一同步批（enterReplay 的 selectSession 与
    // startReplay 同步段正是这个形态）。开关 getter 在 watch 派发时现读，
    // 读到的已是挂起真值，不发回看首页请求（若接线是先建的 ref 转发值，
    // 加载 watch 会按创建序先读到旧值发出请求）
    sessionMode.value = 'replay';
    selectedSession.value = replayItem;
    browseDeferred.value = true;
    await vi.advanceTimersByTimeAsync(0);
    expect(timelineMock).not.toHaveBeenCalled();
    expect(composable.entries.value).toEqual([]);

    browseDeferred.value = false;
    await vi.advanceTimersByTimeAsync(0);
    expect(timelineMock).toHaveBeenCalledTimes(1);
    expect(timelineMock).toHaveBeenCalledWith(9);
    expect(composable.entries.value).toHaveLength(1);
  });
});
