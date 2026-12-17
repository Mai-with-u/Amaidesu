/**
 * Dashboard API 客户端的转发桶。
 *
 * 端点实现按业务域拆到本目录各文件（拆分动机见 api/clips.ts 头注释：
 * 集中在本文件会随端点增长持续膨胀），本文件只做转发、不承载定义；
 * 消费方继续从 `@/api` 导入即可，不必改路径。切片 / 场次管理等既有
 * 域文件按既有方式直接从 `@/api/clips` 等子路径导入。
 */

// 共享 axios 实例（各域客户端经 ./client 复用；default 导出保持原样）
export { default } from './client';

// 系统与组件
export * from './system';

// 配置与调试
export * from './config';
export * from './debug';
export * from './logs';

// LLM 与能力面板
export * from './llm';
export * from './tools';
export * from './skills';

// Agent 与任务
export * from './agents';

// 模拟与编排
export * from './simulator';
export * from './rundown';
export * from './talkcards';
export * from './liveSessions';

// 通道
export * from './events';

// 观众与主播
export * from './viewers';
export * from './streamer';

// 形象与视觉
export * from './avatar';
export * from './vision';

// 记忆与复盘
export * from './memory';
export * from './players';
export * from './review';
