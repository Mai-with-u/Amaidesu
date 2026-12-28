// 时间线条目的归属元数据表：每种条目种类（EntryKind）一行，集中声明它归哪条
// 泳道、归哪个 Agent 组、观众视角可见否、简洁档可见否、能否深链决策轮。
//
// 这张表是这些归属判定的单一事实源：liveFeed 的 agentGroupOf / 可见性集合、
// liveLanes 的 laneOf / isGameTool、liveSearch 的条目检索分类都从表推导，
// 不再各自维护一份手工清单。
// 少数条目的归属不只看种类（工具与思考行看调用来源、递话看送达目标），
// 这类按条目判定，判据写在本文件内的判别函数里。
//
// 注意两种「游戏侧」判据本来就不同，故意分开保留：
//   - 泳道/检索分类的分侧（gameSourceOf）：工具与思考行只看来源是否「游戏 Agent」；
//   - Agent 组归类（agentGroupOf）：工具行还带 minecraft 前缀回退与主播决策优先。
// 改归属行为前先确认要改的是哪一个，不要把两套判据合并。

import { MINECRAFT_AGENT_NAME } from './agentNames';
import { str } from './guards';
import type { AgentGroup, EntryKind, ShowEntry } from './liveFeed';
import type { LaneId } from './liveLanes';
import type { LiveHitCategory } from './liveSearch';

/** 递话条目是否递给游戏 Agent：目标（agent.prompted 的 target）=minecraft 归游戏侧，
 *  其余目标（主播、未知）留主播侧。双轨分侧与来源筛选共用此判据 */
export function isPromptToGameAgent(entry: ShowEntry): boolean {
  return entry.kind === 'prompt' && str(entry.detail?.target) === MINECRAFT_AGENT_NAME;
}

/** 游戏侧工具/思考行的来源判定：只有来源「游戏 Agent」命名的调用算游戏侧。
 *  仅 tool / thinking 两种类进元数据的 gameSourceOf 字段（见 EntryMeta） */
function gameSourceOf(entry: ShowEntry): boolean {
  return entry.source === '游戏 Agent';
}

/** 工具/思考行的检索分类：游戏 Agent 命名下调用的进「游戏」桶，其余进「决策调用」
 *  桶；判据与泳道分侧同源（见上方 gameSourceOf） */
function gameSourceCategory(entry: ShowEntry): LiveHitCategory {
  return gameSourceOf(entry) ? 'game' : 'agent';
}

/** 工具条目的 Agent 组归类：主播决策→streamer，游戏 Agent→game，
 *  其他有值 source 按前缀 minecraft 判 game 否则 streamer */
function toolGroupOf(entry: ShowEntry): AgentGroup {
  if (entry.source === '主播决策') return 'streamer';
  if (entry.source === '游戏 Agent') return 'game';
  if (entry.source && entry.source.startsWith('minecraft')) return 'game';
  return 'streamer';
}

/** 思考行按来源归类：minecraft 段（游戏 Agent）→game，主播段→streamer */
function thinkingGroupOf(entry: ShowEntry): AgentGroup {
  return entry.source === '游戏 Agent' ? 'game' : 'streamer';
}

/** 递话按送达目标归类：给游戏 Agent 的留言是它看到的输入→game，其余目标→streamer */
function promptGroupOf(entry: ShowEntry): AgentGroup {
  return isPromptToGameAgent(entry) ? 'game' : 'streamer';
}

/** 一条条目种类的归属元数据 */
interface EntryMeta {
  /** 泳道（现场 stage / 游戏 game）；按条目判定的种类给判别函数 */
  lane: LaneId | ((entry: ShowEntry) => LaneId);
  /** Agent 组（streamer / game / room）；按条目判定的种类给判别函数 */
  group: AgentGroup | ((entry: ShowEntry) => AgentGroup);
  /** 内容检索的结果分类（liveSearch 的六桶：观众 / 发言 / 决策调用 / 游戏 /
   *  主控 / 系统）；按条目判定的种类给判别函数（仅工具/思考） */
  category: LiveHitCategory | ((entry: ShowEntry) => LiveHitCategory);
  /** 观众视角可见（isAudienceEntry 的种类层判据；game_chat 的私聊豁免在调用处） */
  audience: boolean;
  /** 简洁档（对话流）可见 */
  conversation: boolean;
  /** 可深链 Agent 页决策轮（还需条目自带 roundId，见 isRoundLinkable） */
  roundLinkable: boolean;
  /** 仅 tool / thinking 有：工具与思考行按调用来源分游戏侧的判定，
   *  泳道与检索分类共用此判据；其余种类无此字段 */
  gameSourceOf?: (entry: ShowEntry) => boolean;
}

/** 工具/思考行的泳道：游戏 Agent 命名下调用的进游戏轨，其余留现场轨 */
function gameSourceLane(entry: ShowEntry): LaneId {
  return gameSourceOf(entry) ? 'game' : 'stage';
}

/** 递话的泳道：按送达目标分侧（与来源筛选同一判据），给游戏 Agent 的留言是它看到的输入 */
function promptLane(entry: ShowEntry): LaneId {
  return isPromptToGameAgent(entry) ? 'game' : 'stage';
}

/** 元数据表：键覆盖全部 EntryKind（Record 保证种类扩充时漏配编译报错） */
const ENTRY_META: Record<EntryKind, EntryMeta> = {
  danmaku: {
    lane: 'stage',
    group: 'room',
    category: 'audience',
    audience: true,
    conversation: true,
    roundLinkable: false,
  },
  gift: {
    lane: 'stage',
    group: 'room',
    category: 'audience',
    audience: true,
    conversation: true,
    roundLinkable: false,
  },
  super_chat: {
    lane: 'stage',
    group: 'room',
    category: 'audience',
    audience: true,
    conversation: true,
    roundLinkable: false,
  },
  // 上舰是付费行为，与礼物/SC 同级——观众视角应与付费消息同样可见
  guard: {
    lane: 'stage',
    group: 'room',
    category: 'audience',
    audience: true,
    conversation: true,
    roundLinkable: false,
  },
  enter: {
    lane: 'stage',
    group: 'room',
    category: 'audience',
    audience: true,
    conversation: false,
    roundLinkable: false,
  },
  speech: {
    lane: 'stage',
    group: 'streamer',
    category: 'speech',
    audience: true,
    conversation: true,
    roundLinkable: true,
  },
  tool: {
    lane: gameSourceLane,
    group: toolGroupOf,
    category: gameSourceCategory,
    audience: false,
    conversation: false,
    roundLinkable: true,
    gameSourceOf,
  },
  rundown: {
    lane: 'stage',
    group: 'room',
    category: 'system',
    audience: true,
    conversation: false,
    roundLinkable: false,
  },
  // 里程碑是 game.milestone 事件的庆祝行，属游戏 Agent 的后台播报，不进观众视角
  milestone: {
    lane: 'stage',
    group: 'room',
    category: 'game',
    audience: false,
    conversation: false,
    roundLinkable: false,
  },
  verdict: {
    lane: 'stage',
    group: 'streamer',
    category: 'agent',
    audience: false,
    conversation: false,
    roundLinkable: true,
  },
  decision: {
    lane: 'stage',
    group: 'streamer',
    category: 'agent',
    audience: false,
    conversation: false,
    roundLinkable: true,
  },
  stage: {
    lane: 'stage',
    group: 'streamer',
    category: 'system',
    audience: false,
    conversation: false,
    roundLinkable: false,
  },
  tts: {
    lane: 'stage',
    group: 'streamer',
    category: 'system',
    audience: false,
    conversation: false,
    roundLinkable: false,
  },
  boundary: {
    lane: 'stage',
    group: 'room',
    category: 'system',
    audience: true,
    conversation: true,
    roundLinkable: false,
  },
  game: {
    lane: 'game',
    group: 'game',
    category: 'game',
    audience: false,
    conversation: false,
    roundLinkable: false,
  },
  // 问题反馈：游戏 Agent 记下的"工具或能力本身有问题"反馈卡，运营必看
  problem_feedback: {
    lane: 'game',
    group: 'game',
    category: 'game',
    audience: false,
    conversation: false,
    roundLinkable: false,
  },
  // 游戏内聊天：游戏世界里别人说的话；观众视角可见，但私聊在 isAudienceEntry 豁免
  game_chat: {
    lane: 'game',
    group: 'game',
    category: 'game',
    audience: true,
    conversation: false,
    roundLinkable: false,
  },
  // 游戏公屏自发言：她在游戏公屏说的话，发生在游戏世界故与玩家公屏消息同泳道
  // （对话连贯）；是主播产出故归主播组；观众看得到内容本身，进观众视角与简洁档；
  // 检索分类归发言桶：也是她说的这句话，不算决策过程；
  // 调用经决策轮发生，带 roundId 时可深链（与 tool 同档）
  self_chat: {
    lane: 'game',
    group: 'streamer',
    category: 'speech',
    audience: true,
    conversation: true,
    roundLinkable: true,
  },
  // 游戏域事件流：身体事件、叙事小卡都是游戏 Agent 采集的游戏世界事实
  game_body: {
    lane: 'game',
    group: 'game',
    category: 'game',
    audience: false,
    conversation: false,
    roundLinkable: false,
  },
  others_things: {
    lane: 'game',
    group: 'game',
    category: 'game',
    audience: false,
    conversation: false,
    roundLinkable: false,
  },
  // 工具健康跃迁：熔断/恢复系统行，与 kind='system' 的简洁档口径不同（不进简洁档）
  tool_health: {
    lane: 'stage',
    group: 'room',
    category: 'system',
    audience: false,
    conversation: false,
    roundLinkable: false,
  },
  // 递话的检索分类：递话语义上是下个决策参考块的输入，归决策调用桶
  prompt: {
    lane: promptLane,
    group: promptGroupOf,
    category: 'agent',
    audience: false,
    conversation: false,
    roundLinkable: false,
  },
  agent_reply: {
    lane: 'game',
    group: 'game',
    category: 'game',
    audience: false,
    conversation: false,
    roundLinkable: false,
  },
  // 收活卡归游戏泳道；Agent 组归类沿用既有口径（落在 room 兜底）
  delegate_receipt: {
    lane: 'game',
    group: 'room',
    category: 'game',
    audience: false,
    conversation: false,
    roundLinkable: false,
  },
  thinking: {
    lane: gameSourceLane,
    group: thinkingGroupOf,
    category: gameSourceCategory,
    audience: false,
    conversation: false,
    roundLinkable: false,
    gameSourceOf,
  },
  // 主控域条目的检索分类独立成桶：谁在主控是运营者单独会翻的问题，不混进系统流水
  lead_change: {
    lane: 'stage',
    group: 'room',
    category: 'lead',
    audience: false,
    conversation: false,
    roundLinkable: false,
  },
  lead_suggestion: {
    lane: 'stage',
    group: 'room',
    category: 'lead',
    audience: false,
    conversation: false,
    roundLinkable: false,
  },
  lead_commentary: {
    lane: 'stage',
    group: 'room',
    category: 'lead',
    audience: false,
    conversation: false,
    roundLinkable: false,
  },
  // 系统事件是运营事件（错误 / 服务启停），不豁免进"简洁也要看"集合就等于看不到
  system: {
    lane: 'stage',
    group: 'room',
    category: 'system',
    audience: false,
    conversation: true,
    roundLinkable: false,
  },
};

/** 按条目取元数据行（种类必在表内，Record 键保证完备） */
export function entryMetaOf(kind: EntryKind): EntryMeta {
  return ENTRY_META[kind];
}

/** 全部条目种类（表键序，供完备性检查与可见性集合推导使用） */
export const ENTRY_KINDS: readonly EntryKind[] = Object.keys(ENTRY_META) as EntryKind[];
