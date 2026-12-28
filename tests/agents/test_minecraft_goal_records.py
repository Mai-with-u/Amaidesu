"""目标记录直测：三份记录写入与目标↔任务记录/委派记录联动，不建 Agent、不连游戏。

覆盖：受理登记（内存记录 + 任务记录）、暂停记录进出、可行动目标查询、终态了结
（含批级委派写游戏侧进展备注、不写终态）、查不到目标的失败了结、停滞标记、
结束/暂停通知文案。
"""

from __future__ import annotations

from typing import Any, Dict, Optional
from unittest.mock import MagicMock

from src.agents.minecraft.goal_records import GoalRecords, finish_notice, goal_failure_line, goal_label, pause_notice
from src.agents.minecraft.maicraft import goal_run_of


class _FakeTaskRecords:
    """框架任务记录替身：记录 update 调用；get 按登记表返回。"""

    def __init__(self) -> None:
        self.updates: list[Dict[str, Any]] = []
        self.records: Dict[str, Any] = {}

    def update(self, task_id: str, status: str, **kwargs: Any) -> None:
        self.updates.append({"task_id": task_id, "status": status, **kwargs})
        record = self.records.get(task_id)
        if record is not None and kwargs.get("snapshot") is not None:
            record.snapshot = dict(kwargs["snapshot"])

    def get(self, task_id: str) -> Optional[Any]:
        return self.records.get(task_id)


def _tracker(records: Optional[_FakeTaskRecords] = None) -> MagicMock:
    tracker = MagicMock()
    tracker.task_records = records
    return tracker


def _run(**overrides: Any) -> Any:
    data = {"goal_id": 1, "ability": "maicraft:gather", "state": "running"}
    data.update(overrides)
    run = goal_run_of(data)
    assert run is not None
    return run


def test_track_registers_note_and_task_records() -> None:
    tracker = _tracker(_FakeTaskRecords())
    records = GoalRecords(task_tracker=tracker, agent_name="minecraft")
    records.track(_run(state="running", doing="走向树"))

    assert records.note_of(1)["doing"] == "走向树"
    # 任务记录登记走注入的 tracker：编号带 maicraft-goal-/ 前缀、发起方是 Agent 注册名
    tracker.track.assert_called_once()
    kwargs = tracker.track.call_args.kwargs
    assert kwargs["task_id"] == "maicraft-goal-/1" and kwargs["initiator"] == "minecraft"


def test_paused_book_and_actionable_query() -> None:
    records = GoalRecords()
    records.track(_run(goal_id=2, state="awaiting_answer", question={"text": "往哪边走？"}))
    records.track(_run(goal_id=3, state="paused"))
    records.track(_run(goal_id=4, state="running"))

    assert records.actionable_goal_ids() == [2, 3]
    # 恢复（状态更新为 running）后移出暂停记录，不再可行动
    records.note(_run(goal_id=3, state="running"))
    assert records.actionable_goal_ids() == [2]


def test_settle_finished_notes_batch_delegations_without_settling() -> None:
    book = _FakeTaskRecords()
    book.records["deleg-9"] = MagicMock(status="running", snapshot={})
    tracker = _tracker(book)
    records = GoalRecords(task_tracker=tracker, agent_name="minecraft", finished_ids=lambda: ("deleg-9", "deleg-gone"))
    records.track(_run(state="running"))
    records.note(_run(goal_id=1, state="running"))

    finished = _run(state="finished", result={"status": "done", "summary": "砍了 5 块原木"})
    records.settle_finished(finished)

    assert records.note_of(1) == {} and records.actionable_goal_ids() == []
    assert records.recent_finished()[-1]["status"] == "done"
    statuses = {u["task_id"]: u["status"] for u in book.updates}
    assert statuses["maicraft-goal-/1"] == "succeeded"
    # 目标终态不给委派写终态：委派还在途，只在快照记一条游戏侧进展
    assert "deleg-9" not in statuses or statuses["deleg-9"] == "running"
    deleg_updates = [u for u in book.updates if u["task_id"] == "deleg-9"]
    assert deleg_updates, "批内委派应有游戏侧进展备注"
    assert all(u["status"] == "running" for u in deleg_updates)
    assert deleg_updates[-1]["snapshot"]["game_progress_notes"] == ["游戏目标 1（maicraft:gather）done：砍了 5 块原木"]


def test_finished_note_appends_purpose_tail() -> None:
    """终态备注拼上目标 purpose 截短的"这一步"尾巴：摘要"找到 8 个"不带宾语时，主播能知道这一步在干嘛。"""
    book = _FakeTaskRecords()
    book.records["deleg-9"] = MagicMock(status="running", snapshot={})
    records = GoalRecords(task_tracker=_tracker(book), agent_name="minecraft", finished_ids=lambda: ("deleg-9",))

    finished = _run(
        state="finished",
        purpose="看看身边最近的橡树叶子在哪，好直接上手砍",
        result={"status": "done", "summary": "找到 8 个"},
    )
    records.settle_finished(finished)

    deleg_updates = [u for u in book.updates if u["task_id"] == "deleg-9"]
    assert deleg_updates[-1]["snapshot"]["game_progress_notes"] == [
        "游戏目标 1（maicraft:gather）done：找到 8 个（这一步：看看身边最近的橡树叶子在哪，好直…）"
    ]


def test_finished_note_purpose_tail_is_folded_and_clipped() -> None:
    book = _FakeTaskRecords()
    book.records["deleg-9"] = MagicMock(status="running", snapshot={})
    records = GoalRecords(task_tracker=_tracker(book), agent_name="minecraft", finished_ids=lambda: ("deleg-9",))

    finished = _run(
        state="finished",
        purpose="看看身边的橡树\n叶子集中在哪一片区域",
        result={"status": "done", "summary": "找到 8 个"},
    )
    records.settle_finished(finished)

    deleg_updates = [u for u in book.updates if u["task_id"] == "deleg-9"]
    note = deleg_updates[-1]["snapshot"]["game_progress_notes"][-1]
    assert "（这一步：看看身边的橡树 叶子集中在哪一片…）" in note


def test_finished_note_without_purpose_has_no_tail() -> None:
    book = _FakeTaskRecords()
    book.records["deleg-9"] = MagicMock(status="running", snapshot={})
    records = GoalRecords(task_tracker=_tracker(book), agent_name="minecraft", finished_ids=lambda: ("deleg-9",))

    finished = _run(state="finished", result={"status": "done", "summary": "砍了 5 块原木"})
    records.settle_finished(finished)

    deleg_updates = [u for u in book.updates if u["task_id"] == "deleg-9"]
    assert deleg_updates[-1]["snapshot"]["game_progress_notes"] == ["游戏目标 1（maicraft:gather）done：砍了 5 块原木"]


def test_batch_progress_notes_skip_removed_delegations_and_cap_history() -> None:
    book = _FakeTaskRecords()
    book.records["deleg-1"] = MagicMock(status="running", snapshot={})
    tracker = _tracker(book)
    records = GoalRecords(task_tracker=tracker, agent_name="minecraft", finished_ids=lambda: ("deleg-1", "deleg-gone"))

    for goal_id in range(1, 8):
        finished = _run(goal_id=goal_id, state="finished", result={"status": "done", "summary": f"第 {goal_id} 步"})
        records.settle_finished(finished)

    updates = [u for u in book.updates if u["task_id"] == "deleg-1"]
    # 只留最近几条备注，快照不随目标数无限膨胀
    assert updates[-1]["snapshot"]["game_progress_notes"] == [
        f"游戏目标 {goal_id}（maicraft:gather）done：第 {goal_id} 步" for goal_id in range(3, 8)
    ]


def test_mark_gone_records_failure_and_returns_last_note() -> None:
    book = _FakeTaskRecords()
    records = GoalRecords(task_tracker=_tracker(book), agent_name="minecraft")
    records.track(_run(goal_id=7, state="running", doing="挖到一半"))

    note = records.mark_gone(7, "换了世界")
    assert note["doing"] == "挖到一半"
    assert records.recent_finished()[-1]["status"] == "gone"
    assert book.updates[-1]["task_id"] == "maicraft-goal-/7" and book.updates[-1]["status"] == "failed"


def test_stalled_note_stamps_task_and_batch_snapshots() -> None:
    book = _FakeTaskRecords()
    book.records["deleg-1"] = MagicMock(snapshot={"progress": 1})
    records = GoalRecords(task_tracker=_tracker(book), agent_name="minecraft", finished_ids=lambda: ("deleg-1",))
    records.track(_run(goal_id=5, state="running"))

    records.note_stalled(_run(goal_id=5, state="running", doing="挖石料"))

    goal_update = next(u for u in book.updates if u["task_id"] == "maicraft-goal-/5")
    assert goal_update["snapshot"]["stalled"] is True
    batch_update = next(u for u in book.updates if u["task_id"] == "deleg-1")
    assert batch_update["snapshot"]["stalled_goals"] == {"5": "maicraft:gather"}


def test_finish_notice_mentions_folded_path_and_self_brief() -> None:
    run = _run(state="done", result={"status": "done", "summary": "完了", "folded": [{"path": "/attempts"}]})
    notice = finish_notice(run, "在河边，血量满。")
    assert goal_label(run) in notice and "结束时：在河边，血量满。" in notice
    assert "result.folded" in notice and "maicraft_goal(operation=get, goal_id=1, path=" in notice


def test_goal_failure_line_names_failure_with_summary() -> None:
    """没做成/只做一半：一行给主播的结果（目的+结论句），中性口径不带工具名与目标编号。"""
    failed = _run(
        state="done",
        purpose="找蒲公英",
        result={"status": "failed", "summary": "这一片没有找到蒲公英"},
    )
    line = goal_failure_line(failed)
    assert "未完成" in line and "找蒲公英" in line and "这一片没有找到蒲公英" in line
    assert "maicraft:" not in line, "工具能力名是内部口径，不进主播侧"
    assert str(failed.goal_id) not in line, "目标编号是任务系统内部信息，不进主播侧"

    partial = _run(state="done", purpose="搭水车", result={"status": "partial", "summary": "架子立了轮子没装"})
    assert "只做了一半" in goal_failure_line(partial)


def test_goal_failure_line_keeps_only_first_summary_segment() -> None:
    """Mod 摘要的冒号链只取第一段：主播拿结果一句；后面跟着的排查分句是 Mod 写给执行侧的，不转主播。

    场 107 实例（改前全量转主播）：「采集未完成：采集没有完成；要采的那格已经是空的；
    方块不在了，或者那时候看到的位置现在没有东西」→ 改后只留「采集未完成：采集没有完成」。
    """
    chained = _run(
        state="done",
        purpose="挖够 22 红石",
        result={"status": "failed", "summary": "拿东西没有完成：有几个没弄齐：还差 22"},
    )
    line = goal_failure_line(chained)
    assert "挖够 22 红石未完成" in line
    assert "拿东西没有完成" in line
    assert "有几个没弄齐" not in line and "还差 22" not in line
    assert "maicraft:" not in line

    harvest = _run(
        state="done",
        purpose="采集",
        result={
            "status": "failed",
            "summary": "采集没有完成：要采的那格已经是空的；方块不在了，或者那时候看到的位置现在没有东西",
        },
    )
    harvest_line = goal_failure_line(harvest)
    assert harvest_line == "采集未完成：采集没有完成"

    no_purpose = _run(state="done", result={"status": "failed", "summary": "附近没有水源"})
    assert goal_failure_line(no_purpose).startswith("gather未完成")


def test_goal_failure_line_empty_for_done_and_cancelled() -> None:
    """做成与主动取消不发：做成走委派交付上报，取消是人主动收手，都不是要说给观众的意外。"""
    done = _run(state="done", result={"status": "done", "summary": "找到了 24 个"})
    cancelled = _run(state="done", result={"status": "cancelled", "summary": "不找了"})
    assert goal_failure_line(done) == ""
    assert goal_failure_line(cancelled) == ""


def test_goal_failure_line_flags_done_without_confirmed_output() -> None:
    """状态为 done 但回执只有 0 产出/产量未知/仅放置启动时，不能当成功，发中性未确认事实给主播。"""
    unconfirmed = _run(
        state="done",
        purpose="让灌注机出钢粉",
        result={
            "status": "done",
            "summary": "冶金灌注机出口观察到新增 0 / 10 件 mekanism:dust_steel，收进背包 0 件，实际产量未知",
        },
    )
    line = goal_failure_line(unconfirmed)
    assert "只完成动作/未确认产出" in line and "让灌注机出钢粉" in line and "新增 0 / 10" in line

    setup_only = _run(
        state="done",
        purpose="用灌注机灌钢粉",
        result={"status": "done", "summary": "已把料放进冶金灌注机并启动（不等待出货，稍后自行来取）"},
    )
    assert "未确认产出" in goal_failure_line(setup_only)


def test_pause_notice_prefers_mod_reason_and_ignores_stale_urgent() -> None:
    run = _run(state="paused", doing="目标 maicraft:build 已暂停（第 2 步）")
    fresh = pause_notice(run, False, ("已撤离", 100.0), 110.0)
    assert "暂停前身体刚处理完一件急事：已撤离" in fresh

    stale = pause_notice(run, False, ("已撤离", 0.0), 200.0)
    assert "Mod 没写暂停原因" in stale and "已撤离" not in stale

    mod_reason = _run(state="paused", doing="目标 x 已暂停（第 0 步）：撤离后离打点 31 格，主任务停在半路")
    assert "Mod 说：" in pause_notice(mod_reason, False, None, 0.0)


def test_remember_finished_deduplicates_same_goal_id_keeping_latest() -> None:
    """同一目标从回执与事件流两头都看到终态时，最近结束记录只留一条，不重复占位（第 65 场回归）。"""
    records = GoalRecords()
    for gid in (2142, 2143, 2144):
        first = _run(goal_id=gid, state="finished", result={"status": "done", "summary": f"目标 {gid} 回执终态"})
        second = _run(goal_id=gid, state="finished", result={"status": "done", "summary": f"目标 {gid} 事件终态"})
        records.remember_finished(first)
        records.settle_finished(second)

    recent = records.recent_finished()
    assert [item["goal_id"] for item in recent] == [2142, 2143, 2144]
    assert [item["summary"] for item in recent] == [
        "目标 2142 事件终态",
        "目标 2143 事件终态",
        "目标 2144 事件终态",
    ]


def test_partial_result_preserves_actual_change_and_remaining() -> None:
    records = GoalRecords()
    records.remember_finished(
        _run(
            goal_id=9,
            state="finished",
            result={"status": "partial", "summary": "被中断", "changes": ["暂存四件"], "remaining": ["还差两件"]},
        )
    )
    last = records.recent_finished()[-1]
    assert last["status"] == "partial"
    assert last["changes"] == ["暂存四件"]
    assert last["remaining"] == ["还差两件"]
