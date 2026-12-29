/**
 * 模型域专用配置页的纯逻辑工具
 *
 * model.toml 的数据在后端是扁平结构：providers / models 是两个对象数组，
 * profiles 是固定键的用途字典；"provider → 该提供商下的模型"与
 * "模型 → 引用它的 profile"都是派生关系，页面上按关系分节呈现。
 * 本模块集中承载分组计算、引用方计算、改名级联与合成 key 解析，
 * 保持与 Vue 组件解耦以便单测。
 */

import type { ConfigFieldSchema } from '@/types/settings';

// model.toml 在前端 schema 中的三大字段/容器 key（scope 前缀 = 文件 scope "model"）
export const MODEL_GROUP_KEY = 'model';
export const PROVIDERS_KEY = 'model.llm_providers';
export const MODELS_KEY = 'model.llm_models';
export const PROFILES_CONTAINER_KEY = 'model.llm_profiles';
export const EMBEDDING_KEY = 'model.embedding';

/** 数组元素对象（provider / model 条目），字段名动态，宽松索引签名 */
export type ConfigItem = Record<string, unknown>;

/**
 * 解析合成 key「<arrayKey>.<index>.<relKey>」。
 * 专用页里数组元素内的叶字段不能直接用点分 key 寻址 store（数组按整值写回），
 * 因此给 FieldRenderer 的字段描述符克隆出一个合成 key 用于展示与定位，
 * 实际写入由组件解析回「数组第 index 项的 relKey 字段」后整值提交。
 */
export function parseArrayItemKey(
  key: string,
  arrayKey: string,
): { index: number; relKey: string } | null {
  const prefix = arrayKey + '.';
  if (!key.startsWith(prefix)) return null;
  const rest = key.slice(prefix.length);
  const dot = rest.indexOf('.');
  if (dot < 0) return null;
  const index = Number(rest.slice(0, dot));
  if (!Number.isInteger(index) || index < 0) return null;
  return { index, relKey: rest.slice(dot + 1) };
}

/** 为数组第 index 项的相对子字段克隆出携带合成 key 的字段描述符 */
export function makeItemField(
  sub: ConfigFieldSchema,
  arrayKey: string,
  index: number,
): ConfigFieldSchema {
  return { ...sub, key: `${arrayKey}.${index}.${sub.key}` };
}

/** 数组元素卡与原始值的逐字段差异数（同下标对齐：增删只发生在尾部，下标稳定） */
export function diffCountAgainst(original: ConfigItem | undefined, current: ConfigItem): number {
  if (!original) return 0;
  let count = 0;
  for (const key of Object.keys(current)) {
    if (JSON.stringify(current[key]) !== JSON.stringify(original[key])) count++;
  }
  return count;
}

/** 分组结果：每个 provider 名 → 其下模型（携带在扁平数组中的下标，供整值写回定位） */
export interface ModelGroup {
  byProvider: Map<string, { index: number; model: ConfigItem }[]>;
  unassigned: { index: number; model: ConfigItem }[];
}

/**
 * 按 model.api_provider == provider.name 把扁平模型数组分桶。
 * 数据仍是扁平数组，分桶只是呈现层的派生视图；api_provider 指向不存在
 * provider 的模型落入 unassigned（编辑中途的悬空引用不丢不藏）。
 */
export function groupModelsByProvider(models: ConfigItem[], providers: ConfigItem[]): ModelGroup {
  const providerNames = new Set(providers.map(p => String(p?.name ?? '')));
  const byProvider = new Map<string, { index: number; model: ConfigItem }[]>();
  for (const name of providerNames) byProvider.set(name, []);
  const unassigned: { index: number; model: ConfigItem }[] = [];
  models.forEach((model, index) => {
    const provider = String(model?.api_provider ?? '');
    const bucket = byProvider.get(provider);
    if (bucket) bucket.push({ index, model });
    else unassigned.push({ index, model });
  });
  return { byProvider, unassigned };
}

/** 改 provider 名时受影响的模型：api_provider 指向旧名的模型名列表（按当前值计算） */
export function providerNameReferences(models: ConfigItem[], oldProviderName: string): string[] {
  return models
    .filter(m => String(m?.api_provider ?? '') === oldProviderName)
    .map(m => String(m?.name ?? ''));
}

/** 改 model 名时受影响的 profile：model_list 含旧名的 profile key 列表 */
export function modelNameReferences(
  profileEntries: { key: string; modelList: string[] }[],
  oldModelName: string,
): string[] {
  return profileEntries.filter(e => e.modelList.includes(oldModelName)).map(e => e.key);
}

/** provider 改名的级联：api_provider 指向旧名的模型改为新名（其余原样返回，不共享引用） */
export function applyProviderRenameToModels(
  models: ConfigItem[],
  oldName: string,
  newName: string,
): ConfigItem[] {
  return models.map(m =>
    String(m?.api_provider ?? '') === oldName ? { ...m, api_provider: newName } : m,
  );
}

/**
 * model 改名的级联：model_list 含旧名的 profile 换成新名。
 * 只返回发生变化的 profile 条目（每个 profile.model_list 是独立的数组 key，
 * 由组件按各自 key 走同一条逐 key 更新路径提交）。
 */
export function applyModelRenameToProfileLists(
  profileEntries: { key: string; modelList: string[] }[],
  oldName: string,
  newName: string,
): { key: string; modelList: string[] }[] {
  const changed: { key: string; modelList: string[] }[] = [];
  for (const entry of profileEntries) {
    if (!entry.modelList.includes(oldName)) continue;
    changed.push({
      key: entry.key,
      modelList: entry.modelList.map(n => (n === oldName ? newName : n)),
    });
  }
  return changed;
}

/** 从数组元素的子字段树构造新条目默认值（默认值深拷贝，避免多个新条目共享引用） */
export function buildDefaultItem(fields: ConfigFieldSchema[]): ConfigItem {
  const item: ConfigItem = {};
  for (const f of fields) {
    item[f.key] = f.default === undefined ? undefined : JSON.parse(JSON.stringify(f.default));
  }
  return item;
}

/** 在既有名字集合上生成不重名的名字：base 未占用直接用，否则追加 -2、-3… */
export function uniqueName(existing: string[], base: string): string {
  if (!existing.includes(base)) return base;
  for (let n = 2; ; n++) {
    const candidate = `${base}-${n}`;
    if (!existing.includes(candidate)) return candidate;
  }
}

/**
 * 用途名：从配置键取出 profile 原名（`model.llm_profiles.planner` → `planner`）。
 *
 * 不做中文映射：用途名在全站保持原名，与 model.toml 的 `[llm_profiles.<name>]`
 * 段名逐字一致，改配置时不用在两套名字之间翻译。
 */
export function profileName(profileKey: string): string {
  return profileKey.slice(PROFILES_CONTAINER_KEY.length + 1);
}

/**
 * 模型的反向引用 chips：被哪些 profile 引用及角色。
 * 主模型（model_list[0]）直接显示用途名，备选追加「·备选」后缀，
 * 供模型注册表"被用途引用"列与删除确认文案复用。
 */
export function modelUsageChips(
  profileEntries: { key: string; modelList: string[] }[],
  modelName: string,
): string[] {
  const chips: string[] = [];
  for (const entry of profileEntries) {
    if (!entry.modelList.includes(modelName)) continue;
    const label = profileName(entry.key);
    chips.push(entry.modelList[0] === modelName ? label : `${label}·备选`);
  }
  return chips;
}

/**
 * 悬空引用检测：model_list 中不在已注册模型名集合内的名字。
 * 用途卡上仅在有悬空引用时出警示条，正常引用零提示。
 */
export function danglingModelRefs(modelList: string[], registeredNames: string[]): string[] {
  const registered = new Set(registeredNames);
  return [...new Set(modelList.filter(n => n !== '' && !registered.has(n)))];
}

/** provider 密钥状态：api_key 有非空值即视为已设置（占位符 sk-dummy 也按已设置呈现） */
export function apiKeySet(value: unknown): boolean {
  return String(value ?? '').trim() !== '';
}

/** 语义检索的一条状态：ready 为假时语义检索不开，只走关键词与规则 */
export interface EmbeddingStatus {
  ready: boolean;
  text: string;
}

/**
 * 页面上的 [embedding] 配置填齐了没有（与后端装配同一口径）。
 *
 * 只用来判断"改完要不要重启"：开没开以后端实际状态为准（见 embeddingTag），不看这里。
 */
export function embeddingStatus(
  embedding: { enabled: unknown; provider: unknown; model: unknown },
  providers: ConfigItem[],
): EmbeddingStatus {
  const provider = String(embedding.provider ?? '').trim();
  const model = String(embedding.model ?? '').trim();
  if (embedding.enabled === false) {
    return { ready: false, text: '语义检索没开：总开关关着，只走关键词与规则' };
  }
  if (!model) return { ready: false, text: '语义检索没开：没填嵌入模型，只走关键词与规则' };
  const entry = providers.find(item => String(item.name ?? '') === provider);
  if (!entry) {
    return { ready: false, text: `嵌入未配置：提供商接入里没有「${provider}」，只走关键词与规则` };
  }
  if (!apiKeySet(entry.api_key)) {
    return { ready: false, text: `嵌入未配置：「${provider}」没填密钥，只走关键词与规则` };
  }
  return { ready: true, text: `配置已填齐：「${provider}」的 ${model}` };
}

/**
 * 语义检索区的状态标签：以后端实际状态为准（嵌入客户端建没建起来、是不是在退避），不看密钥字段。
 *
 * 后端没开、页面上的配置却已填齐时补一句"重启后生效"：嵌入服务只在启动时读一次配置。
 * 读不到后端状态（runtime 为 null）时如实说读不到，不拿配置猜。
 */
export function embeddingTag(
  runtime: EmbeddingStatus | null,
  configured: EmbeddingStatus,
): EmbeddingStatus {
  if (runtime === null) return { ready: false, text: '读不到语义检索的运行状态' };
  if (runtime.ready || !configured.ready) return runtime;
  return { ready: false, text: `${runtime.text}；配置已填齐，重启后生效` };
}

// ── 实体键构造与解析（单一来源） ─────────────────────────
//
// 三类配置实体的定位键格式（页面目录、详情深链、搜索跳转共用）：
// - 模型 / 提供商是数组条目，schema 里没有对应实体键，按名字合成「<数组键>@<名>」；
// - 用途是固定键字典，「model.llm_profiles.<用途名>」，TOML 段名不含点，
//   因此用途名后第一个点即实体与字段路径的分界；可带字段后缀（如 .model_list）。

export type ModelEntityKind = 'model' | 'provider' | 'profile';

/** 解析后的模型域实体键：实体种类、名字、实体内部字段的点分路径（实体本身为空串） */
export interface ModelEntityKey {
  kind: ModelEntityKind;
  name: string;
  fieldPath: string;
}

/** 构造实体键（parseModelEntityKey 的逆运算）；fieldPath 省略即实体本身 */
export function buildModelEntityKey(kind: ModelEntityKind, name: string, fieldPath = ''): string {
  const suffix = fieldPath ? `.${fieldPath}` : '';
  if (kind === 'profile') return `${PROFILES_CONTAINER_KEY}.${name}${suffix}`;
  const arrayKey = kind === 'model' ? MODELS_KEY : PROVIDERS_KEY;
  return `${arrayKey}@${name}${suffix}`;
}

/**
 * 解析实体键（buildModelEntityKey 的逆运算）；不是三类实体键之一的返回 null。
 * 模型/提供商的名字可能含点（如 gemini-2.5-pro），@ 后整段视为名字、不支持字段后缀；
 * 字段后缀形态只对用途键有意义。
 */
export function parseModelEntityKey(key: string): ModelEntityKey | null {
  for (const kind of ['model', 'provider'] as const) {
    const arrayKey = kind === 'model' ? MODELS_KEY : PROVIDERS_KEY;
    const prefix = `${arrayKey}@`;
    if (key.startsWith(prefix)) {
      const name = key.slice(prefix.length);
      if (name) return { kind, name, fieldPath: '' };
    }
  }
  const profilePrefix = `${PROFILES_CONTAINER_KEY}.`;
  if (key.startsWith(profilePrefix)) {
    const rest = key.slice(profilePrefix.length);
    const dot = rest.indexOf('.');
    if (dot > 0) {
      return { kind: 'profile', name: rest.slice(0, dot), fieldPath: rest.slice(dot + 1) };
    }
    if (rest) return { kind: 'profile', name: rest, fieldPath: '' };
  }
  return null;
}

// ── 模型页分区清单（单一来源） ───────────────────────────
//
// 页面正文与目录共用的分区顺序与标题；页面顺序 = 目录顺序。
// 现阶段目录（modelTocEntries）已按此排列，页面正文渲染仍是旧序，
// 待 ModelConfigPage 整页重写时收编为正文渲染顺序。

/** 模型设置页的一个分区：键前缀（schema 顶层字段键）+ 显示标题 */
export interface ModelPageSection {
  key: string;
  title: string;
}

export const MODEL_PAGE_SECTIONS: readonly ModelPageSection[] = [
  { key: PROFILES_CONTAINER_KEY, title: '用途分配' },
  { key: MODELS_KEY, title: '模型注册表' },
  { key: EMBEDDING_KEY, title: '语义检索' },
  { key: PROVIDERS_KEY, title: '提供商接入' },
];

// ── model_list 整列表变更的按条目解读 ────────────────────
//
// getPendingChangeCount 只数下级键的逐键差异，model_list 作为整值数组
// 键数不到，用途行"已修改"标需要在这里按条目解读差异。

/** 单个条目的变化类型：新增 / 移除 / 位置移动（名字未变但位次变了）/ 未变 */
export type ModelListEntryKind = 'added' | 'removed' | 'moved' | 'unchanged';

/** model_list 中一个条目的差异解读 */
export interface ModelListEntryDiff {
  name: string;
  kind: ModelListEntryKind;
  /** 在待保存数组中的下标；移除条目没有待保存位置，为 -1 */
  index: number;
  /** 在原数组中的下标；新增条目为 -1 */
  originalIndex: number;
}

/** model_list 的整表差异：逐条目解读 + 该用途有无变更的判定 */
export interface ModelListDiff {
  entries: ModelListEntryDiff[];
  /** 该用途的 model_list 有无变化（新增、移除或位次变化任一即视为有） */
  changed: boolean;
}

/**
 * 按条目解读用途 model_list 的整列表变更（纯函数，无副作用）。
 * 条目按名字对齐（同名即同一条目）；重名条目按首次出现对齐，
 * 待保存数组中的条目按位次输出，移除条目附在末尾按原位次排序。
 */
export function diffModelList(
  original: readonly string[],
  pending: readonly string[],
): ModelListDiff {
  const originalIndexOf = new Map<string, number>();
  original.forEach((name, i) => {
    if (!originalIndexOf.has(name)) originalIndexOf.set(name, i);
  });
  const pendingNames = new Set(pending);

  const entries: ModelListEntryDiff[] = pending.map((name, index) => {
    const oi = originalIndexOf.get(name);
    if (oi === undefined) return { name, kind: 'added', index, originalIndex: -1 };
    return { name, kind: oi === index ? 'unchanged' : 'moved', index, originalIndex: oi };
  });
  const removed: ModelListEntryDiff[] = [];
  for (const [name, oi] of originalIndexOf) {
    if (!pendingNames.has(name))
      removed.push({ name, kind: 'removed', index: -1, originalIndex: oi });
  }
  removed.sort((a, b) => a.originalIndex - b.originalIndex);
  entries.push(...removed);

  return { entries, changed: entries.some(e => e.kind !== 'unchanged') };
}

// ── 用途名单操作（详情编辑器的全部写路径都经这些纯函数） ──

/**
 * 名单内按位移动：index 处的模型向 offset（-1 上移 / 1 下移）移动一位。
 * 目标位越界（首位上移、末位下移、下标非法）时名单原样返回（内容不变的副本）。
 */
export function moveModelListItem(
  list: readonly string[],
  index: number,
  offset: 1 | -1,
): string[] {
  const target = index + offset;
  if (index < 0 || index >= list.length || target < 0 || target >= list.length) return [...list];
  const next = [...list];
  const [item] = next.splice(index, 1);
  next.splice(target, 0, item!);
  return next;
}

/** 名单内按位删除：index 越界时名单原样返回（内容不变的副本） */
export function removeModelListItem(list: readonly string[], index: number): string[] {
  if (index < 0 || index >= list.length) return [...list];
  return list.filter((_, i) => i !== index);
}

/** 名单末尾追加（是否重复的判定与提示由调用方负责） */
export function appendToModelList(list: readonly string[], name: string): string[] {
  return [...list, name];
}

/**
 * 模型在待保存名单中的引用计数：first = 排第 1 位的用途数，backup = 其余位置的用途数。
 * 模型注册表"被用途引用"列的「N 首选 / M 备用」文案据 此计算。
 */
export function modelUsageCounts(
  profileEntries: { modelList: readonly string[] }[],
  modelName: string,
): { first: number; backup: number } {
  let first = 0;
  let backup = 0;
  for (const entry of profileEntries) {
    for (let i = 0; i < entry.modelList.length; i++) {
      if (entry.modelList[i] !== modelName) continue;
      if (i === 0) first++;
      else backup++;
    }
  }
  return { first, backup };
}

/**
 * 模型停用态：enabled === false 才算停用；字段缺失（旧配置/旧后端响应）视为启用。
 */
export function isModelDisabled(model: ConfigItem | undefined): boolean {
  return model?.enabled === false;
}

/**
 * 保存前的停用校验：返回"名单里的模型全部处于停用状态"的用途提示文案（无问题为空数组）。
 * 名单为空的用途不在此拦（页面空名单提示与后端装配校验各自覆盖）；名单里指向已删
 * 模型的悬空引用也不算停用——那是引用校验的事，不与停用混判。
 */
export function disabledModelSaveBlockers(
  models: ConfigItem[],
  profileEntries: { name: string; modelList: readonly string[] }[],
): string[] {
  const byName = new Map(models.map(m => [String(m?.name ?? ''), m]));
  const blockers: string[] = [];
  for (const entry of profileEntries) {
    if (entry.modelList.length === 0) continue;
    const allDisabled = entry.modelList.every(name => {
      const model = byName.get(name);
      return model !== undefined && isModelDisabled(model);
    });
    if (allDisabled) {
      blockers.push(`用途 ${entry.name} 将无可用模型（其名单模型全部处于停用状态）`);
    }
  }
  return blockers;
}

/**
 * 放弃等待时长的人话显示（配置值本身仍是毫秒）：
 * 0 = 一直等，整分钟 = N 分钟，整秒 = N 秒，其余照实显示毫秒。
 */
export function formatWaitMs(value: unknown): string {
  const n = Number(value ?? 0);
  if (!Number.isFinite(n) || n <= 0) return '一直等';
  if (n % 60000 === 0) return `${n / 60000} 分钟`;
  if (n % 1000 === 0) return `${n / 1000} 秒`;
  return `${n} 毫秒`;
}

/**
 * 提供商色点颜色：按提供商名散列出 5 个 Element Plus 出厂色之一（同名的点恒同色）。
 * 纯展示用途——同一提供商在名单 chips、详情名单行里取到同一颜色，便于视觉归组。
 */
const PROVIDER_DOT_COLORS: readonly string[] = [
  'var(--el-color-primary)',
  'var(--el-color-success)',
  'var(--el-color-warning)',
  'var(--el-color-danger)',
  'var(--el-color-info)',
];

export function providerDotColor(providerName: string): string {
  let hash = 0;
  for (let i = 0; i < providerName.length; i++) {
    hash = (hash * 31 + providerName.charCodeAt(i)) >>> 0;
  }
  return PROVIDER_DOT_COLORS[hash % PROVIDER_DOT_COLORS.length]!;
}

/** 用途的选择策略：三选一单选的选项与解释句（解释句直接陈述运行时行为） */
export interface SelectionStrategyOption {
  value: string;
  label: string;
  description: string;
}

export const SELECTION_STRATEGY_OPTIONS: readonly SelectionStrategyOption[] = [
  {
    value: 'sequential',
    label: '按顺序',
    description: '先用名单第 1 个模型；调用失败时按顺序换下一个',
  },
  { value: 'balance', label: '负载均衡', description: '每次选择累计调用次数最少的模型' },
  { value: 'random', label: '随机', description: '每次从名单中随机选一个模型；可设随机种子' },
];

/** 单价显示：数值一律带 ¥ 前缀（0 也要显示，表示本地/免费），缺值显示 — */
export function formatPrice(value: unknown): string {
  if (value === undefined || value === null || value === '') return '—';
  const n = Number(value);
  if (Number.isNaN(n)) return String(value);
  return `¥${n}`;
}
