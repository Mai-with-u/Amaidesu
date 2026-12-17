/** 工具 API 客户端：清单、提供者分类开关、调试调用与重连。 */

import api from './client';
import type {
  ToolCategoriesView,
  ToolControlResponse,
  ToolInvokeResult,
  ToolProviderControlAction,
  ToolProviderControlResponse,
  ToolReconnectResponse,
  ToolsView,
} from '@/types';

// Tools（工具清单 + 提供者分类面板）
// 提供者开关写回 tools.toml 后需重启应用生效（工具注册发生在组合根装配期）。
export const toolsApi = {
  list: () => api.get<ToolsView>('/tools'),
  listCategories: () => api.get<ToolCategoriesView>('/tools/categories'),
  controlProvider: (category: string, key: string, action: ToolProviderControlAction) =>
    api.post<ToolProviderControlResponse>(`/tools/categories/${category}/${key}/control`, {
      action,
    }),
  controlTool: (name: string, action: ToolProviderControlAction) =>
    api.post<ToolControlResponse>(`/tools/${name}/control`, { action }),
  // 调试调用：与 Agent 同路径经 registry 真实执行（full_name 为注册表调用键）
  invoke: (fullName: string, args: Record<string, unknown>) =>
    api.post<ToolInvokeResult>(`/tools/${encodeURIComponent(fullName)}/invoke`, {
      arguments: args,
    }),
  reconnectProvider: (providerId: string) =>
    api.post<ToolReconnectResponse>(`/tools/providers/${providerId}/reconnect`),
};
