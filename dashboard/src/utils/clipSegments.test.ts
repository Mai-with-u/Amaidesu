// clipSegments.ts 切片段业务口径单测（node 环境）
import { describe, expect, it } from 'vitest';
import { isReviewable, MIN_SPAN_MS, segmentStatusCounts } from './clipSegments';
import type { ClipSegment, ClipSegmentStatus } from '@/types/clips';

function segmentOfStatus(status: ClipSegmentStatus): ClipSegment {
  return {
    id: 1,
    live_session_id: 7,
    origin: 'ai',
    start_ms: 0,
    end_ms: 1000,
    title: '',
    reason: '',
    status,
    output_path: '',
    error_message: '',
    created_at_ms: 0,
    updated_at_ms: 0,
  };
}

describe('isReviewable（待核对口径）', () => {
  it('AI 建议与已确认算待核对；切割中/已出片/失败/已弃用都不算', () => {
    const reviewable: ClipSegmentStatus[] = ['suggested', 'confirmed'];
    const terminal: ClipSegmentStatus[] = ['cutting', 'done', 'failed', 'dismissed'];
    for (const status of reviewable) expect(isReviewable(segmentOfStatus(status))).toBe(true);
    for (const status of terminal) expect(isReviewable(segmentOfStatus(status))).toBe(false);
  });
});

describe('MIN_SPAN_MS（段最短时长口径）', () => {
  it('保持 5 秒：调界/拆分/拖拽建段的下限都由它约束', () => {
    expect(MIN_SPAN_MS).toBe(5000);
  });
});

describe('segmentStatusCounts（按状态计数）', () => {
  it('四类计数各归各；切割中不计入任何一类', () => {
    const counts = segmentStatusCounts([
      segmentOfStatus('suggested'),
      segmentOfStatus('confirmed'),
      segmentOfStatus('cutting'),
      segmentOfStatus('done'),
      segmentOfStatus('done'),
      segmentOfStatus('failed'),
      segmentOfStatus('dismissed'),
    ]);
    expect(counts).toEqual({ reviewable: 2, done: 2, failed: 1, dismissed: 1 });
  });

  it('空列表全为零', () => {
    expect(segmentStatusCounts([])).toEqual({ reviewable: 0, done: 0, failed: 0, dismissed: 0 });
  });
});
