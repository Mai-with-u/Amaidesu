/**
 * 切片段的业务口径（唯一事实源）：段状态怎么算"待核对/待切"、段最短时长、
 * 按状态的计数。切片页头部、核对工作流（useClipReview）、合并视图
 * （RecordStream）与时间轴组件一律从这里取，不各自复制条件。
 */
import type { ClipSegment } from '@/types/clips';

/** 段最短时长（毫秒）；调界/标记入出点/拆分/拖拽建段都不得产出比这更短的段 */
export const MIN_SPAN_MS = 5000;

/** 待核对 = AI 建议或已确认还没切的段（与"待切"口径一致；可合并、可改边界同此判定） */
export function isReviewable(segment: ClipSegment): boolean {
  return segment.status === 'suggested' || segment.status === 'confirmed';
}

/** 按状态聚合的段计数（页头统计小片与记录流状态页签共用） */
export interface ClipSegmentStatusCounts {
  /** 待核对（AI 建议 + 已确认） */
  reviewable: number;
  done: number;
  failed: number;
  dismissed: number;
}

/** 对一段列表按状态计数：待核对/已出片/失败/已弃用 */
export function segmentStatusCounts(segments: readonly ClipSegment[]): ClipSegmentStatusCounts {
  const counts: ClipSegmentStatusCounts = { reviewable: 0, done: 0, failed: 0, dismissed: 0 };
  for (const segment of segments) {
    if (isReviewable(segment)) counts.reviewable += 1;
    else if (segment.status === 'done') counts.done += 1;
    else if (segment.status === 'failed') counts.failed += 1;
    else if (segment.status === 'dismissed') counts.dismissed += 1;
  }
  return counts;
}
