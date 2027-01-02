"""游戏侧按编号自行结掉遗留委派的端到端与边界回归测试。

覆盖：
1. 跨场遗留委派闭环：切主控搁下 → 下播持久化中断清单 → 重启后新场主控开局可见可读清单与收窄后的
   minecraft_report → 按编号结单（delegation_done→succeeded / delegation_cancel→cancelled）→
   主播侧待办自然消失、不发 game.report、不中断当前轮次、持久化清单同步清理 → 再次开播不再恢复；
2. 同场切主控搁下（尚未经历下播）同样对主控侧可见并可自行结单，下播再开播不复活；
3. 既有在手委派 delivery / escalation 路径不回归，且不能用遗留结单绕过在手交付门禁；
4. 非法参数、未知编号、已终态编号、子目标编号、异己委派与主控态误调 delivery 的边界拒绝；
5. 无 task_tracker 降级装配下仍能清理持久化的中断清单且重启不复活。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from src.agents.minecraft.game_work import GameWork
from src.agents.minecraft.lead_mode import LEGACY_DELEGATIONS_NOTICE_PREFIX
from src.modules.agents.control import DelegationCore, build_agent_control_provider
from src.modules.agents.delegation_board import read_board
from src.modules.agents.lead import LeadCoordinator, LeadHandoverContext
from src.modules.agents.manager import AgentManager
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.game import GamePayload
from src.modules.events.payloads.live import LiveEndedPayload, LiveStartedPayload
from src.modules.events.payloads.tasks import TaskChangedPayload
from src.modules.llm.payload import Response
from src.modules.storage.database import SQLiteDatabase
from src.modules.tools.models import ToolInvocation
from src.modules.tools.registry import ToolRegistry
from src.modules.tools.tasks import TaskRecords, TaskTracker
from tests.agents.minecraft._wiring_helpers import StreamerPlaceholder, settle
from tests.agents.minecraft_v1_fakes import (
    FakeMaicraft,
    ScriptLlm,
    _call,
    _resp,
    _texts,
    _wait_until,
    make_minecraft_agent,
    offline_config,
)
from tests.helpers import FakeClock


def _visit_payload(server: FakeMaicraft) -> Dict[str, Any]:
    """按 FakeMaicraft._goal(list) 协议构造角色现场载荷（供独立 GameWork 核对持久化用）。"""
    return {
        "goals": [dict(run) for run in server.goals.values()],
        "play_id": server.play_id,
        "world": server.world or {"id": "test-world"},
        "uuid": "test-character",
        "goal_protocol": 1,
    }


def _user_texts(messages: List[Dict[str, Any]]) -> str:
    """只拼接 user 角色消息正文（排除静态系统提示词与工具回执，专用于断言运行时状态段是否在场）。"""
    return "\n".join(str(message.get("content") or "") for message in messages if message.get("role") == "user")


_WALL_INSTRUCTION = "[本次目标]\n把黑耳小怪画墙补完整\n\n[来源对话：\n- 观众甲：把黑耳小怪画墙补完整]"
_LEAD_CTX = LeadHandoverContext(
    segment_id="seg-play",
    segment_title="自主施工",
    segment_goal="继续完善基地设施",
    save_name="生存周目",
    reason="rundown_play",
)


class _GatedScriptLlm(ScriptLlm):
    """支持门闸的脚本模型替身：在切入主控前挂起旧委派首步推理，避免与主控开局步竞争。"""

    def __init__(self, script: Any, *, gate: asyncio.Event) -> None:
        super().__init__(script)
        self._gate = gate

    async def generate(self, messages: List[Dict[str, Any]], **kwargs: Any) -> Response:
        await self._gate.wait()
        return await super().generate(messages, **kwargs)


@dataclass
class _RuntimeStack:
    """单进程生命周期内的完整联调句柄（重启测试时按同一 SQLiteDatabase 重建新栈）。"""

    bus: EventBus
    registry: ToolRegistry
    records: TaskRecords
    manager: AgentManager
    delegation_core: DelegationCore
    coordinator: LeadCoordinator
    agent: Any
    llm: ScriptLlm
    task_events: List[TaskChangedPayload]
    report_events: List[GamePayload]
    clock: FakeClock
    llm_gate: asyncio.Event


async def _start_runtime_stack(
    *,
    db: SQLiteDatabase,
    server: FakeMaicraft,
    script: Any,
    clock: FakeClock,
    session_id: int,
    resumed: bool = False,
    with_tracker: bool = True,
    gate_llm: bool = False,
) -> _RuntimeStack:
    """用真实 SQLite game_work 仓储、EventBus、DelegationCore 与 LeadCoordinator 装配一套独立运行时。"""
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    records = TaskRecords(event_bus=bus, clock=clock.now_ms)
    tracker = TaskTracker(registry, records, poll_interval_ms=50) if with_tracker else None
    manager = AgentManager()
    manager.register(StreamerPlaceholder())
    delegation_core = DelegationCore(manager, records, event_bus=bus, clock=clock.now_ms)
    coordinator = LeadCoordinator(manager, event_bus=bus, clock=clock.now_ms)
    coordinator.bind_delegations(delegation_core)

    task_events: List[TaskChangedPayload] = []
    report_events: List[GamePayload] = []

    async def _on_task_changed(_name: str, payload: TaskChangedPayload, _src: str) -> None:
        task_events.append(payload)

    async def _on_game_report(_name: str, payload: GamePayload, _src: str) -> None:
        report_events.append(payload)

    bus.on(CoreEvents.TASK_CHANGED, _on_task_changed, model_class=TaskChangedPayload)
    bus.on(CoreEvents.GAME_REPORT, _on_game_report, model_class=GamePayload)

    llm_gate = asyncio.Event()
    if not gate_llm:
        llm_gate.set()
    llm = _GatedScriptLlm(script, gate=llm_gate)
    agent, _, _ = await make_minecraft_agent(
        server,
        registry=registry,
        bus=bus,
        llm=llm,
        tracker=tracker,
        live=False,
        mcp_client=type("_Client", (), {"connected": True})(),
        clock=lambda: clock.now_ms() / 1000.0,
        wall_clock_ms=clock.now_ms,
        work_repo=db.game_work,
        lead_coordinator=coordinator,
        lead_idle_wakeup_s=30.0,
        chat_flush_wait=lambda _ms: asyncio.sleep(0),
        config=offline_config(events_wait_ms=1000, commentary_guard_window_ms=0),
    )
    manager.register(agent)
    control_provider = build_agent_control_provider(
        manager,
        records,
        event_bus=bus,
        delegation_core=delegation_core,
        clock=clock.now_ms,
        lead_coordinator=coordinator,
    )
    registry.register_provider(control_provider)

    await bus.emit(
        CoreEvents.LIVE_STARTED,
        LiveStartedPayload(live_session_id=session_id, resumed=resumed),
        source="test",
    )
    await settle(bus)
    return _RuntimeStack(
        bus=bus,
        registry=registry,
        records=records,
        manager=manager,
        delegation_core=delegation_core,
        coordinator=coordinator,
        agent=agent,
        llm=llm,
        task_events=task_events,
        report_events=report_events,
        clock=clock,
        llm_gate=llm_gate,
    )


async def _stop_runtime_stack(stack: _RuntimeStack, *, session_id: int) -> None:
    """下播并停止当前运行时栈，确保所有持久化脏数据落盘。"""
    stack.llm_gate.set()
    await stack.bus.emit(
        CoreEvents.LIVE_ENDED,
        LiveEndedPayload(live_session_id=session_id, duration_ms=60_000),
        source="test",
    )
    await settle(stack.bus)
    await stack.agent.stop()
    await stack.delegation_core.stop()


async def _delegate_and_shelve_into_lead(
    stack: _RuntimeStack,
    *,
    instruction: str,
    server: FakeMaicraft,
) -> str:
    """模拟场115 真实路径：先识别当前世界 → 规划器委派 → 切入主控前由 shelve_for_lead 搁回待办。"""
    # 经公开 goal(list) 入口建立当前角色现场归属，确保 board/<scope> 与 interrupted 带上真实角色身份
    await stack.registry.invoke(
        ToolInvocation(
            tool_name="maicraft_goal",
            arguments={"operation": "list"},
            source="minecraft-react",
            invoking_agent="minecraft",
        )
    )
    res = await stack.registry.invoke(
        ToolInvocation(
            tool_name="framework_delegate",
            arguments={"instruction": instruction},
            source="planner-react",
            invoking_agent="streamer",
        )
    )
    assert res.success is True
    task_id = str(res.structured_content["task_id"])
    # 等委派进入批内执行，再切主控触发 shelve_for_lead
    await _wait_until(lambda: stack.agent.batch_active or bool(stack.records.get(task_id)))
    chosen = await stack.coordinator.request_game_lead(_LEAD_CTX, target="minecraft")
    assert chosen == "minecraft"
    assert stack.agent.in_lead_mode is True
    stack.llm_gate.set()
    server.enter_world("save-home", "生存周目")
    return task_id


def _find_tool_def(tools: List[Dict[str, Any]], name: str) -> Optional[Dict[str, Any]]:
    for tool in tools:
        if tool.get("name") == name:
            return tool
    return None


@pytest.mark.parametrize(
    ("settle_kind", "expected_status", "note"),
    [
        ("delegation_done", "succeeded", "已在自主游玩时把黑耳小怪画墙补完整"),
        ("delegation_cancel", "cancelled", "现场方案已调整，不再需要补这面墙"),
    ],
)
async def test_cross_session_zombie_self_settle_syncs_board_streamer_and_persistence(
    tmp_path: Path,
    settle_kind: str,
    expected_status: str,
    note: str,
) -> None:
    """场115 跨场僵尸委派完整闭环：搁下→下播→重启开播进主控→自行结单→待办消失且再次开播不复活。"""
    db = SQLiteDatabase(tmp_path / f"s115_{settle_kind}.sqlite3")
    await db.initialize()
    clock = FakeClock(1_700_000_000_000)

    # ---- 场次 1：委派在切入主控瞬间被搁回待办，未结单即下播 ----
    server1 = FakeMaicraft()
    server1.enter_world("save-home", "生存周目")
    stack1 = await _start_runtime_stack(
        db=db,
        server=server1,
        script=lambda _msgs: _resp("先观察现场"),
        clock=clock,
        session_id=114,
        gate_llm=True,
    )
    try:
        task_id = await _delegate_and_shelve_into_lead(
            stack1,
            instruction=_WALL_INSTRUCTION,
            server=server1,
        )
        await _wait_until(lambda: len(stack1.llm.seen) >= 1 and not stack1.agent.batch_active)
        board1 = read_board(stack1.records, "minecraft")
        assert board1.in_hand is None
        assert [item.task_id for item in board1.backlog] == [task_id]
        assert board1.backlog[0].shelved is True
    finally:
        await _stop_runtime_stack(stack1, session_id=114)

    # 确认下播落盘后，持久化中断清单与待办恢复清单均保留该条目
    persisted = GameWork(db.game_work)
    await persisted.restore()
    assert persisted.visit(_visit_payload(server1))
    assert [item["task_id"] for item in persisted.board()] == [task_id]
    assert [item["task_id"] for item in persisted.interrupted_records()] == [task_id]

    # ---- 场次 2：全新进程重启（同库）→ 进主控看见可读清单与收窄工具 → 按编号自行结单 ----
    clock.tick(60_000)
    server2 = FakeMaicraft()
    server2.enter_world("save-home", "生存周目")
    step_counter = {"n": 0}

    def _session2_script(messages: List[Dict[str, Any]]) -> Response:
        del messages
        step_counter["n"] += 1
        if step_counter["n"] == 1:
            # 同一轮先按编号结掉遗留委派，再写自己的待办：验证结单不提前中断本轮后续工具调用
            return _resp(
                calls=[
                    _call(
                        "minecraft_report",
                        {"kind": settle_kind, "task_id": task_id, "content": note},
                        "c_settle",
                    ),
                    _call(
                        "minecraft_todo",
                        {
                            "action": "write",
                            "todos": [{"content": "去矿洞找铁", "status": "in_progress"}],
                        },
                        "c_todo",
                    ),
                ]
            )
        return _resp("结单完成，按自己的待办继续")

    stack2 = await _start_runtime_stack(
        db=db,
        server=server2,
        script=_session2_script,
        clock=clock,
        session_id=115,
    )
    try:
        assert await stack2.coordinator.request_game_lead(_LEAD_CTX, target="minecraft") == "minecraft"
        await _wait_until(lambda: len(stack2.llm.seen) >= 2 and not stack2.agent.batch_active)
        await settle(stack2.bus)

        # 首步模型输入：可读遗留委派清单在场（含编号、去噪原话与处置口径），系统提示词含自主处置规则
        first_text = _texts(stack2.llm.seen[0])
        assert LEGACY_DELEGATIONS_NOTICE_PREFIX in first_text
        assert f"- {task_id}：把黑耳小怪画墙补完整" in first_text
        assert "delegation_done" in first_text and "delegation_cancel" in first_text
        assert "自主处置遗留委派" in str(stack2.llm.seen[0][0]["content"])

        # 首步工具定义：暴露收窄后的 minecraft_report（仅允许 delegation_done/delegation_cancel，必填 task_id）
        report_def_step1 = _find_tool_def(stack2.llm.tools_given[0], "minecraft_report")
        assert report_def_step1 is not None
        props1 = report_def_step1["parameters"]["properties"]
        assert props1["kind"]["enum"] == ["delegation_done", "delegation_cancel"]
        assert "task_id" in report_def_step1["parameters"]["required"]
        assert task_id in props1["task_id"]["description"]
        assert "framework_commentary" in report_def_step1["description"]

        # 验证结单结果：委派记录已落终态并移出、发出 TASK_CHANGED、零 GAME_REPORT、主播侧待办立即清空
        assert stack2.records.get(task_id) is None
        assert read_board(stack2.records, "minecraft").backlog == ()
        assert stack2.agent.delegation_settled_status(task_id) == expected_status
        terminal_events = [e for e in stack2.task_events if e.task_id == task_id and e.status == expected_status]
        assert len(terminal_events) == 1
        assert note in terminal_events[0].summary
        assert stack2.report_events == []
        assert stack2.agent.in_lead_mode is True

        # 同轮后续 minecraft_todo 未被截断，两者均返回成功回执
        tool_receipts = [m for m in stack2.llm.seen[1] if m.get("role") == "tool"]
        assert len(tool_receipts) == 2
        settle_receipt = json.loads(str(tool_receipts[0]["content"]))
        assert settle_receipt["settled"] is True
        assert settle_receipt["status"] == expected_status
        assert settle_receipt["remaining_task_ids"] == []
        assert "去矿洞找铁" in str(tool_receipts[1]["content"])

        # 第二步模型输入与工具定义：遗留清单消失、minecraft_report 重新隐藏
        second_user_text = _user_texts(stack2.llm.seen[1])
        assert LEGACY_DELEGATIONS_NOTICE_PREFIX not in second_user_text
        assert '"interrupted"' not in second_user_text
        assert _find_tool_def(stack2.llm.tools_given[1], "minecraft_report") is None
    finally:
        await _stop_runtime_stack(stack2, session_id=115)

    # ---- 场次 3：再次冷重启开播进主控，确认已结委派不再复活成僵尸 ----
    clock.tick(60_000)
    server3 = FakeMaicraft()
    server3.enter_world("save-home", "生存周目")
    stack3 = await _start_runtime_stack(
        db=db,
        server=server3,
        script=lambda _msgs: _resp("干净开局，暂无旧单"),
        clock=clock,
        session_id=116,
    )
    try:
        assert await stack3.coordinator.request_game_lead(_LEAD_CTX, target="minecraft") == "minecraft"
        await _wait_until(lambda: len(stack3.llm.seen) >= 1 and not stack3.agent.batch_active)
        await settle(stack3.bus)

        assert read_board(stack3.records, "minecraft").backlog == ()
        assert stack3.records.get(task_id) is None
        third_text = _texts(stack3.llm.seen[0])
        third_user_text = _user_texts(stack3.llm.seen[0])
        assert LEGACY_DELEGATIONS_NOTICE_PREFIX not in third_user_text
        assert task_id not in third_text
        assert _find_tool_def(stack3.llm.tools_given[0], "minecraft_report") is None
        assert stack3.agent.observation()["game_work"] == {}

        # 独立重读 SQLite game_work 表核实：board 与 interrupted 均已清空
        verifier = GameWork(db.game_work)
        await verifier.restore()
        assert verifier.visit(_visit_payload(server3))
        assert verifier.board() == []
        assert verifier.interrupted_records() == []
    finally:
        await _stop_runtime_stack(stack3, session_id=116)
        await db.close()


async def test_streamer_settle_guard_stays_intact_while_game_lead_has_legacy_delegation(tmp_path: Path) -> None:
    """主控态存在遗留委派时，主播侧 framework_task_settle 仍被主控态守卫拦截（不破坏主播侧隔离）。"""
    db = SQLiteDatabase(tmp_path / "guard.sqlite3")
    await db.initialize()
    clock = FakeClock(1_700_000_000_000)
    server = FakeMaicraft()
    server.enter_world("save-home", "生存周目")
    stack = await _start_runtime_stack(
        db=db,
        server=server,
        script=lambda _msgs: _resp("先看看"),
        clock=clock,
        session_id=200,
        gate_llm=True,
    )
    try:
        task_id = await _delegate_and_shelve_into_lead(
            stack,
            instruction=_WALL_INSTRUCTION,
            server=server,
        )
        await _wait_until(lambda: len(stack.llm.seen) >= 1 and not stack.agent.batch_active)

        blocked = await stack.registry.invoke(
            ToolInvocation(
                tool_name="framework_task_settle",
                arguments={"item": task_id, "outcome": "done"},
                source="planner-react",
                invoking_agent="streamer",
            )
        )
        assert blocked.success is False
        assert "自主主控" in str(blocked.error_message or blocked.structured_content)
        assert stack.records.get(task_id) is not None
    finally:
        await _stop_runtime_stack(stack, session_id=200)
        await db.close()


async def test_same_session_shelve_for_lead_visible_and_settleable_without_prior_live_end(tmp_path: Path) -> None:
    """同一场内切主控搁下（未经历下播写入 interrupted）同样可见并可自行结单，之后下播再开播不复活。"""
    db = SQLiteDatabase(tmp_path / "same_session.sqlite3")
    await db.initialize()
    clock = FakeClock(1_700_000_000_000)
    server = FakeMaicraft()
    server.enter_world("save-home", "生存周目")
    step = {"n": 0}

    def _script(_msgs: List[Dict[str, Any]]) -> Response:
        step["n"] += 1
        if step["n"] == 1:
            return _resp(
                calls=[
                    _call(
                        "minecraft_report",
                        {
                            "kind": "delegation_done",
                            "task_id": task_id_box["id"],
                            "content": "刚在主控态顺手做完了",
                        },
                        "c_same",
                    )
                ]
            )
        return _resp("完成")

    task_id_box: Dict[str, str] = {}
    stack1 = await _start_runtime_stack(
        db=db,
        server=server,
        script=_script,
        clock=clock,
        session_id=210,
        gate_llm=True,
    )
    try:
        task_id = await _delegate_and_shelve_into_lead(
            stack1,
            instruction=_WALL_INSTRUCTION,
            server=server,
        )
        task_id_box["id"] = task_id
        # 此时未经历下播，work.previous 里没有 interrupted，仍须凭 board / TaskRecords 呈现并允许结单
        assert stack1.agent.observation()["game_work"].get("interrupted") is None
        await _wait_until(lambda: len(stack1.llm.seen) >= 2 and not stack1.agent.batch_active)
        await settle(stack1.bus)

        assert f"- {task_id}：把黑耳小怪画墙补完整" in _texts(stack1.llm.seen[0])
        assert _find_tool_def(stack1.llm.tools_given[0], "minecraft_report") is not None
        assert stack1.records.get(task_id) is None
        assert read_board(stack1.records, "minecraft").backlog == ()
        assert stack1.agent.delegation_settled_status(task_id) == "succeeded"
        assert stack1.report_events == []
        assert LEGACY_DELEGATIONS_NOTICE_PREFIX not in _user_texts(stack1.llm.seen[1])
        assert _find_tool_def(stack1.llm.tools_given[1], "minecraft_report") is None
    finally:
        await _stop_runtime_stack(stack1, session_id=210)

    # 下一场冷重启：不会复活
    server2 = FakeMaicraft()
    server2.enter_world("save-home", "生存周目")
    stack2 = await _start_runtime_stack(
        db=db,
        server=server2,
        script=lambda _msgs: _resp("新场开始"),
        clock=clock,
        session_id=211,
    )
    try:
        assert await stack2.coordinator.request_game_lead(_LEAD_CTX, target="minecraft") == "minecraft"
        await _wait_until(lambda: len(stack2.llm.seen) >= 1 and not stack2.agent.batch_active)
        assert read_board(stack2.records, "minecraft").backlog == ()
        assert task_id_box["id"] not in _texts(stack2.llm.seen[0])
        assert _find_tool_def(stack2.llm.tools_given[0], "minecraft_report") is None
    finally:
        await _stop_runtime_stack(stack2, session_id=211)
        await db.close()


async def test_in_hand_delivery_and_escalation_paths_remain_intact_and_guarded(tmp_path: Path) -> None:
    """非主控态既有 delivery / escalation 路径不回归，且不能用遗留结单误结在手委派或普通排队待办。"""
    db = SQLiteDatabase(tmp_path / "in_hand.sqlite3")
    await db.initialize()
    clock = FakeClock(1_700_000_000_000)
    server = FakeMaicraft()
    server.enter_world("save-home", "生存周目")
    phase = {"step": 0}
    ids: Dict[str, str] = {}

    def _script(_msgs: List[Dict[str, Any]]) -> Response:
        phase["step"] += 1
        if phase["step"] == 1:
            # 尝试对当前在手委派走 delegation_done：必须被拒绝
            return _resp(
                calls=[
                    _call(
                        "minecraft_report",
                        {"kind": "delegation_done", "task_id": ids["in_hand"], "content": "想绕过门禁"},
                        "c_bypass",
                    ),
                    _call(
                        "minecraft_report",
                        {"kind": "delivery", "task_id": ids["in_hand"], "content": "误带 task_id"},
                        "c_bad_delivery",
                    ),
                ]
            )
        if phase["step"] == 2:
            # 正常 delivery（不带 task_id）：按既有路径发射 GAME_REPORT 并结单
            return _resp(
                calls=[
                    _call(
                        "minecraft_report",
                        {"kind": "delivery", "content": "木头砍够啦"},
                        "c_delivery",
                    )
                ]
            )
        if phase["step"] == 3:
            # 第二件在手委派走正常 escalation
            return _resp(
                calls=[
                    _call(
                        "minecraft_report",
                        {"kind": "escalation", "content": "找不到煤矿，需要定夺"},
                        "c_escalation",
                    )
                ]
            )
        return _resp("等待回复")

    stack = await _start_runtime_stack(
        db=db,
        server=server,
        script=_script,
        clock=clock,
        session_id=220,
    )
    try:
        res1 = await stack.registry.invoke(
            ToolInvocation(
                tool_name="framework_delegate",
                arguments={"instruction": "砍 5 块原木"},
                source="planner-react",
                invoking_agent="streamer",
            )
        )
        assert res1.success is True
        ids["in_hand"] = str(res1.structured_content["task_id"])
        # 排两件普通待办：第一件会在 in_hand 交付后自动送达，第二件留在普通待办队列里
        res2 = await stack.registry.invoke(
            ToolInvocation(
                tool_name="framework_delegate",
                arguments={"instruction": "补一下 fence"},
                source="planner-react",
                invoking_agent="streamer",
            )
        )
        assert res2.success is True and res2.structured_content["queued"] is True
        ids["backlog"] = str(res2.structured_content["task_id"])
        res3 = await stack.registry.invoke(
            ToolInvocation(
                tool_name="framework_delegate",
                arguments={"instruction": "修一下屋顶"},
                source="planner-react",
                invoking_agent="streamer",
            )
        )
        assert res3.success is True and res3.structured_content["queued"] is True
        ids["queued_extra"] = str(res3.structured_content["task_id"])

        await _wait_until(lambda: len(stack.report_events) >= 1 and not stack.agent.batch_active)
        await settle(stack.bus)

        # Step 1 两次错误调用均被拒，且未绕过门禁
        step2_receipts = [m for m in stack.llm.seen[1] if m.get("role") == "tool"]
        assert "当前在手执行的委派" in str(step2_receipts[0]["content"])
        assert "不接受 task_id" in str(step2_receipts[1]["content"])

        # 正常 delivery 已结掉第一件，并自动送达第二件待办，随后 escalation 正常挂起
        assert stack.agent.delegation_settled_status(ids["in_hand"]) == "succeeded"
        assert len(stack.report_events) == 2
        assert stack.report_events[0].report_kind == "delivery"
        assert stack.report_events[1].report_kind == "escalation"
        assert stack.records.get(ids["backlog"]).status == "waiting_for_decision"

        # 普通排队待办在非主控态也不能被按遗留委派结掉（由主播待办队列管理）
        backlog_reject = await stack.registry.invoke(
            ToolInvocation(
                tool_name="minecraft_report",
                arguments={"kind": "delegation_done", "task_id": ids["queued_extra"], "content": "误结普通待办"},
                source="minecraft-react",
                invoking_agent="minecraft",
            )
        )
        assert backlog_reject.structured_content["success"] is False
        assert "主播待办队列" in backlog_reject.structured_content["error"]
        assert stack.records.get(ids["queued_extra"]) is not None
        assert stack.records.get(ids["queued_extra"]).status == "queued"
    finally:
        await _stop_runtime_stack(stack, session_id=220)
        await db.close()


@pytest.mark.parametrize(
    ("bad_kind", "bad_task_id", "bad_content", "expected_error"),
    [
        ("delegation_done", "", "说明", "需要 task_id"),
        ("delegation_cancel", "   ", "说明", "需要 task_id"),
        ("delegation_done", "deleg_missing", "说明", "找不到编号"),
        ("delegation_done", "deleg_missing", "   ", "需要 content"),
        ("delivery", "", "主控态误调交付", "framework_commentary"),
        ("escalation", "", "主控态误调请示", "framework_commentary"),
    ],
)
async def test_legacy_settle_and_lead_report_boundary_rejections(
    bad_kind: str,
    bad_task_id: str,
    bad_content: str,
    expected_error: str,
) -> None:
    """边界校验：缺参、未知编号、空白说明、以及主控态借有遗留单时误调 delivery/escalation 均被拒绝且不发 game.report。"""
    server = FakeMaicraft()
    server.enter_world("save-home", "生存周目")
    clock = FakeClock(1_700_000_000_000)
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    records = TaskRecords(event_bus=bus, clock=clock.now_ms)
    tracker = TaskTracker(registry, records, poll_interval_ms=50)
    manager = AgentManager()
    manager.register(StreamerPlaceholder())
    delegation_core = DelegationCore(manager, records, event_bus=bus, clock=clock.now_ms)
    coordinator = LeadCoordinator(manager, event_bus=bus, clock=clock.now_ms)
    coordinator.bind_delegations(delegation_core)

    report_events: List[GamePayload] = []

    async def _on_report(_n: str, p: GamePayload, _s: str) -> None:
        report_events.append(p)

    bus.on(CoreEvents.GAME_REPORT, _on_report, model_class=GamePayload)

    # 预先在 records 放一条待办以触发主控态暴露 minecraft_report（同时测主控态 delivery 仍被兜底拒绝）
    records.register(
        task_id="deleg_real_1",
        provider="framework",
        tool="framework_delegate",
        initiator="streamer",
        executor="minecraft",
        source="agent",
        status="queued",
        snapshot={"instruction": "补墙", "shelved_at_ms": 1000},
    )
    records.register(
        task_id="maicraft:save-home:99",
        provider="maicraft",
        tool="maicraft_execute",
        initiator="minecraft",
        executor="maicraft",
        source="provider",
        status="running",
    )
    records.register(
        task_id="deleg_other_agent",
        provider="framework",
        tool="framework_delegate",
        initiator="streamer",
        executor="text_adv",
        source="agent",
        status="queued",
    )
    # 用门闸模型阻止自动 worker 消费，仅测试主控态下工具直调路径
    gate = asyncio.Event()
    agent, _, _ = await make_minecraft_agent(
        server,
        llm=_GatedScriptLlm(lambda _m: _resp("待命"), gate=gate),
        registry=registry,
        bus=bus,
        tracker=tracker,
        live=True,
        mcp_client=type("_Client", (), {"connected": True})(),
        clock=lambda: clock.now_ms() / 1000.0,
        wall_clock_ms=clock.now_ms,
        lead_coordinator=coordinator,
        chat_flush_wait=lambda _ms: asyncio.sleep(0),
        config=offline_config(events_wait_ms=1000, commentary_guard_window_ms=0),
    )
    manager.register(agent)
    try:
        assert await coordinator.request_game_lead(_LEAD_CTX, target="minecraft") == "minecraft"
        await settle(bus)

        args: Dict[str, Any] = {"kind": bad_kind, "content": bad_content}
        if bad_task_id or bad_kind in ("delegation_done", "delegation_cancel"):
            args["task_id"] = bad_task_id
        res = await registry.invoke(
            ToolInvocation(
                tool_name="minecraft_report",
                arguments=args,
                source="minecraft-react",
                invoking_agent="minecraft",
            )
        )
        await settle(bus)
        assert res.structured_content["success"] is False
        assert expected_error.strip() in str(res.structured_content["error"])
        assert report_events == []
        # 合法遗留单未被误动
        assert records.get("deleg_real_1") is not None
    finally:
        gate.set()
        await agent.stop()
        await delegation_core.stop()

    # 子目标编号与异己 Agent 委派同样被拒
    assert agent.delegation_settled_status("maicraft:save-home:99") is None


async def test_provider_and_other_agent_task_ids_are_rejected_as_legacy_delegations() -> None:
    """子目标编号与其他 Agent 委派编号均不可通过 minecraft_report 结掉。"""
    server = FakeMaicraft()
    server.enter_world("save-home", "生存周目")
    clock = FakeClock(1_700_000_000_000)
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    records = TaskRecords(event_bus=bus, clock=clock.now_ms)
    tracker = TaskTracker(registry, records, poll_interval_ms=50)
    manager = AgentManager()
    manager.register(StreamerPlaceholder())
    delegation_core = DelegationCore(manager, records, event_bus=bus, clock=clock.now_ms)
    coordinator = LeadCoordinator(manager, event_bus=bus, clock=clock.now_ms)
    coordinator.bind_delegations(delegation_core)

    records.register(
        task_id="maicraft:save-home:99",
        provider="maicraft",
        tool="maicraft_execute",
        initiator="minecraft",
        executor="maicraft",
        source="provider",
        status="running",
    )
    records.register(
        task_id="deleg_other_agent",
        provider="framework",
        tool="framework_delegate",
        initiator="streamer",
        executor="text_adv",
        source="agent",
        status="queued",
    )
    agent, _, _ = await make_minecraft_agent(
        server,
        script=lambda _m: _resp("待命"),
        registry=registry,
        bus=bus,
        tracker=tracker,
        live=True,
        mcp_client=type("_Client", (), {"connected": True})(),
        clock=lambda: clock.now_ms() / 1000.0,
        wall_clock_ms=clock.now_ms,
        lead_coordinator=coordinator,
        chat_flush_wait=lambda _ms: asyncio.sleep(0),
        config=offline_config(events_wait_ms=1000, commentary_guard_window_ms=0),
    )
    manager.register(agent)
    try:
        r_provider = await registry.invoke(
            ToolInvocation(
                tool_name="minecraft_report",
                arguments={"kind": "delegation_done", "task_id": "maicraft:save-home:99", "content": "误结子目标"},
                source="minecraft-react",
                invoking_agent="minecraft",
            )
        )
        assert r_provider.structured_content["success"] is False
        assert "子目标" in r_provider.structured_content["error"]
        assert records.get("maicraft:save-home:99") is not None

        r_other = await registry.invoke(
            ToolInvocation(
                tool_name="minecraft_report",
                arguments={"kind": "delegation_cancel", "task_id": "deleg_other_agent", "content": "误结他方"},
                source="minecraft-react",
                invoking_agent="minecraft",
            )
        )
        assert r_other.structured_content["success"] is False
        assert "不属于当前游戏 Agent" in r_other.structured_content["error"]
        assert records.get("deleg_other_agent") is not None
    finally:
        await agent.stop()
        await delegation_core.stop()


async def test_lead_settle_without_task_tracker_clears_persisted_interrupted(tmp_path: Path) -> None:
    """无 task_tracker 降级装配：存在持久化 interrupted 记录时，主控侧仍可见并结单清库，重启不复活。"""
    db = SQLiteDatabase(tmp_path / "no_tracker.sqlite3")
    await db.initialize()
    clock = FakeClock(1_700_000_000_000)
    server1 = FakeMaicraft()
    server1.enter_world("save-home", "生存周目")
    visit1 = _visit_payload(server1)

    # 预先写入一条仅存在 game_work interrupted 键里的遗留委派
    seed_work = GameWork(db.game_work)
    assert seed_work.visit(visit1)
    seed_work.interrupt(
        [
            {
                "task_id": "deleg_degraded_1",
                "instruction": "把门口的坑填平",
                "status": "queued",
                "progress": [],
                "shelved_progress": "",
            }
        ]
    )
    assert await seed_work.flush()

    step = {"n": 0}

    def _script(_msgs: List[Dict[str, Any]]) -> Response:
        step["n"] += 1
        if step["n"] == 1:
            return _resp(
                calls=[
                    _call(
                        "minecraft_report",
                        {
                            "kind": "delegation_cancel",
                            "task_id": "deleg_degraded_1",
                            "content": "门口已经平整，不再需要填坑",
                        },
                        "c_deg",
                    )
                ]
            )
        return _resp("完成")

    stack1 = await _start_runtime_stack(
        db=db,
        server=server1,
        script=_script,
        clock=clock,
        session_id=230,
        with_tracker=False,
    )
    try:
        assert await stack1.coordinator.request_game_lead(_LEAD_CTX, target="minecraft") == "minecraft"
        await _wait_until(lambda: len(stack1.llm.seen) >= 2 and not stack1.agent.batch_active)
        await settle(stack1.bus)

        assert "- deleg_degraded_1：把门口的坑填平" in _texts(stack1.llm.seen[0])
        assert _find_tool_def(stack1.llm.tools_given[0], "minecraft_report") is not None
        assert stack1.agent.delegation_settled_status("deleg_degraded_1") == "cancelled"
        assert LEGACY_DELEGATIONS_NOTICE_PREFIX not in _user_texts(stack1.llm.seen[1])
        assert _find_tool_def(stack1.llm.tools_given[1], "minecraft_report") is None
        assert stack1.report_events == []
    finally:
        await _stop_runtime_stack(stack1, session_id=230)

    # 冷重启核实持久化 interrupted 已删除
    server2 = FakeMaicraft()
    server2.enter_world("save-home", "生存周目")
    stack2 = await _start_runtime_stack(
        db=db,
        server=server2,
        script=lambda _msgs: _resp("干净"),
        clock=clock,
        session_id=231,
        with_tracker=False,
    )
    try:
        assert await stack2.coordinator.request_game_lead(_LEAD_CTX, target="minecraft") == "minecraft"
        await _wait_until(lambda: len(stack2.llm.seen) >= 1 and not stack2.agent.batch_active)
        assert "deleg_degraded_1" not in _texts(stack2.llm.seen[0])
        assert _find_tool_def(stack2.llm.tools_given[0], "minecraft_report") is None
        assert stack2.agent.observation()["game_work"] == {}
    finally:
        await _stop_runtime_stack(stack2, session_id=231)
        await db.close()


async def test_partial_and_duplicate_settle_with_multiple_legacy_delegations() -> None:
    """多条遗留委派并存时：结掉第一条仅移除第一条并返回剩余编号，重复结单被拒，结完最后一条后工具重新隐藏。"""
    server = FakeMaicraft()
    server.enter_world("save-home", "生存周目")
    clock = FakeClock(1_700_000_000_000)
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    records = TaskRecords(event_bus=bus, clock=clock.now_ms)
    tracker = TaskTracker(registry, records, poll_interval_ms=50)
    manager = AgentManager()
    manager.register(StreamerPlaceholder())
    delegation_core = DelegationCore(manager, records, event_bus=bus, clock=clock.now_ms)
    coordinator = LeadCoordinator(manager, event_bus=bus, clock=clock.now_ms)
    coordinator.bind_delegations(delegation_core)

    for tid, text in (("deleg_m1", "补画墙"), ("deleg_m2", "补门口火把")):
        records.register(
            task_id=tid,
            provider="framework",
            tool="framework_delegate",
            initiator="streamer",
            executor="minecraft",
            source="agent",
            status="queued",
            snapshot={"instruction": text, "shelved_at_ms": 1000},
        )

    step = {"n": 0}

    def _script(_msgs: List[Dict[str, Any]]) -> Response:
        step["n"] += 1
        if step["n"] == 1:
            return _resp(
                calls=[
                    _call(
                        "minecraft_report",
                        {"kind": "delegation_done", "task_id": "deleg_m1", "content": "画墙已完成"},
                        "c1",
                    ),
                    _call(
                        "minecraft_report",
                        {"kind": "delegation_done", "task_id": "deleg_m1", "content": "重复结单"},
                        "c1_dup",
                    ),
                ]
            )
        if step["n"] == 2:
            return _resp(
                calls=[
                    _call(
                        "minecraft_report",
                        {"kind": "delegation_cancel", "task_id": "deleg_m2", "content": "火把已不需要"},
                        "c2",
                    )
                ]
            )
        return _resp("全部清理完毕")

    agent, llm, _ = await make_minecraft_agent(
        server,
        script=_script,
        registry=registry,
        bus=bus,
        tracker=tracker,
        live=True,
        mcp_client=type("_Client", (), {"connected": True})(),
        clock=lambda: clock.now_ms() / 1000.0,
        wall_clock_ms=clock.now_ms,
        lead_coordinator=coordinator,
        chat_flush_wait=lambda _ms: asyncio.sleep(0),
        config=offline_config(events_wait_ms=1000, commentary_guard_window_ms=0),
    )
    manager.register(agent)
    try:
        assert await coordinator.request_game_lead(_LEAD_CTX, target="minecraft") == "minecraft"
        await _wait_until(lambda: len(llm.seen) >= 3 and not agent.batch_active)
        await settle(bus)

        # Step 1 后：deleg_m1 结为 succeeded，重复调用被拒，deleg_m2 仍留在清单与工具定义里
        step2_tools = [m for m in llm.seen[1] if m.get("role") == "tool"]
        first_receipt = json.loads(str(step2_tools[0]["content"]))
        dup_receipt = json.loads(str(step2_tools[1]["content"]))
        assert first_receipt["settled"] is True
        assert first_receipt["remaining_task_ids"] == ["deleg_m2"]
        assert dup_receipt["success"] is False
        assert "已终态（succeeded）" in dup_receipt["error"]
        step2_user = _user_texts(llm.seen[1])
        assert "deleg_m2" in step2_user
        assert "deleg_m1" not in step2_user
        m1_def = _find_tool_def(llm.tools_given[1], "minecraft_report")
        assert m1_def is not None and "deleg_m2" in m1_def["parameters"]["properties"]["task_id"]["description"]

        # Step 2 后：deleg_m2 结为 cancelled，剩余为空，Step 3 工具列表重新隐藏 minecraft_report
        assert agent.delegation_settled_status("deleg_m1") == "succeeded"
        assert agent.delegation_settled_status("deleg_m2") == "cancelled"
        assert read_board(records, "minecraft").backlog == ()
        assert LEGACY_DELEGATIONS_NOTICE_PREFIX not in _user_texts(llm.seen[2])
        assert _find_tool_def(llm.tools_given[2], "minecraft_report") is None
    finally:
        await agent.stop()
        await delegation_core.stop()
