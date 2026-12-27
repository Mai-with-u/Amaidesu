// @vitest-environment happy-dom
// FieldRenderer「已修改」标签与非法值入链路的行为守护
//
// 「已修改」标签只认 store 的待保存清单（页头徽标/变更清单同源）——旧实现本地
// 拿 original+default 兜底比对，标签与 store 各说各话：store 有记录标签可以不亮，
// 原值缺失时的兜底口径也与清单不一致。
//
// 非法值不再静默吞：校验失败的值也上抛入清单（store 标记并阻止保存），控件
// 保留非法值显示与错误提示。钉住整条链：校验失败 → store 有记录 → hasChanges
// 为真 → 保存被拒 → 改回合法值记录更新 → 改回原值记录移除。

import { mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { defineComponent, h, ref } from 'vue';
import ElementPlus from 'element-plus';
import { ConfigFieldType, type ConfigFieldSchema } from '@/types/settings';
import FieldRenderer from './FieldRenderer.vue';
import { CONFIG_EDIT_CONTEXT, createConfigEditContext } from './configEditContext';
import { useSettingsStore } from '@/stores/settings';

vi.mock('@/api', () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));

/** 必填字符串字段（default 值已落位在配置里） */
const TOKEN_FIELD: ConfigFieldSchema = {
  key: 'bot.token',
  label: '访问令牌',
  type: ConfigFieldType.STRING,
  default: 'abc',
  required: true,
  sensitive: false,
};

function mountRenderer(
  modelValue: unknown,
  field: ConfigFieldSchema = TOKEN_FIELD,
  currentValues: Record<string, unknown> = { bot: { token: 'abc' } },
) {
  const store = useSettingsStore();
  store.currentValues = currentValues;
  store.originalValues = JSON.parse(JSON.stringify(currentValues));
  const ctx = createConfigEditContext(store);
  // 宿主按生产链路接线：控件上抛 → ctx.updateValue 写 store → 新值回灌控件
  const Host = defineComponent({
    setup() {
      const value = ref(modelValue);
      return () =>
        h(FieldRenderer, {
          field,
          modelValue: value.value,
          'onUpdate:modelValue': (v: unknown) => {
            ctx.updateValue(field, v);
            value.value = ctx.getValue(field.key);
          },
        });
    },
  });
  const wrapper = mount(Host, {
    global: {
      plugins: [ElementPlus],
      provide: { [CONFIG_EDIT_CONTEXT as symbol]: ctx },
    },
  });
  return { wrapper, store };
}

/** 往字符串输入框键入一个值（触发 @input 校验与上抛） */
async function type(wrapper: ReturnType<typeof mount>, value: string) {
  const input = wrapper.find('input');
  (input.element as HTMLInputElement).value = value;
  await input.trigger('input');
  await wrapper.vm.$nextTick();
}

describe('「已修改」标签由 store 待保存清单驱动', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it('初始无变更记录：不亮标', () => {
    const { wrapper, store } = mountRenderer('abc');
    expect(store.pendingChanges).toHaveLength(0);
    expect(wrapper.text()).not.toContain('已修改');
  });

  it('配置里没有该键、控件显示默认值：同样不亮标（旧实现的 default 兜底口径在这里失真）', () => {
    const { wrapper } = mountRenderer(undefined, TOKEN_FIELD, {});
    expect(wrapper.text()).not.toContain('已修改');
  });

  it('编辑入清单：亮标；改回原值记录移除后熄灭', async () => {
    const { wrapper, store } = mountRenderer('abc');

    await type(wrapper, 'xyz');
    expect(store.pendingChanges.map(c => c.key)).toEqual(['bot.token']);
    expect(wrapper.text()).toContain('已修改');

    await type(wrapper, 'abc');
    expect(store.pendingChanges).toHaveLength(0);
    expect(wrapper.text()).not.toContain('已修改');
  });
});

describe('非法值入变更链路', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it('必填字段清空：控件保留空值与错误提示，store 有非法记录，hasChanges 为真', async () => {
    const { wrapper, store } = mountRenderer('abc');

    await type(wrapper, '');

    // 控件所见：空值 + 错误提示（不再静默不 emit）
    expect((wrapper.find('input').element as HTMLInputElement).value).toBe('');
    expect(wrapper.text()).toContain('此字段为必填项');
    // 清单所存：同一条修改已入清单并标非法
    expect(store.pendingChanges).toHaveLength(1);
    expect(store.pendingChanges[0]).toMatchObject({
      key: 'bot.token',
      newValue: '',
      invalid: true,
    });
    expect(store.hasChanges).toBe(true);
  });

  it('有非法记录时保存被拒绝且不发请求；改回合法值后记录更新为合法', async () => {
    const { wrapper, store } = mountRenderer('abc');
    const { default: api } = await import('@/api');

    await type(wrapper, '');
    const blocked = await store.saveChanges();
    expect(blocked.success).toBe(false);
    expect(api.post).not.toHaveBeenCalled();

    await type(wrapper, 'new-token');
    expect(store.hasInvalidChanges).toBe(false);
    expect(store.pendingChanges[0]).toMatchObject({ newValue: 'new-token', invalid: false });
  });
});
