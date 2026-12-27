/**
 * useClipSessionOpening（切场事务）测试：两层验证。
 *
 * - 编排层：纯 mock 依赖，锁「关预览 → 清核对工作态 → 三路并行打开」的顺序
 *   与实参（顺序是本模块的实现细节，也是它存在的理由）。
 * - 行为层：真实子域组合式（useClipSessions/useClipSegments/useClipPreview/
 *   useSessionRecords）+ mock 的 api，验证换场后无预览、无播放头、核对工作态
 *   已清，以及三路各自的切场竞态守卫生效（慢的旧场响应不得覆盖新场）。
 */
// @vitest-environment happy-dom
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { defineComponent, h, KeepAlive } from 'vue';
import { mount } from '@vue/test-utils';

const mocks = vi.hoisted(() => ({
  clipsApi: {
    listSessions: vi.fn(),
    listRecordings: vi.fn(),
    listSegments: vi.fn(),
    sessionDensity: vi.fn(),
    select: vi.fn(),
    createSegment: vi.fn(),
    updateSegment: vi.fn(),
    deleteSegment: vi.fn(),
    cut: vi.fn(),
    mergeSegment: vi.fn(),
    getConfig: vi.fn(),
    saveConfig: vi.fn(),
    assignRecording: vi.fn(),
    detachRecording: vi.fn(),
    restoreRecording: vi.fn(),
    recordingsCatalog: vi.fn(),
    previewStatus: vi.fn(),
    preparePreviews: vi.fn(),
    revealOutput: vi.fn(),
    creationTime: vi.fn(),
    renameRecording: vi.fn(),
  },
  liveSessionsApi: { timeline: vi.fn(), search: vi.fn() },
  ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}));

vi.mock('@/api/clips', () => ({ clipsApi: mocks.clipsApi }));
vi.mock('@/api', () => ({ liveSessionsApi: mocks.liveSessionsApi }));
vi.mock('element-plus', () => ({ ElMessage: mocks.ElMessage }));
// websocket store 构造会 new WebSocketClient（依赖 window），node 环境下用替身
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

import { useClipSessionOpening } from '@/composables/useClipSessionOpening';
import { useClipSessions } from '@/composables/useClipSessions';
import { useClipSegments } from '@/composables/useClipSegments';
import { useClipPreview } from '@/composables/useClipPreview';
import { useSessionRecords } from '@/composables/useSessionRecords';

function ok<T>(data: T) {
  return Promise.resolve({ data });
}

function recordingsOf(sessionId: number) {
  return {
    live_session_id: sessionId,
    files: [{ path: `E:/rec/s${sessionId}.mkv`, file_name: `s${sessionId}.mkv` }],
    detached_files: [],
    unmatched_files: [],
  };
}

function segmentsOf(sessionId: number) {
  return { live_session_id: sessionId, segments: [{ id: sessionId, status: 'suggested' }] };
}

function timelinePage(sessionId: number) {
  return {
    data: {
      live_session_id: sessionId,
      has_more: false,
      events_pruned: false,
      items: [{ kind: 'danmaku', ts_ms: 5000, user_name: 'x', content: 'c' }],
    },
  };
}

beforeEach(() => {
  setActivePinia(createPinia());
  vi.clearAllMocks();
  mocks.clipsApi.sessionDensity.mockRejectedValue(new Error('no density'));
});

describe('useClipSessionOpening（编排层）', () => {
  it('先关预览、再清核对工作态，然后三路并行打开同一场次', async () => {
    const order: string[] = [];
    const track = (name: string): ((sessionId: number) => Promise<void>) => {
      return async (sessionId: number) => {
        order.push(`${name}:${sessionId}`);
      };
    };
    const opening = useClipSessionOpening({
      closePreview: () => {
        order.push('closePreview');
      },
      resetSessionWorkState: () => {
        order.push('reset');
      },
      openRecordings: track('openRecordings'),
      openSegments: track('openSegments'),
      openRecords: track('openRecords'),
    });

    await opening.openClipSession(9);

    expect(order[0]).toBe('closePreview');
    expect(order[1]).toBe('reset');
    expect(order.slice(2).sort()).toEqual(['openRecordings:9', 'openRecords:9', 'openSegments:9']);
  });
});

describe('useClipSessionOpening（行为层：真实子域 + mock api）', () => {
  interface OpeningWiring {
    sessions: ReturnType<typeof useClipSessions>;
    segments: ReturnType<typeof useClipSegments>;
    preview: ReturnType<typeof useClipPreview>;
    records: ReturnType<typeof useSessionRecords>;
    resetSessionWorkState: ReturnType<typeof vi.fn>;
    openClipSession: (sessionId: number) => Promise<void>;
  }

  /**
   * 在 keep-alive 内按页面同款接线装配全部子域与事务（就绪轮询与任务订阅按
   * 激活态启停，必须挂在组件上下文里）。
   */
  function mountOpening(): OpeningWiring & { unmount: () => void } {
    let wired!: OpeningWiring;
    const Child = defineComponent({
      setup() {
        const sessions = useClipSessions();
        const segments = useClipSegments();
        const preview = useClipPreview({ recordings: sessions.recordings });
        const records = useSessionRecords();
        const resetSessionWorkState = vi.fn();
        const opening = useClipSessionOpening({
          closePreview: preview.closePreview,
          resetSessionWorkState,
          openRecordings: sessions.openSession,
          openSegments: segments.openSession,
          openRecords: records.openSession,
        });
        wired = {
          sessions,
          segments,
          preview,
          records,
          resetSessionWorkState,
          openClipSession: opening.openClipSession,
        };
        return () => h('div');
      },
    });
    const Host = defineComponent({
      setup() {
        return () => h(KeepAlive, () => h(Child));
      },
    });
    const wrapper = mount(Host);
    return { ...wired, unmount: () => wrapper.unmount() };
  }

  it('换场后无预览、无播放头，核对工作态已清，三路数据都是新场的', async () => {
    mocks.clipsApi.previewStatus.mockReturnValue(ok({ ready: true, progress: 1 }));
    mocks.clipsApi.listRecordings.mockImplementation((sessionId: number) =>
      ok(recordingsOf(sessionId)),
    );
    mocks.clipsApi.listSegments.mockImplementation((sessionId: number) =>
      ok(segmentsOf(sessionId)),
    );
    mocks.liveSessionsApi.timeline.mockImplementation((sessionId: number) =>
      Promise.resolve(timelinePage(sessionId)),
    );

    const wired = mountOpening();
    // 上一场的现场：预览开着、播放头有值
    await wired.preview.openPreview({
      sourcePath: 'E:/rec/s7.mkv',
      title: '上一场预览',
      seekWallMs: 5000,
      durationMs: null,
    });
    wired.preview.setPlayhead(12_345);
    expect(wired.preview.preview.value).not.toBeNull();

    await wired.openClipSession(8);

    // 关预览的实质后果：旧场预览与播放头墙钟都不带走
    expect(wired.preview.preview.value).toBeNull();
    expect(wired.preview.playheadMs.value).toBeNull();
    expect(wired.resetSessionWorkState).toHaveBeenCalledTimes(1);
    // 三路打开都指向新场
    expect(wired.sessions.activeSessionId.value).toBe(8);
    expect(wired.segments.activeSessionId.value).toBe(8);
    expect(wired.sessions.recordings.value.map(f => f.path)).toEqual(['E:/rec/s8.mkv']);
    expect(wired.segments.segments.value).toEqual([{ id: 8, status: 'suggested' }]);
    expect(wired.records.records.value.map(r => r.tsMs)).toEqual([5000]);
    wired.unmount();
  });

  it('竞态守卫：快速连开两场，慢的旧场三路响应都不得覆盖新场', async () => {
    let resolveOldRecordings!: (value: unknown) => void;
    let resolveOldSegments!: (value: unknown) => void;
    let resolveOldTimeline!: (value: unknown) => void;
    mocks.clipsApi.previewStatus.mockReturnValue(ok({ ready: true, progress: 1 }));
    mocks.clipsApi.listRecordings.mockImplementationOnce(
      () => new Promise(resolve => (resolveOldRecordings = resolve)),
    );
    mocks.clipsApi.listSegments.mockImplementationOnce(
      () => new Promise(resolve => (resolveOldSegments = resolve)),
    );
    mocks.liveSessionsApi.timeline.mockImplementationOnce(
      () => new Promise(resolve => (resolveOldTimeline = resolve)),
    );

    const wired = mountOpening();
    const stale = wired.openClipSession(7); // 旧场：三路都挂起
    // 新场：默认实现立即返回
    mocks.clipsApi.listRecordings.mockImplementation((sessionId: number) =>
      ok(recordingsOf(sessionId)),
    );
    mocks.clipsApi.listSegments.mockImplementation((sessionId: number) =>
      ok(segmentsOf(sessionId)),
    );
    mocks.liveSessionsApi.timeline.mockImplementation((sessionId: number) =>
      Promise.resolve(timelinePage(sessionId)),
    );
    await wired.openClipSession(8);

    // 旧场的迟到响应此刻才回来
    resolveOldRecordings(ok(recordingsOf(7)));
    resolveOldSegments(ok(segmentsOf(7)));
    resolveOldTimeline(timelinePage(7));
    await stale;

    expect(wired.sessions.activeSessionId.value).toBe(8);
    expect(wired.segments.activeSessionId.value).toBe(8);
    expect(wired.sessions.recordings.value.map(f => f.path)).toEqual(['E:/rec/s8.mkv']);
    expect(wired.segments.segments.value).toEqual([{ id: 8, status: 'suggested' }]);
    expect(wired.records.records.value.map(r => r.tsMs)).toEqual([5000]);
    wired.unmount();
  });
});
