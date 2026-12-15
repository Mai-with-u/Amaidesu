/**
 * 「Maigo 同步」页查询接口：核心三源（桥接器状态 / 回填进度 / 待补推队列）+ 远端在线态。
 *
 * 生命周期语义：页面在 keep-alive 内——首屏数据由 setup 里的 refresh(true) 拉取，
 * 周期保鲜交给 useKeepAlivePolling（激活态轮询、失活态停止、paused 可在激活态内
 * 挂起）；轮询为静默模式，失败只写 loadError 不弹消息。
 *
 * 轮询拆快慢两路：核心三源走 3s 快路；MaiGO 远端分支在线态是一次跨进程 HTTP 查询
 * （远端离线时还伴随超时等待），放快路会拖慢记录刷新频率，独立走 30s 慢路。
 */
import { ref, type Ref } from 'vue';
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
export const MAIGO_REMOTE_POLL_INTERVAL_MS = 30_000;

export interface UseMaigoSyncOptions {
  /** 激活态下的轮询暂停开关（如同步内容页签激活时挂起记录轮询）；不传则不暂停 */
  paused?: Ref<boolean>;
}

export function useMaigoSync(options: UseMaigoSyncOptions = {}) {
  const status = ref<MaigoSyncStatus | null>(null);
  const backfill = ref<MaigoBackfillStatus | null>(null);
  const pending = ref<MaigoPendingCheckinItem[]>([]);
  const remote = ref<MaigoRemoteOverview | null>(null);
  const loading = ref(false);
  const loadError = ref('');

  /** 拉取核心三源（status/backfill/pending）；silent=true（轮询路径）失败不弹消息，只写 loadError */
  async function refreshCore(silent = false): Promise<void> {
    if (!silent) loading.value = true;
    const [statusRes, backfillRes, pendingRes] = await Promise.allSettled([
      maigoSyncApi.getStatus(),
      maigoSyncApi.getBackfill(),
      maigoSyncApi.listPending(),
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
    loadError.value = firstError;
    if (!silent) loading.value = false;
  }

  /** 拉取 MaiGO 远端分支在线态；查询失败走 remote.ok=false 的既有离线展示，不混入 loadError */
  async function refreshRemote(): Promise<void> {
    try {
      const remoteRes = await maigoSyncApi.getRemoteOverview();
      remote.value = remoteRes.data;
    } catch (reason: unknown) {
      remote.value = {
        ok: false,
        error: getApiErrorMessage(reason, 'MaiGO 分支在线态读取失败'),
        branches: [],
        recent_sessions: [],
      };
    }
  }

  /** 手动刷新入口：核心三源 + 远端在线态一次拉齐（页头刷新按钮用） */
  async function refresh(silent = false): Promise<void> {
    await Promise.all([refreshCore(silent), refreshRemote()]);
  }

  void refresh(true);
  useKeepAlivePolling(refreshCore, MAIGO_SYNC_POLL_INTERVAL_MS, {
    args: [true] as const,
    paused: options.paused,
  });
  useKeepAlivePolling(refreshRemote, MAIGO_REMOTE_POLL_INTERVAL_MS, { paused: options.paused });

  return { status, backfill, pending, remote, loading, loadError, refresh };
}
