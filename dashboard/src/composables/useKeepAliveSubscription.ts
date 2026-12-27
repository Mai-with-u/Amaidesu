/**
 * 让 Pinia store 的 $subscribe 订阅随 keep-alive 激活态挂摘的组合式。
 *
 * 解决的问题：全路由 keep-alive 下组件切页失活但不卸载，onUnmounted 不会触发，
 * 只在 onMounted 订阅、onUnmounted 退订的页面切走后，store 的每条变更仍会回调
 * 进已失活的页面。本组合式把订阅收成一句声明：激活态（含 keep-alive 首次挂载）
 * 订阅，失活态退订，onBeforeUnmount 兜底，覆盖不在 keep-alive 内使用与测试挂载。
 *
 * keep-alive 生命周期语义：订阅与组件的激活态同生共死——activated 时订阅、
 * deactivated 时退订；首次挂载时 onMounted 与 onActivated 同帧触发，以"未订阅
 * 才挂"的防重检查保证只有一份订阅（$subscribe 不像 addEventListener 会去重）。
 */

import { onActivated, onBeforeUnmount, onDeactivated, onMounted } from 'vue';

/** 订阅随激活态挂摘所需的最小 store 能力：注册回调并返回退订函数（Pinia store 均满足） */
interface SubscribableStore {
  $subscribe(callback: () => void): () => void;
}

export function useKeepAliveSubscription(store: SubscribableStore, callback: () => void): void {
  // 当前订阅对应的退订函数；null 表示未订阅
  let activeUnsubscribe: (() => void) | null = null;

  const subscribe = (): void => {
    if (activeUnsubscribe !== null) return;
    activeUnsubscribe = store.$subscribe(callback);
  };

  const unsubscribe = (): void => {
    if (activeUnsubscribe === null) return;
    activeUnsubscribe();
    activeUnsubscribe = null;
  };

  onMounted(subscribe);
  onActivated(subscribe);
  onDeactivated(unsubscribe);
  onBeforeUnmount(unsubscribe);
}
