"""周期复位登记表的单元测试。

五入口的清理行为由各入口的既有测试覆盖；这里只锁登记表自身的行级语义：
静默提醒解说豁免标记在收手档一并清零（收手也是一轮的终点，标记不得跨收手残留，
否则收手与下一批之间的窗口内首步解说会获得本该失效的豁免资格）。
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from src.agents.minecraft.cycle_reset import RESET_SCOPE_LEAD_TAKE, RESET_SCOPE_RELEASE, apply_cycle_reset
from src.agents.minecraft.agent import MinecraftAgent

from tests.agents.minecraft_v1_fakes import assemble_minecraft_agent


def _agent() -> MinecraftAgent:
    """构造未启动的 agent（只测登记表行的清零动作，不连 LLM）。"""
    llm = MagicMock()
    llm.generate = AsyncMock()
    agent: MinecraftAgent = assemble_minecraft_agent(llm=llm, live=True)
    return agent


async def test_release_scope_clears_pending_silence_nudge_commentary() -> None:
    agent = _agent()
    try:
        agent._pending_silence_nudge_commentary = True
        await apply_cycle_reset(agent, (RESET_SCOPE_RELEASE,))
        assert agent._pending_silence_nudge_commentary is False
    finally:
        await agent.stop()


async def test_lead_take_scope_still_clears_pending_silence_nudge_commentary() -> None:
    agent = _agent()
    try:
        agent._pending_silence_nudge_commentary = True
        await apply_cycle_reset(agent, (RESET_SCOPE_LEAD_TAKE,))
        assert agent._pending_silence_nudge_commentary is False
    finally:
        await agent.stop()
