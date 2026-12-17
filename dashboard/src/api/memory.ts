/** 记忆数据 API 客户端（承诺 / 场次档案 / 候选审核 / 下播整理）。 */

import api from './client';
import type {
  ArchiveLineCreatePayload,
  ArchiveListResponse,
  CandidateApprovePayload,
  CandidateItem,
  CandidateListResponse,
  CandidateStatus,
  CommitmentClosePayload,
  CommitmentItem,
  CommitmentCreatePayload,
  CommitmentListResponse,
  CommitmentMutationResponse,
  CommitmentStatus,
  SettleListResponse,
} from '@/types';

// 记忆数据（承诺 / 场次档案 / 下播整理状态）
//
// 每场正式场收播后，主播 Agent 把这一场整理成承诺表与场次档案；本组接口只做
// 查看与人工纠错。承诺按状态（open / closed / void，空或 all 不过滤）、观众、游戏
// 筛选，total / open_count / void_count 随列表返回；手工登记、标为了结、判误记、删除各
// 一个端点。档案按场次读取，可删单行。整理状态返回最近正式场（失败原因与未登记
// 清单在这里给页面看），resettle 把重试次数清零让下一次调度重新整理该场（重跑会替换该场
// 档案行与本场未了结的承诺，运营者已了结或判误记的保留）。
export const commitmentsApi = {
  listCommitments: (params?: {
    status?: CommitmentStatus | 'all';
    viewer_id?: number;
    game?: string;
    limit?: number;
    offset?: number;
  }) => api.get<CommitmentListResponse>('/memory/commitments', { params }),
  createCommitment: (payload: CommitmentCreatePayload) =>
    api.post<CommitmentItem>('/memory/commitments', payload),
  // 标为了结：已了结或判误记的承诺返回 409（行内提示，不影响其余列表）
  closeCommitment: (id: number, payload: CommitmentClosePayload = {}) =>
    api.post<CommitmentMutationResponse>(`/memory/commitments/${id}/close`, payload),
  // 判误记：留一行误记标记行，之后整理再遇到同一件事不会重新登记
  voidCommitment: (id: number) =>
    api.post<CommitmentMutationResponse>(`/memory/commitments/${id}/void`),
  deleteCommitment: (id: number) =>
    api.delete<CommitmentMutationResponse>(`/memory/commitments/${id}`),
  listArchive: (liveSessionId: number) =>
    api.get<ArchiveListResponse>(`/memory/archive/${liveSessionId}`),
  deleteArchiveLine: (lineId: number) =>
    api.delete<CommitmentMutationResponse>(`/memory/archive/lines/${lineId}`),
  // 记忆页审核：改标题、标稳定会锁住这一行（之后的整理只能保留）；放回、新增进最新一份快照
  editArchiveTitle: (lineId: number, text: string) =>
    api.put<CommitmentMutationResponse>(`/memory/archive/lines/${lineId}/title`, { text }),
  setArchiveLasting: (lineId: number, lasting: boolean) =>
    api.put<CommitmentMutationResponse>(`/memory/archive/lines/${lineId}/lasting`, { lasting }),
  pinArchiveLine: (lineId: number) =>
    api.post<CommitmentMutationResponse>(`/memory/archive/lines/${lineId}/pin`),
  // 取消放回：改回普通行，还在快照里，之后按规则取舍
  unpinArchiveLine: (lineId: number) =>
    api.post<CommitmentMutationResponse>(`/memory/archive/lines/${lineId}/unpin`),
  createArchiveLine: (liveSessionId: number, payload: ArchiveLineCreatePayload) =>
    api.post<CommitmentMutationResponse>(`/memory/archive/${liveSessionId}/lines`, payload),
  markReviewed: (liveSessionId: number) =>
    api.post<CommitmentMutationResponse>(`/memory/settle/${liveSessionId}/reviewed`),
  // 观众候选审核区：批准前对她不可见；批准观众定下的写成档案行，她说欠着的登记成承诺
  listCandidates: (status: CandidateStatus | 'all' = 'pending') =>
    api.get<CandidateListResponse>('/memory/candidates', { params: { status } }),
  approveCandidate: (candidateId: number, payload: CandidateApprovePayload = {}) =>
    api.post<CandidateItem>(`/memory/candidates/${candidateId}/approve`, payload),
  rejectCandidate: (candidateId: number) =>
    api.post<CommitmentMutationResponse>(`/memory/candidates/${candidateId}/reject`),
  revokeCandidate: (candidateId: number) =>
    api.post<CandidateItem>(`/memory/candidates/${candidateId}/revoke`),
  deleteCandidate: (candidateId: number) =>
    api.delete<CommitmentMutationResponse>(`/memory/candidates/${candidateId}`),
  getSettleState: () => api.get<SettleListResponse>('/memory/settle'),
  // 重新整理：重试次数清零并清掉上次失败原因，下一次调度会再挑到这一场
  resettle: (liveSessionId: number) =>
    api.post<CommitmentMutationResponse>(`/memory/settle/${liveSessionId}/resettle`),
};
