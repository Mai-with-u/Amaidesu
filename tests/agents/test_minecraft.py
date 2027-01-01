"""MinecraftAgent 测试：工具契约 / ReAct 循环 / 事件 / 装配 / 思考流"""

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agents.minecraft.agent import DELIVERY_REMINDER, UNDELIVERED_REPORT_MESSAGE, MinecraftAgent
from src.agents.minecraft.config import MinecraftConfig
from src.agents.minecraft.state import MinecraftAgentState
from src.agents.minecraft.tools import MAX_NOTEBOOK_CHARS, MinecraftToolProvider
from src.modules.agents.deps import AgentDeps
from src.modules.agents.factory import instantiate_agent
from src.modules.events.event_bus import EventBus
from src.modules.events.payloads.agents import AgentRepliedPayload
from src.modules.events.payloads.game import GamePayload
from src.modules.events.payloads.game_chat import GameChatPayload, GameSelfChattedPayload
from src.modules.maigo_sync.photo_buffer import SharedPhotoBuffer
from src.modules.events.payloads.tool_result import ToolResultPayload
from src.modules.llm.payload import Reasoning, Response, ToolCall
from src.modules.mcp.config import McpServerConfig
from src.modules.skills import SkillLibrary
from src.modules.tools.models import ResultBlock, ToolExecutionResult, ToolInvocation, ToolSpec
from src.modules.tools.provider import BaseToolProvider
from src.modules.tools.operations import ToolOperations
from src.modules.tools.registry import ToolRegistry
from src.modules.tools.tasks import TaskRecords, TaskTracker
from src.modules.vision.image_store import VisionImageStore, set_image_store

from .minecraft_v1_fakes import (
    FakeMaicraft,
    ManualClock,
    assemble_minecraft_agent,
    fake_bus,
    make_minecraft_agent,
    offline_config,
)
from .minecraft_v1_fakes import _resp as v1_resp


def _ops(registry: ToolRegistry) -> ToolOperations:
    return ToolOperations(registry)


def _invocation(name: str, arguments: dict) -> ToolInvocation:
    return ToolInvocation(tool_name=name, arguments=arguments, source="test")


def _tool_call(name: str, arguments: dict, call_id: str = "call_1") -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=arguments)


def _resp(content: str = "", tool_calls: list | None = None) -> Response:
    return Response(success=True, content=content, tool_calls=tool_calls or [])


def _llm(generate: Any) -> MagicMock:
    llm = MagicMock()
    llm.generate = generate
    return llm


def _game_events(bus: MagicMock, event_type: str) -> List[GamePayload]:
    """按发射顺序筛出指定类型的 GamePayload。"""
    return [
        c.args[1]
        for c in bus.emit.await_args_list
        if isinstance(c.args[1], GamePayload) and c.args[1].event_type == event_type
    ]


def _has_tool_message(messages: list[dict]) -> bool:
    return any(m.get("role") == "tool" for m in messages)


def _registry_with_own_tools(state: MinecraftAgentState | None = None, **kwargs: Any) -> ToolRegistry:
    reg = ToolRegistry()
    reg.register_provider(MinecraftToolProvider(state=state or MinecraftAgentState(), **kwargs))
    return reg


async def _wait_until(condition, timeout: float = 10.0, interval: float = 0.02) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if condition():
            return
        await asyncio.sleep(interval)
    raise TimeoutError("条件在时限内未成立")


@pytest.fixture
async def start_agent():
    """启动处于直播中的 Agent，测试结束统一 stop。"""
    started: list[MinecraftAgent] = []

    async def _start(llm: Any, *, bus: Any = None, registry: ToolRegistry | None = None, **kwargs: Any):
        agent, _llm, _agent_bus = await make_minecraft_agent(
            llm=llm, bus=bus or fake_bus(), registry=registry, **kwargs
        )
        started.append(agent)
        return agent

    yield _start
    for agent in started:
        await agent.stop()


# 工具契约（注册名 = minecraft_*）


async def test_todo_and_notebook_are_full_document_read_write() -> None:
    reg = _registry_with_own_tools()

    r = await reg.invoke(_invocation("minecraft_todo", {"action": "read"}))
    assert r.success and r.structured_content["todos"] == []
    await reg.invoke(_invocation("minecraft_todo", {"action": "write", "todos": [{"content": "a"}]}))
    two = [{"content": "b"}, {"content": "c", "status": "done"}]
    await reg.invoke(_invocation("minecraft_todo", {"action": "write", "todos": two}))
    r = await reg.invoke(_invocation("minecraft_todo", {"action": "read"}))
    assert [t["content"] for t in r.structured_content["todos"]] == ["b", "c"]

    r = await reg.invoke(_invocation("minecraft_notebook", {"action": "read"}))
    assert r.success and r.structured_content["content"] == ""
    await reg.invoke(_invocation("minecraft_notebook", {"action": "write", "content": "东侧 Y=12 有钻石"}))
    r = await reg.invoke(_invocation("minecraft_notebook", {"action": "read"}))
    assert r.structured_content["content"] == "东侧 Y=12 有钻石"


async def test_todo_write_attaches_prev_todos_snapshot_only_to_event_extras() -> None:
    """todo write 的改前待办快照只进事件旁路（工具卡 diff 用）；模型回执与 read 不带它。"""
    reg = _registry_with_own_tools()

    r = await reg.invoke(_invocation("minecraft_todo", {"action": "write", "todos": [{"content": "挖矿"}]}))
    assert r.event_extras == {"prev_todos": []}  # 此前无待办，改前为空列表
    assert r.structured_content == {"success": True, "todos": [{"content": "挖矿", "status": "pending"}]}

    r = await reg.invoke(
        _invocation("minecraft_todo", {"action": "write", "todos": [{"content": "合成", "status": "in_progress"}]})
    )
    assert r.event_extras == {"prev_todos": [{"content": "挖矿", "status": "pending"}]}

    r = await reg.invoke(_invocation("minecraft_todo", {"action": "read"}))
    assert r.event_extras == {}  # read 不挂快照

    r = await reg.invoke(_invocation("minecraft_todo", {"action": "write"}))
    assert r.event_extras == {}  # 参数非法走业务拒绝，不挂快照


async def test_notebook_write_attaches_prev_content_snapshot_only_to_event_extras() -> None:
    """notebook write 的改前全文快照只进事件旁路（工具卡 diff 用）；模型回执与 read 不带它。"""
    reg = _registry_with_own_tools()

    r = await reg.invoke(_invocation("minecraft_notebook", {"action": "write", "content": "东侧有钻石"}))
    assert r.event_extras == {"prev_content": ""}  # 此前从未写过，改前为空串
    assert r.structured_content == {"success": True, "content": "东侧有钻石"}

    r = await reg.invoke(_invocation("minecraft_notebook", {"action": "write", "content": "西侧有金"}))
    assert r.event_extras == {"prev_content": "东侧有钻石"}

    r = await reg.invoke(_invocation("minecraft_notebook", {"action": "read"}))
    assert r.event_extras == {}  # read 不挂快照
    assert r.structured_content == {"tool": "notebook", "content": "西侧有金"}

    r = await reg.invoke(
        _invocation("minecraft_notebook", {"action": "write", "content": "超" * (MAX_NOTEBOOK_CHARS + 1)})
    )
    assert r.event_extras == {}  # 超限拒写未改文档，不挂快照


async def test_work_log_returns_todo_notebook_and_recent_reports_ring() -> None:
    state = MinecraftAgentState()
    reg = _registry_with_own_tools(state)
    state.add_report("delivery", "挖到钻石了！", "y=-12")
    state.set_notebook("矿脉在 Y=12")

    d = (await reg.invoke(_invocation("minecraft_get_work_log", {}))).structured_content
    assert d["recent_reports"] == [{"kind": "delivery", "content": "挖到钻石了！", "scene": "y=-12"}]
    # 笔记正文后面接着一段现查的快照（此处没接游戏，写明当前不可用）
    assert d["notebook"].startswith("矿脉在 Y=12") and "当前不可用" in d["notebook"]
    assert "todo" in d

    for i in range(15):
        state.add_report("delivery", f"上报 {i}")
    assert len(state.reports) == 10 and state.reports[-1]["content"] == "上报 14"


async def test_report_tool_validates_and_forwards_to_callback() -> None:
    received: list[tuple[str, str, str]] = []

    async def cb(kind: str, content: str, scene: str) -> None:
        received.append((kind, content, scene))

    reg = _registry_with_own_tools(report_callback=cb)
    r = await reg.invoke(_invocation("minecraft_report", {"kind": "delivery", "content": "全部挖完"}))
    assert r.structured_content["reported"] is True
    assert received == [("delivery", "全部挖完", "")]

    # kind 非法 / content 空白 → 内容级失败观察（LLM 读 error 自纠）
    r = await reg.invoke(_invocation("minecraft_report", {"kind": "chat", "content": "x"}))
    assert r.structured_content["success"] is False and "kind" in r.structured_content["error"]
    r = await reg.invoke(_invocation("minecraft_report", {"kind": "delivery", "content": "  "}))
    assert r.structured_content["success"] is False

    # 无 callback（脱离 Agent）：降级成功
    bare = _registry_with_own_tools()
    r = await bare.invoke(_invocation("minecraft_report", {"kind": "escalation", "content": "需要授权"}))
    assert r.success


async def test_report_gate_rejection_reason_reaches_llm() -> None:
    async def gate(kind: str, content: str, scene: str) -> str | None:
        return "仍有 1 个后台任务未决"

    reg = _registry_with_own_tools(report_callback=gate)
    r = await reg.invoke(_invocation("minecraft_report", {"kind": "delivery", "content": "提前交付"}))
    assert r.structured_content["success"] is False
    assert "仍有 1 个后台任务未决" in r.structured_content["error"]


# 事件 / ReAct 循环


async def test_emit_report_payload_and_snapshot() -> None:
    bus = fake_bus()
    agent = assemble_minecraft_agent(config=offline_config(), bus=bus)
    await agent._emit_report("delivery", "挖到钻石了，交付！", scene="y=-12")

    payload = bus.emit.await_args[0][1]
    assert (payload.game, payload.event_type, payload.report_kind) == ("minecraft", "report", "delivery")
    assert (payload.message, payload.scene) == ("挖到钻石了，交付！", "y=-12")
    assert agent.get_state_snapshot()["recent_reports"][0]["kind"] == "delivery"


async def test_natural_termination_without_a_delegation_ends_quietly(start_agent) -> None:
    """不经委派的指令自然终止且未 report：没有可结算的委派，不代发"停了没交付"，模型最后那句也不当交付结果
    发给主播；todo 转 done 不发 milestone。"""

    async def fake(messages, **kwargs):
        if not _has_tool_message(messages):
            done = {"action": "write", "todos": [{"content": "挖钻石", "status": "done"}]}
            return _resp(tool_calls=[_tool_call("minecraft_todo", done)])
        stopped.append(True)
        return _resp("钻石挖完了，共 5 颗。")

    stopped: List[bool] = []
    bus = fake_bus()
    agent = await start_agent(_llm(fake), bus=bus, registry=ToolRegistry())
    agent.receive_prompt(content="挖 3 个钻石", source="test")
    await _wait_until(lambda: bool(stopped) and not agent.batch_active)

    assert agent.observation()["task_finished"]
    assert _game_events(bus, "report") == []
    assert _game_events(bus, "milestone") == []


async def test_natural_termination_settles_delegation_as_undelivered_not_succeeded() -> None:
    """委派的活没交付就停了：先提醒一次交付或报卡住，再停才记"停了没交付"、不记成功；
    模型停下前那句只进状态摘要，不转给主播。"""

    records_bus = SimpleNamespace(emit=AsyncMock())
    records = TaskRecords(event_bus=records_bus)
    records.register(
        task_id="d-1",
        provider="framework",
        tool="framework_delegate",
        initiator="streamer",
        executor="minecraft",
        source="agent",
        snapshot={"instruction": "把门装上"},
    )
    agent, llm, bus = await make_minecraft_agent(
        FakeMaicraft(), lambda _messages: v1_resp("门装好了吧应该"), tracker=TaskTracker(ToolRegistry(), records)
    )
    assert agent.receive_delegation(instruction="把门装上", task_id="d-1") is None
    await _wait_until(lambda: "d-1" not in records)
    # 记录变化事件是后台发的：等到了结那条发出来再看
    await _wait_until(
        lambda: records_bus.emit.await_count >= 1 and records_bus.emit.await_args.args[1].status == "undelivered"
    )

    assert len(llm.seen) == 2 and _reminded(llm.seen[1]) and not _reminded(llm.seen[0]), "停下先提醒一次再记"

    ended = records_bus.emit.await_args_list[-1].args[1]
    assert (ended.task_id, ended.status) == ("d-1", "undelivered")
    assert ended.summary == "停了但没交付结果；停下前最后一句：门装好了吧应该"
    [report] = _game_events(bus, "report")
    assert (report.report_kind, report.delegation_ids) == ("undelivered", ["d-1"]), "上报点名是哪件委派"
    assert report.message == UNDELIVERED_REPORT_MESSAGE and "门装好了" not in report.message
    await agent.stop()


def _reminded(messages: List[Dict[str, Any]]) -> bool:
    """这段历史里有没有"还没交付"的提醒（开着折叠时消息会带编号，按内容包含判断）。"""
    return any(DELIVERY_REMINDER in str(message.get("content") or "") for message in messages)


async def test_delivery_reminder_lets_the_task_deliver_itself() -> None:
    """委派的活做完却只说了句话就停：提醒一次后模型自己交付，记录记成功，不代发"停了没交付"。"""
    records_bus = SimpleNamespace(emit=AsyncMock())
    records = TaskRecords(event_bus=records_bus)
    records.register(
        task_id="d-1",
        provider="framework",
        tool="framework_delegate",
        initiator="streamer",
        executor="minecraft",
        source="agent",
        snapshot={"instruction": "把门装上"},
    )

    def script(messages: List[Dict[str, Any]]) -> Response:
        # 装完门只说了句话 -> 被提醒交付 -> 交付
        if _reminded(messages):
            return v1_resp(calls=[_tool_call("minecraft_report", {"kind": "delivery", "content": "门装好了"})])
        return v1_resp("门装好了")

    agent, llm, bus = await make_minecraft_agent(FakeMaicraft(), script, tracker=TaskTracker(ToolRegistry(), records))
    assert agent.receive_delegation(instruction="把门装上", task_id="d-1") is None
    # 记录变化事件是后台发的：等到了结那条发出来再看
    await _wait_until(
        lambda: "d-1" not in records
        and records_bus.emit.await_count >= 1
        and records_bus.emit.await_args.args[1].status == "succeeded"
    )

    assert [report.report_kind for report in _game_events(bus, "report")] == ["delivery"]
    assert len(llm.seen) == 2
    await agent.stop()


async def test_intermediate_reply_is_noted_on_the_running_delegation() -> None:
    """委派在跑时中间步骤说的话记成这件委派的旁注：主播每回合决策前从任务记录读，不订阅回复事件。"""
    records = TaskRecords(event_bus=SimpleNamespace(emit=AsyncMock()))
    records.register(
        task_id="d-1",
        provider="framework",
        tool="framework_delegate",
        initiator="streamer",
        executor="minecraft",
        source="agent",
        snapshot={"instruction": "把门装上"},
    )
    seen: list[dict] = []

    def script(messages: list[dict]) -> Response:
        record = records.get("d-1")
        seen.append(dict(record.snapshot) if record is not None else {})
        if len(seen) == 1:
            return v1_resp("门框左边差一格木板，先补上", [_tool_call("minecraft_todo", {"action": "read"})])
        return v1_resp("门装好了吧应该")

    agent, _llm_fake, _bus = await make_minecraft_agent(
        FakeMaicraft(), script, tracker=TaskTracker(ToolRegistry(), records)
    )
    assert agent.receive_delegation(instruction="把门装上", task_id="d-1") is None
    await _wait_until(lambda: "d-1" not in records)

    assert "latest_reply" not in seen[0]
    assert seen[1]["latest_reply"] == "门框左边差一格木板，先补上" and seen[1]["latest_reply_at_ms"] > 0
    await agent.stop()


async def test_echoed_reasoning_rides_along_in_task_history(start_agent) -> None:
    """模型开着回传开关时，上一步的思考随 assistant 消息进任务历史，下一步请求带着它。"""
    echo = Reasoning(text="先记待办再去挖", model="m")
    sent: list[list[dict]] = []

    async def fake(messages, **kwargs):
        sent.append([dict(m) for m in messages])
        if not _has_tool_message(messages):
            todo = {"action": "write", "todos": [{"content": "挖钻石"}]}
            return Response(success=True, tool_calls=[_tool_call("minecraft_todo", todo)], reasoning_echo=echo)
        return _resp("钻石挖完了")

    agent = await start_agent(_llm(fake), registry=ToolRegistry())
    agent.receive_prompt(content="挖钻石", source="test")
    await _wait_until(lambda: len(sent) >= 2)

    assert [m["reasoning"] for m in sent[0] if "reasoning" in m] == []
    assert [m["reasoning"] for m in sent[1] if "reasoning" in m] == [echo.model_dump()]


async def test_accepted_delivery_ends_the_round_at_the_report(start_agent) -> None:
    """保存交付前的进度。交付之后不能再改笔记，但每次调用都要有对应回执。"""
    response = _resp(
        tool_calls=[
            _tool_call("minecraft_notebook", {"action": "write", "content": "交付前的进度"}, "before"),
            _tool_call("minecraft_report", {"kind": "delivery", "content": "任务完成汇报"}, "report"),
            _tool_call("minecraft_notebook", {"action": "write", "content": "交付后的改写"}, "after"),
        ]
    )
    bus = fake_bus()
    llm = _llm(AsyncMock(return_value=response))
    agent = await start_agent(llm, bus=bus, registry=ToolRegistry())
    agent.receive_prompt(content="干活", source="test")
    await _wait_until(lambda: llm.generate.await_count == 1 and not agent.batch_active)
    assert [r.report_kind for r in _game_events(bus, "report")] == ["delivery"]
    assert agent.get_state_snapshot()["notebook"] == "交付前的进度"
    receipts = [msg for msg in agent._messages if msg.get("role") == "tool"]
    assert [msg["tool_call_id"] for msg in receipts] == ["before", "report", "after"]
    assert "未执行" in receipts[-1]["content"]


async def test_report_escalation_stops_and_waits_for_next_prompt(start_agent) -> None:
    escalate = _tool_call("minecraft_report", {"kind": "escalation", "content": "需要授权"})
    llm = _llm(AsyncMock(return_value=_resp(tool_calls=[escalate])))
    bus = fake_bus()
    agent = await start_agent(llm, bus=bus, registry=ToolRegistry())
    agent.receive_prompt(content="遇到困难的任务", source="test")
    await _wait_until(lambda: llm.generate.await_count == 1 and not agent.batch_active)
    await asyncio.sleep(0.02)
    assert llm.generate.await_count == 1
    assert [r.report_kind for r in _game_events(bus, "report")] == ["escalation"]
    # 升级上报后任务挂起等主播：备忘录快照带上"等定夺"原文（控制台告警块的数据源）
    assert agent.memo_snapshot()["pending_escalation"] == {"content": "需要授权"}

    resume = AsyncMock(return_value=_resp("收到授权，继续"))
    llm.generate = resume
    agent.receive_prompt(content="授权通过了，继续", source="test")
    await _wait_until(lambda: resume.await_count == 1)
    await _wait_until(lambda: agent.memo_snapshot()["pending_escalation"] is None)


async def test_continues_past_fifty_steps_until_delivery(start_agent) -> None:
    """连续记录施工进展超过五十轮后仍能交付，无需玩家追加继续指令。"""
    steps = [
        _resp(tool_calls=[_tool_call("minecraft_notebook", {"action": "write", "content": f"施工进展 {step}"})])
        for step in range(1, 61)
    ]
    # 最后一轮正式交付：做完只认交付，光说一句"完成"不算
    delivery = _tool_call("minecraft_report", {"kind": "delivery", "content": "施工验收完成"})
    llm = _llm(AsyncMock(side_effect=steps + [_resp(tool_calls=[delivery])]))
    bus = fake_bus()
    agent = await start_agent(llm, bus=bus, registry=ToolRegistry())
    agent.receive_prompt(content="完成施工并验收", source="test")
    await _wait_until(lambda: llm.generate.await_count == 61 and agent._task_run_state.finished)

    assert _game_events(bus, "attention_required") == []
    assert agent._task_steps == 61 and not agent._task_run_state.suspended
    assert agent.get_state_snapshot()["notebook"] == "施工进展 60"
    assert [r.report_kind for r in _game_events(bus, "report")] == ["delivery"]


async def test_tool_round_trip_keeps_openai_format_and_ids(start_agent) -> None:
    captured: list[list[dict]] = []

    async def fake(messages: list[dict], **kwargs: Any) -> Response:
        captured.append(messages.copy())
        if len(captured) > 1:
            return _resp("探索坐标已记录")
        write = _tool_call("minecraft_notebook", {"action": "write", "content": "坐标 (10,20)"}, "call_x")
        return _resp(tool_calls=[write])

    agent = await start_agent(_llm(fake), registry=ToolRegistry())
    agent.receive_prompt(content="探索东侧", source="test")
    await _wait_until(lambda: len(captured) >= 2)

    assistant = [m for m in captured[1] if m.get("role") == "assistant"]
    tools = [m for m in captured[1] if m.get("role") == "tool"]
    assert assistant[0]["tool_calls"][0]["id"] == "call_x"
    assert tools[0]["tool_call_id"] == "call_x" and "坐标 (10,20)" in tools[0]["content"]
    assert agent.get_state_snapshot()["notebook"] == "坐标 (10,20)"


def _single_tool_provider(
    tool: str, result: ToolExecutionResult, visible_to: list[str] | None = None
) -> BaseToolProvider:
    class _Provider(BaseToolProvider):
        category = "game"
        name = "maicraft"

        def list_tools(self):
            schema = {"type": "object"}
            return [
                ToolSpec(
                    name=tool,
                    description=tool,
                    parameters_schema=schema,
                    kind="sync",
                    provider="maicraft",
                    visible_to=visible_to,
                )
            ]

        async def invoke(self, invocation: ToolInvocation):
            return replace(result, tool_name=invocation.tool_name)

    return _Provider()


async def test_mcp_tool_is_listed_and_invoked_via_registry(start_agent) -> None:
    registry = ToolRegistry()
    ok = ToolExecutionResult(tool_name="", success=True, structured_content={"ok": True, "view": "situation"})
    # MCP 透传工具默认只对主播可见（fail-closed），minecraft 可见需 spec 显式声明
    registry.register_provider(_single_tool_provider("perceive", ok, visible_to=["minecraft"]))
    calls = 0

    async def fake(messages, **kwargs):
        nonlocal calls
        calls += 1
        if not _has_tool_message(messages):
            names = {t["name"] for t in kwargs.get("tools") or []}
            assert {"maicraft_perceive", "minecraft_todo"} <= names
            return _resp(tool_calls=[_tool_call("maicraft_perceive", {"view": "situation"})])
        return _resp("感知完成")

    agent = await start_agent(_llm(fake), registry=registry)
    agent.receive_prompt(content="看看周围", source="test")
    await _wait_until(lambda: calls == 2)


async def test_tool_failure_is_fed_back_as_observation(start_agent) -> None:
    registry = ToolRegistry()
    failed = ToolExecutionResult(tool_name="", success=False, error_message="world not loaded")
    registry.register_provider(_single_tool_provider("lookup", failed))
    seen_failure: list[bool] = []

    async def fake(messages, **kwargs):
        if not _has_tool_message(messages):
            return _resp(tool_calls=[_tool_call("maicraft_lookup", {})])
        tool_texts = [m.get("content", "") for m in messages if m.get("role") == "tool"]
        seen_failure.append(any("world not loaded" in text for text in tool_texts))
        return _resp("接受错误，尝试重试")

    agent = await start_agent(_llm(fake), registry=registry)
    agent.receive_prompt(content="挖矿", source="test")
    await _wait_until(lambda: len(seen_failure) >= 1)
    assert seen_failure == [True]


async def test_pause_freezes_loop_and_resume_continues(start_agent) -> None:
    call_count = 0

    async def fake(messages: list[dict], **kwargs: Any) -> Response:
        nonlocal call_count
        call_count += 1
        await asyncio.sleep(0.005)  # 让暂停命令能在下一次游戏行动前到达
        return _resp(tool_calls=[_tool_call("maicraft_perceive", {"view": "situation"})])

    # 工具执行走真实 registry（感知替身）：不再替换私有 _execute_tool
    registry = ToolRegistry()
    registry.register_provider(
        _single_tool_provider(
            "perceive", ToolExecutionResult(tool_name="", success=True, structured_content={"view": "situation"})
        )
    )
    agent = await start_agent(_llm(fake), registry=registry)
    agent.receive_prompt(content="暂停任务", source="test")

    await _wait_until(lambda: call_count >= 1)
    await agent.pause()
    frozen = call_count
    await asyncio.sleep(0.05)
    assert call_count == frozen
    await agent.resume()
    await _wait_until(lambda: call_count > frozen)


async def test_agent_reusable_after_goal_completes(start_agent) -> None:
    calls = 0

    async def fake(messages, **kwargs):
        nonlocal calls
        calls += 1
        return _resp(f"汇报 {calls}")

    agent = await start_agent(_llm(fake))
    agent.receive_prompt(content="第一个任务", source="test")
    await _wait_until(lambda: calls == 1)
    agent.receive_prompt(content="第二个任务", source="test")
    await _wait_until(lambda: calls == 2 and not agent.batch_active)
    # 不经委派的指令说完就收尾（没有可结算的委派，不代发上报）；下条指令照常开新任务
    assert agent.observation()["task_instructions"] == ["第二个任务"]
    assert agent.get_state_snapshot()["recent_reports"] == []


@pytest.mark.parametrize("error", [None, "rate limit"], ids=["no_llm", "llm_failure"])
async def test_unusable_llm_emits_single_error(start_agent, error: str | None) -> None:
    llm = None if error is None else _llm(AsyncMock(return_value=Response(success=False, error=error)))
    bus = fake_bus()
    agent = await start_agent(llm, bus=bus)
    agent.receive_prompt(content="挖钻石", source="test")
    await _wait_until(lambda: bool(_game_events(bus, "error")))

    errors = _game_events(bus, "error")
    assert len(errors) == 1 and (error or "") in errors[0].message


async def test_idle_costs_nothing(start_agent) -> None:
    llm = _llm(AsyncMock())
    await start_agent(llm)
    await asyncio.sleep(0.03)
    llm.generate.assert_not_awaited()


async def test_small_history_keeps_old_observations() -> None:
    """超过十条观察仍保留已发送消息，只有体积超预算才集中整理。"""
    agent = assemble_minecraft_agent(config=offline_config(), bus=fake_bus())
    messages: list[dict] = [{"role": "system", "content": "玩家任务"}]
    for i in range(12):
        call = {"id": f"c{i}", "type": "function", "function": {"name": "observe", "arguments": "{}"}}
        messages += [
            {"role": "assistant", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": f"c{i}", "content": f"obs-{i}"},
        ]
    before = [message.copy() for message in messages]
    agent._recent_request_tail(messages, [], [])
    assert messages == before


async def test_multi_tool_calls_execute_without_false_delivery(start_agent) -> None:
    calls = 0

    async def fake(messages, **kwargs):
        nonlocal calls
        calls += 1
        if not _has_tool_message(messages):
            todo = {"action": "write", "todos": [{"content": "任务 B", "status": "in_progress"}]}
            return _resp(
                tool_calls=[
                    _tool_call("minecraft_notebook", {"action": "write", "content": "笔记 A"}, "c1"),
                    _tool_call("minecraft_todo", todo, "c2"),
                ]
            )
        return _resp("done")

    agent = await start_agent(_llm(fake), registry=ToolRegistry())
    agent.receive_prompt(content="批量任务", source="test")
    await _wait_until(lambda: calls >= 2)

    snapshot = agent.get_state_snapshot()
    assert snapshot["notebook"] == "笔记 A"
    assert snapshot["todo"] == [{"content": "任务 B", "status": "in_progress"}]
    # 仍有施工待办：可以上报阻塞，但不能虚报交付
    assert all(report["kind"] == "escalation" for report in snapshot["recent_reports"])
    assert not agent._task_run_state.finished


async def test_prompt_during_task_reaches_next_inference(start_agent) -> None:
    seen: list[list[dict]] = []

    async def fake(messages, **kwargs):
        seen.append(messages.copy())
        return _resp()

    agent = await start_agent(_llm(fake))
    agent.receive_prompt(content="初始任务", source="test")
    await _wait_until(lambda: len(seen) >= 1 and not agent.batch_active)
    agent.receive_prompt(content="追加指令", source="test")
    await _wait_until(lambda: len(seen) >= 2)
    assert any("追加指令" in m["content"] for m in seen[1] if m["role"] == "user")


async def test_todos_prompt_review_but_do_not_override_explicit_delivery(start_agent) -> None:
    """模型停下时提醒核对，明确交付不依赖待办勾选。"""
    in_progress = {"action": "write", "todos": [{"content": "施工", "status": "in_progress"}]}
    script = [_resp(tool_calls=[_tool_call("minecraft_todo", in_progress)]), _resp("完成了"), _resp("仍然没有实际动作")]
    agent = await start_agent(_llm(AsyncMock(side_effect=script)), registry=ToolRegistry())
    agent.receive_prompt(content="建好房屋", source="test")
    await _wait_until(lambda: agent._task_run_state.suspended)

    reports = agent.get_state_snapshot()["recent_reports"]
    assert reports and all(report["kind"] == "escalation" for report in reports)
    assert not agent._task_run_state.finished
    assert await agent._handle_report("delivery", "施工已验证完成", "") is None
    assert agent._task_run_state.finished


# 装配


def test_factory_rejects_legacy_game_name() -> None:
    """分类层已移除，旧注册名 "game" 不再可实例化。"""
    agent = instantiate_agent("game", {}, deps=AgentDeps())
    assert agent is None


class _FakeMcpClient:
    constructed: List["_FakeMcpClient"] = []

    def __init__(self, name: str, config: Any) -> None:
        self.name = name
        self.config = config
        _FakeMcpClient.constructed.append(self)

    async def connect(self) -> bool:
        return True

    async def close(self) -> None:
        pass


class _ZeroToolProvider:
    """McpToolProvider 替身：setup() 返回 0（连不上或 server 无工具）。"""

    category = "mcp"

    def __init__(self, *, client: Any, server_name: str, provider: str | None = None, **_extra: Any) -> None:
        self.client = client
        self.name = provider or server_name
        self.on_connection_changed: Any = None
        self._recovering = False

    async def setup(self) -> int:
        return 0

    def start_recovery(self) -> None:
        self._recovering = True

    @property
    def recovering(self) -> bool:
        return self._recovering

    def list_tools(self):
        return []

    async def invoke(self, invocation: ToolInvocation) -> Any:
        return ToolExecutionResult(tool_name=invocation.tool_name, success=True)

    def subscribe_task_notifications(self, callback) -> Any:
        return lambda: None

    async def close(self) -> None:
        self._recovering = False
        await self.client.close()


class _RaisingProvider(_ZeroToolProvider):
    async def setup(self) -> int:
        raise ConnectionError("mock connect failure")


def _mcp_agent(
    enabled: bool,
    registry: ToolRegistry,
    *,
    client_factory: Any = None,
    provider_factory: Any = None,
) -> MinecraftAgent:
    """私有 MCP 经构造工厂注入的 Agent（不再 monkeypatch 模块属性）。"""
    return MinecraftAgent(
        MinecraftConfig(mcp=McpServerConfig(enabled=enabled)),
        llm_manager=MagicMock(),
        event_bus=fake_bus(),
        tool_registry=registry,
        mcp_client_factory=client_factory,
        mcp_provider_factory=provider_factory,
    )


async def test_disabled_mcp_skips_binding() -> None:
    _FakeMcpClient.constructed = []
    registry = ToolRegistry()
    agent = _mcp_agent(False, registry)
    await agent.start()
    assert _FakeMcpClient.constructed == []
    assert registry.list_tools(provider="maicraft") == [] and agent._mcp_client is None
    await agent.stop()


@pytest.mark.parametrize("provider_cls", [_RaisingProvider, _ZeroToolProvider], ids=["setup_raises", "zero_tools"])
async def test_mcp_setup_failure_registers_degraded_and_retries(provider_cls: type) -> None:
    """连接失败不阻断启动：provider 以 0 工具降级登记（工具页可见），后台恢复循环重试；stop 摘除。"""
    _FakeMcpClient.constructed = []
    registry = ToolRegistry()
    agent = _mcp_agent(
        True,
        registry,
        client_factory=_FakeMcpClient,
        provider_factory=lambda **kwargs: provider_cls(**kwargs),
    )

    await agent.start()
    assert agent._running is True and agent._mcp_client is not None
    assert registry.list_tools(provider="maicraft") == []
    assert {r["name"]: r for r in _ops(registry).list_providers()}["maicraft"]["tool_count"] == 0
    assert agent._mcp_provider is not None and agent._mcp_provider.recovering  # 降级恢复循环已由 provider 接管
    await agent.stop()
    assert agent._mcp_provider is None
    assert all(r["name"] != "maicraft" for r in _ops(registry).list_providers())


# 思考流 sink / 响应事实


class _RecordingSink:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def on_thinking_delta(self, *, round_id: str, phase: str, step: int, seq: int, text_delta: str) -> None:
        self.calls.append({"round_id": round_id, "phase": phase, "step": step, "seq": seq, "text_delta": text_delta})


class _CapturingToolProvider(BaseToolProvider):
    category = "minecraft"
    name = "minecraft"

    def __init__(self) -> None:
        self.invocations: List[ToolInvocation] = []

    def list_tools(self) -> List[ToolSpec]:
        schema = {"type": "object"}
        return [
            ToolSpec(name="capture", description="cap", parameters_schema=schema, kind="sync", provider="minecraft")
        ]

    async def invoke(self, invocation: ToolInvocation) -> ToolExecutionResult:
        self.invocations.append(invocation)
        return ToolExecutionResult(tool_name=invocation.tool_name, success=True, structured_content={"ok": True})


async def _run_capture_task(start_agent, fake: Any, sink: Any, bus: Any = None) -> _CapturingToolProvider:
    """先调一次 minecraft_capture 再自然终止的两步任务。"""
    cap = _CapturingToolProvider()
    registry = ToolRegistry()
    registry.register_provider(cap)
    llm = _llm(AsyncMock(side_effect=fake))
    agent = await start_agent(llm, bus=bus, registry=registry, thinking_sink=sink)
    agent.receive_prompt(content="两步", source="test")
    await _wait_until(lambda: llm.generate.await_count == 2 and agent._task_run_state.finished)
    return cap


async def test_thinking_sink_receives_reasoning_and_round_id_reaches_tools(start_agent) -> None:
    """reasoning 增量按步进 sink（phase=minecraft，seq 单调），content 增量不转发；工具调用带同一 round_id。"""
    sink = _RecordingSink()

    async def fake(messages, **kwargs):
        on_delta = kwargs["on_delta"]
        if not _has_tool_message(messages):
            on_delta("reasoning", "step1 A")
            on_delta("content", "step1 content x")
            on_delta("reasoning", "step1 B")
            return _resp(tool_calls=[_tool_call("minecraft_capture", {"v": 1}, "c1")])
        on_delta("reasoning", "step2")
        return _resp("done")

    cap = await _run_capture_task(start_agent, fake, sink)

    assert {c["text_delta"]: c["step"] for c in sink.calls} == {"step1 A": 1, "step1 B": 1, "step2": 2}
    (rid,) = {c["round_id"] for c in sink.calls}
    assert rid.startswith("mc_") and len(rid) == 3 + 12
    assert {c["phase"] for c in sink.calls} == {"minecraft"}
    seqs = [c["seq"] for c in sink.calls]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    assert cap.invocations[0].round_id == rid


async def test_without_sink_no_delta_callback_and_empty_round_id(start_agent) -> None:
    async def fake(messages, **kwargs):
        assert kwargs.get("on_delta") is None
        if not _has_tool_message(messages):
            return _resp(tool_calls=[_tool_call("minecraft_capture", {"k": "v"}, "c1")])
        return _resp("done")

    cap = await _run_capture_task(start_agent, fake, None)
    assert cap.invocations[0].round_id == ""


async def test_agent_replied_only_for_intermediate_steps(start_agent) -> None:
    """中间工具步骤的非空正文发 agent.replied；终止轮正文走 game.report，不重复发。"""

    async def fake(messages, **kwargs):
        if not _has_tool_message(messages):
            return _resp("目标解释：用切石机把石头加工成石砖", tool_calls=[_tool_call("minecraft_capture", {"v": 1})])
        return _resp("任务完成，石砖已交付")

    bus = fake_bus()
    await _run_capture_task(start_agent, fake, _RecordingSink(), bus=bus)

    replied = [c.args[1] for c in bus.emit.await_args_list if isinstance(c.args[1], AgentRepliedPayload)]
    assert len(replied) == 1
    assert (replied[0].agent, replied[0].step) == ("minecraft", 1)
    assert replied[0].content == "目标解释：用切石机把石头加工成石砖"
    assert replied[0].round_id.startswith("mc_")


# _execute_tool


async def test_own_tool_invoke_emits_tool_result_event() -> None:
    bus = EventBus(enable_stats=False)
    received: list[tuple[str, str]] = []

    async def _on_result(event_name: str, payload: ToolResultPayload, source: str) -> None:
        received.append((event_name, payload.status))

    bus.on("tool.result.#", _on_result, ToolResultPayload)
    registry = ToolRegistry(event_bus=bus)
    registry.register_provider(MinecraftToolProvider(state=MinecraftAgentState()))
    agent = assemble_minecraft_agent(config=offline_config(), llm=MagicMock(), registry=registry)
    try:
        obs = await agent._execute_tool("minecraft_todo", {"action": "read"})
        assert obs.get("tool") == "todo"
        await _wait_until(lambda: ("tool.result.minecraft_todo", "success") in received)
    finally:
        await bus.cleanup()


def _agent_with_result(result: ToolExecutionResult, *, visual: bool = False) -> MinecraftAgent:
    llm = MagicMock()
    llm.is_profile_visual = MagicMock(return_value=visual)
    llm.get_profile_context_window = MagicMock(return_value=0)
    stub_registry = SimpleNamespace(invoke=AsyncMock(return_value=result))
    return assemble_minecraft_agent(config=offline_config(), llm=llm, registry=stub_registry)


async def test_execute_tool_forwards_caller_profile_and_hides_base64() -> None:
    image = "A" * 2048  # 纯 base64 字符集、超 1KB
    agent = _agent_with_result(
        ToolExecutionResult(tool_name="vision_look_at_screen", success=True, structured_content={"image": image})
    )
    observation = await agent._execute_tool("vision_look_at_screen", {"monitor_index": 0})

    assert observation["image"] == "[图像 1 KB 已省略]"
    invocation = agent._tool_registry.invoke.call_args[0][0]
    assert (invocation.caller_profile, invocation.source) == ("minecraft", "minecraft-react")


async def test_visual_caller_queues_image_as_tail_message() -> None:
    """视觉调用方：观察只留文字，图句柄挂到下一次推理请求尾部（不改写历史，前缀缓存不受影响）。"""
    store = VisionImageStore()
    set_image_store(store)
    image = "A" * 2048
    try:
        agent = _agent_with_result(
            ToolExecutionResult(
                tool_name="vision_look_at_screen",
                success=True,
                blocks=[ResultBlock(kind="image", data=image, mime_type="image/png")],
                structured_content={"text": "", "image": image},
            ),
            visual=True,
        )
        observation = await agent._execute_tool("vision_look_at_screen", {})

        assert image not in json.dumps(observation, ensure_ascii=False)
        tail = agent._transient_images.drain()
        refs = [part["ref"] for part in tail["content"] if part["type"] == "image_ref"]
        assert tail["role"] == "user" and len(refs) == 1
        assert store.get(refs[0]) == f"data:image/png;base64,{image}"
    finally:
        store.clear()


async def test_visual_caller_without_image_keeps_payload() -> None:
    result = ToolExecutionResult(tool_name="minecraft_glance", success=True, structured_content={"ok": True})
    agent = _agent_with_result(result, visual=True)
    assert await agent._execute_tool("minecraft_glance", {}) == {"ok": True}
    assert agent._transient_images.drain() is None


# ---------------------------------------------------------------------------
# 工具清单使用说明：告诉主播这是委派型游戏；对自己不给说明
# ---------------------------------------------------------------------------


def test_tool_guide_declares_delegate_shape_for_streamer_only() -> None:
    """玩法说明只给别的读者（主播）：点名委派工具与两件只读工具；读者是自己时为空串。"""
    provider = MinecraftToolProvider(state=MinecraftAgentState())
    guide = provider.guide_for("streamer")
    assert "委派型" in guide and "framework_delegate" in guide and "framework_prompt" in guide
    assert "minecraft_glance" in guide and "minecraft_get_work_log" in guide
    assert provider.guide_for("minecraft") == ""


# ---------------------------------------------------------------------------
# minecraft_chat_send：主播直发游戏公屏（复用 chat 能力执行器，不进本 Agent 决策循环）
# ---------------------------------------------------------------------------


def test_chat_send_spec_visible_to_streamer_only() -> None:
    """注入直发执行器后规格在册、只给主播、处理器在表；没注入执行器则工具不提供。"""

    async def sender(text: str, reply_player: str) -> Dict[str, Any]:
        return {"success": True, "message": text}

    provider = MinecraftToolProvider(state=MinecraftAgentState(), chat_sender=sender)
    specs = {spec.full_name: spec for spec in provider.list_tools()}
    assert specs["minecraft_chat_send"].visible_to == ["streamer"]
    assert "minecraft_chat_send" in provider.tool_handlers()
    bare = MinecraftToolProvider(state=MinecraftAgentState())
    assert "minecraft_chat_send" not in {spec.full_name for spec in bare.list_tools()}
    assert "minecraft_chat_send" not in bare.tool_handlers()


def test_tool_guide_names_chat_send_for_streamer() -> None:
    """玩法说明点名直发游戏公屏工具：说一句话走直发、做动作仍走委派。"""
    guide = MinecraftToolProvider(state=MinecraftAgentState()).guide_for("streamer")
    assert "minecraft_chat_send" in guide and "委派" in guide


async def test_send_streamer_chat_emits_self_chatted() -> None:
    """直发成功：chat 能力交出去后发 GAME_SELF_CHATTED，落库口径与她自己说话一致。"""
    agent, _llm, bus = await make_minecraft_agent(server=FakeMaicraft(), llm=None)
    try:
        result = await agent._send_streamer_chat("  来啦 ")
        assert result == {"success": True, "message": "来啦"}
        chatted = [
            call.args[1] for call in bus.emit.await_args_list if isinstance(call.args[1], GameSelfChattedPayload)
        ]
        assert [payload.message for payload in chatted] == ["来啦"]
    finally:
        await agent.stop()


@pytest.mark.parametrize("text", ["", "   ", "/give @s diamond"])
async def test_send_streamer_chat_rejects_non_text(text: str) -> None:
    """空话与以 / 开头的游戏命令直接拒绝，不向游戏下发目标。"""
    server = FakeMaicraft()
    agent, _llm, _bus = await make_minecraft_agent(server=server, llm=None)
    try:
        result = await agent._send_streamer_chat(text)
        assert result["success"] is False and result["error"]
        assert server.calls_to("execute") == []
    finally:
        await agent.stop()


async def test_send_streamer_chat_reports_connection_failure() -> None:
    """游戏没连上：返回错误，不假装已发送、不发事件。"""
    bus = fake_bus()
    agent = assemble_minecraft_agent(bus=bus, llm=None)
    result = await agent._send_streamer_chat("来啦")
    assert result["success"] is False and "来啦" not in json.dumps(result)
    assert not [c for c in bus.emit.await_args_list if isinstance(c.args[1], GameSelfChattedPayload)]


async def test_send_streamer_chat_reports_unconfirmed_send() -> None:
    """游戏侧没有回报交出去（逐字打字没打完这类）：报错误，不发 GAME_SELF_CHATTED。"""
    server = FakeMaicraft()
    server.chat_instant = False
    agent, _llm, bus = await make_minecraft_agent(server=server, llm=None)
    try:
        # 下达聊天目标 -> 等目标建立 -> 模拟目标收场但未回报 submitted=True（如打字中途被打断）
        send_task = asyncio.create_task(agent._send_streamer_chat("来啦"))
        await _wait_until(lambda: bool(server.goals))
        run_id = max(server.goals)
        server.finish(run_id, status="cancelled", summary="打字被打断", details={"submitted": False})
        result = await asyncio.wait_for(send_task, timeout=5)
        assert result["success"] is False and "未确认" in result["error"]
        assert not [c for c in bus.emit.await_args_list if isinstance(c.args[1], GameSelfChattedPayload)]
    finally:
        await agent.stop()


async def test_send_streamer_chat_waits_for_late_finish() -> None:
    """execute 下达即回（目标还在逐字打字），结束事件随后到达：等到 finished 且已交出去才算成功。"""
    server = FakeMaicraft()
    server.chat_instant = False
    agent, _llm, bus = await make_minecraft_agent(server=server, llm=None)
    try:
        # 模拟 Mod 侧异步完成：下达后等目标登记并进入等待，再发结束事件（结果细节带已提交）
        send_task = asyncio.create_task(agent._send_streamer_chat("来啦"))
        await _wait_until(lambda: bool(server.goals))
        run_id = max(server.goals)
        await asyncio.sleep(0)
        server.finish(run_id, status="done", summary="说了这句话", details={"submitted": True, "message": "来啦"})
        result = await asyncio.wait_for(send_task, timeout=5)
        assert result == {"success": True, "message": "来啦"}
        chatted = [c.args[1] for c in bus.emit.await_args_list if isinstance(c.args[1], GameSelfChattedPayload)]
        assert [p.message for p in chatted] == ["来啦"]
    finally:
        await agent.stop()


async def test_send_streamer_chat_reports_timeout_without_finishing() -> None:
    """等待期结束目标还没收场：报"没等到结果"（发送与否未知），不自动当成功或失败。"""
    # 注入假时钟：长轮询事件页直接推进虚拟时间，立刻走完 12 秒确认窗超时逻辑
    clock = ManualClock()
    server = FakeMaicraft(clock=clock)
    server.chat_instant = False
    agent, _llm, bus = await make_minecraft_agent(server=server, llm=None, clock=clock)
    try:
        result = await agent._send_streamer_chat("来啦")
        assert result["success"] is False and "没有回报这句话的结果" in result["error"]
        assert not [c for c in bus.emit.await_args_list if isinstance(c.args[1], GameSelfChattedPayload)]
    finally:
        await agent.stop()


async def test_mcp_disconnection_refresh_logs_removal(loguru_capture: Any) -> None:
    """断连换血成功路径必须有 INFO 日志（此前成功时零日志，2026-11-05 事故无法回查）。"""
    _FakeMcpClient.constructed = []
    registry = ToolRegistry()
    agent = _mcp_agent(
        True,
        registry,
        client_factory=_FakeMcpClient,
        provider_factory=lambda **kwargs: _ZeroToolProvider(**kwargs),
    )
    await agent.start()  # 降级登记：provider 已注册进 registry，回调已接线
    agent._on_mcp_connection_changed(False)  # 模拟断连跃迁（回调槽直调）
    records = [r for r in loguru_capture.records if r["level"] == "INFO" and "摘除" in r["message"]]
    assert records and "Agent 私有 MCP" in records[0]["message"]
    await agent.stop()


class _ListToolsRaisingProvider(_ZeroToolProvider):
    """恢复瞬间 list_tools 抛错的 provider 替身（模拟恢复间隙内部状态损坏）。"""

    def list_tools(self):
        raise RuntimeError("mock list_tools failure")


async def test_mcp_recover_list_tools_failure_warns_without_raising(loguru_capture: Any) -> None:
    """恢复路径预读 list_tools 抛错只告警不上抛，与断开路径一致，连接态回调不向外抛异常。"""
    _FakeMcpClient.constructed = []
    registry = ToolRegistry()
    agent = _mcp_agent(
        True,
        registry,
        client_factory=_FakeMcpClient,
        provider_factory=lambda **kwargs: _ListToolsRaisingProvider(**kwargs),
    )
    await agent.start()  # 降级登记：provider 已注册进 registry，回调已接线
    try:
        agent._on_mcp_connection_changed(True)  # 模拟恢复跃迁（回调槽直调），不应抛异常
        records = [r for r in loguru_capture.records if r["level"] == "WARNING" and "恢复刷新失败" in r["message"]]
        assert records and "mock list_tools failure" in records[0]["message"]
    finally:
        await agent.stop()


class _RecoverableMcpProvider(_ZeroToolProvider):
    """启动时 0 工具降级，后续恢复连上暴露 maicraft 工具并触发连接态回调。"""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._tools: list[ToolSpec] = []

    def list_tools(self):
        return list(self._tools)

    def simulate_first_connect(self) -> None:
        # 模拟启动期连接失败后首次在后台连上 Mod，暴露工具并经连接回调通知绑定方
        self._recovering = False
        self._tools = [
            ToolSpec(
                name=tool_name,
                description=tool_name,
                parameters_schema={"type": "object"},
                kind="sync",
                provider=self.name,
                visible_to=["minecraft"],
            )
            for tool_name in ("observe", "lookup", "execute", "goal", "events")
        ]
        if self.on_connection_changed is not None:
            self.on_connection_changed(True)


async def test_mcp_first_late_connect_refreshes_registry_for_minecraft() -> None:
    """启动期私有 MCP 连接失败、随后首次后台连上时，必须把 maicraft 工具补注册进注册表。"""
    _FakeMcpClient.constructed = []
    registry = ToolRegistry()
    holder: list[_RecoverableMcpProvider] = []

    def _make_provider(**kwargs: Any) -> _RecoverableMcpProvider:
        prov = _RecoverableMcpProvider(**kwargs)
        holder.append(prov)
        return prov

    agent = _mcp_agent(
        True,
        registry,
        client_factory=_FakeMcpClient,
        provider_factory=_make_provider,
    )
    await agent.start()
    try:
        # 刚启动时 0 工具降级登记，模型工具表里没有 maicraft_*
        assert registry.list_tools(provider="maicraft") == []
        assert not any(t["name"].startswith("maicraft_") for t in agent._tool_definitions())

        # 后台首次恢复连接：工具必须立刻补注册到注册表且对 minecraft 可见（除宿主专用的 events）
        holder[0].simulate_first_connect()
        registered = {spec.full_name for spec in registry.list_tools(for_agent="minecraft")}
        assert {"maicraft_observe", "maicraft_lookup", "maicraft_execute", "maicraft_goal"} <= registered
        model_tools = {t["name"] for t in agent._tool_definitions()}
        assert {"maicraft_observe", "maicraft_lookup", "maicraft_execute", "maicraft_goal"} <= model_tools
        assert "maicraft_events" not in model_tools
        assert any("连接已恢复" in content for _, content in agent.queued_messages)
    finally:
        await agent.stop()


async def test_mcp_connect_primes_remote_skills_eagerly() -> None:
    """连上 Mod 即后台预读远端技能目录：不等第一批任务，恢复路径里读到的目录立刻可见。"""
    _FakeMcpClient.constructed = []
    registry = ToolRegistry()
    library = SkillLibrary()
    resources_read = asyncio.Event()

    class _ResourcesClient(_FakeMcpClient):
        connected = True  # 就绪判定读该属性；真客户端由连接态维护

        async def list_resources(self) -> List[Any]:
            resources_read.set()
            return [
                SimpleNamespace(
                    uri="skill://gameplay/maid_getting_started/SKILL.md",
                    name="maid_getting_started",
                    description="女仆入门做法",
                    mimeType="text/markdown",
                )
            ]

    holder: List[_RecoverableMcpProvider] = []

    def _make_provider(**kwargs: Any) -> _RecoverableMcpProvider:
        prov = _RecoverableMcpProvider(**kwargs)
        holder.append(prov)
        return prov

    agent = MinecraftAgent(
        MinecraftConfig(mcp=McpServerConfig(enabled=True)),
        llm_manager=MagicMock(),
        event_bus=fake_bus(),
        tool_registry=registry,
        mcp_client_factory=_ResourcesClient,
        mcp_provider_factory=_make_provider,
        skill_library=library,
    )
    await agent.start()
    try:
        assert agent.remote_skill_status() == {"loaded": False}, "启动降级登记期还没读过目录"

        holder[0].simulate_first_connect()
        await asyncio.wait_for(resources_read.wait(), timeout=5)
        assert agent.remote_skill_status() == {"loaded": True}, "连接建立即预读，不等第一批任务"
        remote = library.remote("maid_getting_started", "minecraft")
        assert remote is not None and remote.uri.endswith("maid_getting_started/SKILL.md")
    finally:
        await agent.stop()


def test_refusal_hints_point_to_own_tools() -> None:
    """MinecraftAgent 覆写拒收提示指向自己的具体工具：框架层拒收文案改由执行方供给后指引效果逐字保持。

    基类默认文案不含具体游戏工具名（框架层不出现游戏名）；这两个类属性是
    结单拒收（maicraft_goal 的 cancel）与收尾守卫拒回（minecraft_notebook）的实际文案。
    """
    assert MinecraftAgent.SETTLEMENT_REFUSAL_HINT == "让执行方用它自己的目标工具（如 maicraft_goal 的 cancel）收场"
    assert MinecraftAgent.WRAPUP_NOTE_HINT == "收尾安排请用 minecraft_notebook 记录"


async def test_directed_public_chat_uses_game_evidence_and_expires_on_leave() -> None:
    server = FakeMaicraft()
    agent, _, _ = await make_minecraft_agent(server=server, llm=None)
    try:
        args = {"goal": {"ability": "chat", "parameters": {"message": "来看看"}}, "reply_player": "birch"}
        chat = GameChatPayload(game="minecraft", kind="player", sender="Birch", sender_id="player-id", content="在吗")
        await agent._on_game_chat("", chat, "")
        assert not (await agent._execute_tool("maicraft_execute", args))["ok"]
        assert not server.calls_to("execute")
        await agent._on_game_chat("", chat.model_copy(update={"sender_online": True}), "")
        assert (await agent._execute_tool("maicraft_execute", args))["ok"]
        call = server.calls_to("execute")[-1]
        assert call["goal"]["parameters"]["message"] == "Birch，来看看" and "reply_player" not in call
        assert (await agent._send_streamer_chat("到了", "BIRCH"))["message"] == "Birch，到了"
        await agent._on_game_chat(
            "", GameChatPayload(game="minecraft", kind="system", content="Birch left the game"), ""
        )
        assert not (await agent._send_streamer_chat("还在吗", "Birch"))["success"]
        assert not (await agent._execute_tool("maicraft_execute", args))["ok"]
        assert (await agent._send_streamer_chat("有人能帮忙吗"))["success"]
        assert len(server.calls_to("execute")) == 3
    finally:
        await agent.stop()


async def test_photo_origin_survives_goal_lookup_and_unlabeled_observe(tmp_path: Path) -> None:
    server = FakeMaicraft()
    buf = SharedPhotoBuffer()
    agent, _, _ = await make_minecraft_agent(server=server, photo_buffer=buf)
    try:
        obs = await agent._execute_tool("maicraft_observe", {"what": "picture", "unlabeled": True, "photo_for": 41})
        assert buf.get(obs["photo_id"]).note_id == 41
        assert "photo_for" not in server.calls_to("observe")[-1]
        await agent._execute_tool(
            "maicraft_execute", {"goal": {"ability": "photograph", "purpose": "看一眼仓库"}, "photo_for": 42}
        )
        assert "photo_for" not in server.calls_to("execute")[-1]
        gid = max(server.goals)
        path = tmp_path / "warehouse.jpg"
        path.write_bytes(bytes.fromhex("ffd8ffe0") + b"image" * 40)
        server.goals[gid].update(
            revision=2, state="finished", result={"status": "done", "details": {"saved_path": str(path)}}
        )
        query = {"operation": "get", "goal_id": gid}
        reply = await agent._execute_tool("maicraft_goal", query)
        agent._absorb_reply("maicraft_goal", query, reply)
        assert [p["note_id"] for p in buf.list_recent()] == [42, 41]
    finally:
        await agent.stop()
