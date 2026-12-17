"""动态主从端到端测试的替身与双 Agent 装配（自 test_dynamic_lead_e2e.py 迁入）。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional

from src.agents.minecraft.agent import MinecraftAgent
from src.agents.streamer.streamer_agent import StreamerAgent
from src.modules.agents import (
    AgentManager,
    LeadCoordinator,
    build_agent_control_provider,
)
from src.modules.events import EventBus, register_core_events
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.agents import AgentLeadChangedPayload
from src.modules.events.payloads.speech import StreamerSpeechPayload
from src.modules.llm.payload import Response
from src.modules.storage.models.rundown import Rundown, RundownSegment
from src.modules.tools.registry import ToolRegistry
from src.modules.tools.tasks import TaskRecords
from tests.agents.minecraft_v1_fakes import (
    FakeMaicraft,
    LlmScript,
    ScriptLlm,
    assemble_minecraft_agent,
    offline_config,
)
from tests.agents.streamer.helpers import make_streamer_agent
from tests.modules.llm.fakes import FakeLLMManager


def play_then_talk_rundown() -> Rundown:
    """首段为游玩（play）、次段为收尾闲聊（talk）的端到端流程单。"""
    return Rundown(
        rundown_id="e2e_play_then_talk",
        title="双 Agent 动态主从端到端测试单",
        segments=[
            RundownSegment(
                id="seg_play",
                title="主线林地建家",
                task_description="在营地周边砍树采矿并推进小屋建造",
                expected_ms=1_800_000,
                mode="play",
            ),
            RundownSegment(
                id="seg_talk",
                title="收尾闲聊复盘",
                task_description="放下游戏，和观众聊聊今天的收获并收尾",
                expected_ms=600_000,
                mode="talk",
            ),
        ],
    )


def play_then_play_rundown() -> Rundown:
    """首段与次段同为游玩（play）的端到端流程单：下一段不是收尾段，超时提醒照常送达游戏侧。"""
    return Rundown(
        rundown_id="e2e_play_then_play",
        title="双 Agent 动态主从端到端测试单",
        segments=[
            RundownSegment(
                id="seg_play",
                title="主线林地建家",
                task_description="在营地周边砍树采矿并推进小屋建造",
                expected_ms=1_800_000,
                mode="play",
            ),
            RundownSegment(
                id="seg_dig",
                title="洞窟探察",
                task_description="探察营地附近的洞窟并带回资源",
                expected_ms=1_200_000,
                mode="play",
            ),
        ],
    )


class FakeRundownRepo:
    """只读流程单仓储替身。"""

    def __init__(self, rundown: Rundown) -> None:
        self._rundown = rundown

    async def get_rundown(self, rundown_id: str) -> Optional[Rundown]:
        return self._rundown if rundown_id == self._rundown.rundown_id else None


class ProfileRoutedFakeLLM(FakeLLMManager):
    """基于统一 FakeLLMManager 的按 profile 分流剧本替身（区分 planner 与 replier 调用）。"""

    def __init__(
        self,
        *,
        planner_handler: Optional[Callable[[List[Dict[str, Any]], List[Dict[str, Any]]], Response]] = None,
        replier_handler: Optional[Callable[[List[Dict[str, Any]], str], Response]] = None,
    ) -> None:
        super().__init__()
        self._planner_handler = planner_handler
        self._replier_handler = replier_handler
        self.planner_calls: List[Dict[str, Any]] = []
        self.replier_calls: List[Dict[str, Any]] = []

    async def generate(self, input: Any, **kwargs: Any) -> Response:
        profile = str(kwargs.get("profile") or "")
        messages = list(input) if isinstance(input, list) else []
        tools = list(kwargs.get("tools") or [])
        system = str(kwargs.get("system") or "")
        record = {"profile": profile, "messages": messages, "tools": tools, "system": system}
        self.calls.append({"method": "generate", "input": input, **kwargs})
        if profile == "planner":
            self.planner_calls.append(record)
            if self._planner_handler is not None:
                return self._planner_handler(messages, tools)
            return Response(success=True, content="", request_id=f"plan_{len(self.planner_calls)}")
        if profile == "replier":
            self.replier_calls.append(record)
            if self._replier_handler is not None:
                return self._replier_handler(messages, system)
            return Response(success=True, content="好的收到啦！", request_id=f"rep_{len(self.replier_calls)}")
        return Response(success=True, content="", request_id=f"other_{len(self.calls)}")


@dataclass
class DualAgentRig:
    """真实双 Agent 端到端联调句柄。"""

    bus: EventBus
    registry: ToolRegistry
    records: TaskRecords
    manager: AgentManager
    coordinator: LeadCoordinator
    server: FakeMaicraft
    streamer: StreamerAgent
    minecraft: MinecraftAgent
    streamer_llm: ProfileRoutedFakeLLM
    minecraft_llm: ScriptLlm
    lead_events: List[AgentLeadChangedPayload]
    speech_events: List[StreamerSpeechPayload]

    async def stop(self) -> None:
        await self.streamer.stop()
        await self.minecraft.stop()
        await self.bus.cleanup()


async def start_dual_agent_rig(
    *,
    prompts: Any,
    fake_clock: Any,
    mc_script: LlmScript,
    planner_handler: Optional[Callable[[List[Dict[str, Any]], List[Dict[str, Any]]], Response]] = None,
    replier_handler: Optional[Callable[[List[Dict[str, Any]], str], Response]] = None,
    streamer_sections: Optional[Dict[str, Any]] = None,
    rundown: Optional[Rundown] = None,
    start_streamer_first: bool = True,
    on_before_start: Optional[Callable[[LeadCoordinator], None]] = None,
    chat_batch_window_ms: int = 0,
    chat_flush_wait: Optional[Callable[[int], Any]] = None,
    embedding_setup: Optional[Any] = None,
    streamer_extra_kwargs: Optional[Dict[str, Any]] = None,
    work_docs_repo: Optional[Any] = None,
    social_fact_repo: Optional[Any] = None,
) -> DualAgentRig:
    """按生产装配拓扑启动真实 StreamerAgent + 真实 MinecraftAgent 同台环境。"""
    register_core_events()
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    records = TaskRecords(event_bus=bus, clock=fake_clock.now_ms)
    manager = AgentManager(tool_registry=registry)
    coordinator = LeadCoordinator(manager, event_bus=bus, clock=fake_clock.now_ms)
    manager.set_lead_coordinator(coordinator)

    lead_events: List[AgentLeadChangedPayload] = []
    speech_events: List[StreamerSpeechPayload] = []

    async def _on_lead_changed(_name: str, payload: AgentLeadChangedPayload, _src: str) -> None:
        lead_events.append(payload)

    async def _on_speech(_name: str, payload: StreamerSpeechPayload, _src: str) -> None:
        speech_events.append(payload)

    bus.on(CoreEvents.AGENT_LEAD_CHANGED, _on_lead_changed, model_class=AgentLeadChangedPayload)
    bus.on(CoreEvents.STREAMER_SPEECH, _on_speech, model_class=StreamerSpeechPayload)

    # 注册真实框架工具提供者（含 framework_delegate / framework_suggest / framework_commentary 等）
    control_provider = build_agent_control_provider(
        manager,
        records,
        event_bus=bus,
        clock=fake_clock.now_ms,
        lead_coordinator=coordinator,
    )
    registry.register_provider(control_provider)

    # 装配假 MCP 传输（FakeMaicraft）并注册进真实 ToolRegistry
    server = FakeMaicraft()
    server.enter_world("save_e2e_1", "联机冒险二周目")
    registry.register_provider(server)

    # 装配真实 StreamerAgent（真实 Planner + 真实 Replier + 真实 DecisionRoundExecutor + 真实 SpeechDispatcher）
    effective_rundown = rundown or play_then_talk_rundown()
    streamer_llm = ProfileRoutedFakeLLM(
        planner_handler=planner_handler,
        replier_handler=replier_handler,
    )
    merged_sections: Dict[str, Any] = {
        "rundown_id": effective_rundown.rundown_id,
        "lead_mode": "dynamic",
        "speech_max_chars": 30,
        "game_lead_commentary_min_interval_ms": 0,
        "proactive": {"enabled": False},
        "background": {"enabled": False},
        "mouth": {"enabled": False},
        "word_filter": {"enabled": False},
        "batch": {"batch_window_ms": 100, "tick_interval_ms": 50},
    }
    for key, value in (streamer_sections or {}).items():
        if isinstance(value, dict) and isinstance(merged_sections.get(key), dict):
            merged_sections[key] = {**merged_sections[key], **value}
        else:
            merged_sections[key] = value

    streamer = make_streamer_agent(
        merged_sections,
        llm=streamer_llm,
        prompt=prompts,
        event_bus=bus,
        tool_registry=registry,
        rundown_repo=FakeRundownRepo(effective_rundown),
        task_records=records,
        lead_coordinator=coordinator,
        clock=fake_clock.now_ms,
        **(streamer_extra_kwargs or {}),
    )

    # 装配真实 MinecraftAgent（live=None 沿用生产语义：启动落收工态，待 live.started 置位）
    mc_llm = ScriptLlm(mc_script)
    minecraft = assemble_minecraft_agent(
        config=offline_config(events_wait_ms=1000),
        llm=mc_llm,
        bus=bus,
        registry=registry,
        tracker=records,
        live=None,
        mcp_client=SimpleNamespace(connected=True),
        mcp_provider=server,
        work_docs_repo=work_docs_repo,
        social_fact_repo=social_fact_repo,
        embedding_setup=embedding_setup,
        lead_coordinator=coordinator,
        lead_idle_wakeup_s=0.0,
        chat_batch_window_ms=chat_batch_window_ms,
        chat_flush_wait=chat_flush_wait,
        clock=lambda: fake_clock.now_ms() / 1000.0,
    )

    # 注册到真实 AgentManager（自动刷新 AgentControlProvider 工具表，纳入 framework_commentary / framework_suggest）
    manager.register(streamer)
    manager.register(minecraft)

    if on_before_start is not None:
        on_before_start(coordinator)

    if start_streamer_first:
        await streamer.start()
        await minecraft.start()
    else:
        await minecraft.start()
        await streamer.start()

    return DualAgentRig(
        bus=bus,
        registry=registry,
        records=records,
        manager=manager,
        coordinator=coordinator,
        server=server,
        streamer=streamer,
        minecraft=minecraft,
        streamer_llm=streamer_llm,
        minecraft_llm=mc_llm,
        lead_events=lead_events,
        speech_events=speech_events,
    )


async def settle_loop(bus: EventBus, turns: int = 8) -> None:
    """排空事件总线并让出若干事件循环拍，供负向断言使用。"""
    await bus.wait_until_drained()
    for _ in range(turns):
        await asyncio.sleep(0)
