// @vitest-environment happy-dom
// useDebounceFn 组合式的测试
//
// 覆盖：连续调用只执行最后一次且参数取末次、停顿重置计时、作用域销毁清掉
// 未到期的定时器。onScopeDispose 需要活动作用域，销毁用例在 effectScope 里跑。

import { effectScope } from 'vue';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { useDebounceFn } from '@/composables/useDebounceFn';

describe('useDebounceFn', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('停顿到期前连续调用：只执行最后一次，参数取末次', async () => {
    const fn = vi.fn();
    const debounced = useDebounceFn(fn, 300);

    debounced('a', 1);
    await vi.advanceTimersByTimeAsync(100);
    debounced('b', 2);
    await vi.advanceTimersByTimeAsync(100);
    expect(fn).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(200);
    expect(fn).toHaveBeenCalledTimes(1);
    expect(fn).toHaveBeenCalledWith('b', 2);
  });

  it('停顿到期后执行，再次调用重新计时', async () => {
    const fn = vi.fn();
    const debounced = useDebounceFn(fn, 300);

    debounced('a');
    await vi.advanceTimersByTimeAsync(300);
    expect(fn).toHaveBeenCalledTimes(1);

    debounced('b');
    await vi.advanceTimersByTimeAsync(200);
    expect(fn).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(100);
    expect(fn).toHaveBeenCalledTimes(2);
    expect(fn).toHaveBeenLastCalledWith('b');
  });

  it('作用域销毁时清掉未到期的定时器', async () => {
    const fn = vi.fn();
    const scope = effectScope();
    scope.run(() => {
      const debounced = useDebounceFn(fn, 300);
      debounced('a');
    });
    scope.stop();

    await vi.advanceTimersByTimeAsync(500);
    expect(fn).not.toHaveBeenCalled();
  });
});
