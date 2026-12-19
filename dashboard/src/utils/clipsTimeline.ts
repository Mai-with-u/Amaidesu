/**
 * 切段时间轴的交互数学（纯函数）：视图窗口的缩放/平移/夹取、标尺刻度换挡、
 * 剪辑点跳转、空白处按下动作判定、拖段边/建段端点的吸附判定。组件只做模板与事件转接，规则都收在这里以便单测。
 *
 * 时间坐标统一墙钟毫秒；视图窗口是 [startMs, endMs] 半开区间。
 */
import { formatRelClock } from '@/utils/clipsTime';

/** 视图窗口（墙钟毫秒） */
export interface ViewWindow {
  startMs: number;
  endMs: number;
}

/** 缩放下限：视图最窄时轨道内约显示 1.5 秒（够看清帧级细节，再窄没有操作价值） */
export const MIN_WINDOW_SPAN_MS = 1500;

/** 空白处按下后移动超过该像素距离才算拖动（划区间），否则松手按单击处理 */
export const DRAG_THRESHOLD_PX = 4;

/** 划区间建段的最短时长；更短的拖动视为误触单击 */
export const MIN_CREATE_SPAN_MS = 5000;

/** 选中段放大到占轨道宽度的比例（两侧各留 10%） */
export const SEGMENT_TARGET_FRACTION = 0.8;

/** 选中段在当前视图下宽度占比低于该值时才触发放大 */
export const SEGMENT_VISIBLE_FRACTION = 0.3;

/** 标尺刻度步长候选（毫秒，升序）；选能满足最小标签间距的最小步长 */
export const TICK_STEP_CANDIDATES_MS = [
  1_000, 2_000, 5_000, 10_000, 15_000, 30_000, 60_000, 120_000, 300_000, 600_000, 900_000,
  1_800_000, 3_600_000,
] as const;

/** 标尺相邻标签的最小像素间距 */
export const MIN_LABEL_SPACING_PX = 80;

/** 把窗口夹进场次范围，且不窄于下限（夹取会保宽平移，不改变跨度） */
export function clampWindow(
  win: ViewWindow,
  sessionStartMs: number,
  sessionEndMs: number,
): ViewWindow {
  const span = Math.max(MIN_WINDOW_SPAN_MS, win.endMs - win.startMs);
  const maxStart = Math.max(sessionStartMs, sessionEndMs - span);
  const startMs = Math.min(maxStart, Math.max(sessionStartMs, win.startMs));
  return {
    startMs: Math.round(startMs),
    endMs: Math.round(Math.min(sessionEndMs, startMs + span)),
  };
}

/** 围绕锚点缩放：锚点时刻缩放前后落在同一像素位置（窗口按比例向锚点收拢/张开） */
export function zoomAroundAnchor(
  win: ViewWindow,
  anchorMs: number,
  factor: number,
  sessionStartMs: number,
  sessionEndMs: number,
): ViewWindow {
  const span = win.endMs - win.startMs;
  const nextSpan = clampMsValue(span * factor, MIN_WINDOW_SPAN_MS, sessionEndMs - sessionStartMs);
  const anchorRatio = (anchorMs - win.startMs) / span;
  let startMs = anchorMs - anchorRatio * nextSpan;
  startMs = clampMsValue(startMs, sessionStartMs, sessionEndMs - nextSpan);
  return { startMs: Math.round(startMs), endMs: Math.round(startMs + nextSpan) };
}

/** 水平平移视图（deltaMs 为正表示窗口向右移），越界夹取 */
export function panWindow(
  win: ViewWindow,
  deltaMs: number,
  sessionStartMs: number,
  sessionEndMs: number,
): ViewWindow {
  const span = win.endMs - win.startMs;
  const startMs = clampMsValue(win.startMs + deltaMs, sessionStartMs, sessionEndMs - span);
  return { startMs: Math.round(startMs), endMs: Math.round(startMs + span) };
}

/** 把窗口中心移到 centerMs（跨度不变），越界夹取 */
export function centerWindowOn(
  win: ViewWindow,
  centerMs: number,
  sessionStartMs: number,
  sessionEndMs: number,
): ViewWindow {
  const span = win.endMs - win.startMs;
  return panWindow(
    { startMs: centerMs - span / 2, endMs: centerMs + span / 2 },
    0,
    sessionStartMs,
    sessionEndMs,
  );
}

/** 覆盖某时刻的最小平移：时刻在窗口内返回原窗口，否则最小移动窗口把它带进视野 */
export function ensureMsVisible(
  win: ViewWindow,
  wallMs: number,
  sessionStartMs: number,
  sessionEndMs: number,
): ViewWindow {
  if (wallMs >= win.startMs && wallMs <= win.endMs) return win;
  return centerWindowOn(win, wallMs, sessionStartMs, sessionEndMs);
}

/** 选中段可见性保障：段宽不足轨道三成就放大到段占八成宽；否则只在不可见时平移 */
export function ensureSegmentVisible(
  win: ViewWindow,
  segment: { start_ms: number; end_ms: number },
  sessionStartMs: number,
  sessionEndMs: number,
): ViewWindow {
  const winSpan = win.endMs - win.startMs;
  const segSpan = Math.max(1, segment.end_ms - segment.start_ms);
  const visible = segment.start_ms >= win.startMs && segment.end_ms <= win.endMs;
  if (segSpan / winSpan >= SEGMENT_VISIBLE_FRACTION) {
    // 宽度足够：只需保证可见（整段进入窗口）
    if (visible) return win;
    return centerWindowOn(
      win,
      (segment.start_ms + segment.end_ms) / 2,
      sessionStartMs,
      sessionEndMs,
    );
  }
  // 放大到段占轨道八成宽（两侧各留一成）；跨度受缩放下限与场次范围约束
  const targetSpan = Math.max(MIN_WINDOW_SPAN_MS, segSpan / SEGMENT_TARGET_FRACTION);
  const startMs = clampMsValue(
    segment.start_ms - (targetSpan - segSpan) / 2,
    sessionStartMs,
    sessionEndMs - targetSpan,
  );
  return {
    startMs: Math.round(startMs),
    endMs: Math.round(Math.min(sessionEndMs, startMs + targetSpan)),
  };
}

/** 按当前视图跨度与轨道宽度选标尺步长：满足最小标签间距的最小候选 */
export function chooseTickStepMs(viewSpanMs: number, trackWidthPx: number): number {
  const minStepMs = (viewSpanMs * MIN_LABEL_SPACING_PX) / Math.max(1, trackWidthPx);
  for (const step of TICK_STEP_CANDIDATES_MS) {
    if (step >= minStepMs) return step;
  }
  return TICK_STEP_CANDIDATES_MS[TICK_STEP_CANDIDATES_MS.length - 1];
}

export interface RulerTick {
  /** 刻度的墙钟时刻 */
  wallMs: number;
  /** 自开播起的相对时刻（标签显示用） */
  relMs: number;
  label: string;
}

/**
 * 主刻度：以场次起点为基准对齐到步长整数倍，只取视图范围内的刻度。
 * 标签一律"自开播起"，不随视图窗口起点重新起算。
 */
export function rulerTicks(
  viewStartMs: number,
  viewEndMs: number,
  sessionStartMs: number,
  stepMs: number,
): RulerTick[] {
  const firstIndex = Math.ceil((viewStartMs - sessionStartMs) / stepMs);
  const lastIndex = Math.floor((viewEndMs - sessionStartMs) / stepMs);
  const ticks: RulerTick[] = [];
  for (let i = Math.max(0, firstIndex); i <= lastIndex; i++) {
    const relMs = i * stepMs;
    ticks.push({ wallMs: sessionStartMs + relMs, relMs, label: formatRelClock(relMs) });
  }
  return ticks;
}

/** 次刻度（相邻主刻度之间的细分）：主步长按 5 等分，只取视图范围 */
export function rulerSubTicks(
  viewStartMs: number,
  viewEndMs: number,
  sessionStartMs: number,
  stepMs: number,
): number[] {
  const subStep = stepMs / 5;
  const firstIndex = Math.ceil((viewStartMs - sessionStartMs) / subStep);
  const lastIndex = Math.floor((viewEndMs - sessionStartMs) / subStep);
  const subs: number[] = [];
  for (let i = Math.max(0, firstIndex); i <= lastIndex; i++) {
    const relMs = i * subStep;
    if (relMs % stepMs === 0) continue; // 与主刻度重合的跳过
    subs.push(sessionStartMs + relMs);
  }
  return subs;
}

/** 剪辑点：未弃用段的所有起点与终点（去重、升序），键盘 ↑/↓ 跳转的对象 */
export function cutPointsOf(
  segments: ReadonlyArray<{ start_ms: number; end_ms: number; status: string }>,
): number[] {
  const points = new Set<number>();
  for (const segment of segments) {
    if (segment.status === 'dismissed') continue;
    points.add(segment.start_ms);
    points.add(segment.end_ms);
  }
  return [...points].sort((a, b) => a - b);
}

/** 严格晚于 fromMs 的最近剪辑点；没有返回 null */
export function nextCutPointMs(points: readonly number[], fromMs: number): number | null {
  for (const point of points) {
    if (point > fromMs) return point;
  }
  return null;
}

/** 严格早于 fromMs 的最近剪辑点；没有返回 null */
export function prevCutPointMs(points: readonly number[], fromMs: number): number | null {
  for (let i = points.length - 1; i >= 0; i--) {
    if (points[i] < fromMs) return points[i];
  }
  return null;
}

/** 空白处按下动作：按住 Ctrl = 划区间建段，否则 = 拖动浏览 */
export function pointerIntent(ctrlKey: boolean): 'range' | 'scrub' {
  return ctrlKey ? 'range' : 'scrub';
}

/** 吸附（对齐）阈值：指针与吸附目标的屏幕距离（CSS 像素），换算成毫秒后比较 */
export const SNAP_THRESHOLD_PX = 6;

/** 吸附目标：播放头、其他段边缘、自开播起计时的整秒网格 */
export interface SnapTargets {
  /** 播放头所在时刻；null = 没有播放头（不参与吸附） */
  playheadMs: number | null;
  /** 可作为吸附目标的段边缘时刻（正在拖的段自身的边缘不放进这个列表） */
  segmentEdgesMs: readonly number[];
  /** 场次起点（墙钟毫秒）：整秒网格自此刻起计 */
  sessionStartMs: number;
}

/** 吸附结果：ms 为对齐后的时刻，alignedToObject 区分两种对齐 */
export interface SnapResult {
  /** 对齐后的时刻 */
  ms: number;
  /**
   * 是否对齐到"对象"（播放头、其他段边缘）——这类对齐显示提示线；
   * false = 只是静默取整到最近整秒（相当于剪辑软件里边界总落在整帧上，
   * 受同一阈值约束但不画提示线）
   */
  alignedToObject: boolean;
}

/**
 * 吸附判定：先在阈值内（SNAP_THRESHOLD_PX × msPerPx）找最近的对齐对象
 * （播放头、其他段边缘），命中即返回 alignedToObject=true；未命中时把指针
 * 时刻静默取整到最近整秒（同样受阈值约束，阈值小于半秒才可能命中），返回
 * alignedToObject=false；两者都不在阈值内返回 null（不吸附，用指针原值）。
 */
export function snapEdge(
  pointerMs: number,
  msPerPx: number,
  targets: SnapTargets,
): SnapResult | null {
  const thresholdMs = SNAP_THRESHOLD_PX * msPerPx;
  let best: number | null = null;
  let bestDiff = Number.POSITIVE_INFINITY;
  const consider = (candidate: number): void => {
    const diff = Math.abs(candidate - pointerMs);
    if (diff <= thresholdMs && diff < bestDiff) {
      bestDiff = diff;
      best = candidate;
    }
  };
  if (targets.playheadMs !== null) consider(targets.playheadMs);
  for (const edge of targets.segmentEdgesMs) consider(edge);
  if (best !== null) return { ms: best, alignedToObject: true };
  const secondIndex = Math.round((pointerMs - targets.sessionStartMs) / 1000);
  const secondMs = targets.sessionStartMs + secondIndex * 1000;
  if (Math.abs(secondMs - pointerMs) <= thresholdMs) {
    return { ms: secondMs, alignedToObject: false };
  }
  return null;
}

/** 吸附用的段边缘时刻：其他段（不含 excludeSegmentId 那一段）的起点与终点 */
export function snapSegmentEdgesMs(
  segments: ReadonlyArray<{ id: number; start_ms: number; end_ms: number }>,
  excludeSegmentId: number | null,
): number[] {
  const edges: number[] = [];
  for (const segment of segments) {
    if (segment.id === excludeSegmentId) continue;
    edges.push(segment.start_ms, segment.end_ms);
  }
  return edges;
}

/**
 * 每帧最多执行一次的回调合并器：连续调用只记录最新值，由帧调度器在下一帧
 * 统一执行一次。调度器默认 requestAnimationFrame（不支持时退化 setTimeout 0），
 * 可注入（测试用手动队列驱动"帧"）。
 */
export function createFrameThrottle(
  flush: (value: number) => void,
  schedule: (run: () => void) => void = scheduleFrame,
): {
  push: (value: number) => void;
  stop: () => void;
} {
  let pending: number | null = null;
  let scheduled = false;
  return {
    push(value: number): void {
      pending = value;
      if (scheduled) return;
      scheduled = true;
      schedule(() => {
        scheduled = false;
        const value = pending;
        pending = null;
        if (value !== null) flush(value);
      });
    },
    stop(): void {
      pending = null;
    },
  };
}

function clampMsValue(value: number, lowerMs: number, upperMs: number): number {
  return Math.min(upperMs, Math.max(lowerMs, value));
}

/** rAF 帧调度（默认调度器；不支持 rAF 的环境退化为 setTimeout 0） */
function scheduleFrame(run: () => void): void {
  if (typeof requestAnimationFrame === 'function') {
    requestAnimationFrame(() => run());
  } else {
    setTimeout(run, 0);
  }
}
