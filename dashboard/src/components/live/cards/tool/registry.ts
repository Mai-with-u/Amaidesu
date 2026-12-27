/**
 * 工具卡家族第二层注册表：条目 → 专用卡面（全量映射，类型上穷尽 ToolFaceKind）。
 *
 * 外层时间线注册表（../registry.ts）只看到一张 ToolCard；tool 家族内部的专用卡面
 * 分派收在本表：每个卡面注册一条「match 判定 + 卡面组件」，resolveToolFaceKind
 * 按注册顺序做谓词匹配，全不中时由 ToolCard 显式落到 TOOL_FACE_FALLBACK 的通用
 * 卡面。新增一个专用卡面 = 在 utils/liveTools.ts 补纯函数解析 + 写卡面组件 +
 * 在此注册一行，ToolCard 与外层注册表都不用动；ToolFaceKind 加了种类而注册表
 * 没接，会被 Record 的键穷举检查拦下。
 *
 * match 的口径三选一全中才进专用卡面：actor 是该工具名、非失败卡（失败卡统一走
 * 通用错误路径）、入参/回执可解析出卡面需要的字段（旧事件缺字段时退回通用形态，
 * 不渲染成空卡）。判定用的纯函数都在 utils/liveTools.ts，这里只做组合。
 */
import type { Component } from 'vue';
import type { ShowEntry } from '@/utils/liveFeed';
import {
  frameworkDelegateSummary,
  isFrameworkCommentaryCard,
  isFrameworkDelegateCard,
  isMinecraftExecuteEntry,
  isMinecraftNotebookCard,
  isMinecraftRulesCard,
  isMinecraftTodoCard,
  maicraftExecuteSummary,
} from '@/utils/liveTools';
import ToolCommentaryFace from './ToolCommentaryFace.vue';
import ToolDelegateFace from './ToolDelegateFace.vue';
import ToolExecuteFace from './ToolExecuteFace.vue';
import ToolGenericFace from './ToolGenericFace.vue';
import ToolNotebookFace from './ToolNotebookFace.vue';
import ToolRulesFace from './ToolRulesFace.vue';
import ToolTodoFace from './ToolTodoFace.vue';

/** 工具卡专用卡面的种类（与外层注册表一样，种类全集在此联合类型里穷举） */
export type ToolFaceKind =
  | 'minecraft_execute'
  | 'framework_delegate'
  | 'framework_commentary'
  | 'minecraft_notebook'
  | 'minecraft_todo'
  | 'minecraft_rules';

/** 一条卡面注册：match 判定该条目走本卡面，component 是卡面组件 */
export interface ToolFaceEntry {
  match: (entry: ShowEntry) => boolean;
  component: Component;
}

// maicraft_execute 的卡面判定：工具名两种拼写都算（maicraft/minecraft），
// 摘要解析不出 ability/purpose/要点/任一步骤的老事件退回通用形态
function isMinecraftExecuteFace(entry: ShowEntry): boolean {
  if (!isMinecraftExecuteEntry(entry) || entry.failed) return false;
  const summary = maicraftExecuteSummary(entry.detail?.args, entry.detail?.result);
  return Boolean(
    summary.ability || summary.purpose || summary.keyPoints || summary.steps.length > 0,
  );
}

// framework_delegate 的卡面判定：受理态缺失（accepted=false 且未排队）或指令为空
// 的旧事件退回通用形态
function isFrameworkDelegateFace(entry: ShowEntry): boolean {
  if (!isFrameworkDelegateCard(entry)) return false;
  const summary = frameworkDelegateSummary(entry.detail?.args, entry.detail?.result);
  return Boolean(summary.instruction && (summary.accepted || summary.queued));
}

/** kind → 卡面注册（Record 全量：漏注册一种 kind 会被类型检查拦下）。
 *  顺序即匹配优先级（现有判定按工具名互斥，先后只影响可读性） */
export const TOOL_FACE_REGISTRY: Record<ToolFaceKind, ToolFaceEntry> = {
  // 游戏 Agent 下达 Minecraft 目标的调用：能力/意图/分步计划与结果总结
  minecraft_execute: { match: isMinecraftExecuteFace, component: ToolExecuteFace },
  // 主播 Agent 派活给游戏 Agent：指令原文 + 执行方复述 + 受理/排队徽标
  framework_delegate: { match: isFrameworkDelegateFace, component: ToolDelegateFace },
  // 游戏 Agent 主控期向主播提交解说素材：摘要全文 + 按受理回执的徽标
  framework_commentary: { match: isFrameworkCommentaryCard, component: ToolCommentaryFace },
  // 工作文档三工具：头行变更摘要 + 正文 diff/操作详情（缺 prev 快照的历史事件退通用）
  minecraft_notebook: { match: isMinecraftNotebookCard, component: ToolNotebookFace },
  minecraft_todo: { match: isMinecraftTodoCard, component: ToolTodoFace },
  minecraft_rules: { match: isMinecraftRulesCard, component: ToolRulesFace },
};

/** 通用卡面（显式回退项）：状态/来源徽标、参数药丸与载荷折叠的默认形态，
 *  也是失败卡的错误路径——所有 match 全不中（含失败卡、旧事件）落到这里 */
export const TOOL_FACE_FALLBACK: ToolFaceEntry = { match: () => true, component: ToolGenericFace };

/** 条目 → 专用卡面种类；全不中返回 null（调用方落通用回退项） */
export function resolveToolFaceKind(entry: ShowEntry): ToolFaceKind | null {
  for (const [kind, face] of Object.entries(TOOL_FACE_REGISTRY)) {
    if (face.match(entry)) return kind as ToolFaceKind;
  }
  return null;
}
