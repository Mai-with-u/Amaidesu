"""Minecraft 上下文后台折叠请求与参数校验单元测试。"""

from __future__ import annotations

from src.agents.minecraft.context_fold import (
    FOLD_TOOL,
    FoldProposal,
    fold_request_message,
    parse_fold_calls,
    propose_folds,
)
from src.modules.context import FoldRange
from src.modules.llm.payload import Response, ToolCall
from tests.modules.llm.fakes import FakeLLMManager


def test_fold_request_message_carries_volatile_state_and_unfinished_rules() -> None:
    """整理请求正文带上两条防驻留规则：随时会变的当时有什么不进摘要；未完成条目每次折叠续带。"""
    message = fold_request_message(
        [FoldRange(start="m0001", end="m0010", tokens=1500, tools=())],
        tokens=3000,
        max_chars=400,
    )
    content = message["content"]
    # 规则甲：背包/位置/血量饱食这类随时会变的读数不写进摘要，以最新任务状态为准；做过什么照常写
    assert "背包清单、所处位置、血量饱食" in content
    assert "不写进摘要" in content
    assert "当前值以最新的任务状态为准" in content
    assert "做过什么、拿到了多少照常写" in content
    # 规则乙：前文摘要标了未完成的条目，没确认完成前每次折叠都继续带上
    assert "没确认完成之前" in content
    assert "每次折叠都要继续带上" in content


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
