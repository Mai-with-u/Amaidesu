/**
 * 地址栏 `?session=` 深链的解析：场次管理页把"去复盘 / 去切片 / 看记忆产物"跳到
 * 别的页面时都靠它指明是哪一场。各页读同一个格式（场次主键，多个用逗号隔开），
 * 这里只认正整数，其余一律丢弃。
 */
export function parseSessionDeepLink(raw: unknown): number[] {
  return String(raw ?? '')
    .split(',')
    .map(part => Number(part.trim()))
    .filter(id => Number.isInteger(id) && id > 0);
}
