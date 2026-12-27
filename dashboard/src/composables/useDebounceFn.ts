/**
 * 防抖函数：连续调用在停顿 delayMs 后只执行最后一次。
 *
 * 收敛页面各自手写的"clearTimeout + setTimeout"防抖定时器（LLM 历史页筛选
 * 300ms、观众列表搜索 250ms）；下次停顿到期前再次调用会推迟执行。返回的包装
 * 函数按原参数转发。
 *
 * keep-alive 生命周期语义：定时器不随页面失活暂停（失活页里到期的回调照常
 * 执行，与既有手写防抖行为一致）；作用域销毁（组件卸载）时清掉未到期的定时器，
 * 防止不在 keep-alive 内的页面卸载后回调仍落到已销毁的状态上。
 */

import { getCurrentScope, onScopeDispose } from 'vue';

export function useDebounceFn<Args extends unknown[]>(
  fn: (...args: Args) => unknown,
  delayMs: number,
): (...args: Args) => void {
  let timer: ReturnType<typeof setTimeout> | null = null;

  const debounced = (...args: Args): void => {
    if (timer !== null) clearTimeout(timer);
    timer = setTimeout(() => {
      timer = null;
      void fn(...args);
    }, delayMs);
  };

  if (getCurrentScope() !== null) {
    onScopeDispose(() => {
      if (timer !== null) clearTimeout(timer);
      timer = null;
    });
  }

  return debounced;
}
