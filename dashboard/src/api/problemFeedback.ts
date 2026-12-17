/**
 * 问题反馈 API 客户端：列表 / 单条详情 / 截图地址 / 问题反馈推送。
 *
 * 独立成模块沿用 api/maigoSync.ts 的拆域先例：本域端点只服务「问题反馈」页
 * 与两处跳转入口，复用共享 axios 实例（超时与全局行为一致），仅按域收拢
 * 端点定义。推送相关五个端点：查结果、手动重发开发群、拉 issue 草稿、
 * 服务端直接创建 issue、人肉开完 issue 后贴回地址。
 */
import api from '@/api';
import type {
  ProblemFeedbackCloseReason,
  ProblemFeedbackDelivery,
  ProblemFeedbackDeliveryChannel,
  ProblemFeedbackDeliveryListResponse,
  ProblemFeedbackDetailResponse,
  ProblemFeedbackKind,
  ProblemFeedbackListResponse,
  ProblemFeedbackStatus,
} from '@/types/problemFeedback';

/** 服务端生成的 issue 草稿（仓库、标题、正文；仓库给默认值可改） */
export interface ProblemFeedbackIssueDraft {
  repo: string;
  title: string;
  body: string;
}

/** 服务端创建 / 贴回地址成功后返回的 issue 地址 */
export interface ProblemFeedbackIssueUrlResponse {
  issue_url: string;
}

export const problemFeedbackApi = {
  /** 问题反馈列表（新的在前）；不带参数取默认第一页 */
  list: (params?: {
    live_session_id?: number;
    kind?: ProblemFeedbackKind;
    status?: ProblemFeedbackStatus;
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

  /** 某条记录的问题反馈推送结果列表（按发生先后排列，页面自取每渠道最新） */
  listDeliveries: (feedbackId: number) =>
    api.get<ProblemFeedbackDeliveryListResponse>(
      `/problem-feedback/${encodeURIComponent(feedbackId)}/deliveries`,
    ),

  /** 手动重发开发群（目前只有这一渠道提供重发）；返回这次推送的结果行 */
  redeliver: (
    feedbackId: number,
    channel: Extract<ProblemFeedbackDeliveryChannel, 'maigo_group'>,
  ) =>
    api.post<ProblemFeedbackDelivery>(
      `/problem-feedback/${encodeURIComponent(feedbackId)}/deliveries`,
      { channel },
    ),

  /** 服务端生成的 issue 草稿（玩家名已换成"某位玩家"） */
  getIssueDraft: (feedbackId: number) =>
    api.get<ProblemFeedbackIssueDraft>(
      `/problem-feedback/${encodeURIComponent(feedbackId)}/issue-draft`,
    ),

  /** 服务端用 gh 直接创建 issue；成功返回开出的 issue 地址 */
  createIssue: (feedbackId: number, draft: ProblemFeedbackIssueDraft) =>
    api.post<ProblemFeedbackIssueUrlResponse>(
      `/problem-feedback/${encodeURIComponent(feedbackId)}/issue`,
      draft,
    ),

  /** 人肉在 GitHub 网页开完 issue 后把地址贴回来登记 */
  saveIssueUrl: (feedbackId: number, issueUrl: string) =>
    api.post<ProblemFeedbackIssueUrlResponse>(
      `/problem-feedback/${encodeURIComponent(feedbackId)}/issue-url`,
      { issue_url: issueUrl },
    ),

  /** 标记为已解决（人在页面选关闭原因）；返回更新后的详情 */
  closeFeedback: (feedbackId: number, reason: ProblemFeedbackCloseReason) =>
    api.post<ProblemFeedbackDetailResponse>(
      `/problem-feedback/${encodeURIComponent(feedbackId)}/close`,
      { reason },
    ),

  /** 撤销解决标记；返回更新后的详情 */
  reopenFeedback: (feedbackId: number) =>
    api.post<ProblemFeedbackDetailResponse>(
      `/problem-feedback/${encodeURIComponent(feedbackId)}/reopen`,
    ),
};
