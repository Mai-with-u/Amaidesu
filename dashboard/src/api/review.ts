/** 场次复盘 API 客户端（只读聚合 + 本场台词 + 数据包导出，仅单场分析）。 */

import api from './client';
import type {
  ReviewCueListResponse,
  ReviewSpeechDeleteResponse,
  ReviewSpeechListResponse,
  SessionReviewResponse,
} from '@/types';

// 场次复盘（只读聚合 + 本场台词 + 数据包导出）
//
// `GET /review?session_id=`：单场聚合（缺省=最新已结束正式场，后端定）。
// `GET /review/speech?session_id=`：本场台词（时间正序，带未送达标记与档案引用）。
// `DELETE /review/speech/{chatId}`：删一句台词——引用它的档案行一起删，对它的
// 承诺保留但清空原话；404 = 行不存在，503 = 仓储未装配。
// `GET /review/export?session_id=`：数据包 zip（db 快照 + 日志原样 + manifest），
// 浏览器下载走原生 <a> 直链（带凭证的 axios blob 需另行拼装，此处 cookie
// 同源场景直接跳转即可）。
export const reviewApi = {
  get: (sessionId?: number) =>
    api.get<SessionReviewResponse>('/review', {
      params: sessionId != null ? { session_id: sessionId } : {},
    }),
  listSpeech: (sessionId: number) =>
    api.get<ReviewSpeechListResponse>('/review/speech', {
      params: { session_id: sessionId },
    }),
  deleteSpeech: (chatId: number) =>
    api.delete<ReviewSpeechDeleteResponse>(`/review/speech/${chatId}`),
  listCues: (sessionId: number) =>
    api.get<ReviewCueListResponse>('/review/cues', {
      params: { session_id: sessionId },
    }),
  exportUrl: (sessionId?: number): string => {
    const query = sessionId != null ? `?session_id=${sessionId}` : '';
    return `/api/v1/review/export${query}`;
  },
};
