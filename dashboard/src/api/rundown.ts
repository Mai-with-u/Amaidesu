/** 流程单 API 客户端（运行态控制 + 流程单库）。 */

import api from './client';
import type {
  RundownControlRequest,
  RundownControlResponse,
  RundownDefinition,
  RundownListResponse,
  RundownMutateResponse,
  RundownStateResponse,
  RundownTemplateResponse,
} from '@/types';

export const rundownApi = {
  getState: () => api.get<RundownStateResponse>('/rundown/state'),
  control: (request: RundownControlRequest) =>
    api.post<RundownControlResponse>('/rundown/control', request),

  // 流程单库（列表 / 模板 / upsert / 删除 / 复制 / 设为当前）
  //
  // upsert 保存的流程单正是直播运行中的那份时，后端会直写运行态
  // （进度按环节 id 对齐）；新建不带 id（服务端生成）。activate 落盘配置
  // 并对在线主播 Agent 热切运行态，成功文案以后端 message 为准。
  listRundowns: () => api.get<RundownListResponse>('/rundowns'),
  getTemplate: () => api.get<RundownTemplateResponse>('/rundowns/template'),
  upsert: (definition: RundownDefinition) =>
    api.post<RundownMutateResponse>('/rundowns', definition),
  remove: (rundownId: string) => api.delete<RundownMutateResponse>(`/rundowns/${rundownId}`),
  duplicate: (rundownId: string) =>
    api.post<RundownMutateResponse>(`/rundowns/${rundownId}/duplicate`),
  activate: (rundownId: string) =>
    api.post<RundownMutateResponse>(`/rundowns/${rundownId}/activate`),
};
