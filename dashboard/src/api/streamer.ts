/** 主播测试台 API 客户端（状态 / 测试决策 / 话题摘要 / 主动发言）。 */

import api from './client';
import type {
  AudienceTopicSummaryResponse,
  ProactiveToggleRequest,
  ProactiveToggleResponse,
  StreamerStatusResponse,
  StreamerTestDecisionRequest,
  StreamerTestDecisionResponse,
  TriggerProactiveRequest,
  TriggerProactiveResponse,
} from '@/types';

// Streamer 测试台（主播发言调试）
//
// `GET /streamer/status`：主播 Agent 状态 + 运行统计 + 配置摘要（agent 未注册时
// available=false，前端按空态渲染）。
// `POST /streamer/test-decision`：手动驱动一次两阶段决策（Planner → Replier），
// 同步长请求（两段 LLM，典型 10~30s），单独放宽 timeout 至 120s。
// `POST /streamer/trigger-proactive`：真实限流链路的外部主动发言触发（置位语义，
// 下个 flush tick 经限流判定后才可能开口）。
export const streamerApi = {
  getStatus: () => api.get<StreamerStatusResponse>('/streamer/status'),
  // 当前场次最新一条观众话题摘要（控制台话题行首屏回填；空态 has_summary=false）
  getAudienceTopicSummary: () =>
    api.get<AudienceTopicSummaryResponse>('/streamer/audience-topic-summary'),
  toggleProactive: (request: ProactiveToggleRequest) =>
    api.post<ProactiveToggleResponse>('/streamer/proactive-toggle', request),
  testDecision: (request: StreamerTestDecisionRequest) =>
    api.post<StreamerTestDecisionResponse>('/streamer/test-decision', request, {
      timeout: 120000,
    }),
  triggerProactive: (request: TriggerProactiveRequest) =>
    api.post<TriggerProactiveResponse>('/streamer/trigger-proactive', request),
};
