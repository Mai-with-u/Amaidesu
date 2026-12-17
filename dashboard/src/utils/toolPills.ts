// 工具调用入参的展示格式化（参数药丸与紧凑摘要）
//
// 工具卡（components/live/cards/ToolCard.vue）与决策/请求记录里需要把
// 工具调用入参压成一眼可扫的短文本；完整入参 JSON 留给折叠面板展示。

import { isRecord } from './guards';

/** 工具卡参数药丸（view-ready：键 + 截断后的值文本） */
export interface ToolArgPill {
  key: string;
  value: string;
}

/** 入参值文本：字符串超长省略，对象/数组压 JSON 片段，其余原样 */
function argValueText(value: unknown): string {
  if (typeof value === 'string') {
    return value.length > 48 ? `${value.slice(0, 48)}…` : value;
  }
  if (value === null || typeof value === 'object') {
    const json = JSON.stringify(value) ?? 'null';
    return json.length > 80 ? `${json.slice(0, 80)}…` : json;
  }
  return String(value);
}

/** 入参单值渲染（文本摘要用）：字符串带引号 */
function renderArgValue(value: unknown): string {
  const text = argValueText(value);
  return typeof value === 'string' ? `"${text}"` : text;
}

/** 入参紧凑摘要（key="value" 逗号连接）——无药丸时的正文回退，完整 JSON 留给折叠面板 */
export function summarizeToolArgs(args: unknown): string {
  if (!isRecord(args)) return '';
  const joined = Object.entries(args)
    .map(([key, value]) => `${key}=${renderArgValue(value)}`)
    .join(', ');
  return joined.length > 200 ? `${joined.slice(0, 200)}…` : joined;
}

/** 参数药丸（上限 6 枚，超出合并为计数药丸）——入参轮廓一眼可扫，全文留给折叠面板 */
export function toolArgPills(args: unknown): ToolArgPill[] {
  if (!isRecord(args)) return [];
  const entries = Object.entries(args);
  const pills = entries.slice(0, 6).map(([key, value]) => ({ key, value: argValueText(value) }));
  if (entries.length > 6) {
    pills.push({ key: `+${entries.length - 6}`, value: '其余参数见折叠面板' });
  }
  return pills;
}
