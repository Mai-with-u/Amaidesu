// 模型域专用配置页纯逻辑工具的测试
//
// 覆盖：分组计算（groupModelsByProvider 含悬空引用归桶）、改名引用方计算、
// 改名级联（模型侧 / profile 名单侧）、合成 key 解析、新条目默认值与唯一名。

import { describe, expect, it } from 'vitest';
import type { ModelEntityKind } from './modelConfig';
import { ConfigFieldType, type ConfigFieldSchema } from '@/types/settings';
import {
  MODELS_KEY,
  MODEL_PAGE_SECTIONS,
  PROVIDERS_KEY,
  apiKeySet,
  applyModelRenameToProfileLists,
  applyProviderRenameToModels,
  buildDefaultItem,
  buildModelEntityKey,
  danglingModelRefs,
  diffModelList,
  embeddingStatus,
  embeddingTag,
  diffCountAgainst,
  disabledModelSaveBlockers,
  formatPrice,
  groupModelsByProvider,
  isModelDisabled,
  makeItemField,
  modelNameReferences,
  modelUsageChips,
  parseModelEntityKey,
  parseArrayItemKey,
  profileName,
  providerDotColor,
  providerNameReferences,
  appendToModelList,
  formatWaitMs,
  modelUsageCounts,
  moveModelListItem,
  removeModelListItem,
  uniqueName,
  SELECTION_STRATEGY_OPTIONS,
} from './modelConfig';

function makeField(key: string, defaultVal?: unknown): ConfigFieldSchema {
  return {
    key,
    label: key,
    type: ConfigFieldType.STRING,
    default: defaultVal,
    required: false,
    sensitive: false,
  };
}

describe('parseArrayItemKey', () => {
  it('解析合成 key 为数组下标与相对字段名', () => {
    expect(parseArrayItemKey(`${PROVIDERS_KEY}.0.name`, PROVIDERS_KEY)).toEqual({
      index: 0,
      relKey: 'name',
    });
    expect(parseArrayItemKey(`${MODELS_KEY}.12.api_provider`, MODELS_KEY)).toEqual({
      index: 12,
      relKey: 'api_provider',
    });
  });

  it('前缀不符或格式非法时返回 null', () => {
    expect(parseArrayItemKey('model.llm_profiles.planner.temperature', PROVIDERS_KEY)).toBeNull();
    expect(parseArrayItemKey(`${PROVIDERS_KEY}.name`, PROVIDERS_KEY)).toBeNull();
    expect(parseArrayItemKey(`${PROVIDERS_KEY}.x.name`, PROVIDERS_KEY)).toBeNull();
    expect(parseArrayItemKey(`${PROVIDERS_KEY}.-1.name`, PROVIDERS_KEY)).toBeNull();
  });

  it('makeItemField 克隆字段并携带合成 key，原字段不被修改', () => {
    const sub = makeField('name', 'default');
    const cloned = makeItemField(sub, PROVIDERS_KEY, 2);
    expect(cloned.key).toBe(`${PROVIDERS_KEY}.2.name`);
    expect(cloned.label).toBe('name');
    expect(sub.key).toBe('name');
  });
});

describe('groupModelsByProvider', () => {
  const providers = [{ name: 'openai' }, { name: 'deepseek' }];
  const models = [
    { name: 'gpt-4o', api_provider: 'openai' },
    { name: 'deepseek-chat', api_provider: 'deepseek' },
    { name: 'gpt-mini', api_provider: 'openai' },
  ];

  it('按 api_provider 分桶并保留扁平数组下标', () => {
    const { byProvider, unassigned } = groupModelsByProvider(models, providers);
    expect(unassigned).toEqual([]);
    expect(byProvider.get('openai')!.map(e => e.model.name)).toEqual(['gpt-4o', 'gpt-mini']);
    expect(byProvider.get('openai')!.map(e => e.index)).toEqual([0, 2]);
    expect(byProvider.get('deepseek')!.map(e => e.model.name)).toEqual(['deepseek-chat']);
    expect(byProvider.has('不存在的')).toBe(false);
  });

  it('api_provider 指向不存在 provider 的模型归入 unassigned', () => {
    const dangling = [{ name: 'lost', api_provider: 'ghost' }];
    const { byProvider, unassigned } = groupModelsByProvider(dangling, providers);
    expect(byProvider.get('openai')).toEqual([]);
    expect(unassigned.map(e => e.model.name)).toEqual(['lost']);
  });
});

describe('改名引用方计算', () => {
  it('providerNameReferences 返回指向旧 provider 名的模型名', () => {
    const models = [
      { name: 'a', api_provider: 'openai' },
      { name: 'b', api_provider: 'deepseek' },
      { name: 'c', api_provider: 'openai' },
    ];
    expect(providerNameReferences(models, 'openai')).toEqual(['a', 'c']);
    expect(providerNameReferences(models, 'none')).toEqual([]);
  });

  it('modelNameReferences 返回 model_list 含旧模型名的 profile key', () => {
    const entries = [
      { key: 'model.llm_profiles.planner', modelList: ['a', 'b'] },
      { key: 'model.llm_profiles.replier', modelList: ['c'] },
    ];
    expect(modelNameReferences(entries, 'a')).toEqual(['model.llm_profiles.planner']);
    expect(modelNameReferences(entries, 'zzz')).toEqual([]);
  });
});

describe('改名级联', () => {
  it('applyProviderRenameToModels 只改指向旧名的 api_provider，且不共享元素引用', () => {
    const models = [
      { name: 'a', api_provider: 'openai' },
      { name: 'b', api_provider: 'deepseek' },
    ];
    const next = applyProviderRenameToModels(models, 'openai', 'gpt');
    expect(next[0]).toEqual({ name: 'a', api_provider: 'gpt' });
    expect(next[1]).toEqual({ name: 'b', api_provider: 'deepseek' });
    expect(next[0]).not.toBe(models[0]);
    expect(models[0].api_provider).toBe('openai');
  });

  it('applyModelRenameToProfileLists 只返回受影响 profile 的新名单', () => {
    const entries = [
      { key: 'model.llm_profiles.planner', modelList: ['a', 'b'] },
      { key: 'model.llm_profiles.replier', modelList: ['b'] },
      { key: 'model.llm_profiles.summary', modelList: ['c'] },
    ];
    const changed = applyModelRenameToProfileLists(entries, 'b', 'bb');
    expect(changed).toEqual([
      { key: 'model.llm_profiles.planner', modelList: ['a', 'bb'] },
      { key: 'model.llm_profiles.replier', modelList: ['bb'] },
    ]);
    // 原名单不被原地修改
    expect(entries[0].modelList).toEqual(['a', 'b']);
  });
});

describe('buildDefaultItem / uniqueName / diffCountAgainst', () => {
  it('buildDefaultItem 取子字段默认值并深拷贝对象默认', () => {
    const fields = [
      makeField('name', 'default'),
      makeField('max_retries', 3),
      makeField('extra_body', { a: 1 }),
    ];
    const item = buildDefaultItem(fields);
    expect(item).toEqual({ name: 'default', max_retries: 3, extra_body: { a: 1 } });
    const second = buildDefaultItem(fields);
    expect(item.extra_body).not.toBe(second.extra_body);
  });

  it('uniqueName 未占用直接用，占用则追加序号', () => {
    expect(uniqueName(['a', 'b'], 'c')).toBe('c');
    expect(uniqueName(['a'], 'a')).toBe('a-2');
    expect(uniqueName(['a', 'a-2'], 'a')).toBe('a-3');
  });

  it('diffCountAgainst 统计同下标对象的逐字段差异数', () => {
    expect(diffCountAgainst({ name: 'a', n: 1 }, { name: 'a', n: 1 })).toBe(0);
    expect(diffCountAgainst({ name: 'a', n: 1 }, { name: 'b', n: 1 })).toBe(1);
    expect(diffCountAgainst({ name: 'a', n: 1 }, { name: 'b', n: 2 })).toBe(2);
    expect(diffCountAgainst(undefined, { name: 'a' })).toBe(0);
  });
});

describe('profileName', () => {
  it('取出 profile 原名，不做中文映射', () => {
    expect(profileName('model.llm_profiles.planner')).toBe('planner');
    expect(profileName('model.llm_profiles.custom')).toBe('custom');
  });
});

describe('isModelDisabled / disabledModelSaveBlockers', () => {
  it('isModelDisabled 只认 enabled === false；字段缺失（旧响应）视为启用', () => {
    expect(isModelDisabled({ enabled: false })).toBe(true);
    expect(isModelDisabled({ enabled: true })).toBe(false);
    expect(isModelDisabled({})).toBe(false);
    expect(isModelDisabled(undefined)).toBe(false);
  });

  it('名单里全部模型停用时报出用途名，任一启用即放行', () => {
    const models = [
      { name: 'down-a', enabled: false },
      { name: 'down-b', enabled: false },
      { name: 'up', enabled: true },
    ];
    const profiles = [
      { name: 'planner', modelList: ['down-a', 'down-b'] },
      { name: 'replier', modelList: ['down-a', 'up'] },
    ];
    expect(disabledModelSaveBlockers(models, profiles)).toEqual([
      '用途 planner 将无可用模型（其名单模型全部处于停用状态）',
    ]);
  });

  it('名单缺字段的模型按启用算；悬空引用不算停用；空名单不拦', () => {
    const models = [{ name: 'down', enabled: false }];
    const profiles = [
      { name: 'summary', modelList: ['down', 'ghost'] },
      { name: 'vision', modelList: [] },
    ];
    expect(disabledModelSaveBlockers(models, profiles)).toEqual([]);
  });
});

describe('modelUsageChips / danglingModelRefs / apiKeySet / formatPrice', () => {
  const entries = [
    { key: 'model.llm_profiles.planner', modelList: ['a', 'b'] },
    { key: 'model.llm_profiles.replier', modelList: ['a'] },
  ];

  it('modelUsageChips 主模型显示用途名，备选追加·备选后缀', () => {
    expect(modelUsageChips(entries, 'a')).toEqual(['planner', 'replier']);
    expect(modelUsageChips(entries, 'b')).toEqual(['planner·备选']);
    expect(modelUsageChips(entries, 'c')).toEqual([]);
  });

  it('danglingModelRefs 返回不在注册表的名字并去重，空串不算', () => {
    expect(danglingModelRefs(['a', 'x', 'y', 'x'], ['a'])).toEqual(['x', 'y']);
    expect(danglingModelRefs(['', 'a'], ['a'])).toEqual([]);
  });

  it('apiKeySet 判定非空即已设置，undefined/空白为未设置', () => {
    expect(apiKeySet('sk-1')).toBe(true);
    expect(apiKeySet('  ')).toBe(false);
    expect(apiKeySet(undefined)).toBe(false);
  });

  it('formatPrice 数值带 ¥ 前缀，缺值显示 —', () => {
    expect(formatPrice(1)).toBe('¥1');
    expect(formatPrice(0)).toBe('¥0');
    expect(formatPrice(undefined)).toBe('—');
    expect(formatPrice('')).toBe('—');
  });
});

describe('embeddingStatus', () => {
  const providers = [
    { name: 'siliconflow', api_key: '' },
    { name: 'local', api_key: 'sk-1' },
  ];

  it.each([
    [{ enabled: false, provider: 'local', model: 'bge-m3' }, false, '总开关关着'],
    [{ enabled: true, provider: 'local', model: '' }, false, '没填嵌入模型'],
    [{ enabled: true, provider: 'nope', model: 'bge-m3' }, false, '没有「nope」'],
    [
      { enabled: true, provider: 'siliconflow', model: 'BAAI/bge-m3' },
      false,
      '「siliconflow」没填密钥',
    ],
    [{ enabled: true, provider: 'local', model: 'bge-m3' }, true, '配置已填齐：「local」的 bge-m3'],
  ])('%o → ready=%s', (embedding, ready, fragment) => {
    const status = embeddingStatus(embedding, providers);
    expect(status.ready).toBe(ready);
    expect(status.text).toContain(fragment);
  });

  it('没配好时都写明只走关键词与规则', () => {
    expect(
      embeddingStatus({ enabled: true, provider: 'siliconflow', model: 'x' }, providers).text,
    ).toContain('只走关键词与规则');
  });
});

describe('embeddingTag', () => {
  const running = {
    ready: true,
    text: '语义检索开着：嵌入模型 BAAI/bge-m3（provider siliconflow）',
  };
  const off = { ready: false, text: '语义检索没开：嵌入未配置（siliconflow 没填 api_key）' };
  const filled = { ready: true, text: '配置已填齐：「siliconflow」的 BAAI/bge-m3' };
  const missing = { ready: false, text: '嵌入未配置：「siliconflow」没填密钥，只走关键词与规则' };

  it('以后端实际状态为准：后端开着就是开着，不看页面上的密钥字段', () => {
    expect(embeddingTag(running, missing)).toEqual(running);
    expect(embeddingTag(off, missing)).toEqual(off);
  });

  it('后端没开、页面配置已填齐：提示重启后生效', () => {
    const tag = embeddingTag(off, filled);
    expect(tag.ready).toBe(false);
    expect(tag.text).toContain('没填 api_key');
    expect(tag.text).toContain('重启后生效');
  });

  it('读不到后端状态时如实说读不到', () => {
    expect(embeddingTag(null, filled)).toEqual({ ready: false, text: '读不到语义检索的运行状态' });
  });
});

describe('buildModelEntityKey / parseModelEntityKey', () => {
  it('三类实体键构造与解析互逆', () => {
    const cases: [ModelEntityKind, string][] = [
      ['model', 'gpt-4o'],
      ['provider', 'siliconflow'],
      ['profile', 'planner'],
    ];
    for (const [kind, name] of cases) {
      const key = buildModelEntityKey(kind, name);
      expect(parseModelEntityKey(key)).toEqual({ kind, name, fieldPath: '' });
      expect(parseModelEntityKey(key)?.name).toBe(name);
    }
  });

  it('构造结果符合约定格式', () => {
    expect(buildModelEntityKey('model', 'gpt-4o')).toBe('model.llm_models@gpt-4o');
    expect(buildModelEntityKey('provider', 'siliconflow')).toBe('model.llm_providers@siliconflow');
    expect(buildModelEntityKey('profile', 'planner')).toBe('model.llm_profiles.planner');
    expect(buildModelEntityKey('profile', 'planner', 'model_list')).toBe(
      'model.llm_profiles.planner.model_list',
    );
    expect(buildModelEntityKey('profile', 'planner', 'selection_strategy.name')).toBe(
      'model.llm_profiles.planner.selection_strategy.name',
    );
  });

  it('用途键解析出字段后缀路径', () => {
    expect(parseModelEntityKey('model.llm_profiles.planner.model_list')).toEqual({
      kind: 'profile',
      name: 'planner',
      fieldPath: 'model_list',
    });
    expect(parseModelEntityKey('model.llm_profiles.planner.selection_strategy.name')).toEqual({
      kind: 'profile',
      name: 'planner',
      fieldPath: 'selection_strategy.name',
    });
  });

  it('模型名含点时按整段名字解析（数组实体键不支持字段后缀）', () => {
    const key = buildModelEntityKey('model', 'gemini-2.5-pro');
    expect(parseModelEntityKey(key)).toEqual({
      kind: 'model',
      name: 'gemini-2.5-pro',
      fieldPath: '',
    });
  });

  it('非实体键返回 null', () => {
    expect(parseModelEntityKey('model.embedding.enabled')).toBeNull();
    expect(parseModelEntityKey('price_in')).toBeNull();
    expect(parseModelEntityKey('model.llm_models@')).toBeNull();
    expect(parseModelEntityKey('model.llm_profiles.')).toBeNull();
  });
});

describe('用途名单操作（move / remove / append）', () => {
  it('moveModelListItem 中间位上移下移各交换相邻两项', () => {
    expect(moveModelListItem(['a', 'b', 'c'], 1, -1)).toEqual(['b', 'a', 'c']);
    expect(moveModelListItem(['a', 'b', 'c'], 1, 1)).toEqual(['a', 'c', 'b']);
    expect(moveModelListItem(['a', 'b', 'c'], 0, 1)).toEqual(['b', 'a', 'c']);
  });

  it('moveModelListItem 边界位与非法下标不移动，返回内容不变的副本', () => {
    expect(moveModelListItem(['a', 'b'], 0, -1)).toEqual(['a', 'b']);
    expect(moveModelListItem(['a', 'b'], 1, 1)).toEqual(['a', 'b']);
    expect(moveModelListItem(['a'], 5, -1)).toEqual(['a']);
    expect(moveModelListItem(['a', 'b'], -1, 1)).toEqual(['a', 'b']);
    const src = ['a', 'b'];
    const next = moveModelListItem(src, 0, -1);
    expect(next).not.toBe(src);
    expect(next).toEqual(['a', 'b']);
  });

  it('moveModelListItem 空名单原样返回', () => {
    expect(moveModelListItem([], 0, 1)).toEqual([]);
  });

  it('removeModelListItem 按位删除，越界不动', () => {
    expect(removeModelListItem(['a', 'b', 'c'], 1)).toEqual(['a', 'c']);
    expect(removeModelListItem(['a'], 0)).toEqual([]);
    expect(removeModelListItem(['a', 'b'], 2)).toEqual(['a', 'b']);
    expect(removeModelListItem([], 0)).toEqual([]);
  });

  it('appendToModelList 末尾追加且不改原数组', () => {
    const src = ['a'];
    const next = appendToModelList(src, 'b');
    expect(next).toEqual(['a', 'b']);
    expect(src).toEqual(['a']);
  });
});

describe('modelUsageCounts', () => {
  it('第 1 位计首选，其余位计备用', () => {
    const entries = [
      { modelList: ['a', 'b'] },
      { modelList: ['b', 'a', 'a'] },
      { modelList: ['c'] },
    ];
    expect(modelUsageCounts(entries, 'a')).toEqual({ first: 1, backup: 2 });
    expect(modelUsageCounts(entries, 'b')).toEqual({ first: 1, backup: 1 });
    expect(modelUsageCounts(entries, 'c')).toEqual({ first: 1, backup: 0 });
    expect(modelUsageCounts(entries, 'x')).toEqual({ first: 0, backup: 0 });
  });
});

describe('formatWaitMs', () => {
  it.each([
    [0, '一直等'],
    [undefined, '一直等'],
    [60000, '1 分钟'],
    [120000, '2 分钟'],
    [15000, '15 秒'],
    [1000, '1 秒'],
    [500, '500 毫秒'],
  ])('%p → %s', (value, expected) => {
    expect(formatWaitMs(value)).toBe(expected);
  });
});

describe('providerDotColor', () => {
  it('同名的提供商恒同色，色值取自 Element Plus 出厂色变量', () => {
    expect(providerDotColor('deepseek')).toBe(providerDotColor('deepseek'));
    const palette = [
      'var(--el-color-primary)',
      'var(--el-color-success)',
      'var(--el-color-warning)',
      'var(--el-color-danger)',
      'var(--el-color-info)',
    ];
    expect(palette).toContain(providerDotColor('sheep'));
  });
});

describe('SELECTION_STRATEGY_OPTIONS', () => {
  it('三选一：sequential / balance / random，各带一句运行时解释', () => {
    expect(SELECTION_STRATEGY_OPTIONS.map(o => o.value)).toEqual([
      'sequential',
      'balance',
      'random',
    ]);
    expect(SELECTION_STRATEGY_OPTIONS.every(o => o.label !== '' && o.description !== '')).toBe(
      true,
    );
  });
});

describe('MODEL_PAGE_SECTIONS', () => {
  it('分区顺序：用途分配 → 模型注册表 → 语义检索 → 提供商接入', () => {
    expect(MODEL_PAGE_SECTIONS.map(s => s.key)).toEqual([
      'model.llm_profiles',
      'model.llm_models',
      'model.embedding',
      'model.llm_providers',
    ]);
    expect(MODEL_PAGE_SECTIONS.map(s => s.title)).toEqual([
      '用途分配',
      '模型注册表',
      '语义检索',
      '提供商接入',
    ]);
  });
});

describe('diffModelList', () => {
  it('无变化：同名同序全部 unchanged，changed 为假', () => {
    const diff = diffModelList(['a', 'b', 'c'], ['a', 'b', 'c']);
    expect(diff.changed).toBe(false);
    expect(diff.entries.map(e => e.kind)).toEqual(['unchanged', 'unchanged', 'unchanged']);
  });

  it('换首位：原首位 moved，后续全体位置移动', () => {
    const diff = diffModelList(['a', 'b', 'c'], ['b', 'a', 'c']);
    expect(diff.changed).toBe(true);
    expect(diff.entries).toEqual([
      { name: 'b', kind: 'moved', index: 0, originalIndex: 1 },
      { name: 'a', kind: 'moved', index: 1, originalIndex: 0 },
      { name: 'c', kind: 'unchanged', index: 2, originalIndex: 2 },
    ]);
  });

  it('换中间位：仅受影响条目 moved', () => {
    const diff = diffModelList(['a', 'b', 'c'], ['a', 'c', 'b']);
    expect(diff.changed).toBe(true);
    expect(diff.entries).toEqual([
      { name: 'a', kind: 'unchanged', index: 0, originalIndex: 0 },
      { name: 'c', kind: 'moved', index: 1, originalIndex: 2 },
      { name: 'b', kind: 'moved', index: 2, originalIndex: 1 },
    ]);
  });

  it('新增：原序不动，新条目 added（新增即有变更）', () => {
    const diff = diffModelList(['a', 'b'], ['a', 'b', 'x']);
    expect(diff.changed).toBe(true);
    expect(diff.entries).toEqual([
      { name: 'a', kind: 'unchanged', index: 0, originalIndex: 0 },
      { name: 'b', kind: 'unchanged', index: 1, originalIndex: 1 },
      { name: 'x', kind: 'added', index: 2, originalIndex: -1 },
    ]);
  });

  it('移除：被移除者 removed 附末尾，其后的条目因位次前移按 moved 解读', () => {
    const diff = diffModelList(['a', 'b', 'c'], ['a', 'c']);
    expect(diff.changed).toBe(true);
    expect(diff.entries).toEqual([
      { name: 'a', kind: 'unchanged', index: 0, originalIndex: 0 },
      { name: 'c', kind: 'moved', index: 1, originalIndex: 2 },
      { name: 'b', kind: 'removed', index: -1, originalIndex: 1 },
    ]);
  });

  it('尾部移除：其余条目位次不变，仅 removed', () => {
    const diff = diffModelList(['a', 'b', 'c'], ['a', 'b']);
    expect(diff.changed).toBe(true);
    expect(diff.entries).toEqual([
      { name: 'a', kind: 'unchanged', index: 0, originalIndex: 0 },
      { name: 'b', kind: 'unchanged', index: 1, originalIndex: 1 },
      { name: 'c', kind: 'removed', index: -1, originalIndex: 2 },
    ]);
  });

  it('纯调序：名字集合相同但 changed 为真', () => {
    const diff = diffModelList(['a', 'b'], ['b', 'a']);
    expect(diff.changed).toBe(true);
  });

  it('位数不同的同尾扩展：追加空位照常按 added 解读', () => {
    const diff = diffModelList(['a'], ['a', '']);
    expect(diff.changed).toBe(true);
    expect(diff.entries[1]).toEqual({ name: '', kind: 'added', index: 1, originalIndex: -1 });
  });

  it('重名条目按首次出现对齐：待保存中的重复名字落到首次下标、按 moved 解读', () => {
    const diff = diffModelList(['a', 'b'], ['a', 'b', 'a']);
    expect(diff.changed).toBe(true);
    expect(diff.entries[2]).toEqual({ name: 'a', kind: 'moved', index: 2, originalIndex: 0 });
  });

  it('全空列表互为无变化', () => {
    expect(diffModelList([], [])).toEqual({ entries: [], changed: false });
  });

  it('从空到有：全部 added', () => {
    const diff = diffModelList([], ['a']);
    expect(diff.changed).toBe(true);
    expect(diff.entries).toEqual([{ name: 'a', kind: 'added', index: 0, originalIndex: -1 }]);
  });
});
