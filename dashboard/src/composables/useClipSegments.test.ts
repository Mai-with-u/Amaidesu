/**
 * useClipSegments 组合式测试：mock 的 api 驱动，验证切片段与密度轨的打开
 * （密度取不到容忍）、防串场回读守卫、选段/切割受理与任务终态回读。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';

const mocks = vi.hoisted(() => ({
  clipsApi: {
    listSegments: vi.fn(),
    sessionDensity: vi.fn(),
    select: vi.fn(),
    createSegment: vi.fn(),
    updateSegment: vi.fn(),
    deleteSegment: vi.fn(),
    cut: vi.fn(),
    mergeSegment: vi.fn(),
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

import { useClipSegments } from '@/composables/useClipSegments';
import { EVENT } from '@/types/events';
import type { WebSocketMessage } from '@/types';

function ok<T>(data: T) {
  return Promise.resolve({ data });
}

const SEGMENTS = { live_session_id: 7, segments: [{ id: 1, status: 'suggested' }] };

function taskMessage(taskId: string, state: string): WebSocketMessage {
  return {
    type: EVENT.backgroundTaskChanged,
    data: { task_id: taskId, state },
  } as unknown as WebSocketMessage;
}

beforeEach(() => {
  setActivePinia(createPinia()); // 组合式内的任务订阅经共享 websocket store
  vi.clearAllMocks();
  // 密度轨默认取不到（openSession 对此容忍且静默）；需要密度数据的用例自行覆盖
  mocks.clipsApi.sessionDensity.mockRejectedValue(new Error('no density'));
});

describe('useClipSegments', () => {
  it('openSession 并行取切片段与密度；失败清空并报错', async () => {
    const clips = useClipSegments();
    mocks.clipsApi.listSegments.mockReturnValue(ok(SEGMENTS));
    mocks.clipsApi.sessionDensity.mockReturnValue(
      ok({ live_session_id: 7, bucket_ms: 30000, started_at_ms: 1000, counts: [1, 2] }),
    );
    await clips.openSession(7);
    expect(clips.activeSessionId.value).toBe(7);
    expect(clips.segments.value).toEqual([{ id: 1, status: 'suggested' }]);
    expect(clips.sessionDensity.value?.counts).toEqual([1, 2]);
    expect(clips.detailLoading.value).toBe(false);

    mocks.clipsApi.listSegments.mockRejectedValue(new Error('boom'));
    await clips.openSession(7);
    expect(mocks.ElMessage.error).toHaveBeenCalled();
    expect(clips.segments.value).toEqual([]); // 失败不残留上一场的段
  });

  it('密度取不到不阻塞打开场次（sessionDensity 置空且不弹错）', async () => {
    const clips = useClipSegments();
    mocks.clipsApi.listSegments.mockReturnValue(ok(SEGMENTS));
    mocks.clipsApi.sessionDensity.mockRejectedValue(new Error('没有该端点'));
    await clips.openSession(7);
    expect(clips.sessionDensity.value).toBeNull();
    expect(mocks.ElMessage.error).not.toHaveBeenCalled();
  });

  it('切场竞态守卫：慢的旧场段响应不得覆盖新场', async () => {
    const clips = useClipSegments();
    let resolveOld!: (value: { data: unknown }) => void;
    mocks.clipsApi.listSegments.mockImplementationOnce(
      () => new Promise(resolve => (resolveOld = resolve)),
    );
    const stale = clips.openSession(7);
    mocks.clipsApi.listSegments.mockReturnValue(ok(SEGMENTS));
    await clips.openSession(8);

    resolveOld({ data: { live_session_id: 7, segments: [{ id: 99, status: 'done' }] } });
    await stale;
    expect(clips.activeSessionId.value).toBe(8);
    expect(clips.segments.value).toEqual([{ id: 1, status: 'suggested' }]); // 旧场迟到响应被丢弃
    expect(clips.detailLoading.value).toBe(false);
  });

  it('reloadSegments 只认当前打开的场次（防串场）', async () => {
    const clips = useClipSegments();
    mocks.clipsApi.listSegments.mockReturnValue(ok(SEGMENTS));
    await clips.openSession(7);
    mocks.clipsApi.listSegments.mockClear();

    await clips.reloadSegments(8); // 别的场次：静默跳过
    expect(mocks.clipsApi.listSegments).not.toHaveBeenCalled();

    await clips.reloadSegments(7); // 当前场次：回读
    expect(mocks.clipsApi.listSegments).toHaveBeenCalledWith(7);
  });

  it('runSelection 受理后返回 true 并置进行中；失败返回 false 且不置进行中', async () => {
    const clips = useClipSegments();
    mocks.clipsApi.select.mockReturnValue(ok({ accepted: true }));
    expect(await clips.runSelection(7)).toBe(true);
    expect(clips.selecting.value).toBe(true); // 任务终态（handleTaskChanged）负责关闭

    const clips2 = useClipSegments();
    mocks.clipsApi.select.mockRejectedValue(new Error('LLM 挂了'));
    expect(await clips2.runSelection(7)).toBe(false);
    expect(clips2.selecting.value).toBe(false);
  });

  it('cutSegments 成功弹受理提示并回读；失败返回 false', async () => {
    const clips = useClipSegments();
    mocks.clipsApi.cut.mockReturnValue(ok({ accepted: 3 }));
    mocks.clipsApi.listSegments.mockReturnValue(ok(SEGMENTS));
    expect(await clips.cutSegments(7, [1, 2, 3])).toBe(true);
    expect(mocks.ElMessage.success).toHaveBeenCalled();

    mocks.clipsApi.cut.mockRejectedValue(new Error('拒绝'));
    expect(await clips.cutSegments(7, [1])).toBe(false);
    expect(mocks.ElMessage.error).toHaveBeenCalled();
  });

  it('createSegment/updateSegment 返回服务端回传的段且不回读列表；失败返回 null', async () => {
    const clips = useClipSegments();
    const created = { id: 9, title: '新段' };
    mocks.clipsApi.createSegment.mockReturnValue(ok({ segment: created }));
    expect(await clips.createSegment(7, { start_ms: 1, end_ms: 2, title: '新段' })).toEqual(
      created,
    );
    expect(mocks.clipsApi.listSegments).not.toHaveBeenCalled(); // 就地插入，不整表回读

    const updated = { id: 5, title: '改名' };
    mocks.clipsApi.updateSegment.mockReturnValue(ok({ segment: updated }));
    expect(await clips.updateSegment(5, { title: '改名' })).toEqual(updated);

    mocks.clipsApi.createSegment.mockRejectedValue(new Error('x'));
    expect(await clips.createSegment(7, { start_ms: 1, end_ms: 2, title: '' })).toBeNull();

    mocks.clipsApi.updateSegment.mockRejectedValue(new Error('x'));
    expect(await clips.updateSegment(5, { title: 'y' })).toBeNull();
  });

  describe('handleTaskChanged（任务终态自动回读）', () => {
    it('clip-select / clip-cut 终态回读当前场次段列表，并关闭选段进行中', async () => {
      const clips = useClipSegments();
      mocks.clipsApi.listSegments.mockReturnValue(ok(SEGMENTS));
      await clips.openSession(7);
      mocks.clipsApi.listSegments.mockClear();
      clips.selecting.value = true;

      clips.handleTaskChanged(taskMessage('clip-select-7', 'succeeded'));
      expect(clips.selecting.value).toBe(false);
      expect(mocks.clipsApi.listSegments).toHaveBeenCalledWith(7);

      clips.handleTaskChanged(taskMessage('clip-cut-7', 'succeeded'));
      expect(mocks.clipsApi.listSegments).toHaveBeenCalledTimes(2);
    });

    it('running 态不回读不关闭；别的前缀任务与非任务消息都不触发', async () => {
      const clips = useClipSegments();
      clips.selecting.value = true;

      clips.handleTaskChanged(taskMessage('clip-select-7', 'running'));
      clips.handleTaskChanged(taskMessage('clip-preview-7', 'succeeded'));
      clips.handleTaskChanged({ type: 'other' } as never);
      expect(mocks.clipsApi.listSegments).not.toHaveBeenCalled();
      expect(clips.selecting.value).toBe(true);
    });

    it('回读只认当前打开的场次：任务属于旧场时静默跳过（防串场）', async () => {
      const clips = useClipSegments();
      mocks.clipsApi.listSegments.mockReturnValue(ok(SEGMENTS));
      await clips.openSession(7);
      mocks.clipsApi.listSegments.mockClear();

      clips.handleTaskChanged(taskMessage('clip-cut-8', 'succeeded'));
      expect(mocks.clipsApi.listSegments).not.toHaveBeenCalled();
    });
  });
});
