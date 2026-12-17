// toolPills.ts 工具入参展示格式化的测试

import { describe, expect, it } from 'vitest';

import { summarizeToolArgs, toolArgPills } from './toolPills';

describe('summarizeToolArgs / toolArgPills', () => {
  it('紧凑摘要 key="value" 逗号连接，字符串带引号', () => {
    expect(summarizeToolArgs({ text: '你好', n: 2 })).toBe('text="你好", n=2');
  });

  it('对象值压 JSON 片段', () => {
    expect(summarizeToolArgs({ opts: { a: 1 } })).toBe('opts={"a":1}');
  });

  it('字符串值超 48 字截断补省略号', () => {
    const text = summarizeToolArgs({ long: 'x'.repeat(60) });
    expect(text).toBe(`long="${'x'.repeat(48)}…"`);
  });

  it('总长超 200 截断补省略号（单值先按 48 字截断，需多键堆过阈值）', () => {
    const args: Record<string, string> = {};
    for (let i = 0; i < 10; i += 1) args[`k${i}`] = 'x'.repeat(60);
    const text = summarizeToolArgs(args);
    expect(text.length).toBe(201);
    expect(text.endsWith('…')).toBe(true);
  });

  it('非对象入参回空串', () => {
    expect(summarizeToolArgs('text')).toBe('');
    expect(summarizeToolArgs(null)).toBe('');
  });

  it('药丸上限 6 枚，超出合并为计数药丸', () => {
    const args = { a: 1, b: 2, c: 3, d: 4, e: 5, f: 6, g: 7, h: 8 };
    const pills = toolArgPills(args);
    expect(pills).toHaveLength(7);
    expect(pills[6]).toEqual({ key: '+2', value: '其余参数见折叠面板' });
  });

  it('6 枚以内不产生计数药丸；非对象入参无药丸', () => {
    expect(toolArgPills({ a: 1 })).toEqual([{ key: 'a', value: '1' }]);
    expect(toolArgPills('text')).toEqual([]);
  });
});
