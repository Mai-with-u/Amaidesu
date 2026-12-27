/**
 * 切片页段子域组合式：切片段列表与聊天密度轨的加载、段的建/改/删/合并、
 * AI 选段与切割的发起，以及后台任务终态后的段列表自动回读。
 *
 * 打开一场只取段与密度（段为空是正常态，不弹错误），带受理序号守卫——快速
 * 切换场次时丢弃过期响应（慢响应不得覆盖新场次）；录播文件与本场记录的打开
 * 在各自的子域组合式（useClipSessions、useSessionRecords），由切场事务
 * （useClipSessionOpening）并行调度。
 *
 * 任务终态自动回读：订阅 background.task.changed（经共享 websocket store），
 * clip-select / clip-cut 任务结束时回读对应场次的段列表，状态不用手动刷新。
 * 生命周期语义：页面在 keep-alive 内，订阅按激活态启停——onActivated 订阅、
 * onDeactivated 退订、作用域销毁兜底。
 */
import { onActivated, onDeactivated, onScopeDispose, ref } from 'vue';
import { ElMessage } from 'element-plus';
import { clipsApi } from '@/api/clips';
import { useWebSocketStore } from '@/stores';
import { getApiErrorMessage } from '@/utils/apiError';
import { EVENT } from '@/types/events';
import type { BackgroundTask } from '@/types/events';
import type { WebSocketMessage } from '@/types';
import type { ClipSegment } from '@/types/clips';

// 本子域负责的后台任务号前缀（任务号 clip-<动作>-<场次id>）
const CLIP_TASK_RE = /^clip-(?:select|cut)-(\d+)$/;

export function useClipSegments() {
  const segments = ref<ClipSegment[]>([]);
  /** 场次聊天密度（时间轴密度轨渲染数据；取不到为 null） */
  const sessionDensity = ref<{ bucketMs: number; startedAtMs: number; counts: number[] } | null>(
    null,
  );
  const detailLoading = ref(false);

  const selecting = ref(false);
  const cutting = ref(false);

  // 当前打开的场次 + 打开序号：快速切换场次时丢弃过期响应（慢响应不得覆盖新场次）
  let openSeq = 0;
  const activeSessionId = ref<number | null>(null);

  /** 打开一场的切片段与聊天密度；录播文件与本场记录由切场事务并行打开 */
  async function openSession(sessionId: number): Promise<void> {
    const seq = ++openSeq;
    activeSessionId.value = sessionId;
    detailLoading.value = true;
    segments.value = [];
    sessionDensity.value = null;
    try {
      const [segmentRes, densityRes] = await Promise.all([
        clipsApi.listSegments(sessionId),
        // 密度轨是辅助信号：取不到不阻塞主数据，也不弹错
        clipsApi.sessionDensity(sessionId).catch(() => null),
      ]);
      if (seq !== openSeq) return; // 期间已切到别的场次：丢弃过期响应
      segments.value = segmentRes.data.segments;
      sessionDensity.value = densityRes
        ? {
            bucketMs: densityRes.data.bucket_ms,
            startedAtMs: densityRes.data.started_at_ms,
            counts: densityRes.data.counts,
          }
        : null;
    } catch (error) {
      if (seq !== openSeq) return;
      ElMessage.error(getApiErrorMessage(error, '加载切片段失败'));
    } finally {
      if (seq === openSeq) detailLoading.value = false;
    }
  }

  /** 重新加载单场段列表（写操作后回读；已切到别的场次时静默跳过，防串场） */
  async function reloadSegments(sessionId: number): Promise<void> {
    if (sessionId !== activeSessionId.value) return;
    try {
      const { data } = await clipsApi.listSegments(sessionId);
      if (sessionId !== activeSessionId.value) return;
      segments.value = data.segments;
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '刷新切片段失败'));
    }
  }

  /** 受理 AI 选段（后台任务执行）；进行中状态由任务终态关闭，返回是否受理成功 */
  async function runSelection(sessionId: number, selectionHint = ''): Promise<boolean> {
    try {
      await clipsApi.select(sessionId, selectionHint);
      selecting.value = true; // handleTaskChanged 收到 clip-select 终态时关闭
      return true;
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '发起 AI 选段失败'));
      return false;
    }
  }

  /** 手建一段；返回新段（调用方就地插入列表），失败返回 null */
  async function createSegment(
    sessionId: number,
    body: { start_ms: number; end_ms: number; title: string },
  ): Promise<ClipSegment | null> {
    try {
      const { data } = await clipsApi.createSegment(sessionId, body);
      return data.segment;
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '新建切片段失败'));
      return null;
    }
  }

  /** 手调一段（起止/标题/状态），返回服务端回传的更新后段（失败返回 null） */
  async function updateSegment(
    segmentId: number,
    body: Partial<{ start_ms: number; end_ms: number; title: string; status: string }>,
  ): Promise<ClipSegment | null> {
    try {
      const { data } = await clipsApi.updateSegment(segmentId, body);
      return data.segment;
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '保存切片段失败'));
      return null;
    }
  }

  async function deleteSegment(segmentId: number): Promise<boolean> {
    try {
      await clipsApi.deleteSegment(segmentId);
      return true;
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '删除切片段失败'));
      return false;
    }
  }

  /** 把另一段并进本段（起止取并集、另一段删除）；成功后回读段列表 */
  async function mergeSegment(
    sessionId: number,
    segmentId: number,
    otherId: number,
  ): Promise<boolean> {
    try {
      await clipsApi.mergeSegment(segmentId, otherId);
      await reloadSegments(sessionId);
      return true;
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '合并切片段失败'));
      return false;
    }
  }

  /** 发起切割（后台任务执行）；成功后回读段列表（状态变 cutting） */
  async function cutSegments(sessionId: number, segmentIds: number[]): Promise<boolean> {
    cutting.value = true;
    try {
      const { data } = await clipsApi.cut(sessionId, segmentIds);
      ElMessage.success(`已受理 ${data.accepted} 段的切割任务，进度见底部任务条`);
      await reloadSegments(sessionId);
      return true;
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '发起切割失败'));
      return false;
    } finally {
      cutting.value = false;
    }
  }

  /** 在系统文件管理器里定位一个产物文件（交付动线的最后一跳） */
  async function revealOutput(path: string): Promise<boolean> {
    try {
      await clipsApi.revealOutput(path);
      return true;
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '打开文件夹失败'));
      return false;
    }
  }

  // ---- 任务终态自动回读（订阅按激活态启停，见文件头生命周期语义）----
  // keep-alive 内的组件首次挂载也会触发 onActivated，无需 setup 期额外订阅
  function handleTaskChanged(msg: WebSocketMessage): void {
    if (msg.type !== EVENT.backgroundTaskChanged) return;
    const task = msg.data as unknown as BackgroundTask;
    const match = CLIP_TASK_RE.exec(task.task_id);
    if (match === null || task.state === 'running') return;
    if (task.task_id.startsWith('clip-select-')) selecting.value = false;
    void reloadSegments(Number(match[1]));
  }

  const wsStore = useWebSocketStore();
  onActivated(() => wsStore.subscribe(handleTaskChanged));
  onDeactivated(() => wsStore.unsubscribe(handleTaskChanged));
  onScopeDispose(() => wsStore.unsubscribe(handleTaskChanged));

  return {
    segments,
    sessionDensity,
    detailLoading,
    selecting,
    cutting,
    activeSessionId,
    openSession,
    reloadSegments,
    runSelection,
    createSegment,
    updateSegment,
    deleteSegment,
    mergeSegment,
    cutSegments,
    revealOutput,
    handleTaskChanged,
  };
}
