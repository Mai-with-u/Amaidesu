// agentMemo.ts 的测试：事件流里哪些条目算"文档变了"，以及工作笔记展示层解析
// （括号小节、新增行标记、坐标提取与切块、关键词筛行）。
//
// 覆盖：三工具计数、非 tool.result 事件不计、其它工具不计、缺 tool_name 安全跳过、
// 空事件流为 0（面板据计数变化触发定向刷新）。

import { describe, expect, it } from 'vitest';

import {
  MEMO_TOOL_NAMES,
  countMemoToolResults,
  findCoordinates,
  lineMatchesFilter,
  markNewLines,
  parseNotebookLines,
  splitCoordinateSegments,
} from './agentMemo';

function evt(type: string, toolName?: string) {
  return { type, data: toolName === undefined ? null : { tool_name: toolName } };
}

describe('countMemoToolResults', () => {
  it('三种 minecraft 记忆工具各计一次', () => {
    expect(MEMO_TOOL_NAMES.size).toBe(3);
    const events = [
      evt('tool.result.minecraft_placeholder', 'minecraft_notebook'),
      evt('tool.result.minecraft_placeholder', 'minecraft_todo'),
      evt('tool.result.minecraft_placeholder', 'minecraft_report'),
    ];
    expect(countMemoToolResults(events)).toBe(3);
  });

  it('其它工具与其它工具结果族不计入', () => {
    expect(
      countMemoToolResults([
        evt('tool.result.x', 'streamer_reply'),
        evt('tool.result.x', 'minecraft_build'),
        evt('tool.health.x', 'minecraft_notebook'),
        evt('streamer.speech', 'minecraft_notebook'),
      ]),
    ).toBe(0);
  });

  it('缺 tool_name 或 data 为空的条目安全跳过', () => {
    expect(
      countMemoToolResults([evt('tool.result.x'), { type: 'tool.result.y', data: null }]),
    ).toBe(0);
  });

  it('只数增量：多次同名工具累加，空事件流为 0', () => {
    const events = [evt('tool.result.a', 'minecraft_todo'), evt('tool.result.b', 'minecraft_todo')];
    expect(countMemoToolResults(events)).toBe(2);
    expect(countMemoToolResults([])).toBe(0);
  });
});

describe('parseNotebookLines', () => {
  it('全角与半角括号头都拆成小节标题，头行剩余文字进 rest', () => {
    const lines = parseNotebookLines('【星顶计划】牌 -341,66,77\n[紫水塔图] 四条路线都不通');
    expect(lines[0]).toEqual({
      raw: '【星顶计划】牌 -341,66,77',
      sectionTitle: '星顶计划',
      rest: '牌 -341,66,77',
    });
    expect(lines[1]).toEqual({
      raw: '[紫水塔图] 四条路线都不通',
      sectionTitle: '紫水塔图',
      rest: '四条路线都不通',
    });
  });

  it('没有括号头的行原样保留，不丢内容', () => {
    const lines = parseNotebookLines('-359,65,42 已 remember\n普通一行');
    expect(lines[0]).toEqual({
      raw: '-359,65,42 已 remember',
      sectionTitle: null,
      rest: '-359,65,42 已 remember',
    });
    expect(lines[1]).toEqual({ raw: '普通一行', sectionTitle: null, rest: '普通一行' });
  });

  it('空笔记拆出一行空行视图', () => {
    expect(parseNotebookLines('')).toEqual([{ raw: '', sectionTitle: null, rest: '' }]);
  });
});

describe('markNewLines', () => {
  it('相对上一份快照标出新增行，未变行不标', () => {
    const prev = ['【A2 给盐】-862,-56,66', '合成器已就绪'];
    const next = ['【A2 给盐】-862,-56,66', '合成器已就绪', '新增的结论一行'];
    expect(markNewLines(prev, next)).toEqual([false, false, true]);
  });

  it('首份快照无前份可比：所有行都算新', () => {
    expect(markNewLines([], ['一行'])).toEqual([true]);
  });

  it('被删掉的行下次重写回来时重新标新', () => {
    const first = ['甲', '乙'];
    const rewritten = ['甲'];
    expect(markNewLines(first, rewritten)).toEqual([false]);
    expect(markNewLines(rewritten, ['甲', '乙'])).toEqual([false, true]);
  });
});

describe('findCoordinates', () => {
  it('识别负数坐标三元组，空白被压成紧凑形式', () => {
    const matches = findCoordinates('灯塔 -359, 65, 42 已记；牌 -341,66,77');
    expect(matches.map(m => m.text)).toEqual(['-359,65,42', '-341,66,77']);
    expect(matches[0]).toMatchObject({ start: 3, end: 15 });
  });

  it('日期与普通数字不成三元组的不误报', () => {
    expect(findCoordinates('2026-12-01 记于第 3 行')).toEqual([]);
  });
});

describe('splitCoordinateSegments', () => {
  it('坐标切成可点块，其余文字原样保留', () => {
    const segments = splitCoordinateSegments('家在 -120,64,30 附近');
    expect(segments).toEqual([
      { kind: 'text', text: '家在 ', start: 0 },
      { kind: 'coord', text: '-120,64,30', start: 3 },
      { kind: 'text', text: ' 附近', start: 13 },
    ]);
  });

  it('没有坐标的行返回单段原文', () => {
    expect(splitCoordinateSegments('普通一行')).toEqual([
      { kind: 'text', text: '普通一行', start: 0 },
    ]);
  });
});

describe('lineMatchesFilter', () => {
  it('空词全命中，非空词大小写不敏感子串匹配', () => {
    expect(lineMatchesFilter('石磨 -350,70,39', '')).toBe(true);
    expect(lineMatchesFilter('石磨 -350,70,39', '石磨')).toBe(true);
    expect(lineMatchesFilter('design 完工', 'DESIGN')).toBe(true);
    expect(lineMatchesFilter('石磨 -350,70,39', '水塔')).toBe(false);
  });
});
