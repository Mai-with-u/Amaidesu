/** 配置 API 客户端：合并视图读取、重启/关停触发、批量原子写回。 */

import api from './client';
import type {
  ConfigBatchSaveResponse,
  ConfigGetResponse,
  ConfigUpdateResponse,
} from '@/types';

// 配置
//
// 后端 `/api/v1/config` 返回各配置文件 scope 展平的合并视图（敏感字段以
// 占位文案遮蔽）；`/api/v1/config/schema` 返回按文件归组的 groups。设置页
// 的读写走 stores/settings.ts（pending 队列流）；此处暴露重启触发、合并
// 视图读取，以及小部件管理页等页面直接使用的批量原子写回入口。
export const configApi = {
  restart: () => api.post<ConfigUpdateResponse>('/config/restart'),
  // 关闭整个服务进程（不拉起新实例，服务保持停止直到再次手动启动）
  shutdown: () => api.post<ConfigUpdateResponse>('/config/shutdown'),
  getConfig: () => api.get<ConfigGetResponse>('/config'),
  // 批量原子写回：全成或整批回退（后端保证）；requires_restart 表示改动须重启生效
  saveBatch: (changes: { key: string; value: unknown }[]) =>
    api.post<ConfigBatchSaveResponse>('/config/batch', { changes }),
};
