"""委派记录直测：批内追踪清单与记录写入的生命周期，不建 Agent、不连游戏。

覆盖：受理入批 → mark_running 归拢、批终态清空、挂起保留、撤单出批、
未受理拒收直写、下播中断（按执行者过滤 + 清单清空）、无任务基建
降级（清单保持为空、写入口全部 no-op）、finished_ids 只读视图。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from src.agents.minecraft.delegation_records import DelegationRecords
from src.modules.tools.tasks import TaskRecords


class _FakeRecord:
    def __init__(
        self, source: str, executor: str, status: str = "running", snapshot: Optional[Dict[str, Any]] = None
    ) -> None:
        self.source = source
        self.executor = executor
        self.status = status
        self.snapshot = snapshot or {}


class _FakeTaskRecords:
    """框架任务记录替身：记录 update 调用；active_task_ids/get 按登记表返回。"""

    def __init__(self) -> None:
        self.updates: List[Dict[str, Any]] = []
        self.active: Dict[str, _FakeRecord] = {}

    def update(self, task_id: str, status: str, **kwargs: Any) -> bool:
        self.updates.append({"task_id": task_id, "status": status, **kwargs})
        return True

    def active_task_ids(self) -> List[str]:
        return list(self.active)

    def get(self, task_id: str) -> Optional[_FakeRecord]:
        return self.active.get(task_id)


class _FakeTracker:
    def __init__(self, records: _FakeTaskRecords) -> None:
        self.task_records = records


def _book(records: Optional[_FakeTaskRecords] = None) -> DelegationRecords:
    tracker = _FakeTracker(records) if records is not None else None
    return DelegationRecords(task_tracker=tracker, agent_name="minecraft")


def test_reply_is_noted_on_running_delegations_without_counting_as_progress() -> None:
    """这一步说的话记成名下在跑的委派的旁注（最近一句盖掉上一句、带时刻），不刷新进展计时；
    还没开跑的、空话不记；没接任务基建时什么都不做。"""
    records = TaskRecords()
    for task_id in ("d-1", "d-2"):
        records.register(
            task_id=task_id,
            provider="framework",
            tool="framework_delegate",
            initiator="streamer",
            executor="minecraft",
            source="agent",
            snapshot={"instruction": "把门装上"},
        )
    book = DelegationRecords(task_tracker=SimpleNamespace(task_records=records), agent_name="minecraft")
    book.absorb("d-1")
    book.mark_running()
    book.absorb("d-2")
    before = records.get("d-1").updated_at_ms

    book.note_reply("先补木板", 100)
    book.note_reply("  门框左边差一格木板 ", 200)
    book.note_reply("   ", 300)

    record = records.get("d-1")
    assert record.snapshot == {
        "instruction": "把门装上",
        "latest_reply": "门框左边差一格木板",
        "latest_reply_at_ms": 200,
    }
    assert record.updated_at_ms == before
    assert "latest_reply" not in records.get("d-2").snapshot, "还没开跑的委派不记"
    _book().note_reply("没接任务基建", 1)


def test_absorb_then_mark_running_writes_running_and_tracks_for_finish() -> None:
    """受理 → 批次开跑：写 running（两种措辞：新开始与恢复）并入终态追踪清单。"""
    records = _FakeTaskRecords()
    book = _book(records)

    book.absorb("d-1")
    book.absorb("d-2")
    assert records.updates == [], "absorb 只登记清单，不写记录"
    assert book.finished_ids == ()

    book.mark_running()
    assert [(u["task_id"], u["status"], u["summary"]) for u in records.updates] == [
        ("d-1", "running", "执行 Agent 已开始处理"),
        ("d-2", "running", "执行 Agent 已开始处理"),
    ]
    assert book.finished_ids == ("d-1", "d-2")


def test_mark_running_resumes_held_tasks_from_previous_batch() -> None:
    """挂起保留的清单在下一批 mark_running 时重写 running（主播回话续做）。"""
    records = _FakeTaskRecords()
    book = _book(records)
    book.absorb("d-1")
    book.mark_running()
    book.hold("escalation: 等主播")
    records.updates.clear()

    book.mark_running()
    assert [(u["task_id"], u["status"], u["summary"]) for u in records.updates] == [
        ("d-1", "running", "执行 Agent 已恢复原任务")
    ]


def test_finish_writes_terminal_status_and_clears_tracking() -> None:
    records = _FakeTaskRecords()
    book = _book(records)
    book.absorb("d-1")
    book.mark_running()

    book.finish("succeeded", summary="delivery: 做完了")
    assert records.updates[-1] == {
        "task_id": "d-1",
        "status": "succeeded",
        "summary": "delivery: 做完了",
    }
    assert book.finished_ids == ()
    book.finish("succeeded", summary="再交付一次")  # 清空后是 no-op
    assert len(records.updates) == 2


def test_hold_keeps_tracking_and_writes_waiting_snapshot() -> None:
    records = _FakeTaskRecords()
    book = _book(records)
    book.absorb("d-1")
    book.mark_running()
    records.updates.clear()

    book.hold("escalation: 缺木头")
    assert records.updates == [
        {
            "task_id": "d-1",
            "status": "waiting_for_decision",
            "summary": "escalation: 缺木头",
            "snapshot": {"waiting_for_instruction": True, "reason": "escalation: 缺木头"},
        }
    ]
    assert book.finished_ids == ("d-1",), "挂起保留清单，批重启时重写 running"


def test_hold_merges_snapshot_and_keeps_instruction() -> None:
    """待定夺快照在既有快照上合并：受理时写入的 instruction 摘要不被冲掉。"""
    records = _FakeTaskRecords()
    book = _book(records)
    book.absorb("d-1")
    book.mark_running()
    records.active["d-1"] = _FakeRecord(source="agent", executor="minecraft")
    records.active["d-1"].snapshot = {"instruction": "建一座木头房子"}
    records.updates.clear()

    book.hold("escalation: 等主播定夺")
    snapshot = records.updates[-1]["snapshot"]
    assert snapshot == {
        "instruction": "建一座木头房子",
        "waiting_for_instruction": True,
        "reason": "escalation: 等主播定夺",
    }


def test_hold_without_records_record_does_not_raise() -> None:
    """记录已不在（终态移除）时挂起不炸：按空快照起底只写本次标记。"""
    records = _FakeTaskRecords()  # active 为空，get 返回 None
    book = _book(records)
    book.absorb("d-1")
    book.mark_running()
    records.updates.clear()

    book.hold("escalation: 等主播")
    assert records.updates[-1]["snapshot"] == {
        "waiting_for_instruction": True,
        "reason": "escalation: 等主播",
    }


def test_cancel_removes_from_tracking_and_writes_cancelled() -> None:
    records = _FakeTaskRecords()
    book = _book(records)
    book.absorb("d-1")
    book.mark_running()
    book.absorb("d-2")  # 本批新吸收、还没标 running
    records.updates.clear()

    assert book.cancel("d-1", summary="被取消（source=planner）") is True
    assert book.cancel("d-2", summary="被取消（source=planner）") is True
    assert book.cancel("d-1", summary="再撤") is False, "不在追踪清单返回 False"
    assert [(u["task_id"], u["status"]) for u in records.updates] == [
        ("d-1", "cancelled"),
        ("d-2", "cancelled"),
    ]
    assert book.finished_ids == ()


def test_reject_writes_cancelled_without_tracking() -> None:
    """未受理拒收（收工态 / 排队中被撤）：记录直写，不进追踪清单。"""
    records = _FakeTaskRecords()
    book = _book(records)

    book.reject("d-9", summary="收工态拒收（下播即收工）")
    assert records.updates == [{"task_id": "d-9", "status": "cancelled", "summary": "收工态拒收（下播即收工）"}]
    assert book.finished_ids == ()
    assert book.cancel("d-9", summary="x") is False, "拒收过的任务不在追踪清单"


def test_suspend_retains_own_agent_tasks_and_clears_lists() -> None:
    records = _FakeTaskRecords()
    records.active["d-1"] = _FakeRecord(source="agent", executor="minecraft", status="running")
    records.active["d-q-fresh"] = _FakeRecord(source="agent", executor="minecraft", status="queued")
    records.active["d-q-shelved"] = _FakeRecord(
        source="agent",
        executor="minecraft",
        status="queued",
        snapshot={"shelved_at_ms": 1234, "shelved_progress": "地基铺好"},
    )
    records.active["d-2"] = _FakeRecord(source="agent", executor="text_adv")  # 别的 Agent 的
    records.active["d-3"] = _FakeRecord(source="tool", executor="minecraft")  # 工具型的不动
    book = _book(records)
    book.absorb("d-4")
    book.mark_running()
    records.updates.clear()

    settled = book.suspend()
    assert settled == 3
    assert [(u["task_id"], u["status"], u["summary"]) for u in records.updates] == [
        ("d-1", "interrupted", "下播自动收尾（当时在做）"),
        ("d-q-fresh", "interrupted", "下播自动收尾（待办，还没开工）"),
        ("d-q-shelved", "interrupted", "下播自动收尾（待办，搁下了，做到：地基铺好）"),
    ]
    assert book.finished_ids == () and book.cancel("d-4", summary="x") is False, "追踪清单随记录清空"


def test_release_removes_from_batch_and_finished_without_touching_records() -> None:
    """收手移出只清本 Agent 追踪清单，不写任务记录（记录由受理核心按结单选项统一写入）。"""
    records = _FakeTaskRecords()
    book = _book(records)
    book.absorb("d-running")
    book.mark_running()
    book.absorb("d-pending")
    records.updates.clear()

    assert book.release("d-running") is True
    assert book.release("d-pending") is True
    assert book.release("d-absent") is False
    assert book.tracked_ids() == ()
    assert records.updates == []


def test_no_tracker_degrades_to_no_op_and_keeps_lists_empty() -> None:
    """无任务基建降级：absorb 先记号、mark_running 清空，写入口全部 no-op。"""
    book = _book()  # task_tracker=None

    book.absorb("d-1")
    book.mark_running()
    assert book.finished_ids == ()
    book.finish("succeeded", summary="x")  # 不抛异常
    book.hold("x")
    book.reject("d-9", summary="x")
    assert book.cancel("d-1", summary="x") is False, "mark_running 已清空批清单"
    assert book.suspend() == 0


def test_pending_delegations_distinguishes_lead_mode_and_non_lead_mode() -> None:
    """pending_delegations：非主控只看中断恢复项，主控包含搁下待办项，且始终排除在手与异己项。"""
    records = TaskRecords()
    records.register(
        task_id="d-in-hand",
        provider="framework",
        tool="framework_delegate",
        initiator="streamer",
        executor="minecraft",
        source="agent",
        status="running",
        snapshot={"instruction": "在手任务"},
    )
    records.register(
        task_id="d-queued",
        provider="framework",
        tool="framework_delegate",
        initiator="streamer",
        executor="minecraft",
        source="agent",
        status="queued",
        snapshot={"instruction": "普通排队", "shelved_at_ms": 100},
    )
    records.register(
        task_id="d-interrupted",
        provider="framework",
        tool="framework_delegate",
        initiator="streamer",
        executor="minecraft",
        source="agent",
        status="queued",
        snapshot={"instruction": "上场中断", "interrupted": True, "held": True, "shelved_progress": "做到一半"},
    )
    records.register(
        task_id="d-other",
        provider="framework",
        tool="framework_delegate",
        initiator="streamer",
        executor="text_adv",
        source="agent",
        status="queued",
        snapshot={"instruction": "别的 Agent"},
    )
    book = DelegationRecords(task_tracker=SimpleNamespace(task_records=records), agent_name="minecraft")
    book.absorb("d-in-hand")
    book.mark_running()

    non_lead = book.pending_delegations(include_shelved=False)
    assert [item["task_id"] for item in non_lead] == ["d-interrupted"]
    assert non_lead[0]["shelved_progress"] == "做到一半"

    in_lead = book.pending_delegations(include_shelved=True)
    assert [item["task_id"] for item in in_lead] == ["d-interrupted", "d-queued"]


def test_inspect_and_settle_pending_handle_outcomes_and_boundaries() -> None:
    """settle_pending 支持 succeeded/cancelled 两种结局，并拦截已终态、在手、子目标与他方委派。"""
    records = TaskRecords()
    records.register(
        task_id="d-done",
        provider="framework",
        tool="framework_delegate",
        initiator="streamer",
        executor="minecraft",
        source="agent",
        status="queued",
        snapshot={"instruction": "补画墙", "interrupted": True},
    )
    records.register(
        task_id="d-drop",
        provider="framework",
        tool="framework_delegate",
        initiator="streamer",
        executor="minecraft",
        source="agent",
        status="queued",
        snapshot={"instruction": "旧活", "shelved_at_ms": 100},
    )
    records.register(
        task_id="d-active",
        provider="framework",
        tool="framework_delegate",
        initiator="streamer",
        executor="minecraft",
        source="agent",
        status="running",
        snapshot={"instruction": "在手活"},
    )
    records.register(
        task_id="maicraft:visit:7",
        provider="maicraft",
        tool="maicraft_execute",
        initiator="minecraft",
        executor="maicraft",
        source="provider",
        status="running",
    )
    records.register(
        task_id="d-other-agent",
        provider="framework",
        tool="framework_delegate",
        initiator="streamer",
        executor="text_adv",
        source="agent",
        status="queued",
    )
    book = DelegationRecords(task_tracker=SimpleNamespace(task_records=records), agent_name="minecraft")
    book.absorb("d-active")
    book.mark_running()

    assert book.inspect_settle_target("d-active") == {"eligible": False, "reason": "in_hand"}
    assert book.inspect_settle_target("maicraft:visit:7") == {"eligible": False, "reason": "provider_goal"}
    assert book.inspect_settle_target("d-other-agent") == {"eligible": False, "reason": "wrong_executor"}
    assert book.settle_pending("d-active", "succeeded", summary="x") is False
    assert book.settle_pending("maicraft:visit:7", "succeeded", summary="x") is False
    assert book.settle_pending("d-other-agent", "cancelled", summary="x") is False

    assert book.settle_pending("d-done", "succeeded", summary="游戏侧自行确认已完成：画墙已补好") is True
    assert records.get("d-done") is None
    assert book.settled_status("d-done") == "succeeded"
    assert book.inspect_settle_target("d-done") == {
        "eligible": False,
        "reason": "already_terminal",
        "status": "succeeded",
    }
    assert book.settle_pending("d-done", "cancelled", summary="重复") is False

    assert book.settle_pending("d-drop", "cancelled", summary="游戏侧自行确认不再需要：已改方案") is True
    assert records.get("d-drop") is None
    assert book.settled_status("d-drop") == "cancelled"

    # 降级无 task_tracker 时仍能登记终态缓存，拒绝非法终态值
    degraded = _book()
    assert degraded.settle_pending("d-mem", "succeeded", summary="ok") is True
    assert degraded.settled_status("d-mem") == "succeeded"
    assert degraded.settle_pending("d-mem", "cancelled", summary="dup") is False
    with pytest.raises(ValueError):
        degraded.settle_pending("d-bad", "failed", summary="bad")
