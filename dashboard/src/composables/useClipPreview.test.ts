/**
 * useClipPreview 组合式测试：mock 的 api 驱动，验证整场就绪轮询的启停、
 * 整场直服/段级现转/等待转换三类打开路径、转换等待态的完整归属（打开置位、
 * ackPreviewReady 与 closePreview 清除）、播放头随关闭撤除、开场预热与任务
 * 终态回读。轮询按 keep-alive 激活态启停，轮询相关用例必须挂载在 KeepAlive 内。
 */
// @vitest-environment happy-dom
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { defineComponent, h, KeepAlive, ref, type Ref } from 'vue';
import { mount } from '@vue/test-utils';

const mocks = vi.hoisted(() => ({
  clipsApi: {
    previewStatus: vi.fn(),
    preparePreviews: vi.fn(),
  },
  ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}));

vi.mock('@/api/clips', () => ({ clipsApi: mocks.clipsApi }));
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

import { useClipPreview } from '@/composables/useClipPreview';
import { EVENT } from '@/types/events';
import type { RecordingFileInfo } from '@/types/clips';
import type { WebSocketMessage } from '@/types';

function ok<T>(data: T) {
  return Promise.resolve({ data });
}

function file(partial: Partial<RecordingFileInfo> & { path: string }): RecordingFileInfo {
  return {
    file_name: partial.path.split('/').pop() ?? partial.path,
    started_at_ms: 1000,
    ...partial,
  } as RecordingFileInfo;
}

function taskMessage(taskId: string, state: string): WebSocketMessage {
  return {
    type: EVENT.backgroundTaskChanged,
    data: { task_id: taskId, state },
  } as unknown as WebSocketMessage;
}

/**
 * 在 keep-alive 内挂载消费组件后取组合式实例。就绪轮询按 keep-alive 激活态
 * 启停（useKeepAlivePolling），脱离组件上下文时激活态恒为假、轮询不启动，
 * 轮询相关用例必须走此入口。
 */
function mountPreviewInKeepAlive(recordings: Ref<RecordingFileInfo[]>) {
  let apiRef!: ReturnType<typeof useClipPreview>;
  const Child = defineComponent({
    setup() {
      apiRef = useClipPreview({ recordings });
      return () => h('div');
    },
  });
  const Host = defineComponent({
    setup() {
      return () => h(KeepAlive, () => h(Child));
    },
  });
  const wrapper = mount(Host);
  return { api: apiRef, unmount: () => wrapper.unmount() };
}

beforeEach(() => {
  setActivePinia(createPinia());
  vi.clearAllMocks();
});

describe('useClipPreview', () => {
  it('整段素材预览未就绪时按 2s 轮询等整场转换，就绪即产出整场预览并自停', async () => {
    vi.useFakeTimers();
    try {
      const recordings = ref<RecordingFileInfo[]>([]);
      const { api: preview, unmount } = mountPreviewInKeepAlive(recordings);
      // 首次查询（openPreview 入口）未就绪，之后的轮询查询返回就绪
      mocks.clipsApi.previewStatus
        .mockReturnValueOnce(ok({ ready: false, progress: 0.4 }))
        .mockReturnValue(ok({ ready: true, progress: 1 }));

      await preview.openPreview({
        sourcePath: 'E:/rec/a.mkv',
        title: '一场',
        seekWallMs: 5000,
        durationMs: null,
        wallStartMs: 1000,
      });
      expect(preview.previewConverting.value).toBe(true);
      expect(preview.preview.value).toBeNull();

      // 首个轮询周期在 2 秒后：查到就绪，产出整场预览并停止转换态
      await vi.advanceTimersByTimeAsync(2_000);
      expect(preview.previewConverting.value).toBe(false);
      expect(preview.preview.value).toMatchObject({
        src: '/api/v1/clips/preview?path=' + encodeURIComponent('E:/rec/a.mkv'),
        // 未 openSession：找不到场次文件条目，wallStartMs 回退 0、seekS 用墙钟原值
        seekS: 5,
        durationS: null,
        wallStartMs: 0,
        wholeFile: true,
      });

      // 就绪自停：再推进多个周期不再发查询
      const calls = mocks.clipsApi.previewStatus.mock.calls.length;
      await vi.advanceTimersByTimeAsync(6_000);
      expect(mocks.clipsApi.previewStatus.mock.calls.length).toBe(calls);

      unmount();
    } finally {
      vi.useRealTimers();
    }
  });

  it('closePreview 关闭就绪轮询并撤播放头：转换中关闭后不再发查询', async () => {
    vi.useFakeTimers();
    try {
      const recordings = ref<RecordingFileInfo[]>([]);
      const { api: preview, unmount } = mountPreviewInKeepAlive(recordings);
      mocks.clipsApi.previewStatus.mockReturnValue(ok({ ready: false, progress: 0.1 }));

      await preview.openPreview({
        sourcePath: 'E:/rec/b.mkv',
        title: '一场',
        seekWallMs: 5000,
        durationMs: null,
        wallStartMs: 1000,
      });
      expect(preview.previewConverting.value).toBe(true);
      preview.setPlayhead(12_345);
      expect(preview.playheadMs.value).toBe(12_345);

      preview.closePreview();
      expect(preview.previewConverting.value).toBe(false);
      expect(preview.preview.value).toBeNull();
      // 播放头随预览关闭撤除：旧场文件的墙钟不得带进新场
      expect(preview.playheadMs.value).toBeNull();

      const calls = mocks.clipsApi.previewStatus.mock.calls.length;
      await vi.advanceTimersByTimeAsync(6_000);
      expect(mocks.clipsApi.previewStatus.mock.calls.length).toBe(calls);

      unmount();
    } finally {
      vi.useRealTimers();
    }
  });

  it('整场就绪直服：按场次文件起点换算起播位置，转换等待态清除', async () => {
    const recordings = ref<RecordingFileInfo[]>([file({ path: 'E:/rec/a.mkv' })]);
    const { api: preview, unmount } = mountPreviewInKeepAlive(recordings);
    mocks.clipsApi.previewStatus.mockReturnValue(ok({ ready: true, progress: 1 }));

    await preview.openPreview({
      sourcePath: 'E:/rec/a.mkv',
      title: '整段素材：a.mkv',
      seekWallMs: 5000,
      durationMs: null,
    });
    expect(preview.preview.value).toMatchObject({
      src: '/api/v1/clips/preview?path=' + encodeURIComponent('E:/rec/a.mkv'),
      seekS: 4, // (5000 - 1000) / 1000
      wallStartMs: 1000,
      wholeFile: true,
    });
    expect(preview.previewConverting.value).toBe(false);
    unmount();
  });

  it('段级现转秒开：未就绪且带内容跨度时开前后余量窗口，ready 事件收尾转换等待态', async () => {
    const recordings = ref<RecordingFileInfo[]>([file({ path: 'E:/rec/a.mkv' })]);
    const { api: preview, unmount } = mountPreviewInKeepAlive(recordings);
    mocks.clipsApi.previewStatus.mockReturnValue(ok({ ready: false, progress: 0.2 }));

    await preview.openPreview({
      sourcePath: 'E:/rec/a.mkv',
      title: '源片段',
      seekWallMs: 5000,
      durationMs: 10_000,
      contextMs: 5000,
    });
    // 窗口 = [max(fileStart, seek-context), seek+duration+context] = [1000, 20000]
    expect(preview.preview.value).toMatchObject({
      src:
        '/api/v1/clips/preview/range?path=' +
        encodeURIComponent('E:/rec/a.mkv') +
        '&start_s=0.000&duration_s=19.000',
      seekS: 4,
      durationS: 19,
      wallStartMs: 1000,
      wholeFile: false,
    });
    expect(preview.previewConverting.value).toBe(true);

    // 播放器元数据可读（页面转发 ready）：转换等待在此收尾
    preview.ackPreviewReady();
    expect(preview.previewConverting.value).toBe(false);
    unmount();
  });

  it('打开一场后自动预热：非 mp4 源文件进预热清单，各文件刷新就绪态', async () => {
    const recordings = ref<RecordingFileInfo[]>([]);
    const { api: preview, unmount } = mountPreviewInKeepAlive(recordings);
    mocks.clipsApi.previewStatus.mockReturnValue(ok({ ready: true, progress: 1 }));

    recordings.value = [file({ path: 'E:/rec/a.mkv' }), file({ path: 'E:/rec/b.mp4' })];
    await vi.waitFor(() => {
      expect(mocks.clipsApi.preparePreviews).toHaveBeenCalledWith(['E:/rec/a.mkv']);
    });
    expect(preview.previewReadiness.value).toEqual({
      'E:/rec/a.mkv': true,
      'E:/rec/b.mp4': true, // mp4 直接算就绪，不发查询
    });
    expect(mocks.clipsApi.previewStatus).toHaveBeenCalledTimes(1);
    expect(mocks.clipsApi.previewStatus).toHaveBeenCalledWith('E:/rec/a.mkv');
    unmount();
  });

  it('clip-preview 任务终态回读最近一次预热清单的就绪态', async () => {
    const recordings = ref<RecordingFileInfo[]>([]);
    const { api: preview, unmount } = mountPreviewInKeepAlive(recordings);
    mocks.clipsApi.previewStatus.mockReturnValue(ok({ ready: true, progress: 1 }));

    await preview.preparePreviews(['E:/rec/a.mkv']);
    mocks.clipsApi.previewStatus.mockClear();
    preview.handleTaskChanged(taskMessage('clip-preview-7', 'succeeded'));
    await vi.waitFor(() => {
      expect(mocks.clipsApi.previewStatus).toHaveBeenCalledWith('E:/rec/a.mkv');
    });
    unmount();
  });
});
