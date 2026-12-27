/**
 * useClipSessions 组合式测试：mock 的 api 驱动，验证场次列表加载、单场录播
 * 文件打开（含切场竞态守卫）、归属写操作后的回读与录播目录清单。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
  clipsApi: {
    listSessions: vi.fn(),
    listRecordings: vi.fn(),
    assignRecording: vi.fn(),
    detachRecording: vi.fn(),
    restoreRecording: vi.fn(),
    recordingsCatalog: vi.fn(),
    creationTime: vi.fn(),
    renameRecording: vi.fn(),
  },
  ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}));

vi.mock('@/api/clips', () => ({ clipsApi: mocks.clipsApi }));
vi.mock('element-plus', () => ({ ElMessage: mocks.ElMessage }));

import { useClipSessions } from '@/composables/useClipSessions';
import { getApiErrorMessage } from '@/utils/apiError';
import type { RecordingFileInfo } from '@/types/clips';

function ok<T>(data: T) {
  return Promise.resolve({ data });
}

const SESSIONS = {
  sessions: [
    { live_session_id: 7, started_at_ms: 1000, ended_at_ms: 2000, title: '一场', file_count: 2 },
  ],
};

function recordingsOf(sessionId: number, tag: string) {
  return {
    live_session_id: sessionId,
    files: [{ path: `E:/rec/${tag}.mkv`, file_name: `${tag}.mkv` }] as RecordingFileInfo[],
    detached_files: [],
    unmatched_files: [],
  };
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe('useClipSessions', () => {
  it('loadSessions 成功填充列表；失败弹错误且不抛', async () => {
    const clips = useClipSessions();
    mocks.clipsApi.listSessions.mockReturnValue(ok(SESSIONS));
    await clips.loadSessions();
    expect(clips.sessions.value).toHaveLength(1);
    expect(clips.sessionsLoading.value).toBe(false);

    mocks.clipsApi.listSessions.mockRejectedValue(new Error('网络炸了'));
    await clips.loadSessions();
    expect(mocks.ElMessage.error).toHaveBeenCalledWith(
      getApiErrorMessage(new Error('网络炸了'), '加载场次列表失败'),
    );
  });

  it('openSession 打开录播三份文件并记录当前场次；失败清空并报错', async () => {
    const clips = useClipSessions();
    mocks.clipsApi.listRecordings.mockReturnValue(ok(recordingsOf(7, 'a')));
    await clips.openSession(7);
    expect(clips.activeSessionId.value).toBe(7);
    expect(clips.recordings.value).toEqual([{ path: 'E:/rec/a.mkv', file_name: 'a.mkv' }]);
    expect(clips.detachedFiles.value).toEqual([]);

    mocks.clipsApi.listRecordings.mockRejectedValue(new Error('boom'));
    await clips.openSession(7);
    expect(mocks.ElMessage.error).toHaveBeenCalled();
    expect(clips.recordings.value).toEqual([]); // 失败不残留上一场的文件
  });

  it('切场竞态守卫：慢的旧场响应不得覆盖新场', async () => {
    const clips = useClipSessions();
    let resolveOld!: (value: ReturnType<typeof ok>) => void;
    mocks.clipsApi.listRecordings.mockImplementationOnce(
      () => new Promise(resolve => (resolveOld = resolve)),
    );
    const stale = clips.openSession(7); // 旧场：响应挂起
    await clips.openSession(8); // 新场：立即返回
    expect(mocks.clipsApi.listRecordings).toHaveBeenLastCalledWith(8);

    resolveOld(ok(recordingsOf(7, 'old')));
    await stale;
    expect(clips.activeSessionId.value).toBe(8);
    expect(clips.recordings.value).toEqual([]); // 旧场迟到响应被丢弃，未写入
  });

  it('assignRecording 成功后回读录播与场次；失败弹错返回 false', async () => {
    const clips = useClipSessions();
    mocks.clipsApi.assignRecording.mockReturnValue(ok({ deleted: false }));
    mocks.clipsApi.listRecordings.mockReturnValue(ok(recordingsOf(7, 'a')));
    mocks.clipsApi.listSessions.mockReturnValue(ok(SESSIONS));
    expect(await clips.assignRecording(7, 'E:/rec/x.mp4', 1000)).toBe(true);
    expect(mocks.clipsApi.listRecordings).toHaveBeenCalledWith(7);
    expect(mocks.clipsApi.listSessions).toHaveBeenCalled();

    mocks.clipsApi.assignRecording.mockRejectedValue(new Error('越界'));
    expect(await clips.assignRecording(7, 'C:/outside.mp4', 1)).toBe(false);
    expect(mocks.ElMessage.error).toHaveBeenCalled();
  });

  it('loadRecordingCatalog 返回目录清单；失败弹错返回空数组', async () => {
    const clips = useClipSessions();
    mocks.clipsApi.recordingsCatalog.mockReturnValue(ok([{ file_name: 'a.mkv' }]));
    expect(await clips.loadRecordingCatalog()).toEqual([{ file_name: 'a.mkv' }]);

    mocks.clipsApi.recordingsCatalog.mockRejectedValue(new Error('x'));
    expect(await clips.loadRecordingCatalog()).toEqual([]);
    expect(mocks.ElMessage.error).toHaveBeenCalled();
  });
});
