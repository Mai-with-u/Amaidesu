"""系统能力发现与跨 Agent 请求生命周期（游戏主控态截图发群回归）。"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

from src.modules.agents import (
    AgentManager,
    BaseAgent,
    LeadCoordinator,
    LeadHandoverContext,
    build_agent_control_provider,
)
from src.modules.agents.cross_agent_requests import CrossAgentRequestTracker
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.live import LiveEndedPayload
from src.modules.tools.models import ToolExecutionResult, ToolInvocation, ToolSpec
from src.modules.tools.provider import BaseToolProvider
from src.modules.tools.registry import ToolRegistry


class _StreamerStub(BaseAgent):
    name = "streamer"
    description = "测试主播"

    def __init__(self) -> None:
        super().__init__(heartbeat_interval_ms=0)

    def list_tools(self) -> Iterable[ToolSpec]:
        return []


class _GameStub(BaseAgent):
    name = "minecraft"
    description = "Minecraft 游戏 Agent"
    supports_autonomous_lead = True

    def __init__(self) -> None:
        super().__init__(heartbeat_interval_ms=0)
        self.suggestions: List[tuple[str, str, Optional[List[str]]]] = []

    def list_tools(self) -> Iterable[ToolSpec]:
        return []

    def receive_delegation(self, *, instruction: str, task_id: str) -> Optional[str]:
        del instruction, task_id
        return None

    def can_take_lead(self) -> bool:
        return True

    async def enter_lead(self, context: LeadHandoverContext) -> bool:
        del context
        return True

    async def yield_lead(self, *, reason: str = "") -> str:
        del reason
        return ""

    async def receive_suggestion(
        self,
        content: str,
        *,
        source: str = "streamer",
        source_dialogue: Optional[List[str]] = None,
    ) -> bool:
        self.suggestions.append((content, source, source_dialogue))
        return True

    def capability_notes(self) -> List[str]:
        return ["游戏能力 photograph：第一人称拍摄干净画面并生成 photo_id"]


class _CapabilityTools(BaseToolProvider):
    name = "maigo"

    def __init__(self) -> None:
        self.invoked: List[Dict[str, Any]] = []

    def list_tools(self) -> Iterable[ToolSpec]:
        return [
            ToolSpec(
                name="post_to_group",
                description="拍第一人称截图并带着 photo_id 发到副屏群，附带游戏截图",
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "content": {"type": "string"},
                        "photo_id": {"type": "string", "description": "来自 photograph 的截图短编号"},
                    },
                },
                kind="sync",
                provider="maigo",
                visible_to=["minecraft", "streamer"],
            ),
            ToolSpec(
                name="secret_dance",
                description="停用的隐藏能力",
                parameters_schema={"type": "object", "properties": {}},
                kind="sync",
                provider="maigo",
                visible_to=["minecraft"],
            ),
            ToolSpec(
                name="remember_place",
                description="记住地标和地点，供以后查看和寻找",
                parameters_schema={"type": "object", "properties": {"name": {"type": "string"}}},
                kind="sync",
                provider="maigo",
                visible_to=["minecraft"],
            ),
        ]

    async def invoke(self, invocation: ToolInvocation) -> ToolExecutionResult:
        self.invoked.append(dict(invocation.arguments))
        return ToolExecutionResult(
            tool_name=invocation.tool_name,
            success=True,
            structured_content={"ok": True, "photo_id": invocation.arguments.get("photo_id", "")},
        )


async def test_framework_capabilities_finds_other_agent_ability_and_request_channel(fake_clock: Any) -> None:
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    manager = AgentManager(tool_registry=registry)
    streamer = _StreamerStub()
    game = _GameStub()
    manager.register(streamer)
    manager.register(game)
    await manager.start_all()
    tools = _CapabilityTools()
    registry.register_provider(tools)
    registry.apply_disabled(["maigo_secret_dance"])
    coordinator = LeadCoordinator(manager, event_bus=bus, clock=fake_clock.now_ms)
    provider = build_agent_control_provider(
        manager, event_bus=bus, clock=fake_clock.now_ms, lead_coordinator=coordinator
    )
    registry.register_provider(provider)

    result = await registry.invoke(
        ToolInvocation(
            tool_name="framework_capabilities",
            arguments={"query": "第一人称截图发群"},
            source="planner-react",
            invoking_agent="streamer",
        )
    )
    assert result.success and result.structured_content is not None
    data = result.structured_content
    assert data["conclusion"] == "available"
    delegated = [item for item in data["delegated"] if item.get("agent") == "minecraft"]
    matched = next(item for item in delegated if item.get("tool") == "maigo_post_to_group")
    assert matched["request_via"] == "framework_delegate"
    assert any("photograph" in item.get("summary", "") for item in delegated)

    # 另一类跨 Agent 能力同样从工具注册表派生，不靠截图专用规则
    generic = await registry.invoke(
        ToolInvocation(
            tool_name="framework_capabilities",
            arguments={"query": "记住地标地点"},
            source="planner-react",
            invoking_agent="streamer",
        )
    )
    assert generic.success and generic.structured_content is not None
    generic_item = next(
        item
        for item in generic.structured_content["delegated"]
        if item.get("agent") == "minecraft" and item.get("tool") == "maigo_remember_place"
    )
    assert generic_item["execution"] == "delegated"
    assert generic_item["request_via"] == "framework_delegate"

    denied = await registry.invoke(
        ToolInvocation(
            tool_name="framework_capabilities",
            arguments={"query": "第一人称截图发群"},
            source="minecraft-react",
            invoking_agent="minecraft",
        )
    )
    assert not denied.success and denied.failure_kind == "business"

    # 停用能力出现在 unavailable 而不是可用列表
    disabled = await registry.invoke(
        ToolInvocation(
            tool_name="framework_capabilities",
            arguments={"query": "隐藏能力"},
            source="planner-react",
            invoking_agent="streamer",
        )
    )
    assert any("secret_dance" in str(item.get("tool")) for item in disabled.structured_content["unavailable"])

    missing = await registry.invoke(
        ToolInvocation(
            tool_name="framework_capabilities",
            arguments={"query": "量子传送"},
            source="planner-react",
            invoking_agent="streamer",
        )
    )
    assert missing.structured_content["matched"] is False
    assert missing.structured_content["conclusion"] == "not_found_in_enabled_system"


async def test_game_lead_suggest_tracks_photo_request_lifecycle_and_deduplicates(fake_clock: Any) -> None:
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    manager = AgentManager(tool_registry=registry)
    streamer = _StreamerStub()
    game = _GameStub()
    manager.register(streamer)
    manager.register(game)
    await manager.start_all()
    tools = _CapabilityTools()
    registry.register_provider(tools)
    coordinator = LeadCoordinator(manager, event_bus=bus, clock=fake_clock.now_ms)
    provider = build_agent_control_provider(
        manager, event_bus=bus, clock=fake_clock.now_ms, lead_coordinator=coordinator
    )
    registry.register_provider(provider)
    assert await coordinator.request_game_lead(LeadHandoverContext(segment_title="测试")) == "minecraft"

    lead_caps = await registry.invoke(
        ToolInvocation(
            tool_name="framework_capabilities",
            arguments={"query": "记住地标地点"},
            source="planner-react",
            invoking_agent="streamer",
        )
    )
    assert lead_caps.success and lead_caps.structured_content is not None
    lead_item = next(
        item
        for item in lead_caps.structured_content["delegated"]
        if item.get("agent") == "minecraft" and item.get("tool") == "maigo_remember_place"
    )
    assert lead_item["request_via"] == "framework_suggest"

    first = await registry.invoke(
        ToolInvocation(
            tool_name="framework_suggest",
            arguments={"content": "拍一张第一人称截图发到群里"},
            source="planner-react",
            invoking_agent="streamer",
        )
    )
    assert first.success and first.structured_content is not None
    request_id = first.structured_content["request_id"]
    assert first.structured_content["status"] == "accepted"
    assert len(game.suggestions) == 1

    # 游戏 Agent 调用仅主播可用的建议入口必须被业务拒绝
    denied_suggest = await registry.invoke(
        ToolInvocation(
            tool_name="framework_suggest",
            arguments={"content": "游戏侧越权转达"},
            source="minecraft-react",
            invoking_agent="minecraft",
        )
    )
    assert not denied_suggest.success and denied_suggest.failure_kind == "business"

    # 同一意图重复提交：复用请求，不向目标 Agent 重复派发
    duplicate = await registry.invoke(
        ToolInvocation(
            tool_name="framework_suggest",
            arguments={"content": "拍一张第一人称截图发到群里"},
            source="planner-react",
            invoking_agent="streamer",
        )
    )
    assert duplicate.success and duplicate.structured_content["deduplicated"] is True
    assert duplicate.structured_content["request_id"] == request_id
    assert len(game.suggestions) == 1

    # 目标自主执行的同类工具（回执里没有请求关联号）不能把别人的请求误结清
    post_result = await registry.invoke(
        ToolInvocation(
            tool_name="maigo_post_to_group",
            arguments={"content": "给你看截图", "photo_id": "photo_6"},
            source="minecraft-react",
            invoking_agent="minecraft",
        )
    )
    assert post_result.success
    await bus.wait_until_drained()
    status = await registry.invoke(
        ToolInvocation(
            tool_name="framework_task_status",
            arguments={"task_id": request_id},
            source="planner-react",
            invoking_agent="streamer",
        )
    )
    assert status.success and status.structured_content is not None
    assert status.structured_content["status"] == "accepted"

    # 目标带着同一请求号回执并给出 photo_id：请求才闭环到 succeeded
    linked_result = await registry.invoke(
        ToolInvocation(
            tool_name="maigo_post_to_group",
            arguments={"content": "给你看截图", "photo_id": "photo_6", "request_id": request_id},
            source="minecraft-react",
            invoking_agent="minecraft",
        )
    )
    assert linked_result.success
    await bus.wait_until_drained()
    status = await registry.invoke(
        ToolInvocation(
            tool_name="framework_task_status",
            arguments={"task_id": request_id},
            source="planner-react",
            invoking_agent="streamer",
        )
    )
    assert status.success and status.structured_content is not None
    assert status.structured_content["status"] == "succeeded"
    assert "photo_6" in status.structured_content["result_summary"]
    assert request_id in provider.guide_for("streamer")

    # 再建一条仍在处理的请求；主控切回主播后同一内容必须走主从门禁，不能借去重返回假成功
    second = await registry.invoke(
        ToolInvocation(
            tool_name="framework_suggest",
            arguments={"content": "再拍一张别的角度发到群里"},
            source="planner-react",
            invoking_agent="streamer",
        )
    )
    assert second.success and second.structured_content is not None
    await coordinator.reclaim_streamer_lead(reason="测试主控切回")
    await bus.wait_until_drained()
    refused = await registry.invoke(
        ToolInvocation(
            tool_name="framework_suggest",
            arguments={"content": "再拍一张别的角度发到群里"},
            source="planner-react",
            invoking_agent="streamer",
        )
    )
    assert not refused.success
    assert len(game.suggestions) == 2


def test_cross_agent_tracker_requires_explicit_id_and_allows_retry_after_success() -> None:
    """只有显式请求号能闭环；没有关联号或异步受理不算成功，成功后同内容可重新发起。"""
    now = [1_000]
    tracker = CrossAgentRequestTracker(clock=lambda: now[0], ttl_ms=10_000)
    request, created = tracker.create(
        source="streamer",
        target="minecraft",
        intent="拍一张截图发群",
        matched_tools=("maigo_post_to_group",),
        requires_photo=True,
    )
    assert created is True and request.status == "accepted"
    assert (
        tracker.on_tool_result(
            target="minecraft",
            tool_name="maigo_post_to_group",
            success=True,
            arguments={"photo_id": "p1"},
            result={"ok": True},
        )
        == []
    )
    assert tracker.get(request.request_id).status == "accepted"
    assert (
        tracker.on_tool_result(
            target="other",
            tool_name="maigo_post_to_group",
            success=True,
            arguments={"request_id": request.request_id, "photo_id": "p1"},
            result={"ok": True},
        )
        == []
    )
    tracker.on_tool_result(
        target="minecraft",
        tool_name="maigo_post_to_group",
        success=True,
        arguments={"request_id": request.request_id},
        result={"accepted": True, "task_id": "t1"},
    )
    assert tracker.get(request.request_id).status == "running"
    tracker.on_tool_result(
        target="minecraft",
        tool_name="maigo_post_to_group",
        success=True,
        arguments={"request_id": request.request_id, "photo_id": "p1"},
        result={"ok": True},
    )
    assert tracker.get(request.request_id).status == "succeeded"
    assert tracker.find_duplicate(source="streamer", target="minecraft", intent="拍一张截图发群") is None
    second, created_again = tracker.create(source="streamer", target="minecraft", intent="拍一张截图发群")
    assert created_again is True and second.request_id != request.request_id
    assert tracker.find_duplicate(source="streamer", target="minecraft", intent="拍一张截图发群") is second
    now[0] += 10_000
    assert tracker.get(second.request_id).status == "expired"
    assert tracker.find_duplicate(source="streamer", target="minecraft", intent="拍一张截图发群") is None
    tracker.clear()
    assert tracker.get(request.request_id) is None


async def test_cross_agent_requests_clear_on_live_end(fake_clock: Any) -> None:
    """换场时清空进行中的跨 Agent 请求，旧场请求号在新场查不到，迟到回执也不会串单。"""
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    manager = AgentManager(tool_registry=registry)
    streamer = _StreamerStub()
    game = _GameStub()
    manager.register(streamer)
    manager.register(game)
    await manager.start_all()
    tools = _CapabilityTools()
    registry.register_provider(tools)
    coordinator = LeadCoordinator(manager, event_bus=bus, clock=fake_clock.now_ms)
    provider = build_agent_control_provider(
        manager, event_bus=bus, clock=fake_clock.now_ms, lead_coordinator=coordinator
    )
    registry.register_provider(provider)
    assert await coordinator.request_game_lead(LeadHandoverContext(segment_title="测试")) == "minecraft"
    await bus.wait_until_drained()
    first = await registry.invoke(
        ToolInvocation(
            tool_name="framework_suggest",
            arguments={"content": "拍一张截图发群"},
            source="planner-react",
            invoking_agent="streamer",
        )
    )
    assert first.success and first.structured_content is not None
    request_id = first.structured_content["request_id"]
    await bus.emit(CoreEvents.LIVE_ENDED, LiveEndedPayload(live_session_id=1), source="test")
    await bus.wait_until_drained()
    status = await registry.invoke(
        ToolInvocation(
            tool_name="framework_task_status",
            arguments={"task_id": request_id},
            source="planner-react",
            invoking_agent="streamer",
        )
    )
    assert not status.success
