"""委派 / 递话 / 结单原语（framework_delegate / framework_prompt / framework_task_settle / framework_task_status）

覆盖 D1 状态机核心契约：
- 任何时刻每个执行者至多一件【在做】，其余在【待办】（还没开工 / 搁下了带进度），无 suspended 状态；
- 换活必须结单（when_busy="replace" + current 三选一：done -> closed_by_initiator / shelve -> 回待办最前 / drop -> cancelled）；
- 新件被拒收时原在做件连同收手进度一并送回执行者回滚；
- 按短编号（"在做" / "待办N"）结单与提拔待办，不暴露内部任务号给模型；
- 组合根单例 DelegationCore 供 LLM 工具清单与运营 REST 控制接口共享同一份队列与看板；
- 看门狗盯实际活动（有在跑 provider 子目标不误叫，工具/目标活动刷新计时，无活动超时带"在做"提醒定夺）。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Callable, List
from unittest.mock import MagicMock

import pytest

from src.agents.minecraft.agent import SUPPLEMENT_DELIVERY_REMINDER, MinecraftAgent
from src.agents.minecraft.config import MinecraftConfig
from src.modules.agents.base import BaseAgent
from src.modules.agents.control import AgentControl, DelegationCore, build_agent_control_provider
from src.agents.minecraft.delegation_records import DelegationRecords
from src.modules.agents.delegation_board import read_board
from src.modules.agents.delegation_text import DELEGATE_DIALOGUE_HEAD, DELEGATE_HEAD
from src.modules.agents.manager import AgentManager
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads import AgentPromptedPayload, LiveEndedPayload, TaskChangedPayload
from src.modules.events.payloads.tool_result import ToolResultPayload
from src.modules.mcp.config import McpServerConfig
from src.modules.tools.models import ToolInvocation
from src.modules.tools.registry import ToolRegistry
from src.modules.tools.tasks import REPLY_NOTE_AT_KEY, REPLY_NOTE_KEY, TaskRecords, TaskTracker


def _inv(tool: str, args: dict, source: str = "agent_a") -> ToolInvocation:
    return ToolInvocation(tool_name=tool, arguments=args, source=source)


class _StubAgent(BaseAgent):
    """可配置拒收原因的最小 Agent 桩；name 用动态子类隔离。"""

    name = ""
    description = "stub"

    def __init__(self, name: str, *, refuse: str | None = None) -> None:
        self.__class__ = type(f"_StubAgent_{name}", (type(self),), {"name": name, "description": f"stub {name}"})
        super().__init__()
        self._refuse = refuse
        self.received: List[tuple[str, str]] = []  # (task_id, instruction)
        self.prompts_received: List[tuple[str, str]] = []  # (content, source)
        self.cancel_calls: List[tuple[str, str]] = []  # (task_id, source)

    def list_tools(self):
        return []

    def receive_delegation(self, *, instruction: str, task_id: str):
        if self._refuse:
            return self._refuse
        self.received.append((task_id, instruction))
        return None

    def receive_prompt(self, *, content: str, source: str = "") -> bool:
        self.prompts_received.append((content, source))
        return True

    def cancel_task(self, task_id: str, source: str = "") -> bool:
        if any(tid == task_id for tid, _ in self.received) and not any(tid == task_id for tid, _ in self.cancel_calls):
            self.cancel_calls.append((task_id, source))
            return True
        return False

    def finish_latest(self, records: TaskRecords, *, failed: bool = False) -> None:
        task_id, _ = self.received[-1]
        records.update(task_id, "running", summary="开始执行")
        records.update(task_id, "failed" if failed else "succeeded", summary="执行失败" if failed else "全部完成")


class _ReleasableAgent(_StubAgent):
    """支持收手协议（release_delegation）的执行 Agent 桩，可配置特定新指令拒收。"""

    def __init__(self, name: str, *, progress_note: str = "墙砌了一半", refuse_when: str = "") -> None:
        super().__init__(name)
        self.progress_note = progress_note
        self.refuse_when = refuse_when
        self.released: List[str] = []

    def receive_delegation(self, *, instruction: str, task_id: str):
        if self.refuse_when and self.refuse_when in instruction:
            return f"做不了：{self.refuse_when}"
        return super().receive_delegation(instruction=instruction, task_id=task_id)

    async def release_delegation(self, task_id: str, *, reason: str = "", handover: bool = False) -> str | None:
        del reason, handover
        self.released.append(task_id)
        return self.progress_note


class _Rig:
    def __init__(self, *agents: BaseAgent, clock: Callable[[], int] | None = None) -> None:
        self.bus = EventBus(enable_stats=False)
        self.registry = ToolRegistry(event_bus=self.bus)
        self.task_records = TaskRecords(event_bus=self.bus)
        self.manager = AgentManager()
        for agent in agents:
            self.manager.register(agent)
        self.core = DelegationCore(self.manager, self.task_records, event_bus=self.bus, clock=clock)
        self.control = AgentControl(self.manager, self.task_records, event_bus=self.bus, delegation_core=self.core)
        self.registry.register_provider(
            build_agent_control_provider(
                self.manager, self.task_records, event_bus=self.bus, clock=clock, delegation_core=self.core
            )
        )

    async def call(self, tool: str, args: dict, source: str = "agent_a"):
        return await self.registry.invoke(_inv(tool, args, source))


@pytest.fixture
def rig() -> _Rig:
    return _Rig(_StubAgent("agent_a"), _StubAgent("agent_b"))


@pytest.fixture
def rig_named() -> _Rig:
    return _Rig(_StubAgent("streamer"), _StubAgent("minecraft"))


def _agent(rig: _Rig, name: str) -> _StubAgent:
    return rig.manager.get_agent_by_name(name)  # type: ignore[return-value]


async def _wait_until(predicate: Callable[[], bool], *, timeout_s: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError(f"等待事件送达超时（{timeout_s}s）")
        await asyncio.sleep(0.005)


async def test_delegation_full_chain_and_status_query_by_short_label(rig: _Rig) -> None:
    received: List[TaskChangedPayload] = []

    async def on_changed(name: str, payload: TaskChangedPayload, source: str) -> None:
        received.append(payload)

    rig.bus.on(CoreEvents.TASK_CHANGED, on_changed, model_class=TaskChangedPayload)

    res = await rig.call("framework_delegate", {"agent": "agent_b", "instruction": "盖一座房子"})
    assert res.success
    task_id = res.structured_content["task_id"]
    assert res.structured_content["item"] == "在做"

    by_item = await rig.call("framework_task_status", {"item": "在做"})
    assert by_item.success and by_item.structured_content["task_id"] == task_id
    assert by_item.structured_content["item"] == "在做"

    _agent(rig, "agent_b").finish_latest(rig.task_records)
    await _wait_until(lambda: any(p.status == "succeeded" for p in received))
    assert rig.task_records.get(task_id) is None


async def test_execution_failure_ends_in_failed_terminal(rig: _Rig) -> None:
    res = await rig.call("framework_delegate", {"agent": "agent_b", "instruction": "不可能完成的活"})
    task_id = res.structured_content["task_id"]
    _agent(rig, "agent_b").finish_latest(rig.task_records, failed=True)
    await rig.bus.wait_until_drained()
    assert rig.task_records.get(task_id) is None


@pytest.mark.parametrize(
    "args,needle",
    [
        ({"agent": "ghost", "instruction": "干活"}, "不在名册"),
        ({"agent": "agent_b", "instruction": "干活"}, "忙不过来"),
        ({"agent": "agent_a", "instruction": "自己干"}, "自派"),
        ({"agent": "agent_b"}, "instruction"),
    ],
)
async def test_acceptance_failures_do_not_register(args: dict, needle: str) -> None:
    local = _Rig(_StubAgent("agent_a"), _StubAgent("agent_b", refuse="忙不过来"))
    res = await local.call("framework_delegate", args)
    assert res.success is False and needle in res.error_message and len(local.task_records) == 0
    assert res.failure_kind == "business"


async def test_business_rejection_does_not_trip_the_tool() -> None:
    local = _Rig(_StubAgent("agent_a"), _StubAgent("agent_b", refuse="忙不过来"))
    for _ in range(4):
        res = await local.call("framework_delegate", {"agent": "agent_b", "instruction": "干活"})
        assert res.success is False and res.failure_kind == "business"
    assert not local.registry.is_tripped("framework_delegate")


async def test_missing_task_records_stays_an_execution_failure() -> None:
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    manager = AgentManager()
    manager.register(_StubAgent("agent_a"))
    registry.register_provider(build_agent_control_provider(manager, None, event_bus=bus))

    res = await registry.invoke(_inv("framework_task_status", {"task_id": "deleg_1700000000000_1"}))
    assert res.success is False and res.failure_kind != "business"


async def test_empty_target_resolves_sole_game_agent_or_demands_a_name(rig: _Rig) -> None:
    res = await rig.call("framework_delegate", {"agent": "", "instruction": "去挖矿"})
    assert res.success and res.structured_content["executor"] == "agent_b"

    ambiguous = _Rig(_StubAgent("agent_a"), _StubAgent("agent_b"), _StubAgent("agent_c"))
    res = await ambiguous.call("framework_delegate", {"agent": "", "instruction": "去挖矿"})
    assert res.success is False and "点名" in res.error_message and len(ambiguous.task_records) == 0


async def test_prompt_marks_chat_kind_and_does_not_touch_task_records(rig: _Rig) -> None:
    prompted: List[AgentPromptedPayload] = []

    async def on_prompted(name: str, payload: AgentPromptedPayload, source: str) -> None:
        prompted.append(payload)

    rig.bus.on(CoreEvents.AGENT_PROMPTED, on_prompted, model_class=AgentPromptedPayload)
    res = await rig.call("framework_prompt", {"agent": "agent_b", "content": "回玩家甲：「来了」", "kind": "chat"})
    await _wait_until(lambda: len(prompted) == 1)
    assert res.success and len(rig.task_records) == 0
    assert _agent(rig, "agent_b").prompts_received[-1][0].startswith("[聊天回话]\n")


async def test_busy_target_queues_with_stable_backlog_numbers_and_delivers_on_terminal(rig: _Rig) -> None:
    b = _agent(rig, "agent_b")
    await rig.call("framework_delegate", {"agent": "agent_b", "instruction": "盖一座房子"})

    q1 = await rig.call("framework_delegate", {"agent": "agent_b", "instruction": "再去挖个矿"})
    q2 = await rig.call("framework_delegate", {"agent": "agent_b", "instruction": "开一块菜地"})
    assert q1.structured_content["item"] == "待办1" and q1.structured_content["queue_position"] == 1
    assert q2.structured_content["item"] == "待办2" and q2.structured_content["queue_position"] == 2

    # 撤掉待办1，待办2 的短编号不重排，仍叫"待办2"
    settled = await rig.call("framework_task_settle", {"item": "待办1", "outcome": "drop"})
    assert settled.success and settled.structured_content["status"] == "cancelled"
    board = read_board(rig.task_records, "agent_b")
    assert [item.label for item in board.backlog] == ["待办2"]

    b.finish_latest(rig.task_records)
    await _wait_until(lambda: len(b.received) == 2)
    assert b.received[-1][1] == "开一块菜地"


async def test_replace_requires_current_outcome_and_distinguishes_done_shelve_drop() -> None:
    target = _ReleasableAgent("agent_b", progress_note="已栽满四格")
    local = _Rig(_StubAgent("agent_a"), target)
    changed: List[TaskChangedPayload] = []

    async def on_changed(name: str, payload: TaskChangedPayload, source: str) -> None:
        changed.append(payload)

    local.bus.on(CoreEvents.TASK_CHANGED, on_changed, model_class=TaskChangedPayload)

    first = (
        await local.call("framework_delegate", {"agent": "agent_b", "instruction": "栽四棵树苗"})
    ).structured_content["task_id"]

    # 换活没交代 current：拒收，原在做单保持不动
    missing = await local.call(
        "framework_delegate", {"agent": "agent_b", "instruction": "造刷铁机", "when_busy": "replace"}
    )
    assert missing.success is False and "current" in missing.error_message
    assert local.task_records.get(first) is not None and target.released == []

    # 换活且交代原件 done：原件记 closed_by_initiator（不是 succeeded），新件成为唯一在做
    replaced = await local.call(
        "framework_delegate",
        {"agent": "agent_b", "instruction": "造刷铁机", "when_busy": "replace", "current": "done"},
    )
    assert replaced.success and not replaced.structured_content.get("queued")
    second = replaced.structured_content["task_id"]
    await _wait_until(lambda: any(p.task_id == first and p.status == "closed_by_initiator" for p in changed))
    assert local.task_records.get(first) is None
    assert read_board(local.task_records, "agent_b").in_hand.task_id == second

    # 再来急事（when_busy=replace + current=shelve）：刷铁机搁回待办最前，保留进度；急事办完后按新任务重送达
    target.progress_note = "水车已立好"
    urgent = (
        await local.call(
            "framework_delegate",
            {"agent": "agent_b", "instruction": "跟玩家去看新家", "when_busy": "replace", "current": "shelve"},
        )
    ).structured_content["task_id"]
    board = read_board(local.task_records, "agent_b")
    assert board.in_hand.task_id == urgent
    assert len(board.backlog) == 1 and board.backlog[0].task_id == second
    assert board.backlog[0].shelved is True and "水车已立好" in board.backlog[0].shelved_progress
    assert local.task_records.get(second).status == "queued"  # 不存在 suspended 状态

    target.finish_latest(local.task_records)
    await _wait_until(lambda: len(target.received) == 4)
    redelivered_id, redelivered_text = target.received[-1]
    assert redelivered_id == second
    assert "造刷铁机" in redelivered_text and "水车已立好" in redelivered_text


async def test_replace_rolls_back_with_progress_when_new_delegation_is_refused() -> None:
    """新件被拒收时，刚收手的原任务连同收手进度一并送回执行者继续做，不卡死在空手或挂起态。"""
    target = _ReleasableAgent("agent_b", progress_note="已铺好地基", refuse_when="违禁指令")
    local = _Rig(_StubAgent("agent_a"), target)

    first = (
        await local.call("framework_delegate", {"agent": "agent_b", "instruction": "建一座木屋"})
    ).structured_content["task_id"]
    refused = await local.call(
        "framework_delegate",
        {"agent": "agent_b", "instruction": "违禁指令", "when_busy": "replace", "current": "shelve"},
    )
    assert refused.success is False and "已送回继续执行" in refused.error_message
    board = read_board(local.task_records, "agent_b")
    assert board.in_hand is not None and board.in_hand.task_id == first
    assert board.backlog == ()
    restored_id, restored_text = target.received[-1]
    assert restored_id == first and "建一座木屋" in restored_text and "已铺好地基" in restored_text


async def test_promote_backlog_item_replaces_finished_in_hand_without_duplicating() -> None:
    """第 65 场 21:58 场景：栽树单已做完但未交付，刷铁机在待办1 -> 直接把待办1 提上来并结掉栽树单。"""
    target = _ReleasableAgent("agent_b", progress_note="四格树苗已栽满")
    local = _Rig(_StubAgent("agent_a"), target)

    sapling_id = (
        await local.call("framework_delegate", {"agent": "agent_b", "instruction": "把树场四格栽满树苗"})
    ).structured_content["task_id"]
    iron_res = await local.call("framework_delegate", {"agent": "agent_b", "instruction": "给刷铁机加压锭工序"})
    iron_id = iron_res.structured_content["task_id"]
    assert iron_res.structured_content["item"] == "待办1"

    promoted = await local.call(
        "framework_delegate",
        {"agent": "agent_b", "item": "待办1", "when_busy": "replace", "current": "done"},
    )
    assert promoted.success and promoted.structured_content["task_id"] == iron_id
    assert not promoted.structured_content.get("queued")
    assert local.task_records.get(sapling_id) is None
    board = read_board(local.task_records, "agent_b")
    assert board.in_hand is not None and board.in_hand.task_id == iron_id
    assert board.backlog == ()


async def test_shared_delegation_core_unifies_operator_and_streamer_queues(rig: _Rig) -> None:
    """组合根单例：运营直派与主播工具委派共用同一份看板、排位与上限。"""
    await rig.call("framework_delegate", {"agent": "agent_b", "instruction": "主播派的第一件"})
    op_res = await rig.control.delegate("agent_b", "运营补的第二件", initiator="operator")
    assert op_res["ok"] and op_res["queued"] is True and op_res["queue_position"] == 1 and op_res["item"] == "待办1"

    st_res = await rig.call("framework_delegate", {"agent": "agent_b", "instruction": "主播派的第三件"})
    assert st_res.structured_content["queue_position"] == 2 and st_res.structured_content["item"] == "待办2"


async def test_queue_full_refusal_lists_only_own_words_and_hides_raw_reasoning(rig: _Rig) -> None:
    own = "把营地棚子装一扇木门，" + "门外垫平台阶，" * 10 + "收尾"
    instruction = DELEGATE_HEAD + own + DELEGATE_DIALOGUE_HEAD + '逐字引用]\n[{"content": "观众乙: 别泄露"}]\n取舍规则'
    first = (await rig.call("framework_delegate", {"agent": "agent_b", "instruction": instruction})).structured_content[
        "task_id"
    ]
    rig.task_records.annotate(
        first, {REPLY_NOTE_KEY: "先 maicraft_place(12, 64, -30)", REPLY_NOTE_AT_KEY: 1793977796538}
    )
    for idx in range(5):
        await rig.call("framework_delegate", {"agent": "agent_b", "instruction": f"待办凑数{idx}"})

    refused = await rig.call("framework_delegate", {"agent": "agent_b", "instruction": "第6件"})
    assert refused.success is False
    assert f"「{own}」" in refused.error_message
    assert "观众乙" not in refused.error_message
    assert "maicraft_place" not in refused.error_message


# -------------------- 看门狗：看实际活动，不只盯 accepted --------------------


async def test_watchdog_monitors_running_delegation_and_respects_active_goals_and_tools(fake_clock: Any) -> None:
    """看门狗对 running 单同样生效；有在跑 provider 目标或工具调用时不误报，静默超 5 分钟带'在做'提醒。"""
    initiator = _StubAgent("streamer")
    executor = _ReleasableAgent("minecraft")
    local = _Rig(initiator, executor, clock=fake_clock.now_ms)

    res = await local.call(
        "framework_delegate", {"agent": "minecraft", "instruction": "捡一朵蒲公英"}, source="planner-react"
    )
    task_id = res.structured_content["task_id"]
    local.task_records.update(task_id, "running", summary="执行中")

    # 挂一个在跑的 provider 子目标：过 10 分钟也不该误叫
    local.task_records.register(
        task_id="maicraft-goal-1",
        provider="maicraft",
        tool="maicraft_execute",
        initiator="minecraft",
        executor="maicraft",
        status="running",
        source="provider",
    )
    fake_clock.tick(10 * 60_000)
    local.core.check_watchdog()
    assert initiator.prompts_received == []

    # 子目标结束，开始无活动计时；3 分钟时来一次工具调用刷新活动基准
    local.task_records.update("maicraft-goal-1", "succeeded", summary="走到了")
    await local.bus.wait_until_drained()
    fake_clock.tick(3 * 60_000)
    await local.bus.emit(
        "tool.result.minecraft_todo",
        ToolResultPayload(tool_name="minecraft_todo", caller_source="minecraft-react", status="success"),
        source="ToolRegistry",
    )
    await local.bus.wait_until_drained()
    fake_clock.tick(3 * 60_000)
    local.core.check_watchdog()
    assert initiator.prompts_received == []  # 距上次工具活动仅 3 分钟，未超 5 分钟阈值

    fake_clock.tick(3 * 60_000)
    local.core.check_watchdog()
    assert len(initiator.prompts_received) == 1
    text, src = initiator.prompts_received[0]
    assert src == "委派看门狗"
    assert "【在做】" in text and "蒲公英" in text and "framework_task_settle" in text
    assert task_id not in text  # 不把内部任务号念给模型


# -------------------- 真实 MinecraftAgent 基础接线 --------------------


class _McRig(_Rig):
    def __init__(self, *, live_active: bool = True) -> None:
        bus = EventBus(enable_stats=False)
        registry = ToolRegistry(event_bus=bus)
        records = TaskRecords(event_bus=bus)
        llm = MagicMock()
        llm.is_profile_visual = MagicMock(return_value=False)
        self.minecraft = MinecraftAgent(
            MinecraftConfig(mcp=McpServerConfig(enabled=False)),
            llm_manager=llm,
            event_bus=bus,
            tool_registry=registry,
            task_tracker=TaskTracker(registry, records, poll_interval_ms=20),
            mcp_provider=SimpleNamespace(list_tools=lambda: ["maicraft_observe"]),
            live_active=live_active,
        )
        self.bus, self.registry, self.task_records = bus, registry, records
        self.manager = AgentManager()
        self.manager.register(self.minecraft)
        self.core = DelegationCore(self.manager, records, event_bus=bus)
        self.control = AgentControl(self.manager, records, event_bus=bus, delegation_core=self.core)
        registry.register_provider(
            build_agent_control_provider(self.manager, records, event_bus=bus, delegation_core=self.core)
        )


async def test_minecraft_supplement_reminder_attached_only_to_non_chat_prompts() -> None:
    """D1 第 4 条机械兜底：手上在做委派时，非聊天补充自动附带交付提醒；聊天回话不附。"""
    mc = _McRig()
    res = await mc.call("framework_delegate", {"agent": "minecraft", "instruction": "栽四棵树苗"}, source="streamer")
    assert res.success
    # 吸收进本批
    tid, _ = mc.minecraft._message_queue.popleft()
    mc.minecraft._delegations.absorb(tid)
    mc.minecraft._delegations.mark_running()

    await mc.call("framework_prompt", {"agent": "minecraft", "content": "顺手把刷铁机接上"}, source="planner-react")
    _, req_msg = mc.minecraft._message_queue.popleft()
    assert SUPPLEMENT_DELIVERY_REMINDER.strip() in req_msg

    await mc.call(
        "framework_prompt",
        {"agent": "minecraft", "content": "在游戏聊天里回 玩家甲：「马上来」", "kind": "chat"},
        source="planner-react",
    )
    _, chat_msg = mc.minecraft._message_queue.popleft()
    assert SUPPLEMENT_DELIVERY_REMINDER.strip() not in chat_msg


async def test_live_ended_records_distinct_summaries_for_in_hand_and_backlog() -> None:
    mc = _McRig()
    changed: List[TaskChangedPayload] = []

    async def _capture(name: str, payload: TaskChangedPayload, source: str) -> None:
        changed.append(payload)

    mc.bus.on(CoreEvents.TASK_CHANGED, _capture, model_class=TaskChangedPayload)

    first = (
        await mc.call("framework_delegate", {"agent": "minecraft", "instruction": "盖房子"}, source="streamer")
    ).structured_content["task_id"]
    tid, _ = mc.minecraft._message_queue.popleft()
    mc.minecraft._delegations.absorb(tid)
    mc.minecraft._delegations.mark_running()

    await mc.call("framework_delegate", {"agent": "minecraft", "instruction": "开菜地"}, source="streamer")
    await mc.call(
        "framework_delegate",
        {
            "agent": "minecraft",
            "instruction": "跟玩家走",
            "when_busy": "replace",
            "current": "shelve",
            "progress": "墙砌好",
        },
        source="streamer",
    )

    # 订阅与生产 _on_start 同款：live.ended 经总线触达 MinecraftAgent 的取消逻辑
    mc.bus.on(CoreEvents.LIVE_ENDED, mc.minecraft._on_live_ended, model_class=LiveEndedPayload)
    await mc.bus.emit(
        CoreEvents.LIVE_ENDED,
        LiveEndedPayload(live_session_id=1, reason="手动下播"),
        source="LiveSessionManager",
    )
    await _wait_until(lambda: sum(1 for p in changed if p.status == "interrupted") == 3)
    await mc.bus.wait_until_drained()
    assert len(mc.task_records) == 0
    interrupted_summaries = [p.summary for p in changed if p.status == "interrupted"]
    assert any("当时在做" in s for s in interrupted_summaries)
    assert any("还没开工" in s for s in interrupted_summaries)
    assert any("搁下了，做到：" in s and "墙砌好" in s for s in interrupted_summaries)
    assert mc.task_records.get(first) is None


async def test_invoking_agent_enables_unique_candidate_auto_accept(rig_named) -> None:
    """发起者身份（invoking_agent）参与自排除：source 不是名册名时，
    未点名目标且候选含发起者自己与其他 Agent 时仍能唯一候选自动受理。"""
    inv = ToolInvocation(
        tool_name="framework_prompt",
        arguments={"content": "去把刷铁机接上"},
        source="planner-react",
        invoking_agent="streamer",
    )
    result = await rig_named.registry.invoke(inv)
    assert result.success, result.error_message
    assert result.structured_content["executor"] == "minecraft"
    # 回退行为：不填 invoking_agent 时维持现状——多候选（含未知 source）拒绝并要求点名
    inv2 = ToolInvocation(tool_name="framework_prompt", arguments={"content": "去把刷铁机接上"}, source="planner-react")
    result2 = await rig_named.registry.invoke(inv2)
    assert not result2.success and "多个候选" in (result2.error_message or "")


async def test_queued_delegation_skips_1800s_stall_alert_until_dequeued_to_execute(fake_clock: Any) -> None:
    """排队等待前序长任务的 queued 委派在排队阶段绝不触发 1800s 无进展告警；真正出队执行后才从出队时刻重新起算。"""
    baseline_tasks = set(asyncio.all_tasks())
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    records = TaskRecords(event_bus=bus, clock=fake_clock.now_ms)
    tracker = TaskTracker(registry, records, wait_timeout_ms=1_800_000, clock=fake_clock.now_ms)
    manager = AgentManager()
    initiator = _StubAgent("streamer")
    executor = _StubAgent("minecraft")
    manager.register(initiator)
    manager.register(executor)
    core = DelegationCore(manager, records, event_bus=bus, clock=fake_clock.now_ms)
    registry.register_provider(
        build_agent_control_provider(manager, records, event_bus=bus, clock=fake_clock.now_ms, delegation_core=core)
    )

    async def _flush_emits() -> None:
        # TaskRecords 经 create_task 异步投递 task.changed，先等本用例新派生的后台广播任务进入并跑完再排空总线
        deadline = asyncio.get_running_loop().time() + 2.0
        while True:
            pending = [t for t in asyncio.all_tasks() if t not in baseline_tasks and not t.done()]
            remaining = deadline - asyncio.get_running_loop().time()
            if not pending or remaining <= 0:
                break
            await asyncio.wait(pending, timeout=min(remaining, 0.5))
        await bus.wait_until_drained()

    alerts: List[TaskChangedPayload] = []

    async def _on_changed(name: str, payload: TaskChangedPayload, source: str) -> None:
        del name, source
        if payload.alert:
            alerts.append(payload)

    bus.on(CoreEvents.TASK_CHANGED, _on_changed, model_class=TaskChangedPayload)

    # 第 1 件建造长任务在做，第 2 件排进 queued 待办等待
    first_res = await registry.invoke(
        _inv("framework_delegate", {"agent": "minecraft", "instruction": "盖一座三层石堡"}, source="streamer")
    )
    second_res = await registry.invoke(
        _inv("framework_delegate", {"agent": "minecraft", "instruction": "去河边钓三条鱼"}, source="streamer")
    )
    await _flush_emits()
    first_id = first_res.structured_content["task_id"]
    second_id = second_res.structured_content["task_id"]
    assert records.get(second_id) is not None and records.get(second_id).status == "queued"

    # 前序建造任务持续推进（每 10 分钟刷新一次进展），总耗时 40 分钟（2400s > 1800s）
    for step_idx in range(1, 5):
        fake_clock.tick(600_000)
        records.update(first_id, "running", snapshot={"instruction": "盖一座三层石堡", "floor": step_idx})
        await tracker.step()
        await _flush_emits()

    assert [a.task_id for a in alerts] == [], "queued 待办在排队等待的 2400s 内绝不误报 1800s 无进展"

    # 前序任务完工，第 2 件真正出队送达执行者（queued -> accepted）
    executor.finish_latest(records)
    await _flush_emits()
    assert records.get(second_id) is not None and records.get(second_id).status == "accepted"

    # 出队后 1700s 内尚未满 1800s 执行超时，不应告警；再过 200s（共 1900s）才首次触发无进展告警
    fake_clock.tick(1_700_000)
    await tracker.step()
    await _flush_emits()
    assert alerts == []

    fake_clock.tick(200_000)
    await tracker.step()
    await _flush_emits()
    assert [a.task_id for a in alerts] == [second_id]


# -------------------- 重启恢复基线与结单幂等（场 90 复盘修复） --------------------


class _UntrackableAgent(_StubAgent):
    """收手不支持、急取消失败、可配置执行者侧已落终态的执行 Agent 桩。"""

    def __init__(self, name: str, *, settled_status: str | None = None) -> None:
        super().__init__(name)
        self._settled_status = settled_status

    async def cancel_task_now(self, task_id: str, source: str = "", reason: str = "") -> bool:
        del task_id, source, reason
        return False

    def delegation_settled_status(self, task_id: str) -> str | None:
        del task_id
        return self._settled_status


async def test_watchdog_after_restart_baselines_from_now_not_delivery_time(fake_clock: Any) -> None:
    """重启恢复：新进程无执行者活动记录时看门狗基线取当前时刻，首个巡检窗不误报停滞。

    旧实现把基线回退到委派交付时刻，重启恢复瞬间扫描先于执行者恢复活动，
    立即误报"长时间无活动"（场 90 19:42:59 实证）。
    """
    initiator = _StubAgent("streamer")
    executor = _StubAgent("minecraft")
    local = _Rig(initiator, executor, clock=fake_clock.now_ms)
    res = await local.call("framework_delegate", {"agent": "minecraft", "instruction": "捡一朵蒲公英"})
    task_id = res.structured_content["task_id"]
    local.task_records.update(task_id, "running", summary="执行中")

    # 模拟控制接口重启：新 DelegationCore 共享同一委派记录，内存活动记录与看门狗表已清零；
    # 交付时刻在 10 分钟前，恢复后立刻巡检
    fake_clock.tick(10 * 60_000)
    fresh_core = DelegationCore(local.manager, local.task_records, clock=fake_clock.now_ms)
    fresh_core.check_watchdog()
    assert initiator.prompts_received == []

    # 真挂起仍会报：基线从 now 起算，超过超时窗后照常提醒（首报最多延后一个巡检窗）
    fake_clock.tick(6 * 60_000)
    fresh_core.check_watchdog()
    assert len(initiator.prompts_received) == 1


@pytest.mark.parametrize("settled_status", ["succeeded", "failed", None], ids=["succeeded", "failed", "unknown"])
async def test_settle_in_hand_idempotent_when_executor_already_settled(settled_status: str | None) -> None:
    """执行者侧已按成功落终态的在制件结单走幂等写入；failed/未知号保持报错。

    旧实现 release 与急取消都失败即报"不在追踪范围"，执行者已终态的在制件
    没有任何幂等补记路径（场 90 19:43:19 实证：围栏单滞留【在做】）。
    """
    initiator = _StubAgent("agent_a")
    executor = _UntrackableAgent("agent_b", settled_status=settled_status)
    local = _Rig(initiator, executor)
    await local.call("framework_delegate", {"agent": "agent_b", "instruction": "围一圈栅栏"})

    result = await local.call(
        "framework_task_settle", {"agent": "agent_b", "item": "在做", "outcome": "done", "progress": "栅栏已围好"}
    )
    if settled_status == "succeeded":
        assert result.structured_content["status"] == "closed_by_initiator"
        assert read_board(local.task_records, "agent_b").in_hand is None
    else:
        assert result.success is False
        assert "不在" in result.error_message and "追踪范围" in result.error_message


def test_delegation_records_retains_settled_status_for_idempotent_query() -> None:
    """DelegationRecords 落终态即留存结果：finish → succeeded、cancel → cancelled；未落终态返回 None。"""
    bus = EventBus(enable_stats=False)
    records = TaskRecords(event_bus=bus)
    records.register(
        task_id="deleg_t1",
        provider="framework",
        tool="framework_delegate",
        initiator="agent_a",
        executor="agent_b",
        status="accepted",
        source="agent",
        snapshot={},
    )
    book = DelegationRecords(task_tracker=SimpleNamespace(task_records=records), agent_name="agent_b")
    assert book.settled_status("deleg_t1") is None  # 仍在追踪未落终态

    book.absorb("deleg_t1")
    book.mark_running()
    book.finish("succeeded", summary="全部完成")
    assert book.settled_status("deleg_t1") == "succeeded"

    records.register(
        task_id="deleg_t2",
        provider="framework",
        tool="framework_delegate",
        initiator="agent_a",
        executor="agent_b",
        status="accepted",
        source="agent",
        snapshot={},
    )
    book.absorb("deleg_t2")
    assert book.cancel("deleg_t2", summary="撤单") is True
    assert book.settled_status("deleg_t2") == "cancelled"
    assert book.settled_status("deleg_unknown") is None


async def test_autonomous_lead_shelves_then_redelivers_same_work():
    target = _ReleasableAgent("agent_b")
    local = _Rig(_StubAgent("agent_a"), target)
    result = await local.call("framework_delegate", {"agent": "agent_b", "instruction": "把墙砌好"})
    first = result.structured_content["task_id"]
    assert await local.core.shelve_for_lead(target)
    assert target.released == [first]
    board = read_board(local.task_records, "agent_b")
    assert not board.in_hand and board.backlog[0].shelved_progress == target.progress_note
    blocked = await local.call("framework_delegate", {"agent": "agent_b", "instruction": "种树"})
    assert not blocked.success
    await local.core.resume_after_lead("agent_b")
    assert len(target.received) == 2
    assert target.received[-1][0] == first and target.progress_note in target.received[-1][1]
    assert read_board(local.task_records, "agent_b").in_hand.deliveries == 2
    await local.bus.cleanup()


async def test_replace_seen_empty_cannot_cancel_concurrent_first_delivery():
    releases = []

    async def release(key, **kwargs):
        releases.append(key)
        return "进行到一半"

    target = SimpleNamespace(name="minecraft", receive_delegation=lambda **kwargs: None, release_delegation=release)
    core = DelegationCore(MagicMock(), TaskRecords())
    async with core._lock_of(target.name):
        first = asyncio.create_task(core.accept(target, "砍树", "streamer"))
        second = asyncio.create_task(core.accept(target, "挖矿", "operator", when_busy="replace", current="drop"))
        await asyncio.sleep(0)
    accepted, rejected = await asyncio.gather(first, second)
    assert accepted.ok and not rejected.ok and not releases
    assert core.board_of(target.name).in_hand.task_id == accepted.task_id
