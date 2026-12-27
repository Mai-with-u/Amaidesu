/**
 * system 域接口类型（`/api/v1/system/*`）。
 *
 * 本域已迁移到生成契约（两层机制见 `./index.ts` 头注释）：下面的名字都是
 * 生成的 `schema.gen.ts` 的别名，不再手抄后端 Pydantic 模型。后端改字段后
 * 重跑 `pnpm gen:api`，这层与消费方自动跟着契约走；语义注释（字段口径、
 * 状态枚举含义）优先落在后端 schema 的 docstring，随契约生成进 schema.gen.ts。
 *
 * 迁移时修正的手抄漂移：`GroupStatus.enabled` 原手抄为 boolean，契约实为
 * 计数 int；健康检查响应原拆成 `SystemHealthResponse`（半份）与
 * `SystemHealthWallResponse`（全份）两个名字，契约只有一个 HealthResponse。
 */

import type { components } from './schema.gen';

type Schemas = components['schemas'];

/** GET /system/status 响应：运行时元信息 + 三组组件统计 + EventBus 吞吐 + LLM 致命故障快照。 */
export type SystemStatusResponse = Schemas['SystemStatusResponse'];

/** 组件组（collectors / agents / tools）运行统计：enabled/started 均为计数。 */
export type GroupStatus = Schemas['GroupStatus'];

/** EventBus 总吞吐统计。 */
export type EventBusStats = Schemas['EventBusStats'];

/** 单个 LLM 用途档尚未解除的致命故障（需运营人工处理：余额不足 / 鉴权失败 / 连不上）。 */
export type LLMFatalFaultItem = Schemas['LLMFatalFaultItem'];

/** GET /system/changelog 响应：CHANGELOG.md 原文（markdown），前端渲染。 */
export type ChangelogResponse = Schemas['ChangelogResponse'];

/** GET /system/health 响应：进程存活面 + 连接健康墙聚合。 */
export type HealthResponse = Schemas['HealthResponse'];

/** 连接健康墙单项：一个可观测组件的连接态快照（只读探查，不触发动作）。 */
export type DomainHealthItem = Schemas['DomainHealthItem'];
