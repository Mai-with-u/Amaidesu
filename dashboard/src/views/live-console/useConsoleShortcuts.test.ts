// @vitest-environment happy-dom
// useConsoleShortcuts.ts 控制台全局键盘快捷键的测试：三态各有代表键
// （直播态空格=暂停/继续；回看态 F=回到实时；回放态空格=播放/暂停、F=退出）、
// F3 搜索命中导航随回放态让位、/ 聚焦搜索条、? 开关帮助弹层、输入框聚焦时按键不触发。

import { defineComponent, h, ref, type Component, type Ref } from 'vue';
import { mount, type VueWrapper } from '@vue/test-utils';
import { vi, describe, expect, it, beforeEach, afterEach } from 'vitest';

import { useConsoleShortcuts } from '@/views/live-console/useConsoleShortcuts';

interface Exposed {
  showShortcuts: Ref<boolean>;
}

interface Callbacks {
  searchNext: ReturnType<typeof vi.fn>;
  searchPrevious: ReturnType<typeof vi.fn>;
  replayTogglePlay: ReturnType<typeof vi.fn>;
  replayPause: ReturnType<typeof vi.fn>;
  exitReplay: ReturnType<typeof vi.fn>;
  backToLive: ReturnType<typeof vi.fn>;
  togglePause: ReturnType<typeof vi.fn>;
  searchBarFocus: ReturnType<typeof vi.fn>;
}

function makeHost(
  options: Parameters<typeof useConsoleShortcuts>[0],
  out: Partial<Exposed>,
): Component {
  return defineComponent({
    setup() {
      Object.assign(out, useConsoleShortcuts(options));
      return () => h('div');
    },
  });
}

describe('useConsoleShortcuts', () => {
  let wrapper: VueWrapper | null = null;
  let out: Partial<Exposed>;
  let cb: Callbacks;
  let replayActive: Ref<boolean>;
  let sessionMode: Ref<'live' | 'replay'>;

  beforeEach(() => {
    out = {};
    replayActive = ref(false);
    sessionMode = ref<'live' | 'replay'>('live');
    cb = {
      searchNext: vi.fn(),
      searchPrevious: vi.fn(),
      replayTogglePlay: vi.fn(),
      replayPause: vi.fn(),
      exitReplay: vi.fn().mockResolvedValue(undefined),
      backToLive: vi.fn(),
      togglePause: vi.fn(),
      searchBarFocus: vi.fn(),
    };
    const options: Parameters<typeof useConsoleShortcuts>[0] = {
      replayActive,
      sessionMode,
      searchBar: ref({ focus: cb.searchBarFocus }),
      searchNext: cb.searchNext,
      searchPrevious: cb.searchPrevious,
      replayTogglePlay: cb.replayTogglePlay,
      replayPause: cb.replayPause,
      exitReplay: cb.exitReplay,
      backToLive: cb.backToLive,
      togglePause: cb.togglePause,
    };
    wrapper = mount(makeHost(options, out));
  });

  afterEach(() => {
    wrapper?.unmount();
    wrapper = null;
  });

  function press(key: string, extra: KeyboardEventInit = {}): void {
    window.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, ...extra }));
  }

  it('直播态：空格触发暂停/继续，F 不动作', () => {
    press(' ');
    expect(cb.togglePause).toHaveBeenCalledTimes(1);
    press('f');
    expect(cb.exitReplay).not.toHaveBeenCalled();
    expect(cb.backToLive).not.toHaveBeenCalled();
  });

  it('回看态：F 回到实时，空格不动作', () => {
    sessionMode.value = 'replay';
    press('f');
    expect(cb.backToLive).toHaveBeenCalledTimes(1);
    press(' ');
    expect(cb.togglePause).not.toHaveBeenCalled();
  });

  it('回放态：空格播放/暂停，F 走退出确认流程，F3 搜索导航让位不触发', () => {
    replayActive.value = true;
    press(' ');
    expect(cb.replayTogglePlay).toHaveBeenCalledTimes(1);
    press('f');
    expect(cb.exitReplay).toHaveBeenCalledTimes(1);
    press('F3', { shiftKey: true });
    press('F3');
    expect(cb.searchNext).not.toHaveBeenCalled();
    expect(cb.searchPrevious).not.toHaveBeenCalled();
  });

  it('/? 键：聚焦搜索条、开关帮助弹层；输入框聚焦时其余键不触发', () => {
    press('/');
    expect(cb.searchBarFocus).toHaveBeenCalledTimes(1);

    expect(out.showShortcuts!.value).toBe(false);
    press('?');
    expect(out.showShortcuts!.value).toBe(true);
    press('?');
    expect(out.showShortcuts!.value).toBe(false);

    // 焦点在输入框（打字现场）：空格不再触发暂停
    const input = document.createElement('input');
    document.body.appendChild(input);
    input.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true }));
    input.remove();
    expect(cb.togglePause).not.toHaveBeenCalled();
  });

  it('非回放态 F3 走搜索命中导航（Shift 反向）', () => {
    press('F3');
    expect(cb.searchNext).toHaveBeenCalledTimes(1);
    press('F3', { shiftKey: true });
    expect(cb.searchPrevious).toHaveBeenCalledTimes(1);
  });
});
