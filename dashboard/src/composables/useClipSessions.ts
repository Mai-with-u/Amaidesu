/**
 * 切片页场次子域组合式：有录播匹配的场次列表、单场的录播文件（在场/已移出/
 * 未匹配）与归属人工覆盖（指派 / 移出 / 恢复 / 改名）。
 *
 * 打开一场只取本场录播文件，带受理序号守卫——快速切换场次时丢弃过期响应
 * （慢响应不得覆盖新场次）；切片段与本场记录的打开在各自的子域组合式
 * （useClipSegments、useSessionRecords），由切场事务（useClipSessionOpening）
 * 并行调度。
 */
import { ref } from 'vue';
import { ElMessage } from 'element-plus';
import { clipsApi } from '@/api/clips';
import { getApiErrorMessage } from '@/utils/apiError';
import type {
  CatalogEntryInfo,
  ClippedSessionItem,
  RecordingFileInfo,
  UnmatchedFileInfo,
} from '@/types/clips';

export function useClipSessions() {
  const sessions = ref<ClippedSessionItem[]>([]);
  const sessionsLoading = ref(false);

  const recordings = ref<RecordingFileInfo[]>([]);
  const detachedFiles = ref<RecordingFileInfo[]>([]);
  const unmatchedFiles = ref<UnmatchedFileInfo[]>([]);

  // 当前打开的场次 + 打开序号：快速切换场次时丢弃过期响应（慢响应不得覆盖新场次）
  let openSeq = 0;
  const activeSessionId = ref<number | null>(null);

  async function loadSessions(): Promise<void> {
    sessionsLoading.value = true;
    try {
      const { data } = await clipsApi.listSessions();
      sessions.value = data.sessions;
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '加载场次列表失败'));
    } finally {
      sessionsLoading.value = false;
    }
  }

  /** 打开一场的录播文件（在场/已移出/未匹配三份）；切片段与本场记录由切场事务并行打开 */
  async function openSession(sessionId: number): Promise<void> {
    const seq = ++openSeq;
    activeSessionId.value = sessionId;
    recordings.value = [];
    detachedFiles.value = [];
    unmatchedFiles.value = [];
    try {
      const { data } = await clipsApi.listRecordings(sessionId);
      if (seq !== openSeq) return; // 期间已切到别的场次：丢弃过期响应
      recordings.value = data.files;
      detachedFiles.value = data.detached_files;
      unmatchedFiles.value = data.unmatched_files;
    } catch (error) {
      if (seq !== openSeq) return;
      ElMessage.error(getApiErrorMessage(error, '加载场次录播文件失败'));
    }
  }

  /** 归属写操作后的回读：场次列表是全局面（文件数变了要刷新），录播按守卫刷新 */
  async function afterRecordingMutation(sessionId: number): Promise<void> {
    await loadSessions();
    const seq = openSeq;
    try {
      const { data } = await clipsApi.listRecordings(sessionId);
      if (seq !== openSeq || activeSessionId.value !== sessionId) return;
      recordings.value = data.files;
      detachedFiles.value = data.detached_files;
      unmatchedFiles.value = data.unmatched_files;
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '刷新录播文件失败'));
    }
  }

  async function assignRecording(
    sessionId: number,
    path: string,
    startMs: number | null,
  ): Promise<boolean> {
    try {
      await clipsApi.assignRecording(sessionId, path, startMs);
      await afterRecordingMutation(sessionId);
      return true;
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '指派失败'));
      return false;
    }
  }

  async function detachRecording(sessionId: number, path: string): Promise<boolean> {
    try {
      await clipsApi.detachRecording(sessionId, path);
      await afterRecordingMutation(sessionId);
      return true;
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '移出失败'));
      return false;
    }
  }

  /** 录播目录视频清单（"匹配录播文件"选择器数据源）；失败弹错返回空 */
  async function loadRecordingCatalog(): Promise<CatalogEntryInfo[]> {
    try {
      const { data } = await clipsApi.recordingsCatalog();
      return data;
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '加载录播目录清单失败'));
      return [];
    }
  }

  async function restoreRecording(sessionId: number, path: string): Promise<boolean> {
    try {
      await clipsApi.restoreRecording(sessionId, path);
      await afterRecordingMutation(sessionId);
      return true;
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '恢复失败'));
      return false;
    }
  }

  /** 读容器元数据里的录制时刻（没有返回 null） */
  async function readCreationTime(path: string): Promise<number | null> {
    try {
      const { data } = await clipsApi.creationTime(path);
      return data.creation_time_ms;
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '读取元数据失败'));
      return null;
    }
  }

  async function renameRecording(path: string, newName: string): Promise<boolean> {
    try {
      await clipsApi.renameRecording(path, newName);
      // 改名与场次无关，但当前打开场次的素材列表要按新路径刷新（未打开场次时守卫会跳过）
      if (activeSessionId.value !== null) await afterRecordingMutation(activeSessionId.value);
      else await loadSessions();
      return true;
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '改名失败'));
      return false;
    }
  }

  return {
    sessions,
    sessionsLoading,
    recordings,
    detachedFiles,
    unmatchedFiles,
    activeSessionId,
    loadSessions,
    openSession,
    assignRecording,
    detachRecording,
    restoreRecording,
    loadRecordingCatalog,
    readCreationTime,
    renameRecording,
  };
}
