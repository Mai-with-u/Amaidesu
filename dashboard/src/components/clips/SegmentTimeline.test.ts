// @vitest-environment happy-dom
// SegmentTimeline.vue 拖动浏览/划区间/选中交互的挂载测试。
//
// happy-dom 没有布局与 setPointerCapture：几何通过组件的 measureRect 注入缝
// 提供（轨道固定 800px 宽、起点 0），指针事件直接派发在轨道/标尺元素上。
// 划区间建段的写入语义（阈值、最短时长）在 clipsTimeline 单测锁定，这里验证
// 事件编排。

import { mount } from '@vue/test-utils';
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import SegmentTimeline from './SegmentTimeline.vue';
import type { ClipSegment } from '@/types/clips';

const SESSION_START = 1_000;
const SESSION_SPAN_MS = 4 * 3_600_000;
const TRACK_WIDTH = 800;
/** 每像素对应的墙钟毫秒（全场视图下） */
const MS_PER_PX = SESSION_SPAN_MS / TRACK_WIDTH;

function makeSegment(overrides: Partial<ClipSegment> = {}): ClipSegment {
  return {
    id: 1,
    session_id: 1,
    title: '测试段',
    start_ms: SESSION_START + 600_000,
    end_ms: SESSION_START + 900_000,
    status: 'suggested',
    origin: 'manual',
    reason: null,
    output_path: null,
    error_message: null,
    created_at: 0,
    ...overrides,
  } as ClipSegment;
}

function mountTimeline(props: Record<string, unknown> = {}) {
  return mount(SegmentTimeline, {
    props: {
      segments: [makeSegment()],
      sessionStartMs: SESSION_START,
      sessionEndMs: SESSION_START + SESSION_SPAN_MS,
      selectedId: null,
      playheadMs: null,
      density: null,
      materialMarkers: [],
      measureRect: () => ({ left: 0, width: TRACK_WIDTH }),
      ...props,
    },
    attachTo: document.body,
  });
}

/** 指针事件选项（clientX 换算省心：直接给像素坐标） */
function pointerAt(x: number, extra: Record<string, unknown> = {}): Record<string, unknown> {
  return { clientX: x, clientY: 10, button: 0, pointerId: 1, buttons: 1, ...extra };
}

let wrapper: ReturnType<typeof mountTimeline> | undefined;

beforeAll(() => {
  // 拖动浏览的定位按动画帧合并；把 rAF 换成同步执行，节流队列即发即清，
  // 用例不依赖真实时间等待
  vi.stubGlobal('requestAnimationFrame', (cb: (time: number) => void) => {
    cb(0);
    return 0;
  });
});

afterEach(() => {
  wrapper?.unmount();
  wrapper = undefined;
});

afterAll(() => {
  vi.unstubAllGlobals();
});

describe('拖动浏览（标尺与轨道空白）', () => {
  it('标尺按下拖动：scrub-start → 逐次 scrub-seek → scrub-end，无 create', async () => {
    wrapper = mountTimeline();
    await wrapper.find('.clip-ruler').trigger('pointerdown', pointerAt(100));
    await wrapper.find('.clip-track').trigger('pointermove', pointerAt(150));
    await wrapper.find('.clip-track').trigger('pointermove', pointerAt(200));
    await wrapper.find('.clip-ruler').trigger('pointerup', pointerAt(200));
    const emitted = wrapper.emitted();
    expect(emitted['scrub-start']).toHaveLength(1);
    // 按下即定位一次（100px → 自开播起 100px × 每像素毫秒），拖动中每次指针移动都发出新位置
    expect(emitted['scrub-seek']![0]).toEqual([Math.round(100 * MS_PER_PX + SESSION_START)]);
    expect(emitted['scrub-seek']).toHaveLength(3);
    expect(emitted['scrub-seek']!.at(-1)).toEqual([Math.round(200 * MS_PER_PX + SESSION_START)]);
    // 松手以 scrub-end 结束，最终位置落地
    expect(emitted['scrub-end']).toEqual([[Math.round(200 * MS_PER_PX + SESSION_START)]]);
    expect(emitted.create).toBeUndefined();
  });

  it('轨道空白无 Ctrl 拖动 = 浏览，不发 create（取代旧"划区间建段"）', async () => {
    wrapper = mountTimeline();
    await wrapper.find('.clip-track').trigger('pointerdown', pointerAt(100));
    await wrapper.find('.clip-track').trigger('pointermove', pointerAt(300));
    await wrapper.find('.clip-track').trigger('pointerup', pointerAt(300));
    const emitted = wrapper.emitted();
    expect(emitted['scrub-start']).toHaveLength(1);
    expect(emitted['scrub-end']).toHaveLength(1);
    expect(emitted.create).toBeUndefined();
  });

  it('单击标尺 = 单次跳转序列（scrub-start→scrub-seek→scrub-end，不产生拖动）', async () => {
    wrapper = mountTimeline();
    await wrapper.find('.clip-ruler').trigger('pointerdown', pointerAt(400));
    await wrapper.find('.clip-ruler').trigger('pointerup', pointerAt(400));
    const emitted = wrapper.emitted();
    expect(emitted['scrub-start']).toHaveLength(1);
    expect(emitted['scrub-seek']).toHaveLength(1);
    expect(emitted['scrub-end']).toHaveLength(1);
  });

  it('无播放头时拖动画浏览位置线，松手后由页面定位（组件只抛 scrub 序列）', async () => {
    wrapper = mountTimeline();
    await wrapper.find('.clip-track').trigger('pointerdown', pointerAt(100));
    expect(wrapper.find('.clip-scrub-line').exists()).toBe(true);
    await wrapper.find('.clip-track').trigger('pointerup', pointerAt(100));
    expect(wrapper.find('.clip-scrub-line').exists()).toBe(false);
  });
});

describe('划区间建段（Ctrl+拖动）', () => {
  it('Ctrl 按下拖空白：不发 scrub 序列，松手发 create', async () => {
    wrapper = mountTimeline();
    await wrapper.find('.clip-track').trigger('pointerdown', pointerAt(100, { ctrlKey: true }));
    await wrapper.find('.clip-track').trigger('pointermove', pointerAt(300, { ctrlKey: true }));
    await wrapper.find('.clip-track').trigger('pointerup', pointerAt(300, { ctrlKey: true }));
    const emitted = wrapper.emitted();
    expect(emitted.create).toEqual([
      [Math.round(100 * MS_PER_PX + SESSION_START), Math.round(300 * MS_PER_PX + SESSION_START)],
    ]);
    expect(emitted['scrub-start']).toBeUndefined();
    expect(emitted['scrub-seek']).toBeUndefined();
    expect(emitted['scrub-end']).toBeUndefined();
  });

  it('Ctrl 划区间太短（未过拖动阈值）：按单击跳转处理', async () => {
    wrapper = mountTimeline();
    await wrapper.find('.clip-track').trigger('pointerdown', pointerAt(100, { ctrlKey: true }));
    await wrapper.find('.clip-track').trigger('pointerup', pointerAt(101, { ctrlKey: true }));
    const emitted = wrapper.emitted();
    expect(emitted.create).toBeUndefined();
    expect(emitted.seek).toEqual([[Math.round(100 * MS_PER_PX + SESSION_START)]]);
  });
});

describe('段块与素材标记', () => {
  it('点段块 = select', async () => {
    wrapper = mountTimeline();
    await wrapper.find('.clip-block').trigger('click');
    expect(wrapper.emitted('select')).toEqual([[1]]);
  });

  it('素材标记点击 = seek 到标记时刻', async () => {
    const tsMs = SESSION_START + 120_000;
    wrapper = mountTimeline({
      materialMarkers: [{ tsMs, label: '礼物', kind: 'paid' }],
    });
    await wrapper.find('.clip-material-marker').trigger('click');
    expect(wrapper.emitted('seek')).toEqual([[Math.round(tsMs)]]);
  });
});

describe('缩放视图', () => {
  it('选中段后视图放大到段占八成宽：段块宽度百分比较全场视图显著增大', async () => {
    wrapper = mountTimeline();
    await wrapper.setProps({ selectedId: 1 });
    // 段 5 分钟在 800px 全场（4 小时）里约 1.7%；放大后应占约 80%
    const style = wrapper.find('.clip-block').attributes('style');
    const widthPct = Number(/width: ([\d.]+)%/.exec(style ?? '')?.[1]);
    expect(widthPct).toBeGreaterThan(70);
  });

  it('概览条在全场视图下不响应指针（小地图语义），放大后出现窗口矩形与恢复按钮', async () => {
    wrapper = mountTimeline();
    expect(wrapper.find('.clip-overview-window').exists()).toBe(false);
    expect(wrapper.find('.clip-overview-reset').exists()).toBe(false);
    await wrapper.find('.clip-overview').trigger('pointerdown', pointerAt(200));
    expect(wrapper.emitted('seek')).toBeUndefined();
    await wrapper.setProps({ selectedId: 1 });
    expect(wrapper.find('.clip-overview-window').exists()).toBe(true);
    expect(wrapper.find('.clip-overview-reset').exists()).toBe(true);
  });
});
