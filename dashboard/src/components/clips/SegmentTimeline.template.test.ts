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
    // 最短时长引用口径常量 MIN_SPAN_MS（utils/clipSegments），不再有本地字面量
    expect(sfcSource).toContain('MIN_SPAN_MS');
    expect(sfcSource).not.toContain('5 * 1000');
  });

  it('拖动浏览：scrub-start/scrub-seek/scrub-end 接到页面（onScrubStart/Seek/End 函数体守护在 usePreviewSeek 测试）', () => {
    expect(sfcSource).toContain("emit('scrub-start')");
    expect(sfcSource).toContain("emit('scrub-seek', Math.round(ms))");
    expect(sfcSource).toContain("emit('scrub-end', Math.round(ms))");
    expect(clipsSource).toContain('@scrub-start="onScrubStart"');
    expect(clipsSource).toContain('@scrub-seek="onScrubSeek"');
    expect(clipsSource).toContain('@scrub-end="onScrubEnd"');
  });

  it('拖动浏览结束的开窗不自动播放：标记经 :pause-on-load 交给播放器（seekPreviewTo 与标记纪律守护在 usePreviewSeek 测试）', () => {
    expect(clipsSource).toContain(':pause-on-load="holdPauseOnLoad"');
  });

  it('拖动中的定位按动画帧合并（rAF 节流），标尺与轨道都接入拖动浏览', () => {
    expect(sfcSource).toContain('createFrameThrottle');
    expect(sfcSource).toContain('@pointerdown="onRulerPointerDown"');
    expect(sfcSource).toContain('@pointerdown="onTrackPointerDown"');
  });

  it('单击空白跳转：整体走 scrub 序列落地（序列终点是 seekPreviewTo，函数体守护在 usePreviewSeek 测试）', () => {
    expect(sfcSource).toContain("(e: 'seek', startMs: number): void;");
    expect(clipsSource).toContain('@seek="seekPreviewTo"');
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
    // 页面只转交播放器抛出的墙钟位置：回报动作本体在预览子域（setPlayhead），
    // 映射在 ClipPreviewPlayer 内完成，页面没有自己的播放头写入函数
    expect(clipsSource).toContain('@playhead="setPlayhead"');
    expect(clipsSource).not.toMatch(/function onPlayhead/);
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

  it('键盘导航随页面激活态启停（useKeepAliveKeydown，keep-alive），剪辑点跳转用 cutPointsOf', () => {
    expect(sfcSource).toContain('useKeepAliveKeydown(onTimelineKeydown)');
    expect(sfcSource).not.toContain('keyboardActive');
    expect(sfcSource).not.toContain('onDeactivated(');
    // 修饰键守卫：Ctrl/Meta/Alt 组合键（Ctrl+= / Ctrl+- 浏览器缩放等）不拦截
    expect(sfcSource).toMatch(
      /isEditableTarget\(event\)[\s\S]{0,200}if \(event\.ctrlKey \|\| event\.metaKey \|\| event\.altKey\) return;/,
    );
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

  it('拖段边缘：跨过拖动阈值才进 scrub 序列，单击边缘无动作，松手先 scrub-end 后 resize', () => {
    // 按下只记录状态；started 翻 true 的那一刻才发 scrub-start
    expect(sfcSource).toMatch(/state\.started = true;\s*emit\('scrub-start'\);/);
    expect(sfcSource).toMatch(
      /emit\('scrub-end', Math\.round\(edgeMs\)\);\s*emit\('resize', state\.segmentId/,
    );
    // 松手分支以 started 为条件：没拖起来什么都不抛
    expect(sfcSource).toMatch(/if \(state\.started && bounds\) \{/);
    // 松手后浏览器补发的 click 被吞掉（不选中重开预览），"只选中"走 select-only
    expect(sfcSource).toContain("emit('select-only', state.segmentId)");
    expect(sfcSource).toContain('swallowNextClick = true;');
    expect(sfcSource).toContain('@click.stop="onBlockClick(block.segment.id)"');
    // 吞掉标志不能卡死：pointercancel 与三类 pointerdown（标尺/轨道/段边）都复位
    // （排除声明行 `let swallowNextClick = false;`）
    expect(sfcSource.match(/(?<!let )swallowNextClick = false;/g)).toHaveLength(5);
  });

  it('吸附：判定走 snapEdge 纯函数，目标不含正在拖的段，提示线只标对齐到对象', () => {
    expect(sfcSource).toContain('snapEdge');
    expect(sfcSource).toContain('snapSegmentEdgesMs(props.segments, excludeSegmentId)');
    expect(sfcSource).toContain('class="clip-snap-line"');
    expect(sfcSource).toContain('v-if="snapLineMs !== null"');
    // 两种对齐分开：整秒是静默取整（alignedToObject=false），只有对齐到播放头/
    // 其他段边缘才画提示线；拖段边期间播放头目标固定为按下时的位置
    expect(sfcSource).toContain('alignedToObject');
    expect(sfcSource).toContain('playheadMs: props.playheadMs,');
    // 布尔 prop 缺省被 Vue 强制转 false，"默认开"必须显式默认值
    expect(sfcSource).toContain('snapEnabled?: boolean;');
    expect(sfcSource).toContain('snapEnabled: true');
    // 拖动浏览（scrub 意图）不吸附：continueScrub 路径上没有 snap 调用
    expect(sfcSource).toMatch(
      /function continueScrub\(event: PointerEvent\): void \{\s*const ms = pointerToMs\(event\);\s*scrubMs\.value = ms;/,
    );
  });
});
