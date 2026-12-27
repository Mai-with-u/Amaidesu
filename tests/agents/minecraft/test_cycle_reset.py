"""周期复位登记表的单元测试。

五入口的清理行为由各入口的既有测试覆盖；这里只锁登记表自身的行级语义：
- 静默提醒解说豁免标记在收手档一并清零——收手也是一轮的终点，标记不得跨收手残留，
  否则收手与下一批之间的窗口内首步解说会获得本该失效的豁免资格。
- 待刷公屏自发言与折叠自发言待读回目标在接主控、交主控档清空——与"待刷公屏文本/玩家/发送者"
  同族同档位，防止旧任务攒下的公屏句在交接后的新语境里发出。
"""

from __future__ import annotations

from typing import Callable
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agents.minecraft.cycle_reset import (
    RESET_SCOPE_LEAD_GIVE,
    RESET_SCOPE_LEAD_TAKE,
    RESET_SCOPE_RELEASE,
    apply_cycle_reset,
)
from src.agents.minecraft.agent import MinecraftAgent
from src.agents.minecraft.maicraft import GoalRun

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


def _folded_self_chat_run() -> GoalRun:
    """造一个已结束的 sequence 目标：复位动作只清列表，实例内容不参与断言。"""
    return GoalRun(
        goal_id=1,
        ability="maicraft:sequence",
        purpose="测复位清列表",
        state="finished",
        question=None,
        result={"status": "done"},
        doing="",
        data={},
    )


@pytest.mark.parametrize(
    ("seed", "field", "scope"),
    [
        (
            lambda agent: agent._pending_self_chats.append("上一任务攒下的发言"),
            "_pending_self_chats",
            RESET_SCOPE_LEAD_TAKE,
        ),
        (
            lambda agent: agent._pending_self_chats.append("上一任务攒下的发言"),
            "_pending_self_chats",
            RESET_SCOPE_LEAD_GIVE,
        ),
        (
            lambda agent: agent._pending_folded_self_chat_runs.append(_folded_self_chat_run()),
            "_pending_folded_self_chat_runs",
            RESET_SCOPE_LEAD_TAKE,
        ),
        (
            lambda agent: agent._pending_folded_self_chat_runs.append(_folded_self_chat_run()),
            "_pending_folded_self_chat_runs",
            RESET_SCOPE_LEAD_GIVE,
        ),
    ],
    ids=["自发言-接主控", "自发言-交主控", "折叠自发言目标-接主控", "折叠自发言目标-交主控"],
)
async def test_lead_handover_scopes_clear_pending_self_chat_buffers(
    seed: Callable[[MinecraftAgent], None], field: str, scope: str
) -> None:
    agent = _agent()
    try:
        seed(agent)
        await apply_cycle_reset(agent, (scope,))
        assert getattr(agent, field) == []
    finally:
        await agent.stop()
