// entryMeta.ts：条目归属元数据表的完备性检查。
//
// 表是 agentGroupOf / laneOf / 可见性集合 / isRoundLinkable / 检索分类的单一事实源。
// 这里用独立于表写死的黄金清单逐项对照推导结果：改了归属行为时，先改测试里的
// 黄金清单再改表，两侧不同步会在这里显式暴露，而不是悄悄改变界面行为。

import { describe, expect, it } from 'vitest';

import { ENTRY_KINDS, entryMetaOf, isPromptToGameAgent } from '@/utils/entryMeta';
import { makeEntry, type AgentGroup, type EntryKind, type ShowEntry } from '@/utils/liveFeed';
import type { LaneId } from '@/utils/liveLanes';
import type { LiveHitCategory } from '@/utils/liveSearch';

/** 全部条目种类的黄金清单：新增 EntryKind 而没配元数据时这里先红 */
const ALL_KINDS: readonly EntryKind[] = [
  'danmaku',
  'gift',
  'super_chat',
  'guard',
  'enter',
  'speech',
  'tool',
  'rundown',
  'milestone',
  'verdict',
  'decision',
  'stage',
  'tts',
  'boundary',
  'game',
  'problem_feedback',
  'game_chat',
  'self_chat',
  'game_body',
  'others_things',
  'tool_health',
  'prompt',
  'agent_reply',
  'delegate_receipt',
  'thinking',
  'lead_change',
  'lead_suggestion',
  'lead_commentary',
  'system',
];

/** 简洁档可见种类的黄金清单（与 liveFeed.CONVERSATION_KINDS 的既有口径一致） */
const GOLDEN_CONVERSATION: readonly EntryKind[] = [
  'speech',
  'danmaku',
  'gift',
  'super_chat',
  'guard',
  'boundary',
  'self_chat',
  'system',
];

/** 观众视角可见种类的黄金清单（与 liveFeed.AUDIENCE_KINDS 的既有口径一致） */
const GOLDEN_AUDIENCE: readonly EntryKind[] = [
  'speech',
  'danmaku',
  'gift',
  'super_chat',
  'guard',
  'enter',
  'game_chat',
  'self_chat',
  'rundown',
  'boundary',
];

/** 可深链决策轮种类的黄金清单（还需条目自带 roundId 才真正可链） */
const GOLDEN_ROUND_LINKABLE: readonly EntryKind[] = [
  'decision',
  'verdict',
  'tool',
  'speech',
  'self_chat',
];

/** 泳道固定的种类 → 泳道；工具/思考/递话按条目判定，不在清单内 */
const GOLDEN_LANE: Readonly<Record<EntryKind, LaneId | undefined>> = {
  game: 'game',
  problem_feedback: 'game',
  game_chat: 'game',
  self_chat: 'game',
  game_body: 'game',
  others_things: 'game',
  agent_reply: 'game',
  delegate_receipt: 'game',
  danmaku: 'stage',
  gift: 'stage',
  super_chat: 'stage',
  guard: 'stage',
  enter: 'stage',
  speech: 'stage',
  rundown: 'stage',
  milestone: 'stage',
  verdict: 'stage',
  decision: 'stage',
  stage: 'stage',
  tts: 'stage',
  boundary: 'stage',
  tool_health: 'stage',
  lead_change: 'stage',
  lead_suggestion: 'stage',
  lead_commentary: 'stage',
  system: 'stage',
  tool: undefined,
  thinking: undefined,
  prompt: undefined,
};

/** Agent 组固定的种类 → 组；工具/思考/递话按条目判定，不在清单内 */
const GOLDEN_GROUP: Readonly<Record<EntryKind, AgentGroup | undefined>> = {
  game: 'game',
  problem_feedback: 'game',
  game_chat: 'game',
  game_body: 'game',
  others_things: 'game',
  agent_reply: 'game',
  speech: 'streamer',
  self_chat: 'streamer',
  decision: 'streamer',
  verdict: 'streamer',
  stage: 'streamer',
  tts: 'streamer',
  danmaku: 'room',
  gift: 'room',
  super_chat: 'room',
  guard: 'room',
  enter: 'room',
  rundown: 'room',
  milestone: 'room',
  boundary: 'room',
  tool_health: 'room',
  delegate_receipt: 'room',
  lead_change: 'room',
  lead_suggestion: 'room',
  lead_commentary: 'room',
  system: 'room',
  tool: undefined,
  thinking: undefined,
  prompt: undefined,
};

/** 检索分类固定的种类 → 分类；工具/思考按条目判定，不在清单内 */
const GOLDEN_CATEGORY: Readonly<Record<EntryKind, LiveHitCategory | undefined>> = {
  danmaku: 'audience',
  gift: 'audience',
  super_chat: 'audience',
  guard: 'audience',
  enter: 'audience',
  speech: 'speech',
  self_chat: 'speech',
  game: 'game',
  game_chat: 'game',
  game_body: 'game',
  others_things: 'game',
  milestone: 'game',
  agent_reply: 'game',
  problem_feedback: 'game',
  delegate_receipt: 'game',
  rundown: 'system',
  boundary: 'system',
  stage: 'system',
  tts: 'system',
  tool_health: 'system',
  system: 'system',
  lead_change: 'lead',
  lead_suggestion: 'lead',
  lead_commentary: 'lead',
  prompt: 'agent',
  verdict: 'agent',
  decision: 'agent',
  tool: undefined,
  thinking: undefined,
};

function entryOf(patch: Partial<ShowEntry> & { id: string; kind: EntryKind }): ShowEntry {
  return makeEntry({
    actor: '',
    text: '',
    ...patch,
  } as Parameters<typeof makeEntry>[0]);
}

describe('entryMeta 完备性', () => {
  it('每种 EntryKind 都有一行元数据', () => {
    expect([...ENTRY_KINDS].sort()).toEqual([...ALL_KINDS].sort());
    for (const kind of ALL_KINDS) {
      expect(entryMetaOf(kind), `缺少种类 ${kind} 的元数据行`).toBeDefined();
    }
  });

  it('简洁档可见集合与黄金清单一致', () => {
    const derived = ENTRY_KINDS.filter(kind => entryMetaOf(kind).conversation);
    expect([...derived].sort()).toEqual([...GOLDEN_CONVERSATION].sort());
  });

  it('观众视角可见集合与黄金清单一致', () => {
    const derived = ENTRY_KINDS.filter(kind => entryMetaOf(kind).audience);
    expect([...derived].sort()).toEqual([...GOLDEN_AUDIENCE].sort());
  });

  it('可深链决策轮集合与黄金清单一致', () => {
    const derived = ENTRY_KINDS.filter(kind => entryMetaOf(kind).roundLinkable);
    expect([...derived].sort()).toEqual([...GOLDEN_ROUND_LINKABLE].sort());
  });

  it('固定泳道种类与黄金清单一致', () => {
    // 工具/思考/递话按条目判定（见下方行为用例），不在此对照
    for (const kind of ALL_KINDS) {
      const lane = entryMetaOf(kind).lane;
      if (typeof lane === 'function') continue;
      expect(lane, `种类 ${kind} 的泳道`).toBe(GOLDEN_LANE[kind]);
    }
  });

  it('固定 Agent 组种类与黄金清单一致', () => {
    // 工具/思考/递话按条目判定（见下方行为用例），不在此对照
    for (const kind of ALL_KINDS) {
      const group = entryMetaOf(kind).group;
      if (typeof group === 'function') continue;
      expect(group, `种类 ${kind} 的 Agent 组`).toBe(GOLDEN_GROUP[kind]);
    }
  });

  it('检索分类固定的种类与黄金清单一致', () => {
    // 工具/思考按条目判定，分侧行为在 liveSearch.test 的分类用例覆盖，不在此对照
    for (const kind of ALL_KINDS) {
      const category = entryMetaOf(kind).category;
      if (typeof category === 'function') continue;
      expect(category, `种类 ${kind} 的检索分类`).toBe(GOLDEN_CATEGORY[kind]);
    }
  });

  it('仅工具与思考行带按来源分游戏侧的判定', () => {
    for (const kind of ALL_KINDS) {
      const hasGameSource = entryMetaOf(kind).gameSourceOf !== undefined;
      expect(hasGameSource, `种类 ${kind} 的 gameSourceOf`).toBe(
        kind === 'tool' || kind === 'thinking',
      );
    }
  });

  it('按条目判定的种类行为', () => {
    // 工具/思考：只看来源是否「游戏 Agent」
    const gameTool = entryOf({
      id: 't1',
      kind: 'tool',
      actor: 'maicraft_execute',
      source: '游戏 Agent',
    });
    const streamerTool = entryOf({
      id: 't2',
      kind: 'tool',
      actor: 'streamer_reply',
      source: '主播决策',
    });
    expect(entryMetaOf('tool').gameSourceOf?.(gameTool)).toBe(true);
    expect(entryMetaOf('tool').gameSourceOf?.(streamerTool)).toBe(false);

    // 递话：目标 minecraft 归游戏侧，其余留主播侧
    expect(
      isPromptToGameAgent(entryOf({ id: 'p1', kind: 'prompt', detail: { target: 'minecraft' } })),
    ).toBe(true);
    expect(
      isPromptToGameAgent(entryOf({ id: 'p2', kind: 'prompt', detail: { target: 'streamer' } })),
    ).toBe(false);
    expect(isPromptToGameAgent(entryOf({ id: 'p3', kind: 'prompt' }))).toBe(false);
  });
});
