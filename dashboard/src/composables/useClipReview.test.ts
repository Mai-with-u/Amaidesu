/**
 * useClipReview 组合式测试：mock 依赖注入驱动，验证行草稿保全、单行乐观替换、
 * 确认/弃用自动前进、建段有序插入与调界夹取。核对逻辑从页面抽出后首次可单测
 * （此前只有源码结构断言）。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ref, type Ref } from 'vue';

const mocks = vi.hoisted(() => ({
  ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
  confirmAction: vi.fn(),
}));

vi.mock('element-plus', () => ({ ElMessage: mocks.ElMessage }));
vi.mock('@/utils/confirmAction', () => ({ confirmAction: mocks.confirmAction }));

import { useClipReview, MIN_SPAN_MS } from '@/composables/useClipReview';
import type { ClipSegment } from '@/types/clips';

function segment(partial: Partial<ClipSegment> & { id: number }): ClipSegment {
  return {
    live_session_id: 7,
    origin: 'ai',
    start_ms: 0,
    end_ms: 0,
    title: `段${partial.id}`,
    reason: '',
    status: 'suggested',
    output_path: '',
    error_message: '',
    created_at_ms: 0,
    updated_at_ms: 0,
    ...partial,
  };
}

function harness(initial: ClipSegment[]) {
  const segments: Ref<ClipSegment[]> = ref(initial);
  const session = ref({ live_session_id: 7, started_at_ms: 1_000_000 });
  const sessionEndMs = ref(4_000_000);
  const defaultSpanMs = ref(30_000);
  const updateBodies: Array<{ id: number; body: Record<string, unknown> }> = [];
  const createBodies: Array<{ sessionId: number; body: Record<string, unknown> }> = [];
  /** 建段/改段两类写请求的实际先后（验证"先建后半段、后改原段"用） */
  const writeOrder: string[] = [];
  const mergeCalls: Array<{ sessionId: number; segmentId: number; otherId: number }> = [];
  const previewedIds: number[] = [];
  let nextId = 900;
  const review = useClipReview({
    segments,
    session,
    sessionEndMs,
    defaultSpanMs,
    createSegment: vi.fn(
      async (_sid: number, body: { start_ms: number; end_ms: number; title: string }) => {
        writeOrder.push('create');
        createBodies.push({ sessionId: _sid, body: { ...body } });
        return segment({
          id: nextId++,
          start_ms: body.start_ms,
          end_ms: body.end_ms,
          title: body.title,
        });
      },
    ),
    updateSegment: vi.fn(
      async (
        id: number,
        body: Partial<{ start_ms: number; end_ms: number; title: string; status: string }>,
      ) => {
        writeOrder.push('update');
        updateBodies.push({ id, body: { ...body } });
        const base = segments.value.find(s => s.id === id);
        return base ? ({ ...base, ...body } as ClipSegment) : null;
      },
    ),
    deleteSegment: vi.fn(async () => true),
    mergeSegment: vi.fn(async (sessionId: number, segmentId: number, otherId: number) => {
      mergeCalls.push({ sessionId, segmentId, otherId });
      return true;
    }),
    previewSegment: (s: ClipSegment) => previewedIds.push(s.id),
  });
  return {
    segments,
    session,
    sessionEndMs,
    review,
    updateBodies,
    createBodies,
    writeOrder,
    mergeCalls,
    previewedIds,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe('useClipReview', () => {
  it('确认后单行替换为服务端值，并自动前进到下一个待核对段且预览', async () => {
    const { segments, review, previewedIds } = harness([
      segment({ id: 1, status: 'suggested' }),
      segment({ id: 2, status: 'suggested' }),
      segment({ id: 3, status: 'dismissed' }),
    ]);
    review.selectedSegmentId.value = 1;

    await review.onConfirmSegment(segments.value[0]);

    // 单行替换：id 1 状态翻 confirmed，数组长度不变（不整表回读）
    expect(segments.value).toHaveLength(3);
    expect(segments.value[0].status).toBe('confirmed');
    // 自动前进跳过 dismissed，落到 id 2 且联动预览
    expect(review.selectedSegmentId.value).toBe(2);
    expect(previewedIds).toEqual([2]);
    expect(mocks.ElMessage.info).not.toHaveBeenCalled();
  });

  it('弃用最后一个待核对段后给轻提示，不再前进', async () => {
    const { segments, review, previewedIds } = harness([segment({ id: 1, status: 'confirmed' })]);

    await review.onDismissSegment(segments.value[0]);

    expect(segments.value[0].status).toBe('dismissed');
    expect(mocks.ElMessage.info).toHaveBeenCalledWith('待核对的段都过完了');
    expect(previewedIds).toEqual([]);
  });

  it('单行替换不动其他行的未保存草稿', async () => {
    const { segments, review } = harness([
      segment({ id: 1 }),
      segment({ id: 2, start_ms: 2_000_000 }),
    ]);
    // id 2 正在编辑标题（未保存）
    review.drafts.value[2] = { title: '编辑中的名字', startText: '16:40', endText: '17:40' };

    const updated = { ...segments.value[0], status: 'confirmed' as const };
    review.replaceSegmentLocal(updated);

    expect(review.drafts.value[2]).toEqual({
      title: '编辑中的名字',
      startText: '16:40',
      endText: '17:40',
    });
    // 被替换行自身不再处于编辑态（草稿作废或重建为服务端值，两种实现都算干净）
    expect(review.isDirty(segments.value[0])).toBe(false);
    expect(review.isDirty(segments.value[1])).toBe(true);
  });

  it('saveRow 时间格式不认识/终点不晚于起点都拦截，不发起写请求', async () => {
    const { segments, review } = harness([segment({ id: 1 })]);
    review.drafts.value[1] = { title: 'x', startText: 'abc', endText: '1:00' };
    await review.saveRow(segments.value[0]);
    expect(mocks.ElMessage.warning).toHaveBeenCalledWith(
      '时间格式不认识；用 m:ss 或 h:mm:ss，或裸秒数',
    );

    review.drafts.value[1] = { title: 'x', startText: '1:00', endText: '0:30' };
    await review.saveRow(segments.value[0]);
    expect(mocks.ElMessage.warning).toHaveBeenCalledWith('终点要晚于起点');
  });

  it('saveRow 校验通过后按相对时刻换算墙钟提交，并清自身草稿', async () => {
    const { segments, review, updateBodies } = harness([segment({ id: 1, start_ms: 1_000_000 })]);
    review.drafts.value[1] = { title: '新标题', startText: '0:10', endText: '1:00' };

    await review.saveRow(segments.value[0]);

    expect(updateBodies).toEqual([
      { id: 1, body: { title: '新标题', start_ms: 1_010_000, end_ms: 1_060_000 } },
    ]);
    expect(review.drafts.value[1]).toBeUndefined();
  });

  it('onResize 少于最短时长的拖动拦截；成功提交夹取到场次范围内', async () => {
    const { review, updateBodies } = harness([
      segment({ id: 1, start_ms: 1_000_000, end_ms: 1_060_000 }),
    ]);

    await review.onResize(1, 1_000_000, 1_000_000 + 1000);
    expect(mocks.ElMessage.warning).toHaveBeenCalledWith('段太短了（至少 5 秒）');

    // 终点拖到场次终点之外：夹到 sessionEndMs
    await review.onResize(1, 1_000_000, 9_999_999);
    expect(updateBodies).toEqual([{ id: 1, body: { start_ms: 1_000_000, end_ms: 4_000_000 } }]);
    expect(MIN_SPAN_MS).toBe(5000);
  });

  it('onCreate 按起点有序插入并选中新段', async () => {
    const { segments, review } = harness([
      segment({ id: 1, start_ms: 1_200_000, end_ms: 1_260_000 }),
      segment({ id: 2, start_ms: 2_400_000, end_ms: 2_460_000 }),
    ]);

    await review.onCreate(1_500_000, 1_560_000);

    expect(segments.value.map(s => s.id)).toEqual([1, 900, 2]);
    expect(review.selectedSegmentId.value).toBe(900);
  });

  it('删除走二次确认；删除当前选中段后清空选中', async () => {
    const { segments, review } = harness([segment({ id: 1 }), segment({ id: 2 })]);
    review.selectedSegmentId.value = 1;
    mocks.confirmAction.mockResolvedValue(false);
    await review.onDeleteSegment(segments.value[0]);
    expect(segments.value).toHaveLength(2); // 拒绝则不动

    mocks.confirmAction.mockResolvedValue(true);
    await review.onDeleteSegment(segments.value[0]);
    expect(segments.value.map(s => s.id)).toEqual([2]);
    expect(review.selectedSegmentId.value).toBeNull();
  });

  it('markSegmentStart 以播放位置写段起点；越过终点拦截不盲改', async () => {
    const { segments, review, updateBodies } = harness([
      segment({ id: 1, start_ms: 1_000_000, end_ms: 1_060_000 }),
    ]);
    review.selectedSegmentId.value = 1;

    await review.markSegmentStart(1_010_000);
    expect(updateBodies).toEqual([{ id: 1, body: { start_ms: 1_010_000 } }]);

    // 播放位置已在段终点之后：提示且不写
    await review.markSegmentStart(1_070_000);
    expect(mocks.ElMessage.warning).toHaveBeenCalled();
    expect(updateBodies).toHaveLength(1);

    // 未选中段：I 改为从播放头新建一段（起点=播放头，默认时长 30 秒），不再静默无效
    review.selectedSegmentId.value = null;
    await review.markSegmentStart(1_020_000);
    expect(updateBodies).toHaveLength(1); // 已有段未被写
    expect(segments.value).toHaveLength(2);
    const created = segments.value[1];
    expect(created.start_ms).toBe(1_020_000);
    expect(created.end_ms).toBe(1_050_000);
    expect(created.title).toBe('');
    expect(review.selectedSegmentId.value).toBe(created.id);
  });

  it('markSegmentEnd 以播放位置写段终点；未过起点拦截', async () => {
    const { review, updateBodies } = harness([
      segment({ id: 1, start_ms: 1_000_000, end_ms: 1_060_000 }),
    ]);
    review.selectedSegmentId.value = 1;

    await review.markSegmentEnd(1_050_000);
    expect(updateBodies).toEqual([{ id: 1, body: { end_ms: 1_050_000 } }]);

    await review.markSegmentEnd(990_000);
    expect(mocks.ElMessage.warning).toHaveBeenCalled();
    expect(updateBodies).toHaveLength(1);
  });

  it('无选中段按 O 新建段（终点=播放头，向前铺默认时长）', async () => {
    const { segments, review } = harness([]);
    await review.markSegmentEnd(1_500_000);
    expect(segments.value[0].start_ms).toBe(1_470_000);
    expect(segments.value[0].end_ms).toBe(1_500_000);
    expect(review.selectedSegmentId.value).toBe(segments.value[0].id);
  });

  it('I/O 新建段夹取到场次范围内', async () => {
    const { segments, review } = harness([]);
    // 起点 3_990_000 + 默认 30 秒超过场次终点 4_000_000：终点夹到边界
    await review.markSegmentStart(3_990_000);
    expect(segments.value[0].end_ms).toBe(4_000_000);
  });

  it('终态段（已出片/已弃用）不能改边界，给提示不写', async () => {
    const { review, updateBodies } = harness([
      segment({ id: 1, status: 'done', start_ms: 1_000_000, end_ms: 1_060_000 }),
    ]);
    review.selectedSegmentId.value = 1;
    await review.markSegmentStart(1_010_000);
    await review.markSegmentEnd(1_050_000);
    expect(updateBodies).toHaveLength(0);
    expect(mocks.ElMessage.warning).toHaveBeenCalledTimes(2);
  });

  describe('splitSegmentAt（Ctrl+K 按播放位置拆分段）', () => {
    it('选中段含播放头时拆选中段：先建后半段再改原段终点，标题带（后半），选中保持原段', async () => {
      const { segments, review, createBodies, updateBodies, writeOrder, previewedIds } = harness([
        segment({ id: 1, start_ms: 1_000_000, end_ms: 1_100_000, title: '开场' }),
      ]);
      review.selectedSegmentId.value = 1;

      await review.splitSegmentAt(1_050_000);

      // 顺序：先建后半段（播放位置到原终点），成功后才把原段终点改到播放位置
      expect(writeOrder).toEqual(['create', 'update']);
      expect(createBodies).toEqual([
        {
          sessionId: 7,
          body: { start_ms: 1_050_000, end_ms: 1_100_000, title: '开场（后半）' },
        },
      ]);
      expect(updateBodies).toEqual([{ id: 1, body: { end_ms: 1_050_000 } }]);
      expect(segments.value.find(s => s.id === 1)!.end_ms).toBe(1_050_000);
      const secondHalf = segments.value.find(s => s.id !== 1)!;
      expect(secondHalf.start_ms).toBe(1_050_000);
      expect(secondHalf.end_ms).toBe(1_100_000);
      // 选中状态保持不变（原段仍选中），也不触发预览
      expect(review.selectedSegmentId.value).toBe(1);
      expect(previewedIds).toEqual([]);
    });

    it('原标题为空时后半段标题留空', async () => {
      const { segments, review, createBodies } = harness([
        segment({ id: 1, start_ms: 1_000_000, end_ms: 1_100_000, title: '' }),
      ]);
      await review.splitSegmentAt(1_050_000);
      expect(createBodies[0]!.body.title).toBe('');
      expect(segments.value).toHaveLength(2);
    });

    it('两半任一不足最短段长时不发请求并提示', async () => {
      const { segments, review } = harness([
        segment({ id: 1, start_ms: 1_000_000, end_ms: 1_100_000 }),
      ]);
      review.selectedSegmentId.value = 1;
      await review.splitSegmentAt(1_002_000); // 前半只有 2 秒
      await review.splitSegmentAt(1_098_000); // 后半只有 2 秒
      expect(segments.value).toHaveLength(1);
      expect(mocks.ElMessage.warning).toHaveBeenCalledTimes(2);
    });

    it('播放位置不在任何可改边界段内（或只落在终态段里）时不发请求并提示', async () => {
      const { segments, review } = harness([
        segment({ id: 1, start_ms: 1_000_000, end_ms: 1_100_000 }),
        segment({ id: 2, status: 'done', start_ms: 1_200_000, end_ms: 1_300_000 }),
      ]);
      await review.splitSegmentAt(1_250_000); // 只落在已出片段里
      await review.splitSegmentAt(1_150_000); // 不在任何段里
      expect(segments.value).toHaveLength(2);
      expect(mocks.ElMessage.info).toHaveBeenCalledTimes(2);
    });

    it('播放位置落在两段交界（前一终点=后一起点）时两段都不含它，不发请求并提示', async () => {
      const { segments, review } = harness([
        segment({ id: 1, start_ms: 1_000_000, end_ms: 1_100_000 }),
        segment({ id: 2, start_ms: 1_100_000, end_ms: 1_200_000 }),
      ]);
      await review.splitSegmentAt(1_100_000);
      expect(segments.value).toHaveLength(2);
      expect(mocks.ElMessage.info).toHaveBeenCalledTimes(1);
    });

    it('选中段不可改边界（已出片）且含播放头时提示不发请求', async () => {
      const { segments, review } = harness([
        segment({ id: 1, status: 'done', start_ms: 1_000_000, end_ms: 1_100_000 }),
      ]);
      review.selectedSegmentId.value = 1;
      await review.splitSegmentAt(1_050_000);
      expect(segments.value).toHaveLength(1);
      expect(mocks.ElMessage.warning).toHaveBeenCalledTimes(1);
    });

    it('无选中段时播放位置落在恰好一个可改边界段内 → 拆那一段', async () => {
      const { segments, review, updateBodies } = harness([
        segment({ id: 1, start_ms: 1_000_000, end_ms: 1_100_000 }),
        segment({ id: 2, start_ms: 1_200_000, end_ms: 1_300_000 }),
      ]);
      await review.splitSegmentAt(1_250_000);
      expect(updateBodies).toEqual([{ id: 2, body: { end_ms: 1_250_000 } }]);
      expect(segments.value.map(s => s.id)).toEqual([1, 2, 900]);
    });

    it('第二步（改原段终点）失败（返回 null）时报错提示重叠需手动处理，后半段留在列表', async () => {
      const segments: Ref<ClipSegment[]> = ref([
        segment({ id: 1, start_ms: 1_000_000, end_ms: 1_100_000 }),
      ]);
      const session = ref({ live_session_id: 7, started_at_ms: 1_000_000 });
      const review = useClipReview({
        segments,
        session,
        sessionEndMs: ref(4_000_000),
        defaultSpanMs: ref(30_000),
        createSegment: vi.fn(
          async (_sid: number, body: { start_ms: number; end_ms: number; title: string }) =>
            segment({ id: 900, start_ms: body.start_ms, end_ms: body.end_ms, title: body.title }),
        ),
        updateSegment: vi.fn(async () => null), // 第二步写失败
        deleteSegment: vi.fn(async () => true),
        mergeSegment: vi.fn(async () => true),
        previewSegment: () => {},
      });
      await review.splitSegmentAt(1_050_000);
      expect(mocks.ElMessage.error).toHaveBeenCalledTimes(1);
      expect(String(mocks.ElMessage.error.mock.calls[0])).toContain('重叠');
      // 后半段建段已成功，与后端一致地留在列表里；原段保持原值
      expect(segments.value.map(s => s.id)).toEqual([1, 900]);
      expect(segments.value.find(s => s.id === 1)!.end_ms).toBe(1_100_000);
    });

    it('第二步写请求抛错时不吞异常，向上传播', async () => {
      const segments: Ref<ClipSegment[]> = ref([
        segment({ id: 1, start_ms: 1_000_000, end_ms: 1_100_000 }),
      ]);
      const session = ref({ live_session_id: 7, started_at_ms: 1_000_000 });
      const review = useClipReview({
        segments,
        session,
        sessionEndMs: ref(4_000_000),
        defaultSpanMs: ref(30_000),
        createSegment: vi.fn(
          async (_sid: number, body: { start_ms: number; end_ms: number; title: string }) =>
            segment({ id: 900, start_ms: body.start_ms, end_ms: body.end_ms, title: body.title }),
        ),
        updateSegment: vi.fn(async () => {
          throw new Error('network down');
        }),
        deleteSegment: vi.fn(async () => true),
        mergeSegment: vi.fn(async () => true),
        previewSegment: () => {},
      });
      await expect(review.splitSegmentAt(1_050_000)).rejects.toThrow('network down');
      // 后半段建段请求已真实发出，本地列表里留有它（与后端一致）
      expect(segments.value.some(s => s.id === 900)).toBe(true);
    });
  });

  it('selectSegment 默认联动预览；preview=false 只选中不预览', () => {
    const { review, previewedIds } = harness([segment({ id: 1 })]);

    review.selectSegment(1);
    expect(review.selectedSegmentId.value).toBe(1);
    expect(previewedIds).toEqual([1]);

    review.selectSegment(1, false);
    expect(previewedIds).toEqual([1]); // 未新增预览调用
  });

  it('resetForSession 清空选中与全部草稿', () => {
    const { review } = harness([segment({ id: 1 })]);
    review.selectedSegmentId.value = 1;
    review.drafts.value[1] = { title: 'a', startText: '0:01', endText: '0:02' };

    review.resetForSession();

    expect(review.selectedSegmentId.value).toBeNull();
    expect(review.drafts.value).toEqual({});
  });

  it('合并目标=紧邻下一行且双方可合并；确认后按场次发起合并', async () => {
    const { segments, review, mergeCalls } = harness([
      segment({ id: 1, start_ms: 1_060_000, end_ms: 1_210_000, title: '前段' }),
      segment({ id: 2, start_ms: 1_210_000, end_ms: 1_360_000, title: '后段' }),
    ]);
    expect(review.mergeTargetOf(segments.value[0])?.id).toBe(2);

    mocks.confirmAction.mockResolvedValue(true);
    await review.onMergeNext(segments.value[0]);

    expect(mocks.confirmAction).toHaveBeenCalledTimes(1);
    const confirmText = mocks.confirmAction.mock.calls[0][0] as string;
    expect(confirmText).toContain('前段');
    expect(confirmText).toContain('后段');
    expect(confirmText).toContain('1:00 ~ 6:00'); // 合并后相对区间（场起点为基准）
    expect(mergeCalls).toEqual([{ sessionId: 7, segmentId: 1, otherId: 2 }]);
  });

  it('两段间有空档时确认文案明示空档会一起进片', async () => {
    const { segments, review } = harness([
      segment({ id: 1, start_ms: 1_060_000, end_ms: 1_210_000 }),
      segment({ id: 2, start_ms: 1_270_000, end_ms: 1_360_000 }), // 与前段差 60s
    ]);
    mocks.confirmAction.mockResolvedValue(true);
    await review.onMergeNext(segments.value[0]);

    const confirmText = mocks.confirmAction.mock.calls[0][0] as string;
    expect(confirmText).toContain('60 秒空档');
  });

  it('下一行不可合并/已是最后一行时无合并目标，onMergeNext 直接返回', async () => {
    const { segments, review, mergeCalls } = harness([
      segment({ id: 1 }),
      segment({ id: 2, status: 'done' }),
      segment({ id: 3 }),
    ]);
    expect(review.mergeTargetOf(segments.value[0])).toBeNull(); // 紧邻下一段已出片
    expect(review.mergeTargetOf(segments.value[2])).toBeNull(); // 最后一行

    await review.onMergeNext(segments.value[0]);
    expect(mocks.confirmAction).not.toHaveBeenCalled();
    expect(mergeCalls).toEqual([]);
  });

  it('确认框取消不发起合并', async () => {
    const { segments, review, mergeCalls } = harness([segment({ id: 1 }), segment({ id: 2 })]);
    mocks.confirmAction.mockResolvedValue(false);

    await review.onMergeNext(segments.value[0]);

    expect(mocks.confirmAction).toHaveBeenCalledTimes(1);
    expect(mergeCalls).toEqual([]);
  });
});
