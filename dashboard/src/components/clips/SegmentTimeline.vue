<script setup lang="ts">
/**
 * 切段时间轴：上方全场概览条（小地图）+ 下方主轨与标尺。
 *
 * 交互（对齐剪辑软件惯例）：
 * - 拖动浏览：在标尺任意位置或轨道空白处按住拖动 = 移动播放头看画面（抛出
 *   scrub-start / scrub-seek / scrub-end）；没有播放头时画一条跟随指针的浏览
 *   位置线，松手才由页面打开预览定位
 * - 单击标尺/轨道空白 = 跳转到该时刻（同样走 scrub 序列，最终一次 seek）
 * - 划区间建段：轨道空白处 Ctrl+按住拖动，松手建段（移动超过阈值才进入划区间、
 *   区间满最短时长才建，否则按单击跳转处理）
 * - 段块单击选中（抛出 select）；拖动段块左右边缘调整起止：按下只记录拖动状态，
 *   移动跨过拖动阈值才算拖动（单击边缘无动作），此时暂停画面并定位到被拖边缘，
 *   之后画面跟随（scrub-seek，仅整场直服时页面真的移动视频），松手先抛
 *   scrub-end（播放头停在松手时边缘处）再抛 resize 提交；没拖起来什么都不抛。
 *   松手后浏览器补发的 click 被吞掉（不选中重开预览），改抛 select-only 只选中
 * - 吸附：拖段边与 Ctrl+拖动建段的两个端点自动对齐播放头、其他段边缘（阈值 6
 *   屏幕像素，规则在 clipsTimeline.snapEdge），对齐到对象时画竖向提示线；
 *   整秒是静默取整（同阈值约束，不画线）。拖段边期间播放头目标固定为拖动开始
 *   时的位置（画面跟随会把播放头带走，参考点不能丢）。开关由页面传 snapEnabled
 *   （S 键在页面层切换），拖动浏览不吸附
 * - 连续缩放：Ctrl/Alt+滚轮围绕指针缩放；放大状态下普通滚轮水平平移；快捷键
 *   = 放大 / - 缩小 / \ 回全场；选中段时保证可见（过小则放大到八成宽）
 * - 概览条是纯小地图：拖动/单击移动视图窗口；全场视图下不响应点击
 * - 键盘：Home/End 跳场次起终点，↑/↓ 跳上/下一个剪辑点。监听随页面激活态启停
 *   （useKeepAliveKeydown），页面在 keep-alive 内，切走后不得继续响应
 *
 * 密度轨与素材轨是"值得切的时刻在哪里"的视觉线索：密度轨画聊天活跃度直方图，
 * 素材轨画礼物/醒目留言/上舰/游戏事件标记，点击标记跳转播放。
 *
 * 色块颜色按状态：suggested=AI 建议色 / confirmed=确认色 / done=完成色 /
 * failed=失败色 / cutting=进行色 / dismissed=置灰。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { formatRelClock } from '@/utils/clipsTime';
import { isEditableTarget } from '@/utils/keyboardTarget';
import { useKeepAliveKeydown } from '@/composables/useKeepAliveKeydown';
import { MIN_SPAN_MS } from '@/utils/clipSegments';
import {
  chooseTickStepMs,
  clampWindow,
  createFrameThrottle,
  cutPointsOf,
  DRAG_THRESHOLD_PX,
  ensureSegmentVisible,
  nextCutPointMs,
  panWindow,
  pointerIntent,
  prevCutPointMs,
  rulerSubTicks,
  rulerTicks,
  snapEdge,
  snapSegmentEdgesMs,
  type SnapResult,
  type SnapTargets,
  zoomAroundAnchor,
  type ViewWindow,
} from '@/utils/clipsTimeline';
import type { ClipSegment } from '@/types/clips';

/** 素材轨一个标记（父组件从记录流投影；kind 区分配色） */
export interface TimelineMaterialMarker {
  tsMs: number;
  /** 类型词（礼物 / 醒目留言 / 上舰 / 游戏事件），tooltip 用 */
  label: string;
  kind: 'paid' | 'game';
}

const props = withDefaults(
  defineProps<{
    segments: ClipSegment[];
    /** 场次起点（墙钟毫秒） */
    sessionStartMs: number;
    /** 场次终点（墙钟毫秒；进行中场次用最后活动时刻兜底） */
    sessionEndMs: number;
    selectedId: number | null;
    /** 当前播放位置（墙钟毫秒）；无预览时为 null，不渲染播放头 */
    playheadMs: number | null;
    /** 聊天密度（密度端点响应）；null = 尚未取到，不渲染密度轨 */
    density: { bucketMs: number; startedAtMs: number; counts: number[] } | null;
    /** 素材轨标记（空数组 = 不渲染素材轨） */
    materialMarkers: TimelineMaterialMarker[];
    /** 拖段边/建段端点是否吸附到播放头、其他段边缘与整秒（默认开；S 键在页面层切换） */
    snapEnabled?: boolean;
    /**
     * 轨道几何测量（可注入覆盖）；不传时用元素自身的 getBoundingClientRect。
     * 注入口是给无布局环境的测试用的（happy-dom 量出全 0），生产代码不传。
     */
    measureRect?: ((el: HTMLElement) => { left: number; width: number }) | null;
  }>(),
  // 布尔 prop 缺省会被 Vue 强制转成 false，"默认开"必须显式给默认值
  { snapEnabled: true, measureRect: null },
);

const emit = defineEmits<{
  /** 点段块：选中并联动预览看这段 */
  (e: 'select', segmentId: number): void;
  /**
   * 拖段边松手：只把被调的段设为选中段、不动预览（页面接 selectSegment(id, false)）。
   * 与 select 的区别：拖完边画面必须停在边缘处保持暂停，重开预览会覆盖这个位置；
   * 但选中要跟着被调的段走（回车确认、行内编辑作用在选中段上）。松手后浏览器补发的
   * click 不触发 select，改由本事件承担"只选中"。
   */
  (e: 'select-only', segmentId: number): void;
  (e: 'resize', segmentId: number, startMs: number, endMs: number): void;
  (e: 'create', startMs: number, endMs: number): void;
  (e: 'seek', startMs: number): void;
  /** 拖动浏览开始（页面借此暂停视频） */
  (e: 'scrub-start'): void;
  /** 拖动浏览中的跟随定位（节流后逐次发出；页面只在整场直服时逐次跳视频） */
  (e: 'scrub-seek', wallMs: number): void;
  /** 拖动浏览结束（页面借此把最后一次位置落地，非整场预览此时才开窗口） */
  (e: 'scrub-end', wallMs: number): void;
}>();

const trackEl = ref<HTMLElement | null>(null);
const overviewEl = ref<HTMLElement | null>(null);
/** 轨道宽度（px）；标尺换挡与像素换算用，随窗口尺寸更新 */
const trackWidth = ref(0);

function measureOf(el: HTMLElement): { left: number; width: number } {
  if (props.measureRect) return props.measureRect(el);
  const rect = el.getBoundingClientRect();
  return { left: rect.left, width: rect.width };
}

function updateTrackWidth(): void {
  const track = trackEl.value;
  if (track) trackWidth.value = measureOf(track).width;
}

onMounted(() => {
  updateTrackWidth();
  // 轨道宽度随页面布局/窗口缩放变化；注入测量时宽度由外部给定，不需要观察
  if (!props.measureRect && typeof ResizeObserver === 'function') {
    resizeObserver = new ResizeObserver(updateTrackWidth);
    resizeObserver.observe(trackEl.value!);
  }
});

let resizeObserver: ResizeObserver | null = null;
onBeforeUnmount(() => {
  resizeObserver?.disconnect();
  resizeObserver = null;
  scrubSeekThrottle.stop();
});

// ---- 视图窗口：null = 全场；连续缩放/平移围绕锚点，规则在 clipsTimeline ----
const view = ref<ViewWindow | null>(null);

const viewOrFull = computed<ViewWindow>(() => ({
  startMs: view.value?.startMs ?? props.sessionStartMs,
  endMs: view.value?.endMs ?? props.sessionEndMs,
}));
const viewStartMs = computed(() => viewOrFull.value.startMs);
const viewEndMs = computed(() => viewOrFull.value.endMs);
const viewDurationMs = computed(() => Math.max(1, viewEndMs.value - viewStartMs.value));

const sessionDurationMs = computed(() => Math.max(1, props.sessionEndMs - props.sessionStartMs));

/** 视图是否为全场（窗口恰好覆盖整场也按缩放态渲染，但等价于全场） */
const isFullView = computed(() => view.value === null);

// 选中段可见性保障：不可见平移、段宽不足三成放大到八成宽；不主动缩小
watch(
  () => props.selectedId,
  id => {
    if (id === null) return;
    const segment = props.segments.find(s => s.id === id);
    if (!segment) return;
    const next = ensureSegmentVisible(
      viewOrFull.value,
      segment,
      props.sessionStartMs,
      props.sessionEndMs,
    );
    applyView(next);
  },
);

// 播放头出界自动平移：播放越过边缘或外部跳转时，最小平移把它带进视野
watch(
  () => props.playheadMs,
  ms => {
    if (ms === null || view.value === null) return;
    if (ms < view.value.startMs || ms > view.value.endMs) {
      view.value = clampWindow(
        { startMs: ms - viewDurationMs.value / 2, endMs: ms + viewDurationMs.value / 2 },
        props.sessionStartMs,
        props.sessionEndMs,
      );
    }
  },
);

// 换场：缩放窗口是旧场的绝对墙钟区间，随场次起点变化整体作废，回到全场视图
watch(
  () => props.sessionStartMs,
  () => {
    view.value = null;
  },
);

/** 应用纯函数算出的窗口；恰好覆盖整场时归位为 null（回到"全场"语义） */
function applyView(win: ViewWindow): void {
  view.value = win.startMs <= props.sessionStartMs && win.endMs >= props.sessionEndMs ? null : win;
}

function zoomBy(factor: number, anchorMs: number | null): void {
  const anchor = anchorMs ?? (viewStartMs.value + viewEndMs.value) / 2;
  applyView(
    zoomAroundAnchor(viewOrFull.value, anchor, factor, props.sessionStartMs, props.sessionEndMs),
  );
}

function zoomFull(): void {
  view.value = null;
}

// ---- 标尺与网格：刻度随缩放换挡，标签一律"自开播起" ----
const tickStepMs = computed(() =>
  chooseTickStepMs(viewDurationMs.value, Math.max(1, trackWidth.value)),
);

const ticks = computed(() =>
  rulerTicks(viewStartMs.value, viewEndMs.value, props.sessionStartMs, tickStepMs.value),
);

const subTickPcts = computed(() =>
  rulerSubTicks(viewStartMs.value, viewEndMs.value, props.sessionStartMs, tickStepMs.value).map(
    wallMs => pctOf(wallMs),
  ),
);

function pctOf(wallMs: number): number {
  return ((wallMs - viewStartMs.value) / viewDurationMs.value) * 100;
}

interface Block {
  segment: ClipSegment;
  leftPct: number;
  widthPct: number;
  statusClass: string;
  narrow: boolean;
}

/** 文字塞得下的最小宽度（百分比）；更窄的块隐藏文字，靠 tooltip 与列表看名字 */
const NARROW_PCT = 6;

const blocks = computed<Block[]>(() =>
  props.segments
    .filter(s => s.status !== 'dismissed')
    .map(segment => {
      const startRel = Math.max(0, segment.start_ms - viewStartMs.value);
      const endRel = Math.min(viewDurationMs.value, segment.end_ms - viewStartMs.value);
      const widthPct = (Math.max(0, endRel - startRel) / viewDurationMs.value) * 100;
      return {
        segment,
        leftPct: (startRel / viewDurationMs.value) * 100,
        widthPct,
        statusClass: `is-${segment.status}`,
        narrow: widthPct < NARROW_PCT,
      };
    }),
);

/** 概览条里的迷你色块（全场坐标） */
const overviewBlocks = computed(() =>
  props.segments
    .filter(s => s.status !== 'dismissed')
    .map(segment => {
      const startRel = Math.max(0, segment.start_ms - props.sessionStartMs);
      const endRel = Math.min(sessionDurationMs.value, segment.end_ms - props.sessionStartMs);
      return {
        segment,
        leftPct: (startRel / sessionDurationMs.value) * 100,
        widthPct: (Math.max(0, endRel - startRel) / sessionDurationMs.value) * 100,
        statusClass: `is-${segment.status}`,
      };
    }),
);

/** 概览条上的视图窗口矩形（全场坐标） */
const overviewWindow = computed(() => {
  if (!view.value) return null;
  return {
    leftPct: ((view.value.startMs - props.sessionStartMs) / sessionDurationMs.value) * 100,
    widthPct: ((view.value.endMs - view.value.startMs) / sessionDurationMs.value) * 100,
  };
});

/** 密度直方图（主轨坐标系；只渲染视图内非零桶） */
const densityBars = computed(() => {
  const density = props.density;
  if (!density) return [];
  const maxCount = Math.max(1, ...density.counts);
  const bars: Array<{ leftPct: number; widthPct: number; heightPct: number; count: number }> = [];
  for (let i = 0; i < density.counts.length; i++) {
    const count = density.counts[i];
    if (count === 0) continue;
    const startMs = density.startedAtMs + i * density.bucketMs;
    const endMs = startMs + density.bucketMs;
    if (endMs <= viewStartMs.value || startMs >= viewEndMs.value) continue;
    const clippedStart = Math.max(startMs, viewStartMs.value);
    const clippedEnd = Math.min(endMs, viewEndMs.value);
    bars.push({
      leftPct: pctOf(clippedStart),
      widthPct: ((clippedEnd - clippedStart) / viewDurationMs.value) * 100,
      heightPct: (count / maxCount) * 100,
      count,
    });
  }
  return bars;
});

/** 播放头位置（当前视图坐标；视图外不渲染——出界由自动平移兜底） */
const playhead = computed(() => {
  if (props.playheadMs === null) return null;
  if (props.playheadMs < viewStartMs.value || props.playheadMs > viewEndMs.value) return null;
  return pctOf(props.playheadMs);
});

/** 素材轨标记（主轨坐标系；只渲染视图内的标记） */
const visibleMaterialMarkers = computed(() => {
  const markers: Array<{ marker: TimelineMaterialMarker; pct: number }> = [];
  for (const marker of props.materialMarkers) {
    if (marker.tsMs < viewStartMs.value || marker.tsMs > viewEndMs.value) continue;
    markers.push({ marker, pct: pctOf(marker.tsMs) });
  }
  return markers;
});

// ---- 键盘导航（随页面激活态启停；页面在 keep-alive 内）----
// keep-alive 内切页不卸载组件，监听的挂摘统一交给 useKeepAliveKeydown
useKeepAliveKeydown(onTimelineKeydown);

function onTimelineKeydown(event: KeyboardEvent): void {
  if (isEditableTarget(event)) return;
  // 带 Ctrl/Meta/Alt 的组合键（Ctrl+= / Ctrl+- 浏览器缩放等）留给浏览器与系统
  if (event.ctrlKey || event.metaKey || event.altKey) return;
  if (event.key === '=' || event.key === '+') {
    event.preventDefault();
    // factor 是窗口跨度的倍数：放大（看更少）= 跨度缩小
    zoomBy(1 / ZOOM_STEP, null);
  } else if (event.key === '-' || event.key === '_') {
    event.preventDefault();
    zoomBy(ZOOM_STEP, null);
  } else if (event.key === '\\') {
    event.preventDefault();
    zoomFull();
  } else if (event.key === 'Home') {
    event.preventDefault();
    emit('seek', Math.round(props.sessionStartMs));
  } else if (event.key === 'End') {
    event.preventDefault();
    emit('seek', Math.round(props.sessionEndMs));
  } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    // 剪辑点跳转：基准 = 播放头；没有播放头时 ↓ 从场次起点起找下一个、↑ 从场次终点起找上一个
    const points = cutPointsOf(props.segments);
    const fromMs =
      props.playheadMs ?? (event.key === 'ArrowDown' ? props.sessionStartMs : props.sessionEndMs);
    const target =
      event.key === 'ArrowDown' ? nextCutPointMs(points, fromMs) : prevCutPointMs(points, fromMs);
    if (target !== null) {
      event.preventDefault();
      emit('seek', Math.round(target));
    }
  }
}

// ---- 指针状态（pointer 捕获期间非响应式值走普通变量）----
interface DragState {
  segmentId: number;
  edge: 'start' | 'end';
  baseStartMs: number;
  baseEndMs: number;
  /** 按下时的指针横坐标：跨过拖动阈值才算拖动开始（单击边缘无动作） */
  startX: number;
  /** 是否已跨过拖动阈值进入拖动（true 后才发 scrub 序列与 resize） */
  started: boolean;
  /**
   * 拖动开始那一刻的播放头位置（无播放头为 null）：拖段边期间画面跟随边缘、
   * 播放头被带着走，吸附的播放头目标固定为按下时的位置——边缘不会被自己
   * 上一帧的位置吸住发粘，"把播放头当参考点再把边拖过去"的操作也保得住
   */
  playheadMs: number | null;
}

const dragging = ref<DragState | null>(null);
/** 拖动中的预览边界（毫秒，相对值由 blocks 内即时重算） */
const previewBounds = ref<{ id: number; startMs: number; endMs: number } | null>(null);

interface PressState {
  x: number;
  ms: number;
  intent: 'range' | 'scrub';
}

/** 空白处按下的待定状态；跨过拖动阈值前只是"待定单击" */
const press = ref<PressState | null>(null);
/** 划区间中的区间（跨过拖动阈值后出现，松手提交建段或回退为单击） */
const draftRange = ref<{ startMs: number; endMs: number } | null>(null);
/** 拖动浏览中的当前位置（画浏览位置线/悬停标签；有播放头时播放头本身在动） */
const scrubMs = ref<number | null>(null);

/**
 * 拖动浏览的定位合并器：每个动画帧最多发出一次 scrub-seek；stop 时丢弃未发出
 * 的待定值（松手时组件单独发 scrub-end，最终位置由页面一次落地）。
 */
const scrubSeekThrottle = createFrameThrottle(value => emit('scrub-seek', value));

// ---- 吸附（对齐）：拖段边与建段端点对齐播放头/其他段边缘/整秒；拖动浏览不吸附 ----

/** 每像素多少毫秒（吸附阈值按屏幕距离换算用） */
const msPerPx = computed(() => viewDurationMs.value / Math.max(1, trackWidth.value));

/**
 * 吸附目标集合；excludeSegmentId = 正在拖的段（其自身边缘不作目标）。
 * playheadMs 由调用方给定：拖段边期间固定为拖动开始时的播放头（见 DragState），
 * Ctrl+划区间建段不移动播放头，直接用实时值。
 */
function snapTargets(excludeSegmentId: number | null, playheadMs: number | null): SnapTargets {
  return {
    playheadMs,
    segmentEdgesMs: snapSegmentEdgesMs(props.segments, excludeSegmentId),
    sessionStartMs: props.sessionStartMs,
  };
}

/** 吸附判定（开关关闭时恒返回 null）；命中返回吸附结果，否则 null */
function snapOf(
  pointerMs: number,
  excludeSegmentId: number | null,
  playheadMs: number | null,
): SnapResult | null {
  if (!props.snapEnabled) return null;
  return snapEdge(pointerMs, msPerPx.value, snapTargets(excludeSegmentId, playheadMs));
}

/** 吸附生效时的竖向提示线所指时刻；null = 不显示 */
const snapLineMs = ref<number | null>(null);

function pointerToMs(event: PointerEvent | WheelEvent): number {
  const track = trackEl.value;
  if (!track) return viewStartMs.value;
  const { left, width } = measureOf(track);
  const ratio = Math.min(1, Math.max(0, (event.clientX - left) / Math.max(1, width)));
  return viewStartMs.value + ratio * viewDurationMs.value;
}

/** 拖动浏览开始：发 scrub-start 并立刻把播放头/浏览线移到按下处 */
function startScrub(ms: number): void {
  scrubMs.value = ms;
  emit('scrub-start');
  emit('scrub-seek', Math.round(ms));
}

function continueScrub(event: PointerEvent): void {
  const ms = pointerToMs(event);
  scrubMs.value = ms;
  scrubSeekThrottle.push(Math.round(ms));
}

function endScrub(): void {
  const ms = scrubMs.value;
  scrubSeekThrottle.stop();
  scrubMs.value = null;
  press.value = null;
  if (ms !== null) emit('scrub-end', Math.round(ms));
}

/**
 * 吞掉下一次段块 click 的标志：拖段边松手后浏览器会补发一次 click（鼠标在
 * 手柄上按下并松开会合成 click），不吞掉它会冒泡成"选中并重开预览"，把刚
 * 停在边缘处的画面冲掉。只在真正拖动过时置位；pointercancel 与下一次任何
 * pointerdown 都复位，不留卡死状态。
 */
let swallowNextClick = false;

/** 段块 click：拖边松手后的那次 click 被吞掉（select-only 已承担只选中） */
function onBlockClick(segmentId: number): void {
  if (swallowNextClick) {
    swallowNextClick = false;
    return;
  }
  emit('select', segmentId);
}

/** 标尺按下 = 拖动浏览（播放头先跳到指针处，再跟随指针） */
function onRulerPointerDown(event: PointerEvent): void {
  if (event.button !== 0) return;
  event.preventDefault();
  swallowNextClick = false;
  trackEl.value?.setPointerCapture?.(event.pointerId);
  press.value = { x: event.clientX, ms: pointerToMs(event), intent: 'scrub' };
  startScrub(pointerToMs(event));
}

function onTrackPointerDown(event: PointerEvent): void {
  if (event.button !== 0) return;
  const track = trackEl.value;
  if (!track) return;
  swallowNextClick = false;
  track.setPointerCapture?.(event.pointerId);
  const ms = pointerToMs(event);
  const intent = pointerIntent(event.ctrlKey || event.metaKey || event.altKey);
  press.value = { x: event.clientX, ms, intent };
  draftRange.value = null;
  if (intent === 'scrub') startScrub(ms);
}

function onPointerMove(event: PointerEvent): void {
  if (dragging.value) {
    const state = dragging.value;
    const pointerMsRaw = pointerToMs(event);
    const snapped = snapOf(pointerMsRaw, state.segmentId, state.playheadMs);
    const pointerMs = snapped !== null ? snapped.ms : pointerMsRaw;
    // 与空白处按下一致：跨过拖动阈值才算拖动开始，此刻才暂停画面并定位到边缘
    if (!state.started) {
      if (Math.abs(event.clientX - state.startX) < DRAG_THRESHOLD_PX) return;
      state.started = true;
      emit('scrub-start');
    }
    const minSpanMs = MIN_SPAN_MS;
    let edgeMs: number;
    if (state.edge === 'start') {
      edgeMs = Math.min(pointerMs, state.baseEndMs - minSpanMs);
      previewBounds.value = { id: state.segmentId, startMs: edgeMs, endMs: state.baseEndMs };
    } else {
      edgeMs = Math.max(pointerMs, state.baseStartMs + minSpanMs);
      previewBounds.value = { id: state.segmentId, startMs: state.baseStartMs, endMs: edgeMs };
    }
    // 提示线只标"对齐到对象"（播放头/其他段边缘）：整秒是静默取整不画线；
    // 最短段长夹取把边缘移离目标时同样不画
    snapLineMs.value =
      snapped !== null && snapped.alignedToObject && edgeMs === snapped.ms ? snapped.ms : null;
    // 拖动中画面跟随被拖边缘：与拖动浏览共用按帧合并的 scrub-seek
    scrubSeekThrottle.push(Math.round(edgeMs));
    return;
  }
  const origin = press.value;
  if (!origin) return;
  if (origin.intent === 'scrub') {
    continueScrub(event);
    return;
  }
  const pointerMsRaw = pointerToMs(event);
  const snappedPointer = snapOf(pointerMsRaw, null, props.playheadMs);
  const pointerMs = snappedPointer !== null ? snappedPointer.ms : pointerMsRaw;
  const snappedOrigin = snapOf(origin.ms, null, props.playheadMs);
  const originMs = snappedOrigin !== null ? snappedOrigin.ms : origin.ms;
  if (!draftRange.value && Math.abs(event.clientX - origin.x) < DRAG_THRESHOLD_PX) return;
  draftRange.value = {
    startMs: Math.min(originMs, pointerMs),
    endMs: Math.max(originMs, pointerMs),
  };
  // 提示线指向被吸附的端点（只标对齐到对象，整秒取整不画；指针端优先，其次起点端）
  snapLineMs.value =
    snappedPointer?.alignedToObject === true
      ? snappedPointer.ms
      : snappedOrigin?.alignedToObject === true
        ? snappedOrigin.ms
        : null;
}

function onPointerUp(): void {
  if (dragging.value) {
    const state = dragging.value;
    const bounds = previewBounds.value;
    dragging.value = null;
    previewBounds.value = null;
    snapLineMs.value = null;
    press.value = null;
    draftRange.value = null;
    scrubSeekThrottle.stop();
    // 没拖起来（单击边缘）不做任何动作；拖动过才落地
    if (state.started && bounds) {
      const edgeMs = state.edge === 'start' ? bounds.startMs : bounds.endMs;
      // 松手后浏览器补发的 click 不再选中重开预览（画面停在边缘保持暂停），
      // "只选中被调的段"由 select-only 承担
      swallowNextClick = true;
      // 先定位后提交：松手处播放头即停（scrub-end），段边界提交（resize）随后，
      // 两者互不阻塞——提交被拦截时定位结果不受影响
      emit('scrub-end', Math.round(edgeMs));
      emit('resize', state.segmentId, Math.round(bounds.startMs), Math.round(bounds.endMs));
      emit('select-only', state.segmentId);
    }
    return;
  }
  const origin = press.value;
  const range = draftRange.value;
  if (origin?.intent === 'scrub') {
    // 拖动浏览（含单击跳转）：松手把最后一次位置落地
    endScrub();
    return;
  }
  press.value = null;
  if (range && range.endMs - range.startMs >= MIN_SPAN_MS) {
    draftRange.value = null;
    emit('create', Math.round(range.startMs), Math.round(range.endMs));
    return;
  }
  draftRange.value = null;
  // 划区间拖动太短：按单击跳转处理
  if (origin && !range) emit('seek', Math.round(origin.ms));
}

function onPointerCancel(): void {
  // 拖动调界被系统打断视为未发生；划区间/拖动浏览同样作废，不触发跳转
  swallowNextClick = false;
  dragging.value = null;
  previewBounds.value = null;
  snapLineMs.value = null;
  press.value = null;
  draftRange.value = null;
  scrubSeekThrottle.stop();
  scrubMs.value = null;
}

// ---- 滚轮：Ctrl/Alt+滚轮缩放（阻止浏览器页面缩放），放大状态下普通滚轮平移 ----
/** 单次滚轮/快捷键的缩放幅度（窗口跨度倍数） */
const ZOOM_STEP = Math.exp(0.15);

function onWheel(event: WheelEvent): void {
  const zoomIntent = event.ctrlKey || event.metaKey || event.altKey;
  if (!zoomIntent && isFullView.value) return; // 全场状态下普通滚轮留给页面滚动
  event.preventDefault();
  if (zoomIntent) {
    // 滚轮向上 = 放大（看更少）= 跨度缩小
    zoomBy(event.deltaY < 0 ? 1 / ZOOM_STEP : ZOOM_STEP, pointerToMs(event));
    return;
  }
  // 放大状态下普通滚轮 = 水平平移（向下滚 = 向右看）
  const deltaMs =
    ((event.deltaY !== 0 ? event.deltaY : event.deltaX) / Math.max(1, trackWidth.value)) *
    viewDurationMs.value;
  view.value = panWindow(viewOrFull.value, deltaMs, props.sessionStartMs, props.sessionEndMs);
}

// ---- 悬停时刻显示（跟随指针的细线与标签；拖动浏览中显示浏览位置）----
const hoverMs = ref<number | null>(null);

function onHoverMove(event: PointerEvent): void {
  hoverMs.value = pointerToMs(event);
}

function onHoverLeave(): void {
  hoverMs.value = null;
}

/** 悬停线显示的时刻：拖动浏览中跟随浏览位置，否则跟随指针 */
const hoverShowMs = computed(() => (scrubMs.value !== null ? scrubMs.value : hoverMs.value));

/** 悬停标签朝向：靠右边缘时翻到线的左侧，避免溢出轨道与卡片 */
const hoverLabelSide = computed<'right' | 'left'>(() => {
  const ms = hoverShowMs.value;
  if (ms === null) return 'right';
  const pct = ((ms - viewStartMs.value) / viewDurationMs.value) * 100;
  return pct > 85 ? 'left' : 'right';
});

/** 无播放头时的拖动浏览位置线（松手才打开预览，线上所指时刻随指针走） */
const scrubLinePct = computed(() => {
  if (props.playheadMs !== null || scrubMs.value === null) return null;
  return pctOf(scrubMs.value);
});

// ---- 概览条：纯小地图，拖动/单击移动视图窗口；全场视图下不响应 ----
const overviewDrag = ref<{ startX: number; startViewStartMs: number; moved: boolean } | null>(null);

function onOverviewPointerDown(event: PointerEvent): void {
  if (event.button !== 0 || view.value === null) return;
  event.preventDefault();
  const el = overviewEl.value;
  if (!el) return;
  el.setPointerCapture?.(event.pointerId);
  overviewDrag.value = {
    startX: event.clientX,
    startViewStartMs: view.value.startMs,
    moved: false,
  };
}

function onOverviewPointerMove(event: PointerEvent): void {
  const state = overviewDrag.value;
  const el = overviewEl.value;
  if (!state || !el) return;
  const width = Math.max(1, measureOf(el).width);
  const deltaMs = ((event.clientX - state.startX) / width) * sessionDurationMs.value;
  if (Math.abs(event.clientX - state.startX) >= DRAG_THRESHOLD_PX) state.moved = true;
  view.value = clampWindow(
    {
      startMs: state.startViewStartMs + deltaMs,
      endMs: state.startViewStartMs + deltaMs + viewDurationMs.value,
    },
    props.sessionStartMs,
    props.sessionEndMs,
  );
}

function onOverviewPointerUp(event: PointerEvent): void {
  const state = overviewDrag.value;
  overviewDrag.value = null;
  if (!state || view.value === null) return;
  if (state.moved) return;
  // 单击概览条 = 把窗口移到该处（居中）
  const el = overviewEl.value;
  if (!el) return;
  const { left, width } = measureOf(el);
  const ratio = Math.min(1, Math.max(0, (event.clientX - left) / Math.max(1, width)));
  const wallMs = props.sessionStartMs + ratio * sessionDurationMs.value;
  const span = view.value.endMs - view.value.startMs;
  view.value = clampWindow(
    { startMs: wallMs - span / 2, endMs: wallMs + span / 2 },
    props.sessionStartMs,
    props.sessionEndMs,
  );
}

function boundsOf(block: Block): { leftPct: number; widthPct: number } {
  if (previewBounds.value && previewBounds.value.id === block.segment.id) {
    const startRel = Math.max(0, previewBounds.value.startMs - viewStartMs.value);
    const endRel = Math.min(viewDurationMs.value, previewBounds.value.endMs - viewStartMs.value);
    return {
      leftPct: (startRel / viewDurationMs.value) * 100,
      widthPct: (Math.max(0, endRel - startRel) / viewDurationMs.value) * 100,
    };
  }
  return { leftPct: block.leftPct, widthPct: block.widthPct };
}

function draftStyle(): { left: string; width: string } {
  const range = draftRange.value;
  const startMs = range ? range.startMs : viewStartMs.value;
  const endMs = range ? range.endMs : viewStartMs.value;
  const startRel = Math.max(0, startMs - viewStartMs.value);
  const endRel = Math.min(viewDurationMs.value, endMs - viewStartMs.value);
  return {
    left: `${(startRel / viewDurationMs.value) * 100}%`,
    width: `${(Math.max(0, endRel - startRel) / viewDurationMs.value) * 100}%`,
  };
}

function edgePointerDown(event: PointerEvent, segment: ClipSegment, edge: 'start' | 'end'): void {
  event.preventDefault();
  event.stopPropagation();
  swallowNextClick = false;
  (event.target as HTMLElement).setPointerCapture?.(event.pointerId);
  dragging.value = {
    segmentId: segment.id,
    edge,
    baseStartMs: segment.start_ms,
    baseEndMs: segment.end_ms,
    startX: event.clientX,
    started: false,
    playheadMs: props.playheadMs,
  };
  previewBounds.value = { id: segment.id, startMs: segment.start_ms, endMs: segment.end_ms };
  // 按下不立即发事件：跨过拖动阈值（onPointerMove）才暂停画面并进入 scrub 序列，
  // 单击边缘不暂停视频、不跳预览、不发多余的 resize
}
</script>

<template>
  <div class="clip-timeline">
    <div class="clip-overview-row">
      <div
        ref="overviewEl"
        class="clip-overview"
        :class="{ 'is-full': isFullView }"
        :title="
          isFullView
            ? '全场概览：滚轮或 Ctrl+滚轮缩放后，拖动窗口矩形移动视图范围'
            : '全场概览：拖动或单击窗口矩形移动视图范围'
        "
        @pointerdown="onOverviewPointerDown"
        @pointermove="onOverviewPointerMove"
        @pointerup="onOverviewPointerUp"
        @pointercancel="overviewDrag = null"
      >
        <span
          v-for="block in overviewBlocks"
          :key="`ov-${block.segment.id}`"
          class="clip-overview-block"
          :class="block.statusClass"
          :style="{ left: `${block.leftPct}%`, width: `${block.widthPct}%` }"
        />
        <div
          v-if="overviewWindow"
          class="clip-overview-window"
          :style="{ left: `${overviewWindow.leftPct}%`, width: `${overviewWindow.widthPct}%` }"
        />
        <span v-if="isFullView" class="clip-overview-hint">全场概览</span>
      </div>
      <button v-if="!isFullView" class="clip-overview-reset" type="button" @click.stop="zoomFull">
        显示全场
      </button>
    </div>
    <div class="clip-body" @wheel="onWheel" @pointermove="onHoverMove" @pointerleave="onHoverLeave">
      <div
        class="clip-ruler"
        @pointerdown="onRulerPointerDown"
        @pointerup="onPointerUp"
        @pointercancel="onPointerCancel"
      >
        <span
          v-for="tick in ticks"
          :key="`tick-${tick.relMs}`"
          class="clip-tick"
          :style="{ left: `${pctOf(tick.wallMs)}%` }"
        >
          {{ tick.label }}
        </span>
      </div>
      <div
        ref="trackEl"
        class="clip-track"
        @pointerdown="onTrackPointerDown"
        @pointermove="onPointerMove"
        @pointerup="onPointerUp"
        @pointercancel="onPointerCancel"
      >
        <span
          v-for="pct in subTickPcts"
          :key="`sub-${pct}`"
          class="clip-gridline is-sub"
          :style="{ left: `${pct}%` }"
        />
        <span
          v-for="tick in ticks.slice(1)"
          :key="`grid-${tick.relMs}`"
          class="clip-gridline"
          :style="{ left: `${pctOf(tick.wallMs)}%` }"
        />
        <div class="clip-density">
          <span
            v-for="(bar, index) in densityBars"
            :key="`den-${index}`"
            class="clip-density-bar"
            :style="{
              left: `${bar.leftPct}%`,
              width: `${Math.max(bar.widthPct, 0.15)}%`,
              height: `${Math.max(bar.heightPct, 10)}%`,
            }"
            :title="`约 ${bar.count} 条`"
          />
        </div>
        <div v-if="materialMarkers.length > 0" class="clip-material">
          <button
            v-for="({ marker, pct }, index) in visibleMaterialMarkers"
            :key="`mat-${index}-${marker.tsMs}`"
            class="clip-material-marker"
            :class="`is-${marker.kind}`"
            :style="{ left: `${pct}%` }"
            :title="`${marker.label} · ${formatRelClock(marker.tsMs - sessionStartMs)}`"
            :aria-label="`${marker.label} · ${formatRelClock(marker.tsMs - sessionStartMs)}`"
            @pointerdown.stop
            @click.stop="emit('seek', Math.round(marker.tsMs))"
          />
        </div>
        <div
          v-for="block in blocks"
          :key="block.segment.id"
          class="clip-block"
          :class="[
            block.statusClass,
            {
              'is-selected': block.segment.id === selectedId,
              'is-dragging': dragging?.segmentId === block.segment.id,
              'is-narrow': block.narrow,
            },
          ]"
          :style="{ left: `${boundsOf(block).leftPct}%`, width: `${boundsOf(block).widthPct}%` }"
          :title="`${block.segment.title || '未命名'}（${block.segment.status}）`"
          @pointerdown.stop
          @click.stop="onBlockClick(block.segment.id)"
        >
          <span
            class="clip-block-edge is-start"
            @pointerdown="edgePointerDown($event, block.segment, 'start')"
          />
          <span class="clip-block-label">{{ block.segment.title || '未命名' }}</span>
          <span
            class="clip-block-edge is-end"
            @pointerdown="edgePointerDown($event, block.segment, 'end')"
          />
        </div>
        <div v-if="draftRange" class="clip-block is-draft" :style="draftStyle()" />
        <div v-if="blocks.length === 0" class="clip-track-empty">
          单击或按住拖动查看画面 · Ctrl+按住拖动划区间建段 · 拖段边微调
        </div>
      </div>
      <div v-if="playhead !== null" class="clip-playhead" :style="{ left: `${playhead}%` }">
        <span class="clip-playhead-head" title="拖动查看画面" @pointerdown="onRulerPointerDown" />
      </div>
      <div
        v-if="scrubLinePct !== null"
        class="clip-scrub-line"
        :style="{ left: `${scrubLinePct}%` }"
      />
      <div
        v-if="snapLineMs !== null"
        class="clip-snap-line"
        :style="{ left: `${pctOf(snapLineMs)}%` }"
      />
      <div
        v-if="hoverShowMs !== null"
        class="clip-hover-line"
        :style="{ left: `${pctOf(hoverShowMs)}%` }"
      >
        <span class="clip-hover-label" :class="`is-${hoverLabelSide}`">{{
          formatRelClock(hoverShowMs - sessionStartMs)
        }}</span>
      </div>
    </div>
  </div>
</template>

<style scoped>
.clip-timeline {
  user-select: none;
}

/* 全场概览条：迷你色块 + 视图窗口矩形（小地图语义） */
.clip-overview-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}

.clip-overview {
  position: relative;
  flex: 1;
  height: 24px;
  border-radius: 5px;
  background: var(--el-fill-color-lighter);
  border: 1px solid var(--el-border-color-lighter);
  cursor: pointer;
  overflow: hidden;
}

/* 全场视图下小地图不承担操作（窗口即全场，无处可移） */
.clip-overview.is-full {
  cursor: default;
}

.clip-overview-block {
  position: absolute;
  top: 5px;
  bottom: 5px;
  min-width: 3px;
  border-radius: 2px;
  opacity: 0.85;
  pointer-events: none;
}

.clip-overview-window {
  position: absolute;
  top: 0;
  bottom: 0;
  border: 1px solid var(--el-color-primary);
  background: var(--el-color-primary-light-9);
  border-radius: 3px;
  pointer-events: none;
}

.clip-overview-hint {
  position: absolute;
  right: 6px;
  top: 50%;
  transform: translateY(-50%);
  font-size: 10px;
  color: var(--el-text-color-placeholder);
  pointer-events: none;
}

.clip-overview-reset {
  flex: none;
  border: 1px solid var(--el-border-color);
  background: var(--el-fill-color-blank);
  border-radius: 4px;
  font-size: 11px;
  color: var(--el-text-color-secondary);
  padding: 2px 8px;
  cursor: pointer;
}

.clip-overview-reset:hover {
  color: var(--el-color-primary);
  border-color: var(--el-color-primary-light-5);
}

/* 主轨 + 标尺同宽叠放；播放头与悬停线横贯两层 */
.clip-body {
  position: relative;
}

.clip-track {
  position: relative;
  height: 76px;
  border-radius: 8px;
  background: var(--el-fill-color-light);
  border: 1px solid var(--el-border-color-lighter);
  overflow: hidden;
  touch-action: none;
}

.clip-gridline {
  position: absolute;
  top: 0;
  bottom: 18px;
  width: 1px;
  background: var(--el-border-color-lighter);
  pointer-events: none;
}

.clip-gridline.is-sub {
  opacity: 0.45;
}

.clip-density {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  height: 18px;
  border-top: 1px dashed var(--el-border-color-lighter);
  pointer-events: none;
}

.clip-density-bar {
  position: absolute;
  bottom: 0;
  background: var(--el-color-primary-light-5);
  border-radius: 1px 1px 0 0;
}

/* 素材轨：密度轨上方的稀疏标记层；标记可点击跳转播放 */
.clip-material {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 18px;
  height: 12px;
}

.clip-material-marker {
  position: absolute;
  top: 2px;
  width: 5px;
  height: 8px;
  margin-left: -2px;
  border: none;
  border-radius: 1.5px;
  padding: 0;
  cursor: pointer;
}

.clip-material-marker.is-paid {
  background: var(--el-color-warning);
}

.clip-material-marker.is-game {
  background: var(--el-color-info);
}

.clip-material-marker:hover {
  filter: brightness(1.2);
  transform: scaleY(1.3);
}

.clip-block {
  position: absolute;
  top: 6px;
  bottom: 32px;
  min-width: 12px;
  border-radius: 5px;
  display: flex;
  align-items: center;
  overflow: hidden;
  cursor: pointer;
  color: #fff;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.18);
  transition:
    box-shadow 0.15s,
    filter 0.15s;
}

.clip-block:hover {
  filter: brightness(1.08);
}

.clip-block.is-suggested {
  background: var(--el-color-primary);
}
.clip-block.is-confirmed {
  background: var(--el-color-warning);
}
.clip-block.is-cutting {
  background: var(--el-color-info);
}
.clip-block.is-done {
  background: var(--el-color-success);
}
.clip-block.is-failed {
  background: var(--el-color-danger);
}
.clip-block.is-selected {
  outline: 2px solid var(--el-color-primary-light-3);
  outline-offset: 1px;
  filter: brightness(1.1);
}
.clip-block.is-dragging {
  opacity: 0.85;
}

/* 概览条迷你块沿用主轨状态配色 */
.clip-overview-block.is-suggested {
  background: var(--el-color-primary);
}
.clip-overview-block.is-confirmed {
  background: var(--el-color-warning);
}
.clip-overview-block.is-cutting {
  background: var(--el-color-info);
}
.clip-overview-block.is-done {
  background: var(--el-color-success);
}
.clip-overview-block.is-failed {
  background: var(--el-color-danger);
}

.clip-block-label {
  flex: 1;
  padding: 0 8px;
  font-size: 12px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  text-shadow: 0 1px 1px rgba(0, 0, 0, 0.25);
  pointer-events: none;
}

.clip-block.is-narrow .clip-block-label {
  display: none;
}

.clip-block-edge {
  width: 8px;
  align-self: stretch;
  cursor: ew-resize;
  flex: none;
  /* 常显：隐藏到悬停才出现的把手没法被发现 */
  opacity: 0.45;
  transition:
    opacity 0.15s,
    background 0.15s;
}

.clip-block:hover .clip-block-edge,
.clip-block.is-dragging .clip-block-edge {
  opacity: 0.9;
  background: rgba(255, 255, 255, 0.45);
}

.clip-block.is-draft {
  background: var(--el-color-primary-light-5);
  border: 1px dashed var(--el-color-primary);
  box-shadow: none;
  pointer-events: none;
}

/* 播放头横贯标尺与轨道；头部小三角落在标尺里，本身就是抓取目标 */
.clip-playhead {
  position: absolute;
  top: 0;
  bottom: 0;
  width: 2px;
  margin-left: -1px;
  background: var(--el-color-danger);
  pointer-events: none;
}

/* 头部：可见小三角 + 比可见形状更大的命中区域（16×20 ≥ 14×18） */
.clip-playhead-head {
  position: absolute;
  top: 0;
  left: -8px;
  width: 16px;
  height: 20px;
  pointer-events: auto;
  cursor: ew-resize;
}

.clip-playhead-head::before {
  content: '';
  position: absolute;
  top: 1px;
  left: 3px;
  border: 5px solid transparent;
  border-top-color: var(--el-color-danger);
}

.clip-playhead-head:hover {
  background: color-mix(in srgb, var(--el-color-danger) 30%, transparent);
  border-radius: 3px;
}

/* 无播放头时的拖动浏览位置线（松手才打开预览） */
.clip-scrub-line {
  position: absolute;
  top: 0;
  bottom: 0;
  width: 2px;
  margin-left: -1px;
  background: var(--el-color-danger);
  opacity: 0.55;
  pointer-events: none;
}

/* 吸附提示线：拖段边/建段端点吸附生效时指到被吸附的时刻（横贯标尺与轨道） */
.clip-snap-line {
  position: absolute;
  top: 0;
  bottom: 0;
  width: 1px;
  background: var(--el-color-primary);
  pointer-events: none;
}

.clip-hover-line {
  position: absolute;
  top: 0;
  bottom: 0;
  width: 1px;
  background: var(--el-text-color-placeholder);
  pointer-events: none;
}

.clip-hover-label {
  position: absolute;
  top: 2px;
  left: 6px;
  padding: 1px 6px;
  border-radius: 3px;
  background: var(--el-fill-color);
  border: 1px solid var(--el-border-color-lighter);
  font-size: 11px;
  color: var(--el-text-color-regular);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

/* 靠右边缘：标签翻到悬停线左侧，不溢出轨道 */
.clip-hover-label.is-left {
  left: auto;
  right: 6px;
}

.clip-track-empty {
  position: absolute;
  inset: 0 0 18px;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 12px;
  color: var(--el-text-color-placeholder);
  pointer-events: none;
}

/* 标尺在轨道上方（剪辑软件通行排布） */
.clip-ruler {
  position: relative;
  height: 20px;
  margin-bottom: 2px;
  touch-action: none;
}

/* 标签一律居中于自己的刻度线 */
.clip-tick {
  position: absolute;
  transform: translateX(-50%);
  font-size: 11px;
  color: var(--el-text-color-secondary);
  font-variant-numeric: tabular-nums;
  line-height: 20px;
  pointer-events: none;
}
</style>
