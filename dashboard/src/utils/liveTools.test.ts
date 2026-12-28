// liveTools.ts 工具条目专用解析的测试
//
// 覆盖六类专用卡面的取值函数与条目判定：maicraft_execute / framework_delegate /
// framework_commentary / minecraft_notebook / minecraft_todo / minecraft_rules。
// 条目样本经 liveFeed 的 makeEntry / toEntry 构造：专用解析的输入就是时间线条目。

import { describe, expect, it } from 'vitest';

import type { WsMessageType } from '@/types';
import { makeEntry, toEntry, type FeedEvent } from './liveFeed';
import {
  diffRows,
  frameworkCommentaryBadge,
  frameworkCommentarySummary,
  frameworkDelegateInstruction,
  frameworkDelegateSummary,
  isFrameworkCommentaryCard,
  isFrameworkCommentaryEntry,
  isFrameworkDelegateCard,
  isFrameworkDelegateEntry,
  isMinecraftExecuteActorName,
  isMinecraftExecuteEntry,
  isMinecraftNotebookCard,
  isMinecraftNotebookEntry,
  isMinecraftRulesCard,
  isMinecraftRulesEntry,
  isMinecraftTodoCard,
  isMinecraftTodoEntry,
  lineDiff,
  maicraftExecuteSummary,
  notebookChangeSummary,
  notebookWriteSummary,
  publicChatMessageOfExecuteArgs,
  rulesActionSummary,
  splitDiffTokens,
  todoChangeSummary,
  todoWriteSummary,
} from './liveTools';

let seq = 0;

/** 构造 FeedEvent（events store 入口形状：WebSocketMessage + 去重 id）。
 *  type 允许合成词汇（unknown.type 类），显式断言 = 线上字符串按契约锁定 */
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

  it('推测字段：入参带 speculation 原样取出；未填、缺键与入参非对象为空串', () => {
    expect(
      frameworkCommentarySummary(
        commentaryArgs({ speculation: '怀疑矿道塌方' }),
        commentaryResult(),
      ).speculation,
    ).toBe('怀疑矿道塌方');
    expect(frameworkCommentarySummary(commentaryArgs(), commentaryResult()).speculation).toBe('');
    expect(frameworkCommentarySummary(null, commentaryResult()).speculation).toBe('');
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
      speculation: '',
      urgencyHigh: false,
      correction: false,
      accepted: undefined,
      spoken: undefined,
      reason: '',
    });
  });
});

describe('lineDiff 行级 diff 纯函数', () => {
  it('相同行保留，改写行落成 removed+added 相邻对', () => {
    expect(lineDiff(['a', 'b', 'c'], ['a', 'x', 'c'])).toEqual([
      { type: 'same', text: 'a' },
      { type: 'removed', text: 'b' },
      { type: 'added', text: 'x' },
      { type: 'same', text: 'c' },
    ]);
  });

  it('尾部追加全为 added，开头删除全为 removed', () => {
    expect(lineDiff([], ['a', 'b'])).toEqual([
      { type: 'added', text: 'a' },
      { type: 'added', text: 'b' },
    ]);
    expect(lineDiff(['a', 'b'], [])).toEqual([
      { type: 'removed', text: 'a' },
      { type: 'removed', text: 'b' },
    ]);
  });

  it('无重叠内容时全部删除后全部新增', () => {
    expect(lineDiff(['旧'], ['新'])).toEqual([
      { type: 'removed', text: '旧' },
      { type: 'added', text: '新' },
    ]);
  });

  it('前后一致时全是 same', () => {
    expect(lineDiff(['a', 'b'], ['a', 'b'])).toEqual([
      { type: 'same', text: 'a' },
      { type: 'same', text: 'b' },
    ]);
  });
});

describe('diffRows 渲染行配对（修改行成对显示 + 行内词级片段）', () => {
  it('相邻删除+新增行配成修改对：先旧行后新行、paired=true，行内做词级片段', () => {
    const rows = diffRows([
      { type: 'same', text: '第一行' },
      { type: 'removed', text: '第二行' },
      { type: 'added', text: '第二行改' },
    ]);
    expect(rows).toEqual([
      { kind: 'same', segments: [{ type: 'same', text: '第一行' }], paired: false },
      { kind: 'removed', segments: [{ type: 'same', text: '第二行' }], paired: true },
      {
        kind: 'added',
        segments: [
          { type: 'same', text: '第二行' },
          { type: 'add', text: '改' },
        ],
        paired: true,
      },
    ]);
  });

  it('行中段修改：公共前后缀保留为 same 片段，真正变化的部分各一段', () => {
    const rows = diffRows([
      { type: 'removed', text: '今天天气很好' },
      { type: 'added', text: '今天空气很好' },
    ]);
    expect(rows[0]!.segments).toEqual([
      { type: 'same', text: '今天' },
      { type: 'del', text: '天' },
      { type: 'same', text: '气很好' },
    ]);
    expect(rows[1]!.segments).toEqual([
      { type: 'same', text: '今天' },
      { type: 'add', text: '空' },
      { type: 'same', text: '气很好' },
    ]);
  });

  it('无公共字符的配对：贪心配不上 → 两行各整行一段 del/add 片段（整行红绿）', () => {
    const rows = diffRows([
      { type: 'removed', text: '旧' },
      { type: 'added', text: '新' },
    ]);
    expect(rows[0]).toEqual({
      kind: 'removed',
      segments: [{ type: 'del', text: '旧' }],
      paired: false,
    });
    expect(rows[1]).toEqual({
      kind: 'added',
      segments: [{ type: 'add', text: '新' }],
      paired: false,
    });
  });

  it('块内单边多余：多余行保持纯增/纯删行（paired=false，整行一个片段）', () => {
    const rows = diffRows([
      { type: 'removed', text: '旧段落' },
      { type: 'added', text: '旧段落改' },
      { type: 'added', text: '追加段落' },
    ]);
    expect(rows).toEqual([
      { kind: 'removed', segments: [{ type: 'same', text: '旧段落' }], paired: true },
      {
        kind: 'added',
        segments: [
          { type: 'same', text: '旧段落' },
          { type: 'add', text: '改' },
        ],
        paired: true,
      },
      { kind: 'added', segments: [{ type: 'add', text: '追加段落' }], paired: false },
    ]);
  });

  it('多删多增按位置依次配对，配对行保持上下相邻（先旧行后新行）', () => {
    const rows = diffRows([
      { type: 'removed', text: '甲' },
      { type: 'removed', text: '乙' },
      { type: 'added', text: '甲改' },
      { type: 'added', text: '乙改' },
    ]);
    expect(rows).toEqual([
      { kind: 'removed', segments: [{ type: 'same', text: '甲' }], paired: true },
      {
        kind: 'added',
        segments: [
          { type: 'same', text: '甲' },
          { type: 'add', text: '改' },
        ],
        paired: true,
      },
      { kind: 'removed', segments: [{ type: 'same', text: '乙' }], paired: true },
      {
        kind: 'added',
        segments: [
          { type: 'same', text: '乙' },
          { type: 'add', text: '改' },
        ],
        paired: true,
      },
    ]);
  });

  it('门槛语义：相似度低于 0.5 的真候选组合不配对，旧行纯删、新行纯增', () => {
    // 两行只共享零散的空格/标点/单字：贪心匹配的准入线把这类组合挡在外面，
    // 不给它们做行内细分（行内对齐捞出标点噪音只会碎成马赛克）
    const rows = diffRows([
      { type: 'removed', text: '去村庄买 3 个面包' },
      { type: 'added', text: '回基地熔炼 41 个铁矿石并记录来源' },
    ]);
    expect(rows).toEqual([
      {
        kind: 'removed',
        segments: [{ type: 'del', text: '去村庄买 3 个面包' }],
        paired: false,
      },
      {
        kind: 'added',
        segments: [{ type: 'add', text: '回基地熔炼 41 个铁矿石并记录来源' }],
        paired: false,
      },
    ]);
  });

  it('错位场景回归：中途插入全新行不挤错后续配对（X 配 X′、Y 配 Y′、新行纯增）', () => {
    // write#13 的病态形态：位置配对会把"★新线索"配上"下界合金"、"走廊"配上"防火药水"
    const rows = diffRows([
      { type: 'removed', text: '★新线索：去村庄买面包' },
      { type: 'removed', text: '走廊尽头的箱子里有备用镐' },
      { type: 'added', text: '★新线索：去村庄买面包（顺路带 3 组羊毛）' },
      { type: 'added', text: '下界合金镐已丢，重新备料' },
      { type: 'added', text: '走廊尽头的箱子里有备用镐与火把' },
    ]);
    expect(rows).toEqual([
      {
        kind: 'removed',
        segments: [{ type: 'same', text: '★新线索：去村庄买面包' }],
        paired: true,
      },
      {
        kind: 'added',
        segments: [
          { type: 'same', text: '★新线索：去村庄买面包' },
          { type: 'add', text: '（顺路带 3 组羊毛）' },
        ],
        paired: true,
      },
      {
        kind: 'removed',
        segments: [{ type: 'same', text: '走廊尽头的箱子里有备用镐' }],
        paired: true,
      },
      {
        kind: 'added',
        segments: [
          { type: 'same', text: '走廊尽头的箱子里有备用镐' },
          { type: 'add', text: '与火把' },
        ],
        paired: true,
      },
      {
        kind: 'added',
        segments: [{ type: 'add', text: '下界合金镐已丢，重新备料' }],
        paired: false,
      },
    ]);
  });

  it('纯插入块：旧行各自配上改写结果，多出的全新行按原顺序纯增', () => {
    const rows = diffRows([
      { type: 'removed', text: '甲条目：修桥' },
      { type: 'removed', text: '乙条目：挖矿' },
      { type: 'added', text: '甲条目：修桥（已完工）' },
      { type: 'added', text: '丙条目：全新事项一' },
      { type: 'added', text: '丁条目：全新事项二' },
      { type: 'added', text: '乙条目：挖矿（进行中）' },
    ]);
    expect(rows).toEqual([
      {
        kind: 'removed',
        segments: [{ type: 'same', text: '甲条目：修桥' }],
        paired: true,
      },
      {
        kind: 'added',
        segments: [
          { type: 'same', text: '甲条目：修桥' },
          { type: 'add', text: '（已完工）' },
        ],
        paired: true,
      },
      {
        kind: 'removed',
        segments: [{ type: 'same', text: '乙条目：挖矿' }],
        paired: true,
      },
      {
        kind: 'added',
        segments: [
          { type: 'same', text: '乙条目：挖矿' },
          { type: 'add', text: '（进行中）' },
        ],
        paired: true,
      },
      { kind: 'added', segments: [{ type: 'add', text: '丙条目：全新事项一' }], paired: false },
      { kind: 'added', segments: [{ type: 'add', text: '丁条目：全新事项二' }], paired: false },
    ]);
  });

  it('纯删除块：真对应行仍配上，无关旧行纯删；块内只有删除行时全部纯删', () => {
    const rows = diffRows(lineDiff(['A 行', 'B 行', 'C 行'], ['A 行', 'C 行改']));
    expect(rows).toEqual([
      { kind: 'same', segments: [{ type: 'same', text: 'A 行' }], paired: false },
      { kind: 'removed', segments: [{ type: 'del', text: 'B 行' }], paired: false },
      { kind: 'removed', segments: [{ type: 'same', text: 'C 行' }], paired: true },
      {
        kind: 'added',
        segments: [
          { type: 'same', text: 'C 行' },
          { type: 'add', text: '改' },
        ],
        paired: true,
      },
    ]);
    const onlyRemoved = diffRows([
      { type: 'removed', text: '旧一' },
      { type: 'removed', text: '旧二' },
    ]);
    expect(onlyRemoved).toEqual([
      { kind: 'removed', segments: [{ type: 'del', text: '旧一' }], paired: false },
      { kind: 'removed', segments: [{ type: 'del', text: '旧二' }], paired: false },
    ]);
  });

  it('相似度高于 0.5 的配对按词对齐：坐标串整体进变化段，不出现数字碎片', () => {
    const rows = diffRows([
      { type: 'removed', text: '已抵达 -355,65,41，开始挖矿' },
      { type: 'added', text: '已抵达 -354,65,41，开始挖矿' },
    ]);
    expect(rows).toEqual([
      {
        kind: 'removed',
        segments: [
          { type: 'same', text: '已抵达 ' },
          { type: 'del', text: '-355,65,41' },
          { type: 'same', text: '，开始挖矿' },
        ],
        paired: true,
      },
      {
        kind: 'added',
        segments: [
          { type: 'same', text: '已抵达 ' },
          { type: 'add', text: '-354,65,41' },
          { type: 'same', text: '，开始挖矿' },
        ],
        paired: true,
      },
    ]);
  });

  it('splitDiffTokens：连接符成组、CJK 每字一个 token、标点与空格各自一个 token', () => {
    // 坐标与命名空间式名称各成一个完整 token，不拆成数字碎片
    expect(splitDiffTokens('-355,65,41')).toEqual(['-355,65,41']);
    expect(splitDiffTokens('ae2:cable_bus')).toEqual(['ae2:cable_bus']);
    expect(splitDiffTokens('flux_smart_dense_cable')).toEqual(['flux_smart_dense_cable']);
    // CJK 表意字符每字一个 token
    expect(splitDiffTokens('今天挖矿')).toEqual(['今', '天', '挖', '矿']);
    // 空格与标点各自一个 token；不跟词字符的连接符不成词（前导/尾随都不吞）
    expect(splitDiffTokens('a, b')).toEqual(['a', ',', ' ', 'b']);
    expect(splitDiffTokens('x - y')).toEqual(['x', ' ', '-', ' ', 'y']);
    expect(splitDiffTokens('abc-')).toEqual(['abc', '-']);
  });

  it('单边超过 800 字符的配对降级为纯删/纯增整行（防病态开销），恰好 800 字符仍做行内比对', () => {
    const overLimit = diffRows([
      { type: 'removed', text: 'a'.repeat(801) },
      { type: 'added', text: '短' },
    ]);
    expect(overLimit).toEqual([
      { kind: 'removed', segments: [{ type: 'del', text: 'a'.repeat(801) }], paired: false },
      { kind: 'added', segments: [{ type: 'add', text: '短' }], paired: false },
    ]);
    // 恰好 800 不触发超长降级：token 有重叠的组合照常配上（前 399 个 a 与空格相同，
    // 相似度 = 2×2/6），后半整体进变化段
    const atLimit = diffRows([
      { type: 'removed', text: `${'a'.repeat(399)} ${'x'.repeat(400)}` },
      { type: 'added', text: `${'a'.repeat(399)} ${'y'.repeat(400)}` },
    ]);
    expect(atLimit[0]!.paired).toBe(true);
    expect(atLimit[1]!.paired).toBe(true);
    expect(atLimit[0]!.segments).toEqual([
      { type: 'same', text: `${'a'.repeat(399)} ` },
      { type: 'del', text: 'x'.repeat(400) },
    ]);
    expect(atLimit[1]!.segments).toEqual([
      { type: 'same', text: `${'a'.repeat(399)} ` },
      { type: 'add', text: 'y'.repeat(400) },
    ]);
  });

  it('计数口径：配对行各计 1 增 1 删，纯行各计 1，same 行一个 same 片段', () => {
    const rows = diffRows(lineDiff(['aa', 'bb', 'cc'], ['aa', 'bb改', 'cc', 'dd']));
    expect(rows).toEqual([
      { kind: 'same', segments: [{ type: 'same', text: 'aa' }], paired: false },
      { kind: 'removed', segments: [{ type: 'same', text: 'bb' }], paired: true },
      {
        kind: 'added',
        segments: [
          { type: 'same', text: 'bb' },
          { type: 'add', text: '改' },
        ],
        paired: true,
      },
      { kind: 'same', segments: [{ type: 'same', text: 'cc' }], paired: false },
      { kind: 'added', segments: [{ type: 'add', text: 'dd' }], paired: false },
    ]);
    expect(rows.filter(row => row.kind === 'added').length).toBe(2);
    expect(rows.filter(row => row.kind === 'removed').length).toBe(1);
  });

  it('片段拼接还原原文行（不变量）', () => {
    const prevLines = ['第一段：去村庄换面包', '第二段：挖矿', '第三段：修桥'];
    const nextLines = ['第一段：去村庄用绿宝石换面包', '第二段：挖铁矿', '新增段'];
    const rows = diffRows(lineDiff(prevLines, nextLines));
    for (const row of rows) {
      const joined = row.segments.map(seg => seg.text).join('');
      if (row.kind === 'removed') expect(prevLines).toContain(joined);
      if (row.kind === 'added') expect(nextLines).toContain(joined);
    }
  });
});

describe('minecraft_notebook 专用卡面解析', () => {
  /** notebook write 入参样本（形状对照后端 build_notebook_spec 的 schema） */
  function notebookArgs(extra: Record<string, unknown> = {}): Record<string, unknown> {
    return { action: 'write', content: '第一行\n第二行改\n新增行', ...extra };
  }
  /** notebook write 回执样本：content=新全文，prev_content=覆盖前全文（后端同批新增） */
  function notebookResult(extra: Record<string, unknown> = {}): Record<string, unknown> {
    return {
      success: true,
      content: '第一行\n第二行改\n新增行',
      prev_content: '第一行\n第二行',
      ...extra,
    };
  }

  it('主路径：渲染行序列（修改行配对 + 行内字符级片段）与增删行计数', () => {
    const s = notebookWriteSummary(notebookArgs(), notebookResult());
    expect(s).toEqual({
      prevContent: '第一行\n第二行',
      newContent: '第一行\n第二行改\n新增行',
      addedCount: 2,
      removedCount: 1,
      rows: [
        { kind: 'same', segments: [{ type: 'same', text: '第一行' }], paired: false },
        { kind: 'removed', segments: [{ type: 'same', text: '第二行' }], paired: true },
        {
          kind: 'added',
          segments: [
            { type: 'same', text: '第二行' },
            { type: 'add', text: '改' },
          ],
          paired: true,
        },
        { kind: 'added', segments: [{ type: 'add', text: '新增行' }], paired: false },
      ],
    });
    expect(notebookChangeSummary(s!)).toBe('+2 −1');
  });

  it('前后一致 → 计数 0/0，头行摘要=无变化', () => {
    const s = notebookWriteSummary(
      notebookArgs({ content: '同样内容' }),
      notebookResult({ content: '同样内容', prev_content: '同样内容' }),
    );
    expect(s!.addedCount).toBe(0);
    expect(s!.removedCount).toBe(0);
    expect(s!.rows).toEqual([
      { kind: 'same', segments: [{ type: 'same', text: '同样内容' }], paired: false },
    ]);
    expect(notebookChangeSummary(s!)).toBe('无变化');
  });

  it('纯删除 → 只显示 −N；content 为空串（清空笔记）照常解析', () => {
    const s = notebookWriteSummary(
      notebookArgs({ content: 'a' }),
      notebookResult({ content: 'a', prev_content: 'a\nb\nc' }),
    );
    expect(notebookChangeSummary(s!)).toBe('−2');
    const cleared = notebookWriteSummary(
      notebookArgs({ content: '' }),
      notebookResult({ content: '', prev_content: '旧内容' }),
    );
    expect(cleared!.removedCount).toBe(1);
    expect(cleared!.addedCount).toBe(0);
  });

  it('缺 prev_content（历史事件）/ action=read / content 缺失 → null 退通用卡面', () => {
    expect(notebookWriteSummary(notebookArgs(), { success: true, content: '新全文' })).toBeNull();
    expect(notebookWriteSummary(notebookArgs({ action: 'read' }), notebookResult())).toBeNull();
    expect(notebookWriteSummary({ action: 'write' }, notebookResult())).toBeNull();
    expect(notebookWriteSummary(null, null)).toBeNull();
  });

  it('isMinecraftNotebookCard：成功 write 卡命中，失败卡与历史事件不进', () => {
    const ok = makeEntry({
      id: '1',
      kind: 'tool',
      tsMs: 1000,
      actor: 'minecraft_notebook',
      text: '',
      detail: { args: notebookArgs(), result: notebookResult() },
    });
    expect(isMinecraftNotebookCard(ok)).toBe(true);
    const failed = makeEntry({
      id: '2',
      kind: 'tool',
      tsMs: 1000,
      actor: 'minecraft_notebook',
      text: '',
      failed: true,
      detail: { args: notebookArgs(), result: notebookResult() },
    });
    expect(isMinecraftNotebookCard(failed)).toBe(false);
    const legacy = makeEntry({
      id: '3',
      kind: 'tool',
      tsMs: 1000,
      actor: 'minecraft_notebook',
      text: '',
      detail: { args: notebookArgs(), result: { success: true, content: '新全文' } },
    });
    expect(isMinecraftNotebookCard(legacy)).toBe(false);
    const bare = makeEntry({
      id: '4',
      kind: 'tool',
      tsMs: 1000,
      actor: 'minecraft_notebook',
      text: '',
    });
    expect(isMinecraftNotebookCard(bare)).toBe(false);
  });

  it('isMinecraftNotebookEntry：仅 tool + minecraft_notebook 命中', () => {
    const tool = makeEntry({
      id: '1',
      kind: 'tool',
      tsMs: 1000,
      actor: 'minecraft_notebook',
      text: '',
    });
    const speech = makeEntry({
      id: '2',
      kind: 'speech',
      tsMs: 1000,
      actor: 'minecraft_notebook',
      text: '',
    });
    expect(isMinecraftNotebookEntry(tool)).toBe(true);
    expect(isMinecraftNotebookEntry(speech)).toBe(false);
  });
});

describe('minecraft_todo 专用卡面解析', () => {
  /** todo 列表条目样本（content + status，status ∈ pending/in_progress/done） */
  function todoItem(content: string, status: string): Record<string, unknown> {
    return { content, status };
  }
  /** todo write 入参样本：todos=新列表（LLM 提交的全量覆盖） */
  function todoArgs(extra: Record<string, unknown> = {}): Record<string, unknown> {
    return {
      action: 'write',
      todos: [todoItem('做石英农场', 'done'), todoItem('挖铁', 'pending')],
      ...extra,
    };
  }
  /** todo write 回执样本：todos=合并递话后的新列表，prev_todos=覆盖前列表（后端同批新增） */
  function todoResult(extra: Record<string, unknown> = {}): Record<string, unknown> {
    return {
      success: true,
      todos: [todoItem('做石英农场', 'done'), todoItem('挖铁', 'pending')],
      prev_todos: [todoItem('做石英农场', 'pending'), todoItem('修桥', 'pending')],
      ...extra,
    };
  }

  it('主路径：状态变化/新增/移除三组齐出', () => {
    const s = todoWriteSummary(todoArgs(), todoResult());
    expect(s!.statusChanges).toEqual([
      { content: '做石英农场', fromLabel: '待办', toLabel: '完成' },
    ]);
    expect(s!.added).toEqual([{ content: '挖铁', status: 'pending' }]);
    expect(s!.removed).toEqual([{ content: '修桥', status: 'pending' }]);
    expect(todoChangeSummary(s!)).toBe('完成 1 · 新增 1 · 移除 1');
  });

  it('改写措辞的条目落成移除+新增一对（trim 后精确匹配，不做模糊匹配）', () => {
    const s = todoWriteSummary(
      todoArgs({ todos: [todoItem('去村庄用绿宝石换面包', 'pending')] }),
      todoResult({ prev_todos: [todoItem('去村庄换面包', 'pending')] }),
    );
    expect(s!.statusChanges).toEqual([]);
    expect(s!.added).toEqual([{ content: '去村庄用绿宝石换面包', status: 'pending' }]);
    expect(s!.removed).toEqual([{ content: '去村庄换面包', status: 'pending' }]);
    expect(todoChangeSummary(s!)).toBe('新增 1 · 移除 1');
  });

  it('前后只差首尾空白的同一条目按同一条配对（匹配键 trim），显示新文档原文', () => {
    const s = todoWriteSummary(
      todoArgs({ todos: [todoItem('挖矿', 'done')] }),
      todoResult({ prev_todos: [todoItem('挖矿 ', 'in_progress')] }),
    );
    expect(s!.statusChanges).toEqual([{ content: '挖矿', fromLabel: '进行中', toLabel: '完成' }]);
    expect(s!.added).toEqual([]);
    expect(s!.removed).toEqual([]);
  });

  it('pending → in_progress 的状态变化按目标状态计"进行中"', () => {
    const s = todoWriteSummary(
      todoArgs({ todos: [todoItem('A', 'in_progress')] }),
      todoResult({ todos: [todoItem('A', 'in_progress')], prev_todos: [todoItem('A', 'pending')] }),
    );
    expect(s!.statusChanges).toEqual([{ content: 'A', fromLabel: '待办', toLabel: '进行中' }]);
    expect(todoChangeSummary(s!)).toBe('进行中 1');
  });

  it('同文本多条按出现次数逐条消费，多余的前文档条目进移除组', () => {
    const s = todoWriteSummary(
      todoArgs({ todos: [todoItem('侦察', 'done')] }),
      todoResult({
        todos: [todoItem('侦察', 'done')],
        prev_todos: [todoItem('侦察', 'pending'), todoItem('侦察', 'done')],
      }),
    );
    expect(s!.statusChanges).toEqual([{ content: '侦察', fromLabel: '待办', toLabel: '完成' }]);
    expect(s!.added).toEqual([]);
    expect(s!.removed).toEqual([{ content: '侦察', status: 'done' }]);
  });

  it('前后一致 → 三组全空，摘要=无变化', () => {
    const items = [todoItem('任务', 'pending')];
    const s = todoWriteSummary(
      todoArgs({ todos: items }),
      todoResult({ todos: items, prev_todos: items }),
    );
    expect(s).toEqual({ statusChanges: [], added: [], removed: [] });
    expect(todoChangeSummary(s!)).toBe('无变化');
  });

  it('缺 prev_todos（历史事件）/ action=read / todos 缺失 → null 退通用卡面', () => {
    expect(todoWriteSummary(todoArgs(), { success: true, todos: [] })).toBeNull();
    expect(todoWriteSummary(todoArgs({ action: 'read' }), todoResult())).toBeNull();
    expect(todoWriteSummary({ action: 'write' }, todoResult())).toBeNull();
    expect(todoWriteSummary(null, null)).toBeNull();
  });

  it('isMinecraftTodoCard：成功 write 卡命中，失败卡与历史事件不进', () => {
    const ok = makeEntry({
      id: '1',
      kind: 'tool',
      tsMs: 1000,
      actor: 'minecraft_todo',
      text: '',
      detail: { args: todoArgs(), result: todoResult() },
    });
    expect(isMinecraftTodoCard(ok)).toBe(true);
    const legacy = makeEntry({
      id: '2',
      kind: 'tool',
      tsMs: 1000,
      actor: 'minecraft_todo',
      text: '',
      detail: { args: todoArgs(), result: { success: true, todos: [] } },
    });
    expect(isMinecraftTodoCard(legacy)).toBe(false);
    const failed = makeEntry({
      id: '3',
      kind: 'tool',
      tsMs: 1000,
      actor: 'minecraft_todo',
      text: '',
      failed: true,
      detail: { args: todoArgs(), result: todoResult() },
    });
    expect(isMinecraftTodoCard(failed)).toBe(false);
  });

  it('isMinecraftTodoEntry：仅 tool + minecraft_todo 命中', () => {
    const tool = makeEntry({
      id: '1',
      kind: 'tool',
      tsMs: 1000,
      actor: 'minecraft_todo',
      text: '',
    });
    const speech = makeEntry({
      id: '2',
      kind: 'speech',
      tsMs: 1000,
      actor: 'minecraft_todo',
      text: '',
    });
    expect(isMinecraftTodoEntry(tool)).toBe(true);
    expect(isMinecraftTodoEntry(speech)).toBe(false);
  });
});

describe('minecraft_rules 专用卡面解析', () => {
  /** rules add 入参样本：rule/durable 由 LLM 给，durable 缺省 true（后端归一化） */
  function rulesAddArgs(extra: Record<string, unknown> = {}): Record<string, unknown> {
    return { action: 'add', rule: '不要拆村民的房子', durable: true, ...extra };
  }
  /** rules add 成功回执样本：id=分配短编号，durable=归一化布尔，尾随 rules_doc 展开 */
  function rulesAddResult(extra: Record<string, unknown> = {}): Record<string, unknown> {
    return { success: true, id: 'P3', durable: true, rules: [], count: 3, limit: 20, ...extra };
  }
  /** rules remove 成功回执样本：removed=被删正文 */
  function rulesRemoveResult(extra: Record<string, unknown> = {}): Record<string, unknown> {
    return { success: true, removed: '不要拆村民的房子', rules: [], count: 2, limit: 20, ...extra };
  }

  it('add：取编号/钉入文本/durable 语义，头行分长期与本场', () => {
    const durable = rulesActionSummary(rulesAddArgs(), rulesAddResult());
    expect(durable).toEqual({
      action: 'add',
      headline: '钉住 P3',
      ruleText: '不要拆村民的房子',
      durableLabel: '长期',
    });
    const session = rulesActionSummary(
      rulesAddArgs({ durable: false }),
      rulesAddResult({ id: 'S1', durable: false }),
    );
    expect(session!.headline).toBe('钉住（本场）S1');
    expect(session!.durableLabel).toBe('仅本场');
  });

  it('add 回执缺 id 或 durable 非布尔（异常形状）→ null', () => {
    expect(rulesActionSummary(rulesAddArgs(), { success: true, rules: [], count: 1 })).toBeNull();
    expect(
      rulesActionSummary(rulesAddArgs(), { success: true, id: 'P1', durable: 'yes' }),
    ).toBeNull();
  });

  it('remove：取被删正文，头行带编号，durable 按编号前缀判', () => {
    const s = rulesActionSummary({ action: 'remove', id: 'P2' }, rulesRemoveResult());
    expect(s).toEqual({
      action: 'remove',
      headline: '解除 P2',
      ruleText: '不要拆村民的房子',
      durableLabel: '长期',
    });
    const session = rulesActionSummary({ action: 'remove', id: 'S2' }, rulesRemoveResult());
    expect(session!.headline).toBe('解除 S2');
    expect(session!.durableLabel).toBe('仅本场');
  });

  it('remove 按内容删除（无编号）→ 头行只有"解除"，durable 语义不渲染', () => {
    const s = rulesActionSummary(
      { action: 'remove', rule: '不要拆村民的房子' },
      rulesRemoveResult(),
    );
    expect(s!.headline).toBe('解除');
    expect(s!.durableLabel).toBe('');
  });

  it('remove 回执缺 removed（失败回执形状）→ null', () => {
    expect(
      rulesActionSummary({ action: 'remove', id: 'P2' }, { success: true, count: 1 }),
    ).toBeNull();
  });

  it('list：头行报条数，无正文', () => {
    const s = rulesActionSummary(
      { action: 'list' },
      { tool: 'rules', rules: [], count: 12, limit: 20 },
    );
    expect(s).toEqual({
      action: 'list',
      headline: '查看了规矩 · 12 条',
      ruleText: '',
      durableLabel: '',
    });
    expect(rulesActionSummary({ action: 'list' }, { tool: 'rules' })).toBeNull();
  });

  it('isMinecraftRulesCard：成功操作卡命中，失败卡与无 detail 不进', () => {
    const ok = makeEntry({
      id: '1',
      kind: 'tool',
      tsMs: 1000,
      actor: 'minecraft_rules',
      text: '',
      detail: { args: rulesAddArgs(), result: rulesAddResult() },
    });
    expect(isMinecraftRulesCard(ok)).toBe(true);
    const failed = makeEntry({
      id: '2',
      kind: 'tool',
      tsMs: 1000,
      actor: 'minecraft_rules',
      text: '',
      failed: true,
      detail: { args: rulesAddArgs(), result: rulesAddResult() },
    });
    expect(isMinecraftRulesCard(failed)).toBe(false);
    const bare = makeEntry({
      id: '3',
      kind: 'tool',
      tsMs: 1000,
      actor: 'minecraft_rules',
      text: '',
    });
    expect(isMinecraftRulesCard(bare)).toBe(false);
  });

  it('isMinecraftRulesEntry：仅 tool + minecraft_rules 命中；事件 actor 取 tool_name 流转', () => {
    const tool = makeEntry({
      id: '1',
      kind: 'tool',
      tsMs: 1000,
      actor: 'minecraft_rules',
      text: '',
    });
    expect(isMinecraftRulesEntry(tool)).toBe(true);
    const entry = toEntry(
      evt('tool.result.minecraft_notebook', {
        tool_name: 'minecraft_notebook',
        status: 'ok',
        caller_source: 'minecraft-react',
      }),
    );
    expect(entry?.actor).toBe('minecraft_notebook');
  });
});

describe('游戏公屏自发言提取（公屏 chat 的 execute 调用判据）', () => {
  /** 公屏 chat 的 execute 入参样本（形状对照后端 plan_public_chat_split_arguments 的判据输入），
   *  goalExtra 覆盖 goal 内字段，argsExtra 覆盖入参顶层字段 */
  function chatArgs(
    goalExtra: Record<string, unknown> = {},
    argsExtra: Record<string, unknown> = {},
  ): Record<string, unknown> {
    return {
      goal: {
        ability: 'maicraft:chat',
        purpose: '在公屏打个招呼',
        parameters: { message: '大家好呀' },
        ...goalExtra,
      },
      ...argsExtra,
    };
  }

  it('isMinecraftExecuteActorName：maicraft/minecraft 两种拼写都命中，其他工具名不命中', () => {
    expect(isMinecraftExecuteActorName('maicraft_execute')).toBe(true);
    expect(isMinecraftExecuteActorName('minecraft_execute')).toBe(true);
    expect(isMinecraftExecuteActorName('maicraft_goal')).toBe(false);
    expect(isMinecraftExecuteActorName('speak')).toBe(false);
    expect(isMinecraftExecuteActorName('')).toBe(false);
  });

  it('公屏命中：返回 parameters.message 的原文', () => {
    expect(publicChatMessageOfExecuteArgs(chatArgs())).toBe('大家好呀');
  });

  it('顶层快捷字段：parameters.message 缺失时兼容 goal.message', () => {
    expect(
      publicChatMessageOfExecuteArgs(chatArgs({ parameters: undefined, message: '顶层快捷句' })),
    ).toBe('顶层快捷句');
  });

  it('带 target（对指定实体说话，不进公屏）排除', () => {
    expect(
      publicChatMessageOfExecuteArgs(chatArgs({ target: { kind: 'player', name: 'Steve' } })),
    ).toBeNull();
  });

  it('/ 开头的游戏命令排除', () => {
    expect(
      publicChatMessageOfExecuteArgs(chatArgs({ parameters: { message: '/tp 100 64 100' } })),
    ).toBeNull();
  });

  it('空白 message 排除；message 非字符串按缺失处理', () => {
    expect(publicChatMessageOfExecuteArgs(chatArgs({ parameters: { message: '   ' } }))).toBeNull();
    expect(publicChatMessageOfExecuteArgs(chatArgs({ parameters: {} }))).toBeNull();
    expect(publicChatMessageOfExecuteArgs(chatArgs({ parameters: { message: 42 } }))).toBeNull();
  });

  it('dry_run=true（预演不下发）排除', () => {
    expect(publicChatMessageOfExecuteArgs(chatArgs({}, { dry_run: true }))).toBeNull();
  });

  it('非 chat ability 排除', () => {
    expect(publicChatMessageOfExecuteArgs(chatArgs({ ability: 'maicraft:obtain' }))).toBeNull();
  });

  it('入参非对象 / goal 缺失返回 null', () => {
    expect(publicChatMessageOfExecuteArgs(null)).toBeNull();
    expect(publicChatMessageOfExecuteArgs('chat')).toBeNull();
    expect(publicChatMessageOfExecuteArgs({})).toBeNull();
  });
});
