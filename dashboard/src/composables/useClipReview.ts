/**
 * 切片核对工作流组合式：选中段、行内编辑草稿、单行乐观替换、确认/弃用后
 * 自动前进到下一个待核对段。数据读写经构造注入的 useClips 动作完成，预览
 * 联动经注入的回调完成——本组合式不持有播放器与 DOM。
 *
 * 草稿模型：segmentId → { title, startText, endText }。草稿统一在 segments
 * 数组被整体替换时重建（渲染期不写状态）：已有草稿保留（编辑中不被回读冲掉），
 * 新段按当前段值生成，消失的段连草稿一起清掉；单行写操作走 replaceSegmentLocal，
 * 不触发整表回读。
 */
import { computed, ref, watch, type Ref } from 'vue';
import { ElMessage } from 'element-plus';
import { confirmAction } from '@/utils/confirmAction';
import { clampMs, formatRelClock, parseRelClock } from '@/utils/clipsTime';
import type { ClipSegment } from '@/types/clips';

/** 段最短时长（毫秒）；调界/标记入出点都不得把段压到这以下 */
export const MIN_SPAN_MS = 5000;

export interface ClipReviewSession {
  live_session_id: number;
  started_at_ms: number;
}

export interface ClipReviewDeps {
  segments: Ref<ClipSegment[]>;
  /** 当前打开的场次；null = 没有可操作的上下文 */
  session: Ref<ClipReviewSession | null>;
  /** 场次终点（进行中场次用当前时刻兜底）；调界夹取用 */
  sessionEndMs: Ref<number>;
  /** 无选中段时按 I/O 新建段的默认时长（毫秒）；取自切片配置的最短片段秒数 */
  defaultSpanMs: Ref<number>;
  createSegment: (
    sessionId: number,
    body: { start_ms: number; end_ms: number; title: string },
  ) => Promise<ClipSegment | null>;
  updateSegment: (
    segmentId: number,
    body: Partial<{ start_ms: number; end_ms: number; title: string; status: string }>,
  ) => Promise<ClipSegment | null>;
  deleteSegment: (segmentId: number) => Promise<boolean>;
  /** 把另一段并进本段（后端单事务）；成功后段列表已回读 */
  mergeSegment: (sessionId: number, segmentId: number, otherId: number) => Promise<boolean>;
  /** 自动前进跳到下一段时联动预览（页面接播放器） */
  previewSegment: (segment: ClipSegment) => void;
}

interface RowDraft {
  title: string;
  startText: string;
  endText: string;
}

export function useClipReview(deps: ClipReviewDeps) {
  const selectedSegmentId = ref<number | null>(null);
  const drafts = ref<Record<number, RowDraft>>({});

  const selectedSegment = computed(
    () => deps.segments.value.find(s => s.id === selectedSegmentId.value) ?? null,
  );

  /** 待核对 = AI 建议或已确认还没切的段（与"待切"口径一致） */
  function isReviewable(segment: ClipSegment): boolean {
    return segment.status === 'suggested' || segment.status === 'confirmed';
  }

  function makeDraft(segment: ClipSegment): RowDraft {
    const start = deps.session.value?.started_at_ms ?? 0;
    return {
      title: segment.title,
      startText: formatRelClock(segment.start_ms - start),
      endText: formatRelClock(segment.end_ms - start),
    };
  }

  watch(deps.segments, list => {
    const next: Record<number, RowDraft> = {};
    for (const segment of list) {
      next[segment.id] = drafts.value[segment.id] ?? makeDraft(segment);
    }
    drafts.value = next;
  });

  function draftOf(segment: ClipSegment): RowDraft {
    return drafts.value[segment.id] ?? makeDraft(segment);
  }

  function isDirty(segment: ClipSegment): boolean {
    const draft = drafts.value[segment.id];
    if (!draft) return false;
    const start = deps.session.value?.started_at_ms ?? 0;
    return (
      draft.title !== segment.title ||
      draft.startText !== formatRelClock(segment.start_ms - start) ||
      draft.endText !== formatRelClock(segment.end_ms - start)
    );
  }

  // ---- 段的乐观更新：写操作只替换单行，不整表回读 ----
  // 整表回读会清掉其他行未保存的编辑草稿，也让连续微调每段都付一次全量刷新；
  // 单行替换以服务端回传的段为准，权威状态仍由任务终态回读与手动刷新兜底。
  function replaceSegmentLocal(updated: ClipSegment): void {
    const index = deps.segments.value.findIndex(s => s.id === updated.id);
    if (index !== -1) deps.segments.value.splice(index, 1, updated);
    delete drafts.value[updated.id]; // 该行草稿作废，显示回服务端值
  }

  /** 按起点排序插到列表里（与后端列表排序一致），保持显示有序 */
  function insertSegmentLocal(created: ClipSegment): void {
    const index = deps.segments.value.findIndex(s => s.start_ms > created.start_ms);
    if (index === -1) deps.segments.value.push(created);
    else deps.segments.value.splice(index, 0, created);
  }

  function removeSegmentLocal(segmentId: number): void {
    const index = deps.segments.value.findIndex(s => s.id === segmentId);
    if (index !== -1) deps.segments.value.splice(index, 1);
    delete drafts.value[segmentId];
  }

  /** 保存行内编辑：相对时刻解析失败/终点不大于起点都拦下并提示 */
  async function saveRow(segment: ClipSegment): Promise<void> {
    const draft = drafts.value[segment.id];
    const session = deps.session.value;
    if (!draft || !session) return;
    const startRel = parseRelClock(draft.startText);
    const endRel = parseRelClock(draft.endText);
    if (startRel === null || endRel === null) {
      ElMessage.warning('时间格式不认识；用 m:ss 或 h:mm:ss，或裸秒数');
      return;
    }
    if (endRel <= startRel) {
      ElMessage.warning('终点要晚于起点');
      return;
    }
    const updated = await deps.updateSegment(segment.id, {
      title: draft.title.trim(),
      start_ms: session.started_at_ms + startRel,
      end_ms: session.started_at_ms + endRel,
    });
    if (updated) replaceSegmentLocal(updated);
  }

  /** 拖动时间轴边界提交 */
  async function onResize(segmentId: number, startMs: number, endMs: number): Promise<void> {
    const session = deps.session.value;
    if (!session) return;
    const clampedStart = clampMs(startMs, session.started_at_ms, deps.sessionEndMs.value);
    const clampedEnd = clampMs(endMs, session.started_at_ms, deps.sessionEndMs.value);
    if (clampedEnd - clampedStart < MIN_SPAN_MS) {
      ElMessage.warning('段太短了（至少 5 秒）');
      return;
    }
    const updated = await deps.updateSegment(segmentId, {
      start_ms: clampedStart,
      end_ms: clampedEnd,
    });
    if (updated) replaceSegmentLocal(updated);
  }

  /** 时间轴框选松手建段 */
  async function onCreate(startMs: number, endMs: number): Promise<void> {
    const session = deps.session.value;
    if (!session) return;
    const created = await deps.createSegment(session.live_session_id, {
      start_ms: clampMs(startMs, session.started_at_ms, deps.sessionEndMs.value),
      end_ms: clampMs(endMs, session.started_at_ms, deps.sessionEndMs.value),
      title: '',
    });
    if (created) {
      insertSegmentLocal(created);
      selectedSegmentId.value = created.id;
    }
  }

  async function onConfirmSegment(segment: ClipSegment): Promise<void> {
    const updated = await deps.updateSegment(segment.id, { status: 'confirmed' });
    if (updated) {
      replaceSegmentLocal(updated);
      advanceToNextReviewable(segment.id);
    }
  }

  async function onDismissSegment(segment: ClipSegment): Promise<void> {
    const updated = await deps.updateSegment(segment.id, { status: 'dismissed' });
    if (updated) {
      replaceSegmentLocal(updated);
      advanceToNextReviewable(segment.id);
    }
  }

  /** 核对自动前进：当前段处理完后跳到列表中下一个待核对的段并自动预览 */
  function advanceToNextReviewable(currentId: number): void {
    const index = deps.segments.value.findIndex(s => s.id === currentId);
    const next = deps.segments.value.slice(index + 1).find(s => isReviewable(s));
    if (!next) {
      ElMessage.info('待核对的段都过完了');
      return;
    }
    selectedSegmentId.value = next.id;
    deps.previewSegment(next);
  }

  async function onDeleteSegment(segment: ClipSegment): Promise<void> {
    const confirmed = await confirmAction(`删除切片段「${segment.title || '未命名'}」？`, '删除');
    if (!confirmed) return;
    const ok = await deps.deleteSegment(segment.id);
    if (ok) {
      if (selectedSegmentId.value === segment.id) selectedSegmentId.value = null;
      removeSegmentLocal(segment.id);
    }
  }

  // ---- 段合并：与时间顺序紧邻的下一行并成一段（切割产物即合并区间的连续片段）----

  /** 可合并 = 待核对/已确认（与后端守卫一致）；已出片/切割中/已弃不可合并 */
  function isMergeable(segment: ClipSegment): boolean {
    return isReviewable(segment);
  }

  /** 合并目标 = 紧邻的下一行且双方都在可合并态；没有目标返回 null（菜单项隐藏） */
  function mergeTargetOf(segment: ClipSegment): ClipSegment | null {
    if (!isMergeable(segment)) return null;
    const index = deps.segments.value.findIndex(s => s.id === segment.id);
    if (index === -1 || index === deps.segments.value.length - 1) return null;
    const next = deps.segments.value[index + 1];
    return isMergeable(next) ? next : null;
  }

  async function onMergeNext(segment: ClipSegment): Promise<void> {
    const session = deps.session.value;
    const next = mergeTargetOf(segment);
    if (!session || !next) return;
    const start = session.started_at_ms;
    const mergedStart = Math.min(segment.start_ms, next.start_ms);
    const mergedEnd = Math.max(segment.end_ms, next.end_ms);
    const lines = [
      `把「${segment.title || '未命名'}」与「${next.title || '未命名'}」合并成一段（${formatRelClock(
        mergedStart - start,
      )} ~ ${formatRelClock(mergedEnd - start)}）？`,
      '合并后标题沿用前一段，两段之间不再分开切割。',
    ];
    const gapMs = next.start_ms - segment.end_ms;
    if (gapMs > 0)
      lines.push(`注意：两段之间有 ${Math.round(gapMs / 1000)} 秒空档，这段空档会一起切进片里。`);
    const confirmed = await confirmAction(lines.join('\n'), '合并');
    if (!confirmed) return;
    const ok = await deps.mergeSegment(session.live_session_id, segment.id, next.id);
    if (ok && selectedSegmentId.value === next.id) selectedSegmentId.value = segment.id;
  }

  /** 以当前播放位置设选中段起点（I 键 / 设为起点按钮）；越界给提示不盲改；
   *  无选中段时改为从播放头新建一段（起点=播放头），终态段不能改边界 */
  async function markSegmentStart(wallMs: number): Promise<void> {
    const seg = selectedSegment.value;
    if (!seg) {
      await createSegmentAtPlayhead(wallMs, 'start');
      return;
    }
    if (!isReviewable(seg)) {
      ElMessage.warning('这段已出片或已弃用，边界不能改；在记录流里另建一段吧');
      return;
    }
    if (wallMs >= seg.end_ms) {
      ElMessage.warning('播放位置已在这段终点之后，先跳回段内再设起点');
      return;
    }
    const updated = await deps.updateSegment(seg.id, { start_ms: Math.round(wallMs) });
    if (updated) replaceSegmentLocal(updated);
  }

  /** 以当前播放位置设选中段终点（O 键 / 设为终点按钮）；越界给提示不盲改；
   *  无选中段时改为从播放头新建一段（终点=播放头），终态段不能改边界 */
  async function markSegmentEnd(wallMs: number): Promise<void> {
    const seg = selectedSegment.value;
    if (!seg) {
      await createSegmentAtPlayhead(wallMs, 'end');
      return;
    }
    if (!isReviewable(seg)) {
      ElMessage.warning('这段已出片或已弃用，边界不能改；在记录流里另建一段吧');
      return;
    }
    if (wallMs <= seg.start_ms) {
      ElMessage.warning('播放位置还没到这段起点，先放过起点再设终点');
      return;
    }
    const updated = await deps.updateSegment(seg.id, { end_ms: Math.round(wallMs) });
    if (updated) replaceSegmentLocal(updated);
  }

  /** 无选中段时按 I/O 新建段：I 以播放头为起点、O 以播放头为终点，另一边按
   *  默认时长铺开；建好即选中，不自动预览（与时间轴框选建段一致） */
  async function createSegmentAtPlayhead(wallMs: number, edge: 'start' | 'end'): Promise<void> {
    const session = deps.session.value;
    if (!session) return;
    const wall = Math.round(wallMs);
    const span = Math.max(MIN_SPAN_MS, Math.round(deps.defaultSpanMs.value));
    const startMs = edge === 'start' ? wall : wall - span;
    const endMs = edge === 'start' ? wall + span : wall;
    const created = await deps.createSegment(session.live_session_id, {
      start_ms: clampMs(startMs, session.started_at_ms, deps.sessionEndMs.value),
      end_ms: clampMs(endMs, session.started_at_ms, deps.sessionEndMs.value),
      title: '',
    });
    if (created) {
      insertSegmentLocal(created);
      selectedSegmentId.value = created.id;
    }
  }

  /** 按播放位置拆分段（Ctrl+K）：先建后半段（播放头到原终点），成功后再把原段
   *  终点改到播放头。顺序的理由：第二步失败只是两段暂时重叠、内容不丢；反过来
   *  先缩短再建、建失败会无声丢掉后半段内容。拆分对象：选中段含播放头时优先拆
   *  选中段（须可改边界），否则要求恰好只有一个可改边界的段包含播放头；拆出的
   *  两半都不得短于最短段长。选中状态不动（原段仍选中）。 */
  async function splitSegmentAt(wallMs: number): Promise<void> {
    const session = deps.session.value;
    if (!session) return;
    const wall = Math.round(wallMs);
    const selected = selectedSegment.value;
    let target: ClipSegment;
    if (selected && wall > selected.start_ms && wall < selected.end_ms) {
      if (!isReviewable(selected)) {
        ElMessage.warning('选中的这段已出片或已弃用，边界不能改，不能拆分');
        return;
      }
      target = selected;
    } else {
      const inside = deps.segments.value.filter(
        s => isReviewable(s) && wall > s.start_ms && wall < s.end_ms,
      );
      if (inside.length !== 1) {
        ElMessage.info(
          '播放位置不在任何还能改边界的段里，或同时落在多段重叠的范围内；把播放头放到要拆开的段中间再拆分',
        );
        return;
      }
      target = inside[0]!;
    }
    if (wall - target.start_ms < MIN_SPAN_MS || target.end_ms - wall < MIN_SPAN_MS) {
      ElMessage.warning('拆开的两半都至少要 5 秒；把播放头移到离段边远一点再拆分');
      return;
    }
    const created = await deps.createSegment(session.live_session_id, {
      start_ms: wall,
      end_ms: target.end_ms,
      title: target.title ? `${target.title}（后半）` : '',
    });
    if (!created) {
      ElMessage.error('后半段创建失败，原段没有改动');
      return;
    }
    // 后半段已真实存在，先就地显示它；随后缩短原段
    insertSegmentLocal(created);
    const updated = await deps.updateSegment(target.id, { end_ms: wall });
    if (!updated) {
      ElMessage.error('原段终点没改成功：新段与原段当前范围重叠，请在段列表里手动调整');
      return;
    }
    replaceSegmentLocal(updated);
  }

  /** 选中段；默认联动预览（点行即看这段，与时间轴点块一致） */
  function selectSegment(segmentId: number, preview = true): void {
    selectedSegmentId.value = segmentId;
    const segment = deps.segments.value.find(s => s.id === segmentId);
    if (segment && preview) deps.previewSegment(segment);
  }

  /** 切场/手动刷新前清空本地工作态 */
  function resetForSession(): void {
    selectedSegmentId.value = null;
    drafts.value = {};
  }

  return {
    selectedSegmentId,
    selectedSegment,
    drafts,
    isReviewable,
    draftOf,
    isDirty,
    saveRow,
    onResize,
    onCreate,
    onConfirmSegment,
    onDismissSegment,
    onDeleteSegment,
    mergeTargetOf,
    onMergeNext,
    advanceToNextReviewable,
    markSegmentStart,
    markSegmentEnd,
    splitSegmentAt,
    selectSegment,
    replaceSegmentLocal,
    insertSegmentLocal,
    removeSegmentLocal,
    resetForSession,
  };
}
