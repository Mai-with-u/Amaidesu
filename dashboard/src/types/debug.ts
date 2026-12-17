/** 调试注入与基础设施直测接口类型（调试消息注入 / 字幕 / TTS / 事件总线统计）。 */
// 调试注入

export interface InjectMessageRequest {
  source?: string;
  text: string;
}

export interface InjectMessageResponse {
  success: boolean;
  message_id?: string;
  error?: string;
}

export interface EventBusStatsResponse {
  total_events: number;
  total_subscribers: number;
  events_by_name: Record<string, number>;
}

// 调试台：基础设施直测（字幕 / TTS）

export interface SubtitleTestRequest {
  text: string;
}

/** show 盲发：逐后端成败以 status 端点与目视为准 */
export interface SubtitleTestResponse {
  success: boolean;
  backend_count: number;
  error?: string;
}

export interface SubtitleClearResponse {
  success: boolean;
  error?: string;
}

/** 单个字幕后端诊断项：enabled=false 即"静默降级"（如 CustomTkinter 不可用） */
export interface SubtitleBackendInfo {
  name: string;
  enabled: boolean;
}

export interface SubtitleStatusResponse {
  available: boolean;
  backend_count: number;
  backends: SubtitleBackendInfo[];
}

export interface TtsTestRequest {
  text: string;
  /** true=试说（声卡播放+字幕联动）；false=生成试听音频（返回 wav 数据） */
  play_on_device?: boolean;
  /** 前端指定 utterance_id（整场回放按它关联 WS 实时进度事件）；缺省服务端按调试前缀生成 */
  utterance_id?: string;
  /** 这句的情绪提示（Emotion 枚举值）；整场回放按句回传落库的历史情绪，缺省中性 */
  emotion?: string;
  /** 情绪强度 0~1；与 emotion 成对出现 */
  emotion_intensity?: number;
  /** 覆盖参数：仅生成试听模式生效，缺省用引擎配置值 */
  temperature?: number;
  speed_factor?: number;
  sample_steps?: number;
  top_k?: number;
  top_p?: number;
}

/** 同步长请求：等待合成与播放，前端需放宽超时 */
export interface TtsTestResponse {
  success: boolean;
  utterance_id?: string;
  error?: string;
  /** 生成试听模式返回的完整 wav 音频（base64） */
  audio_base64?: string;
  /** 服务端处理耗时（毫秒）：播放模式含播放时长，合成模式为纯合成耗时；失败时计到失败点 */
  elapsed_ms?: number;
  /** 请求起点→首个音频块写进声卡（观众等开口的时长）；锚点事件缺席为 null */
  first_audio_ms?: number | null;
  /** 首声→播放完成（流式引擎此段合成与播放并行）；锚点事件缺席为 null */
  playback_ms?: number | null;
}

/** 台前重播请求：同文本重合成（utterance 事件无服务端留档，前端回传原文本） */
export interface TtsSayRequest {
  text: string;
  /** 这句的情绪提示（Emotion 枚举值）；发言卡持有该句落库的情绪，原样回传 */
  emotion?: string;
  /** 情绪强度 0~1 */
  emotion_intensity?: number;
}

/** 台前重播响应（同步长请求；合成失败时引擎已发 tts.utterance.failed） */
export interface TtsSayResponse {
  success: boolean;
  utterance_id?: string;
  error?: string;
}

/** 调试页合成参数描述表单项：由引擎上报（仅 GPT-SoVITS 实现），default 同时是表单初始值与"重置"基准 */
export interface TtsDebugParamInfo {
  key: string;
  label: string;
  min: number;
  max: number;
  step: number;
  precision: number;
  default: number;
}

export interface TtsStatusResponse {
  available: boolean;
  stats: Record<string, unknown>;
  /** 引擎上报的调试参数描述表；未上报（非 GSV 引擎）为 null，前端据此隐藏参数区 */
  debug_params?: TtsDebugParamInfo[] | null;
}
