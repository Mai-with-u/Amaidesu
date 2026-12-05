/**
 * 切片页列表筛选纯函数：场次列表的搜索/状态筛选、匹配弹窗的文件名筛选。
 * 日期等展示文本由调用方拼好传入，这里不做格式化。
 */

import type { CatalogEntryInfo, ClippedSessionItem } from '@/types/clips';

/** 场次匹配状态筛选值（unmatched = 没匹配到录播文件，即 file_count 为 0） */
export type SessionMatchFilter = 'all' | 'unmatched' | 'matched';

/** 大小写不敏感的包含判断（空关键字恒匹配） */
function contains(haystack: string, needle: string): boolean {
  return haystack.toLowerCase().includes(needle);
}

/**
 * 场次行是否命中搜索与状态筛选。
 * extraText 是调用方拼好的可搜索文本（主行日期等）；标题、概览与备注在 item 里取。
 */
export function matchSessionFilter(
  item: ClippedSessionItem,
  query: string,
  filter: SessionMatchFilter,
  extraText: string,
): boolean {
  if (filter === 'unmatched' && item.file_count > 0) return false;
  if (filter === 'matched' && item.file_count === 0) return false;
  const trimmed = query.trim().toLowerCase();
  if (!trimmed) return true;
  return [item.title ?? '', item.overview ?? '', item.notes ?? '', extraText].some(text =>
    contains(text, trimmed),
  );
}

/** 场次列表副行的标题段：有真标题才显示（开播默认时间名后端已置空，不会出现在 title 里）。 */
export function sessionSubTitle(item: Pick<ClippedSessionItem, 'title'>): string {
  return item.title ?? '';
}

/** 匹配弹窗条目的文件名是否命中筛选关键字（大小写不敏感；空关键字恒匹配） */
export function matchCatalogEntryName(entry: CatalogEntryInfo, query: string): boolean {
  const trimmed = query.trim().toLowerCase();
  if (!trimmed) return true;
  return contains(entry.file_name, trimmed);
}
