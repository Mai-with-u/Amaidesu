/**
 * keep-alive 路由下"切回页面即刷新"的激活钩子。
 *
 * 收敛页面各自手写的挂载/激活对：首次挂载拉一次数据；keep-alive 首次挂载后
 * 会紧接着触发一次 onActivated，那一次跳过（防双发）；此后每次切回页面
 * （onActivated）再拉一次，保证缓存页展示的数据不陈旧。
 *
 * keep-alive 生命周期语义：本组合式在 setup 期注册 onMounted / onActivated，
 * 依赖外层路由 `<keep-alive>`；不在 keep-alive 内使用时只有挂载那一次加载，
 * onActivated 不会到来。不含定时器、事件订阅或 WebSocket。
 */

import { onActivated, onMounted } from 'vue';

/** 挂载与每次重新激活都调用一次（页面自己的取数函数，含取数失败处理） */
export function useRefreshOnActivate(load: () => unknown): void {
  /** Vue keep-alive 首次挂载后紧跟着触发的那次 onActivated：置 true 跳过重复拉取 */
  let skipNextActivated = false;

  onMounted(() => {
    skipNextActivated = true;
    void load();
  });

  onActivated(() => {
    if (skipNextActivated) {
      skipNextActivated = false;
      return;
    }
    void load();
  });
}
