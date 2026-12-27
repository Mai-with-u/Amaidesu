/**
 * 配置编辑上下文：设置壳经 provide 下发、配置编辑组件链 inject 消费的 store 服务面。
 *
 * 字段值的读写与修改态判定只认这一份实现——store 的 pendingChanges 是「这项配置
 * 改了吗」的唯一事实源（页头徽标、卡头徽标、字段「已修改」标签全部由它回答），
 * 组件树不再逐层声明传递 getValue/updateValue 这类函数 props。
 *
 * 组件只应在 Settings 页内渲染：inject 不到即硬错（缺宿主是装配缺陷，不应静默降级）。
 * ModelConfigPage 是例外：它自身可独立挂载（详情页直达），拿不到上级 provide 时
 * 用 settings store 现场构造一份（与设置壳提供的同一实现、同一单例 store，语义无差别）。
 */
import { inject, provide, type InjectionKey } from 'vue';
import type { ConfigFieldSchema } from '@/types/settings';
import { isEqualJSON } from '@/utils/configField';
import { findFieldValue, updateFieldValueImmutably } from '@/utils/settingsSchema';
import { useSettingsStore, type SettingsStore } from '@/stores/settings';

export interface ConfigEditContext {
  /** 按点分 key 读当前值（嵌套路径逐段下钻，数组下标按字符串寻址） */
  getValue(key: string): unknown;
  /** 按点分 key 读已保存值（路径缺失返回 undefined） */
  getOriginal(key: string): unknown;
  /** 字段写路径：更新当前值并按 key 登记待保存变更（非法值也入记录，由 store 标记） */
  updateValue(field: ConfigFieldSchema, value: unknown): void;
  /** key 严格前缀（`key.`）下的待保存变更条数（卡头 / 分组标题行徽标） */
  getChangeCount(key: string): number;
  /**
   * 「已修改」判定：key 被某条待保存记录覆盖（自身或前缀祖先，数组元素槽位
   * 属于其数组字段的记录），且当前内容与已保存内容不同。
   */
  isModified(key: string, value: unknown): boolean;
}

export const CONFIG_EDIT_CONTEXT: InjectionKey<ConfigEditContext> = Symbol('config-edit-context');

/** 从 settings store 构造上下文实现（设置壳与独立挂载的 ModelConfigPage 共用） */
export function createConfigEditContext(store: SettingsStore): ConfigEditContext {
  return {
    getValue: key => findFieldValue(store.currentValues, key),
    getOriginal: key => store.originalValueAt(key),
    updateValue: (field, value) => {
      store.updateCurrentValues(updateFieldValueImmutably(store.currentValues, field.key, value));
      store.applyFieldChange(field, value, store.originalValueAt(field.key));
    },
    getChangeCount: key => store.pendingChanges.filter(c => c.key.startsWith(key + '.')).length,
    isModified: (key, value) => {
      // 没有记录覆盖的字段谈不上已修改——这一步同时挡掉旧实现的假阳性：
      // 原值缺失时拿默认值兜底比对，控件一初始化就亮「已修改」标
      const covered = store.pendingChanges.some(c => key === c.key || key.startsWith(c.key + '.'));
      if (!covered) return false;
      return !isEqualJSON(value, store.originalValueAt(key));
    },
  };
}

/** 设置壳入口：构造并 provide，返回同一份上下文供页面自身读写使用 */
export function provideConfigEditContext(
  store: SettingsStore = useSettingsStore(),
): ConfigEditContext {
  const ctx = createConfigEditContext(store);
  provide(CONFIG_EDIT_CONTEXT, ctx);
  return ctx;
}

/** 组件取配置编辑上下文（必须在提供者内使用） */
export function useConfigEditContext(): ConfigEditContext {
  const ctx = inject(CONFIG_EDIT_CONTEXT);
  if (!ctx) {
    throw new Error('配置编辑组件必须在 Settings 页内使用：缺少 ConfigEditContext');
  }
  return ctx;
}
