/**
 * Maigo 同步 API 客户端：桥接器运行态 / 历史回填 / 待补推欠账 / 分支在线态。
 *
 * 独立成模块沿用 api/clips.ts 的拆域先例：本域端点只服务「Maigo 同步」页，
 * 复用共享 axios 实例（超时与全局行为一致），仅按域收拢端点定义。
 */
import api from '@/api';
import type {
  MaigoBackfillStatus,
  MaigoPendingCheckinItem,
  MaigoRemoteOverview,
  MaigoSyncStatus,
} from '@/types/maigoSync';

// 四个端点全部只读；[maigo_sync] 未启用时 status 回 assembled=false，其余回空数据，不会 4xx/5xx
export const maigoSyncApi = {
  getStatus: () => api.get<MaigoSyncStatus>('/maigo-sync/status'),
  getBackfill: () => api.get<MaigoBackfillStatus>('/maigo-sync/backfill'),
  listPending: () => api.get<{ items: MaigoPendingCheckinItem[] }>('/maigo-sync/pending'),
  getRemoteOverview: () => api.get<MaigoRemoteOverview>('/maigo-sync/remote-overview'),
};
