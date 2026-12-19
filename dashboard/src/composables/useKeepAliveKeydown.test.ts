// @vitest-environment happy-dom
/* eslint-disable vue/one-component-per-file -- 测试需要宿主+消费两个内联组件 */
// useKeepAliveKeydown 组合式测试：keep-alive + v-if 开关验证监听随激活态挂摘
// （切页不卸载组件的真实形态），与 ClipPreviewPlayer.template.test.ts 的挂载
// 用例同一手法。
import { mount } from '@vue/test-utils';
import { defineComponent, h, KeepAlive, ref } from 'vue';
import { describe, expect, it, vi } from 'vitest';
import { useKeepAliveKeydown } from './useKeepAliveKeydown';

describe('useKeepAliveKeydown', () => {
  it('激活态收到按键，失活后不再收到，重新激活后恢复', async () => {
    const handler = vi.fn();
    const shown = ref(true);
    // 使用组合式的组件本体放在 keep-alive 内：v-if 开关触发 onActivated/onDeactivated
    const Inner = defineComponent({
      setup() {
        useKeepAliveKeydown(handler);
        return () => h('div');
      },
    });
    const Harness = defineComponent({
      setup() {
        return () => h(KeepAlive, () => (shown.value ? h(Inner) : null));
      },
    });
    const wrapper = mount(Harness, { attachTo: document.body });

    // keep-alive 内首次挂载即触发 onActivated，监听已挂上（onMounted 同帧重复
    // 添加同一函数被浏览器去重，只响应一次）
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'k' }));
    expect(handler).toHaveBeenCalledTimes(1);

    shown.value = false;
    await wrapper.vm.$nextTick();
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'k' }));
    expect(handler).toHaveBeenCalledTimes(1); // 失活后不再生效

    shown.value = true;
    await wrapper.vm.$nextTick();
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'k' }));
    expect(handler).toHaveBeenCalledTimes(2); // 激活后恢复

    wrapper.unmount();
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'k' }));
    expect(handler).toHaveBeenCalledTimes(2); // 卸载兜底摘除
  });
});
