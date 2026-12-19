/**
 * 让页面级键盘监听随 keep-alive 激活态挂摘的组合式。
 *
 * 解决的问题与 useKeepAlivePolling 相同的按键版：全路由 keep-alive 下组件卸载
 * 不会触发，只在 onMounted/onBeforeUnmount 挂摘 window keydown 监听的页面，
 * 切到别的页面后按键仍在生效。本组合式把"监听随激活态启停"收成一句声明：
 * 激活态（含 keep-alive 首次挂载）挂监听，失活态摘掉；onBeforeUnmount 兜底，
 * 覆盖不在 keep-alive 内使用与测试挂载。同一监听函数重复 addEventListener
 * 会被浏览器去重，首次挂载时 onMounted 与 onActivated 同帧触发不出双响应。
 */

import { onActivated, onBeforeUnmount, onDeactivated, onMounted } from 'vue';

export function useKeepAliveKeydown(handler: (event: KeyboardEvent) => void): void {
  onMounted(() => window.addEventListener('keydown', handler));
  onActivated(() => window.addEventListener('keydown', handler));
  onDeactivated(() => window.removeEventListener('keydown', handler));
  onBeforeUnmount(() => window.removeEventListener('keydown', handler));
}
