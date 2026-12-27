/** 系统状态与组件控制 API 客户端（`/api/v1/system/*`、`/api/v1/components/*`）。 */

import api from './client';
import type {
  ChangelogResponse,
  ComponentControlRequest,
  ComponentControlResponse,
  ComponentListResponse,
  HealthResponse,
  SystemStatusResponse,
} from '@/types';

// 系统
// system 域响应类型消费生成契约（两层机制见 types/index.ts 头注释）；
// components 域尚未迁移，仍用手抄类型。

export const systemApi = {
  getStatus: () => api.get<SystemStatusResponse>('/system/status'),
  getHealth: () => api.get<HealthResponse>('/system/health'),
  fetchSystemHealth: () => api.get<HealthResponse>('/system/health'),
  getChangelog: () => api.get<ChangelogResponse>('/system/changelog'),
};

// 组件
//
// 后端 `/api/v1/components` 按分组 `collectors / agents / tools` 返回组件清单；
// 控制端点路径参数为 `group`。
export const componentApi = {
  getAll: () => api.get<ComponentListResponse>('/components'),
  control: (group: string, name: string, request: ComponentControlRequest) =>
    api.post<ComponentControlResponse>(`/components/${group}/${name}/control`, request),
};
