/**
 * 问题反馈 API 客户端：列表 / 单条详情 / 截图地址。
 *
 * 独立成模块沿用 api/maigoSync.ts 的拆域先例：本域端点只服务「问题反馈」页
 * 与两处跳转入口，复用共享 axios 实例（超时与全局行为一致），仅按域收拢
 * 端点定义。全部只读；写操作在游戏 Agent 侧，不经这里。
 */
import api from '@/api';
import type {
  ProblemFeedbackDetailResponse,
  ProblemFeedbackKind,
  ProblemFeedbackListResponse,
} from '@/types/problemFeedback';

export const problemFeedbackApi = {
  /** 问题反馈列表（新的在前）；不带参数取默认第一页 */
  list: (params?: {
    live_session_id?: number;
    kind?: ProblemFeedbackKind;
    limit?: number;
    offset?: number;
  }) => api.get<ProblemFeedbackListResponse>('/problem-feedback', { params }),

  /** 单条详情（含完整证据列表）；记录不存在 404 */
  getDetail: (feedbackId: number) =>
    api.get<ProblemFeedbackDetailResponse>(`/problem-feedback/${encodeURIComponent(feedbackId)}`),

  /**
   * 画面截图的字节流地址：前缀与 axios 实例的 baseURL（/api/v1）同源，
   * 供 <img> 原生直连（带凭证的 blob 拼装没必要，cookie 同源场景直接给 src）。
   */
  snapshotUrl: (feedbackId: number): string =>
    `/api/v1/problem-feedback/${encodeURIComponent(feedbackId)}/snapshot`,
};
