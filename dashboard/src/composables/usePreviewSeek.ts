/**
 * 切片页的「预览定位」组合式：收拢"跳到某个墙钟时刻要看什么"的全部策略——
 * 选哪个录播文件、整场直服直接改播放位置还是开现转窗口、加载后是否保持暂停、
 * 时间轴拖动浏览（scrub）三个事件的处理。页面只传意图（预览入口/时间轴事件），
 * 不再理解这些约定。
 *
 * 依赖（preview 状态、播放器引用、openPreview）经构造注入，本组合式不持有
 * DOM；ElMessage 直接引入（与 useClipReview 同惯例）。
 *
 * keep-alive 生命周期语义：无定时器、无订阅，无随激活态启停的资源。
 */
import { ref, type Ref } from 'vue';
import { ElMessage } from 'element-plus';
import type { ClipPreviewState, ClipSegment, RecordingFileInfo } from '@/types/clips';

/** 播放器句柄：本组合式只会用到这两个方法（ClipPreviewPlayer 经 defineExpose 暴露） */
export interface PreviewPlayerHandle {
  seekToWall(wallMs: number): void;
  pause(): void;
}

/** openPreview 的参数形状（来自 useClips，这里复述以避免引入整个数据层） */
export interface OpenPreviewParams {
  sourcePath: string;
  title: string;
  seekWallMs: number;
  durationMs: number | null;
  contextMs?: number;
  wallStartMs?: number;
}

export interface UsePreviewSeekDeps {
  /** 本场已匹配的录播文件（选文件判定用） */
  recordings: Ref<RecordingFileInfo[]>;
  /** 当前打开的预览状态（整场直服判定用） */
  preview: Ref<ClipPreviewState | null>;
  /** 播放器组件引用（整场直服时直接改播放位置、拖动开始时暂停） */
  playerRef: Ref<PreviewPlayerHandle | null>;
  /** 打开预览（useClips 动作） */
  openPreview: (params: OpenPreviewParams) => Promise<void>;
  /** 段的产物路径列表（页面工具函数；产物预览取第一个） */
  outputsOf: (segment: ClipSegment) => string[];
}

/** 核对预览：整场就绪自由浏览全场；未就绪现转段窗口（前后各留 5 秒上下文） */
export const REVIEW_CONTEXT_MS = 5000;

/** 时间轴跳转：非整场预览秒开跳转点附近 ±30 秒的现转窗口 */
export const SEEK_WINDOW_MS = 30000;

export function usePreviewSeek(deps: UsePreviewSeekDeps) {
  /**
   * 拖动浏览结束的开窗不自动播放（松手保持暂停，剪辑软件通行行为）。
   * 标记在 scrub-end 置位、加载完成（ready）时清除，只对紧随其后那一次加载
   * 生效；期间其他入口（点段块/预览按钮等）打开的预览仍自动开播。
   */
  const holdPauseOnLoad = ref(false);

  /** 覆盖某墙钟时刻的录播文件（多文件场按起点选对文件；取不到回落第一份） */
  function pickFileForWallMs(wallMs: number): RecordingFileInfo | undefined {
    const covering = deps.recordings.value
      .filter(f => f.started_at_ms <= wallMs)
      .sort((a, b) => b.started_at_ms - a.started_at_ms);
    return covering[0] ?? deps.recordings.value[0];
  }

  function onPreviewFile(file: RecordingFileInfo): void {
    holdPauseOnLoad.value = false; // 其他预览入口不受拖动浏览的暂停标记影响
    void deps.openPreview({
      sourcePath: file.path,
      title: `整段素材：${file.file_name}`,
      seekWallMs: file.started_at_ms,
      durationMs: null,
    });
  }

  function onPreviewSegment(segment: ClipSegment): void {
    holdPauseOnLoad.value = false; // 其他预览入口不受拖动浏览的暂停标记影响
    const file = pickFileForWallMs(segment.start_ms);
    if (!file) {
      ElMessage.info('该场没有匹配到录播文件，无法预览');
      return;
    }
    void deps.openPreview({
      sourcePath: file.path,
      title: `源片段：${segment.title || '未命名段'}`,
      seekWallMs: segment.start_ms,
      durationMs: segment.end_ms - segment.start_ms,
      contextMs: REVIEW_CONTEXT_MS,
    });
  }

  function onPreviewOutput(segment: ClipSegment): void {
    holdPauseOnLoad.value = false; // 其他预览入口不受拖动浏览的暂停标记影响
    const output = deps.outputsOf(segment)[0];
    if (!output) return;
    void deps.openPreview({
      sourcePath: output,
      title: `产物：${segment.title || '未命名段'}`,
      seekWallMs: segment.start_ms,
      durationMs: segment.end_ms - segment.start_ms,
      wallStartMs: segment.start_ms,
    });
  }

  /** 时间轴跳转：整场直服中直接改播放位置；否则秒开跳转点附近 ±30 秒的现转窗口。
   *  holdPause=true（拖动浏览结束）时这次加载不自动开播，停在所指时刻。 */
  function seekPreviewTo(ms: number, holdPause = false): void {
    // 每次跳转都重设标记：拖动浏览置 true，其余入口显式回 false，标记不会残留
    holdPauseOnLoad.value = holdPause;
    const file = pickFileForWallMs(ms);
    const current = deps.preview.value;
    if (file && current?.wholeFile && current.sourcePath === file.path && deps.playerRef.value) {
      // 同一整场已在播：不重建播放器，直接改播放位置
      deps.playerRef.value.seekToWall(ms);
      return;
    }
    if (!file) {
      ElMessage.info('该场没有匹配到录播文件，无法跳转');
      return;
    }
    void deps.openPreview({
      sourcePath: file.path,
      title: `跳转定位：${file.file_name}`,
      seekWallMs: ms,
      durationMs: 0,
      contextMs: SEEK_WINDOW_MS,
    });
  }

  // ---- 时间轴拖动浏览：拖动中只有整场直服才逐次定位，其余情况松手才开窗口 ----
  // 非整场预览（段级现转/产物）每次跳转都要后端现转一段视频，拖动中逐次定位
  // 会打出转码风暴；scrub-end 时才用现有 seekPreviewTo 一次定位。

  function onScrubStart(): void {
    // 拖动浏览期间视频暂停，松手后保持暂停（剪辑软件的通行行为）
    deps.playerRef.value?.pause();
  }

  function onScrubSeek(ms: number): void {
    const file = pickFileForWallMs(ms);
    const current = deps.preview.value;
    if (file && current?.wholeFile && current.sourcePath === file.path) {
      deps.playerRef.value?.seekToWall(ms);
    }
  }

  function onScrubEnd(ms: number): void {
    seekPreviewTo(ms, true);
  }

  return {
    holdPauseOnLoad,
    pickFileForWallMs,
    onPreviewFile,
    onPreviewSegment,
    onPreviewOutput,
    seekPreviewTo,
    onScrubStart,
    onScrubSeek,
    onScrubEnd,
  };
}
