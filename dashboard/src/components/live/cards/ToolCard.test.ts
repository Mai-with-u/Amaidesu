// @vitest-environment happy-dom
// ToolCard 分发器挂载测试：条目数据进 → 正确卡面出。
// 六个专用卡面各验证一次「特征数据 → 卡面特征 DOM」，再验证通用回退（未知工具、
// 失败卡）、compact 口径与头行骨架；卡面内部的取值细节在 liveTools.test.ts 覆盖。

import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';

import { makeEntry } from '@/utils/liveFeed';
import type { ShowEntry } from '@/utils/liveFeed';
import { TIMELINE_CARD_HOST, type TimelineCardHost } from './context';
import ToolCard from './ToolCard.vue';

let seq = 0;

function toolEntry(
  actor: string,
  detail: Record<string, unknown>,
  extra: Partial<Parameters<typeof makeEntry>[0]> = {},
): ShowEntry {
  seq += 1;
  return makeEntry({
    id: `t${seq}`,
    kind: 'tool',
    tsMs: 3_600_000, // 01:00:00，时间戳断言用
    actor,
    text: '',
    detail,
    ...extra,
  });
}

/** 卡片宿主上下文桩：分发链只消费 compact / isRoundClickable / onRowClick */
function mountCard(entry: ShowEntry, compact = false) {
  const host = {
    compact,
    isRoundClickable: () => false,
    onRowClick: () => {},
  } as unknown as TimelineCardHost;
  return mount(ToolCard, {
    props: { entry, nowMs: 3_600_000 },
    global: { provide: { [TIMELINE_CARD_HOST as symbol]: host } },
  });
}

describe('ToolCard 卡面分发', () => {
  it('maicraft_execute 条目进专用卡面：意图/步骤/完成总结渲染，不落通用与派活形态', () => {
    const entry = toolEntry('maicraft_execute', {
      args: {
        goal: {
          ability: 'maicraft:obtain',
          purpose: '挖 12 层以下的钻石并带回',
          steps: [{ ability: 'maicraft:descend', purpose: '下到深层' }],
        },
      },
      result: { ok: true, data: { state: 'finished', result: { summary: '钻石已入箱' } } },
      error_message: '',
    });
    const w = mountCard(entry);
    expect(w.find('.exec-body').exists()).toBe(true);
    expect(w.text()).toContain('挖 12 层以下的钻石并带回');
    expect(w.text()).toContain('钻石已入箱');
    expect(w.text()).toContain('完成');
    expect(w.find('.delegate-body').exists()).toBe(false);
    expect(w.find('.act-args').exists()).toBe(false);
  });

  it('framework_delegate 条目进专用卡面：指令行与目标 Agent 徽标，默认徽标被专用徽标替换', () => {
    const entry = toolEntry(
      'framework_delegate',
      {
        args: { agent: 'minecraft', instruction: '去村庄换面包' },
        result: { accepted: true, own_words: '' },
        error_message: '',
      },
      { source: 'planner-react' },
    );
    const w = mountCard(entry);
    expect(w.find('.delegate-body').exists()).toBe(true);
    expect(w.text()).toContain('去村庄换面包');
    const source = w.find('.act-source.is-delegate-target');
    expect(source.exists()).toBe(true);
    expect(source.text()).toContain('→ minecraft');
    // 专用状态徽标替换默认"成功"徽标
    expect(w.find('.act-badge').text()).toBe('已受理');
    expect(w.find('.exec-body').exists()).toBe(false);
  });

  it('framework_commentary 条目进专用卡面：摘要全文与急标记', () => {
    const entry = toolEntry('framework_commentary', {
      args: { summary: '矿区外围安全', urgency: 'high' },
      result: { accepted: true, spoken: true },
      error_message: '',
    });
    const w = mountCard(entry);
    expect(w.find('.commentary-body').exists()).toBe(true);
    expect(w.text()).toContain('矿区外围安全');
    expect(w.text()).toContain('急');
  });

  it('framework_commentary 条目推测非空：摘要下渲染带"推测"标记的推测段', () => {
    const entry = toolEntry('framework_commentary', {
      args: { summary: '矿区外围安全', speculation: '怀疑附近的塌方声来自矿道' },
      result: { accepted: true, spoken: false },
      error_message: '',
    });
    const w = mountCard(entry);
    const block = w.find('.commentary-speculation');
    expect(block.exists()).toBe(true);
    expect(block.text()).toContain('推测');
    expect(block.text()).toContain('怀疑附近的塌方声来自矿道');
  });

  it('framework_commentary 条目推测未填/旧事件缺键：不渲染推测段', () => {
    const entry = toolEntry('framework_commentary', {
      args: { summary: '矿区外围安全' },
      result: { accepted: true, spoken: true },
      error_message: '',
    });
    const w = mountCard(entry);
    expect(w.find('.commentary-speculation').exists()).toBe(false);
  });

  it('minecraft_notebook 条目进专用卡面：行 diff 呈现增删行', () => {
    const entry = toolEntry('minecraft_notebook', {
      args: { action: 'write', content: '第二行\n第三行' },
      result: { prev_content: '第一行\n第二行' },
      error_message: '',
    });
    const w = mountCard(entry);
    expect(w.find('.notebook-diff').exists()).toBe(true);
    expect(w.text()).toContain('第三行');
    expect(w.find('.diff-line.is-added').exists()).toBe(true);
    expect(w.find('.diff-line.is-removed').exists()).toBe(true);
    expect(w.text()).toContain('+');
    expect(w.text()).toContain('−');
  });

  it('minecraft_todo 条目进专用卡面：条目级 diff 呈现状态变化', () => {
    const entry = toolEntry('minecraft_todo', {
      args: { action: 'write', todos: [{ content: '做石英农场', status: 'done' }] },
      result: { prev_todos: [{ content: '做石英农场', status: 'pending' }] },
      error_message: '',
    });
    const w = mountCard(entry);
    expect(w.find('.todo-diff').exists()).toBe(true);
    expect(w.text()).toContain('做石英农场');
    expect(w.text()).toContain('待办 → 完成');
  });

  it('minecraft_rules 条目进专用卡面：钉住摘要与规矩全文', () => {
    const entry = toolEntry('minecraft_rules', {
      args: { action: 'add', rule: '不抢村民的作物' },
      result: { id: 'P1', durable: true },
      error_message: '',
    });
    const w = mountCard(entry);
    expect(w.find('.rules-line').exists()).toBe(true);
    expect(w.text()).toContain('钉住 P1');
    expect(w.text()).toContain('不抢村民的作物');
  });

  it('未知工具落通用卡面：参数药丸与默认徽标，无任何专用正文', () => {
    const entry = toolEntry(
      'web_search',
      {
        args: { query: '钻石分布' },
        result: { ok: true },
        error_message: '',
      },
      {
        badge: '成功',
        source: 'planner-react',
        // 药丸是条目上的现成字段（liveFeed.fromToolResult 产出），不是 detail 的派生
        argPills: [{ key: 'query', value: '钻石分布' }],
      },
    );
    const w = mountCard(entry);
    expect(w.find('.arg-pill').exists()).toBe(true);
    expect(w.find('.act-badge').text()).toBe('成功');
    expect(w.find('.exec-body').exists()).toBe(false);
    expect(w.find('.delegate-body').exists()).toBe(false);
    expect(w.find('.commentary-body').exists()).toBe(false);
    expect(w.find('.workdoc-body').exists()).toBe(false);
  });

  it('失败卡走通用错误路径：失败徽标 + 错误文本正文，无专用卡面', () => {
    const entry = toolEntry(
      'framework_delegate',
      {
        args: { agent: 'minecraft', instruction: '去村庄换面包' },
        result: null,
        error_message: '执行超时',
      },
      {
        badge: '失败',
        failed: true,
        // note 同为条目现成字段（fromToolResult：失败卡写错误文本）
        note: '执行超时',
      },
    );
    const w = mountCard(entry);
    expect(w.find('.delegate-body').exists()).toBe(false);
    expect(w.find('.act-badge').text()).toBe('失败');
    expect(w.find('.act-note').text()).toBe('执行超时');
  });

  it('头行骨架一致：种类标签、工具名、载荷入口与时间戳都在', () => {
    const entry = toolEntry('web_search', {
      args: { query: 'x' },
      result: { ok: true },
      error_message: '',
    });
    const w = mountCard(entry);
    expect(w.find('.act-kind').text()).toBe('工具调用');
    expect(w.find('.act-tool').text()).toBe('web_search');
    expect(w.find('.payload-toggle').exists()).toBe(true);
    // 时间戳按本地时区渲染，这里只断言 HH:MM:SS 形态（格式化本身由 utils 测试覆盖）
    expect(w.find('time.stamp').text()).toMatch(/^\d{2}:\d{2}:\d{2}$/);
  });

  it('compact（观众视角）不渲染工作文档正文与头行摘要', () => {
    const entry = toolEntry('minecraft_todo', {
      args: { action: 'write', todos: [{ content: '做石英农场', status: 'done' }] },
      result: { prev_todos: [{ content: '做石英农场', status: 'pending' }] },
      error_message: '',
    });
    const w = mountCard(entry, true);
    expect(w.find('.todo-diff').exists()).toBe(false);
    expect(w.find('.workdoc-summary').exists()).toBe(false);
  });
});
