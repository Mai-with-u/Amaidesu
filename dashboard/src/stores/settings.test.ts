// settings store 逐项撤销（revertChange）与非法值入链路的测试
//
// 覆盖：嵌套 key 的当前值恢复（恢复为 originalValues 对应值且不共享引用）、
// 撤销后待保存清单移除该条、撤销中间一项不影响其他项、撤销不存在的 key 零操作；
// 非法值（校验不通过）也进待保存清单并阻止保存，改回合法值/原值时记录随之更新。

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { ConfigFieldType, type ConfigFieldSchema, type PendingChange } from '@/types/settings';
import { restoreNestedValue, useSettingsStore } from '@/stores/settings';
import api from '@/api';

// store 模块顶部导入 api 单例，测试环境无后端，mock 掉即可
vi.mock('@/api', () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));

function makeField(key: string, overrides: Partial<ConfigFieldSchema> = {}): ConfigFieldSchema {
  return {
    key,
    label: key,
    type: ConfigFieldType.STRING,
    required: false,
    sensitive: false,
    ...overrides,
  };
}

function makeChange(key: string, oldValue: unknown, newValue: unknown): PendingChange {
  return { key, oldValue, newValue, field: makeField(key) };
}

describe('settings store revertChange', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it('嵌套 key 撤销：当前值恢复为原始值，清单移除该条', () => {
    const store = useSettingsStore();
    store.currentValues = {
      model: { provider: { name: 'openai', key: 'new-key' }, temperature: 0.7 },
    };
    store.originalValues = {
      model: { provider: { name: 'openai', key: 'old-key' }, temperature: 0.7 },
    };
    store.pendingChanges = [
      makeChange('model.provider.key', 'old-key', 'new-key'),
      makeChange('model.temperature', 0.7, 0.9),
    ];

    store.revertChange('model.provider.key');

    const values = store.currentValues as Record<string, any>;
    const originals = store.originalValues as Record<string, any>;
    expect(store.pendingChanges.map(c => c.key)).toEqual(['model.temperature']);
    expect(values.model.provider.key).toBe('old-key');
    // 恢复走浅拷贝，不得与 originalValues 共享沿途对象引用
    expect(values.model).not.toBe(originals.model);
    expect(values.model.provider).not.toBe(originals.model.provider);
  });

  it('撤销中间一项：其余两项保留且值不受影响', () => {
    const store = useSettingsStore();
    store.currentValues = { a: 1, b: 2, c: 3 };
    store.originalValues = { a: 0, b: 0, c: 0 };
    store.pendingChanges = [makeChange('a', 0, 1), makeChange('b', 0, 2), makeChange('c', 0, 3)];

    store.revertChange('b');

    expect(store.pendingChanges.map(c => c.key)).toEqual(['a', 'c']);
    expect(store.currentValues).toEqual({ a: 1, b: 0, c: 3 });
  });

  it('撤销不存在的 key：零操作', () => {
    const store = useSettingsStore();
    store.currentValues = { a: 1 };
    store.originalValues = { a: 1 };
    store.pendingChanges = [makeChange('a', 1, 2)];

    store.revertChange('no.such.key');

    expect(store.pendingChanges).toHaveLength(1);
    expect(store.currentValues).toEqual({ a: 1 });
  });

  it('原始值路径缺失时撤销：叶子键被删除', () => {
    const store = useSettingsStore();
    store.currentValues = { infra: { dashboard: { port: 60215 } } };
    store.originalValues = { infra: { dashboard: {} } };
    store.pendingChanges = [makeChange('infra.dashboard.port', undefined, 60215)];

    store.revertChange('infra.dashboard.port');

    expect(store.pendingChanges).toHaveLength(0);
    expect((store.currentValues as Record<string, any>).infra.dashboard).toEqual({});
  });
});

describe('restoreNestedValue', () => {
  it('undefined 值删除叶子，普通值沿途浅拷贝写入', () => {
    const tree = { a: { b: { c: 1 }, d: 2 }, e: 3 };
    expect(restoreNestedValue(tree, 'a.b.c', undefined)).toEqual({ a: { b: {}, d: 2 }, e: 3 });
    expect(restoreNestedValue(tree, 'a.d', 9)).toEqual({ a: { b: { c: 1 }, d: 9 }, e: 3 });
    // 传入树未被原地修改
    expect(tree).toEqual({ a: { b: { c: 1 }, d: 2 }, e: 3 });
  });
});

describe('非法值入变更链路', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  function seedStore() {
    const store = useSettingsStore();
    store.currentValues = { bot: { name: '麦麦', token: 'abc' } };
    store.originalValues = { bot: { name: '麦麦', token: 'abc' } };
    return store;
  }

  it('必填字段清空：记录入清单且标记非法，保存被拒绝且不发起请求', async () => {
    const store = seedStore();
    const field = makeField('bot.token', { required: true });

    store.applyFieldChange(field, '', store.originalValueAt('bot.token'));

    expect(store.pendingChanges).toHaveLength(1);
    expect(store.pendingChanges[0]).toMatchObject({ key: 'bot.token', invalid: true });
    expect(store.hasChanges).toBe(true);
    expect(store.hasInvalidChanges).toBe(true);

    const result = await store.saveChanges();
    expect(result.success).toBe(false);
    expect(api.post).not.toHaveBeenCalled();
  });

  it('数值超出下界同样标非法入清单（与控件校验同源）', () => {
    const store = seedStore();
    const field = makeField('bot.limit', { type: ConfigFieldType.INTEGER, validation: { min: 1 } });
    store.currentValues = { bot: { limit: 5 } };
    store.originalValues = { bot: { limit: 5 } };

    store.applyFieldChange(field, 0, 5);

    expect(store.pendingChanges[0]).toMatchObject({ key: 'bot.limit', newValue: 0, invalid: true });
  });

  it('改回合法值：记录更新为合法（不再标非法）；改回原值：记录移除', () => {
    const store = seedStore();
    const field = makeField('bot.token', { required: true });
    const original = store.originalValueAt('bot.token');

    store.applyFieldChange(field, '', original);
    expect(store.pendingChanges[0]?.invalid).toBe(true);

    store.applyFieldChange(field, 'xyz', original);
    expect(store.pendingChanges).toHaveLength(1);
    expect(store.pendingChanges[0]).toMatchObject({ newValue: 'xyz', invalid: false });
    expect(store.hasInvalidChanges).toBe(false);

    store.applyFieldChange(field, 'abc', original);
    expect(store.pendingChanges).toHaveLength(0);
    expect(store.hasChanges).toBe(false);
  });

  it('合法值变更不受影响：入清单、不标非法、保存照常发起', async () => {
    const store = seedStore();
    vi.mocked(api.post).mockResolvedValue({
      data: { success: true, message: 'ok', requires_restart: false },
    });

    const field = makeField('bot.name');
    store.applyFieldChange(field, '小麦', store.originalValueAt('bot.name'));

    expect(store.pendingChanges[0]).toMatchObject({ invalid: false });
    const result = await store.saveChanges();
    expect(result.success).toBe(true);
    expect(api.post).toHaveBeenCalledTimes(1);
  });
});
