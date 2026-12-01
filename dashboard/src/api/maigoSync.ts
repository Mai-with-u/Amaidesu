/**
 * Maigo 同步 API 客户端：桥接器运行态 / 历史回填 / 待补推欠账 / 分支在线态，
 * 以及同步内容页签（出账回填明细 / 签入留档 / 接收留档）。
 *
 * 独立成模块沿用 api/clips.ts 的拆域先例：本域端点只服务「Maigo 同步」页，
 * 复用共享 axios 实例（超时与全局行为一致），仅按域收拢端点定义。
 */
import api from '@/api';
import type {
  MaigoBackfillStatus,
  MaigoCheckinDetailResponse,
  MaigoCheckinsResponse,
  MaigoL0RecordsResponse,
  MaigoL0SessionsResponse,
  MaigoL2Response,
  MaigoPendingCheckinItem,
  MaigoPushedL1Response,
  MaigoReceivedResponse,
  MaigoRemoteOverview,
  MaigoSyncStatus,
} from '@/types/maigoSync';

// 全部端点只读；[maigo_sync] 未启用或读取服务未接线时按 available=false 降级，不会 4xx/5xx
export const maigoSyncApi = {
  getStatus: () => api.get<MaigoSyncStatus>('/maigo-sync/status'),
  getBackfill: () => api.get<MaigoBackfillStatus>('/maigo-sync/backfill'),
  listPending: () => api.get<{ items: MaigoPendingCheckinItem[] }>('/maigo-sync/pending'),
  getRemoteOverview: () => api.get<MaigoRemoteOverview>('/maigo-sync/remote-overview'),

  // 同步内容页签：limit/offset 分页（后端上限 200）
  listPushedL1: (limit: number, offset: number) =>
    api.get<MaigoPushedL1Response>('/maigo-sync/content/backfill/l1', {
      params: { limit, offset },
    }),
  listPushedL0Sessions: (limit: number, offset: number) =>
    api.get<MaigoL0SessionsResponse>('/maigo-sync/content/backfill/l0', {
      params: { limit, offset },
    }),
  getPushedL0Records: (liveSessionId: number) =>
    api.get<MaigoL0RecordsResponse>(
      `/maigo-sync/content/backfill/l0/${encodeURIComponent(liveSessionId)}`,
    ),
  listPushedL2: (limit: number, offset: number) =>
    api.get<MaigoL2Response>('/maigo-sync/content/backfill/l2', { params: { limit, offset } }),
  listCheckins: (limit: number, offset: number) =>
    api.get<MaigoCheckinsResponse>('/maigo-sync/content/checkins', { params: { limit, offset } }),
  getCheckin: (liveSessionId: number) =>
    api.get<MaigoCheckinDetailResponse>(
      `/maigo-sync/content/checkins/${encodeURIComponent(liveSessionId)}`,
    ),
  listReceived: (limit: number, offset: number, kind = '') =>
    api.get<MaigoReceivedResponse>('/maigo-sync/content/received', {
      params: { limit, offset, kind },
    }),
};
