// 工具条目的专用解析：按工具名分流的卡面取值与条目判定
//
// 直播时间线里有六类工具调用不走通用工具卡，各有专用卡面，这里装它们专属的解析：
//   - maicraft_execute：游戏 Agent 下达 Minecraft 目标的调用。卡面取能力名、意图句、
//     要点、分步计划与结果总结
//   - framework_delegate：委派（主播 Agent 交给游戏 Agent 去做的一件事）。卡面取
//     目标 Agent、指令原文、执行方复述与受理态
//   - framework_commentary：解说素材提交（游戏 Agent 主控期向主播提交的解说摘要）。
//     卡面取摘要原文与受理徽标（已播出/已记录·节流等语义）
//   - minecraft_notebook / minecraft_todo / minecraft_rules：游戏 Agent 的工作文档
//     工具（工作笔记 / 待办 / 钉住规矩槽）。write 类卡面展示覆盖前后的 diff，
//     rules 卡面展示钉住/解除操作；覆盖前内容靠回执里的 prev_* 快照字段，历史
//     事件缺该字段时退回通用卡面
// 另有 maicraft_goal 的 goal_id / operation 读取：maicraft_execute 卡、进度查询卡与
// 任务终态三者按 goal_id 关联。
//
// 与具体工具无关的时间线条目模型（条目类型、事件到条目的映射、种类分类）在
// liveFeed.ts，所有页面共用。本文件对它只有类型依赖（ShowEntry），运行时不依赖。
//
// 两处消费方：工具卡（ToolCard）按条目的 actor（工具名）分流到专用卡面；双轨分组
// （liveLanes.ts）用这些解析把收活卡（游戏 Agent 接下委派后的回执卡）配回对应的
// framework_delegate 卡、把进度查询卡收拢到对应的 maicraft_execute 卡上、把任务终态
// 回填到 maicraft_execute 卡上。

import { bool, isRecord, num, str } from './guards';
import { leadCommentaryBadge } from './liveFeed';
import type { ShowEntry } from './liveFeed';

// maicraft_execute 专用卡面解析（纯函数，ToolCard 按 actor 分流时调用）

/** maicraft_execute 工具的 actor 取值：工具名历史上出现过 maicraft/minecraft 两种拼写 */
const MINECRAFT_EXECUTE_ACTORS: ReadonlySet<string> = new Set([
  'maicraft_execute',
  'minecraft_execute',
]);

/** 该工具条目是否走 maicraft_execute 专用卡面（actor = 工具名，来自 fromToolResult） */
export function isMinecraftExecuteEntry(entry: ShowEntry): boolean {
  return entry.kind === 'tool' && MINECRAFT_EXECUTE_ACTORS.has(entry.actor);
}

/** goal 的 ability 名去掉 maicraft: 前缀（前缀是包名，卡面上只留能力名） */
function stripAbilityPrefix(ability: string): string {
  return ability.replace(/^maicraft:/, '');
}

/** 单步行动（goal.steps 成员） */
export interface MinecraftExecuteStep {
  ability: string;
  purpose: string;
}

/** maicraft_execute 卡面的取值结果：字段缺失时为空串/空数组，渲染层按空值跳过 */
export interface MinecraftExecuteSummary {
  /** 目标能力名（已去 maicraft: 前缀） */
  ability: string;
  /** 人类写的意图句（goal.purpose，卡面主文案） */
  purpose: string;
  /** 从 target/parameters 提取的要点（坐标 / 物品·数量 / 操作名），多段用 · 连接 */
  keyPoints: string;
  /** 入参 dry_run=true 时为真（渲染灰色"预演"徽标） */
  dryRun: boolean;
  /** 异步受理状态：running=执行中 / finished=已完成；缺失或未知为空串 */
  state: string;
  /** 完成时的结果总结（result.data.result.summary），running 时为空 */
  summary: string;
  /** 分步计划（goal.steps），无则为空数组 */
  steps: MinecraftExecuteStep[];
}

/** target 字段 → 要点文本：position 给坐标，其余取 kind/name 等可读值 */
function targetKeyPoint(target: unknown): string {
  if (!isRecord(target)) return '';
  const x = num(target.x);
  const y = num(target.y);
  const z = num(target.z);
  if (x != null && y != null && z != null) return `坐标 ${x},${y},${z}`;
  return str(target.name) || str(target.kind) || str(target.item) || '';
}

/** parameters 字段 → 要点文本：识别"物品·数量"组合，其余原样跳过（完整内容在载荷区） */
function parametersKeyPoint(parameters: unknown): string {
  if (!isRecord(parameters)) return '';
  const item = str(parameters.item) || str(parameters.name);
  const count = num(parameters.count) ?? num(parameters.amount);
  if (item && count != null) return `${item} ×${count}`;
  return item || '';
}

/** maicraft_execute 的入参与结果 → 卡面取值。args/result 任一非对象时字段留空，
 *  调用方（ToolCard）以 ability/purpose 均空判定退回通用卡面 */
export function maicraftExecuteSummary(args: unknown, result: unknown): MinecraftExecuteSummary {
  const empty: MinecraftExecuteSummary = {
    ability: '',
    purpose: '',
    keyPoints: '',
    dryRun: false,
    state: '',
    summary: '',
    steps: [],
  };
  if (!isRecord(args)) return empty;
  const goal = isRecord(args.goal) ? args.goal : {};
  const dryRun = bool(args.dry_run);

  const keyPointParts = [targetKeyPoint(goal.target), parametersKeyPoint(goal.parameters)]
    .filter(Boolean)
    .map(part => part.trim())
    .filter(part => part.length > 0);

  // steps 每步 {ability, purpose}，ability 同样去前缀；非对象成员跳过
  const rawSteps = Array.isArray(goal.steps) ? goal.steps : [];
  const steps: MinecraftExecuteStep[] = rawSteps.flatMap(step => {
    if (!isRecord(step)) return [];
    const ability = stripAbilityPrefix(str(step.ability));
    const purpose = str(step.purpose);
    return ability || purpose ? [{ ability, purpose }] : [];
  });

  // 结果形状：{ok, data:{state, result:{summary, ...}}}；data 或内层 result 缺失时留空
  let state = '';
  let summary = '';
  if (isRecord(result)) {
    const data = isRecord(result.data) ? result.data : {};
    state = str(data.state);
    const inner = isRecord(data.result) ? data.result : {};
    summary = str(inner.summary);
  }

  return {
    ability: stripAbilityPrefix(str(goal.ability)),
    purpose: str(goal.purpose),
    keyPoints: keyPointParts.join(' · '),
    dryRun,
    state,
    summary,
    steps,
  };
}

// maicraft_goal（进度查询/回答/取消等目标操作）与 execute 卡的 goal_id 关联助手

/** maicraft_goal 工具的 actor 取值 */
export function isMinecraftGoalEntry(entry: ShowEntry): boolean {
  return entry.kind === 'tool' && entry.actor === 'maicraft_goal';
}

/** maicraft_execute 卡携带的 goal_id：结果载荷 result.data.goal_id（后端 task_id_of_goal
 *  即 `maicraft-goal-<goal_id>` 的配对键）。缺失或非数字为 null */
export function minecraftExecuteGoalId(entry: ShowEntry): number | null {
  if (!isMinecraftExecuteEntry(entry)) return null;
  const result = entry.detail?.result;
  if (!isRecord(result)) return null;
  const data = isRecord(result.data) ? result.data : {};
  const goalId = num(data.goal_id);
  return goalId ?? null;
}

/** maicraft_goal 调用携带的 goal_id（入参 args.goal_id）；缺失或非数字为 null */
export function minecraftGoalIdOf(entry: ShowEntry): number | null {
  const args = entry.detail?.args;
  if (!isRecord(args)) return null;
  const goalId = num(args.goal_id);
  return goalId ?? null;
}

/** maicraft_goal 调用的 operation 入参（get/answer/cancel/…）；缺失为空串 */
export function minecraftGoalOperationOf(entry: ShowEntry): string {
  const args = entry.detail?.args;
  return isRecord(args) ? str(args.operation) : '';
}

// framework_delegate 专用卡面解析（主播 Agent 派活给游戏 Agent 的工具调用）

/** framework_delegate 工具的 actor 判定（actor = 工具名，来自 fromToolResult） */
export function isFrameworkDelegateEntry(entry: ShowEntry): boolean {
  return entry.kind === 'tool' && entry.actor === 'framework_delegate';
}

/** 是否走 framework_delegate 专用卡面：失败卡不进（走通用错误路径），与 maicraft_execute 同款处理 */
export function isFrameworkDelegateCard(entry: ShowEntry): boolean {
  return isFrameworkDelegateEntry(entry) && !entry.failed;
}

/** 派活入参里的指令原文（args.instruction）；framework_delegate 专用卡面与
 *  游戏列收活卡的指令摘要共用同一读取 */
export function frameworkDelegateInstruction(args: unknown): string {
  if (!isRecord(args)) return '';
  return str(args.instruction);
}

/** framework_delegate 卡面的取值结果：字段缺失时为空串/null，渲染层按空值跳过 */
export interface FrameworkDelegateSummary {
  /** 目标 Agent 名（args.agent，头行"→ 名字"） */
  targetAgent: string;
  /** 派活指令原文（args.instruction，卡面主文案） */
  instruction: string;
  /** 执行方复述（result.own_words）；与指令字面相同时留空（不渲染复述行） */
  ownWords: string;
  /** 目标受理标记（result.accepted） */
  accepted: boolean;
  /** 排队受理（result.queued）：目标手上有事，指令进了待办队列 */
  queued: boolean;
  /** 队列位次（result.queue_position），非数字为 null */
  queuePosition: number | null;
  /** 排队说明（result.note，卡面单行截断，全文在载荷区） */
  queueNote: string;
}

/** framework_delegate 的入参与结果 → 卡面取值。结果字段在线上样本位于 result 顶层，
 *  个别事件包一层 data 时穿透读取；入参非对象时各字段留空 */
export function frameworkDelegateSummary(args: unknown, result: unknown): FrameworkDelegateSummary {
  const a = isRecord(args) ? args : {};
  let r: Record<string, unknown> = isRecord(result) ? result : {};
  if (r.accepted === undefined && isRecord(r.data)) r = r.data;
  const instruction = frameworkDelegateInstruction(a);
  const ownWords = str(r.own_words);
  return {
    targetAgent: str(a.agent),
    instruction,
    ownWords: ownWords && ownWords !== instruction ? ownWords : '',
    accepted: bool(r.accepted),
    queued: bool(r.queued),
    queuePosition: num(r.queue_position),
    queueNote: str(r.note),
  };
}

/** framework_delegate 卡携带的任务号（结果载荷 result.task_id；个别事件包一层 data 时
 *  穿透读取）。缺失为空串。收活卡按它与 task.changed 受理回执的 task_id 做身份配对 */
export function frameworkDelegateTaskId(entry: ShowEntry): string {
  if (!isFrameworkDelegateEntry(entry)) return '';
  const result = entry.detail?.result;
  if (!isRecord(result)) return '';
  const source = result.task_id !== undefined ? result : isRecord(result.data) ? result.data : {};
  return str(source.task_id);
}

// framework_commentary 专用卡面解析（游戏 Agent 主控期向主播提交解说素材的工具调用）

/** framework_commentary 工具的 actor 判定（actor = 工具名，来自 fromToolResult） */
export function isFrameworkCommentaryEntry(entry: ShowEntry): boolean {
  return entry.kind === 'tool' && entry.actor === 'framework_commentary';
}

/** framework_commentary 卡面的取值结果：结果字段缺失时 accepted/spoken 为 undefined，
 *  渲染层据此判定解析成败（解析不出受理态的旧事件退回通用卡面） */
export interface FrameworkCommentarySummary {
  /** 解说素材摘要原文（args.summary，卡面主文案） */
  summary: string;
  /** 紧急度（args.urgency === 'high'，卡面行内"急"标记） */
  urgencyHigh: boolean;
  /** 纠偏标记（args.correction，卡面行内"纠偏"标记） */
  correction: boolean;
  /** 受理标记（result.accepted）；结果缺失或非布尔为 undefined */
  accepted: boolean | undefined;
  /** 播出标记（result.spoken）；结果缺失或非布尔为 undefined */
  spoken: boolean | undefined;
  /** 受理原因（result.reason，如 dispatched/throttled_recorded），缺失为空串 */
  reason: string;
}

/** correction 入参的宽容归一化：字符串只认 'true'/'1'/'yes'（不分大小写），
 *  其余类型按真值判定——与后端解析同款（LLM 产出的布尔开关常以字符串或数字落地） */
function commentaryCorrectionOf(value: unknown): boolean {
  if (typeof value === 'string') {
    const normalized = value.trim().toLowerCase();
    return normalized === 'true' || normalized === '1' || normalized === 'yes';
  }
  return Boolean(value);
}

/** 受理回执的读取基准：个别事件的结果包一层 data，accepted 缺失时穿透读取 */
function commentaryResultOf(result: unknown): Record<string, unknown> {
  const r = isRecord(result) ? result : {};
  return r.accepted === undefined && isRecord(r.data) ? r.data : r;
}

/** framework_commentary 的入参与结果 → 卡面取值。入参非对象时各字段留空/undefined，
 *  调用方（ToolCard）以 summary 空或 accepted 缺失判定退回通用卡面 */
export function frameworkCommentarySummary(
  args: unknown,
  result: unknown,
): FrameworkCommentarySummary {
  const a = isRecord(args) ? args : {};
  const r = commentaryResultOf(result);
  return {
    summary: str(a.summary),
    urgencyHigh: str(a.urgency) === 'high',
    correction: commentaryCorrectionOf(a.correction),
    accepted: typeof r.accepted === 'boolean' ? r.accepted : undefined,
    spoken: typeof r.spoken === 'boolean' ? r.spoken : undefined,
    reason: str(r.reason),
  };
}

/** 是否走 framework_commentary 专用卡面：失败卡不进（走通用错误路径）；summary 空
 *  或解析不出受理态的旧事件同样退回，与 framework_delegate 同款处理 */
export function isFrameworkCommentaryCard(entry: ShowEntry): boolean {
  if (!isFrameworkCommentaryEntry(entry) || entry.failed) return false;
  const s = frameworkCommentarySummary(entry.detail?.args, entry.detail?.result);
  return s.summary !== '' && s.accepted !== undefined;
}

/** framework_commentary 卡头行的受理徽标文案（已播出/已记录·节流等同义），
 *  映射规则统一收口在 liveFeed.leadCommentaryBadge */
export function frameworkCommentaryBadge(_args: unknown, result: unknown): string {
  return leadCommentaryBadge(commentaryResultOf(result));
}

// 行级 diff 纯函数（minecraft_notebook / minecraft_todo 的卡面取值共用）

/** diff 行：same = 前后都有 / added = 本次新增 / removed = 本次删除 */
export interface DiffLine {
  type: 'same' | 'added' | 'removed';
  text: string;
}

/** 行级 LCS diff。文档上限 2000 字符、条目都是短行，O(行数²) 的动态规划
 *  完全够用，不为此引入第三方 diff 库 */
export function lineDiff(prevLines: string[], nextLines: string[]): DiffLine[] {
  const n = prevLines.length;
  const m = nextLines.length;
  // lcs[i][j] = prevLines[i..] 与 nextLines[j..] 的最长公共子序列长度
  const lcs: number[][] = Array.from({ length: n + 1 }, () => new Array<number>(m + 1).fill(0));
  for (let i = n - 1; i >= 0; i -= 1) {
    for (let j = m - 1; j >= 0; j -= 1) {
      lcs[i][j] =
        prevLines[i] === nextLines[j]
          ? lcs[i + 1][j + 1] + 1
          : Math.max(lcs[i + 1][j], lcs[i][j + 1]);
    }
  }
  const lines: DiffLine[] = [];
  let i = 0;
  let j = 0;
  while (i < n && j < m) {
    if (prevLines[i] === nextLines[j]) {
      lines.push({ type: 'same', text: prevLines[i] });
      i += 1;
      j += 1;
    } else if (lcs[i + 1][j] >= lcs[i][j + 1]) {
      lines.push({ type: 'removed', text: prevLines[i] });
      i += 1;
    } else {
      lines.push({ type: 'added', text: nextLines[j] });
      j += 1;
    }
  }
  while (i < n) {
    lines.push({ type: 'removed', text: prevLines[i] });
    i += 1;
  }
  while (j < m) {
    lines.push({ type: 'added', text: nextLines[j] });
    j += 1;
  }
  return lines;
}

// minecraft_notebook 专用卡面解析（工作笔记 write：行级 diff 展示覆盖前后）

/** minecraft_notebook 工具的 actor 判定（actor = 工具全名，来自 fromToolResult） */
export function isMinecraftNotebookEntry(entry: ShowEntry): boolean {
  return entry.kind === 'tool' && entry.actor === 'minecraft_notebook';
}

/** notebook write 卡面的取值结果：lines 渲染 diff 正文，计数渲染头行摘要 */
export interface NotebookWriteSummary {
  /** 覆盖前全文（result.prev_content） */
  prevContent: string;
  /** 覆盖后全文（args.content） */
  newContent: string;
  /** 新增行数（头行 +N） */
  addedCount: number;
  /** 删除行数（头行 −N） */
  removedCount: number;
  /** 对齐后的行序列（diff 正文） */
  lines: DiffLine[];
}

/** notebook write 的入参与结果 → diff 取值。解析不出 write 入参或缺覆盖前快照
 *  （result.prev_content，改造前落库的历史事件）时返回 null，调用方退回通用卡面。
 *  content 为空串是合法 write（清空笔记），照常进专用卡面 */
export function notebookWriteSummary(args: unknown, result: unknown): NotebookWriteSummary | null {
  if (!isRecord(args) || str(args.action) !== 'write') return null;
  if (typeof args.content !== 'string') return null;
  if (!isRecord(result) || typeof result.prev_content !== 'string') return null;
  const prevContent = result.prev_content;
  const newContent = args.content;
  // 空文档是"没有行"而不是"一个空行"：清空笔记的 diff 里不该出现新增的空行
  const prevLines = prevContent === '' ? [] : prevContent.split('\n');
  const newLines = newContent === '' ? [] : newContent.split('\n');
  const lines = lineDiff(prevLines, newLines);
  return {
    prevContent,
    newContent,
    addedCount: lines.filter(line => line.type === 'added').length,
    removedCount: lines.filter(line => line.type === 'removed').length,
    lines,
  };
}

/** notebook 卡头行的变更摘要：+新增 −删除 计数；前后一致显示"无变化" */
export function notebookChangeSummary(summary: NotebookWriteSummary): string {
  const parts: string[] = [];
  if (summary.addedCount > 0) parts.push(`+${summary.addedCount}`);
  if (summary.removedCount > 0) parts.push(`−${summary.removedCount}`);
  return parts.length > 0 ? parts.join(' ') : '无变化';
}

/** 是否走 notebook write 专用卡面：失败卡与缺 prev 快照的历史事件不进（走通用路径） */
export function isMinecraftNotebookCard(entry: ShowEntry): boolean {
  if (!isMinecraftNotebookEntry(entry) || entry.failed) return false;
  return notebookWriteSummary(entry.detail?.args, entry.detail?.result) !== null;
}

// minecraft_todo 专用卡面解析（待办 write：条目级 diff，按状态变化/新增/移除分组）

/** minecraft_todo 工具的 actor 判定（actor = 工具全名，来自 fromToolResult） */
export function isMinecraftTodoEntry(entry: ShowEntry): boolean {
  return entry.kind === 'tool' && entry.actor === 'minecraft_todo';
}

/** todo 条目的展示取值（content 与 status；status 非标准值时原样透传展示） */
export interface TodoItemView {
  content: string;
  status: string;
}

/** todo 状态 → 中文标签（映射表外原样透传） */
const TODO_STATUS_LABELS: Record<string, string> = {
  pending: '待办',
  in_progress: '进行中',
  done: '完成',
};

function todoStatusLabel(status: string): string {
  return TODO_STATUS_LABELS[status] ?? status;
}

/** 状态变化条目：同一文本的条目改了状态（如"做石英农场：待办 → 完成"） */
export interface TodoStatusChange {
  content: string;
  /** 改前状态中文标签 */
  fromLabel: string;
  /** 改后状态中文标签 */
  toLabel: string;
}

/** todo write 卡面的取值结果：三组条目渲染 diff 正文，头行摘要由 todoChangeSummary 计 */
export interface TodoWriteSummary {
  /** 状态变化组（卡面第一组；fromLabel/toLabel 相同的组合不产生） */
  statusChanges: TodoStatusChange[];
  /** 新增组（前文档没有的条目） */
  added: TodoItemView[];
  /** 移除组（新文档删掉的条目） */
  removed: TodoItemView[];
}

/** todo 列表载荷 → 展示条目：非对象成员跳过，content 取不到的成员跳过 */
function todoItemsOf(value: unknown): TodoItemView[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap(item => {
    if (!isRecord(item)) return [];
    const content = str(item.content);
    return content ? [{ content, status: str(item.status) }] : [];
  });
}

/**
 * todo write 的入参与结果 → 条目级 diff。
 * 条目按文本 trim 后精确匹配配对（同文本多条按出现次数逐条消费）；改写措辞的
 * 条目自然落成"移除 + 新增"一对，不做模糊匹配。解析不出 write 入参或缺覆盖前
 * 快照（result.prev_todos，历史事件）时返回 null，调用方退回通用卡面
 */
export function todoWriteSummary(args: unknown, result: unknown): TodoWriteSummary | null {
  if (!isRecord(args) || str(args.action) !== 'write') return null;
  if (!Array.isArray(args.todos)) return null;
  if (!isRecord(result) || !Array.isArray(result.prev_todos)) return null;
  const prevItems = todoItemsOf(result.prev_todos);
  const nextItems = todoItemsOf(args.todos);

  // 前文档按文本建索引（匹配键取 trim 后文本：同一条目前后只差首尾空白仍算同一条，
  // 不落成"移除 + 新增"噪音对）；同文本多条按出现顺序排队，新文档逐条消费
  const prevByText = new Map<string, TodoItemView[]>();
  for (const item of prevItems) {
    const key = item.content.trim();
    const queue = prevByText.get(key);
    if (queue) queue.push(item);
    else prevByText.set(key, [item]);
  }

  const statusChanges: TodoStatusChange[] = [];
  const added: TodoItemView[] = [];
  for (const item of nextItems) {
    const key = item.content.trim();
    const queue = prevByText.get(key);
    const prev = queue?.shift();
    if (queue && queue.length === 0) prevByText.delete(key);
    if (prev === undefined) {
      added.push(item);
    } else if (prev.status !== item.status) {
      statusChanges.push({
        content: item.content,
        fromLabel: todoStatusLabel(prev.status),
        toLabel: todoStatusLabel(item.status),
      });
    }
  }
  // 剩在索引里的就是被删条目：还原为移除组（保留前文档原文展示）
  const removed: TodoItemView[] = [];
  for (const queue of prevByText.values()) {
    removed.push(...queue);
  }
  return { statusChanges, added, removed };
}

/** todo 卡头行的变更摘要：状态变化按目标状态计数（如"完成 1"），再拼新增/移除；
 *  三组全空显示"无变化" */
export function todoChangeSummary(summary: TodoWriteSummary): string {
  // 状态变化桶按固定状态顺序输出，摘要行稳定可扫
  const byLabel = new Map<string, number>();
  for (const change of summary.statusChanges) {
    byLabel.set(change.toLabel, (byLabel.get(change.toLabel) ?? 0) + 1);
  }
  const parts = ['待办', '进行中', '完成']
    .filter(label => (byLabel.get(label) ?? 0) > 0)
    .map(label => `${label} ${byLabel.get(label)}`);
  if (summary.added.length > 0) parts.push(`新增 ${summary.added.length}`);
  if (summary.removed.length > 0) parts.push(`移除 ${summary.removed.length}`);
  return parts.length > 0 ? parts.join(' · ') : '无变化';
}

/** 是否走 todo write 专用卡面：失败卡与缺 prev 快照的历史事件不进（走通用路径） */
export function isMinecraftTodoCard(entry: ShowEntry): boolean {
  if (!isMinecraftTodoEntry(entry) || entry.failed) return false;
  return todoWriteSummary(entry.detail?.args, entry.detail?.result) !== null;
}

// minecraft_rules 专用卡面解析（钉住规矩槽：add/remove/list 操作本身即变更，无需快照）

/** minecraft_rules 工具的 actor 判定（actor = 工具全名，来自 fromToolResult） */
export function isMinecraftRulesEntry(entry: ShowEntry): boolean {
  return entry.kind === 'tool' && entry.actor === 'minecraft_rules';
}

/** rules 卡面的取值结果：headline 渲染头行摘要，ruleText/durableLabel 渲染正文一行 */
export interface RulesActionSummary {
  /** 操作种类：add=钉住 / remove=解除 / list=查看 */
  action: 'add' | 'remove' | 'list';
  /** 头行摘要（钉住 P3 / 钉住（本场）S1 / 解除 P2 / 查看了规矩 · 12 条） */
  headline: string;
  /** 操作的规矩全文（add=钉入文本，remove=被删文本；list 无正文为空串） */
  ruleText: string;
  /** durable 语义标签（长期 / 仅本场）；list 或无法判定时为空串 */
  durableLabel: string;
}

/** rules add 成功回执的判定：id（分配的短编号）与 durable（归一化后的布尔）齐备 */
function isRulesAddResult(result: Record<string, unknown>): boolean {
  return str(result.id) !== '' && typeof result.durable === 'boolean';
}

/** 被删条目的 durable 语义：按请求里的短编号前缀判（P=长期 / S=仅本场）；
 *  纯数字编号或按内容删除的请求无法判定，返回空串 */
function removedDurableLabel(args: Record<string, unknown>): string {
  const id = str(args.id).toUpperCase();
  if (/^P\d+$/.test(id)) return '长期';
  if (/^S\d+$/.test(id)) return '仅本场';
  return '';
}

/** rules 的入参与结果 → 操作取值。解析不出可读的操作回执（失败回执、缺 id/removed/
 *  count 的异常形状）时返回 null，调用方退回通用卡面 */
export function rulesActionSummary(args: unknown, result: unknown): RulesActionSummary | null {
  if (!isRecord(args) || !isRecord(result)) return null;
  const action = str(args.action);
  if (action === 'add' && isRulesAddResult(result)) {
    const id = str(result.id);
    const durable = result.durable === true;
    return {
      action: 'add',
      headline: durable ? `钉住 ${id}` : `钉住（本场）${id}`,
      ruleText: str(args.rule) || str(args.content),
      durableLabel: durable ? '长期' : '仅本场',
    };
  }
  if (action === 'remove') {
    const removed = str(result.removed);
    if (!removed) return null;
    const id = str(args.id);
    return {
      action: 'remove',
      headline: id ? `解除 ${id}` : '解除',
      ruleText: removed,
      durableLabel: removedDurableLabel(args),
    };
  }
  if (action === 'list') {
    const count = num(result.count);
    if (count === null) return null;
    return {
      action: 'list',
      headline: `查看了规矩 · ${count} 条`,
      ruleText: '',
      durableLabel: '',
    };
  }
  return null;
}

/** 是否走 rules 专用卡面：失败卡与解析不出操作回执的事件不进（走通用路径） */
export function isMinecraftRulesCard(entry: ShowEntry): boolean {
  if (!isMinecraftRulesEntry(entry) || entry.failed) return false;
  return rulesActionSummary(entry.detail?.args, entry.detail?.result) !== null;
}

// 游戏公屏自发言提取（公屏 chat 的 execute 调用 → 发言气泡条目的转换判据）
//
// 她通过 maicraft_execute 调 chat 能力在游戏公屏说话时，时间线把该工具结果
// 事件转换成"游戏公屏自发言"气泡条目（liveFeed.fromSelfChat），不再渲染
// 工具卡——卡面三槽对 chat 全空，观众视角也整类看不到工具条目。下面的纯
// 函数是转换判定的入口，供 liveFeed 的映射层使用（它只有事件数据，拿不到
// 条目，不能复用 isMinecraftExecuteEntry）。判据与后端 public_chat_split.py
// 对普通公屏 chat 目标的判据同款。

/** 该 actor 是否 maicraft_execute 工具名（工具名历史上出现过 maicraft/minecraft 两种拼写） */
export function isMinecraftExecuteActorName(actor: string): boolean {
  return MINECRAFT_EXECUTE_ACTORS.has(actor);
}

/** chat 目标的 message 读取点：优先 parameters.message，兼容顶层快捷字段 goal.message */
function chatGoalMessage(goal: Record<string, unknown>): string {
  const parameters = isRecord(goal.parameters) ? goal.parameters : {};
  if (typeof parameters.message === 'string') return parameters.message;
  if (typeof goal.message === 'string') return goal.message;
  return '';
}

/** maicraft_execute 的工具入参 → 游戏公屏自发言文本；不是公屏 chat 调用时返回 null。
 *  命中判据（与后端 public_chat_split.py 同款）：goal.ability 去掉 maicraft: 前缀
 *  后是 chat；不带 target（带 target 是对指定实体说话，不进公屏）；message 非空白
 *  且不以 / 开头（/ 开头是游戏命令，不是说话）；args.dry_run 不为 true（预演不下发）。
 *  message 缺失或非字符串按未命中处理，返回原文（不 trim）供气泡展示 */
export function publicChatMessageOfExecuteArgs(args: unknown): string | null {
  if (!isRecord(args)) return null;
  if (bool(args.dry_run)) return null;
  const goal = isRecord(args.goal) ? args.goal : {};
  if (stripAbilityPrefix(str(goal.ability)) !== 'chat') return null;
  if (goal.target) return null;
  const message = chatGoalMessage(goal);
  const cleaned = message.trim();
  if (!cleaned || cleaned.startsWith('/')) return null;
  return message;
}
