/** 直播场次与 OBS 演播室 API 客户端（清单 / 候场 / 时间线 / 场次动作 / OBS 场景）。 */

import api from './client';
import type {
  ComponentRef,
  LiveSessionListResponse,
  ObsSceneState,
  PreliveGoLiveResponse,
  PreliveStartResponse,
  PreliveState,
  SessionActionResponse,
  SessionKind,
  SessionOpenResponse,
  SessionResidualResponse,
  SessionRundownExecutionResponse,
  SessionSearchResponse,
  SessionStateFilter,
  SessionSummaryResponse,
  SessionTimelineResponse,
} from '@/types';

// 直播场次（直播控制台）
//
// `GET /live-sessions`：场次列表（倒序 + 消息数 + 话题标签；分页与开播区间筛选）。
// `POST /live-sessions/open`：开启新场次（进行中场次自动结束）。
// `POST /live-sessions/{id}/close`：结束场次（空场次整行丢弃）。
// `PATCH /live-sessions/{id}`：改场次资料（标题与备注各改各的；空串=清除该字段）。
// `PATCH /live-sessions/{id}/kind`：更正已结束场次的类型（正式 / 彩排；进行中 409）。
// `DELETE /live-sessions/{id}`：删除场次（级联清明细）。
// `GET /live-sessions/{id}/timeline`：单场时间线回看（明细行 + 事件侧合并；
// before_timestamp_ms 游标向前翻页，响应 has_more / events_pruned 指示续翻与降级）。
// `POST /live-sessions/open`：带 component_plan（期望运行全集）时，开场后把组件
// 运行态与配置态对齐到该清单（开播引导弹窗），逐项结果随 plan_report 回传。
export const liveSessionsApi = {
  list: (params?: {
    source?: string;
    kind?: SessionKind;
    q?: string;
    limit?: number;
    offset?: number;
    started_after_ms?: number;
    started_before_ms?: number;
    state?: SessionStateFilter;
  }) => api.get<LiveSessionListResponse>('/live-sessions', { params }),
  // 清单汇总：与列表同一套筛选条件算全集（不随分页）；now_ms 供进行中场次把时长截到请求时刻
  summary: (params?: {
    source?: string;
    kind?: SessionKind;
    q?: string;
    started_after_ms?: number;
    started_before_ms?: number;
    state?: SessionStateFilter;
    now_ms?: number;
  }) => api.get<SessionSummaryResponse>('/live-sessions/summary', { params }),
  // 开场必须声明类型（正式 / 彩排）
  open: (payload: { kind: SessionKind; title?: string; component_plan?: ComponentRef[] }) =>
    api.post<SessionOpenResponse>('/live-sessions/open', payload),
  // 候场倒计时：状态查询与开始/加时/改时长/立即开播/取消
  prelive: () => api.get<PreliveState>('/live-sessions/prelive'),
  startPrelive: (payload: {
    kind: SessionKind;
    title?: string;
    room_id?: string;
    platform?: string;
    duration_ms?: number;
    stream_url?: string;
    component_plan?: ComponentRef[];
  }) => api.post<PreliveStartResponse>('/live-sessions/prelive/start', payload),
  extendPrelive: (delta_ms: number) =>
    api.post<PreliveState>('/live-sessions/prelive/extend', { delta_ms }),
  setPreliveRemaining: (duration_ms: number) =>
    api.post<PreliveState>('/live-sessions/prelive/set-remaining', { duration_ms }),
  goLiveNow: () => api.post<PreliveGoLiveResponse>('/live-sessions/prelive/go-live'),
  cancelPrelive: () => api.post<PreliveState>('/live-sessions/prelive/cancel'),
  // 临时维护：候场中暂停倒计时，直播中暂停主播决策并切维护场景
  setMaintenance: (on: boolean) =>
    api.post<SessionActionResponse>('/live-sessions/maintenance', { on }),
  // 准备下播：运营请求后主播自行收尾并结束场次（重复进入后端按成功处理）
  startWrapup: () => api.post<SessionActionResponse>('/live-sessions/wrapup'),
  // 取消准备下播，回到正常直播（重复取消后端按成功处理）
  cancelWrapup: () => api.post<SessionActionResponse>('/live-sessions/wrapup/cancel'),
  // 待决残留场次（上次进程未正常退出留下的未结算场次，等用户续播或收尾）
  listResidual: () => api.get<SessionResidualResponse>('/live-sessions/residual'),
  resume: (id: number) => api.post<SessionActionResponse>(`/live-sessions/${id}/resume`),
  discardResidual: (id: number) => api.post<SessionActionResponse>(`/live-sessions/${id}/discard`),
  close: (id: number) => api.post<SessionActionResponse>(`/live-sessions/${id}/close`),
  // 改标题或备注：只带哪个改哪个，空串=清除该字段
  update: (id: number, payload: { title?: string; notes?: string }) =>
    api.patch<SessionActionResponse>(`/live-sessions/${id}`, payload),
  setKind: (id: number, kind: SessionKind) =>
    api.patch<SessionActionResponse>(`/live-sessions/${id}/kind`, { kind }),
  remove: (id: number) => api.delete<SessionActionResponse>(`/live-sessions/${id}`),
  timeline: (
    id: number,
    params?: {
      limit?: number;
      before_timestamp_ms?: number;
      after_timestamp_ms?: number;
    },
  ) => api.get<SessionTimelineResponse>(`/live-sessions/${id}/timeline`, { params }),
  // 单场内容检索（整场：明细行 + 事件侧按关键词命中，不限当前加载窗口）
  search: (id: number, params?: { q?: string; limit?: number }) =>
    api.get<SessionSearchResponse>(`/live-sessions/${id}/search`, { params }),
  // 单场流程单执行回看（rundown_transitions 事实行重放：各环节实际停留 vs 预计）
  rundownExecution: (id: number) =>
    api.get<SessionRundownExecutionResponse>(`/live-sessions/${id}/rundown-execution`),
};
export const studioApi = {
  getObsScenes: () => api.get<ObsSceneState>('/studio/obs/scenes'),
  updateObsSceneRoles: (payload: {
    countdown_scene?: string;
    live_scene?: string;
    maintenance_scene?: string;
  }) => api.put<ObsSceneState>('/studio/obs/scenes', payload),
};
