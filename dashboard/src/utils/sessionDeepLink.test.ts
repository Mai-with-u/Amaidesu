import { describe, expect, it } from 'vitest';
import { parseSessionDeepLink } from './sessionDeepLink';

describe('parseSessionDeepLink', () => {
  it('一个主键', () => {
    expect(parseSessionDeepLink('42')).toEqual([42]);
  });

  it('逗号分隔的多个主键，容忍空白', () => {
    expect(parseSessionDeepLink('42, 7 ,15')).toEqual([42, 7, 15]);
  });

  it('没有参数、空串、只有分隔符都返回空数组', () => {
    expect(parseSessionDeepLink(undefined)).toEqual([]);
    expect(parseSessionDeepLink('')).toEqual([]);
    expect(parseSessionDeepLink(',')).toEqual([]);
  });

  it('非正整数一律丢弃：零、负数、小数、文字、NaN', () => {
    expect(parseSessionDeepLink('0,-1,1.5,abc,NaN,3')).toEqual([3]);
  });
});
