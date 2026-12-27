/* eslint-disable vue/one-component-per-file -- 测试需要宿主+消费两个内联组件 */
// @vitest-environment happy-dom
// useKeepAliveSubscription 组合式的测试
//
// 覆盖：keep-alive 首次挂载只订阅一份（onMounted 与 onActivated 同帧防重）、
// 失活退订、再激活重订阅、失活后卸载不重复退订；KeepAlive 外直接挂载时
// onMounted 订阅、卸载由 onBeforeUnmount 兜底退订。
// effectScope 不触发 activated/deactivated，须以真实组件挂在 <KeepAlive> 内验证
// （写法与 useKeepAlivePolling.test.ts 的激活态模拟一致）。

import { defineComponent, h, KeepAlive } from 'vue';
import { mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { useKeepAliveSubscription } from '@/composables/useKeepAliveSubscription';

/** 可断言 $subscribe / 退订调用次数的 store 桩 */
function createFakeStore() {
  const unsubscribeSpy = vi.fn();
  const $subscribe = vi.fn(() => unsubscribeSpy);
  return { store: { $subscribe }, $subscribe, unsubscribeSpy };
}

describe('useKeepAliveSubscription（KeepAlive 内消费）', () => {
  let wrapper: VueWrapper | null = null;

  afterEach(() => {
    wrapper?.unmount();
    wrapper = null;
  });

  /** 宿主组件：消费组件挂在 <KeepAlive> 内，动态显隐触发激活钩子 */
  function mountInKeepAlive(
    store: { $subscribe: (callback: () => void) => () => void },
    callback: () => void,
  ) {
    const Consumer = defineComponent({
      setup() {
        useKeepAliveSubscription(store, callback);
        return () => h('div');
      },
    });
    const Host = defineComponent({
      props: { show: { type: Boolean, default: true } },
      setup(props) {
        return () => h(KeepAlive, () => (props.show ? h(Consumer) : null));
      },
    });
    return mount(Host);
  }

  it('keep-alive 首次挂载即订阅，且 onMounted 与 onActivated 同帧只订阅一份', () => {
    const callback = vi.fn();
    const { store, $subscribe, unsubscribeSpy } = createFakeStore();
    wrapper = mountInKeepAlive(store, callback);

    expect($subscribe).toHaveBeenCalledTimes(1);
    expect($subscribe).toHaveBeenCalledWith(callback);
    expect(unsubscribeSpy).not.toHaveBeenCalled();
  });

  it('失活后退订，再激活重新订阅', async () => {
    const callback = vi.fn();
    const { store, $subscribe, unsubscribeSpy } = createFakeStore();
    wrapper = mountInKeepAlive(store, callback);

    await wrapper.setProps({ show: false });
    expect(unsubscribeSpy).toHaveBeenCalledTimes(1);

    await wrapper.setProps({ show: true });
    expect($subscribe).toHaveBeenCalledTimes(2);
    expect(unsubscribeSpy).toHaveBeenCalledTimes(1);
  });

  it('失活后卸载宿主：兜底退订不重复执行', async () => {
    const callback = vi.fn();
    const { store, unsubscribeSpy } = createFakeStore();
    wrapper = mountInKeepAlive(store, callback);

    await wrapper.setProps({ show: false });
    expect(unsubscribeSpy).toHaveBeenCalledTimes(1);
    wrapper.unmount();
    wrapper = null;
    expect(unsubscribeSpy).toHaveBeenCalledTimes(1);
  });
});

describe('useKeepAliveSubscription（KeepAlive 外直接挂载）', () => {
  it('onMounted 订阅，组件卸载时 onBeforeUnmount 兜底退订', () => {
    const callback = vi.fn();
    const { store, $subscribe, unsubscribeSpy } = createFakeStore();
    const Consumer = defineComponent({
      setup() {
        useKeepAliveSubscription(store, callback);
        return () => h('div');
      },
    });
    const wrapper = mount(Consumer);
    expect($subscribe).toHaveBeenCalledTimes(1);
    wrapper.unmount();
    expect(unsubscribeSpy).toHaveBeenCalledTimes(1);
  });
});
