"""用真实请求入口打乱委派、撤回、完成和交权的顺序。"""

import asyncio

import pytest
from src.modules.tools.tasks import TaskRecords, TaskTracker
from src.modules.tools.registry import ToolRegistry

from src.agents.minecraft.game_work import GameWork
from src.agents.minecraft.maicraft import EXECUTE, GOAL, MaicraftReply
from src.agents.minecraft.wait_progress import WaitProgress
from tests.agents.minecraft_v1_fakes import FakeMaicraft, _resp, _call, _wait_until, make_minecraft_agent, ok

VISIT = {"play_id": "visit", "goal_protocol": 1, "world": {"id": "one"}, "uuid": "character"}
START = {"play_id": "visit", "revision": 1, "goal_id": 7, "state": "running", "ability": "gather"}
END = {
    **START,
    "revision": 3,
    "state": "finished",
    "result": {"status": "done", "summary": "木头到手", "changes": ["木头 +1"]},
}


async def test_restart_keeps_withdrawal_and_delivers_terminal_once(tmp_path):
    from src.modules.storage.database import SQLiteDatabase

    db = SQLiteDatabase(tmp_path / "db.sqlite3")
    await db.initialize()
    work = GameWork(db.game_work)
    assert work.visit(VISIT)
    work.take("first", "拿木头")
    r = work.start(EXECUTE, {"goal": {"ability": "gather"}}, purpose="work", round_id="r", call_id="c")
    work.retract([r])
    work.stop("先停一下")
    assert await work.flush()
    reopened = GameWork(db.game_work)
    await reopened.restore()
    assert await reopened.load_visit(VISIT)
    assert reopened.held == "先停一下"
    (pending,) = reopened.selected()
    assert pending == r and pending["withdraw"]
    assert reopened.execution != r["execution"]
    assert reopened.settle(pending, MaicraftReply(ok=True, data=END)).finished
    assert reopened.settle(pending, MaicraftReply(ok=True, data=START), direct=True) is None
    assert await reopened.flush()
    final = GameWork(db.game_work)
    await final.restore()
    await final.load_visit(VISIT)
    assert final.merge(END) is None
    assert list(final.pending.values()) == [END]
    final.acknowledge(final.notices())
    assert not final.pending and not final.selected()
    assert await final.flush()
    await db.close()


def test_play_and_revision_protect_same_number_and_question():
    work = GameWork()
    work.visit(VISIT)
    work.remember_view(START)
    work.merge(START)
    work.merge({**START, "state": "paused"})
    assert work.conflicts and work.goals["visit/7"] == START
    work.merge(END)
    assert not work.conflicts
    assert work.visit({**VISIT, "play_id": "other", "uuid": "another"})
    assert work.merge(END) is None
    with pytest.raises(ValueError):
        work.start(
            GOAL, {"operation": "answer", "goal_id": 7, "answer": "yes"}, purpose="work", round_id="r", call_id="c"
        )
    assert not work.selected()


@pytest.mark.parametrize("action", ["stop", "release", "cancel", "finish"])
async def test_command_while_launch_reply_is_in_flight(action):
    accepted = asyncio.Event()
    deliver = asyncio.Event()

    class Held(FakeMaicraft):
        async def _execute(self, args):
            reply = await super()._execute(args)
            accepted.set()
            await deliver.wait()
            return reply

    server = Held()
    calls = [_call(EXECUTE, {"goal": {"ability": "gather"}}, "a")]
    if action != "finish":
        calls.append(_call(EXECUTE, {"goal": {"ability": "body_language"}}, "b"))
    batches = [calls]
    records = TaskRecords()
    records.register(
        task_id="one",
        provider="framework",
        tool="framework_delegate",
        initiator="streamer",
        executor="minecraft",
        source="agent",
    )
    agent, _, _ = await make_minecraft_agent(
        server,
        lambda _: _resp(calls=batches.pop()) if batches else _resp("等消息"),
        tracker=TaskTracker(ToolRegistry(), records),
    )
    try:
        agent.receive_delegation(instruction="拿木头", task_id="one")
        await asyncio.wait_for(accepted.wait(), 3)
        if action == "stop":
            await agent.stop_actions("先停")
        elif action == "release":
            assert await agent.release_delegation("one") is not None
        elif action == "cancel":
            assert await agent.cancel_task_now("one")
        else:
            server.finish(1)
            await _wait_until(lambda: agent._goals._cursor >= 1)
        deliver.set()
        await _wait_until(lambda: not agent.batch_active)
        assert server.goals[1]["state"] == "finished"
        assert len(server.calls_to("execute")) == 1
        assert not agent.tracked_goal_ids
        if action != "finish":
            (withdrawal,) = [c for c in server.calls_to("goal") if c["operation"] == "withdraw"]
            assert withdrawal["target_key"] == server.calls_to("execute")[0]["request_key"]
    finally:
        deliver.set()
        await agent.stop()


async def test_check_before_stop_does_not_count_as_withdrawal():
    server = FakeMaicraft()
    agent, _, _ = await make_minecraft_agent(server)
    try:
        args = {"goal": {"ability": "gather"}}
        assert (await agent._submit_action(EXECUTE, args)).ok
        await agent._reconcile_actions()
        await agent.stop_actions("暂停")
        assert server.goals[1]["result"]["status"] == "cancelled"
        assert not (await agent._submit_action(EXECUTE, args)).ok
        assert await agent.resume_actions()
        assert (await agent._submit_action(EXECUTE, args)).ok
        assert len(server.calls_to("execute")) == 2
    finally:
        await agent.stop()


@pytest.mark.parametrize("purpose,allowed", [("work", False), ("interaction", True)])
async def test_same_gesture_can_have_different_delivery_roles(purpose, allowed):
    server = FakeMaicraft()
    agent, _, _ = await make_minecraft_agent(server)
    try:
        reply = await agent._submit_action(EXECUTE, {"goal": {"ability": "body_language"}, "work_role": purpose})
        assert reply.ok and "work_role" not in server.calls_to("execute")[0]
        assert (await agent._handle_report("delivery", "本件已完成", "") is None) == allowed
    finally:
        await agent.stop()


async def test_old_mod_retains_observation_but_never_receives_action():
    class Old(FakeMaicraft):
        async def _goal(self, args):
            return ok({"goals": []})

    server = Old()
    agent, _, _ = await make_minecraft_agent(server)
    try:
        reply = await agent._submit_action(EXECUTE, {"goal": {"ability": "gather"}})
        assert not reply.ok and "升级" in reply.error_message
        assert not server.calls_to("execute")
        assert (await agent._call_maicraft("maicraft_observe", {"what": "self"})).ok
    finally:
        await agent.stop()


def test_another_goals_progress_cannot_delay_stall():
    now = [0]
    wait = WaitProgress(clock=lambda: now[0])
    wait.stand([1, 2])
    now[0] = wait.limit_s
    wait.note_progress(2)
    assert wait.overdue() == [1]


def test_control_uses_only_the_question_in_model_input():
    work = GameWork()
    work.visit(VISIT)
    question = {**START, "question": {"text": "动哪个箱子？"}, "state": "awaiting_answer", "revision": 2}
    work.merge(question)
    decision = work.decision()
    work.merge({**question, "revision": 5, "question": {"text": "放在哪里？"}})
    args = {"operation": "answer", "goal_id": 7, "answer": "1"}
    keys = dict(purpose="work", round_id="r", call_id="a")
    with pytest.raises(ValueError):
        work.start(GOAL, args, **keys)
    assert work.start(GOAL, args, decision=decision, **keys)["arguments"]["revision"] == 2
    assert (
        work.start(EXECUTE, {"replace": {"goal_id": 7}}, decision=decision, **keys)["arguments"]["replace"]["revision"]
        == 2
    )


async def test_unconfirmed_stop_is_not_an_acknowledgment():
    class Lost(FakeMaicraft):
        async def _goal(self, args):
            if args.get("operation") == "withdraw":
                raise TimeoutError
            return await super()._goal(args)

    server = Lost()
    agent, _, _ = await make_minecraft_agent(server)
    try:
        assert (await agent._submit_action(EXECUTE, {"goal": {"ability": "gather"}})).ok
        result = await agent.stop_actions()
        assert not result["stopped"] and result["pending"] and server.goals[1]["state"] == "running"
    finally:
        await agent.stop()


async def test_storage_failure_blocks_new_action_but_not_stop():
    class Unavailable:
        async def save(self, changes):
            raise OSError("写入失败")

    server = FakeMaicraft()
    agent, _, _ = await make_minecraft_agent(server)
    try:
        args = {"goal": {"ability": "gather"}}
        assert (await agent._submit_action(EXECUTE, args)).ok
        agent._work.repo = Unavailable()
        assert not (await agent._submit_action(EXECUTE, args)).ok
        result = await agent.stop_actions()
        assert not result["stopped"] and result["pending"]
        assert len(server.calls_to("execute")) == 1
        assert server.goals[1]["state"] == "finished"
    finally:
        await agent.stop()


async def test_pre_action_recovery_and_character_switch(tmp_path):
    from src.modules.storage.database import SQLiteDatabase

    db = SQLiteDatabase(tmp_path / "work.db")
    await db.initialize()
    try:
        first = GameWork(db.game_work)
        first.visit(VISIT)
        first.take("original", "取木头")
        assert await first.flush()
        next_visit = GameWork(db.game_work)
        await next_visit.restore()
        await next_visit.load_visit(VISIT)
        assert next_visit.snapshot()["previous_work"]["instruction"] == "取木头"
        assert next_visit.execution != first.execution
        next_visit.take("original", "取木头")
        await next_visit.load_visit({**VISIT, "play_id": "other", "uuid": "second"})
        assert not next_visit.instruction and not next_visit.snapshot()
        assert await next_visit.flush()
    finally:
        await db.close()


def test_transfer_updates_evidence_without_claiming_output():
    work = GameWork()
    work.visit(VISIT)
    r = work.start(EXECUTE, {"goal": {"ability": "gather"}}, purpose="work", round_id="r", call_id="a")
    work.settle(r, MaicraftReply(ok=True, data=START), direct=True)
    work.settle(r, MaicraftReply(ok=True, data={**END, "disposition": "transferred"}))
    assert r["status"] == "transferred" and not work.belongs(7)
    assert work.goals["visit/7"] == END and not work.selected() and work.pending


def test_nested_question_is_actionable_in_running_snapshot():
    work = GameWork()
    work.visit(VISIT)
    run = work.merge({**START, "question": {"text": "动哪个箱子？"}})
    assert run.state == "awaiting_answer" and work.pending


async def test_projection_never_looks_up_the_next_character_by_number():
    server = FakeMaicraft()
    agent, _, _ = await make_minecraft_agent(server)
    try:
        await agent._read_visit()
        first = server.play_id
        agent._work.merge({**START, "play_id": first})
        server.play_id = "second"
        await agent._read_visit()
        agent._work.merge({**END, "play_id": server.play_id})
        reply = await agent._query_game_task(GOAL, {"goal_id": 7, "play_id": first})
        assert not reply.ok
    finally:
        await agent.stop()


async def test_board_reopens_only_for_original_character_and_requires_explicit_delivery(tmp_path):
    from src.modules.storage.database import SQLiteDatabase
    from src.agents.minecraft.delegation_records import DelegationRecords
    from src.modules.agents.delegation_board import read_board

    db = SQLiteDatabase(tmp_path / "queue.db")
    await db.initialize()
    try:
        records = TaskRecords()
        work = GameWork(db.game_work)
        work.visit(VISIT)
        book = DelegationRecords(task_tracker=TaskTracker(ToolRegistry(), records), agent_name="minecraft")
        book.checkpoint_for(work.checkpoint)
        for key, status in [("first", "running"), ("second", "queued")]:
            records.register(
                task_id=key,
                source="agent",
                tool="framework_delegate",
                provider="framework",
                initiator="streamer",
                executor="minecraft",
                status=status,
                snapshot={"instruction": key, "deliveries": 1},
            )
        records.annotate("first", {"game_progress_notes": ["墙砌好"]})
        assert book.suspend() == 2 and await work.flush()
        recovered = GameWork(db.game_work)
        await recovered.restore()
        recovered.visit({**VISIT, "uuid": "second", "play_id": "two"})
        assert not recovered.board()
        recovered.visit(VISIT)
        book.checkpoint_for(recovered.checkpoint)
        book.restore(recovered.board())
        board = read_board(records, "minecraft")
        assert board.in_hand is None and len(board.backlog) == 2 and all(x.held for x in board.backlog)
        assert records.get("first").snapshot["game_progress_notes"] == ["墙砌好"]
        records.update("first", "cancelled")
        assert [item["task_id"] for item in recovered.board()] == ["second"]
        await recovered.flush()
    finally:
        await db.close()


def test_wait_uses_only_active_ticks_and_independent_backoff():
    now = [0]
    wait = WaitProgress(clock=lambda: now[0])
    wait.stand([1, 2])
    wait.observe_ticks(1, 0)
    wait.observe_ticks(2, 0)
    now[0] = 60
    wait.observe_ticks(1, 600)
    wait.observe_ticks(2, 100)
    assert wait.overdue() == [1]
    wait.note_alert()
    now[0] = 86
    wait.observe_ticks(1, 610)
    wait.observe_ticks(2, 620)
    assert wait.overdue() == [2]


async def test_adjacent_reads_can_finish_out_of_order_before_write():
    admitted = asyncio.Event()
    completed = []

    class Controlled(FakeMaicraft):
        async def invoke(self, invocation):
            if invocation.tool_name == "maicraft_lookup":
                key = invocation.arguments["id"]
                if key == "first":
                    await admitted.wait()
                else:
                    admitted.set()
                completed.append(key)
            if invocation.tool_name == EXECUTE:
                completed.append("write")
            return await super().invoke(invocation)

    server = Controlled()
    calls = [
        _call("maicraft_lookup", {"id": "first"}, "one"),
        _call("maicraft_lookup", {"id": "second"}, "two"),
        _call(EXECUTE, {"goal": {"ability": "gather"}}, "three"),
    ]
    batches = [calls]
    agent, llm, _ = await make_minecraft_agent(server, lambda _: _resp(calls=batches.pop()) if batches else _resp("等"))
    try:
        agent.receive_delegation(instruction="查资料取木头", task_id="read")
        await _wait_until(lambda: len(llm.seen) >= 2)
        assert completed == ["second", "first", "write"]
        assert [x["tool_call_id"] for x in llm.seen[1] if x.get("tool_call_id")] == ["one", "two", "three"]
    finally:
        admitted.set()
        await agent.stop()


async def test_crash_before_consumption_preserves_each_revision_and_inbox(tmp_path):
    from src.modules.storage.database import SQLiteDatabase

    db = SQLiteDatabase(tmp_path / "events.db")
    await db.initialize()
    try:
        work = GameWork(db.game_work)
        work.visit(VISIT)
        event = {"play_id": "visit", "goal_id": 7, "kind": "asked", "cursor": 4}
        key = work.event("stream", event)
        work.merge({**START, "state": "awaiting_answer", "question": {"text": "选哪个？"}})
        shown = work.notices()
        work.merge(END)
        assert await work.flush()
        reopened = GameWork(db.game_work)
        await reopened.restore()
        await reopened.load_visit(VISIT)
        assert reopened.event("stream", event) == key and len(reopened.notices()) == 2
        reopened.acknowledge(shown)
        reopened.processed(key)
        assert await reopened.flush()
        final = GameWork(db.game_work)
        await final.restore()
        await final.load_visit(VISIT)
        assert list(final.notices().values()) == [END] and not final.inbox
        assert final.event("stream", event) is None
    finally:
        await db.close()


async def test_replacement_receipt_settles_tracked_goal_before_event():
    class Replacing(FakeMaicraft):
        async def _goal(self, args):
            if args.get("operation") == "request":
                return ok(
                    {"disposition": "rejected", "reason": "收尾", "affected_goal_id": 1, "affected_goal": self.goals[1]}
                )
            return await super()._goal(args)

    server = Replacing()
    agent, _, _ = await make_minecraft_agent(server)
    try:
        args = {"goal": {"ability": "gather"}}
        reply = await agent._submit_action(EXECUTE, args)
        agent._absorb_reply(EXECUTE, args, reply.raw)
        assert agent._goals.tracking(1)
        other = agent._work.start(EXECUTE, args, purpose="work", round_id="r", call_id="c")
        server.goals[1].update(revision=2, state="finished", result=END["result"])
        await agent._recheck(other)
        assert not agent._goals.tracking(1)
        assert other["affected_goal_id"] == 1 and other["reason"] == "收尾"
        assert agent._work.merge(server.goals[1]) is None
    finally:
        await agent.stop()


async def test_independent_deadlines_check_second_while_first_is_blocked():
    first = asyncio.Event()
    release = asyncio.Event()
    second = asyncio.Event()

    class Slow(FakeMaicraft):
        async def _goal(self, args):
            if args.get("operation") == "request":
                if self.keys[args["target_key"]] == 1:
                    first.set()
                    await release.wait()
                else:
                    await first.wait()
                    second.set()
            return await super()._goal(args)

    agent, _, _ = await make_minecraft_agent(Slow())
    try:
        for ability in ("gather", "travel"):
            assert (await agent._submit_action(EXECUTE, {"goal": {"ability": ability}})).ok
        agent._work.retry.clear()
        agent._check_due.set()
        await asyncio.wait_for(second.wait(), 2)
        assert not release.is_set()
    finally:
        release.set()
        await agent.stop()


def test_late_details_update_unread_facts_without_second_settlement():
    work = GameWork()
    work.visit(VISIT)
    run = work.merge(END)
    assert work.claim_finished(run)
    shown = work.notices()
    assert work.merge({**END, "result": {"status": "done", "details": {"count": 1}}}) is None
    work.event("stream", {"play_id": "visit", "kind": "finished", "cursor": 9, "goal_id": 7, "self_brief": "在河边"})
    work.acknowledge(shown)
    (latest,) = work.notices().values()
    assert latest["result"]["changes"] == ["木头 +1"]
    assert latest["result"]["details"]["count"] == 1 and latest["self_brief"] == "在河边"
    assert not work.claim_finished(run)
    work.acknowledge(work.notices())
    assert not work.notices()


async def test_checkpoint_terminal_and_clear_delegation_prune_interrupted_and_persist(tmp_path):
    """遗留委派写终态或主动清理后，待办恢复清单与中断清单同步移除并落盘，重启不再恢复。"""
    from src.modules.storage.database import SQLiteDatabase

    from src.agents.minecraft.delegation_records import DelegationRecords

    db = SQLiteDatabase(tmp_path / "interrupted.db")
    await db.initialize()
    try:
        records = TaskRecords()
        work = GameWork(db.game_work)
        assert work.visit(VISIT)
        book = DelegationRecords(task_tracker=TaskTracker(ToolRegistry(), records), agent_name="minecraft")
        book.checkpoint_for(work.checkpoint)
        for task_id, instruction in (
            ("deleg_wall", "把画墙补完整"),
            ("deleg_extra", "修一下路灯"),
        ):
            records.register(
                task_id=task_id,
                source="agent",
                tool="framework_delegate",
                provider="framework",
                initiator="streamer",
                executor="minecraft",
                status="queued",
                snapshot={"instruction": instruction, "deliveries": 1, "shelved_at_ms": 1000},
            )
        work.interrupt(book.interrupted())
        assert book.suspend() == 2
        assert await work.flush()

        # 模拟进程重启恢复：两条遗留委派都在 board 与 interrupted 中
        recovered = GameWork(db.game_work)
        await recovered.restore()
        assert recovered.visit(VISIT)
        book2 = DelegationRecords(task_tracker=TaskTracker(ToolRegistry(), records), agent_name="minecraft")
        book2.checkpoint_for(recovered.checkpoint)
        book2.restore(recovered.board())
        assert [item["task_id"] for item in recovered.board()] == ["deleg_wall", "deleg_extra"]
        assert [item["task_id"] for item in recovered.interrupted_records()] == ["deleg_extra", "deleg_wall"]
        assert len(recovered.snapshot()["interrupted"]) == 2

        # 路径 1：通过 TaskRecords 写终态 → checkpoint 自动同步移除 board 与 interrupted
        records.update("deleg_wall", "succeeded", summary="游戏侧自行确认已完成：画墙已补完")
        assert [item["task_id"] for item in recovered.board()] == ["deleg_extra"]
        assert [item["task_id"] for item in recovered.interrupted_records()] == ["deleg_extra"]

        # 路径 2：直接 clear_delegation（覆盖无 task_tracker 降级或直接清中断清单）→ 同步清空并删键
        assert recovered.clear_delegation("deleg_extra") is True
        assert recovered.board() == []
        assert recovered.interrupted_records() == []
        assert "interrupted" not in recovered.snapshot()
        assert await recovered.flush()

        # 再次冷重启：两条遗留委派都不再恢复
        final = GameWork(db.game_work)
        await final.restore()
        assert final.visit(VISIT)
        assert final.board() == []
        assert final.interrupted_records() == []
        assert "interrupted" not in final.snapshot()
    finally:
        await db.close()
