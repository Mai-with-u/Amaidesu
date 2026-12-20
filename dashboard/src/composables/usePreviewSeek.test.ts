/**
 * usePreviewSeek 组合式测试：mock 依赖注入驱动，验证选文件判定、整场直服
 * 与开窗策略、无文件提示、拖动浏览暂停标记的置位/清除时序、scrub 中不重开窗。
 */
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ref, type Ref } from 'vue';

const mocks = vi.hoisted(() => ({
  ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}));

vi.mock('element-plus', () => ({ ElMessage: mocks.ElMessage }));

import {
  usePreviewSeek,
  REVIEW_CONTEXT_MS,
  SEEK_WINDOW_MS,
  type OpenPreviewParams,
  type PreviewPlayerHandle,
} from '@/composables/usePreviewSeek';
import type { ClipPreviewState, ClipSegment, RecordingFileInfo } from '@/types/clips';

function file(partial: Partial<RecordingFileInfo> & { path: string }): RecordingFileInfo {
  return {
    file_name: partial.path,
    started_at_ms: 0,
    ...partial,
  } as RecordingFileInfo;
}

function segment(partial: Partial<ClipSegment> & { id: number }): ClipSegment {
  return {
    live_session_id: 7,
    origin: 'ai',
    start_ms: 0,
    end_ms: 0,
    title: `段${partial.id}`,
    reason: '',
    status: 'suggested',
    output_path: '',
    error_message: '',
    created_at_ms: 0,
    updated_at_ms: 0,
    ...partial,
  };
}

function wholePreview(sourcePath: string): ClipPreviewState {
  return {
    src: '/api/v1/clips/preview?path=x',
    title: 't',
    seekS: 0,
    durationS: null,
    wallStartMs: 0,
    sourcePath,
    wholeFile: true,
  };
}

function harness(options: {
  recordings?: RecordingFileInfo[];
  preview?: ClipPreviewState | null;
  hasPlayer?: boolean;
}) {
  const recordings: Ref<RecordingFileInfo[]> = ref(options.recordings ?? []);
  const preview: Ref<ClipPreviewState | null> = ref(options.preview ?? null);
  const player: PreviewPlayerHandle = {
    seekToWall: vi.fn(),
    pause: vi.fn(),
  };
  const playerRef: Ref<PreviewPlayerHandle | null> = ref(
    options.hasPlayer === false ? null : player,
  );
  const openCalls: OpenPreviewParams[] = [];
  const openPreview = vi.fn(async (params: OpenPreviewParams) => {
    openCalls.push(params);
  });
  const composable = usePreviewSeek({
    recordings,
    preview,
    playerRef,
    openPreview,
    outputsOf: (seg: ClipSegment) =>
      seg.output_path ? seg.output_path.split('\n').filter(Boolean) : [],
  });
  return { recordings, preview, player, playerRef, openPreview, openCalls, ...composable };
}

describe('usePreviewSeek', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  describe('pickFileForWallMs 选文件', () => {
    it('多文件场选起点不晚于目标时刻的最近一份', () => {
      const h = harness({
        recordings: [
          file({ path: 'a.flv', started_at_ms: 0 }),
          file({ path: 'b.flv', started_at_ms: 600_000 }),
          file({ path: 'c.flv', started_at_ms: 1_200_000 }),
        ],
      });
      expect(h.pickFileForWallMs(700_000)?.path).toBe('b.flv');
      expect(h.pickFileForWallMs(1_300_000)?.path).toBe('c.flv');
    });

    it('时刻早于所有文件起点时回落第一份', () => {
      const h = harness({
        recordings: [
          file({ path: 'a.flv', started_at_ms: 100_000 }),
          file({ path: 'b.flv', started_at_ms: 600_000 }),
        ],
      });
      expect(h.pickFileForWallMs(50_000)?.path).toBe('a.flv');
    });

    it('没有文件时返回 undefined', () => {
      const h = harness({});
      expect(h.pickFileForWallMs(0)).toBeUndefined();
    });
  });

  describe('seekPreviewTo 定位策略', () => {
    it('同一整场直服在播时直接改播放位置，不重开预览', () => {
      const h = harness({
        recordings: [file({ path: 'a.flv', started_at_ms: 0 })],
        preview: wholePreview('a.flv'),
      });
      h.seekPreviewTo(123_000);
      expect(h.player.seekToWall).toHaveBeenCalledWith(123_000);
      expect(h.openPreview).not.toHaveBeenCalled();
    });

    it('整场直服但换文件（跳到另一份覆盖的时段）时开现转窗口', () => {
      const h = harness({
        recordings: [
          file({ path: 'a.flv', started_at_ms: 0 }),
          file({ path: 'b.flv', started_at_ms: 600_000 }),
        ],
        preview: wholePreview('a.flv'),
      });
      h.seekPreviewTo(700_000);
      expect(h.player.seekToWall).not.toHaveBeenCalled();
      expect(h.openPreview).toHaveBeenCalledWith({
        sourcePath: 'b.flv',
        title: '跳转定位：b.flv',
        seekWallMs: 700_000,
        durationMs: 0,
        contextMs: SEEK_WINDOW_MS,
      });
    });

    it('非整场预览时开 ±30 秒现转窗口', () => {
      const h = harness({
        recordings: [file({ path: 'a.flv', started_at_ms: 0 })],
        preview: null,
      });
      h.seekPreviewTo(60_000);
      expect(h.openPreview).toHaveBeenCalledWith({
        sourcePath: 'a.flv',
        title: '跳转定位：a.flv',
        seekWallMs: 60_000,
        durationMs: 0,
        contextMs: SEEK_WINDOW_MS,
      });
    });

    it('无匹配文件时提示且不开窗', () => {
      const h = harness({});
      h.seekPreviewTo(0);
      expect(h.openPreview).not.toHaveBeenCalled();
      expect(h.player.seekToWall).not.toHaveBeenCalled();
      expect(mocks.ElMessage.info).toHaveBeenCalledWith('该场没有匹配到录播文件，无法跳转');
    });
  });

  describe('预览入口', () => {
    it('onPreviewFile 打开整段素材、自由浏览，不带上下文窗口', () => {
      const h = harness({ recordings: [file({ path: 'a.flv', started_at_ms: 45_000 })] });
      h.onPreviewFile(h.recordings.value[0]!);
      expect(h.openPreview).toHaveBeenCalledWith({
        sourcePath: 'a.flv',
        title: '整段素材：a.flv',
        seekWallMs: 45_000,
        durationMs: null,
      });
    });

    it('onPreviewSegment 打开源片段窗口（前后各 5 秒上下文）', () => {
      const h = harness({ recordings: [file({ path: 'a.flv', started_at_ms: 0 })] });
      h.onPreviewSegment(segment({ id: 1, start_ms: 10_000, end_ms: 70_000, title: '' }));
      expect(h.openPreview).toHaveBeenCalledWith({
        sourcePath: 'a.flv',
        title: '源片段：未命名段',
        seekWallMs: 10_000,
        durationMs: 60_000,
        contextMs: REVIEW_CONTEXT_MS,
      });
    });

    it('onPreviewSegment 无文件时提示且不开窗', () => {
      const h = harness({});
      h.onPreviewSegment(segment({ id: 1 }));
      expect(h.openPreview).not.toHaveBeenCalled();
      expect(mocks.ElMessage.info).toHaveBeenCalledWith('该场没有匹配到录播文件，无法预览');
    });

    it('onPreviewOutput 打开产物并以段起点作墙钟映射；无产物静默返回', () => {
      const h = harness({});
      h.onPreviewOutput(segment({ id: 1, start_ms: 10_000, end_ms: 70_000 }));
      expect(h.openPreview).not.toHaveBeenCalled();

      h.onPreviewOutput(
        segment({ id: 2, start_ms: 10_000, end_ms: 70_000, output_path: 'out.mp4' }),
      );
      expect(h.openPreview).toHaveBeenCalledWith({
        sourcePath: 'out.mp4',
        title: '产物：段2',
        seekWallMs: 10_000,
        durationMs: 60_000,
        wallStartMs: 10_000,
      });
    });
  });

  describe('holdPauseOnLoad 暂停标记时序', () => {
    it('scrub-end 置位，随后的普通预览入口显式清回 false', () => {
      const h = harness({
        recordings: [file({ path: 'a.flv', started_at_ms: 0 })],
        preview: wholePreview('a.flv'),
      });
      expect(h.holdPauseOnLoad.value).toBe(false);
      h.onScrubEnd(50_000);
      expect(h.holdPauseOnLoad.value).toBe(true);
      h.onPreviewSegment(segment({ id: 1 }));
      expect(h.holdPauseOnLoad.value).toBe(false);
    });

    it('seekPreviewTo 每次都重设标记：holdPause=false 的普通跳转清掉残留', () => {
      const h = harness({
        recordings: [file({ path: 'a.flv', started_at_ms: 0 })],
        preview: wholePreview('a.flv'),
      });
      h.onScrubEnd(50_000);
      expect(h.holdPauseOnLoad.value).toBe(true);
      h.seekPreviewTo(60_000, false);
      expect(h.holdPauseOnLoad.value).toBe(false);
    });
  });

  describe('时间轴拖动浏览事件', () => {
    // 结构守护（自 Clips.template.test.ts 随代码迁来）：scrub-seek 的整场直服门
    // 必须保留——拖动中只有整场直服才逐次定位，防止非整场预览打出转码风暴
    const source = readFileSync(
      fileURLToPath(new URL('./usePreviewSeek.ts', import.meta.url)),
      'utf-8',
    );

    it('onScrubSeek 函数体保留整场直服门：wholeFile 匹配才 seekToWall', () => {
      expect(source).toMatch(
        /function onScrubSeek\(ms: number\): void \{[\s\S]*?current\?\.wholeFile[\s\S]*?seekToWall\(ms\)/,
      );
    });

    // 结构守护（自 SegmentTimeline.template.test.ts 随代码迁来）：拖动浏览开始
    // 即暂停视频（松手保持暂停，剪辑软件通行行为）
    it('onScrubStart 函数体调用 pause 暂停播放器', () => {
      expect(source).toMatch(/function onScrubStart\(\): void \{[\s\S]*?pause\(\)/);
    });

    // 结构守护（自 SegmentTimeline.template.test.ts 随代码迁来）：松手跳转带
    // holdPause=true，本次加载不自动开播（行为级测试在 ClipPreviewPlayer.test.ts）
    it('onScrubEnd 以 holdPause=true 收口到 seekPreviewTo', () => {
      expect(source).toMatch(
        /function onScrubEnd\(ms: number\): void \{\s*seekPreviewTo\(ms, true\);/,
      );
    });

    // 结构守护（自 SegmentTimeline.template.test.ts 随代码迁来）：时间轴跳转
    // 保持 holdPause 可选参数签名
    it('seekPreviewTo 保留 holdPause 可选参数签名', () => {
      expect(source).toMatch(/function seekPreviewTo\(ms: number, holdPause = false\): void/);
    });

    // 结构守护（自 SegmentTimeline.template.test.ts 随代码迁来）：标记纪律——
    // 三个预览入口各显式清一次标记（自动播放行为不变），置位只发生在
    // seekPreviewTo 的 holdPause 参数，没有别处把标记提前改回 false
    it('holdPauseOnLoad 标记纪律：预览入口恰好清 3 次，无直接置 true', () => {
      expect(source.match(/holdPauseOnLoad\.value = false/g)).toHaveLength(3);
      expect(source).not.toMatch(/holdPauseOnLoad\.value = true;/);
    });

    it('scrub-start 暂停播放器', () => {
      const h = harness({});
      h.onScrubStart();
      expect(h.player.pause).toHaveBeenCalledOnce();
    });

    it('拖动中只有整场直服才逐次定位，否则不动播放器也不开窗', () => {
      const whole = harness({
        recordings: [file({ path: 'a.flv', started_at_ms: 0 })],
        preview: wholePreview('a.flv'),
      });
      whole.onScrubSeek(80_000);
      expect(whole.player.seekToWall).toHaveBeenCalledWith(80_000);
      expect(whole.openPreview).not.toHaveBeenCalled();

      const ranged = harness({
        recordings: [file({ path: 'a.flv', started_at_ms: 0 })],
        preview: null,
      });
      ranged.onScrubSeek(80_000);
      expect(ranged.player.seekToWall).not.toHaveBeenCalled();
      expect(ranged.openPreview).not.toHaveBeenCalled();
    });

    it('scrub-end 以 holdPause=true 一次定位', () => {
      const h = harness({
        recordings: [file({ path: 'a.flv', started_at_ms: 0 })],
        preview: null,
      });
      h.onScrubEnd(90_000);
      expect(h.openPreview).toHaveBeenCalledTimes(1);
      expect(h.openPreview.mock.calls[0]?.[0]).toMatchObject({ seekWallMs: 90_000 });
      expect(h.holdPauseOnLoad.value).toBe(true);
    });
  });
});
