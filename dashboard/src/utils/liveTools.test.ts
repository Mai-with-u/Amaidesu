// liveTools.ts 工具条目专用解析的测试
//
// 覆盖 maicraft_execute 与 framework_delegate 两类专用卡面的取值函数与条目判定。
// 条目样本经 liveFeed 的 makeEntry / toEntry 构造：专用解析的输入就是时间线条目。

import { describe, expect, it } from 'vitest';

import type { WsMessageType } from '@/types';
import { makeEntry, toEntry, type FeedEvent } from './liveFeed';
import {
  frameworkCommentaryBadge,
  frameworkCommentarySummary,
  frameworkDelegateInstruction,
  frameworkDelegateSummary,
  isFrameworkCommentaryCard,
  isFrameworkCommentaryEntry,
  isFrameworkDelegateCard,
  isFrameworkDelegateEntry,
  isMinecraftExecuteEntry,
  maicraftExecuteSummary,
} from './liveTools';

let seq = 0;

/** 构造 FeedEvent（events store 入口形状：WebSocketMessage + 去重 id）。
 *  type 允许合成词汇（unknown.type 类），显式断言 = 线上字符串按契约收口 */
function evt(type: string, data: Record<string, unknown>, tsMs = 1000): FeedEvent {
  seq += 1;
  return { id: `e${seq}`, type: type as WsMessageType, timestamp_ms: tsMs, data };
}

describe('maicraft_execute 专用卡面解析', () => {
  /** 完整的 maicraft_execute 事件入参/结果样本（形状对照线上数据） */
  function executeArgs(extra: Record<string, unknown> = {}): Record<string, unknown> {
    return {
      goal: {
        ability: 'maicraft:obtain',
        purpose: '挖 12 层以下的钻石并带回',
        target: { kind: 'position', x: 128, y: -58, z: -240 },
        parameters: { item: 'diamond', count: 5 },
        steps: [
          { ability: 'maicraft:descend', purpose: '下到深层' },
          { ability: 'maicraft:mine', purpose: '挖钻石' },
        ],
      },
      ...extra,
    };
  }

  it('maicraftExecuteSummary：取 ability（去前缀）/purpose/要点/steps', () => {
    const s = maicraftExecuteSummary(executeArgs(), null);
    expect(s.ability).toBe('obtain');
    expect(s.purpose).toBe('挖 12 层以下的钻石并带回');
    expect(s.keyPoints).toBe('坐标 128,-58,-240 · diamond ×5');
    expect(s.steps).toEqual([
      { ability: 'descend', purpose: '下到深层' },
      { ability: 'mine', purpose: '挖钻石' },
    ]);
    expect(s.dryRun).toBe(false);
    expect(s.state).toBe('');
    expect(s.summary).toBe('');
  });

  it('ability 已无前缀时原样保留；target 非坐标时取 kind/name', () => {
    const s = maicraftExecuteSummary(
      {
        goal: {
          ability: 'travel',
          purpose: '回出生点',
          target: { kind: 'block', name: 'oak_door' },
        },
      },
      null,
    );
    expect(s.ability).toBe('travel');
    expect(s.keyPoints).toBe('oak_door');
  });

  it('dry_run=true 时置位预演标记', () => {
    const s = maicraftExecuteSummary(executeArgs({ dry_run: true }), null);
    expect(s.dryRun).toBe(true);
  });

  it('state=running：state 取 running，summary 为空', () => {
    const s = maicraftExecuteSummary(executeArgs(), {
      ok: true,
      data: { goal_id: 'g1', state: 'running' },
    });
    expect(s.state).toBe('running');
    expect(s.summary).toBe('');
  });

  it('state=finished：取 result.data.result.summary', () => {
    const s = maicraftExecuteSummary(executeArgs(), {
      ok: true,
      data: {
        goal_id: 'g1',
        state: 'finished',
        result: { status: 'success', summary: '读完 12 层存成图纸' },
      },
    });
    expect(s.state).toBe('finished');
    expect(s.summary).toBe('读完 12 层存成图纸');
  });

  it('steps 缺失/含非对象成员时安全跳过', () => {
    const s = maicraftExecuteSummary(
      { goal: { ability: 'obtain', purpose: 'x', steps: [{ ability: 'mine' }, 'junk', null] } },
      null,
    );
    expect(s.steps).toEqual([{ ability: 'mine', purpose: '' }]);
  });

  it('入参非对象时返回全空摘要', () => {
    expect(maicraftExecuteSummary(null, null)).toEqual({
      ability: '',
      purpose: '',
      keyPoints: '',
      dryRun: false,
      state: '',
      summary: '',
      steps: [],
    });
  });

  it('isMinecraftExecuteEntry：maicraft/minecraft 两种拼写都命中，非 tool 卡不命中', () => {
    const tool = makeEntry({
      id: '1',
      kind: 'tool',
      tsMs: 1000,
      actor: 'maicraft_execute',
      text: '',
    });
    const alt = makeEntry({
      id: '2',
      kind: 'tool',
      tsMs: 1000,
      actor: 'minecraft_execute',
      text: '',
    });
    const other = makeEntry({ id: '3', kind: 'tool', tsMs: 1000, actor: 'glance', text: '' });
    const speech = makeEntry({
      id: '4',
      kind: 'speech',
      tsMs: 1000,
      actor: 'maicraft_execute',
      text: '',
    });
    expect(isMinecraftExecuteEntry(tool)).toBe(true);
    expect(isMinecraftExecuteEntry(alt)).toBe(true);
    expect(isMinecraftExecuteEntry(other)).toBe(false);
    expect(isMinecraftExecuteEntry(speech)).toBe(false);
  });

  it('fromToolResult：maicraft_execute 事件的 actor 取 tool_name，供专用卡面分流', () => {
    const entry = toEntry(
      evt('tool.result.maicraft_execute', {
        tool_name: 'maicraft_execute',
        status: 'ok',
        arguments: executeArgs(),
        caller_source: 'minecraft-react',
        result: { ok: true, data: { goal_id: 'g1', state: 'running' } },
      }),
    );
    expect(entry?.kind).toBe('tool');
    expect(entry?.actor).toBe('maicraft_execute');
  });
});

describe('framework_delegate 专用卡面解析', () => {
  /** 完整的 framework_delegate 入参/结果样本（形状对照线上 46 条样本） */
  function delegateArgs(extra: Record<string, unknown> = {}): Record<string, unknown> {
    return {
      agent: 'minecraft',
      instruction: '去村庄找村民，用 3 个绿宝石换 5 个面包，回来放进箱子里',
      when_busy: 'replace',
      ...extra,
    };
  }
  function delegateResult(extra: Record<string, unknown> = {}): Record<string, unknown> {
    return {
      accepted: true,
      task_id: 'deleg_abc123',
      executor: 'minecraft',
      queued: false,
      own_words: '我知道了，我这就去村庄用绿宝石换面包回来存箱子',
      ...extra,
    };
  }

  it('主路径：取目标 Agent/指令/复述/受理态', () => {
    const s = frameworkDelegateSummary(delegateArgs(), delegateResult());
    expect(s.targetAgent).toBe('minecraft');
    expect(s.instruction).toBe('去村庄找村民，用 3 个绿宝石换 5 个面包，回来放进箱子里');
    expect(s.ownWords).toBe('我知道了，我这就去村庄用绿宝石换面包回来存箱子');
    expect(s.accepted).toBe(true);
    expect(s.queued).toBe(false);
    expect(s.queuePosition).toBeNull();
    expect(s.queueNote).toBe('');
  });

  it('queued：位次与排队说明都取到', () => {
    const s = frameworkDelegateSummary(
      delegateArgs(),
      delegateResult({
        queued: true,
        queue_position: 1,
        note: '目标手上有事，这件已排进待办（待办2，第 1 位）',
      }),
    );
    expect(s.queued).toBe(true);
    expect(s.queuePosition).toBe(1);
    expect(s.queueNote).toBe('目标手上有事，这件已排进待办（待办2，第 1 位）');
  });

  it('own_words 与指令字面相同时留空（卡面不渲染复述行）', () => {
    const same = '去村庄换面包';
    const s = frameworkDelegateSummary(
      delegateArgs({ instruction: same }),
      delegateResult({ own_words: same }),
    );
    expect(s.ownWords).toBe('');
  });

  it('结果包一层 data 时穿透读取；字段缺失时各留空', () => {
    const wrapped = frameworkDelegateSummary(delegateArgs(), {
      ok: true,
      data: delegateResult({ accepted: true, own_words: '' }),
    });
    expect(wrapped.accepted).toBe(true);
    const empty = frameworkDelegateSummary(null, null);
    expect(empty).toEqual({
      targetAgent: '',
      instruction: '',
      ownWords: '',
      accepted: false,
      queued: false,
      queuePosition: null,
      queueNote: '',
    });
  });

  it('frameworkDelegateInstruction：取 args.instruction，非对象/缺失返回空串', () => {
    expect(frameworkDelegateInstruction(delegateArgs())).toBe(
      '去村庄找村民，用 3 个绿宝石换 5 个面包，回来放进箱子里',
    );
    expect(frameworkDelegateInstruction(null)).toBe('');
    expect(frameworkDelegateInstruction({ agent: 'minecraft' })).toBe('');
  });

  it('isFrameworkDelegateEntry：仅 tool + framework_delegate 命中', () => {
    const tool = makeEntry({
      id: '1',
      kind: 'tool',
      tsMs: 1000,
      actor: 'framework_delegate',
      text: '',
    });
    const other = makeEntry({
      id: '2',
      kind: 'tool',
      tsMs: 1000,
      actor: 'maicraft_execute',
      text: '',
    });
    const speech = makeEntry({
      id: '3',
      kind: 'speech',
      tsMs: 1000,
      actor: 'framework_delegate',
      text: '',
    });
    expect(isFrameworkDelegateEntry(tool)).toBe(true);
    expect(isFrameworkDelegateEntry(other)).toBe(false);
    expect(isFrameworkDelegateEntry(speech)).toBe(false);
  });

  it('isFrameworkDelegateCard：失败卡退回通用错误路径', () => {
    const failed = makeEntry({
      id: '1',
      kind: 'tool',
      tsMs: 1000,
      actor: 'framework_delegate',
      text: '',
      failed: true,
    });
    expect(isFrameworkDelegateCard(failed)).toBe(false);
  });
});

describe('framework_commentary 专用卡面解析', () => {
  /** 完整的 framework_commentary 入参样本（形状对照后端工具入参） */
  function commentaryArgs(extra: Record<string, unknown> = {}): Record<string, unknown> {
    return {
      summary: '刚在峡谷完成了一次反杀，队友配合很关键',
      urgency: 'high',
      mood: '兴奋',
      about_player: '玩家',
      correction: false,
      ...extra,
    };
  }

  /** 完整的 framework_commentary 受理回执样本（ack 的 model_dump 形状） */
  function commentaryResult(extra: Record<string, unknown> = {}): Record<string, unknown> {
    return {
      accepted: true,
      spoken: true,
      reason: 'dispatched',
      ...extra,
    };
  }

  it('主路径：取摘要/急标/纠偏标记，徽标=已播出', () => {
    const s = frameworkCommentarySummary(commentaryArgs({ correction: true }), commentaryResult());
    expect(s.summary).toBe('刚在峡谷完成了一次反杀，队友配合很关键');
    expect(s.urgencyHigh).toBe(true);
    expect(s.correction).toBe(true);
    expect(s.accepted).toBe(true);
    expect(s.spoken).toBe(true);
    expect(s.reason).toBe('dispatched');
    expect(frameworkCommentaryBadge(commentaryArgs(), commentaryResult())).toBe('已播出');
  });

  it('结果包一层 data 时穿透读取', () => {
    const wrapped = frameworkCommentarySummary(commentaryArgs(), {
      ok: true,
      data: commentaryResult({ spoken: false, reason: 'dispatched' }),
    });
    expect(wrapped.accepted).toBe(true);
    expect(wrapped.spoken).toBe(false);
    expect(frameworkCommentaryBadge(commentaryArgs(), { ok: true, data: commentaryResult() })).toBe(
      '已播出',
    );
  });

  it('受理未播出的各 reason 映射：节流/同轮去重/死亡前拦截/无 reason=已受理', () => {
    expect(
      frameworkCommentaryBadge(
        commentaryArgs(),
        commentaryResult({ spoken: false, reason: 'throttled_recorded' }),
      ),
    ).toBe('已记录·节流');
    expect(
      frameworkCommentaryBadge(
        commentaryArgs(),
        commentaryResult({ spoken: false, reason: 'same_round_deduped' }),
      ),
    ).toBe('同轮去重');
    expect(
      frameworkCommentaryBadge(
        commentaryArgs(),
        commentaryResult({ spoken: false, reason: 'stale_before_death' }),
      ),
    ).toBe('已拦截');
    expect(
      frameworkCommentaryBadge(commentaryArgs(), commentaryResult({ spoken: false, reason: '' })),
    ).toBe('已受理');
  });

  it('accepted=false → 未受理徽标', () => {
    expect(
      frameworkCommentaryBadge(
        commentaryArgs(),
        commentaryResult({ accepted: false, spoken: false }),
      ),
    ).toBe('未受理');
  });

  it('correction 字符串与数字形态容错（镜像后端宽容解析）', () => {
    expect(
      frameworkCommentarySummary(commentaryArgs({ correction: 'true' }), null).correction,
    ).toBe(true);
    expect(frameworkCommentarySummary(commentaryArgs({ correction: 'YES' }), null).correction).toBe(
      true,
    );
    expect(frameworkCommentarySummary(commentaryArgs({ correction: '0' }), null).correction).toBe(
      false,
    );
    expect(frameworkCommentarySummary(commentaryArgs({ correction: 1 }), null).correction).toBe(
      true,
    );
    expect(frameworkCommentarySummary(commentaryArgs({ correction: 0 }), null).correction).toBe(
      false,
    );
  });

  it('urgency=normal 时无急标', () => {
    const s = frameworkCommentarySummary(commentaryArgs({ urgency: 'normal' }), null);
    expect(s.urgencyHigh).toBe(false);
  });

  it('isFrameworkCommentaryEntry：仅 tool + framework_commentary 命中', () => {
    const tool = makeEntry({
      id: '1',
      kind: 'tool',
      tsMs: 1000,
      actor: 'framework_commentary',
      text: '',
    });
    const other = makeEntry({
      id: '2',
      kind: 'tool',
      tsMs: 1000,
      actor: 'framework_delegate',
      text: '',
    });
    const speech = makeEntry({
      id: '3',
      kind: 'speech',
      tsMs: 1000,
      actor: 'framework_commentary',
      text: '',
    });
    expect(isFrameworkCommentaryEntry(tool)).toBe(true);
    expect(isFrameworkCommentaryEntry(other)).toBe(false);
    expect(isFrameworkCommentaryEntry(speech)).toBe(false);
  });

  it('isFrameworkCommentaryCard：summary 空/受理态缺失/失败卡退回通用卡面', () => {
    const ok = makeEntry({
      id: '1',
      kind: 'tool',
      tsMs: 1000,
      actor: 'framework_commentary',
      text: '',
      detail: { args: commentaryArgs(), result: commentaryResult() },
    });
    expect(isFrameworkCommentaryCard(ok)).toBe(true);
    const noAccepted = makeEntry({
      id: '2',
      kind: 'tool',
      tsMs: 1000,
      actor: 'framework_commentary',
      text: '',
      detail: { args: commentaryArgs(), result: {} },
    });
    expect(isFrameworkCommentaryCard(noAccepted)).toBe(false);
    const noSummary = makeEntry({
      id: '3',
      kind: 'tool',
      tsMs: 1000,
      actor: 'framework_commentary',
      text: '',
      detail: { args: { urgency: 'high' }, result: commentaryResult() },
    });
    expect(isFrameworkCommentaryCard(noSummary)).toBe(false);
    const failed = makeEntry({
      id: '4',
      kind: 'tool',
      tsMs: 1000,
      actor: 'framework_commentary',
      text: '',
      failed: true,
      detail: { args: commentaryArgs(), result: commentaryResult() },
    });
    expect(isFrameworkCommentaryCard(failed)).toBe(false);
  });

  it('args/result 为 null（旧事件无 detail）时退回通用卡面判定', () => {
    const bare = makeEntry({
      id: '1',
      kind: 'tool',
      tsMs: 1000,
      actor: 'framework_commentary',
      text: '',
    });
    expect(isFrameworkCommentaryCard(bare)).toBe(false);
    const s = frameworkCommentarySummary(null, null);
    expect(s).toEqual({
      summary: '',
      urgencyHigh: false,
      correction: false,
      accepted: undefined,
      spoken: undefined,
      reason: '',
    });
  });
});
