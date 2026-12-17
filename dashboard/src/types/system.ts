/** 系统状态与健康检查接口类型（`/api/v1/system/*`）。原 `types/index.ts` 域拆分，见 api/clips.ts 先例。 */
// 系统状态

/**
 * 单个组件分组（collectors / agents / tools）的运行统计。
 *
 * 后端 `/api/v1/system/status` 中的 `groups.<name>` 字段：组件注册表派生。
 */
export interface GroupStatus {
  enabled: boolean;
  /** 已启动（运行时状态） */
  started: number;
  /** 已启用（配置）总数 */
  total: number;
}

/**
 * EventBus 总吞吐统计（顶层暴露）。
 */
export interface EventBusStats {
  total_events: number;
}

/** 单个 LLM 用途档尚未解除的致命故障（需运营人工处理：余额不足 / 鉴权失败 / 连不上） */
export interface LLMFatalFaultItem {
  profile: string;
  kind: 'balance' | 'auth' | 'unreachable';
  kind_label: string;
  since_ms: number;
  models: string[];
  detail: string;
}

/**
 * 系统状态响应。
 *
 * 字段说明（与后端 `/api/v1/system/status` 对齐）：
 * - `running` / `uptime_ms` / `version` / `python_version`：运行时元信息
 * - `groups`：三组组件运行统计（collectors / agents / tools）
 * - `event_bus`：EventBus 全局吞吐
 * - `llm_fatal_faults`：当前尚未解除的 LLM 致命故障快照
 */
export interface SystemStatusResponse {
  running: boolean;
  /** 进程运行时长（毫秒） */
  uptime_ms: number;
  version: string;
  python_version: string;
  groups: {
    collectors: GroupStatus;
    agents: GroupStatus;
    tools: GroupStatus;
  };
  event_bus: EventBusStats;
  llm_fatal_faults?: LLMFatalFaultItem[];
}

/**
 * 更新日志响应：CHANGELOG.md 原文（markdown），前端渲染。
 */
export interface ChangelogResponse {
  content: string;
}

/** 健康检查响应（GET /api/v1/system/health） */
export interface SystemHealthResponse {
  status: string;
  timestamp_ms: number;
}

/** 连接健康墙单项：一个可观测组件的连接态快照（GET /system/health）。 */
export interface SystemHealthItem {
  name: string;
  state: 'ok' | 'degraded' | 'offline' | 'unknown' | 'disabled';
  detail: string;
  last_error: string;
  supports_reconnect: boolean;
}

/** 连接健康墙响应：按域分组的组件连接态（domains 为空 = 聚合数据源缺失）。 */
export interface SystemHealthWallResponse {
  status: string;
  timestamp_ms: number;
  checked_at_ms: number | null;
  domains: Record<string, SystemHealthItem[]>;
}
