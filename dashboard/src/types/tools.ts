/** 工具清单、提供者分类与控制接口类型（`/api/v1/tools*`）。 */
// Tools

/** json = array/object/未声明 type 的复杂参数（JSON 文本域承载，提交时解析） */
export type ParameterType = 'string' | 'number' | 'integer' | 'boolean' | 'json';

export interface ParameterSpec {
  type: ParameterType;
  required: boolean;
  default?: unknown;
  description?: string;
  minimum?: number;
  maximum?: number;
}

/**
 * 工具熔断状态（GET /api/v1/tools 中每条工具的可选 `health` 字段）。
 *
 * 后端在工具有失败历史（熔断中或曾失败已恢复）时返回非 null；无任何失败历史时为 null 或不存在。
 */
export interface ToolHealth {
  state: 'tripped' | 'healthy';
  /** 触发熔断时的连续失败次数 */
  failure_count: number;
  /** 最后一次失败的错误文本 */
  last_error: string;
  /** 熔断时刻（Unix epoch 毫秒；未熔断的失败历史为 0） */
  tripped_at_ms: number;
}

/**
 * WS `tool.health.<tool_name>` 消息的 `data` 载荷。
 *
 * `state === 'open'` 表示该工具刚刚触发熔断；`state === 'closed'` 表示熔断恢复。
 * `tool_name` 与 `GET /api/v1/tools` 返回的 `ToolEntry.name` 等价。
 */
export interface ToolHealthEventData {
  tool_name: string;
  provider: string;
  state: 'open' | 'closed';
  failure_count: number;
  last_error: string;
  /** Unix epoch 毫秒 */
  timestamp_ms: number;
}

/**
 * 已注册工具条目（GET /api/v1/tools）。
 *
 * `name` 为完整工具名（`<provider>_<动词>_<对象>`，前缀内嵌）；`provider` /
 * `kind` / `category` 来自 ToolSpec 与注册时声明的提供者分类，不再从名字推断。
 */
export interface ToolEntry {
  name: string;
  /** 注册表调用键（`<provider>_<工具名>`）；停用开关与调试调用都以它为标识 */
  full_name: string;
  description?: string;
  parameters: Record<string, ParameterSpec>;
  /** 工具提供者标识（vts / warudo / obs / vision / memory / text_adv / framework / <mcp server 名>） */
  provider?: string;
  /** 同步（gather 等齐）/ 异步（fire-and-forget + 事件回传） */
  kind?: 'sync' | 'async';
  /** 提供者分类（avatar / studio / vision / memory / mcp / game / framework） */
  category?: string;
  /** 是否已停用（对 LLM 不可见且不可调用；[tools].disabled_tools 驱动） */
  disabled?: boolean;
  /** 异步工具的结果回传事件名（仅 kind === 'async' 时存在） */
  result_event?: string;
  /** 熔断状态快照（仅在被熔断时为非 null；REST 初值 + WS 实时覆盖） */
  health?: ToolHealth | null;
  /**
   * 工具所属 Provider 是否支持手动重连（`POST /tools/providers/{provider_id}/reconnect`）。
   *
   * 仅当为 true 时前端才在工具条目上渲染重连按钮；该字段由后端 `/api/v1/tools`
   * 按所属 Provider 派生填充——前端不二次推断。
   */
  supports_reconnect?: boolean;
}

export interface ToolsView {
  tools: ToolEntry[];
}

/**
 * 工具调试调用响应（POST /tools/{full_name}/invoke）。
 *
 * ToolExecutionResult 的 HTTP 形态：sync 工具即最终结果；async 工具为受理
 * 回执，真实结果经 WS `tool.result.<full_name>` 事件回传。
 */
export interface ToolInvokeResult {
  success: boolean;
  content: string;
  blocks: { kind: 'text' | 'image'; text: string; data: string; mime_type: string }[];
  error_message: string;
  structured_content?: unknown;
  duration_ms: number;
  timestamp_ms: number;
}

/** 工具提供者（GET /api/v1/tools/categories 中分类下的成员） */
export interface ToolProviderUnit {
  /** 提供者配置键（vts / vrchat / warudo / obs；mcp 下为 server 名） */
  key: string;
  /** 工具 provider 标识（通常与 key 相同，例外：obs → obs_control） */
  provider_name: string;
  description: string;
  /** 配置态：开关状态（位置由后端路由——tools.toml 段或提供者声明的 agents.toml 键） */
  enabled: boolean;
  /** 该提供者是否在配置中声明过（false = 已知成员但配置未写，可首次开启） */
  in_config: boolean;
  /** 随 Agent 启用的分类（game / framework）不可开关 */
  switchable: boolean;
  /** 运行态：registry 中该提供者已注册的工具数（含停用） */
  tool_count: number;
  /** 其中停用的工具数 */
  disabled_count: number;
  /** registry 中有该 Provider 的登记记录（false = 仅配置声明，待重启装配） */
  registered?: boolean;
  /** 已登记但 0 工具（通常连接失败降级登记；配合 last_error 展示原因） */
  degraded?: boolean;
  /** Provider 侧最近一次连接失败摘要（无失败历史为空串） */
  last_error?: string;
  /** Provider 级手动重连按钮可见性（无连接语义的 Provider 为 false） */
  supports_reconnect?: boolean;
  /** 随卡片展示的管理提示（如 Agent 私有 MCP 停用后采集器仍会连接） */
  notice?: string;
}

/** 工具提供者分类（GET /api/v1/tools/categories） */
export interface ToolCategoryView {
  category: string;
  providers: ToolProviderUnit[];
}

export interface ToolCategoriesView {
  categories: ToolCategoryView[];
}

export type ToolProviderControlAction = 'enable' | 'disable';

export interface ToolControlResponse {
  success: boolean;
  enabled: boolean;
  message: string;
}

export interface ToolProviderControlResponse {
  success: boolean;
  enabled: boolean;
  message: string;
}

/**
 * `POST /api/v1/tools/providers/{provider_id}/reconnect` 响应。
 *
 * - `recovered`：探活通过、熔断被清除的工具名列表。
 * - `still_tripped`：重连后探活仍失败、继续保持熔断的工具名列表；非空时
 *   前端按 warning 反馈（重连本身成功，但部分工具未恢复）。
 */
export interface ToolReconnectResponse {
  ok: boolean;
  provider_id: string;
  recovered: string[];
  still_tripped: string[];
  /** 工具集刷新报告（降级登记补注册 / server 清单换血）；刷新异常时为 null */
  refreshed?: { added: string[]; removed: string[]; count: number } | null;
}
