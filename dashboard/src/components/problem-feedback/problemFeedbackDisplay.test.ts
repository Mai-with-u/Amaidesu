// problemFeedbackDisplay.ts 展示纯函数的单元测试
//
// 覆盖：证据按种类分组与分块顺序、未知种类兜底进「其它证据」、类型标签
// 文案与颜色、各证据种类的行格式化（任务原话 / 目标 / 位置 / 环境）。

import { describe, expect, it } from 'vitest';
import {
  closeReasonLabel,
  deliveryChannelLabel,
  environmentRows,
  evidenceSectionTitle,
  githubIssueDeliveryView,
  goalPurposeLine,
  groupEvidence,
  isResolved,
  isUnknownEvidence,
  kindLabel,
  kindTagType,
  latestDeliveryByChannel,
  maigoGroupDeliveryView,
  selfStateLine,
  statusLabel,
  taskInstructionLines,
} from './problemFeedbackDisplay';
import type { ProblemFeedbackDelivery, ProblemFeedbackEvidence } from '@/types/problemFeedback';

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

/** 造一行推送结果（只给关心的字段，其余填合法默认值） */
function delivery(overrides: Partial<ProblemFeedbackDelivery>): ProblemFeedbackDelivery {
  return {
    channel: 'maigo_group',
    success: true,
    error: '',
    issue_url: '',
    created_at_ms: 1_706_745_600_000,
    ...overrides,
  };
}

describe('问题反馈推送渠道标签', () => {
  it('maigo_group 显示为「开发群」、github_issue 显示为「GitHub issue」', () => {
    expect(deliveryChannelLabel('maigo_group')).toBe('开发群');
    expect(deliveryChannelLabel('github_issue')).toBe('GitHub issue');
  });
});

describe('开发群行状态', () => {
  it('没有结果行 → 「没推过」带重发按钮', () => {
    const view = maigoGroupDeliveryView(undefined);
    expect(view.text).toBe('没推过');
    expect(view.action).toBe('redeliver');
    expect(view.isError).toBe(false);
    expect(view.timeText).toBe('');
  });

  it('最新一次推成 → 「已推送到开发群 · 时刻」，无按钮', () => {
    const view = maigoGroupDeliveryView(delivery({ success: true }));
    expect(view.text).toBe('已推送到开发群');
    expect(view.timeText).toContain('2024');
    expect(view.action).toBe('none');
    expect(view.isError).toBe(false);
  });

  it('最新一次没推成 → 「没推成：原因 · 时刻」，带重发按钮，错误色', () => {
    const view = maigoGroupDeliveryView(delivery({ success: false, error: '频道没配上' }));
    expect(view.text).toBe('没推成：频道没配上');
    expect(view.action).toBe('redeliver');
    expect(view.isError).toBe(true);
    expect(view.timeText).not.toBe('');
  });

  it('失败但原因没记下 → 显示兜底文案', () => {
    const view = maigoGroupDeliveryView(delivery({ success: false, error: '' }));
    expect(view.text).toBe('没推成：原因没记下');
  });
});

describe('GitHub issue 行状态', () => {
  it('没有结果行 → 「还没起草」带起草按钮', () => {
    const view = githubIssueDeliveryView(undefined);
    expect(view.text).toBe('还没起草');
    expect(view.action).toBe('draft');
  });

  it('最新一次没创建成 → 「没创建成功：原因」带起草按钮，错误色', () => {
    const view = githubIssueDeliveryView(
      delivery({ channel: 'github_issue', success: false, error: 'gh 没装' }),
    );
    expect(view.text).toBe('没创建成功：gh 没装');
    expect(view.action).toBe('draft');
    expect(view.isError).toBe(true);
  });

  it('最新一次推成 → 无文案，给 issue 地址做链接，无按钮', () => {
    const view = githubIssueDeliveryView(
      delivery({
        channel: 'github_issue',
        success: true,
        issue_url: 'https://github.com/o/r/issues/1',
      }),
    );
    expect(view.text).toBe('');
    expect(view.issueUrl).toBe('https://github.com/o/r/issues/1');
    expect(view.action).toBe('none');
  });
});

describe('每渠道最新结果', () => {
  it('按发生先后取每个渠道的最后一行', () => {
    const latest = latestDeliveryByChannel([
      delivery({ channel: 'maigo_group', success: false, error: '第一次没推成' }),
      delivery({ channel: 'github_issue', success: true, issue_url: 'https://x/1' }),
      delivery({ channel: 'maigo_group', success: true }),
    ]);
    expect(latest.maigo_group?.success).toBe(true);
    expect(latest.github_issue?.issue_url).toBe('https://x/1');
  });
});

describe('解决状态与关闭原因标签', () => {
  it('open 显示为「待处理」、closed 显示为「已解决」（无原因时的默认标签）', () => {
    expect(statusLabel('open')).toBe('待处理');
    expect(statusLabel('closed')).toBe('已解决');
  });

  it('关闭原因三值的页面文案', () => {
    expect(closeReasonLabel('resolved')).toBe('已解决');
    expect(closeReasonLabel('duplicate')).toBe('与另一条重复');
    expect(closeReasonLabel('not_planned')).toBe('不打算修');
  });

  it('行样式：closed 判定为已解决，open 不是', () => {
    expect(isResolved('closed')).toBe(true);
    expect(isResolved('open')).toBe(false);
  });
});
