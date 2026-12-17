/** 观众模拟器 API 客户端（generate 生成 / replay 回放）。 */

import api from './client';
import type {
  GiftCreateResponse,
  GiftListResponse,
  GiftOperationResponse,
  PersonaCreateResponse,
  PersonaListResponse,
  PersonaOperationResponse,
  ReplayDatesResponse,
  SimGift,
  SimPersona,
  SimulatorAssemblyResponse,
  SimulatorControlResponse,
  SimulatorStatus,
} from '@/types';

// Simulator 控制 API（观众模拟器：generate 生成 / replay 回放）
//
// 控制 SimulatorService 的装配/启停与状态查询，以及运行时数据（常驻人设 /
// 礼物目录 CRUD、回放日期选择）。enabled=false 时 status 仍返回（不抛
// 404）；enable/disable 运行期装配与拆卸（免重启，配置写盘持久化）。
export const simulatorApi = {
  getStatus: () => api.get<SimulatorStatus>('/simulator/status'),
  enable: () => api.post<SimulatorAssemblyResponse>('/simulator/enable'),
  disable: () => api.post<SimulatorAssemblyResponse>('/simulator/disable'),
  start: (replayDate?: string) =>
    api.post<SimulatorControlResponse>(
      '/simulator/start',
      replayDate ? { replay_date: replayDate } : {},
    ),
  stop: () => api.post<SimulatorControlResponse>('/simulator/stop'),
  listReplayDates: () => api.get<ReplayDatesResponse>('/simulator/replay/dates'),

  listPersonas: () => api.get<PersonaListResponse>('/simulator/personas'),
  createPersona: (payload: Partial<SimPersona>) =>
    api.post<PersonaCreateResponse>('/simulator/personas', payload),
  updatePersona: (userId: string, payload: Partial<SimPersona>) =>
    api.patch<PersonaOperationResponse>(`/simulator/personas/${userId}`, payload),
  deletePersona: (userId: string) =>
    api.delete<PersonaOperationResponse>(`/simulator/personas/${userId}`),

  listGifts: () => api.get<GiftListResponse>('/simulator/gifts'),
  createGift: (payload: Partial<SimGift>) =>
    api.post<GiftCreateResponse>('/simulator/gifts', payload),
  updateGift: (giftId: string, payload: Partial<SimGift>) =>
    api.patch<GiftOperationResponse>(`/simulator/gifts/${giftId}`, payload),
  deleteGift: (giftId: string) => api.delete<GiftOperationResponse>(`/simulator/gifts/${giftId}`),
};
