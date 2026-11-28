"""minecraft_todo 参数校验与事件流失败态上报回归测试。"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

import pytest

from src.agents.minecraft.state import MinecraftAgentState
from src.agents.minecraft.tools import MinecraftToolProvider, build_todo_spec
from src.modules.events.event_bus import EventBus
from src.modules.events.payloads.tool_result import ToolResultPayload
from src.modules.tools.models import ToolInvocation
from src.modules.tools.registry import ToolRegistry


def _make_invocation(arguments: Dict[str, Any]) -> ToolInvocation:
    return ToolInvocation(
        tool_name=build_todo_spec().full_name,
        arguments=arguments,
        source="minecraft-react",
        invoking_agent="minecraft",
    )


@pytest.mark.parametrize(
    ("arguments", "expected_fragment"),
    [
        ({}, "未知 action"),
        ({"action": ""}, "未知 action"),
        ({"action": "   "}, "未知 action"),
        ({"action": None}, "未知 action"),
        ({"action": "update"}, "未知 action"),
        ({"action": "write"}, "todos"),
        ({"action": "write", "todos": "not-a-list"}, "todos"),
    ],
    ids=[
        "missing-action",
        "empty-action",
        "blank-action",
        "none-action",
        "unknown-action",
        "write-missing-todos",
        "write-non-list-todos",
    ],
)
async def test_minecraft_todo_invalid_args_report_error_status_on_event_bus(
    arguments: Dict[str, Any],
    expected_fragment: str,
) -> None:
    """参数非法或未知 action 时走框架业务失败通道，事件流必须记为 status=error 而非 success。"""
    bus = EventBus(enable_stats=False)
    received: List[Tuple[str, ToolResultPayload]] = []

    async def _on_result(event_name: str, payload: ToolResultPayload, source: str) -> None:
        del source
        received.append((event_name, payload))

    bus.on("tool.result.#", _on_result, ToolResultPayload)
    registry = ToolRegistry(event_bus=bus)
    registry.register_provider(MinecraftToolProvider(state=MinecraftAgentState()))

    try:
        result = await registry.invoke(_make_invocation(arguments))
        await bus.wait_until_drained()

        assert result.success is False
        assert result.failure_kind == "business"
        assert result.error_message is not None and expected_fragment in result.error_message

        assert len(received) == 1
        event_name, payload = received[0]
        assert event_name == "tool.result.minecraft_todo"
        assert payload.status == "error"
        assert payload.error_message is not None and expected_fragment in payload.error_message
    finally:
        await bus.cleanup()


async def test_minecraft_todo_business_failures_do_not_trip_circuit_breaker() -> None:
    """连续传错参属于业务拒绝而非执行故障，不得触发熔断器，随后合法读写仍正常成功。"""
    bus = EventBus(enable_stats=False)
    statuses: List[str] = []

    async def _on_result(event_name: str, payload: ToolResultPayload, source: str) -> None:
        del event_name, source
        statuses.append(payload.status)

    bus.on("tool.result.#", _on_result, ToolResultPayload)
    registry = ToolRegistry(event_bus=bus)
    registry.register_provider(MinecraftToolProvider(state=MinecraftAgentState()))

    try:
        for _ in range(5):
            bad = await registry.invoke(_make_invocation({"action": ""}))
            assert bad.success is False
            assert bad.failure_kind == "business"
        assert registry.is_tripped("minecraft_todo") is False

        ok_write = await registry.invoke(
            _make_invocation({"action": "write", "todos": [{"content": "收集原木", "status": "in_progress"}]})
        )
        ok_read = await registry.invoke(_make_invocation({"action": "read"}))
        await bus.wait_until_drained()

        assert ok_write.success is True
        assert ok_read.success is True
        assert ok_read.structured_content is not None
        assert ok_read.structured_content["todos"] == [{"content": "收集原木", "status": "in_progress"}]
        assert statuses == ["error", "error", "error", "error", "error", "success", "success"]
    finally:
        await bus.cleanup()
