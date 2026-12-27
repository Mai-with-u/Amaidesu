/**
 * 切片页预览子域组合式：预览播放状态、转换等待态、播放头位置、整场缓存就绪
 * 态与预热的全部生命周期。
 *
 * 预览整场优先：整场缓存就绪直接播整场（可自由拖动全场）；未就绪走段级端点
 * 秒开起播点附近一段（带前后余量，播放头照常映射回时间轴）。仅"整段素材预览
 * 且源未转换"才有 2 秒间隔的整场就绪轮询。视频本体由 <video> 直连不走 axios
 * 免超时——核对切点需要看切点前后的画面，所以核对入口一律优先整场直服；
 * 现转窗口同样带前后余量，播放头经 wallStartMs 映射回场次时间轴。
 *
 * 状态归属：转换等待态（previewConverting）由本组合式完整拥有——打开未就绪
 * 预览时置位，播放器元数据可读（ackPreviewReady）或关闭/出错时清除，页面只
 * 转发播放器的 ready 事件。播放头同理：播放器回报（setPlayhead）、预览关闭
 * （closePreview）即撤——旧场文件的播放头墙钟不得带进新场（I/O 标点会把旧
 * 墙钟写进新场段）。
 *
 * 生命周期语义：页面在 keep-alive 内，整场就绪轮询与任务终态订阅按激活态
 * 启停——轮询启停由 useKeepAlivePolling 统一承载，订阅 onActivated 订阅、
 * onDeactivated 退订、作用域销毁兜底。
 */
import { computed, onActivated, onDeactivated, onScopeDispose, ref, watch, type Ref } from 'vue';
import { ElMessage } from 'element-plus';
import { clipsApi } from '@/api/clips';
import { getApiErrorMessage } from '@/utils/apiError';
import { useKeepAlivePolling } from '@/composables/useKeepAlivePolling';
import { useWebSocketStore } from '@/stores';
import { EVENT } from '@/types/events';
import type { BackgroundTask } from '@/types/events';
import type { WebSocketMessage } from '@/types';
import type { ClipPreviewState, RecordingFileInfo } from '@/types/clips';

/** openPreview 的参数形状（usePreviewSeek 等预览入口经此类型调用） */
export interface OpenPreviewParams {
  sourcePath: string;
  title: string;
  /** 期望起播的墙钟时刻 */
  seekWallMs: number;
  /** 起播点之后的内容跨度（毫秒）；null = 自由浏览 */
  durationMs: number | null;
  /** 起播点之前额外铺垫的上下文（毫秒；段级现转用，默认 0） */
  contextMs?: number;
  /** 独立文件（如产物）视频 t=0 的墙钟映射；整场与现转由本函数推导 */
  wallStartMs?: number;
}

export interface UseClipPreviewDeps {
  /** 本场已匹配的录播文件（整场直服的起播换算取自文件条目；变化即预热就绪态） */
  recordings: Ref<RecordingFileInfo[]>;
}

export function useClipPreview(deps: UseClipPreviewDeps) {
  const preview = ref<ClipPreviewState | null>(null);
  const previewConverting = ref(false);

  /** 播放头位置（墙钟毫秒）；播放器回报，预览关闭即撤（时间轴上的标记随之消失） */
  const playheadMs = ref<number | null>(null);

  // 整场就绪轮询的自终止状态：非 null 表示有一场在等转换就绪；置 null 即停
  // （经 paused 开关驱动 useKeepAlivePolling 启停，激活态启停也由它接管）
  interface PreviewPollParams {
    sourcePath: string;
    title: string;
    wallStartMs: number;
    seekS: number;
  }
  const previewPollParams = ref<PreviewPollParams | null>(null);
  const previewPollPaused = computed(() => previewPollParams.value === null);

  function previewFileUrl(sourcePath: string): string {
    return `/api/v1/clips/preview?path=${encodeURIComponent(sourcePath)}`;
  }

  function previewRangeUrl(sourcePath: string, offsetS: number, durationS: number): string {
    return (
      `/api/v1/clips/preview/range?path=${encodeURIComponent(sourcePath)}` +
      `&start_s=${offsetS.toFixed(3)}&duration_s=${durationS.toFixed(3)}`
    );
  }

  function isMp4(path: string): boolean {
    return path.toLowerCase().endsWith('.mp4');
  }

  /** 等整场转换就绪的轮询（仅"整段素材预览且源未转换"时使用）；就绪即自停 */
  function pollUntilReady(params: {
    sourcePath: string;
    title: string;
    wallStartMs: number;
    seekS: number;
  }): void {
    preview.value = null;
    previewConverting.value = true;
    previewPollParams.value = { ...params };
  }

  // 整场就绪轮询：转换中运行（首个周期在 2 秒后），查到就绪即产出整场预览并自停；
  // 失活态与作用域销毁由 useKeepAlivePolling 兜底停止
  useKeepAlivePolling(
    async () => {
      const params = previewPollParams.value;
      if (params === null) return;
      try {
        const check = await clipsApi.previewStatus(params.sourcePath);
        if (check.data.ready) {
          previewPollParams.value = null;
          previewConverting.value = false;
          preview.value = {
            src: previewFileUrl(params.sourcePath),
            title: params.title,
            seekS: params.seekS,
            durationS: null,
            wallStartMs: params.wallStartMs,
            sourcePath: params.sourcePath,
            wholeFile: true,
          };
        }
      } catch {
        /* 单次轮询失败静默，下个周期再试 */
      }
    },
    2000,
    { paused: previewPollPaused, stopOnDispose: true },
  );

  /**
   * 打开预览。统一入口：整场就绪（或源本就是 mp4）→ 整场直服自由浏览；
   * 未就绪且给了内容跨度 → 段级现转带前后余量秒开；未就绪且无跨度（整段
   * 素材预览）→ 轮询等整场转换。
   */
  async function openPreview(params: OpenPreviewParams): Promise<void> {
    previewPollParams.value = null; // 打开新预览前停掉上一场的就绪轮询
    const contextMs = params.contextMs ?? 0;
    try {
      const { data } = await clipsApi.previewStatus(params.sourcePath);
      const file = deps.recordings.value.find(f => f.path === params.sourcePath);
      if (data.ready || isMp4(params.sourcePath)) {
        if (file) {
          // 整场直服：可自由拖动全场（核对切点要看切点前后，不设自动停）
          preview.value = {
            src: previewFileUrl(params.sourcePath),
            title: params.title,
            seekS: Math.max(0, (params.seekWallMs - file.started_at_ms) / 1000),
            durationS: null,
            wallStartMs: file.started_at_ms,
            sourcePath: params.sourcePath,
            wholeFile: true,
          };
        } else {
          // 独立文件（产物）：只含段内容，按段起点映射，保留自动停
          const wallStartMs = params.wallStartMs ?? params.seekWallMs;
          preview.value = {
            src: previewFileUrl(params.sourcePath),
            title: params.title,
            seekS: Math.max(0, (params.seekWallMs - wallStartMs) / 1000),
            durationS: params.durationMs !== null ? params.durationMs / 1000 : null,
            wallStartMs,
            sourcePath: params.sourcePath,
            wholeFile: false,
          };
        }
        previewConverting.value = false;
        return;
      }
      const fileStartMs = file?.started_at_ms ?? 0;
      if (params.durationMs === null) {
        // 整段素材预览且未就绪：等整场转换（预热已在开场触发）
        pollUntilReady({
          ...params,
          wallStartMs: fileStartMs,
          seekS: Math.max(0, (params.seekWallMs - fileStartMs) / 1000),
        });
        return;
      }
      // 段级秒开：只现转起播点附近一段（带前后余量），loadedmetadata 即就绪
      const windowStartMs = Math.max(fileStartMs, params.seekWallMs - contextMs);
      const windowEndMs = params.seekWallMs + params.durationMs + contextMs;
      previewConverting.value = true;
      preview.value = {
        src: previewRangeUrl(
          params.sourcePath,
          (windowStartMs - fileStartMs) / 1000,
          (windowEndMs - windowStartMs) / 1000,
        ),
        title: params.title,
        seekS: (params.seekWallMs - windowStartMs) / 1000,
        durationS: (windowEndMs - windowStartMs) / 1000,
        wallStartMs: windowStartMs,
        sourcePath: params.sourcePath,
        wholeFile: false,
      };
    } catch (error) {
      previewConverting.value = false;
      ElMessage.error(getApiErrorMessage(error, '打开预览失败'));
    }
  }

  /** 播放器元数据可读 = 片段/整场已可播（段级现转的转换等待在此收尾） */
  function ackPreviewReady(): void {
    previewConverting.value = false;
  }

  /** 播放器回报播放位置（墙钟毫秒；时间轴播放头与入出点标记取位用） */
  function setPlayhead(wallMs: number): void {
    playheadMs.value = wallMs;
  }

  function closePreview(): void {
    previewPollParams.value = null;
    previewConverting.value = false;
    preview.value = null;
    // 预览关闭后时间轴上的播放头一并撤掉：旧场文件的墙钟不得带进下一场
    playheadMs.value = null;
  }

  /** 批量预热整场预览缓存（失败静默——预热是体验优化，不值得打扰） */
  async function preparePreviews(paths: string[]): Promise<void> {
    if (paths.length === 0) return;
    lastPreparedPaths.value = paths;
    try {
      await clipsApi.preparePreviews(paths);
    } catch {
      /* 静默 */
    }
  }

  // ---- 素材卡就绪态：整场缓存是否已转好（按文件查询，任务终态后刷新）----
  const previewReadiness = ref<Record<string, boolean>>({});
  const lastPreparedPaths = ref<string[]>([]);

  async function refreshPreviewReadiness(paths: string[]): Promise<void> {
    const checks = await Promise.all(
      paths.map(async path => {
        if (path.toLowerCase().endsWith('.mp4')) return [path, true] as const;
        try {
          const { data } = await clipsApi.previewStatus(path);
          return [path, data.ready] as const;
        } catch {
          return [path, false] as const;
        }
      }),
    );
    const next: Record<string, boolean> = { ...previewReadiness.value };
    for (const [path, ready] of checks) next[path] = ready;
    previewReadiness.value = next;
  }

  // ---- 打开一场后自动预热：非 mp4 的源文件批量预热整场缓存 + 刷新各文件就绪态 ----
  watch(deps.recordings, list => {
    const paths = list.map(f => f.path);
    void preparePreviews(
      list.filter(f => !f.file_name.toLowerCase().endsWith('.mp4')).map(f => f.path),
    );
    void refreshPreviewReadiness(paths);
  });

  // ---- clip-preview 任务终态回读就绪态（订阅按激活态启停，见文件头生命周期语义）----
  function handleTaskChanged(msg: WebSocketMessage): void {
    if (msg.type !== EVENT.backgroundTaskChanged) return;
    const task = msg.data as unknown as BackgroundTask;
    if (task.task_id.startsWith('clip-preview-')) {
      void refreshPreviewReadiness(lastPreparedPaths.value);
    }
  }

  const wsStore = useWebSocketStore();
  onActivated(() => wsStore.subscribe(handleTaskChanged));
  onDeactivated(() => wsStore.unsubscribe(handleTaskChanged));
  onScopeDispose(() => wsStore.unsubscribe(handleTaskChanged));

  return {
    preview,
    previewConverting,
    playheadMs,
    previewReadiness,
    ackPreviewReady,
    setPlayhead,
    openPreview,
    closePreview,
    preparePreviews,
    refreshPreviewReadiness,
    handleTaskChanged,
  };
}
