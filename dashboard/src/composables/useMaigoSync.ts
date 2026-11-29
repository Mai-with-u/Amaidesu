/**
 * 「Maigo 同步」页数据面：四源聚合（桥接器状态 / 回填进度 / 待补推欠账 / 分支在线态）。
 *
 * 生命周期语义：页面在 keep-alive 内——首屏数据由 setup 里的 refresh(true) 拉取，
 * 周期保鲜交给 useKeepAlivePolling（激活态 3s 轮询、失活态停止）；
 * 轮询为静默模式，失败只写 loadError 不弹消息。
 */
import { ref } from 'vue';
import { maigoSyncApi } from '@/api/maigoSync';
import type {
  MaigoBackfillStatus,
  MaigoPendingCheckinItem,
  MaigoRemoteOverview,
  MaigoSyncStatus,
} from '@/types/maigoSync';
import { getApiErrorMessage } from '@/utils/apiError';
import { useKeepAlivePolling } from '@/composables/useKeepAlivePolling';

export const MAIGO_SYNC_POLL_INTERVAL_MS = 3_000;

export function useMaigoSync() {
  const status = ref<MaigoSyncStatus | null>(null);
  const backfill = ref<MaigoBackfillStatus | null>(null);
  const pending = ref<MaigoPendingCheckinItem[]>([]);
  const remote = ref<MaigoRemoteOverview | null>(null);
  const loading = ref(false);
  const loadError = ref('');

  /** 拉取四源数据；silent=true（轮询路径）失败不弹消息，只写 loadError */
  async function refresh(silent = false): Promise<void> {
    if (!silent) loading.value = true;
    const [statusRes, backfillRes, pendingRes, remoteRes] = await Promise.allSettled([
      maigoSyncApi.getStatus(),
      maigoSyncApi.getBackfill(),
      maigoSyncApi.listPending(),
      maigoSyncApi.getRemoteOverview(),
    ]);
    let firstError = '';
    if (statusRes.status === 'fulfilled') {
      status.value = statusRes.value.data;
    } else {
      firstError ||= getApiErrorMessage(statusRes.reason, '同步状态读取失败');
    }
    if (backfillRes.status === 'fulfilled') {
      backfill.value = backfillRes.value.data;
    } else {
      firstError ||= getApiErrorMessage(backfillRes.reason, '回填进度读取失败');
    }
    if (pendingRes.status === 'fulfilled') {
      pending.value = pendingRes.value.data.items;
    } else {
      firstError ||= getApiErrorMessage(pendingRes.reason, '待补推队列读取失败');
    }
    if (remoteRes.status === 'fulfilled') {
      remote.value = remoteRes.value.data;
    } else {
      firstError ||= getApiErrorMessage(remoteRes.reason, 'MaiGO 分支在线态读取失败');
    }
    loadError.value = firstError;
    if (!silent) loading.value = false;
  }

  void refresh(true);
  useKeepAlivePolling(refresh, MAIGO_SYNC_POLL_INTERVAL_MS, { args: [true] as const });

  return { status, backfill, pending, remote, loading, loadError, refresh };
}
