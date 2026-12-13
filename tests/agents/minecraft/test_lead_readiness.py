"""MinecraftAgent 自主领航就绪明细（lead_readiness 三态与分项判定）测试。

覆盖：未开播 = pending_live；MCP 断开 / 工具不可用 / LLM 不可用 = fault（带中文原因）；
全部通过 = ready；每个场景同时断言 ``can_take_lead()`` 与 ``lead_readiness().ready``
一致（单一事实源）。
"""

from __future__ import annotations

from types import SimpleNamespace

from src.modules.llm.payload import Response
from tests.agents.minecraft_v1_fakes import (
    FakeMaicraft,
    ScriptLlm,
    assemble_minecraft_agent,
    make_minecraft_agent,
    offline_config,
)


def ok_llm() -> ScriptLlm:
    """可应答的剧本 LLM 替身（满足能力协议），供"LLM 可用"场景注入。"""
    return ScriptLlm(lambda messages: Response(success=True, content="好"))


def labels_of(agent) -> list[str]:
    return [item.label for item in agent.lead_readiness().items]


async def test_lead_readiness_not_live_is_pending_live() -> None:
    """未开播：pending_live，原因是开播提示；即便连接也未建立也不算 fault。"""
    agent = assemble_minecraft_agent(live=False)
    detail = agent.lead_readiness()
    assert detail.ready is False
    assert detail.state == "pending_live"
    assert detail.reason == "未开播，开播后可接管"
    assert labels_of(agent) == ["开播", "游戏连接", "游戏工具", "LLM 可用"]
    assert detail.items[0].ok is False
    assert agent.can_take_lead() is False


async def test_lead_readiness_mcp_disconnected_is_fault() -> None:
    """已开播但 MCP 连接未建立：fault，原因"游戏连接未建立"。"""
    agent = assemble_minecraft_agent(
        config=offline_config(),
        live=True,
        llm=ok_llm(),
        mcp_client=SimpleNamespace(connected=False),
    )
    detail = agent.lead_readiness()
    assert detail.state == "fault"
    assert detail.reason == "游戏连接未建立"
    assert detail.ready is False
    assert agent.can_take_lead() is detail.ready


async def test_lead_readiness_no_tools_is_fault() -> None:
    """已开播、连接在但游戏工具名单为空：fault，原因"游戏工具不可用"。"""
    agent = assemble_minecraft_agent(
        config=offline_config(),
        live=True,
        llm=ok_llm(),
        mcp_client=SimpleNamespace(connected=True),
    )
    detail = agent.lead_readiness()
    assert detail.state == "fault"
    assert detail.reason == "游戏工具不可用"
    assert detail.items[1].ok is True and detail.items[2].ok is False
    assert agent.can_take_lead() is detail.ready


async def test_lead_readiness_llm_missing_is_fault() -> None:
    """已开播、连接与工具都在但未注入 LLM：fault，原因"LLM 暂不可用"。"""
    agent = assemble_minecraft_agent(
        config=offline_config(),
        live=True,
        llm=None,
        mcp_client=SimpleNamespace(connected=True),
        mcp_provider=FakeMaicraft(),
    )
    detail = agent.lead_readiness()
    assert detail.state == "fault"
    assert detail.reason == "LLM 暂不可用"
    assert detail.items[3].ok is False
    assert agent.can_take_lead() is detail.ready


async def test_lead_readiness_all_pass_is_ready_and_consistent_with_can_take_lead() -> None:
    """四项全过：ready、原因空串；can_take_lead 与明细 ready 一致。"""
    agent, _llm, _bus = await make_minecraft_agent(server=FakeMaicraft())
    try:
        detail = agent.lead_readiness()
        assert detail.ready is True
        assert detail.state == "ready"
        assert detail.reason == ""
        assert all(item.ok for item in detail.items)
        assert agent.can_take_lead() is True
    finally:
        await agent.stop()
