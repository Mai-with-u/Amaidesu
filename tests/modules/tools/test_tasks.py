"""异步任务基建：记录表写入规则（幂等/静默迁移/回退忽略/终态粘滞）、跟踪循环单步、订阅起停、节拍配置、事件载荷"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.tasks import TaskChangedPayload
from src.modules.tools.models import ToolExecutionResult, ToolInvocation, ToolSpec
from src.modules.tools.provider import BaseToolProvider
from src.modules.tools.registry import ToolRegistry
from src.modules.tools.tasks import TERMINAL_TASK_STATES, TaskRecords, TaskTracker, resolve_tasks_config


class FakeReceiptProvider(BaseToolProvider):
    """回执型工具替身：query_task 按 states 队列应答；订阅/退订可断言。"""

    def __init__(self, states: List[Dict[str, Any]] | None = None) -> None:
        self.name = "game"
        self._states = list(states or [])
        self.subscribed: List[str] = []
        self.unsubscribed: List[str] = []

    def list_tools(self):
        return [ToolSpec(name="execute", description="受理型执行", kind="sync", provider="game")]

    async def invoke(self, invocation: ToolInvocation) -> ToolExecutionResult:
        return ToolExecutionResult(
            tool_name=invocation.tool_name, success=True, structured_content={"accepted": True, "task_id": "task-1"}
        )

    async def query_task(self, task_id: str):
        if not self._states:
            return None
        item = self._states.pop(0)
        return {"status": item.get("status"), "snapshot": item.get("snapshot", {}), "summary": item.get("summary", "")}

    def subscribe_task_notifications(self, callback) -> Any:
        self.subscribed.append("sub")
        return lambda: self.unsubscribed.append("unsub")


def _setup(states: List[Dict[str, Any]] | None = None):
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    provider = FakeReceiptProvider(states)
    registry.register_provider(provider)
    records = TaskRecords(event_bus=bus)
    return records, TaskTracker(registry, records, poll_interval_ms=10), bus, provider


def _registered_records(task_id: str, **kwargs) -> TaskRecords:
    records = TaskRecords()
    records.register(
        task_id=task_id,
        provider="game",
        tool="game_execute",
        initiator="minecraft",
        executor="game",
        source="provider",
        **kwargs,
    )
    return records


async def _drain() -> None:
    """等 fire-and-forget 的 task.changed 派发链跑完。

    固定时长 sleep 会与派发链竞态；以「挂起任务集合清空」为确定性完成信号，
    但全量套件下前序测试可能在共享循环上留下永不完成的任务，故配 2 秒总时限兜底。
    """
    deadline = asyncio.get_running_loop().time() + 2.0
    while True:
        pending = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
        remaining = deadline - asyncio.get_running_loop().time()
        if not pending or remaining <= 0:
            return
        await asyncio.wait(pending, timeout=min(remaining, 0.5))


async def test_state_transitions_drive_events_idempotently_and_remove_on_terminal() -> None:
    records, tracker, bus, _ = _setup(
        states=[
            {"status": "running"},  # accepted→running 组内迁移：静默
            {"status": "running"},  # 同状态：幂等
            {"status": "waiting_for_decision"},  # 决策点：唤醒级 → 事件 1
            {"status": "succeeded", "snapshot": {"done": True}},  # 终态 → 事件 2 + 移除
        ]
    )
    received: List[TaskChangedPayload] = []

    async def on_change(name: str, payload: TaskChangedPayload, source: str) -> None:
        received.append(payload)

    bus.on(CoreEvents.TASK_CHANGED, on_change, TaskChangedPayload)
    tracker.track(task_id="t1", provider="game", tool="game_execute", initiator="minecraft")
    for _ in range(4):
        await tracker.step()
    await _drain()

    # 受理先播报一条起点（区间与时长靠它），组内迁移静默、同状态幂等，终态一条
    assert [p.status for p in received] == ["accepted", "waiting_for_decision", "succeeded"]
    assert "t1" not in records
    final = received[-1]
    assert final.snapshot == {"done": True} and (final.initiator, final.executor) == ("minecraft", "game")
    assert final.source == "provider"  # 事件带事实源归属，只读观察者据此推导任务归属


async def test_register_broadcasts_accepted_for_both_sources() -> None:
    """两种来源的登记都广播一次 accepted：委派型的起点是"派活"，provider 型的就是这次工具调用开始。"""
    bus = EventBus()
    sent: List[TaskChangedPayload] = []

    async def on_change(name: str, payload: TaskChangedPayload, source: str) -> None:
        sent.append(payload)

    bus.on(CoreEvents.TASK_CHANGED, on_change, TaskChangedPayload)
    records = TaskRecords(event_bus=bus)
    records.register(
        task_id="deleg_1",
        provider="framework",
        tool="framework_delegate",
        initiator="streamer",
        executor="minecraft",
        source="agent",
        snapshot={"instruction": "盖房子"},
    )
    records.register(
        task_id="maicraft-goal-1",
        provider="maicraft",
        tool="goal",
        initiator="minecraft",
        executor="maicraft",
        source="provider",
    )
    await _drain()
    await bus.wait_until_drained()

    assert [(payload.task_id, payload.status, payload.source) for payload in sent] == [
        ("deleg_1", "accepted", "agent"),
        ("maicraft-goal-1", "accepted", "provider"),
    ]
    assert sent[0].snapshot == {"instruction": "盖房子"} and sent[0].summary == "已受理"


def test_records_write_rules_terminal_sticky_quiet_group_and_no_regression() -> None:
    records = _registered_records("t")
    assert records.update("t", "running", snapshot={"phase": 1}) is None  # accepted<->running 组内迁移静默
    record = records.get("t")
    assert (record.status, record.snapshot) == ("running", {"phase": 1})  # 但状态与快照照常记录

    assert records.update("t", "waiting_for_decision") is not None  # 进入决策点发事件
    assert records.update("t", "accepted") is None  # 决策点不可回退为受理
    assert records.get("t").status == "waiting_for_decision"

    first = records.update("t", "succeeded")
    assert first is not None and first.status == "succeeded" and "t" not in records
    assert records.update("t", "running") is None  # 终态粘滞：移除后写入按未知任务忽略


def test_terminal_provider_outcome_carries_last_step_output() -> None:
    """终态回执带最后一步产出：``result.changes`` 末条（物品条目拼 what×count、文本条目照抄）；
    快照没有产出形状时为空串——泛化摘要（"按顺序做完了全部 N 步"）之外有了实物凭据。"""
    records = _registered_records("t1")
    records.update(
        "t1",
        "succeeded",
        snapshot={
            "purpose": "收集橡木",
            "result": {
                "status": "done",
                "summary": "按顺序做完了全部 2 步",
                "changes": [{"kind": "item_gained", "what": "minecraft:oak_log", "count": 5}],
            },
        },
        summary="按顺序做完了全部 2 步",
    )
    outcome = records.recent_provider_outcomes()[-1]
    assert (outcome.purpose, outcome.summary) == ("收集橡木", "按顺序做完了全部 2 步")
    assert outcome.last_output == "minecraft:oak_log×5"

    single = _registered_records("t2")
    single.update("t2", "succeeded", snapshot={"result": {"changes": ["木头 +1"]}}, summary="到手")
    assert single.recent_provider_outcomes()[-1].last_output == "木头 +1"

    empty = _registered_records("t3")
    empty.update("t3", "failed", snapshot={"purpose": "去找羊"}, summary="这一片没有找到羊")
    assert empty.recent_provider_outcomes()[-1].last_output == ""


def test_same_status_snapshot_change_refreshes_stall_clock_only_when_content_changes() -> None:
    records = _registered_records("t", status="running", snapshot={"progress": 1})
    before = records.get("t").updated_at_ms
    assert records.update("t", "running", snapshot={"progress": 1}) is None
    assert records.get("t").updated_at_ms == before  # 原样重复不刷新停滞计时
    assert records.update("t", "running", snapshot={"progress": 2}) is None  # 内容变化刷新计时但不发事件
    record = records.get("t")
    assert record.snapshot == {"progress": 2} and record.updated_at_ms >= before


def test_annotation_merges_into_snapshot_without_counting_as_progress() -> None:
    """旁注（执行 Agent 最近说的一句）合并进快照，不刷新停滞计时：每步推理都算进展的话，原地打转时告警永远不响。"""
    records = _registered_records("t", status="running", snapshot={"progress": 1})
    before = records.get("t").updated_at_ms

    assert records.annotate("t", {"latest_reply": "门框差一格木板", "latest_reply_at_ms": 5}) is True

    record = records.get("t")
    assert record.snapshot == {"progress": 1, "latest_reply": "门框差一格木板", "latest_reply_at_ms": 5}
    assert record.updated_at_ms == before
    assert records.annotate("gone", {"latest_reply": "x"}) is False, "未知或已终态移除的任务不写"


async def test_subscription_follows_task_lifetime_and_notify_wakes_step_without_poll() -> None:
    _, tracker, _, provider = _setup(states=[{"status": "succeeded"}])
    assert provider.subscribed == []  # 无任务不订阅
    tracker.track(task_id="t4", provider="game", tool="game_execute", initiator="minecraft")
    assert len(provider.subscribed) == 1
    await tracker.step()  # 终态 → 移除 + 退订
    assert len(provider.unsubscribed) == 1

    records, woken, _, _ = _setup(states=[{"status": "running"}])
    woken.track(task_id="t5", provider="game", tool="game_execute", initiator="minecraft")
    woken._wakeup.clear()  # 模拟登记与通知分离
    woken.start()
    try:
        woken.notify("t5")  # 通知举旗，循环提前核实，不依赖周期节拍
        await _drain()
        assert records.get("t5").status == "running"
    finally:
        await woken.stop()


def test_resolve_tasks_config_fills_defaults_per_key() -> None:
    assert resolve_tasks_config({"tasks": {"poll_interval_ms": 500, "wait_timeout_ms": 60000}}) == (500, 60000, 3)
    assert resolve_tasks_config({"tasks": {"poll_interval_ms": 1500}}) == (
        1500,
        1_800_000,
        3,
    )  # 只给一项，其余回落默认
    assert resolve_tasks_config(None) == (2000, 1_800_000, 3)
    # 决断兜底阈值可配：排队/等定夺的委派第 N 次告警仍无决断即自动撤单
    assert resolve_tasks_config({"tasks": {"stall_auto_cancel_alerts": 5}}) == (2000, 1_800_000, 5)


def test_task_changed_event_constant_payload_shape_and_terminal_vocabulary() -> None:
    assert CoreEvents.TASK_CHANGED == "task.changed" and "task.changed" in CoreEvents.get_all_events()
    data = TaskChangedPayload(
        task_id="t-1", status="running", initiator="streamer", executor="minecraft", snapshot={"inner_task_id": "m-7"}
    ).model_dump()
    assert (data["task_id"], data["status"], data["initiator"], data["executor"]) == (
        "t-1",
        "running",
        "streamer",
        "minecraft",
    )
    assert data["source"] == "" and data["snapshot"] == {"inner_task_id": "m-7"}  # 嵌套委派快照带内层任务号
    assert TERMINAL_TASK_STATES == frozenset(
        {"succeeded", "closed_by_initiator", "failed", "cancelled", "timeout", "undelivered"}
    )
