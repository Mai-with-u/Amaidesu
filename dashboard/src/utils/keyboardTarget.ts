/**
 * 键盘监听的输入焦点判定：焦点落在可输入元素上时不拦截按键。
 * 切片页多处监听 window 键盘事件（页面核对、播放器快捷键、时间轴导航），
 * 判定逻辑只有这一份；各监听点在此之上按需附加自己的例外（如 BUTTON）。
 */

/**
 * 焦点在输入框、文本域、下拉或可编辑元素内 = 打字/选择中，键盘监听应让路。
 * 只传 event，不含 BUTTON——是否拦截按钮上的按键由调用方决定。
 */
export function isEditableTarget(event: KeyboardEvent): boolean {
  const target = event.target as HTMLElement | null;
  if (target === null) return false;
  return target.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName);
}
