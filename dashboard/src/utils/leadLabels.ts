// 主控权交接的展示标签（多页面共享的单一事实源）
//
// 覆盖三类内容：
//   - 主控角色标签（formatLeadRoleLabel）：主播主控 / 游戏主控（<agent>）
//   - 切权原因码翻译（formatLeadReasonLabel）：对照后端 LeadCoordinator /
//     StreamerAgent / MinecraftAgent 实际发出的原因码，含动态前缀码
//   - 交接记忆摘要的防御解析（handoverBriefOf）：agent.lead.changed 的
//     handover_brief 载荷 → 可渲染对象
//
// 消费方：主控权组合式（composables/useAgentLead.ts、useAgentIntervention.ts）、
// 直播状态（composables/live/useLiveStatus.ts 的 STAGE_LABEL）、
// 时间线主控切换卡（utils/liveFeed.ts）。

import { isRecord, num, str } from './guards';
import type { LeadHandoverBrief } from '@/types';

/** Agent 阶段名 → 中文短标签（streamer.stage 事件与主控状态展示共用） */
export const STAGE_LABEL: Record<string, string> = {
  planning: '决策中',
  replying: '生成中',
  idle: '空闲',
};

/** 主控方名称 → 中文主控角色标签（streamer 固定为「主播主控」，其余为「游戏主控（<agent>）」） */
export function formatLeadRoleLabel(agent: string): string {
  const normalized = agent.trim();
  if (!normalized || normalized === 'streamer') return '主播主控';
  return `游戏主控（${normalized}）`;
}

/** 动态主从切权原因码 → 中文说明（对照后端 LeadCoordinator / StreamerAgent / MinecraftAgent 实际发出的原因码） */
const LEAD_REASON_LABELS: Record<string, string> = {
  initial: '初始主播主控',
  manual_override: '导演手动切换',
  request_game_lead: '请求游戏主控',
  reclaim_streamer_lead: '收回主播主控',
  live_started: '开播同步主控',
  live_ended: '直播场次结束',
  rundown_changed: '流程单环节切换',
  periodic_sync: '状态周期同步',
  streamer_stop: '主播 Agent 停止',
  lead_mode_streamer_only: '已设为固定主播主控',
  mcp_disconnected: '游戏连接断开，自动收回',
  mcp_reconnected: '游戏连接恢复，重新评估主控',
  agent_ready: '游戏 Agent 就绪，重新评估主控',
  llm_unavailable: '模型不可用，自动收回',
  llm_unsendable: '模型请求无法发送，自动收回',
  llm_exception: '模型连续异常，自动收回',
  agent_stopped: '游戏 Agent 已停止，自动收回',
  game_unavailable: '游戏 Agent 不可用，自动收回',
};

/** LLM 致命故障类型 → 中文短名（用于 llm_fatal:<detail> 前缀原因码的友好展示） */
const LEAD_LLM_FATAL_KIND_LABELS: Record<string, string> = {
  balance: '余额不足',
  auth: '鉴权失败',
  unreachable: '服务不可达',
};

const LEAD_LLM_FATAL_PREFIX = 'llm_fatal:';
const LEAD_FALLBACK_REFUSE_PREFIX = 'fallback_after_refuse:';

/** 动态主从切权原因码 → 中文说明；覆盖固定原因码与动态前缀码，未知非空文案原样透传 */
export function formatLeadReasonLabel(reason: string): string {
  const trimmed = reason.trim();
  if (!trimmed) return '';
  if (trimmed in LEAD_REASON_LABELS) return LEAD_REASON_LABELS[trimmed];
  if (trimmed.startsWith(LEAD_LLM_FATAL_PREFIX)) {
    const detail = trimmed.slice(LEAD_LLM_FATAL_PREFIX.length).trim();
    if (!detail) return '模型致命故障，自动收回';
    const detailLabel = LEAD_LLM_FATAL_KIND_LABELS[detail] ?? detail;
    return `模型致命故障（${detailLabel}），自动收回`;
  }
  if (trimmed.startsWith(LEAD_FALLBACK_REFUSE_PREFIX)) {
    const detail = trimmed.slice(LEAD_FALLBACK_REFUSE_PREFIX.length).trim();
    return detail ? `目标拒收（${detail}），退回主播主控` : '目标拒收，退回主播主控';
  }
  return trimmed;
}

/** agent.lead.changed 载荷的 handover_brief → 交接记忆摘要对象（契约字段全部防御解析：
 *  字符串守卫去空白、数组守卫逐项过滤、数字守卫兜 null）。null 或全空字段返回
 *  null——切换卡据此不渲染展开入口 */
export function handoverBriefOf(raw: unknown): LeadHandoverBrief | null {
  if (!isRecord(raw)) return null;
  const stringList = (value: unknown): string[] =>
    Array.isArray(value) ? value.map(item => str(item)).filter(item => item.length > 0) : [];
  const brief: LeadHandoverBrief = {
    segment_id: str(raw.segment_id),
    segment_title: str(raw.segment_title),
    segment_goal: str(raw.segment_goal),
    expected_ms: num(raw.expected_ms) ?? 0,
    save_name: str(raw.save_name),
    memory_brief: str(raw.memory_brief),
    operator_notes: stringList(raw.operator_notes),
    recent_speech: stringList(raw.recent_speech),
  };
  const allEmpty =
    !brief.segment_id &&
    !brief.segment_title &&
    !brief.segment_goal &&
    brief.expected_ms === 0 &&
    !brief.save_name &&
    !brief.memory_brief &&
    brief.operator_notes.length === 0 &&
    brief.recent_speech.length === 0;
  return allEmpty ? null : brief;
}
