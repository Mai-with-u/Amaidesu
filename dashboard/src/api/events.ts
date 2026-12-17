/** 事件历史 API 客户端（游标续传；断线补缺口与时间窗查询共用）。 */

import api from './client';
import type {
  EventListResponse,
} from '@/types';

// 事件历史（游标续传；历史范围由内存缓冲扩展到落盘文件）
//
// `GET /events?since_id=`：返回游标之后的事件缺口（断线/刷新后由 store 调用补齐，
// 只读内存环形缓冲）。
// `GET /events?start_ms=&before_timestamp_ms=&take=`：时间窗查询（内存环形 ∪
// logs/events 落盘文件），供事件页"加载更早/时间跳转"；窗口起点缺省=本次启动。
export const eventsApi = {
  list: (params?: {
    since_id?: string;
    limit?: number;
    start_ms?: number;
    before_timestamp_ms?: number;
    take?: 'newest' | 'oldest';
  }) => api.get<EventListResponse>('/events', { params }),
};
