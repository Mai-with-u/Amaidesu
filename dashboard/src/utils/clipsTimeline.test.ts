// clipsTimeline.ts 纯函数单测（node 环境）
import { describe, expect, it } from 'vitest';
import { MIN_SPAN_MS } from './clipSegments';
import {
  centerWindowOn,
  chooseTickStepMs,
  clampWindow,
  createFrameThrottle,
  cutPointsOf,
  DRAG_THRESHOLD_PX,
  ensureMsVisible,
  ensureSegmentVisible,
  MIN_WINDOW_SPAN_MS,
  nextCutPointMs,
  panWindow,
  pointerIntent,
  prevCutPointMs,
  rulerTicks,
  rulerSubTicks,
  snapEdge,
  snapSegmentEdgesMs,
  SNAP_THRESHOLD_PX,
  zoomAroundAnchor,
} from './clipsTimeline';

// 测试场次：起点 1000、时长 4 小时
const SESSION_START = 1_000;
const SESSION_END = SESSION_START + 4 * 3_600_000;

describe('视图窗口缩放', () => {
  it('锚点不变性：指针所指时刻缩放前后落在窗口内的同一比例位置', () => {
    const win = { startMs: SESSION_START, endMs: SESSION_START + 3_600_000 };
    const anchor = win.startMs + (win.endMs - win.startMs) * 0.25;
    const zoomed = zoomAroundAnchor(win, anchor, 0.5, SESSION_START, SESSION_END);
    const ratioBefore = (anchor - win.startMs) / (win.endMs - win.startMs);
    const ratioAfter = (anchor - zoomed.startMs) / (zoomed.endMs - zoomed.startMs);
    expect(ratioAfter).toBeCloseTo(ratioBefore, 6);
  });

  it('缩小不越过场次范围，放大不窄于下限', () => {
    const win = { startMs: SESSION_START, endMs: SESSION_START + MIN_WINDOW_SPAN_MS };
    const zoomedOut = zoomAroundAnchor(win, SESSION_START, 1000, SESSION_START, SESSION_END);
    expect(zoomedOut.startMs).toBe(SESSION_START);
    expect(zoomedOut.endMs - zoomedOut.startMs).toBeLessThanOrEqual(SESSION_END - SESSION_START);
    const zoomedIn = zoomAroundAnchor(win, SESSION_START, 0.0001, SESSION_START, SESSION_END);
    expect(zoomedIn.endMs - zoomedIn.startMs).toBe(MIN_WINDOW_SPAN_MS);
  });

  it('平移越界夹取：窗口位置收回场次内，跨度不变', () => {
    const win = { startMs: SESSION_START, endMs: SESSION_START + 600_000 };
    expect(panWindow(win, -999_999_999, SESSION_START, SESSION_END).startMs).toBe(SESSION_START);
    const maxStart = SESSION_END - 600_000;
    expect(panWindow(win, 999_999_999, SESSION_START, SESSION_END).startMs).toBe(maxStart);
    expect(panWindow(win, 999_999_999, SESSION_START, SESSION_END).endMs).toBe(SESSION_END);
  });

  it('夹取保宽平移：窗口出界时整体收回场次内，跨度不变', () => {
    const win = { startMs: SESSION_END - 1_000, endMs: SESSION_END + 500 };
    const clamped = clampWindow(win, SESSION_START, SESSION_END);
    expect(clamped.endMs).toBe(SESSION_END);
    expect(clamped.endMs - clamped.startMs).toBe(win.endMs - win.startMs);
  });

  it('居中与最小平移：窗口外的时刻被带进视野，窗口内不动', () => {
    const win = { startMs: SESSION_START, endMs: SESSION_START + 600_000 };
    const center = centerWindowOn(win, SESSION_START + 300_000, SESSION_START, SESSION_END);
    expect((center.startMs + center.endMs) / 2).toBe(SESSION_START + 300_000);
    const target = SESSION_START + 700_000;
    const moved = ensureMsVisible(win, target, SESSION_START, SESSION_END);
    expect(moved.startMs).toBeLessThanOrEqual(target);
    expect(moved.endMs).toBeGreaterThanOrEqual(target);
    expect(ensureMsVisible(win, SESSION_START + 100, SESSION_START, SESSION_END)).toBe(win);
  });
});

describe('标尺刻度', () => {
  it('步长换挡：跨度与宽度决定最小步长，保证标签间距', () => {
    // 4 小时摊在 800px：80px 间距需要 24 分钟 → 30 分钟步长
    expect(chooseTickStepMs(4 * 3_600_000, 800)).toBe(1_800_000);
    // 1.5 秒摊在 800px：80px 需要 150ms → 1 秒步长（最细档）
    expect(chooseTickStepMs(MIN_WINDOW_SPAN_MS, 800)).toBe(1_000);
    // 宽度为 0 时按 1px 兜底，选最粗步长不炸
    expect(chooseTickStepMs(4 * 3_600_000, 0)).toBe(3_600_000);
  });

  it('标签基准 = 场次起点：刻度对齐到步长整数倍，标签是自开播起的相对时刻', () => {
    // 视图窗口故意不与步长对齐（起点偏移 37 秒），刻度仍从自开播起的整分钟处生成
    const viewStart = SESSION_START + 37_000;
    const ticks = rulerTicks(viewStart, viewStart + 600_000, SESSION_START, 60_000);
    expect(ticks[0].relMs).toBe(60_000);
    expect(ticks[0].label).toBe('1:00');
    expect(ticks[ticks.length - 1].relMs).toBe(600_000);
    expect(ticks.every(t => t.relMs % 60_000 === 0)).toBe(true);
  });

  it('次刻度：主步长 5 等分、不与主刻度重合、只在视图范围内', () => {
    const viewStart = SESSION_START + 60_000;
    const viewEnd = viewStart + 120_000;
    const subs = rulerSubTicks(viewStart, viewEnd, SESSION_START, 60_000);
    expect(subs.length).toBeGreaterThan(0);
    for (const wallMs of subs) {
      const relMs = wallMs - SESSION_START;
      expect(relMs % 12_000).toBe(0);
      expect(relMs % 60_000).not.toBe(0);
      expect(relMs).toBeGreaterThanOrEqual(60_000);
      expect(relMs).toBeLessThanOrEqual(180_000);
    }
  });
});

describe('剪辑点跳转', () => {
  const segments = [
    { start_ms: 10_000, end_ms: 20_000, status: 'confirmed' },
    { start_ms: 40_000, end_ms: 50_000, status: 'dismissed' }, // 弃用段不算剪辑点
    { start_ms: 30_000, end_ms: 60_000, status: 'suggested' },
  ];

  it('剪辑点集合 = 未弃用段的起终点去重升序', () => {
    expect(cutPointsOf(segments)).toEqual([10_000, 20_000, 30_000, 60_000]);
  });

  it('下一个/上一个剪辑点：严格晚于/早于基准的最近一个', () => {
    const points = cutPointsOf(segments);
    expect(nextCutPointMs(points, 20_000)).toBe(30_000);
    expect(prevCutPointMs(points, 20_000)).toBe(10_000);
    expect(nextCutPointMs(points, 60_000)).toBe(null);
    expect(prevCutPointMs(points, 10_000)).toBe(null);
  });
});

describe('按下动作判定与拖动阈值', () => {
  it('Ctrl 按下 = 划区间，否则 = 拖动浏览', () => {
    expect(pointerIntent(true)).toBe('range');
    expect(pointerIntent(false)).toBe('scrub');
  });

  it('拖动阈值与最短建段时长保持既有值', () => {
    expect(DRAG_THRESHOLD_PX).toBe(4);
    expect(MIN_SPAN_MS).toBe(5000); // 划区间建段的下限与段最短时长是同一口径
  });
});

describe('选中段可见性', () => {
  it('段在视图内且足够宽时不动', () => {
    const win = { startMs: SESSION_START, endMs: SESSION_START + 600_000 };
    const seg = { start_ms: SESSION_START + 100_000, end_ms: SESSION_START + 400_000 };
    expect(ensureSegmentVisible(win, seg, SESSION_START, SESSION_END)).toBe(win);
  });

  it('段过窄（不足三成）时放大到段占八成宽（两侧各留一成）', () => {
    const win = { startMs: SESSION_START, endMs: SESSION_START + 600_000 };
    const seg = { start_ms: SESSION_START + 100_000, end_ms: SESSION_START + 130_000 };
    const next = ensureSegmentVisible(win, seg, SESSION_START, SESSION_END);
    const segSpan = seg.end_ms - seg.start_ms;
    // 目标跨度 = 段长 / 0.8；段居中（允许受场次边界夹取）
    expect(next.endMs - next.startMs).toBe(Math.ceil(segSpan / 0.8));
    expect(next.startMs).toBeLessThanOrEqual(seg.start_ms);
    expect(next.endMs).toBeGreaterThanOrEqual(seg.end_ms);
  });

  it('段在视图外时平移到可见；窗口跨度受缩放下限约束', () => {
    const win = { startMs: SESSION_START, endMs: SESSION_START + 600_000 };
    const seg = { start_ms: SESSION_START + 1_000_000, end_ms: SESSION_START + 1_050_000 };
    const next = ensureSegmentVisible(win, seg, SESSION_START, SESSION_END);
    expect(next.startMs).toBeLessThanOrEqual(seg.start_ms);
    expect(next.endMs).toBeGreaterThanOrEqual(seg.end_ms);
    expect(next.endMs - next.startMs).toBeGreaterThanOrEqual(MIN_WINDOW_SPAN_MS);
  });
});

describe('吸附判定', () => {
  // 阈值内取最近对象；指针本身的位置用"离最近整秒 0.6 秒"摆，避免整秒网格抢走比较
  const SESSION_START = 1_000;
  const targets = {
    playheadMs: SESSION_START + 150_300,
    segmentEdgesMs: [SESSION_START + 100_000, SESSION_START + 200_000],
    sessionStartMs: SESSION_START,
  };

  it('无对象（无播放头、无段）时只做整秒取整，同样受阈值约束', () => {
    const empty = { playheadMs: null, segmentEdgesMs: [], sessionStartMs: SESSION_START };
    // 指针在整秒 60.0 处：静默取整到整秒（不算对齐到对象，不显示提示线）
    expect(snapEdge(SESSION_START + 60_000, 50, empty)).toEqual({
      ms: SESSION_START + 60_000,
      alignedToObject: false,
    });
    // 指针离任何整秒超过阈值：不吸附
    expect(snapEdge(SESSION_START + 60_600, 50, empty)).toBeNull();
  });

  it('阈值外不吸附（对象与整秒都不在阈值内）', () => {
    // 6px × 50ms/px = 300ms；指针距播放头 301ms（距整秒 399ms）
    expect(snapEdge(SESSION_START + 150_601, 50, targets)).toBeNull();
  });

  it('阈值内有多个对象取最近，对象优先于整秒', () => {
    // 指针距播放头 300ms、距整秒（151.0）400ms、距段边缘很远 → 吸播放头
    expect(snapEdge(SESSION_START + 150_600, 50, targets)).toEqual({
      ms: SESSION_START + 150_300,
      alignedToObject: true,
    });
    // 指针距播放头 50ms、距整秒（150.0）250ms——两者都在阈值内，取最近的对象
    expect(snapEdge(SESSION_START + 150_250, 50, targets)).toEqual({
      ms: SESSION_START + 150_300,
      alignedToObject: true,
    });
    // 指针距段终点 200ms、距整秒（200.0）200ms（并列，先出现的段边缘胜出）→ 吸段终点
    expect(snapEdge(SESSION_START + 199_800, 50, targets)).toEqual({
      ms: SESSION_START + 200_000,
      alignedToObject: true,
    });
  });

  it('未命中对象时静默取整到最近整秒：阈值内才取整，且不算对齐到对象', () => {
    // 指针在 150.9 秒：距整秒 151.0 为 100ms，距播放头 600ms → 整秒取整
    expect(snapEdge(SESSION_START + 150_900, 50, targets)).toEqual({
      ms: SESSION_START + 151_000,
      alignedToObject: false,
    });
  });

  it('吸附阈值保持 6 CSS 像素', () => {
    expect(SNAP_THRESHOLD_PX).toBe(6);
  });
});

describe('吸附目标段边缘', () => {
  const segments = [
    { id: 1, start_ms: 10_000, end_ms: 20_000 },
    { id: 2, start_ms: 40_000, end_ms: 50_000 },
    { id: 3, start_ms: 60_000, end_ms: 70_000 },
  ];

  it('收集所有段的起点与终点', () => {
    expect(snapSegmentEdgesMs(segments, null)).toEqual([
      10_000, 20_000, 40_000, 50_000, 60_000, 70_000,
    ]);
  });

  it('正在拖的段自身边缘不算目标', () => {
    expect(snapSegmentEdgesMs(segments, 2)).toEqual([10_000, 20_000, 60_000, 70_000]);
    expect(snapSegmentEdgesMs(segments, null)).toEqual(snapSegmentEdgesMs(segments, 999));
  });
});

describe('定位合并器', () => {
  it('一帧内多次 push 只执行最后一次（最新值）', () => {
    const executed: number[] = [];
    // 手动帧队列：push 排帧，跑一帧才真正执行
    const frameQueue: Array<() => void> = [];
    const throttle = createFrameThrottle(
      value => executed.push(value),
      run => {
        frameQueue.push(run);
      },
    );
    const runFrame = (): void => {
      const run = frameQueue.shift();
      run?.();
    };
    throttle.push(0);
    throttle.push(1); // 同帧内的后值覆盖前值
    runFrame();
    throttle.push(10);
    throttle.push(11);
    runFrame();
    expect(executed).toEqual([1, 11]);
    throttle.stop();
  });

  it('stop 丢弃未执行的待定值', () => {
    const executed: number[] = [];
    const frameQueue: Array<() => void> = [];
    const throttle = createFrameThrottle(
      value => executed.push(value),
      run => {
        frameQueue.push(run);
      },
    );
    throttle.push(7);
    throttle.stop();
    for (const run of frameQueue) run();
    expect(executed).toEqual([]);
  });
});
