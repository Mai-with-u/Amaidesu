/**
 * 后端 REST/WS 接口类型定义的转发桶。
 *
 * 类型定义按业务域拆到本目录各文件（拆分动机同 api/clips.ts 先例：集中在
 * 本文件会随每次后端加字段持续膨胀），本文件只做转发、不承载定义；
 * 消费方继续从 `@/types` 导入即可，不必改路径。
 *
 * ## 契约类型的两层机制
 *
 * - **生成面**：`schema.gen.ts` 由 `pnpm gen:api` 从 `openapi.json` 生成
 *   （后者由后端 `uv run python scripts/export_openapi.py` 从 FastAPI app
 *   导出入库），只生成不改；后端改了 Pydantic schema 后按这条链重跑，
 *   一致性由后端测试 `tests/modules/dashboard/test_openapi_contract.py` 把关。
 * - **手写面**：本目录其余文件。已迁移的域（目前 system）响应形状只做
 *   `schema.gen.ts` 的别名转发；未迁移的域仍是手抄定义，后续批次逐域换掉。
 *   不进 OpenAPI 契约的形状（WS 推送载荷、纯前端 UI 类型）永远留在手写面。
 */

// 系统与组件
export * from './system';
export * from './components';

// Agent 与任务
export * from './agents';

// 配置与调试
export * from './config';
export * from './debug';
export * from './logs';

// 主播决策与表达
export * from './streamer';

// WS 通道词汇（词汇表本体在 ./events，此处只转发类型）
export type {
  WsKind,
  WsMessageType,
  WebSocketMessage,
  ThinkingDelta,
  ThinkingStreamEnd,
  SubscribeRequest,
  EventListResponse,
} from './events';

// 能力面板
export * from './tools';
export * from './skills';

// 模拟与编排
export * from './simulator';
export * from './rundown';
export * from './talkcards';
export * from './liveSessions';

// 形象与视觉
export * from './avatar';
export * from './vision';

// 观众与记忆
export * from './viewers';
export * from './memory';

// 既有的域文件（设置 / LLM / 复盘 / 场次管理 / 技能）
export * from './settings';
export * from './llm';
export * from './review';
export * from './session';
export * from './skills';
