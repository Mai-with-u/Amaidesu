/** 配置合并视图与批量写回接口类型（`/api/v1/config*`）。 */
// 配置

/** 合并视图响应（GET /api/v1/config）：顶层键为七个配置 scope 的展平字典 */
export interface ConfigGetResponse {
  config: Record<string, unknown>;
}

/** 批量写回中单条变更的处理结果 */
export interface ConfigBatchResultItem {
  key: string;
  success: boolean;
}

/** 批量写回中失败条目的错误明细 */
export interface ConfigBatchErrorItem {
  key: string;
  message: string;
}

/** 批量原子写回响应（POST /api/v1/config/batch）：全成或整批回退；
 *  requires_restart 表示改动须重启生效 */
export interface ConfigBatchSaveResponse {
  success: boolean;
  message: string;
  requires_restart?: boolean;
  results?: ConfigBatchResultItem[];
  errors?: ConfigBatchErrorItem[];
}
