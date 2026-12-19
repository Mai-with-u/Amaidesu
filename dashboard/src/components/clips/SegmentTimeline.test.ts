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

describe('拖段边缘（画面跟随）', () => {
  // 10 分钟场次摊 800px：每像素 750ms；段 [100s, 200s]
  const SPAN_MS = 600_000;
  const msAt = (x: number): number => SESSION_START + (x / TRACK_WIDTH) * SPAN_MS;

  function mountSmallTimeline(): ReturnType<typeof mountTimeline> {
    return mountTimeline({
      sessionEndMs: SESSION_START + SPAN_MS,
      segments: [
        makeSegment({ start_ms: SESSION_START + 100_000, end_ms: SESSION_START + 200_000 }),
      ],
    });
  }

  it('跨过拖动阈值才开始：scrub-start → scrub-seek 跟随 → 松手 scrub-end + resize', async () => {
    wrapper = mountSmallTimeline();
    await wrapper.find('.clip-block-edge.is-end').trigger('pointerdown', pointerAt(267));
    await wrapper.find('.clip-track').trigger('pointermove', pointerAt(200));
    await wrapper.find('.clip-track').trigger('pointerup', pointerAt(200));
    const emitted = wrapper.emitted();
    expect(emitted['scrub-start']).toHaveLength(1);
    // 拖动开始与拖动中的跟随定位都从跨过阈值的那次移动算起
    expect(emitted['scrub-seek']).toEqual([[Math.round(msAt(200))]]);
    // 松手播放头停在松手时边缘处，随后提交 resize
    expect(emitted['scrub-end']).toEqual([[Math.round(msAt(200))]]);
    expect(emitted.resize).toEqual([[1, SESSION_START + 100_000, Math.round(msAt(200))]]);
  });

  it('单击边缘未拖动（未跨过阈值）不抛任何自定义事件', async () => {
    wrapper = mountSmallTimeline();
    await wrapper.find('.clip-block-edge.is-end').trigger('pointerdown', pointerAt(267));
    // 小幅移动仍在阈值内，也不算拖动
    await wrapper.find('.clip-track').trigger('pointermove', pointerAt(269));
    await wrapper.find('.clip-track').trigger('pointerup', pointerAt(269));
    const emitted = wrapper.emitted();
    expect(emitted['scrub-start']).toBeUndefined();
    expect(emitted['scrub-seek']).toBeUndefined();
    expect(emitted['scrub-end']).toBeUndefined();
    expect(emitted.resize).toBeUndefined();
    expect(emitted.select).toBeUndefined();
    expect(emitted.seek).toBeUndefined();
  });

  it('吸附默认开：拖边缘靠近播放头时对齐播放头并显示提示线，松手提示线消失', async () => {
    const playheadMs = SESSION_START + 150_300;
    wrapper = mountSmallTimeline();
    await wrapper.setProps({ playheadMs });
    // 指针落在 150.6s：距播放头 300ms、距整秒 151.0s 为 400ms → 吸播放头
    await wrapper.find('.clip-block-edge.is-end').trigger('pointerdown', pointerAt(267));
    await wrapper.find('.clip-track').trigger('pointermove', pointerAt(200.8));
    expect(wrapper.find('.clip-snap-line').exists()).toBe(true);
    await wrapper.find('.clip-track').trigger('pointerup', pointerAt(200.8));
    const emitted = wrapper.emitted();
    expect(emitted['scrub-end']).toEqual([[playheadMs]]);
    expect(emitted.resize).toEqual([[1, SESSION_START + 100_000, playheadMs]]);
    expect(wrapper.find('.clip-snap-line').exists()).toBe(false);
  });

  it('吸附关闭（snapEnabled=false）时用指针原值，整秒取整一并关闭，无提示线', async () => {
    wrapper = mountSmallTimeline();
    await wrapper.setProps({ snapEnabled: false, playheadMs: SESSION_START + 150_300 });
    await wrapper.find('.clip-block-edge.is-end').trigger('pointerdown', pointerAt(267));
    await wrapper.find('.clip-track').trigger('pointermove', pointerAt(200.8));
    await wrapper.find('.clip-track').trigger('pointerup', pointerAt(200.8));
    const emitted = wrapper.emitted();
    expect(emitted.resize).toEqual([[1, SESSION_START + 100_000, Math.round(msAt(200.8))]]);
    expect(wrapper.find('.clip-snap-line').exists()).toBe(false);
  });

  it('拖动松手：抛 select-only 不抛 select，随后的 click 被吞掉不选中', async () => {
    wrapper = mountSmallTimeline();
    await wrapper.find('.clip-block-edge.is-end').trigger('pointerdown', pointerAt(267));
    await wrapper.find('.clip-track').trigger('pointermove', pointerAt(200));
    await wrapper.find('.clip-track').trigger('pointerup', pointerAt(200));
    const emitted = wrapper.emitted();
    // 只选中不重开预览（画面停在边缘保持暂停）；拖动本身不触发 select
    expect(emitted['select-only']).toEqual([[1]]);
    expect(emitted.select).toBeUndefined();
    // 松手后浏览器补发的 click 被吞掉
    await wrapper.find('.clip-block').trigger('click');
    expect(wrapper.emitted().select).toBeUndefined();
    // 吞掉标志只生效一次：下一次单击段块照常选中
    await wrapper.find('.clip-block').trigger('click');
    expect(wrapper.emitted().select).toEqual([[1]]);
  });

  it('单击手柄未拖动：随后的 click 照常抛 select（不吞）', async () => {
    wrapper = mountSmallTimeline();
    await wrapper.find('.clip-block-edge.is-end').trigger('pointerdown', pointerAt(267));
    await wrapper.find('.clip-track').trigger('pointerup', pointerAt(267));
    expect(wrapper.emitted()['select-only']).toBeUndefined();
    await wrapper.find('.clip-block').trigger('click');
    expect(wrapper.emitted().select).toEqual([[1]]);
  });

  it('只对齐到整秒时静默取整但不显示提示线（阈值小于半秒的缩放下）', async () => {
    // 1 分钟场次摊 800px：每像素 75ms，阈值 450ms < 半秒——整秒取整可被避开
    wrapper = mountTimeline({
      sessionEndMs: SESSION_START + 60_000,
      segments: [makeSegment({ start_ms: SESSION_START + 10_000, end_ms: SESSION_START + 50_000 })],
    });
    // 指针落在 30.6s：无播放头、无其他段，最近整秒 31.0s 差 400ms（≤450ms）→ 取整
    await wrapper.find('.clip-block-edge.is-end').trigger('pointerdown', pointerAt(667));
    await wrapper.find('.clip-track').trigger('pointermove', pointerAt(408));
    expect(wrapper.find('.clip-snap-line').exists()).toBe(false);
    await wrapper.find('.clip-track').trigger('pointerup', pointerAt(408));
    expect(wrapper.emitted().resize).toEqual([[1, SESSION_START + 10_000, SESSION_START + 31_000]]);
  });

  it('拖段边期间吸附的播放头目标固定为拖动开始时的位置（playheadMs prop 更新不影响）', async () => {
    wrapper = mountSmallTimeline();
    // 播放头在 150.0s（px 200）：先把它摆成参考点
    await wrapper.setProps({ playheadMs: SESSION_START + 150_000 });
    await wrapper.find('.clip-block-edge.is-end').trigger('pointerdown', pointerAt(267));
    // 第一次移动：指针距按下时的播放头 750ms（≤4500）→ 对齐到它，有提示线
    await wrapper.find('.clip-track').trigger('pointermove', pointerAt(201));
    expect(wrapper.find('.clip-snap-line').exists()).toBe(true);
    // 模拟页面把播放头 prop 更新到下一次移动的指针处（画面跟随边缘的真实形态）：
    // 吸附目标仍是按下时的播放头，而不是被带走的实时播放头
    await wrapper.setProps({ playheadMs: SESSION_START + 157_500 });
    await wrapper.find('.clip-track').trigger('pointermove', pointerAt(210)); // 指针恰在 157.5s
    // 冻结目标距指针 7500ms 超阈值 → 无对象；整秒取整到 158.0s，无提示线
    // （若用实时播放头，指针会吸到它自己上一帧的位置上——发粘）
    expect(wrapper.find('.clip-snap-line').exists()).toBe(false);
    await wrapper.find('.clip-track').trigger('pointerup', pointerAt(210));
    expect(wrapper.emitted().resize).toEqual([
      [1, SESSION_START + 100_000, SESSION_START + 158_000],
    ]);
  });
});

describe('键盘修饰键守卫', () => {
  it('时间轴快捷键带 Ctrl/Meta/Alt 不生效：Ctrl+= 不改变视图窗口，裸 = 仍放大', async () => {
    wrapper = mountTimeline();
    window.dispatchEvent(new KeyboardEvent('keydown', { key: '=', ctrlKey: true }));
    await wrapper.vm.$nextTick();
    expect(wrapper.find('.clip-overview-window').exists()).toBe(false);
    window.dispatchEvent(new KeyboardEvent('keydown', { key: '=' }));
    await wrapper.vm.$nextTick();
    // 放大后视图不再是全场，出现概览窗口矩形
    expect(wrapper.find('.clip-overview-window').exists()).toBe(true);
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
