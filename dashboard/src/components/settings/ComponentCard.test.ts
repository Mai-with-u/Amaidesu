// @vitest-environment happy-dom
// ComponentCard 卡头徽标单一所有权的守护
//
// 卡头徽标只数 store 待保存清单里本卡 key 前缀下的记录（与页头徽标/变更清单
// 同源）——旧实现在卡内遍历字段树现场重算，数组元素子字段等不在字段树里的
// 记录数不到，出现「卡头 0 页头 1」的分叉。
//
// 场景回归：改一个数组元素子字段（记录键 `<卡>.<下标>.<子字段>`，字段树里
// 没有这个节点），页头（store.changeCount）与卡头徽标必须给出同一答案。

import { mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import ElementPlus from 'element-plus';
import { ConfigFieldType, type ConfigFieldSchema } from '@/types/settings';
import ComponentCard from './ComponentCard.vue';
import {
  CONFIG_EDIT_CONTEXT,
  createConfigEditContext,
  type ConfigEditContext,
} from './configEditContext';
import { useSettingsStore } from '@/stores/settings';

vi.mock('@/api', () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));

const CARD_KEY = 'svc.translator';
const HIDDEN_SLOT_KEY = 'svc.translator.glossary.0.term';

/** 卡片字段树：只有一棵普通子字段，故意不含记录键所在的节点（模拟字段树外的数组槽位） */
const CARD_FIELDS: ConfigFieldSchema[] = [
  {
    key: `${CARD_KEY}.strict`,
    label: '严格模式',
    type: ConfigFieldType.BOOLEAN,
    default: false,
    required: false,
    sensitive: false,
  },
];

function mountCard() {
  const store = useSettingsStore();
  store.currentValues = { svc: { translator: { strict: false, glossary: [{ term: 'a' }] } } };
  store.originalValues = JSON.parse(JSON.stringify(store.currentValues));
  const ctx: ConfigEditContext = createConfigEditContext(store);
  const wrapper = mount(ComponentCard, {
    props: {
      label: '翻译器',
      componentKey: CARD_KEY,
      enabledList: [],
      componentFields: CARD_FIELDS,
      onToggle: () => {},
    },
    global: {
      plugins: [ElementPlus],
      provide: { [CONFIG_EDIT_CONTEXT as symbol]: ctx },
    },
  });
  return { wrapper, store, ctx };
}

function badgeValue(wrapper: ReturnType<typeof mount>): string | null {
  const badge = wrapper.find('.card-header .el-badge__content');
  return badge.exists() ? badge.text() : null;
}

describe('卡头徽标与页头计数一致', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it('字段树外的数组元素子字段被改：卡头徽标与页头（store）都是 1', async () => {
    const { wrapper, store, ctx } = mountCard();
    expect(badgeValue(wrapper)).toBeNull();

    // 模拟数组元素槽位编辑：记录键不在卡片字段树里（数组编辑器整值写回前的前身语义）
    ctx.updateValue({ key: HIDDEN_SLOT_KEY, label: '词条' } as ConfigFieldSchema, 'b');
    await wrapper.vm.$nextTick();

    expect(store.changeCount).toBe(1);
    expect(badgeValue(wrapper)).toBe('1');
  });

  it('记录撤销后徽标消失', async () => {
    const { wrapper, store, ctx } = mountCard();
    ctx.updateValue({ key: HIDDEN_SLOT_KEY, label: '词条' } as ConfigFieldSchema, 'b');
    await wrapper.vm.$nextTick();
    expect(badgeValue(wrapper)).toBe('1');

    store.revertChange(HIDDEN_SLOT_KEY);
    await wrapper.vm.$nextTick();
    expect(store.changeCount).toBe(0);
    expect(badgeValue(wrapper)).toBeNull();
  });
});
