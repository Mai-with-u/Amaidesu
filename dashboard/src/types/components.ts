/** 组件清单与控制接口类型（`/api/v1/components/*`）。 */
// 组件
/**
 * 组件摘要。
 *
 * 字段：
 * - `name`：组件名（控制路径用）
 * - `group`：v2 唯一分组键 `collectors | agents | tools`
 * - `type`：组件类名或类型标识
 * - `kind`：组件语义种类（如 chat / expression / avatar / perception）
 * - `description`：人类可读描述（来自 ConfigSchema，缺失时为空串）
 * - `is_started`：当前是否已启动（运行时状态）
 * - `is_enabled`：是否在配置中启用
 */
export interface ComponentSummary {
  name: string;
  group: 'collectors' | 'agents';
  type: string;
  kind?: string;
  description?: string;
  is_started: boolean;
  is_enabled: boolean;
  /** 附属采集器随哪个 Agent 开关；通用采集器与 Agent 为空 */
  owner?: string | null;
}

/** 工具不在组件清单：工具以"域开关单元"管理（见 ToolDomainUnit） */
export interface ComponentListResponse {
  collectors: ComponentSummary[];
  agents: ComponentSummary[];
}

export type ComponentControlAction = 'start' | 'stop' | 'restart';

export interface ComponentControlRequest {
  action: ComponentControlAction;
}

export interface ComponentControlResponse {
  success: boolean;
  message: string;
}

/** 开播意图清单条目：组件组 + 注册名（期望运行全集的一员） */
export interface ComponentRef {
  group: 'collectors' | 'agents';
  name: string;
}

/** 开播意图对齐的单组件回执 */
export interface ComponentPlanItem {
  group: string;
  name: string;
  action: 'start' | 'stop' | 'skip';
  result: 'started' | 'stopped' | 'failed' | 'skipped';
  detail: string;
}

/** 开播意图对齐逐项回执（开场请求带 component_plan 时随响应返回） */
export interface ComponentPlanReport {
  items: ComponentPlanItem[];
  /** enabled 名单写盘失败原因（空串=写盘成功） */
  config_error: string;
}
