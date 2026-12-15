"""当前任务态对象与批次终止策略选择的单元测试。

委派态/主控态终止语义的完整行为由委派 e2e、主控模式等既有测试覆盖；这里只锁三件事：
TaskRunState 各方法的状态翻转、agent 历史属性名到状态对象的代理读写、终止策略按模式选择。
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agents.minecraft.agent import MinecraftAgent
from src.agents.minecraft.batch_termination import DelegationBatchTermination, LeadBatchTermination
from src.agents.minecraft.task_state import TaskRunState

from tests.agents.minecraft_v1_fakes import assemble_minecraft_agent


def _agent() -> MinecraftAgent:
    """构造未启动的 agent（只测属性代理与策略选择，不连 LLM）。"""
    llm = MagicMock()
    llm.generate = AsyncMock()
    agent: MinecraftAgent = assemble_minecraft_agent(llm=llm, live=True)
    return agent


def test_task_run_state_waiting_for_streamer_covers_finished_and_suspended() -> None:
    state = TaskRunState()
    # 初始（未接单）即"手里没有在办任务"：已交付
    assert state.waiting_for_streamer() is True
    state.start_new_instruction()
    assert state.waiting_for_streamer() is False
    state.clear_suspension()
    assert state.waiting_for_streamer() is False
    state.suspended = True
    assert state.waiting_for_streamer() is True


def test_task_run_state_begin_batch_resets_batch_scoped_flags_only() -> None:
    state = TaskRunState()
    state.start_new_instruction()
    state.reported = True
    state.note_delivery_reminder()
    state.begin_batch()
    # 上报与交付提醒是批级标志，随批复位；交付/挂起等跨批形态不动
    assert state.reported is False
    assert state.delivery_reminded is False
    assert state.finished is False


@pytest.mark.parametrize(
    ("attr", "state_attr"),
    [
        ("_task_finished", "finished"),
        ("_task_suspended", "suspended"),
        ("_task_reported", "reported"),
        ("_delivery_reminded", "delivery_reminded"),
    ],
)
def test_agent_private_flags_proxy_to_task_run_state(attr: str, state_attr: str) -> None:
    agent = _agent()
    state = agent._task_run_state
    # 四个历史属性名读写都落到同一个 TaskRunState 对象上
    assert getattr(state, state_attr) == getattr(agent, attr)
    # 经属性名写入（与历史代码与既有测试的用法一致）
    setattr(agent, attr, True)
    assert getattr(state, state_attr) is True
    assert agent._task_run_state is state


def test_batch_termination_selected_by_mode() -> None:
    agent = _agent()
    assert isinstance(agent._batch_termination(), DelegationBatchTermination)
    agent._in_lead_mode = True
    assert isinstance(agent._batch_termination(), LeadBatchTermination)
