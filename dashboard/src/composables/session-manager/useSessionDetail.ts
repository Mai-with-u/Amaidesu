/**
 * 场次管理页：单场详情的选中与处置动作。
 *
 * 选中与深链：选中场次主键来自路由参数 `/sessions/:sessionId`（写入用
 * `router.replace`，不堆历史记录，筛选参数原样保留）；组合式 watch 路由参数，
 * 页面被 keep-alive 缓存期间地址变了也跟上。场次记录 `GET /live-sessions/{id}/record`
 * 与主清单互不依赖——被筛掉的场次深链进来也能看详情；404 时提示并清空详情。
 *
 * 处置动作都落在既有端点上，不新造机制：
 * - 改标题 / 改备注：`PATCH /live-sessions/{id}`（空串=清除）
 * - 改类型（单场）：`PATCH /live-sessions/{id}/kind`
 * - 删除：`DELETE /live-sessions/{id}`；收尾残留：`POST /live-sessions/{id}/discard`
 * - 重新整理：`POST /memory/settle/{id}/resettle`（"标记已审"是记忆页审核动作的收尾，
 *   不在这页）
 * - 重新生成概览与标题：`POST /live-sessions/{id}/overview`（同步长请求，进行中场次拒绝）
 * - 批量改类型 / 批量删除：`POST /live-sessions/batch/set-kind|delete`，结果逐场回报
 * - 导出数据包：复盘页的导出端点（地址由 reviewApi.exportUrl 拼）
 *
 * keep-alive 生命周期语义：本组合式不注册 onMounted / onActivated，不含定时器与
 * 订阅；记录的取回由路由参数 watch 驱动，切回页面时由页面层调用
 * `reloadRecord()` 拿最新的计数与状态。
 */
import { computed, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { ElMessage, ElMessageBox } from 'element-plus';
import { commitmentsApi, liveSessionsApi, reviewApi } from '@/api';
import { sessionsApi } from '@/api/sessions';
import { getApiErrorMessage, getApiErrorStatus } from '@/utils/apiError';
import { kindLabel } from '@/utils/sessionManager';
import type { SessionBatchOutcome, SessionRecordResponse } from '@/types/session';
import type { LiveSessionItem, SessionKind } from '@/types';

export interface UseSessionDetailOptions {
  /** 任一场次数据发生变化（改 / 删 / 整理）后由页面回调，刷新清单与需处理清单 */
  onChanged: () => Promise<void> | void;
}

export function useSessionDetail(options: UseSessionDetailOptions) {
  const { onChanged } = options;
  const route = useRoute();
  const router = useRouter();

  // -------------------- 选中与深链 --------------------

  /** 当前选中的场次主键（路由路径段；不在 /sessions/:id 时为 null） */
  const selectedId = computed<number | null>(() => {
    const raw = route.params.sessionId;
    if (typeof raw !== 'string') return null;
    const id = Number(raw);
    return Number.isFinite(id) && id > 0 ? id : null;
  });

  /** 选中某场（null = 清除选中回列表）：replace 不堆历史，筛选参数保留 */
  function select(id: number | null): void {
    const path = id == null ? '/sessions' : `/sessions/${id}`;
    void router.replace({ path, query: route.query });
  }

  // -------------------- 场次记录 --------------------

  const record = ref<SessionRecordResponse | null>(null);
  const recordLoading = ref(false);
  /** 深链指向不存在的场次（404）时置位，详情面板给出提示 */
  const recordMissing = ref(false);

  async function loadRecord(id: number): Promise<void> {
    recordLoading.value = true;
    const seq = ++recordSeq;
    try {
      const response = await sessionsApi.record(id);
      if (seq !== recordSeq) return;
      record.value = response.data;
      recordMissing.value = false;
    } catch (error) {
      if (seq !== recordSeq) return;
      if (getApiErrorStatus(error) === 404) {
        recordMissing.value = true;
        record.value = null;
      } else {
        ElMessage.error(getApiErrorMessage(error, '场次详情加载失败'));
      }
    } finally {
      if (seq === recordSeq) recordLoading.value = false;
    }
  }

  let recordSeq = 0;

  /** 按当前选中重取记录（处置动作后与切回页面时用） */
  async function reloadRecord(): Promise<void> {
    if (selectedId.value != null) await loadRecord(selectedId.value);
  }

  watch(
    selectedId,
    id => {
      if (id == null) {
        record.value = null;
        recordMissing.value = false;
        return;
      }
      void loadRecord(id);
    },
    { immediate: true },
  );

  /** 处置动作后的收尾：重取记录 + 回调页面刷新清单 */
  async function afterMutation(): Promise<void> {
    await Promise.all([reloadRecord(), onChanged()]);
  }

  // -------------------- 资料编辑 --------------------

  /** 改标题（空串=清除标题，回到未命名）：内容由详情面板的就地输入框给过来 */
  async function saveTitle(item: LiveSessionItem, title: string): Promise<void> {
    const next = title.trim();
    try {
      await liveSessionsApi.update(item.live_session_id, { title: next });
      ElMessage.success(next ? '场次已重命名' : '场次标题已清除');
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '重命名失败'));
      return;
    }
    await afterMutation();
  }

  /** 写备注（空串=清除备注）：内容由详情面板的输入框给过来 */
  async function saveNotes(item: LiveSessionItem, notes: string): Promise<void> {
    try {
      await liveSessionsApi.update(item.live_session_id, { notes: notes.trim() });
      ElMessage.success('备注已保存');
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '备注保存失败'));
      return;
    }
    await afterMutation();
  }

  // -------------------- 概览重新生成 --------------------

  /** 概览与标题生成中（详情面板的"重新生成"按钮转 loading） */
  const regenerating = ref(false);

  /**
   * 重新生成这一场的概览与标题（POST /live-sessions/{id}/overview，覆盖旧值）。
   * 同步长请求，按钮 loading 期间不可重复触发；成功后重取记录与清单（标题也变了）。
   */
  async function regenerateOverview(item: LiveSessionItem): Promise<void> {
    if (regenerating.value) return;
    regenerating.value = true;
    try {
      await sessionsApi.regenerateOverview(item.live_session_id);
      ElMessage.success('概览与标题已重新生成');
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '概览生成失败'));
      return;
    } finally {
      regenerating.value = false;
    }
    await afterMutation();
  }

  /**
   * 更正类型（正式 ↔ 彩排）：类型决定这场的回顾进哪条记忆线、要不要对外同步，
   * 改前确认一次后果。
   */
  async function changeKind(item: LiveSessionItem): Promise<void> {
    const next: SessionKind = item.kind === 'live' ? 'rehearsal' : 'live';
    const hint =
      next === 'live'
        ? '改为正式后，这场的回顾会进正式直播的记忆线（下次正式开播可能被当成上一场）。'
        : '改为彩排后，这场的回顾只在彩排时被读到，正式开播不再把它当成上一场。';
    const confirmed = await ElMessageBox.confirm(hint, `改为${kindLabel(next)}`, {
      confirmButtonText: '确定',
      cancelButtonText: '取消',
    })
      .then(() => true)
      .catch(() => false);
    if (!confirmed) return;
    try {
      await liveSessionsApi.setKind(item.live_session_id, next);
      ElMessage.success(`场次已改为${kindLabel(next)}`);
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '修改类型失败'));
      return;
    }
    await afterMutation();
  }

  /** 删除场次：级联清除该场明细，承诺不随场次删除（这条要说在确认里） */
  async function removeSession(item: LiveSessionItem): Promise<void> {
    const confirmed = await ElMessageBox.confirm(
      `删除「${item.title ?? `场次 #${item.live_session_id}`}」及其全部明细？此操作不可撤销。` +
        '该场登记过的承诺不受影响。',
      '删除场次',
      { confirmButtonText: '删除', cancelButtonText: '取消', type: 'warning' },
    )
      .then(() => true)
      .catch(() => false);
    if (!confirmed) return;
    try {
      await liveSessionsApi.remove(item.live_session_id);
      ElMessage.success('场次已删除');
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '删除失败'));
      return;
    }
    if (selectedId.value === item.live_session_id) select(null);
    await onChanged();
  }

  /** 收尾残留场次：确认放弃续播后按未播处理（异常退出留下的未结算场次） */
  async function discardResidual(item: LiveSessionItem): Promise<void> {
    const confirmed = await ElMessageBox.confirm(
      `这场是上次异常退出留下的残留场次（没有正常下播）。确认收尾吗？收尾后这场按未播出处理，可以正常删除。`,
      '收尾残留场次',
      { confirmButtonText: '收尾这场', cancelButtonText: '取消' },
    )
      .then(() => true)
      .catch(() => false);
    if (!confirmed) return;
    try {
      await liveSessionsApi.discardResidual(item.live_session_id);
      ElMessage.success('残留场次已收尾');
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '收尾失败'));
      return;
    }
    await afterMutation();
  }

  /** 重新整理：把这场放回待整理队列（整理产物要重跑），直接执行不确认 */
  async function resettle(item: LiveSessionItem): Promise<void> {
    try {
      await commitmentsApi.resettle(item.live_session_id);
      ElMessage.success('已排回待整理');
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '重新整理失败'));
      return;
    }
    await afterMutation();
  }

  // -------------------- 批量处置（结果逐场回报） --------------------

  /** 把逐场结果拼成一条消息："已改 N 场；M 场本来就是正式；K 场改不了（逐场原因）" */
  function batchMessage(
    results: SessionBatchOutcome[],
    doneText: string,
    unchangedNoun: string,
    failedText: string,
  ): { text: string; hasFailure: boolean } {
    const changed = results.filter(result => result.outcome === 'changed').length;
    const unchanged = results.filter(result => result.outcome === 'unchanged');
    const failed = results.filter(result => result.outcome === 'failed');
    const parts: string[] = [];
    if (changed) parts.push(doneText.replace('{n}', String(changed)));
    if (unchanged.length) parts.push(`${unchanged.length} 场本来就是${unchangedNoun}`);
    const reasons = failed.map(result => `#${result.live_session_id} ${result.detail}`).join('；');
    if (failed.length) parts.push(`${failed.length} 场${failedText}（${reasons}）`);
    return { text: parts.join('；'), hasFailure: failed.length > 0 };
  }

  /** 批量改类型：改前确认一次后果，结果逐场回报成一条消息 */
  async function batchSetKind(ids: number[], kind: SessionKind): Promise<void> {
    if (!ids.length) {
      ElMessage.info('先勾选要改类型的场次');
      return;
    }
    const confirmed = await ElMessageBox.confirm(
      `把选中的 ${ids.length} 场都改为${kindLabel(kind)}？改类型会动到这场已登记的记录（改成彩排会清掉本场档案与承诺）。`,
      '批量改类型',
      { confirmButtonText: '确定', cancelButtonText: '取消', type: 'warning' },
    )
      .then(() => true)
      .catch(() => false);
    if (!confirmed) return;
    try {
      const response = await sessionsApi.batchSetKind(ids, kind);
      const { text, hasFailure } = batchMessage(
        response.data.results,
        '已改 {n} 场',
        kindLabel(kind),
        '改不了',
      );
      if (hasFailure) ElMessage.warning(text);
      else ElMessage.success(text || '批量改类型完成');
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '批量改类型失败'));
      return;
    }
    await onChanged();
  }

  /** 批量删除：每场单独确认会打断操作（不可撤销的动作用一条确认兜住），结果逐场回报 */
  async function batchDelete(ids: number[]): Promise<void> {
    if (!ids.length) {
      ElMessage.info('先勾选要删除的场次');
      return;
    }
    const confirmed = await ElMessageBox.confirm(
      `删除选中的 ${ids.length} 场及其全部明细？此操作不可撤销。这些场次登记过的承诺不受影响。`,
      '批量删除场次',
      { confirmButtonText: '删除', cancelButtonText: '取消', type: 'warning' },
    )
      .then(() => true)
      .catch(() => false);
    if (!confirmed) return;
    try {
      const response = await sessionsApi.batchDelete(ids);
      const { text, hasFailure } = batchMessage(
        response.data.results,
        '已删除 {n} 场',
        '',
        '删不掉',
      );
      if (hasFailure) ElMessage.warning(text);
      else ElMessage.success(text || '批量删除完成');
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '批量删除失败'));
      return;
    }
    if (selectedId.value != null && ids.includes(selectedId.value)) select(null);
    await onChanged();
  }

  // -------------------- 导出 --------------------

  /**
   * 导出所选场次的数据包地址（复盘页的导出端点，接口已单场化——多场勾选时只导出
   * 勾选列表中的第一场）；没勾选返回 null。
   */
  function exportUrl(ids: number[] = []): string | null {
    const target = ids.length ? ids : selectedId.value != null ? [selectedId.value] : [];
    if (!target.length) {
      ElMessage.info('先勾选要导出的场次');
      return null;
    }
    return reviewApi.exportUrl(target[0]);
  }

  return {
    selectedId,
    select,
    record,
    recordLoading,
    recordMissing,
    reloadRecord,
    saveTitle,
    saveNotes,
    regenerating,
    regenerateOverview,
    changeKind,
    removeSession,
    discardResidual,
    resettle,
    batchSetKind,
    batchDelete,
    exportUrl,
  };
}
