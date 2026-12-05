/**
 * Agent 注册名的前端单一事实源，与后端 Agent 注册名一致（注册名 = src/agents/<名>/ 的目录名）。
 * 干预发话目标、时间线分侧等按名字归类的地方统一从这里取值，不各处散落字面量。
 */

/** 主播 Agent 注册名 */
export const STREAMER_AGENT_NAME = 'streamer';

/** 游戏 Agent（Minecraft）注册名 */
export const MINECRAFT_AGENT_NAME = 'minecraft';
