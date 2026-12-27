// tool/registry.ts 卡面注册表的测试：条目数据进 → 卡面种类出。
// 覆盖六个专用卡面的 match 判定（actor 命中 / 失败卡排除 / 不可解析退回）与
// 通用回退项；注册表本身的键穷举由 Record<ToolFaceKind, …> 在类型层保证。

import { describe, expect, it } from 'vitest';

import { makeEntry } from '@/utils/liveFeed';
import type { ShowEntry } from '@/utils/liveFeed';
import { TOOL_FACE_FALLBACK, TOOL_FACE_REGISTRY, resolveToolFaceKind } from './registry';

let seq = 0;

/** 构造工具条目（kind='tool'，actor=工具名，detail=原始入参/结果/错误文本） */
function toolEntry(
  actor: string,
  detail: Record<string, unknown> | null,
  extra: Partial<Parameters<typeof makeEntry>[0]> = {},
): ShowEntry {
  seq += 1;
  return makeEntry({
    id: `t${seq}`,
    kind: 'tool',
    tsMs: 1000,
    actor,
    text: '',
    detail,
    ...extra,
  });
}

describe('注册表本体', () => {
  it('每条注册都有 match 判定与卡面组件，通用回退项恒命中', () => {
    const entry = toolEntry('web_search', null);
    for (const face of Object.values(TOOL_FACE_REGISTRY)) {
      expect(typeof face.match).toBe('function');
      expect(face.component).toBeTruthy();
    }
    expect(TOOL_FACE_FALLBACK.match(entry)).toBe(true);
    expect(TOOL_FACE_FALLBACK.component).toBeTruthy();
  });

  it('非 tool 条目与未知工具名都不进专用卡面（落通用回退）', () => {
    const speech = makeEntry({
      id: 's1',
      kind: 'speech',
      tsMs: 1000,
      actor: 'maicraft_execute',
      text: '',
    });
    expect(resolveToolFaceKind(speech)).toBeNull();
    expect(resolveToolFaceKind(toolEntry('web_search', { args: { query: 'x' } }))).toBeNull();
  });
});

describe('minecraft_execute 卡面判定', () => {
  function executeArgs(): Record<string, unknown> {
    return {
      goal: {
        ability: 'maicraft:obtain',
        purpose: '挖 12 层以下的钻石并带回',
        target: { kind: 'position', x: 128, y: -58, z: -240 },
        parameters: { item: 'diamond', count: 5 },
        steps: [{ ability: 'maicraft:descend', purpose: '下到深层' }],
      },
    };
  }

  it('入参可解析出能力/意图/步骤时命中（maicraft/minecraft 两种拼写都算）', () => {
    const detail = { args: executeArgs(), result: null, error_message: '' };
    expect(resolveToolFaceKind(toolEntry('maicraft_execute', detail))).toBe('minecraft_execute');
    expect(resolveToolFaceKind(toolEntry('minecraft_execute', detail))).toBe('minecraft_execute');
  });

  it('失败卡退回通用错误路径', () => {
    const detail = { args: executeArgs(), result: null, error_message: '超时' };
    expect(resolveToolFaceKind(toolEntry('maicraft_execute', detail, { failed: true }))).toBeNull();
  });

  it('入参解析不出任何卡面字段（旧事件）退回通用卡面', () => {
    expect(
      resolveToolFaceKind(toolEntry('maicraft_execute', { args: {}, result: null })),
    ).toBeNull();
    expect(resolveToolFaceKind(toolEntry('maicraft_execute', null))).toBeNull();
  });
});

describe('framework_delegate 卡面判定', () => {
  function delegateDetail(accepted = true): Record<string, unknown> {
    return {
      args: { agent: 'minecraft', instruction: '去村庄换面包' },
      result: { accepted, own_words: '' },
      error_message: '',
    };
  }

  it('指令非空且受理（或排队）时命中', () => {
    expect(resolveToolFaceKind(toolEntry('framework_delegate', delegateDetail()))).toBe(
      'framework_delegate',
    );
    const queued = delegateDetail();
    (queued.result as Record<string, unknown>).queued = true;
    expect(resolveToolFaceKind(toolEntry('framework_delegate', queued))).toBe('framework_delegate');
  });

  it('失败卡、指令缺失、受理态缺失（旧事件）退回通用卡面', () => {
    expect(
      resolveToolFaceKind(toolEntry('framework_delegate', delegateDetail(), { failed: true })),
    ).toBeNull();
    expect(
      resolveToolFaceKind(
        toolEntry('framework_delegate', {
          args: { agent: 'minecraft' },
          result: { accepted: true },
        }),
      ),
    ).toBeNull();
    expect(resolveToolFaceKind(toolEntry('framework_delegate', delegateDetail(false)))).toBeNull();
  });
});

describe('framework_commentary 卡面判定', () => {
  function commentaryDetail(): Record<string, unknown> {
    return {
      args: { summary: '矿区安全', urgency: 'high' },
      result: { accepted: true, spoken: true },
      error_message: '',
    };
  }

  it('摘要非空且受理态可解析时命中；失败卡与缺受理态退回', () => {
    expect(resolveToolFaceKind(toolEntry('framework_commentary', commentaryDetail()))).toBe(
      'framework_commentary',
    );
    expect(
      resolveToolFaceKind(toolEntry('framework_commentary', commentaryDetail(), { failed: true })),
    ).toBeNull();
    expect(
      resolveToolFaceKind(
        toolEntry('framework_commentary', { args: { summary: '矿区安全' }, result: {} }),
      ),
    ).toBeNull();
  });
});

describe('minecraft_notebook 卡面判定', () => {
  function notebookDetail(): Record<string, unknown> {
    return {
      args: { action: 'write', content: '第二行\n第三行' },
      result: { prev_content: '第一行\n第二行' },
      error_message: '',
    };
  }

  it('write 且带 prev 快照时命中；失败卡、非 write、缺快照退回', () => {
    expect(resolveToolFaceKind(toolEntry('minecraft_notebook', notebookDetail()))).toBe(
      'minecraft_notebook',
    );
    expect(
      resolveToolFaceKind(toolEntry('minecraft_notebook', notebookDetail(), { failed: true })),
    ).toBeNull();
    expect(
      resolveToolFaceKind(
        toolEntry('minecraft_notebook', { args: { action: 'read' }, result: {} }),
      ),
    ).toBeNull();
    expect(
      resolveToolFaceKind(
        toolEntry('minecraft_notebook', { args: { action: 'write', content: 'x' }, result: {} }),
      ),
    ).toBeNull();
  });
});

describe('minecraft_todo 卡面判定', () => {
  function todoDetail(): Record<string, unknown> {
    return {
      args: { action: 'write', todos: [{ content: '做农场', status: 'done' }] },
      result: { prev_todos: [{ content: '做农场', status: 'pending' }] },
      error_message: '',
    };
  }

  it('write 且带 prev_todos 快照时命中；失败卡与缺快照退回', () => {
    expect(resolveToolFaceKind(toolEntry('minecraft_todo', todoDetail()))).toBe('minecraft_todo');
    expect(
      resolveToolFaceKind(toolEntry('minecraft_todo', todoDetail(), { failed: true })),
    ).toBeNull();
    expect(
      resolveToolFaceKind(
        toolEntry('minecraft_todo', { args: { action: 'write', todos: [] }, result: {} }),
      ),
    ).toBeNull();
  });
});

describe('minecraft_rules 卡面判定', () => {
  function rulesDetail(): Record<string, unknown> {
    return {
      args: { action: 'add', rule: '不抢村民' },
      result: { id: 'P1', durable: true },
      error_message: '',
    };
  }

  it('可解析出操作回执时命中（add 与 list 都算）', () => {
    expect(resolveToolFaceKind(toolEntry('minecraft_rules', rulesDetail()))).toBe(
      'minecraft_rules',
    );
    expect(
      resolveToolFaceKind(
        toolEntry('minecraft_rules', { args: { action: 'list' }, result: { count: 3 } }),
      ),
    ).toBe('minecraft_rules');
  });

  it('失败卡与解析不出回执（异常形状）退回', () => {
    expect(
      resolveToolFaceKind(toolEntry('minecraft_rules', rulesDetail(), { failed: true })),
    ).toBeNull();
    expect(
      resolveToolFaceKind(toolEntry('minecraft_rules', { args: { action: 'bogus' }, result: {} })),
    ).toBeNull();
  });
});
