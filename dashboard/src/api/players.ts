/** 游戏玩家 API 客户端（记忆页）。 */

import api from './client';
import type {
  CommitmentMutationResponse,
  CandidateStatus,
  PlayerAliasesResponse,
  PlayerAliasesUpdatePayload,
  PlayerCandidateItem,
  PlayerCandidateListResponse,
  PlayerLinkPayload,
  PlayerListResponse,
} from '@/types';

// 游戏里的人（记忆页）
//
// 她在游戏里遇到过的玩家：列表带曾用名、互动条数和运营者确认过的关联观众。对号只由运营者
// 确认，同名不会自动关联；关联只用来连带删除（删观众或 ta 发"忘了我"时一起删这位玩家），
// 不告诉她。删玩家时他的互动、游戏公屏、对他的承诺一起删，UUID 进不记录名单。
export const playersApi = {
  list: (params?: { game?: string }) => api.get<PlayerListResponse>('/memory/players', { params }),
  updateAliases: (playerId: number, payload: PlayerAliasesUpdatePayload) =>
    api.patch<PlayerAliasesResponse>(`/memory/players/${playerId}/aliases`, payload),
  linkViewer: (playerId: number, payload: PlayerLinkPayload) =>
    api.post<CommitmentMutationResponse>(`/memory/players/${playerId}/links`, payload),
  unlinkViewer: (playerId: number, viewerId: number) =>
    api.delete<CommitmentMutationResponse>(`/memory/players/${playerId}/links/${viewerId}`),
  deletePlayer: (playerId: number) =>
    api.delete<CommitmentMutationResponse>(`/memory/players/${playerId}`),
  // 玩家自述审核：批准前她看不到；批准后只进这位玩家的玩家线索，不进开播记忆摘要
  listCandidates: (status: CandidateStatus | 'all' = 'pending') =>
    api.get<PlayerCandidateListResponse>('/memory/players/candidates', { params: { status } }),
  approveCandidate: (candidateId: number, payload: { title?: string } = {}) =>
    api.post<PlayerCandidateItem>(`/memory/players/candidates/${candidateId}/approve`, payload),
  rejectCandidate: (candidateId: number) =>
    api.post<CommitmentMutationResponse>(`/memory/players/candidates/${candidateId}/reject`),
  // 批错了：撤销批准回到待审，或整条删掉
  revokeCandidate: (candidateId: number) =>
    api.post<PlayerCandidateItem>(`/memory/players/candidates/${candidateId}/revoke`),
  deleteCandidate: (candidateId: number) =>
    api.delete<CommitmentMutationResponse>(`/memory/players/candidates/${candidateId}`),
};
