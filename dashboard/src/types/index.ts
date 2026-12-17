/**
 * 后端 REST/WS 接口类型定义的转发桶。
 *
 * 类型定义按业务域拆到本目录各文件（拆分动机同 api/clips.ts 先例：集中在
 * 本文件会随每次后端加字段持续膨胀），本文件只做转发、不承载定义；
 * 消费方继续从 `@/types` 导入即可，不必改路径。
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
