/** Agent 控制、任务卡与后台任务 API 客户端。 */

import api from './client';
import type {
  AgentCancelTaskResponse,
  AgentControlActionType,
  AgentControlResponse,
  AgentDelegateResponse,
  AgentListResponse,
  AgentMemoResponse,
  AgentPromptResponse,
  AgentState,
  AgentStopResponse,
  LeadStateResponse,
  LeadSuggestResponse,
  LeadSwitchRequest,
  TaskSnapshotResponse,
} from '@/types';
import type { BackgroundTask } from '@/types/events';

// Agent 控制 API（运行态观测 + 框架级控制）
//
// `GET /agents`：已注册 Agent 的运行状态列表（state / heartbeat_ms / is_alive /
// restart_count / enabled）。`POST /agents/{name}/control`：pause / resume
// 即时生效；shutdown / restart 属高风险动作，须携带 confirm: true，
// 受理后返回 202（响应体与 200 同形）。
export const agentsApi = {
  listAgents: () => api.get<AgentListResponse>('/agents'),
  getAgentState: (name: string) => api.get<AgentState>(`/agents/${name}/state`),
  controlAgent: (name: string, action: AgentControlActionType, confirm?: boolean) =>
    api.post<AgentControlResponse>(`/agents/${name}/control`, { action, confirm }),
  /** 递话：纯文本留言（不派新任务；目标拒收 409，Agent 不存在 404） */
  promptAgent: (name: string, content: string) =>
    api.post<AgentPromptResponse>(`/agents/${name}/prompt`, { content }),
  /** 直派：派新任务并登记到任务列表（任务卡可见；目标拒收 409） */
  delegateAgent: (name: string, instruction: string) =>
    api.post<AgentDelegateResponse>(`/agents/${name}/delegate`, { instruction }),
  /** 硬取消：清除任务追踪、状态置为 cancelled、并通知 Agent 停止执行（任务未知/已终态 404） */
  cancelAgentTask: (name: string, taskId: string, reason?: string) =>
    api.post<AgentCancelTaskResponse>(
      `/agents/${name}/tasks/${taskId}/cancel`,
      reason ? { reason } : {},
    ),
  /** 急停：停掉该 Agent 当前所有在跑目标并注入叫停理由（默认不撤委派单；不支持急停 409） */
  stopAgent: (name: string, reason = '', cancelDelegations = false) =>
    api.post<AgentStopResponse>(`/agents/${name}/stop`, {
      reason,
      cancel_delegations: cancelDelegations,
    }),
  /** 备忘录/待办快照（只读观测：minecraft = notebook/todos/reports 三元组） */
  getAgentMemo: (name: string) => api.get<AgentMemoResponse>(`/agents/${name}/memo`),
  /** 查询动态主从当前状态快照（LeadCoordinator 未注入时 503） */
  getAgentLeadState: () => api.get<LeadStateResponse>('/agents/lead'),
  /** 切换动态主从模式（target: 'auto' / 'streamer' / 候选游戏名；无效目标 400，未就绪或禁用 409） */
  switchAgentLead: (payload: LeadSwitchRequest) =>
    api.post<LeadStateResponse>('/agents/lead', payload),
  /** 非强杀建议转达：把内容转给当前主控 Agent（默认主控游戏），由其自行决定是否采纳（不打断在跑目标） */
  suggestLead: (content: string, target?: string) =>
    api.post<LeadSuggestResponse>(
      '/agents/lead/suggest',
      target ? { content, target } : { content },
    ),
};

// 任务卡快照（进行中任务列表 + 已完结事件聚合）
export const tasksApi = {
  listTasks: () => api.get<TaskSnapshotResponse>('/tasks'),
};

// 后台任务（底栏数据来源：后端进程内在跑长任务的只读快照）
//
// `GET /background-tasks`：返回注册表当前全部任务行（终态任务已从注册表
// 移除，不会出现在响应里）；运行中变化经 `background.task.changed` WS 事件
// 增量推送，本查询口只在页面加载时恢复状态用。
export const backgroundTasksApi = {
  // 响应是包裹对象：任务行在 tasks 字段里（对应后端 BackgroundTaskListResponse）
  list: () => api.get<{ tasks: BackgroundTask[] }>('/background-tasks'),
};
