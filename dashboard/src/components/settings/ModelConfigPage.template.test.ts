// 模型专用页信息架构守护测试
//
// 本文件以源码结构断言守护模板不变量；改名的实际交互（击键留字、失焦写回）
// 由 ModelConfigPage.rename.test.ts 的挂载用例守护。
// v2 信息架构：用途总览行纯展示（唯一编辑面在用途详情）、删除"主模型"双控件、
// 挑法三选一单选、名单操作纯函数接线、注册表引用列标位置、提供商接入默认折叠。

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';
import {
  EMBEDDING_KEY,
  MODELS_KEY,
  MODEL_PAGE_SECTIONS,
  PROVIDERS_KEY,
  PROFILES_CONTAINER_KEY,
  SELECTION_STRATEGY_OPTIONS,
} from '@/utils/modelConfig';

const pageSource = readFileSync(
  fileURLToPath(new URL('./ModelConfigPage.vue', import.meta.url)),
  'utf-8',
);

/** 截取两个互不重叠的标记之间的源码片段（分区级断言用） */
function sectionBetween(startMarker: string, endMarker: string): string {
  const start = pageSource.indexOf(startMarker);
  const end = pageSource.indexOf(endMarker);
  expect(start).toBeGreaterThan(-1);
  expect(end).toBeGreaterThan(start);
  return pageSource.slice(start, end);
}

describe('ModelConfigPage 分区结构', () => {
  it('分区顺序对齐 MODEL_PAGE_SECTIONS：用途分配 → 模型注册表 → 语义检索 → 提供商接入', () => {
    const anchors: Record<string, string> = {
      [PROFILES_CONTAINER_KEY]: 'class="zone" :data-config-key="PROFILES_CONTAINER_KEY"',
      [MODELS_KEY]: 'class="zone" :data-config-key="MODELS_KEY"',
      [EMBEDDING_KEY]: 'class="zone" :data-config-key="EMBEDDING_KEY"',
      [PROVIDERS_KEY]: 'class="zone" :data-config-key="PROVIDERS_KEY"',
    };
    // 正文分区的出现位置逐个跟随分区清单常量的顺序（页面顺序 = 目录顺序）
    let cursor = -1;
    for (const section of MODEL_PAGE_SECTIONS) {
      const at = pageSource.indexOf(anchors[section.key]!);
      expect(at).toBeGreaterThan(cursor);
      cursor = at;
    }
  });

  it('用途总览行纯展示：用途分配分区内无任何输入控件，整行点击进详情', () => {
    const section = sectionBetween(
      ':data-config-key="PROFILES_CONTAINER_KEY"',
      ':data-config-key="MODELS_KEY"',
    );
    expect(section).not.toContain('<el-select');
    expect(section).not.toContain('<el-switch');
    expect(section).not.toContain('<CommitOnBlurInput');
    expect(section).not.toContain('<input');
    expect(section).toMatch(
      /@click="emit\('navigate', buildModelEntityKey\('profile', profile\.name\)\)"/,
    );
  });

  it('总览行摘要列：模型名单 chips + 思考强度空串灰显"不控制" + 温度 + 放弃等待人话 + 行尾箭头', () => {
    expect(pageSource).toContain('formatWaitMs(profile.giveUpMs)');
    expect(pageSource).toContain("=== '' ? '不控制' : profile.reasoningEffort");
    expect(pageSource).toContain('formatNumber(profile.temperature)');
    expect(pageSource).toContain('class="use-arrow"');
    // chips 带 provider 色点
    expect(pageSource).toMatch(
      /:style="\{ background: providerDotColor\(modelProvider\(name\)\) \}"/,
    );
  });

  it('首选徽标只表示名单位置：第 1 位且待保存挑法为 sequential 时才出现', () => {
    expect(pageSource).toContain("i === 0 && profile.strategyName === 'sequential'");
    expect(pageSource).toContain("i === 0 && detailProfileEntry.strategyName === 'sequential'");
  });

  it('行级"已修改"标走 diffModelList(原值, 待保存值).changed，不再数整列表键的角标', () => {
    expect(pageSource).toContain(
      'diffModelList(profile.originalModelList, profile.modelList).changed',
    );
    expect(pageSource).not.toContain('getChangeCount(`${profile.key}.model_list`)');
  });
});

describe('ModelConfigPage 用途详情（唯一编辑面）', () => {
  it('头部：用途名 + description；悬空引用警示条仍条件渲染', () => {
    expect(pageSource).toContain('class="detail-name mono"');
    expect(pageSource).toContain('v-if="detailProfileEntry.description"');
    expect(pageSource).toContain(
      '<div v-if="danglingRefs(detailProfileEntry).length > 0" class="warn">',
    );
  });

  it('选择策略区块：标题「选择策略」+ 三选一单选写 selection_strategy.name，各带一句运行时解释', () => {
    expect(pageSource).toContain('<div class="block-title">选择策略</div>');
    expect(pageSource).toContain('SELECTION_STRATEGY_OPTIONS');
    expect(pageSource).toContain('setStrategyName(detailProfileEntry, $event as string)');
    // 三选一与解释句来自单一来源 SELECTION_STRATEGY_OPTIONS（句子本身在 modelConfig.ts 单测里也有守护）
    expect(SELECTION_STRATEGY_OPTIONS.map(o => o.label)).toEqual(['按顺序', '负载均衡', '随机']);
    expect(SELECTION_STRATEGY_OPTIONS.map(o => o.value)).toEqual([
      'sequential',
      'balance',
      'random',
    ]);
    expect(SELECTION_STRATEGY_OPTIONS.map(o => o.description)).toEqual([
      '先用名单第 1 个模型；调用失败时按顺序换下一个',
      '每次选择累计调用次数最少的模型',
      '每次从名单中随机选一个模型；可设随机种子',
    ]);
  });

  it('随机种子字段只在挑法为随机时显示，仍经 FieldRenderer 走同一条 store 写路径', () => {
    expect(pageSource).toMatch(
      /v-if="detailProfileEntry\.strategyName === 'random' && strategySeedField"[\s\S]*?<FieldRenderer/,
    );
    expect(pageSource).toContain('updateValue(strategySeedField, $event)');
  });

  it('名单编辑器：↑↓× 按位操作走纯函数并整列表写回，首行↑禁用、末行↓禁用', () => {
    expect(pageSource).toContain('moveListItem(detailProfileEntry, i, -1)');
    expect(pageSource).toContain('moveListItem(detailProfileEntry, i, 1)');
    expect(pageSource).toContain('removeListItem(detailProfileEntry, i)');
    expect(pageSource).toMatch(/updateModelList\(profile, moveModelListItem\(/);
    expect(pageSource).toMatch(/updateModelList\(profile, removeModelListItem\(/);
    expect(pageSource).toMatch(/updateModelList\(profile, appendToModelList\(/);
    expect(pageSource).toContain(':disabled="i === 0"');
    expect(pageSource).toContain(':disabled="i === detailProfileEntry.modelList.length - 1"');
    // 名单行点击模型名深链到模型详情
    expect(pageSource).toContain("emit('navigate', buildModelEntityKey('model', name))");
  });

  it('名单行给停用模型出「停用」灰徽标（与注册表行同款 isModelDisabled 口径）', () => {
    const detail = sectionBetween(
      "detailTarget.kind === 'profile' && detailProfileEntry",
      "detailTarget.kind === 'model'",
    );
    expect(detail).toContain('modelByName(name)?.visual === true'); // 确认截到名单行渲染区
    expect(detail).toContain(
      '<span v-if="isModelDisabled(modelByName(name))" class="tag grey">停用</span>',
    );
  });

  it('名单为空给空态文案，添加下拉只列未进名单的模型', () => {
    expect(pageSource).toContain('名单为空');
    expect(pageSource).toContain('modelNames.value.filter(n => !profile.modelList.includes(n))');
  });

  it('添加下拉最底一项「去模型注册表新建」', () => {
    expect(pageSource).toContain('label="去模型注册表新建"');
    expect(pageSource).toContain('CREATE_MODEL_OPTION_VALUE');
  });

  it('行为参数区：名单与挑法之外的子字段走 SubFieldGroup（advanced 显隐逻辑保持）', () => {
    expect(pageSource).toContain('<div class="block-title">行为参数</div>');
    expect(pageSource).toMatch(
      /v-if="detailProfileEntry\.otherChildren\.length > 0"[\s\S]*?<SubFieldGroup[\s\S]*?:fields="detailProfileEntry\.otherChildren"/,
    );
    // 名单字段、selection_strategy 容器节点（键无尾点，否则行为参数区会重复渲染
    // 一遍选择策略、与顶部三选一形成双编辑面）与点分子字段都从行为参数区排除
    expect(pageSource).toContain('c.key !== `${profile.key}.selection_strategy`');
    expect(pageSource).toMatch(/!strategyChildren\.includes\(c\)/);
    // 原始选择策略字段（schema 标签"策略名"）不再出现在页面的任何渲染路径里
    expect(pageSource).not.toContain('策略名');
  });

  it('删除的"主模型"双控件不残留：无 setMainModel、无主模型下拉、无备选链 chips', () => {
    expect(pageSource).not.toContain('setMainModel');
    expect(pageSource).not.toContain('主模型');
    expect(pageSource).not.toContain('addFallback');
    expect(pageSource).not.toContain('removeFallback');
  });
});

describe('ModelConfigPage 模型注册表', () => {
  it('引用列文案「N 首选 / M 备用」（语义 = 待保存名单第 1 位 / 其余位）', () => {
    expect(pageSource).toContain('modelUsageCounts(profileListEntries.value, name)');
    expect(pageSource).toContain('`${first} 首选 / ${backup} 备用`');
    // 旧的"主用/备选"口径不残留
    expect(pageSource).not.toContain('主用');
    expect(pageSource).not.toContain('·备选</');
  });

  it('硬编码「缓存 5 折」标签删除，缓存价改走「缓存输入 ¥/M」列（仅分段计费显示）', () => {
    expect(pageSource).not.toContain('缓存 5 折');
    expect(pageSource).toContain('<th>缓存输入 ¥/M</th>');
    expect(pageSource).toContain("models[idx]?.cache === 'hit_discount'");
    expect(pageSource).toContain('formatPrice(models[idx]?.cache_price_in)');
  });

  it('能力列给停用模型出「停用」徽标（isModelDisabled 口径；无能力且未停用才显示占位 —）', () => {
    expect(pageSource).toContain(
      '<span v-if="isModelDisabled(models[idx])" class="tag grey">停用</span>',
    );
    expect(pageSource).toContain(
      'modelAbilityTags(models[idx]).length === 0 && !isModelDisabled(models[idx])',
    );
  });

  it('首列「模型」：显示模型名，标识非空且不同于名字时加副行展示模型标识', () => {
    expect(pageSource).toContain('<th>模型</th>');
    expect(pageSource).not.toContain('<th>模型标识</th>');
    expect(pageSource).toContain('class="id-sub"');
    expect(pageSource).toContain("str(models[idx]?.model_identifier) !== ''");
    expect(pageSource).toContain('str(models[idx]?.model_identifier) !== modelDisplayName(idx)');
  });

  it('连通测试状态按模型名记录，模型删除时清理对应条目', () => {
    expect(pageSource).toContain('const testStates = ref<Record<string, ModelTestState>>({});');
    expect(pageSource).toContain('testModelConnectivity(modelDisplayName(idx))');
    expect(pageSource).toContain('clearTestState(name)');
    // 旧的按下标记录不再出现
    expect(pageSource).not.toContain('testStates.value[idx]');
  });

  it('删除入口在详情不在行内：注册表行只留测试连通，详情头部有「删除模型」且删完回总览', () => {
    const registry = sectionBetween(
      'class="zone" :data-config-key="MODELS_KEY"',
      'class="zone" :data-config-key="EMBEDDING_KEY"',
    );
    expect(registry).not.toContain('removeModel');
    expect(registry).not.toContain(':icon="Delete"');
    expect(pageSource).toContain('@click="removeModel(detailTarget.index)"');
    expect(pageSource).toContain('删除模型');
    // 详情键按名字寻址，删除后 navigate 空键回总览
    expect(pageSource).toContain("emit('navigate', '')");
  });

  it('提供商删除入口同样在详情头部，展开行内无删除钮', () => {
    const providers = sectionBetween(
      'class="zone" :data-config-key="PROVIDERS_KEY"',
      '</template>\n  </div>\n</template>',
    );
    expect(providers).not.toContain('removeProvider');
    expect(providers).not.toContain(':icon="Delete"');
    expect(pageSource).toContain('@click="removeProvider(detailTarget.index)"');
    expect(pageSource).toContain('删除提供商');
  });

  it('模型详情「被用途引用」：chip 标首选/备用位置 + 「＋加入用途」下拉 + 已在名单时警告', () => {
    expect(pageSource).toContain("p.modelList[0] === name ? '首选' : '备用'");
    expect(pageSource).toContain('placeholder="＋加入用途"');
    expect(pageSource).toContain('addModelToProfile($event as string)');
    expect(pageSource).toContain('无需重复添加');
  });
});

describe('ModelConfigPage 提供商接入折叠', () => {
  it('默认折叠成一条汇总：N 个提供商 · M 个已设密钥 · K 个没挂模型 + 展开/收起按钮', () => {
    expect(pageSource).toContain('const providersCollapsed = ref(true);');
    expect(pageSource).toContain('providerKeySetCount');
    expect(pageSource).toContain('providerWithoutModelsCount');
    expect(pageSource).toContain("{{ providersCollapsed ? '展开' : '收起' }}");
    // 展开后沿用原有提供商行（点击跳详情、密钥二态、删除确认不变）
    expect(pageSource).toContain("apiKeySet(entry.item.api_key) ? '● 密钥已设置' : '○ 未设置'");
    expect(pageSource).toMatch(/prov-head"[\s\S]{0,200}@click="\s*emit\('navigate'/);
  });
});

describe('ModelConfigPage 结构性绑定', () => {
  it('函数 props 已退役：字段读写与修改态判定经配置编辑上下文（inject + 提供）', () => {
    expect(pageSource).toContain('CONFIG_EDIT_CONTEXT');
    expect(pageSource).not.toContain('getChangeCount: (key: string) => number;');
  });

  it('实体键统一走 buildModelEntityKey / parseModelEntityKey，源码不再手工拼 @ 键', () => {
    expect(pageSource).toContain('parseModelEntityKey(key)');
    // 语义检索是固定键容器，不在三类实体键解析范围内，detailTarget 单独收进来
    expect(pageSource).toContain("key === EMBEDDING_KEY || key.startsWith(EMBEDDING_KEY + '.')");
    expect(pageSource).toContain("buildModelEntityKey('model', String(item.name))");
    expect(pageSource).toContain("buildModelEntityKey('provider', String(item.name))");
    // 手工模板字符串拼 @ 键的旧写法不残留
    expect(pageSource).not.toMatch(/`(@|\$\{MODELS_KEY\}@|\$\{PROVIDERS_KEY\}@)/);
  });

  it('模型/提供商编辑区 name 与 api_provider 排除在 FieldRenderer 字段列表外，仍写字符串字段', () => {
    expect(pageSource).toContain("f.key !== 'name' && f.key !== 'api_provider'");
    expect(pageSource).toContain("updateModelField(detailTarget.index, 'api_provider', $event)");
  });

  it('叶字段编辑仍经 FieldRenderer（复用同一条控件与校验路径），无第二套保存/脏跟踪', () => {
    expect(pageSource.match(/<FieldRenderer/g)?.length ?? 0).toBeGreaterThanOrEqual(4);
    expect(pageSource).not.toContain('applyFieldChange');
    expect(pageSource).not.toContain('pendingChanges');
  });

  it('连通性测试请求只报提供商名 + 模型标识，密钥不出前端', () => {
    expect(pageSource).toMatch(
      /llmApi\.testModel\(\{ provider: providerName, model: identifier \}\)/,
    );
    expect(pageSource).toContain('class="test-ok mono"');
    expect(pageSource).toContain('class="test-fail"');
  });
});

describe('ModelConfigPage 改名引用守护', () => {
  it('provider/model 改名都先经 confirmAction 确认，再走级联写回', () => {
    expect(pageSource.match(/confirmAction\(/g)?.length ?? 0).toBe(4); // 两个改名 + 两个删除确认
    expect(pageSource).toContain('providerNameReferences(models.value, oldName)');
    expect(pageSource).toContain('modelUsageChips(profileListEntries.value, oldName)');
  });

  it('provider 改名级联写 llm_models 数组整值，model 改名级联按 profile 独立 key 逐条写', () => {
    expect(pageSource).toContain('applyProviderRenameToModels(models.value, oldName, newName)');
    // 每 profile 一次独立 updateValue 调用 → 变更清单逐条可见、可逐条撤销
    expect(pageSource).toMatch(
      /for \(const entry of changed\) \{[\s\S]*?updateValue\(field, entry\.modelList\)/,
    );
  });

  it('语义检索区不变：[embedding] 子字段走 SubFieldGroup，状态标签以后端实际状态为准', () => {
    expect(pageSource).toContain('<section v-if="embeddingField" class="zone"');
    expect(pageSource).toMatch(
      /<SubFieldGroup[\s\S]*?:fields="embeddingField\.children \?\? \[\]"/,
    );
    expect(pageSource).toContain('llmApi.getEmbeddingStatus()');
    expect(pageSource).toContain('embeddingTag(');
    expect(pageSource).toContain("embeddingState.ready ? 'success' : 'warning'");
  });
});
