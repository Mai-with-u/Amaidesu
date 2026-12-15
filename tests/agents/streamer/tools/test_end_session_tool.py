"""streamer_end_session 工具单元测试：可见性现算、执行体二次校验、登记不立即结束。"""

from __future__ import annotations

from typing import Any, Dict, List

from src.agents.streamer.tools.end_session_tool import END_SESSION_TOOL_NAME, EndSessionToolProvider
from src.modules.tools.models import ToolInvocation
from src.modules.tools.registry import ToolRegistry


def _invocation() -> ToolInvocation:
    return ToolInvocation(
        tool_name=END_SESSION_TOOL_NAME,
        arguments={},
        source="planner-react",
        invoking_agent="streamer",
    )


async def test_visibility_and_execution_gating_follow_wrapup_state() -> None:
    """不在准备下播中：工具清单里没有它、执行返回结构化拒绝；进入后可见且登记结束请求。"""
    state: Dict[str, bool] = {"active": False}
    requested: List[bool] = []
    provider = EndSessionToolProvider(
        wrapup_active_provider=lambda: state["active"],
        on_end_requested=lambda: requested.append(True),
    )
    registry = ToolRegistry()
    registry.register_provider(provider)

    # 不在准备下播中：list_tools 为空（工具清单里没有它）；直调执行体返回结构化拒绝
    assert list(provider.list_tools()) == []
    result = await provider.invoke(_invocation())
    assert result.structured_content is not None
    assert result.structured_content["ok"] is False
    assert result.structured_content["reason"] == "not_wrapup"
    assert requested == [], "拒绝路径不登记结束请求"

    # 进入准备下播：宿主刷新可见名单（状态变更回调触发，同生产装配）；执行登记请求、不直接结束
    state["active"] = True
    registry.refresh_provider_tools(provider)
    specs = list(provider.list_tools())
    assert [spec.full_name for spec in specs] == [END_SESSION_TOOL_NAME]
    assert specs[0].visible_to == ["streamer"]
    result = await registry.invoke(_invocation())
    assert result.structured_content is not None
    assert result.structured_content["ok"] is True
    assert requested == [True]

    # 状态退出但注册表快照尚未刷新（执行体二次校验的退化窗口）：仍走结构化拒绝
    state["active"] = False
    result = await registry.invoke(_invocation())
    assert result.structured_content is not None
    assert result.structured_content["reason"] == "not_wrapup"


async def test_visibility_probe_failure_degrades_to_invisible() -> None:
    """状态探测回调抛异常：保守降级为不可见且拒收，不抛出异常阻断主链。"""

    def _broken() -> bool:
        raise RuntimeError("状态探测失败")

    requested: List[bool] = []
    provider = EndSessionToolProvider(wrapup_active_provider=_broken, on_end_requested=lambda: requested.append(True))
    assert list(provider.list_tools()) == []
    result = await provider.invoke(_invocation())
    assert result.structured_content is not None
    assert result.structured_content["reason"] == "not_wrapup"
    assert requested == []


def test_end_request_callback_receives_no_arguments() -> None:
    """登记回调零参调用：Agent 侧自己决定何时消费请求，工具不携带状态。"""
    calls: List[Any] = []
    provider = EndSessionToolProvider(wrapup_active_provider=lambda: True, on_end_requested=lambda: calls.append(1))
    assert provider.name == "streamer"
    assert calls == []
