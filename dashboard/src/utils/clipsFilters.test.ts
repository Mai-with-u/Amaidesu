/**
 * clipsFilters 纯函数测试：场次搜索/状态筛选、匹配弹窗文件名筛选。
 */
import { describe, expect, it } from 'vitest';
import { matchCatalogEntryName, matchSessionFilter, sessionSubTitle } from '@/utils/clipsFilters';
import type { CatalogEntryInfo, ClippedSessionItem } from '@/types/clips';

function session(partial: Partial<ClippedSessionItem> = {}): ClippedSessionItem {
  return {
    live_session_id: 1,
    started_at_ms: 0,
    ended_at_ms: null,
    title: '',
    is_default_title: false,
    overview: null,
    notes: null,
    file_count: 1,
    pending_count: 0,
    done_count: 0,
    ...partial,
  };
}

function catalogEntry(partial: Partial<CatalogEntryInfo> = {}): CatalogEntryInfo {
  return {
    path: 'D:/rec/2026-11-08 20-00-05.mkv',
    file_name: '2026-11-08 20-00-05.mkv',
    size_bytes: 1,
    mtime_ms: 0,
    duration_s: null,
    inferred_start_ms: null,
    inferred_end_ms: null,
    started_at_ms: null,
    started_at_source: null,
    matched_session_ids: [],
    assigned_session_id: null,
    filename_date_ms: null,
    ...partial,
  };
}

describe('matchSessionFilter', () => {
  const item = session({ title: '守卫村庄之战', overview: '这场刷了石英机', file_count: 0 });
  const dateText = '11-22 周六 20:12 2026-11-22';

  it('关键字命中标题、概览与日期文本', () => {
    expect(matchSessionFilter(item, '守卫', 'all', dateText)).toBe(true);
    expect(matchSessionFilter(item, '石英', 'all', dateText)).toBe(true);
    expect(matchSessionFilter(item, '11-22', 'all', dateText)).toBe(true);
    expect(matchSessionFilter(item, '2026-11-22', 'all', dateText)).toBe(true);
    expect(matchSessionFilter(item, '不存在的词', 'all', dateText)).toBe(false);
  });

  it('关键字大小写不敏感且忽略首尾空白', () => {
    expect(matchSessionFilter(session({ title: 'Minecraft' }), '  minecraft ', 'all', '')).toBe(
      true,
    );
  });

  it('状态筛选：未匹配与已匹配各取一侧', () => {
    const unmatched = session({ file_count: 0 });
    const matched = session({ file_count: 2 });
    expect(matchSessionFilter(unmatched, '', 'unmatched', '')).toBe(true);
    expect(matchSessionFilter(unmatched, '', 'matched', '')).toBe(false);
    expect(matchSessionFilter(matched, '', 'unmatched', '')).toBe(false);
    expect(matchSessionFilter(matched, '', 'matched', '')).toBe(true);
  });

  it('空关键字时状态筛选仍然生效', () => {
    expect(matchSessionFilter(session({ file_count: 0 }), '   ', 'unmatched', '')).toBe(true);
    expect(matchSessionFilter(session({ file_count: 3 }), '   ', 'unmatched', '')).toBe(false);
  });

  it('概览为空的场次按空文本参与搜索', () => {
    expect(matchSessionFilter(session({ overview: null }), '石英', 'all', '')).toBe(false);
  });

  it('备注参与搜索', () => {
    const withNotes = session({ notes: '这场守了村庄核心' });
    expect(matchSessionFilter(withNotes, '守了村庄', 'all', dateText)).toBe(true);
    expect(matchSessionFilter(session({ notes: null }), '守了村庄', 'all', dateText)).toBe(false);
  });
});

describe('场次副行标题段', () => {
  it('默认时间名不重复显示；内容标题（含碰巧带日期的模型标题）都显示', () => {
    expect(sessionSubTitle({ title: '2026-12-01 周二 20:10', is_default_title: true })).toBe('');
    expect(sessionSubTitle({ title: '', is_default_title: false })).toBe('');
    expect(sessionSubTitle({ title: '12月1日的杂谈回', is_default_title: false })).toBe(
      '12月1日的杂谈回',
    );
    // 活缺陷回归：模型生成的标题碰巧含日期时，曾按"含完整日期"误判为默认名被隐藏
    expect(sessionSubTitle({ title: '2026-12-01 的杂谈回', is_default_title: false })).toBe(
      '2026-12-01 的杂谈回',
    );
  });
});

describe('matchCatalogEntryName', () => {
  it('文件名大小写不敏感包含', () => {
    expect(
      matchCatalogEntryName(
        catalogEntry({ file_name: 'Maicraft直播- 20261122-刷石英机.MP4' }),
        '刷石英机',
      ),
    ).toBe(true);
    expect(matchCatalogEntryName(catalogEntry(), '烤海带')).toBe(false);
  });

  it('空关键字恒匹配', () => {
    expect(matchCatalogEntryName(catalogEntry(), '')).toBe(true);
    expect(matchCatalogEntryName(catalogEntry(), '   ')).toBe(true);
  });
});
