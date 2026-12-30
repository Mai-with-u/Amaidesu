/** 观众 API 客户端（列表 / 分析 / 档案 / 身份人工处理）。 */

import api from './client';
import type {
  ForgetListCountResponse,
  ForgetListRemoveResponse,
  PendingViewersResponse,
  ViewerActivityDays,
  ViewerContributions,
  ViewerDeleteResponse,
  ViewerDetail,
  ViewerDialogueResponse,
  ViewerIdentityActionResponse,
  ViewerInsights,
  ViewerListResponse,
  ViewerSessionsResponse,
} from '@/types';

// 观众（列表 / 分析 / 档案 / 对话 / 贡献 / 场次 / 身份人工处理）
//
// `GET /viewers`：观众列表（搜索/排序/分页，total 为命中搜索的全计数，
// 首页"观众总数"也取 total）。
// `GET /viewers/insights`：活跃分桶 + 回复覆盖 + 按天弹幕量（互动分析页）。
// `GET /viewers/{viewerId}...`：单观众档案与明细聚合（详情页三 tab 的读取接口），
// 按内部观众 ID 定位——同一位观众可能有账号 ID 与开放平台 ID 两种外部 ID。
// `GET /viewers/pending` + `POST /viewers/{viewerId}/merge|keep|unlink`：
// 与老观众同名、待人工确认的观众，及合并 / 保持新建 / 取消关联。
export const viewersApi = {
  list: (params?: {
    search?: string;
    order_by?: string;
    order_dir?: 'ASC' | 'DESC';
    active_within?: 'today' | 'week';
    /** 为 true 时排除模拟观众；不传（默认）不过滤 */
    exclude_simulated?: boolean;
    limit?: number;
    offset?: number;
  }) => api.get<ViewerListResponse>('/viewers', { params }),
  insights: (params?: { days?: number }) =>
    api.get<ViewerInsights>('/viewers/insights', { params }),
  detail: (viewerId: number) => api.get<ViewerDetail>(`/viewers/${viewerId}`),
  messages: (viewerId: number, params?: { before_timestamp_ms?: number; limit?: number }) =>
    api.get<ViewerDialogueResponse>(`/viewers/${viewerId}/messages`, { params }),
  contributions: (viewerId: number, params?: { limit?: number }) =>
    api.get<ViewerContributions>(`/viewers/${viewerId}/contributions`, { params }),
  sessions: (viewerId: number) => api.get<ViewerSessionsResponse>(`/viewers/${viewerId}/sessions`),
  /** 逐日发言计数（本地日连续序列，档案页活跃热力图数据源） */
  getActivityDays: (viewerId: number, params?: { days?: number }) =>
    api.get<ViewerActivityDays>(`/viewers/${viewerId}/activity-days`, { params }),
  pending: (params?: { limit?: number; offset?: number }) =>
    api.get<PendingViewersResponse>('/viewers/pending', { params }),
  merge: (viewerId: number, targetViewerId: number) =>
    api.post<ViewerIdentityActionResponse>(`/viewers/${viewerId}/merge`, {
      target_viewer_id: targetViewerId,
    }),
  keepSeparate: (viewerId: number) =>
    api.post<ViewerIdentityActionResponse>(`/viewers/${viewerId}/keep`),
  unlink: (viewerId: number, idKind: 'account' | 'open') =>
    api.post<ViewerIdentityActionResponse>(`/viewers/${viewerId}/unlink`, { id_kind: idKind }),
  retractForget: (viewerId: number) =>
    api.post<ViewerIdentityActionResponse>(`/viewers/${viewerId}/retract-forget`),
  remove: (viewerId: number, addToForgetList = false) =>
    api.delete<ViewerDeleteResponse>(`/viewers/${viewerId}`, {
      params: { add_to_forget_list: addToForgetList },
    }),
  getForgetListCount: () => api.get<ForgetListCountResponse>('/viewers/forget-list'),
  removeFromForgetList: (idKind: 'account' | 'open', externalId: string) =>
    api.post<ForgetListRemoveResponse>('/viewers/forget-list/remove', {
      id_kind: idKind,
      external_id: externalId,
    }),
};
