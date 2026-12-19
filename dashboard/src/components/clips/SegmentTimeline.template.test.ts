// SegmentTimeline.vue 交互语义的源码结构守护测试
//
// 挂载级交互测试见 SegmentTimeline.test.ts（happy-dom + measureRect 注入缝）；
// 本文件锁的是源码里的关键结构，防止重构时交互语义无声漂移。
//
// 守护的语义：时间轴必须自解释——拖动浏览看画面、Ctrl 拖动建段、段块选中跳段
// 起点、播放头实时显示、调边把手常显。历史教训：双击建段只靠标题旁一行灰色小字
// 提示，用户完全发现不了（等于功能不存在）；这里同时锁死"双击建段不得回归"。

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

  it('建段入口是显式的 Ctrl+按住拖动：划区间后抛出 create，阈值与最短时长仍在', () => {
    expect(sfcSource).toContain('pointerIntent(event.ctrlKey');
    expect(sfcSource).toContain("emit('create'");
    expect(sfcSource).toContain('DRAG_THRESHOLD_PX');
    expect(sfcSource).toContain('MIN_CREATE_SPAN_MS');
  });

  it('拖动浏览：scrub-start/scrub-seek/scrub-end 接到页面，拖动中暂停视频', () => {
    expect(sfcSource).toContain("emit('scrub-start')");
    expect(sfcSource).toContain("emit('scrub-seek', Math.round(ms))");
    expect(sfcSource).toContain("emit('scrub-end', Math.round(ms))");
    expect(clipsSource).toContain('@scrub-start="onScrubStart"');
    expect(clipsSource).toContain('@scrub-seek="onScrubSeek"');
    expect(clipsSource).toContain('@scrub-end="onScrubEnd"');
    // 拖动浏览开始即暂停视频（松手保持暂停，剪辑软件通行行为）
    expect(clipsSource).toMatch(/function onScrubStart\(\): void \{[\s\S]*?pause\(\)/);
  });

  it('拖动中逐次定位只走整场直服：非整场预览不在拖动中开新窗口', () => {
    expect(clipsSource).toMatch(
      /function onScrubSeek\(ms: number\): void \{[\s\S]*?current\?\.wholeFile[\s\S]*?seekToWall\(ms\)/,
    );
    // 松手跳转带 holdPause=true：本次加载不自动开播（行为级测试在 ClipPreviewPlayer.test.ts）
    expect(clipsSource).toMatch(
      /function onScrubEnd\(ms: number\): void \{\s*seekPreviewTo\(ms, true\);/,
    );
  });

  it('拖动浏览结束的开窗不自动播放：标记交给播放器 autoPlayOnLoad，其他入口不受影响', () => {
    expect(clipsSource).toContain(':pause-on-load="holdPauseOnLoad"');
    expect(clipsSource).toMatch(/function seekPreviewTo\(ms: number, holdPause = false\): void/);
    // 其余预览入口显式清标记，自动播放行为不变
    expect(clipsSource.match(/holdPauseOnLoad\.value = false/g)).toHaveLength(3);
    // 拖动浏览路径上没有别处会把标记提前改回 false
    expect(clipsSource).not.toMatch(/holdPauseOnLoad\.value = true;/);
  });

  it('拖动中的定位按动画帧合并（rAF 节流），标尺与轨道都接入拖动浏览', () => {
    expect(sfcSource).toContain('createFrameThrottle');
    expect(sfcSource).toContain('@pointerdown="onRulerPointerDown"');
    expect(sfcSource).toContain('@pointerdown="onTrackPointerDown"');
  });

  it('单击空白跳转：整体走 scrub 序列落地（页面侧仍以 seekPreviewTo 收口）', () => {
    expect(sfcSource).toContain("(e: 'seek', startMs: number): void;");
    expect(clipsSource).toContain('function seekPreviewTo');
  });

  it('播放头：组件接收 playheadMs 并渲染，标尺上有可抓手柄；位置映射在播放器组件内完成', () => {
    expect(sfcSource).toContain('playheadMs: number | null;');
    expect(sfcSource).toContain('class="clip-playhead"');
    // 标尺在轨道上方，头部小三角即抓取目标（可见、可抓、cursor 表明可拖）
    expect(sfcSource).toContain('clip-playhead-head');
    expect(sfcSource).toContain('cursor: ew-resize');
    const template = sfcSource.slice(sfcSource.indexOf('<template>'));
    expect(template.indexOf('class="clip-ruler"')).toBeLessThan(
      template.indexOf('class="clip-track"'),
    );
    expect(sfcSource).toMatch(/clip-ruler"\s+@pointerdown="onRulerPointerDown"/s);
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

  it('连续缩放：视图窗口纯函数承载，快捷键与滚轮接入，可回到全场', () => {
    expect(sfcSource).toContain('zoomAroundAnchor');
    // 滚轮监听在包住标尺与轨道的容器上，手柄等子元素上也不漏（防浏览器页面缩放）
    expect(sfcSource).toContain('class="clip-body" @wheel="onWheel"');
    expect(sfcSource.match(/@wheel="onWheel"/g)).toHaveLength(1);
    expect(sfcSource).toContain('zoomFull');
    expect(sfcSource).toContain('显示全场');
    expect(sfcSource).toContain("event.key === '\\\\'");
  });

  it('选中段可见性：平移/放大逻辑在 ensureSegmentVisible，选中变化时应用', () => {
    expect(sfcSource).toContain('ensureSegmentVisible(');
  });

  it('换场重置缩放窗口：场次起点变化时 view 作废回全场视图', () => {
    expect(sfcSource).toMatch(
      /watch\(\s*\(\) => props\.sessionStartMs,\s*\(\) => \{\s*view\.value = null;/,
    );
  });

  it('概览条是纯小地图：窗口拖动平移，全场视图下不响应指针', () => {
    expect(sfcSource).toContain('class="clip-overview-window"');
    expect(sfcSource).toContain('onOverviewPointerDown');
    expect(sfcSource).toMatch(/if \(event\.button !== 0 \|\| view\.value === null\) return;/);
  });

  it('键盘导航随页面激活态启停（keep-alive），剪辑点跳转用 cutPointsOf', () => {
    expect(sfcSource).toMatch(/onDeactivated\(\(\) => \{\s*keyboardActive\.value = false;/);
    expect(sfcSource).toContain('isEditableTarget(event)');
    expect(sfcSource).toContain('cutPointsOf(props.segments)');
    expect(sfcSource).toContain("event.key === 'Home'");
    expect(sfcSource).toContain("event.key === 'End'");
    expect(sfcSource).toContain("'ArrowDown'");
    expect(sfcSource).toContain("'ArrowUp'");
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

  it('悬停时刻显示：指针所指时刻的细线与标签，以场次起点为基准', () => {
    expect(sfcSource).toContain('class="clip-hover-label"');
    expect(sfcSource).toContain('formatRelClock(hoverShowMs - sessionStartMs)');
    // 悬停监听在包住标尺与轨道的容器上：指针停在播放头头部等子元素上时标签照常显示
    expect(sfcSource).toMatch(
      /class="clip-body" @wheel="onWheel" @pointermove="onHoverMove" @pointerleave="onHoverLeave"/,
    );
    expect(sfcSource.match(/@pointermove="onHoverMove"/g)).toHaveLength(1);
  });
});
