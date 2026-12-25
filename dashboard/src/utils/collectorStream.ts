/**
 * 采集器数据流的事件归因规则（Collectors 页专用）。
 *
 * 各采集器发的事件域不同，WS 到达形态分三种：弹幕族采集器发 room.message.*，
 * Dashboard WS 层把整族折叠广播为 "room.message"，消息种类由 payload.message_type
 * 携带；minecraft 采集器发 game.body.* 通配族（WS type 为具体事件名，如
 * game.body.attacked）与 game.milestone；live_frame 不发事件——画面快照写图像
 * 暂存供决策回合查询，不走上事件通道。
 */

import { EVENT } from '@/types/events';

/** 单个采集器的归属条件；三组条件任一命中即归属该采集器 */
export interface CollectorStreamRule {
  /** room.message 折叠族内认领的消息种类（payload.message_type 白名单） */
  roomMessageTypes?: readonly string[];
  /** WS 事件名前缀（通配族） */
  prefixes?: readonly string[];
  /** WS 事件名精确匹配 */
  exact?: readonly string[];
}

/** message_type → 人话标签（归因族 chip 展示用，避免拼技术事件名） */
const MESSAGE_TYPE_LABELS: Record<string, string> = {
  danmaku: '弹幕',
  gift: '礼物',
  super_chat: 'SC',
  guard: '上舰',
  enter: '进场',
  like: '点赞',
};

/**
 * 采集器 → 归属条件表。名单依据各采集器实际 emit 代码核对：
 * console_input 发 danmaku/gift/super_chat/guard（无 enter）；官方采集器发
 * 弹幕/礼物/SC/上舰/进房/点赞六种，laplace 发其中前五种（未接点赞）；
 * legacy bili_danmaku 只发 danmaku；stt 兜底转 danmaku；
 * maicraft_attention 发 game.body.* 与 game.milestone；maicraft_chat 发
 * game.chat.received；live_frame 空规则 = 不发布事件流（空态展示"无事件流"
 * 而非"暂无流量"）。
 */
const COLLECTOR_RULES: Record<string, CollectorStreamRule> = {
  console_input: { roomMessageTypes: ['danmaku', 'gift', 'super_chat', 'guard'] },
  bili_danmaku: { roomMessageTypes: ['danmaku'] },
  bili_danmaku_official: {
    roomMessageTypes: ['danmaku', 'gift', 'super_chat', 'guard', 'enter', 'like'],
  },
  bili_danmaku_laplace: {
    roomMessageTypes: ['danmaku', 'gift', 'super_chat', 'guard', 'enter'],
  },
  stt: { roomMessageTypes: ['danmaku'] },
  maicraft_attention: { prefixes: ['game.body.'], exact: ['game.milestone'] },
  maicraft_chat: { exact: ['game.chat.received'] },
  live_frame: {},
};

/**
 * 判断一条 WS 事件是否归属给定采集器的数据流。
 * 未登记的采集器兜底匹配全部 room.message（避免漏数据）；
 * 空规则（live_frame）= 不发布事件流，什么都不匹配。
 */
export function matchesCollectorStream(
  collectorName: string | null,
  wsType: string,
  data: unknown,
): boolean {
  const rule = collectorName ? COLLECTOR_RULES[collectorName] : undefined;
  if (!rule) return wsType === EVENT.roomMessage;
  if (rule.prefixes?.some(prefix => wsType.startsWith(prefix))) return true;
  if (rule.exact?.includes(wsType)) return true;
  if (rule.roomMessageTypes) {
    if (wsType !== EVENT.roomMessage) return false;
    const messageType = (data as Record<string, unknown> | null)?.message_type;
    return typeof messageType === 'string' && rule.roomMessageTypes.includes(messageType);
  }
  return false;
}

/** 数据流面板的三句展示文案（副标题 / 归因族 chip / 空态提示） */
export interface CollectorStreamAttribution {
  /** 数据流标题旁的归属方式副标题 */
  modeLabel: string;
  /** 归因族 chip 文案 */
  familyLabel: string;
  /** 数据流为空时的提示文案（区分"不发布事件流"与"暂无流量"） */
  emptyHint: string;
}

const TRAFFIC_EMPTY_HINT = '暂无数据——该采集器尚未产生事件（未启用或无流量）';
const SILENT_EMPTY_HINT = '该采集器不发布事件流——画面快照不入事件通道，无数据可展示';

function ruleFamilyLabel(rule: CollectorStreamRule): string {
  const parts: string[] = [];
  for (const messageType of rule.roomMessageTypes ?? []) {
    parts.push(MESSAGE_TYPE_LABELS[messageType] ?? messageType);
  }
  for (const prefix of rule.prefixes ?? []) parts.push(`${prefix}*`);
  for (const exact of rule.exact ?? []) parts.push(exact);
  return parts.join(' / ');
}

function ruleIsSilent(rule: CollectorStreamRule): boolean {
  return (
    (rule.roomMessageTypes?.length ?? 0) === 0 &&
    (rule.prefixes?.length ?? 0) === 0 &&
    (rule.exact?.length ?? 0) === 0
  );
}

export function collectorStreamAttribution(
  collectorName: string | null,
): CollectorStreamAttribution {
  const rule = collectorName ? COLLECTOR_RULES[collectorName] : undefined;
  if (!rule) {
    return {
      modeLabel: '按消息族兜底（room.message）',
      familyLabel: '全部消息族',
      emptyHint: TRAFFIC_EMPTY_HINT,
    };
  }
  if (ruleIsSilent(rule)) {
    return { modeLabel: '无事件流', familyLabel: '不发事件', emptyHint: SILENT_EMPTY_HINT };
  }
  return {
    modeLabel: '按事件族归属',
    familyLabel: ruleFamilyLabel(rule),
    emptyHint: TRAFFIC_EMPTY_HINT,
  };
}
