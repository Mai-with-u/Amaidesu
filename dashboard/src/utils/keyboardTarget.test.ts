// keyboardTarget.ts 共享焦点判定单测（node 环境，构造假事件对象）
import { describe, expect, it } from 'vitest';
import { isEditableTarget } from './keyboardTarget';

function eventWith(target: Partial<HTMLElement> | null): KeyboardEvent {
  return { target } as unknown as KeyboardEvent;
}

describe('键盘监听的输入焦点判定', () => {
  it('输入框/文本域/下拉/可编辑元素 = 让路', () => {
    expect(isEditableTarget(eventWith({ isContentEditable: false, tagName: 'INPUT' }))).toBe(true);
    expect(isEditableTarget(eventWith({ isContentEditable: false, tagName: 'TEXTAREA' }))).toBe(
      true,
    );
    expect(isEditableTarget(eventWith({ isContentEditable: false, tagName: 'SELECT' }))).toBe(true);
    expect(isEditableTarget(eventWith({ isContentEditable: true, tagName: 'DIV' }))).toBe(true);
  });

  it('普通元素与无目标 = 不让路', () => {
    expect(isEditableTarget(eventWith({ isContentEditable: false, tagName: 'BUTTON' }))).toBe(
      false,
    );
    expect(isEditableTarget(eventWith({ isContentEditable: false, tagName: 'DIV' }))).toBe(false);
    expect(isEditableTarget(eventWith(null))).toBe(false);
  });
});
