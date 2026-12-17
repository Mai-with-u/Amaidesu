/** 观众模拟器接口类型（`/api/v1/simulator/*`）。 */
// Simulator 控制 API

/**
 * SimulatorService 实时状态（`/api/v1/simulator/status` 响应）。
 *
 * 字段语义：
 * - ``enabled``：当前进程在组合根加载时 ``[simulator].enabled`` 的值；
 *   即便 ``enabled=false`` 端点仍返回（不抛 404），前端据此渲染"未启用"空态
 *   并引导用户去 `Settings` 打开开关。
 * - ``is_available``：当前进程内存里是否持有 SimulatorService 实例（用于
 *   区分"配置启用但 LLMManager 未注入导致 setup 提前返回"与"完全没装配"）。
 * - ``is_running``：当前是否在生成循环里。
 * - ``message``：后端的状态说明文案（直接展示）。
 * - ``config``：只读配置摘要（见 backend `simulator._CONFIG_SUMMARY_KEYS`）。
 */
export interface SimulatorStatus {
  enabled: boolean;
  is_available: boolean;
  is_running: boolean;
  /** 当前运行模式（off/generate/replay） */
  mode: string;
  replay_progress: SimulatorReplayProgress | null;
  /** 生成循环最后一次致命故障描述（LLM 不可恢复错误等，无则 null） */
  last_error: string | null;
  message: string;
  config: Record<string, unknown>;
}

/** replay 模式回放进度 */
export interface SimulatorReplayProgress {
  date: string | null;
  total: number;
  remaining: number;
}

/** 可回放录制日期条目（带当日弹幕条数） */
export interface ReplayDateEntry {
  date: string;
  danmaku_count: number;
}

/** 观众模拟器常驻人设（sim_personas 表的运行时视图） */
export interface SimPersona {
  user_id: string;
  user_nickname: string;
  role: string;
  personality: string;
  speaking_style: string;
  fans_medal_level: number;
  guard_level: number;
  is_temporary: boolean;
  is_active: boolean;
  messages_generated: number;
}

/** 模拟器礼物目录条目（sim_gifts 表的运行时视图） */
export interface SimGift {
  gift_id: string;
  gift_name: string;
  category: string;
  weight: number;
  data_type: string;
  unit_price: number;
  sc_amount_rmb: number | null;
}

/**
 * Simulator 启停响应（`/api/v1/simulator/start` 与 `…/stop` 共用）。
 */
export interface SimulatorControlResponse {
  success: boolean;
  message: string;
  is_running?: boolean;
}

/** 模拟器启用/停用响应（`/simulator/enable` 与 `…/disable` 共用；status 为动作后的最新状态） */
export interface SimulatorAssemblyResponse {
  success: boolean;
  message: string;
  status?: SimulatorStatus;
}

/** 可回放录制日期列表响应（GET /api/v1/simulator/replay/dates） */
export interface ReplayDatesResponse {
  dates: ReplayDateEntry[];
}

/** 常驻人设列表响应（GET /api/v1/simulator/personas；pool 未装配时为空列表 + is_available=false） */
export interface PersonaListResponse {
  personas: SimPersona[];
  is_available: boolean;
}

/** 新增常驻人设响应（失败时 persona 为空） */
export interface PersonaCreateResponse {
  success: boolean;
  message?: string;
  persona?: SimPersona;
}

/** 常驻人设更新 / 删除的通用响应 */
export interface PersonaOperationResponse {
  success: boolean;
  message?: string;
}

/** 礼物目录列表响应（GET /api/v1/simulator/gifts；生成器未装配时为空列表 + is_available=false） */
export interface GiftListResponse {
  gifts: SimGift[];
  is_available: boolean;
}

/** 新增礼物响应（失败时 gift 为空） */
export interface GiftCreateResponse {
  success: boolean;
  message?: string;
  gift?: SimGift;
}

/** 礼物更新 / 删除的通用响应 */
export interface GiftOperationResponse {
  success: boolean;
  message?: string;
}
