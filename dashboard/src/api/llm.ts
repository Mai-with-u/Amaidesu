/** LLM 观测与模型测试 API 客户端（用量 / 上下文占用 / 调用历史 / 连通性）。 */

import api from './client';
import type {
  EmbeddingRuntimeStatus,
  LLMContextBreakdown,
  LLMHistoryQueryParams,
  LLMHistoryResponse,
  LLMHistoryStatistics,
  LLMModelTestRequest,
  LLMModelTestResponse,
  LLMProviderQuota,
  LLMRequestHistory,
  LLMRequestImagesResponse,
  LLMRequestStatsBatch,
  LLMUsageStats,
  LLMUsageSummary,
  LLMUsageTrendsResponse,
} from '@/types';

// LLM
export const llmApi = {
  getUsage: () => api.get<Record<string, LLMUsageStats>>('/llm/usage'),
  // 按请求 ID 取单次调用的分段占用（用量页峰值悬停与时间线决策卡胶囊共用）；无分段返回 null
  getContextBreakdownByRequest: (requestId: string) =>
    api.get<LLMContextBreakdown | null>(`/llm/context-breakdown/${encodeURIComponent(requestId)}`),
  // 模型所属平台的余额 / 套餐额度（上下文面板 Usage 区）；平台不支持或查询失败返回 null
  getProviderQuota: (modelName: string) =>
    api.get<LLMProviderQuota | null>('/llm/quota', { params: { model_name: modelName } }),
  getUsageSummary: () => api.get<LLMUsageSummary>('/llm/usage/summary'),
  // 语义检索眼下实际开没开（模型页语义检索区的状态标签）；改了配置要重启才变
  getEmbeddingStatus: () => api.get<EmbeddingRuntimeStatus>('/llm/embedding'),
  getUsageTrends: (days: number) =>
    api.get<LLMUsageTrendsResponse>('/llm/usage/trends', { params: { days } }),
  getHistory: (params: LLMHistoryQueryParams) =>
    api.get<LLMHistoryResponse>('/llm/history', { params }),
  getHistoryModels: () => api.get<string[]>('/llm/history/models'),
  /** 用途筛选候选：历史里出现过的用途名全量（去重升序） */
  getHistoryProfiles: () => api.get<string[]>('/llm/history/profiles'),
  getStatistics: (params?: { start_time?: number; end_time?: number; live_session_id?: number }) =>
    api.get<LLMHistoryStatistics>('/llm/history/statistics', { params }),
  getRequestById: (requestId: string) => api.get<LLMRequestHistory>(`/llm/history/${requestId}`),
  /** 批量统计（仅 usage/model 列）：时间线统计胶囊合批懒取专用，避免逐卡取详情回传整段请求正文 */
  getRequestStats: (requestIds: string[]) =>
    api.post<LLMRequestStatsBatch>('/llm/history/stats', { request_ids: requestIds }),
  /** 单次请求挂载的图片（data URL 数组）；请求不存在或正文已过保留期返回 404 附中文 detail */
  getRequestImages: (requestId: string) =>
    api.get<LLMRequestImagesResponse>(`/llm/history/${encodeURIComponent(requestId)}/images`),
  // 模型连通性测试（模型注册表"测试"按钮）：发一次最小聊天请求验证端点/密钥/模型，
  // 业务级失败以 ok=false 携原因返回；同步长请求，放宽 timeout 并由调用方 loading 防连点
  testModel: (request: LLMModelTestRequest) =>
    api.post<LLMModelTestResponse>('/llm/models/test', request, { timeout: 60000 }),
};

/**
 * 单次请求首图缩略图的字节流地址：前缀与 axios 实例的 baseURL（/api/v1）同源，
 * 供 <el-image> 原生直连（问题反馈 snapshotUrl 同款先例，不走 axios）。
 */
export function requestImageThumbnailUrl(requestId: string): string {
  return `/api/v1/llm/history/${encodeURIComponent(requestId)}/images/thumbnail`;
}
