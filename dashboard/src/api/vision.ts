/** 视觉捕获 API 客户端（显示器枚举 + 预览叠框）。 */

import api from './client';
import type {
  VisionMonitorsResponse,
  VisionPreviewResponse,
} from '@/types';

// Vision（视觉捕获：显示器枚举 + 预览叠框）
//
// `GET /vision/monitors` 列显示器（mss 枚举；含 index/left/top/width/height/
// is_primary）；`GET /vision/preview` 抓一帧并按 region 在图上叠红框。
// 后端不调 VLM、不缓存、不轮询、不视频流——纯抓帧。
export const visionApi = {
  listMonitors: () => api.get<VisionMonitorsResponse>('/vision/monitors'),
  preview: (params: { monitor_index: number; region?: string; max_width?: number }) =>
    api.get<VisionPreviewResponse>('/vision/preview', { params }),
};
