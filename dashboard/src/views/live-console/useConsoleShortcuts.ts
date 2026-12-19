/**
 * 直播控制台的全局键盘快捷键（页面级组合式）。
 *
 * 快捷键按页面状态分三档分支：回放调试态（空格=播放/暂停、F=退出）、
 * 回看态（F=回到实时）、直播态（空格=暂停/继续）；另有 ? 帮助开关与
 * 搜索快捷键（/ 聚焦、F3 / Shift+F3 命中导航，回放调试档不参与搜索键）。
 * keep-alive 页面用激活态挂摘监听，避免别的页面误触控制台快捷键；
 * 失活即暂停回放播放（停表），重激活不自动续播——回放调试是主动操作，
 * 切页回来静默续播易误判时间线状态。
 */

import { onActivated, onDeactivated, onMounted, onUnmounted, ref, type Ref } from 'vue';

export interface ConsoleShortcutsOptions {
  /** 回放调试态（优先分支：空格与 F 的含义随它变化） */
  replayActive: Ref<boolean>;
  /** 页面模式：非 live 即回看态（F=回到实时） */
  sessionMode: Ref<'live' | 'replay'>;
  /** 内容搜索条（/ 键经 defineExpose 的 focus 聚焦） */
  searchBar: Ref<{ focus: () => void } | null>;
  /** 搜索命中导航（F3 / Shift+F3） */
  searchNext: () => Promise<void> | void;
  searchPrevious: () => Promise<void> | void;
  /** 回放状态机动作 */
  replayTogglePlay: () => void;
  replayPause: () => void;
  exitReplay: () => Promise<void>;
  /** 回看态的回到实时 */
  backToLive: () => void;
  /** 直播态的暂停 / 继续 */
  togglePause: () => void;
}

export function useConsoleShortcuts(options: ConsoleShortcutsOptions): {
  /** 快捷键帮助弹层的开关（? 号或区头按钮共用） */
  showShortcuts: Ref<boolean>;
} {
  const showShortcuts = ref(false);

  function onConsoleKeydown(e: KeyboardEvent): void {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    const target = e.target as HTMLElement | null;
    if (
      target &&
      (target.tagName === 'INPUT' ||
        target.tagName === 'TEXTAREA' ||
        target.tagName === 'SELECT' ||
        target.isContentEditable)
    ) {
      return;
    }
    if (e.key === '?') {
      e.preventDefault();
      showShortcuts.value = !showShortcuts.value;
      return;
    }
    // 搜索：/ 聚焦输入框；F3 / Shift+F3 下一条 / 上一条命中（回放调试档不参与）
    if (e.key === '/') {
      e.preventDefault();
      options.searchBar.value?.focus();
      return;
    }
    if (e.key === 'F3' && !options.replayActive.value) {
      e.preventDefault();
      if (e.shiftKey) void options.searchPrevious();
      else void options.searchNext();
      return;
    }
    // 回放调试优先：空格=播放/暂停，F=退出回放（退出流程含确认）
    if (options.replayActive.value) {
      if (e.key === ' ') {
        e.preventDefault();
        options.replayTogglePlay();
      } else if (e.key === 'f' || e.key === 'F') {
        e.preventDefault();
        void options.exitReplay();
      }
      return;
    }
    if (options.sessionMode.value !== 'live') {
      if (e.key === 'f' || e.key === 'F') {
        e.preventDefault();
        options.backToLive();
      }
      return;
    }
    switch (e.key) {
      case ' ':
        e.preventDefault();
        options.togglePause();
        break;
    }
  }

  onMounted(() => window.addEventListener('keydown', onConsoleKeydown));
  onActivated(() => window.addEventListener('keydown', onConsoleKeydown));
  onDeactivated(() => {
    window.removeEventListener('keydown', onConsoleKeydown);
    options.replayPause();
  });
  onUnmounted(() => window.removeEventListener('keydown', onConsoleKeydown));

  return { showShortcuts };
}
