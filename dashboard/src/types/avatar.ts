/** 虚拟形象调试台与形象调校接口类型（`/api/v1/avatar/*`）。 */
/** 单平台虚拟形象调试状态（`GET /avatar/debug/status` 成员） */
export interface AvatarDebugPlatformStatus {
  platform: string;
  connected: boolean | null;
  /** 各平台均未暴露"当前表情"读取通道，恒为 null（预留字段） */
  current_expression: string | null;
  detail: string;
  actions: { name: string; type?: string }[];
  emotions: string[];
  stats: Record<string, unknown>;
}

/** `GET /avatar/debug/status` 响应 */
export interface AvatarDebugStatusResponse {
  platforms: AvatarDebugPlatformStatus[];
}

/** `POST /avatar/debug/trigger` 请求 */
export interface AvatarDebugTriggerRequest {
  platform: string;
  kind: 'expression' | 'parameter' | 'action';
  key: string;
  value: number;
}

/** `POST /avatar/debug/trigger` 响应（success=false 表示业务拒绝，原因在 detail） */
export interface AvatarDebugTriggerResponse {
  platform: string;
  kind: string;
  key: string;
  value: number;
  success: boolean;
  detail: string;
  structured_content: Record<string, unknown> | null;
}

/** `GET /avatar/expression_sheet/state`：此刻该显示的差分图（情绪取面捕合成器的主表情） */
export interface ExpressionSheetState {
  emotion: string;
  /** 已按目录扫描结果解析（缺图回退 neutral）；null = 没有可显示的图 */
  image_url: string | null;
}

/** 形象调校页的一个可调字段（标题、说明、范围取自后端配置 Schema） */
export interface AvatarTuningField {
  key: string;
  value: unknown;
  title: string;
  description: string;
  /** JSON Schema 类型：boolean / integer / number */
  type: string;
  min: number | null;
  max: number | null;
  /** 配置页里归为"高级"的字段（调校页照样显示，只是排在组内靠后也无妨） */
  advanced: boolean;
}

/** 一个情绪的表情配方：默认、生效（含人设覆盖）与是否改过 */
export interface AvatarTuningRecipe {
  family: string;
  offsets: Record<string, number>;
  motion: number;
  default_offsets: Record<string, number>;
  default_motion: number;
  overridden: boolean;
}

/** `GET /avatar/tuning`：调校页需要的全部静态信息 */
export interface AvatarTuningProfile {
  fields: AvatarTuningField[];
  recipes: Record<string, AvatarTuningRecipe>;
  /** 配方里能写的键与允许的最大偏移量 */
  recipe_keys: { key: string; span: number }[];
  motion_range: [number, number];
  channels: { name: string; min: number; max: number }[];
  /** 各驱动的换算校准项（如 VTS 上"正常睁眼"对应的输入值） */
  calibrations: { driver: string; items: AvatarTuningField[] }[];
  actions: { name: string; kind: string; description: string }[];
  /** 运行中的调参 / 配方 / 校准项和 avatar.toml 不一致（有没保存的修改） */
  unsaved: boolean;
}

/** `GET /avatar/tuning/state`：此刻的身体状态 */
export interface AvatarTuningState {
  frame: Record<string, number>;
  emotion: string;
  mood: { valence: number; arousal: number };
  thinking: boolean;
  speaking: boolean;
  /** 手动摆姿是否生效中 */
  manual: boolean;
  drivers: string[];
  /** 帧循环是否在跑（没有驱动挂着时不跑，形象不会动） */
  running: boolean;
  /** 最近约 10 秒的实际帧率、最长帧间隔、超过两倍帧周期的次数（卡顿） */
  loop: { fps: number; max_gap_ms: number; stalls: number };
}
