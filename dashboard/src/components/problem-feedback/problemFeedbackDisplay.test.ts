// problemFeedbackDisplay.ts 展示纯函数的单元测试
//
// 覆盖：证据按种类分组与分块顺序、未知种类兜底进「其它证据」、类型标签
// 文案与颜色、各证据种类的行格式化（任务原话 / 目标 / 位置 / 环境）。

import { describe, expect, it } from 'vitest';
import {
  environmentRows,
  evidenceSectionTitle,
  goalPurposeLine,
  groupEvidence,
  isUnknownEvidence,
  kindLabel,
  kindTagType,
  selfStateLine,
  taskInstructionLines,
} from './problemFeedbackDisplay';
import type { ProblemFeedbackEvidence } from '@/types/problemFeedback';

function evidence(overrides: Record<string, unknown>): ProblemFeedbackEvidence {
  return overrides as unknown as ProblemFeedbackEvidence;
}

describe('类型标签', () => {
  it('blocked 显示为「想做但做不成」、unexpected 显示为「表现不对劲」', () => {
    expect(kindLabel('blocked')).toBe('想做但做不成');
    expect(kindLabel('unexpected')).toBe('表现不对劲');
  });

  it('标签颜色：blocked 是 danger、unexpected 是 warning', () => {
    expect(kindTagType('blocked')).toBe('danger');
    expect(kindTagType('unexpected')).toBe('warning');
  });
});

describe('证据分块', () => {
  it('按固定顺序分块：环境在前、画面最后，块内保持原顺序', () => {
    const sections = groupEvidence([
      evidence({ type: 'tool_receipt', tool: 'a', at_ms: 2 }),
      evidence({ type: 'environment', amaidesu: 'x', maicraft: 'y', at_ms: 1 }),
      evidence({ type: 'tool_receipt', tool: 'b', at_ms: 1 }),
      evidence({ type: 'snapshot', path: '/p', width: 1, height: 1, at_ms: 3 }),
    ]);
    expect(sections.map(section => section.type)).toEqual([
      'environment',
      'tool_receipt',
      'snapshot',
    ]);
    // 块内顺序不被分块打乱（回执要按调用顺序读）
    const receipts = sections.find(section => section.type === 'tool_receipt');
    expect(receipts?.items.map(item => (item as { tool: string }).tool)).toEqual(['a', 'b']);
  });

  it('没有证据时返回空数组（详情区不渲染块）', () => {
    expect(groupEvidence([])).toEqual([]);
  });

  it('不认识的种类原样并进「其它证据」块，排在最后', () => {
    const sections = groupEvidence([
      evidence({ type: 'clip_ref', clip_id: 7 }),
      evidence({ type: 'environment', amaidesu: 'x', maicraft: 'y', at_ms: 1 }),
    ]);
    expect(sections.map(section => section.type)).toEqual(['environment', 'unknown']);
    const unknown = sections.find(section => section.type === 'unknown');
    expect(unknown?.items[0]).toEqual({ type: 'clip_ref', clip_id: 7 });
    expect(unknown?.title).toBe('其它证据');
  });

  it('isUnknownEvidence：六种认识的种类之外都算未知', () => {
    expect(isUnknownEvidence(evidence({ type: 'environment' }))).toBe(false);
    expect(isUnknownEvidence(evidence({ type: 'snapshot' }))).toBe(false);
    expect(isUnknownEvidence(evidence({ type: 'clip_ref' }))).toBe(true);
  });
});

describe('块标题', () => {
  it('六种认识种类有中文标题，未知种类是「其它证据」', () => {
    expect(evidenceSectionTitle('environment')).toBe('运行环境');
    expect(evidenceSectionTitle('task_instruction')).toBe('当时的任务');
    expect(evidenceSectionTitle('goal_purpose')).toBe('近期目标');
    expect(evidenceSectionTitle('self_state')).toBe('她的位置');
    expect(evidenceSectionTitle('tool_receipt')).toBe('工具回执');
    expect(evidenceSectionTitle('snapshot')).toBe('画面');
    expect(evidenceSectionTitle('clip_ref')).toBe('其它证据');
  });
});

describe('行格式化', () => {
  it('环境块：两边版本标识各一行，空值给说明文字', () => {
    expect(
      environmentRows({
        type: 'environment',
        amaidesu: 'v2.3.0+abc',
        maicraft: '0.9.2+def',
        at_ms: 1,
      }),
    ).toEqual([
      { label: 'Amaidesu', value: 'v2.3.0+abc' },
      { label: '游戏 Mod（MaiCraft）', value: '0.9.2+def' },
    ]);
    expect(
      environmentRows({ type: 'environment', amaidesu: 'x', maicraft: '', at_ms: 1 })[1],
    ).toEqual({
      label: '游戏 Mod（MaiCraft）',
      value: '（游戏 Mod 没连上，没读到）',
    });
  });

  it('当时的任务块：带任务号显示任务号，自主领航给说明文字', () => {
    expect(
      taskInstructionLines({ type: 'task_instruction', text: '去拿水桶', task_id: 'deleg_1' }),
    ).toEqual(['去拿水桶', '任务号：deleg_1']);
    expect(
      taskInstructionLines({ type: 'task_instruction', text: '去拿水桶', task_id: null }),
    ).toEqual(['去拿水桶', '自主领航（没有委派任务号）']);
  });

  it('近期目标块：编号 + 目的，状态没报时不带括号', () => {
    expect(
      goalPurposeLine({
        type: 'goal_purpose',
        goal_id: 41,
        purpose: '补水',
        status: 'in_progress',
        at_ms: 1,
      }),
    ).toBe('#41 补水（in_progress）');
    expect(
      goalPurposeLine({ type: 'goal_purpose', goal_id: 42, purpose: '补货', status: '', at_ms: 1 }),
    ).toBe('#42 补货');
  });

  it('她的位置块：坐标、维度、主手；空手或没报给说明文字', () => {
    expect(
      selfStateLine({
        type: 'self_state',
        x: 1284.5,
        y: 72,
        z: -356.25,
        dimension: 'overworld',
        held_item: 'cooked_cod',
        at_ms: 1,
      }),
    ).toBe('坐标 (1284.5, 72, -356.25) · 维度 overworld · 主手 cooked_cod');
    expect(
      selfStateLine({
        type: 'self_state',
        x: 1,
        y: 2,
        z: 3,
        dimension: 'the_nether',
        held_item: null,
        at_ms: 1,
      }),
    ).toBe('坐标 (1, 2, 3) · 维度 the_nether · 主手空手或没读到');
  });
});
