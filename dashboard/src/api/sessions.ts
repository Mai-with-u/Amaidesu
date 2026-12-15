/**
 * 场次管理 API 客户端：单场记录与本页新增的处置端点。
 *
 * 清单与汇总走 api/index.ts 的 `liveSessionsApi`（同一个端点只有一份客户端）；
 * 逐场处置（改名 / 备注 / 改类型 / 删除 / 收尾残留 / 重新整理）也用既有的
 * `liveSessionsApi` 与 `commitmentsApi`，这里放本页新增的端点。
 */
import api from '@/api';
import type { SessionKind } from '@/types';
import type {
  SessionBatchResponse,
  SessionOverviewRegenerateResponse,
  SessionRecordResponse,
} from '@/types/session';

export const sessionsApi = {
  // 单场记录：场次行 + 事实计数 + 整理报告（与清单互不依赖，被筛掉的场次也能看详情）
  record: (id: number) => api.get<SessionRecordResponse>(`/live-sessions/${id}/record`),
  // 批量改类型：后端逐场处理，结果逐场回报（changed / unchanged / failed）
  batchSetKind: (ids: number[], kind: SessionKind) =>
    api.post<SessionBatchResponse>('/live-sessions/batch/set-kind', { ids, kind }),
  // 批量删除：响应形状与批量改类型相同
  batchDelete: (ids: number[]) =>
    api.post<SessionBatchResponse>('/live-sessions/batch/delete', { ids }),
  // 重新生成概览与标题：同步长请求（一次概览模型调用 + 一次标题模型调用），
  // 典型十几秒到一分钟，单独放宽超时（先例：整场回放台词的 TTS 试播 60s）
  regenerateOverview: (id: number) =>
    api.post<SessionOverviewRegenerateResponse>(`/live-sessions/${id}/overview`, undefined, {
      timeout: 120000,
    }),
};
