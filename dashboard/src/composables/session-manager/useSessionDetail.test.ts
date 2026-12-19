// useSessionDetail.ts 单场详情组合式的测试
//
// 覆盖：路由参数 → 选中与记录取回（404 标缺）、select 写回路径、逐场处置动作
// 落在对应端点、批量动作的结果逐场统计与消息文案。

import { effectScope, type EffectScope } from 'vue';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { commitmentsApi, liveSessionsApi } from '@/api';
import { sessionsApi } from '@/api/sessions';
import { ElMessage, ElMessageBox } from 'element-plus';
import { useSessionDetail } from '@/composables/session-manager/useSessionDetail';
import type { LiveSessionItem } from '@/types';

const replaceMock = vi.fn();
let mockParams: Record<string, string> = {};
let mockQuery: Record<string, unknown> = {};

vi.mock('vue-router', () => ({
  useRoute: () => ({ params: mockParams, query: mockQuery }),
  useRouter: () => ({ replace: replaceMock, push: vi.fn() }),
}));

vi.mock('@/api', async importOriginal => ({
  ...(await importOriginal<object>()),
  liveSessionsApi: {
    update: vi.fn(),
    setKind: vi.fn(),
    remove: vi.fn(),
    discardResidual: vi.fn(),
  },
  commitmentsApi: { resettle: vi.fn() },
  reviewApi: {
    exportUrl: vi.fn((sessionId?: number) =>
      sessionId != null ? `/api/v1/review/export?session_id=${sessionId}` : '/api/v1/review/export',
    ),
  },
}));

vi.mock('@/api/sessions', () => ({
  sessionsApi: {
    list: vi.fn(),
    summary: vi.fn(),
    record: vi.fn(),
    batchSetKind: vi.fn(),
    batchDelete: vi.fn(),
  },
}));

vi.mock('element-plus', () => ({
  ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
  ElMessageBox: { prompt: vi.fn(), confirm: vi.fn() },
}));

function sessionItem(partial: Partial<LiveSessionItem> = {}): LiveSessionItem {
  return {
    live_session_id: 7,
    source: 'manual',
    kind: 'live',
    title: '周五场',
    notes: null,
    room_id: 'room',
    platform: 'bilibili',
    started_at_ms: 9_000_000,
    ended_at_ms: 9_600_000,
    message_count: 12,
    is_active: false,
    settled_at_ms: null,
    settle_attempts: 0,
    reviewed_at_ms: null,
    overview: null,
    state: 'settled',
    settle_failure: null,
    ...partial,
  };
}

function recordResponse(item: LiveSessionItem) {
  // 断言只关心 data，axios 外壳用 as never 绕开类型噪声
  return {
    data: {
      item,
      max_settle_attempts: 3,
      counts: {
        danmaku: 81,
        speech: 412,
        gift: 2,
        super_chat: 1,
        gift_total_cny: 12.5,
        archive_lines: 6,
        commitments: 1,
        clip_segments: 2,
        clip_done: 2,
        llm_calls: 1204,
        llm_cost: 2.14,
        llm_failed: 0,
      },
      settle_report: null,
    },
  } as never;
}

const recordMock = vi.mocked(sessionsApi.record);
const batchSetKindMock = vi.mocked(sessionsApi.batchSetKind);
const batchDeleteMock = vi.mocked(sessionsApi.batchDelete);
const updateMock = vi.mocked(liveSessionsApi.update);
const setKindMock = vi.mocked(liveSessionsApi.setKind);
const removeMock = vi.mocked(liveSessionsApi.remove);
const discardMock = vi.mocked(liveSessionsApi.discardResidual);
const resettleMock = vi.mocked(commitmentsApi.resettle);
const confirmMock = vi.mocked(ElMessageBox.confirm);
const changedMock = vi.fn();

describe('useSessionDetail', () => {
  let scope: EffectScope;

  beforeEach(() => {
    mockParams = {};
    mockQuery = {};
    scope = effectScope();
    recordMock.mockResolvedValue(recordResponse(sessionItem()));
    updateMock.mockResolvedValue({ data: { success: true, detail: 'ok' } } as never);
    setKindMock.mockResolvedValue({ data: { success: true, detail: 'ok' } } as never);
    removeMock.mockResolvedValue({ data: { success: true, detail: 'ok' } } as never);
    discardMock.mockResolvedValue({ data: { success: true, detail: 'ok' } } as never);
    resettleMock.mockResolvedValue({ data: { success: true, detail: 'ok' } } as never);
  });

  afterEach(() => {
    scope.stop();
    vi.clearAllMocks();
  });

  function mount() {
    return scope.run(() => useSessionDetail({ onChanged: changedMock }))!;
  }

  it('路由参数 sessionId → 取那场的记录', async () => {
    mockParams = { sessionId: '42' };
    recordMock.mockResolvedValue(recordResponse(sessionItem({ live_session_id: 42 })));
    const composable = mount();
    await vi.waitFor(() => expect(composable.record.value).not.toBeNull());
    expect(recordMock).toHaveBeenCalledWith(42);
    expect(composable.record.value?.item.live_session_id).toBe(42);
  });

  it('路径没有场次段时选中为空，不取记录', () => {
    mount();
    expect(recordMock).not.toHaveBeenCalled();
  });

  it('记录 404 → 标缺并清空记录；别的错误只报错', async () => {
    mockParams = { sessionId: '99' };
    recordMock.mockRejectedValueOnce({ response: { status: 404 } });
    const composable = mount();
    await vi.waitFor(() => expect(composable.recordMissing.value).toBe(true));
    expect(composable.record.value).toBeNull();
  });

  it('select：写入 /sessions/:id 路径并保留筛选参数；清除选中回 /sessions', () => {
    mockQuery = { state: 'needs_attention' };
    const composable = mount();
    composable.select(9);
    expect(replaceMock).toHaveBeenCalledWith({
      path: '/sessions/9',
      query: { state: 'needs_attention' },
    });
    composable.select(null);
    expect(replaceMock).toHaveBeenCalledWith({
      path: '/sessions',
      query: { state: 'needs_attention' },
    });
  });

  it('改标题落在 update 端点：去首尾空白，空串即清除标题', async () => {
    const composable = mount();
    await composable.saveTitle(sessionItem(), '  周年场  ');
    expect(updateMock).toHaveBeenCalledWith(7, { title: '周年场' });
    await composable.saveTitle(sessionItem(), '   ');
    expect(updateMock).toHaveBeenLastCalledWith(7, { title: '' });
  });

  it('写备注落在 update 端点并回调 onChanged', async () => {
    mockParams = { sessionId: '7' };
    const composable = mount();
    await vi.waitFor(() => expect(composable.record.value).not.toBeNull());
    changedMock.mockClear();
    await composable.saveNotes(sessionItem(), '  备注  ');
    expect(updateMock).toHaveBeenCalledWith(7, { notes: '备注' });
    expect(changedMock).toHaveBeenCalled();
  });

  it('重新整理落在记忆页 resettle 端点', async () => {
    mockParams = { sessionId: '7' };
    const composable = mount();
    await vi.waitFor(() => expect(composable.record.value).not.toBeNull());
    await composable.resettle(sessionItem());
    expect(resettleMock).toHaveBeenCalledWith(7);
  });

  it('删除需确认；确认后删除并清空选中', async () => {
    mockParams = { sessionId: '7' };
    confirmMock.mockResolvedValue({} as never);
    const composable = mount();
    await vi.waitFor(() => expect(composable.record.value).not.toBeNull());
    await composable.removeSession(sessionItem());
    expect(removeMock).toHaveBeenCalledWith(7);
    expect(replaceMock).toHaveBeenCalledWith({ path: '/sessions', query: {} });
  });

  it('收尾残留落在 discard 端点；取消确认不动', async () => {
    mockParams = { sessionId: '7' };
    confirmMock.mockRejectedValueOnce(new Error('cancel'));
    const composable = mount();
    await vi.waitFor(() => expect(composable.record.value).not.toBeNull());
    await composable.discardResidual(sessionItem());
    expect(discardMock).not.toHaveBeenCalled();
    confirmMock.mockResolvedValueOnce({} as never);
    await composable.discardResidual(sessionItem());
    expect(discardMock).toHaveBeenCalledWith(7);
  });

  it('批量改类型：确认后走批量端点，结果逐场统计成一条消息', async () => {
    confirmMock.mockResolvedValue({} as never);
    batchSetKindMock.mockResolvedValue({
      data: {
        results: [
          { live_session_id: 1, outcome: 'changed', detail: '' },
          { live_session_id: 2, outcome: 'unchanged', detail: '' },
          { live_session_id: 3, outcome: 'failed', detail: '进行中的场次不能改类型' },
        ],
      },
    } as never);
    const composable = mount();
    await composable.batchSetKind([1, 2, 3], 'rehearsal');
    expect(batchSetKindMock).toHaveBeenCalledWith([1, 2, 3], 'rehearsal');
    expect(ElMessage.warning).toHaveBeenCalledWith(
      '已改 1 场；1 场本来就是彩排；1 场改不了（#3 进行中的场次不能改类型）',
    );
    expect(changedMock).toHaveBeenCalled();
  });

  it('批量删除：全部成功给成功消息', async () => {
    confirmMock.mockResolvedValue({} as never);
    batchDeleteMock.mockResolvedValue({
      data: {
        results: [
          { live_session_id: 1, outcome: 'changed', detail: '' },
          { live_session_id: 2, outcome: 'changed', detail: '' },
        ],
      },
    } as never);
    const composable = mount();
    await composable.batchDelete([1, 2]);
    expect(batchDeleteMock).toHaveBeenCalledWith([1, 2]);
    expect(ElMessage.success).toHaveBeenCalledWith('已删除 2 场');
  });

  it('导出：接口单场化，取勾选列表第一场；没给勾选时用当前选中那场', () => {
    mockParams = { sessionId: '7' };
    const composable = mount();
    expect(composable.exportUrl([3, 4])).toBe('/api/v1/review/export?session_id=3');
    expect(composable.exportUrl()).toBe('/api/v1/review/export?session_id=7');
  });
});
