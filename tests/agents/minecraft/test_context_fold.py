"""Minecraft 上下文后台折叠请求与参数校验单元测试。"""

from __future__ import annotations

from src.agents.minecraft.context_fold import FOLD_TOOL, FoldProposal, parse_fold_calls, propose_folds
from src.modules.context import FoldRange
from src.modules.llm.payload import Response, ToolCall
from tests.modules.llm.fakes import FakeLLMManager


async def test_propose_folds_enforces_strict_tool_arguments() -> None:
    """propose_folds 调用 llm.generate 时必须开启 strict_tool_arguments=True。"""
    llm = FakeLLMManager(
        Response(
            success=True,
            tool_calls=[
                ToolCall(
                    id="call_1",
                    name=FOLD_TOOL,
                    arguments={"folds": [{"start": "m0001", "end": "m0010", "summary": "已完成前期采集"}]},
                )
            ],
        )
    )
    proposal = await propose_folds(
        llm,
        history=[{"role": "user", "content": "继续"}],
        tools=[{"type": "function", "function": {"name": FOLD_TOOL}}],
        ranges=[FoldRange(start="m0001", end="m0010", tokens=1500, tools=())],
        tokens=3000,
        max_chars=400,
        profile="minecraft",
    )
    assert proposal.error == ""
    assert len(proposal.requests) == 1
    assert proposal.requests[0].summary == "已完成前期采集"
    assert llm.calls[-1]["strict_tool_arguments"] is True


def test_parse_fold_calls_rejects_arguments_error_and_malformed_folds() -> None:
    """遇 arguments_error 或畸形 folds 结构时标错整笔丢弃，不静默产出截断摘要。"""
    err_resp = Response(
        success=True,
        tool_calls=[
            ToolCall(
                id="call_err",
                name=FOLD_TOOL,
                arguments={"folds": [{"start": "m0001", "end": "m0008", "summary": "半截摘要"}]},
                raw_arguments='{"folds": [{"start": "m0001"',
                arguments_error="unterminated string",
            )
        ],
    )
    err_proposal = parse_fold_calls(err_resp)
    assert isinstance(err_proposal, FoldProposal)
    assert err_proposal.requests == []
    assert "unterminated string" in err_proposal.error

    malformed_resp = Response(
        success=True,
        tool_calls=[
            ToolCall(
                id="call_bad_list",
                name=FOLD_TOOL,
                arguments={"folds": [{"start": "m0001", "end": "m0008", "summary": "有效一段"}, "碎片"]},
            )
        ],
    )
    malformed_proposal = parse_fold_calls(malformed_resp)
    assert malformed_proposal.requests == []
    assert malformed_proposal.error != ""

    non_list_resp = Response(
        success=True,
        tool_calls=[ToolCall(id="call_bad_type", name=FOLD_TOOL, arguments={"folds": "not-a-list"})],
    )
    non_list_proposal = parse_fold_calls(non_list_resp)
    assert non_list_proposal.requests == []
    assert non_list_proposal.error != ""
