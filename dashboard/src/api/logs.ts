/** 日志落盘历史 API 客户端（日志查看器"加载更早 / 时间跳转 / 服务端搜索"数据源）。 */

import api from './client';
import type {
  LogsQueryResponse,
} from '@/types';

// 日志落盘历史（日志查看器"加载更早/时间跳转/服务端搜索"数据源）
//
// `GET /logs`：扫 logs/webui 按天 JSONL（默认仅 INFO 及以上，DEBUG 只在实时
// 尾部缓冲）；窗口起点缺省=本次启动时刻，显式传 start_ms 可跨启动跳转（复盘）。
export const logsApi = {
  list: (params?: {
    start_ms?: number;
    end_ms?: number;
    before_timestamp_ms?: number;
    levels?: string;
    modules?: string;
    q?: string;
    take?: 'newest' | 'oldest';
    limit?: number;
  }) => api.get<LogsQueryResponse>('/logs', { params }),
};
