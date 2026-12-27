/* eslint-disable vue/one-component-per-file -- 测试需要宿主+消费两个内联组件 */
// @vitest-environment happy-dom
// useRefreshOnActivate 组合式的测试
//
// 覆盖：首次挂载只拉一次（防 keep-alive 首挂双发）、失活不拉、切回再拉。
// effectScope 不触发 activated/deactivated，须以真实组件挂在 <KeepAlive> 内
// 验证（写法同 useKeepAlivePolling.test.ts）。

import { defineComponent, h, KeepAlive } from 'vue';
import { mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { useRefreshOnActivate } from '@/composables/useRefreshOnActivate';

describe('useRefreshOnActivate（KeepAlive 内消费）', () => {
  let wrapper: VueWrapper | null = null;
  const load = vi.fn();

  afterEach(() => {
    wrapper?.unmount();
    wrapper = null;
    load.mockReset();
  });

  /** 宿主组件：消费组件挂在 <KeepAlive> 内，动态显隐触发激活钩子 */
  function mountInKeepAlive(): void {
    const Consumer = defineComponent({
      setup() {
        useRefreshOnActivate(load);
        return () => h('div');
      },
    });
    const Host = defineComponent({
      props: { show: { type: Boolean, default: true } },
      setup(props) {
        return () => h(KeepAlive, () => (props.show ? h(Consumer) : null));
      },
    });
    wrapper = mount(Host);
  }

  it('首次挂载只拉一次：紧随首挂的 onActivated 不重复拉取', () => {
    mountInKeepAlive();
    expect(load).toHaveBeenCalledTimes(1);
  });

  it('失活不拉，切回页面再拉一次', async () => {
    mountInKeepAlive();
    expect(load).toHaveBeenCalledTimes(1);

    await wrapper?.setProps({ show: false });
    expect(load).toHaveBeenCalledTimes(1);

    await wrapper?.setProps({ show: true });
    expect(load).toHaveBeenCalledTimes(2);
  });

  it('多次切回每次都拉', async () => {
    mountInKeepAlive();
    await wrapper?.setProps({ show: false });
    await wrapper?.setProps({ show: true });
    await wrapper?.setProps({ show: false });
    await wrapper?.setProps({ show: true });
    expect(load).toHaveBeenCalledTimes(3);
  });
});

describe('useRefreshOnActivate（KeepAlive 外消费）', () => {
  it('只有挂载那一次加载，onActivated 不会到来', () => {
    const load = vi.fn();
    const Consumer = defineComponent({
      setup() {
        useRefreshOnActivate(load);
        return () => h('div');
      },
    });
    const wrapper = mount(Consumer);
    expect(load).toHaveBeenCalledTimes(1);
    wrapper.unmount();
  });
});
