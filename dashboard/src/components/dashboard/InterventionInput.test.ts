// @vitest-environment happy-dom
// InterventionInput.vue 共享干预输入条的组件级测试：模式初值取集合首项、
// 模式集合收窄后当前模式不在集合中时回落到首项并回执 modeChange
// （直播门控依赖这条同步链路：页面收窄可用模式，输入条自己跟上去）。

import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import InterventionInput from './InterventionInput.vue';

const NUDGE = { key: 'nudge', label: '幕后提醒', desc: '递话', placeholder: '提醒内容' };
const DANMAKU = { key: 'danmaku', label: '注入弹幕', desc: '弹幕', placeholder: '弹幕内容' };
const FORCE = { key: 'force', label: '强制回应', desc: '直驱', placeholder: '给主播的文字' };

function mountBar(modes: { key: string; label: string; desc: string; placeholder: string }[]) {
  return mount(InterventionInput, {
    props: { modes },
    global: { stubs: { ElInput: true, ElSelect: true, ElButton: true, ElIcon: true } },
  });
}

describe('InterventionInput 模式集合收窄', () => {
  it('当前模式不在收窄后的集合中时回落到首项并回执 modeChange', async () => {
    const wrapper = mountBar([DANMAKU, FORCE]);
    await wrapper.setProps({ modes: [NUDGE] });
    expect(wrapper.emitted('modeChange')).toEqual([['nudge']]);
  });

  it('当前模式仍在集合中时不回执（集合变化本身不惊动模式）', async () => {
    const wrapper = mountBar([NUDGE, DANMAKU]);
    await wrapper.setProps({ modes: [NUDGE] });
    expect(wrapper.emitted('modeChange')).toBeUndefined();
  });
});
