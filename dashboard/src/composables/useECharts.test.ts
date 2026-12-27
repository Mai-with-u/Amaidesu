/* eslint-disable vue/one-component-per-file -- 测试需要普通容器与容器晚到两种内联宿主 */
// @vitest-environment happy-dom
// useECharts.ts 图表生命周期承接的测试
//
// 覆盖：主题色板读取（CSS 变量映射、空白修剪、任意变量 readVar、主题切换后
// 重读）、挂载即 init + setOption、option 变化增量更新（不重建实例）、容器
// 晚到补初始化、容器整体替换时旧实例销毁、容器尺寸变化触发 resize、卸载时
// dispose 并断开 ResizeObserver（防实例泄漏）。
//
// echarts 用假体替身：happy-dom 没有 canvas 2d 上下文，真实 init 跑不起来；
// 这里只验证组合式的接线，不验证 echarts 本身。ResizeObserver 用桩替换并
// 保留实例供手动触发；getComputedStyle 用按 data-theme 取值的假体接管。

import { describe, expect, it, vi, beforeEach, afterEach, type Mock } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { defineComponent, h, nextTick, ref, type Component, type Ref } from 'vue';
import { mount, type VueWrapper } from '@vue/test-utils';
import type { EChartsCoreOption } from 'echarts/core';

import { useChartPalette, useECharts, type ChartPalette } from '@/composables/useECharts';
import { useThemeStore } from '@/stores/theme';

/** echarts 假体：记录每个 init 出来的实例，供断言销毁与增量更新 */
const echartsFake = vi.hoisted(() => {
  type FakeChart = {
    setOption: Mock;
    dispose: Mock;
    resize: Mock;
    getDom: Mock;
  };
  const created: FakeChart[] = [];
  return {
    created,
    use: vi.fn(),
    init: vi.fn((el: HTMLElement): FakeChart => {
      const instance: FakeChart = {
        setOption: vi.fn(),
        dispose: vi.fn(),
        resize: vi.fn(),
        getDom: vi.fn(() => el),
      };
      created.push(instance);
      return instance;
    }),
  };
});

vi.mock('echarts/core', () => ({ use: echartsFake.use, init: echartsFake.init }));
vi.mock('echarts/charts', () => ({ BarChart: {}, LineChart: {}, PieChart: {} }));
vi.mock('echarts/components', () => ({
  GridComponent: {},
  MarkLineComponent: {},
  TooltipComponent: {},
}));
vi.mock('echarts/renderers', () => ({ CanvasRenderer: {} }));

class ResizeObserverStub {
  static instances: ResizeObserverStub[] = [];
  callback: ResizeObserverCallback;
  observe = vi.fn();
  disconnect = vi.fn();
  unobserve = vi.fn();
  constructor(callback: ResizeObserverCallback) {
    this.callback = callback;
    ResizeObserverStub.instances.push(this);
  }
}

type ChartOption = Record<string, unknown>;

function makeHost(container: Ref<HTMLElement | null>, option: Ref<ChartOption>): Component {
  return defineComponent({
    setup() {
      useECharts(container, option as Ref<EChartsCoreOption>);
      return () => h('div', { ref: container });
    },
  });
}

/** 容器晚于挂载出现（外层 v-if）的宿主：渲染层不绑 ref，容器由测试手动置入 */
function makeLateHost(container: Ref<HTMLElement | null>, option: Ref<ChartOption>): Component {
  return defineComponent({
    setup() {
      useECharts(container, option as Ref<EChartsCoreOption>);
      return () => null;
    },
  });
}

describe('useECharts 图表生命周期', () => {
  let wrapper: VueWrapper | null = null;

  beforeEach(() => {
    vi.stubGlobal('ResizeObserver', ResizeObserverStub);
    ResizeObserverStub.instances = [];
    echartsFake.created.length = 0;
    echartsFake.init.mockClear();
  });

  afterEach(() => {
    wrapper?.unmount();
    wrapper = null;
    vi.unstubAllGlobals();
  });

  function makeOption(): Ref<ChartOption> {
    return ref<ChartOption>({ series: [{ type: 'line', data: [1, 2] }] });
  }

  it('挂载即 init 并写入初始 option，容器进入尺寸观察', () => {
    const container = ref<HTMLElement | null>(null);
    const option = makeOption();
    wrapper = mount(makeHost(container, option));

    const el = container.value as HTMLElement;
    expect(echartsFake.init).toHaveBeenCalledTimes(1);
    expect(echartsFake.init).toHaveBeenCalledWith(el);
    expect(echartsFake.created[0].setOption).toHaveBeenCalledWith(option.value);
    expect(ResizeObserverStub.instances[0].observe).toHaveBeenCalledWith(el);
  });

  it('option 变化走增量 setOption，不重建实例', async () => {
    const container = ref<HTMLElement | null>(null);
    const option = makeOption();
    wrapper = mount(makeHost(container, option));

    const nextOption: ChartOption = { series: [{ type: 'line', data: [3, 4] }] };
    option.value = nextOption;
    await nextTick();

    expect(echartsFake.created).toHaveLength(1);
    expect(echartsFake.created[0].setOption).toHaveBeenCalledTimes(2);
    expect(echartsFake.created[0].setOption).toHaveBeenLastCalledWith(nextOption);
  });

  it('容器晚于挂载出现时补初始化', async () => {
    const container = ref<HTMLElement | null>(null);
    const option = makeOption();
    wrapper = mount(makeLateHost(container, option));
    expect(echartsFake.init).not.toHaveBeenCalled();

    container.value = document.createElement('div');
    await nextTick();

    expect(echartsFake.init).toHaveBeenCalledTimes(1);
    expect(echartsFake.created[0].getDom()).toBe(container.value);
  });

  it('容器被整体替换时销毁旧实例并重建', async () => {
    const container = ref<HTMLElement | null>(null);
    const option = makeOption();
    wrapper = mount(makeHost(container, option));
    const firstEl = container.value as HTMLElement;

    const secondEl = document.createElement('div');
    container.value = secondEl;
    await nextTick();

    expect(echartsFake.created).toHaveLength(2);
    expect(echartsFake.created[0].dispose).toHaveBeenCalledTimes(1);
    expect(echartsFake.created[0].getDom()).toBe(firstEl);
    expect(echartsFake.created[1].getDom()).toBe(secondEl);
    // 旧观察者断开，新观察者盯住新容器
    expect(ResizeObserverStub.instances[0].disconnect).toHaveBeenCalledTimes(1);
    expect(ResizeObserverStub.instances[1].observe).toHaveBeenCalledWith(secondEl);
  });

  it('容器尺寸变化触发图表 resize', () => {
    const container = ref<HTMLElement | null>(null);
    wrapper = mount(makeHost(container, makeOption()));

    ResizeObserverStub.instances[0].callback([], {} as ResizeObserver);
    expect(echartsFake.created[0].resize).toHaveBeenCalledTimes(1);
  });

  it('卸载时销毁图表实例并断开尺寸观察', async () => {
    const container = ref<HTMLElement | null>(null);
    const option = makeOption();
    wrapper = mount(makeHost(container, option));

    wrapper.unmount();
    wrapper = null;
    expect(echartsFake.created[0].dispose).toHaveBeenCalledTimes(1);
    expect(ResizeObserverStub.instances[0].disconnect).toHaveBeenCalledTimes(1);
    // 卸载后 option 再变化不再触达实例
    option.value = { series: [] };
    await nextTick();
    expect(echartsFake.created[0].setOption).toHaveBeenCalledTimes(1);
  });
});

describe('useChartPalette 主题色板读取', () => {
  /** 两套主题各自的 CSS 变量假值；getComputedStyle 假体按 data-theme 取值 */
  const themeVars: Record<'light' | 'dark', Record<string, string>> = {
    light: {
      '--text-secondary': ' #5a5e66 ',
      '--text-placeholder': '#a8abb2',
      '--border-color': '#dcdfe6',
      '--border-color-light': '#e4e7ed',
      '--bg-hover': '#f5f7fa',
      '--font-mono': 'JetBrains Mono, monospace',
      '--color-primary': '#409eff',
      '--color-collector': '#67c23a',
      '--color-agent': '#e6a23c',
      '--color-other': '#909399',
    },
    dark: {
      '--text-secondary': ' #a3a6ad ',
      '--text-placeholder': '#8d9095',
      '--border-color': '#414243',
      '--border-color-light': '#414243',
      '--bg-hover': '#262727',
      '--font-mono': 'JetBrains Mono, monospace',
      '--color-primary': '#79bbff',
      '--color-collector': '#95d475',
      '--color-agent': '#eebe77',
      '--color-other': '#73767a',
    },
  };

  let readCalls = 0;

  beforeEach(() => {
    setActivePinia(createPinia());
    readCalls = 0;
    // canvas 不解析 CSS 变量，组合式运行时读实际色值；假体按当前 data-theme
    // 返回，与主题 store 写 <html data-theme> 的真实链路对接
    vi.stubGlobal('getComputedStyle', () => {
      readCalls += 1;
      const theme =
        document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
      const vars = themeVars[theme];
      return { getPropertyValue: (name: string): string => vars[name] ?? '' };
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('按名字读取 CSS 变量并修剪空白', () => {
    const palette: Ref<ChartPalette> = useChartPalette();
    expect(palette.value.textColor).toBe('#5a5e66');
    expect(palette.value.placeholderColor).toBe('#a8abb2');
    expect(palette.value.borderColor).toBe('#dcdfe6');
    expect(palette.value.borderColorLight).toBe('#e4e7ed');
    expect(palette.value.hoverBg).toBe('#f5f7fa');
    expect(palette.value.monoFont).toBe('JetBrains Mono, monospace');
    expect(palette.value.primaryColor).toBe('#409eff');
    expect(palette.value.collectorColor).toBe('#67c23a');
    expect(palette.value.agentColor).toBe('#e6a23c');
  });

  it('readVar 读预列清单之外的任意 CSS 变量', () => {
    const palette = useChartPalette();
    expect(palette.value.readVar('--color-other')).toBe('#909399');
    expect(palette.value.readVar('--not-defined')).toBe('');
  });

  it('主题切换后重读变量拿到新色值', () => {
    const palette = useChartPalette();
    expect(palette.value.textColor).toBe('#5a5e66');
    const readsBeforeSwitch = readCalls;

    const themeStore = useThemeStore();
    themeStore.preference = 'dark';
    expect(palette.value.textColor).toBe('#a3a6ad');
    expect(palette.value.primaryColor).toBe('#79bbff');
    expect(readCalls).toBeGreaterThan(readsBeforeSwitch);
  });
});
