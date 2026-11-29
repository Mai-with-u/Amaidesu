// SegmentTimeline.vue 交互语义的源码结构守护测试
//
// 项目无组件挂载测试环境（无 jsdom 环境下的 vue 插件，无法编译 .vue 单文件
// 组件），按既有惯例（Sidebar.template.test.ts）降级为源码结构断言。
//
// 守护的语义：时间轴必须自解释——单击跳转、按住拖动建段、段块选中跳段起点、
// 播放头实时显示、调边把手常显。历史教训：双击建段只靠标题旁一行灰色小字提示，
// 用户完全发现不了（等于功能不存在）；这里同时锁死"双击建段不得回归"。

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const sfcSource = readFileSync(
  fileURLToPath(new URL('./SegmentTimeline.vue', import.meta.url)),
  'utf-8',
);
const clipsSource = readFileSync(
  fileURLToPath(new URL('../../views/Clips.vue', import.meta.url)),
  'utf-8',
);

describe('切片段时间轴交互', () => {
  it('双击建段已移除，不回归', () => {
    expect(sfcSource).not.toContain('@dblclick');
    expect(sfcSource).not.toContain('双击');
  });

  it('空白按下拖动建段：track 接 pointerdown，框选后抛出 create', () => {
    expect(sfcSource).toContain('@pointerdown="onTrackPointerDown"');
    expect(sfcSource).toContain("emit('create'");
    // 拖动距离阈值与最短建段时长都须存在（防止误触建段/零长段）
    expect(sfcSource).toContain('DRAG_THRESHOLD_PX');
    expect(sfcSource).toContain('MIN_CREATE_SPAN_MS');
  });

  it('单击空白跳转：抛出 seek，Clips.vue 接到播放器定位', () => {
    expect(sfcSource).toContain("(e: 'seek', startMs: number): void;");
    expect(clipsSource).toContain('@seek="seekPreviewTo"');
    expect(clipsSource).toContain('function seekPreviewTo');
  });

  it('播放头：组件接收 playheadMs 并渲染；位置映射在播放器组件内完成', () => {
    expect(sfcSource).toContain('playheadMs: number | null;');
    expect(sfcSource).toContain('class="clip-playhead"');
    expect(clipsSource).toContain(':playhead-ms="playheadMs"');
    // 页面只转交播放器抛出的墙钟位置（映射在 ClipPreviewPlayer 内）
    expect(clipsSource).toMatch(
      /function onPlayhead\(wallMs: number\): void \{\s*playheadMs\.value = wallMs;/,
    );
  });

  it('段块边缘把手常显，不再悬停才出现', () => {
    const edgeCss = sfcSource.slice(sfcSource.indexOf('.clip-block-edge {'));
    expect(edgeCss).toMatch(/\.clip-block-edge \{[\s\S]*?opacity: 0\.45/);
  });

  it('点段块选中并联动预览：接到 useClipReview 的 selectSegment', () => {
    expect(clipsSource).toContain('@select="selectSegment($event)"');
  });

  it('时间轴建段接到 useClipReview 的建段处理', () => {
    expect(clipsSource).toContain('@create="onCreate"');
  });

  it('段头滚动定位：合并视图组件收集段头 ref，选中变化时 scrollIntoView', () => {
    const streamSource = readFileSync(
      fileURLToPath(new URL('./RecordStream.vue', import.meta.url)),
      'utf-8',
    );
    expect(streamSource).toContain('setHeadEl(row.segment.id, el)');
    expect(streamSource).toContain("scrollIntoView({ block: 'nearest' })");
  });

  it('两档视图：全场概览条 + 选中段自动放大，可退回全场', () => {
    expect(sfcSource).toContain('class="clip-overview"');
    expect(sfcSource).toContain('class="clip-overview-window"');
    expect(sfcSource).toContain('显示全场');
    expect(sfcSource).toMatch(/watch\(\s*\(\) => props\.selectedId,[\s\S]*?view\.value = \{/);
  });

  it('换场重置缩放窗口：场次起点变化时 view 作废回全场视图', () => {
    expect(sfcSource).toMatch(
      /watch\(\s*\(\) => props\.sessionStartMs,\s*\(\) => \{\s*view\.value = null;/,
    );
  });

  it('密度轨：接收 density 数据，按视图渲染非零桶直方图', () => {
    expect(sfcSource).toContain(
      'density: { bucketMs: number; startedAtMs: number; counts: number[] } | null;',
    );
    expect(sfcSource).toContain('class="clip-density-bar"');
    expect(sfcSource).toMatch(/const densityBars = computed/);
    expect(clipsSource).toContain(':density="sessionDensity"');
  });

  it('素材轨：接收 materialMarkers，视图内标记可点击跳转播放', () => {
    expect(sfcSource).toContain('materialMarkers: TimelineMaterialMarker[];');
    expect(sfcSource).toContain('class="clip-material-marker"');
    expect(sfcSource).toContain("emit('seek', Math.round(marker.tsMs))");
    expect(clipsSource).toContain(':material-markers="timelineMaterialMarkers"');
  });
});
