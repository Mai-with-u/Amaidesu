/**
 * 直播切片类型（后端契约：src/modules/dashboard/schemas/clips.py + storage models/clipping.py）
 */

/** 段来源：ai = AI 提议；manual = 运营手建 */
export type ClipSegmentOrigin = 'ai' | 'manual';

/** 段状态：suggested 提议 → confirmed 待切 → cutting → done / failed；dismissed 弃用 */
export type ClipSegmentStatus =
  | 'suggested'
  | 'confirmed'
  | 'cutting'
  | 'done'
  | 'failed'
  | 'dismissed';

/** 一行切片段（时间用墙钟毫秒，场时间线坐标） */
export interface ClipSegment {
  id: number;
  live_session_id: number;
  origin: ClipSegmentOrigin;
  start_ms: number;
  end_ms: number;
  title: string;
  reason: string;
  status: ClipSegmentStatus;
  output_path: string;
  error_message: string;
  created_at_ms: number;
  updated_at_ms: number;
}

/** 一个匹配到的录播文件 */
export interface RecordingFileInfo {
  path: string;
  file_name: string;
  started_at_ms: number;
  title: string;
  /** 开始时刻识别来源：filename=文件名 / metadata=容器元数据 / inferred=修改时间−时长推断 */
  started_at_source: string;
}

/** 一个自动识别不出的视频文件（待归档候选，附判断归属的推断信息） */
export interface UnmatchedFileInfo {
  path: string;
  file_name: string;
  size_bytes: number;
  mtime_ms: number;
  duration_s: number | null;
  inferred_start_ms: number | null;
  inferred_end_ms: number | null;
}

/** 录播目录视频清单一行（"匹配录播文件"选择器数据源） */
export interface CatalogEntryInfo {
  path: string;
  file_name: string;
  size_bytes: number;
  mtime_ms: number;
  duration_s: number | null;
  inferred_start_ms: number | null;
  inferred_end_ms: number | null;
  started_at_ms: number | null;
  started_at_source: string | null;
  matched_session_ids: number[];
  assigned_session_id: number | null;
  /** 文件名裸日期线索（当日 00:00 毫秒；识别/推算不出时刻的文件才填，供推荐排序） */
  filename_date_ms: number | null;
}

/** 切片页场次列表一行 */
export interface ClippedSessionItem {
  live_session_id: number;
  started_at_ms: number;
  ended_at_ms: number | null;
  title: string;
  /** 标题是否正好是开播时刻的默认时间名（后端判定，随数据下发） */
  is_default_title: boolean;
  /** 模型写的这场概览；null 即还没生成 */
  overview: string | null;
  /** 运营者手写的场次备注；null 即没写 */
  notes: string | null;
  file_count: number;
  /** 待切片段数（状态为 suggested+confirmed 的段合计） */
  pending_count: number;
  /** 已出片段数（状态为 done 的段） */
  done_count: number;
}

/** [clipping] 配置段（页内配置卡读写） */
export interface ClipConfig {
  enabled: boolean;
  recording_dir: string;
  ffmpeg_path: string;
  output_dir: string;
  llm_profile: string;
  reencode: boolean;
  min_segment_seconds: number;
  max_segment_seconds: number;
}

/** 切片配置读面（含装配态） */
export interface ClipConfigState {
  assembled: boolean;
  config: ClipConfig;
  recording_dir_exists: boolean;
}

/** 预览播放状态（useClips 维护；墙钟映射供播放头回时间轴与入出点标记取位） */
export interface ClipPreviewState {
  src: string;
  title: string;
  /** 起播位置（视频内秒） */
  seekS: number;
  /** 从起播计的自动停点（秒）；null = 自由浏览不自动停 */
  durationS: number | null;
  /** 视频 t=0 对应的墙钟毫秒（整场=文件起点；段级现转=现转窗口起点；产物=段起点） */
  wallStartMs: number;
  sourcePath: string;
  /** 是否整场直服（可自由拖动全场；段级现转与产物只含局部） */
  wholeFile: boolean;
}

/** 配置保存结果（写盘 + 免重启重装配） */
export interface ClipConfigApplyResult {
  success: boolean;
  message: string;
  assembled: boolean;
  recording_dir_exists: boolean;
}
