/** 调试注入与基础设施直测 API 客户端：消息注入 / 字幕 / TTS / 事件总线统计。 */

import api from './client';
import type {
  EventBusStatsResponse,
  InjectMessageRequest,
  InjectMessageResponse,
  SubtitleClearResponse,
  SubtitleStatusResponse,
  SubtitleTestRequest,
  SubtitleTestResponse,
  TtsSayRequest,
  TtsSayResponse,
  TtsStatusResponse,
  TtsTestRequest,
  TtsTestResponse,
} from '@/types';

// 调试注入
//
// `injectMessage` 发布 `room.message.danmaku` 走真实弹幕链路（消息写入
// `live` 会话，主播 Agent 决策历史可读）。字幕 / TTS 直测端点不碰业务
// 链（无 LLM / 采集器），直接驱动基础设施；TTS 试说为同步长请求。
export const debugApi = {
  injectMessage: (request: InjectMessageRequest) =>
    api.post<InjectMessageResponse>('/debug/inject-message', request),
  getEventBusStats: () => api.get<EventBusStatsResponse>('/debug/event-bus/stats'),
  testSubtitle: (request: SubtitleTestRequest) =>
    api.post<SubtitleTestResponse>('/debug/subtitle/test', request),
  clearSubtitle: () => api.post<SubtitleClearResponse>('/debug/subtitle/clear'),
  getSubtitleStatus: () => api.get<SubtitleStatusResponse>('/debug/subtitle/status'),
  // timeoutMs 可覆盖默认超时：整场回放的台词可能远长于手输单句，播放+合成耗时会超出默认值
  testTts: (request: TtsTestRequest, timeoutMs = 60000) =>
    api.post<TtsTestResponse>('/debug/tts/test', request, { timeout: timeoutMs }),
  // 台前重播：同文本重合成（发言卡"重播"按钮查询接口），走 handle_speech 完整生产链路
  sayTts: (request: TtsSayRequest) =>
    api.post<TtsSayResponse>('/debug/tts/say', request, { timeout: 60000 }),
  getTtsStatus: () => api.get<TtsStatusResponse>('/debug/tts/status'),
};
