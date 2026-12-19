// playerShortcuts 纯函数测试：按键→动作判定与 K/L 播放控制状态机

import { describe, expect, it } from 'vitest';
import {
  advanceShuttle,
  initialShuttleState,
  resolvePlayerShortcut,
  type ShuttleState,
} from './playerShortcuts';

function key(
  key: string,
  shiftKey = false,
  modifiers: { ctrlKey?: boolean; metaKey?: boolean; altKey?: boolean } = {},
): { code: string; key: string; shiftKey: boolean } & typeof modifiers {
  return { code: key === ' ' ? 'Space' : key, key, shiftKey, ...modifiers };
}

describe('resolvePlayerShortcut 按键→动作判定', () => {
  it('空格、方向键、方括号、I/O 映射到对应动作', () => {
    expect(resolvePlayerShortcut(key(' '))).toBe('play-pause');
    expect(resolvePlayerShortcut(key('ArrowLeft'))).toBe('frame-back');
    expect(resolvePlayerShortcut(key('ArrowRight'))).toBe('frame-forward');
    expect(resolvePlayerShortcut(key('['))).toBe('rate-down');
    expect(resolvePlayerShortcut(key(']'))).toBe('rate-up');
    expect(resolvePlayerShortcut(key('i'))).toBe('mark-in');
    expect(resolvePlayerShortcut(key('O'))).toBe('mark-out');
  });

  it('方向键的 Shift 组合仍是逐帧动作（帧数由组件按 shiftKey 取）', () => {
    expect(resolvePlayerShortcut(key('ArrowLeft', true))).toBe('frame-back');
    expect(resolvePlayerShortcut(key('ArrowRight', true))).toBe('frame-forward');
  });

  it('K/L 映射到播放控制（大小写均可）', () => {
    expect(resolvePlayerShortcut(key('K'))).toBe('shuttle-stop');
    expect(resolvePlayerShortcut(key('l'))).toBe('shuttle-forward');
  });

  it('J、逗号/句号不绑定任何动作，未知键返回 null', () => {
    expect(resolvePlayerShortcut(key('j'))).toBeNull();
    expect(resolvePlayerShortcut(key(','))).toBeNull();
    expect(resolvePlayerShortcut(key('.'))).toBeNull();
    expect(resolvePlayerShortcut(key('a'))).toBeNull();
  });

  it('带 Ctrl/Meta/Alt 的组合键返回 null：让给页面快捷键与浏览器（Shift 保留）', () => {
    // Ctrl+K 是切片页的拆分快捷键，播放器不得同时执行 K=暂停
    expect(resolvePlayerShortcut(key('k', false, { ctrlKey: true }))).toBeNull();
    // Ctrl+L 是浏览器地址栏
    expect(resolvePlayerShortcut(key('l', false, { ctrlKey: true }))).toBeNull();
    // Ctrl+空格 是输入法切换
    expect(resolvePlayerShortcut(key(' ', false, { ctrlKey: true }))).toBeNull();
    // Alt+← 是浏览器后退
    expect(resolvePlayerShortcut(key('ArrowLeft', false, { altKey: true }))).toBeNull();
    expect(resolvePlayerShortcut(key('l', false, { metaKey: true }))).toBeNull();
  });
});

describe('advanceShuttle K/L 状态机', () => {
  const stopped = initialShuttleState();

  function press(state: ShuttleState, ...keys: ('k' | 'l')[]): ShuttleState {
    return keys.reduce(advanceShuttle, state);
  }

  it('停机中按 L 进入正向 1 倍，连按速度翻倍并封顶 8 倍', () => {
    expect(press(stopped, 'l')).toEqual({ mode: 'forward', speed: 1 });
    expect(press(stopped, 'l', 'l')).toEqual({ mode: 'forward', speed: 2 });
    expect(press(stopped, 'l', 'l', 'l')).toEqual({ mode: 'forward', speed: 4 });
    expect(press(stopped, 'l', 'l', 'l', 'l')).toEqual({ mode: 'forward', speed: 8 });
    // 已封顶后再按不再升速
    expect(press(stopped, 'l', 'l', 'l', 'l', 'l')).toEqual({ mode: 'forward', speed: 8 });
  });

  it('K 停机并把速度恢复为常规倍速', () => {
    expect(press(press(stopped, 'l', 'l', 'l'), 'k')).toEqual(stopped);
    expect(press(stopped, 'k')).toEqual(stopped);
  });

  it('停机后再按 L 从 1 倍重开', () => {
    expect(press(press(stopped, 'l', 'l'), 'k', 'l')).toEqual({ mode: 'forward', speed: 1 });
  });
});
