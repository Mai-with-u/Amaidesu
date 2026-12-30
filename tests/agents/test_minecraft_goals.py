"""后台目标跟踪：读事件流只认本 Agent 的目标，变化时取完整样子，换了世界如实说不在了。"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest

from src.agents.minecraft.game_work import GameWork
from src.agents.minecraft.goals import GoalWatch
from src.agents.minecraft.maicraft import GoalRun, MaicraftReply, goal_run_of, reply_of
from src.modules.agents import AgentManager, LeadCoordinator, LeadHandoverContext
from src.modules.events.event_bus import EventBus
from src.modules.llm.payload import Response
from src.modules.tools.models import ToolInvocation
from src.modules.tools.registry import ToolRegistry

from .minecraft_v1_fakes import FakeMaicraft, _call, _resp, _wait_until, make_minecraft_agent


class _Recorder:
    """记下跟踪器交出来的东西。"""

    def __init__(self) -> None:
        self.changed: List[GoalRun] = []
        self.after_world_change: List[bool] = []
        self.self_briefs: List[str] = []
        self.stalled: List[bool] = []
        self.gone: List[tuple[int, str]] = []
        self.body: List[Dict[str, Any]] = []
        self.decisions: List[GoalRun] = []

    async def on_changed(self, run: GoalRun, after_world_change: bool, self_brief: str, stalled: bool = False) -> None:
        self.changed.append(run)
        self.after_world_change.append(after_world_change)
        self.self_briefs.append(self_brief)
        self.stalled.append(stalled)

    async def on_gone(self, goal_id: int, reason: str) -> None:
        self.gone.append((goal_id, reason))

    async def on_body(self, event: Dict[str, Any]) -> None:
        self.body.append(event)

    async def on_decision(self, run: GoalRun) -> None:
        self.decisions.append(run)


def _watch(server: FakeMaicraft, recorder: _Recorder, work: GameWork | None = None) -> GoalWatch:
    async def call(name: str, arguments: Dict[str, Any]) -> MaicraftReply:
        return reply_of(await server.invoke(ToolInvocation(tool_name=name, arguments=arguments, source="test")))

    watch = GoalWatch(
        call=call,
        connected=lambda: True,
        on_goal_changed=recorder.on_changed,
        on_goal_gone=recorder.on_gone,
        on_body_event=recorder.on_body,
        on_decision_asked=recorder.on_decision,
        work=work,
        wait_ms=1000,
    )

    async def no_sleep() -> None:
        return None

    watch._back_off = no_sleep  # type: ignore[method-assign]  # 失败重试不真睡
    return watch


async def _launch(server: FakeMaicraft, watch: GoalWatch, ability: str = "maicraft:gather") -> int:
    reply = await server._execute({"goal": {"ability": ability}})
    run = goal_run_of(reply["data"])
    assert run is not None
    watch.track(run)
    return run.goal_id


async def test_only_the_running_step_can_mark_a_deliberate_return() -> None:
    """先吃东西再回城，第一步或回城之后又遇险都不能被误报为主动回城。"""
    server, recorder = FakeMaicraft(), _Recorder()
    watch = _watch(server, recorder)
    await watch.step()
    goal_id = await _launch(server, watch, "maicraft:sequence")
    for ability in ("maicraft:eat", "maicraft:suicide", "maicraft:travel"):
        fields = {"goal_id": goal_id, "ability": ability}
        server.body_event("step_started", "开始一步", fields)
        server.body_event("character_died", "角色死亡")
        server.body_event("step_finished", "结束一步", fields)
    await watch.step()
    assert [event.get("intentional", False) for event in recorder.body] == [False, True, False]
    assert watch.tracked_abilities() == ["maicraft:sequence"]


async def test_first_read_only_sets_the_cursor_and_does_not_replay_old_events() -> None:
    """接手前就有的事件不补发：首次读取只建立游标。"""
    server, recorder = FakeMaicraft(), _Recorder()
    server.body_event("need_unhandled", "饿了，身上没有吃的")
    watch = _watch(server, recorder)

    await watch.step()

    assert recorder.body == [] and recorder.changed == []
    assert watch._cursor == 1


async def test_finished_goal_is_read_in_full_and_no_longer_tracked() -> None:
    """目标结束：取它此刻的完整样子交出去，之后不再跟踪。"""
    server, recorder = FakeMaicraft(), _Recorder()
    watch = _watch(server, recorder)
    await watch.step()
    goal_id = await _launch(server, watch)
    server.finish(goal_id, summary="砍了 5 块原木")

    await watch.step()

    assert [run.goal_id for run in recorder.changed] == [goal_id]
    finished = recorder.changed[0]
    assert finished.finished and finished.result_status == "done"
    assert finished.result["changes"][0]["count"] == 5
    assert not watch.tracking(goal_id)
    assert recorder.self_briefs == [""], "Mod 没在结束事件上写自身摘要时交空串"


async def test_the_self_brief_on_a_finished_event_rides_along_with_the_result() -> None:
    """结束事件上那一行自身摘要只在事件里、查询里没有：随查询结果一起交给回调；提问这类事件不带。"""
    server, recorder = FakeMaicraft(), _Recorder()
    watch = _watch(server, recorder)
    await watch.step()
    goal_id = await _launch(server, watch)
    server.ask(goal_id)
    await watch.step()
    brief = "在 minecraft:overworld 12, 64, -8；血 18，饱食 15；手上 minecraft:iron_pickaxe"
    server.finish(goal_id, self_brief=f"  {brief}  ")

    await watch.step()

    assert [run.state for run in recorder.changed] == ["awaiting_answer", "finished"]
    assert recorder.self_briefs == ["", brief]
    assert "self_brief" not in (recorder.changed[-1].result or {}), "摘要不混进查询到的结果"


async def test_questions_are_handed_over_and_the_goal_stays_tracked() -> None:
    server, recorder = FakeMaicraft(), _Recorder()
    watch = _watch(server, recorder)
    await watch.step()
    goal_id = await _launch(server, watch)
    server.ask(goal_id)

    await watch.step()

    assert recorder.changed[0].question["options"][0]["id"] == "b5"
    assert watch.tracking(goal_id)


async def test_other_goals_are_ignored_and_body_events_pass_through() -> None:
    """别人下达的目标不管；生存需求的事件原样交给身体回调。"""
    server, recorder = FakeMaicraft(), _Recorder()
    watch = _watch(server, recorder)
    await watch.step()
    reply = await server._execute({"goal": {"ability": "maicraft:gather"}})
    server.finish(reply["data"]["goal_id"])
    server.body_event("temporary_task_started", "自卫：有僵尸打过来")
    server.body_event("character_died", "角色死了，等重生")

    await watch.step()

    assert recorder.changed == []
    assert [event["kind"] for event in recorder.body] == ["temporary_task_started", "character_died"]
    assert server.calls_to("goal") == [], "没在跟踪的目标不去查"


async def test_sky_changes_pass_through_to_the_body_callback() -> None:
    """天黑、下雨这类天色变化不带目标编号：和跟随的处境变化一样原样交给身体回调，不去查目标。"""
    server, recorder = FakeMaicraft(), _Recorder()
    watch = _watch(server, recorder)
    await watch.step()
    server.body_event("sky_changed", "天黑了，到了能睡的时间（夜晚，距天亮约 8 分钟；晴）")
    server.body_event("follow_status", "跟丢了在找：他过了门")

    await watch.step()

    assert [event["kind"] for event in recorder.body] == ["sky_changed", "follow_status"]
    assert recorder.body[0]["message"].startswith("天黑了")
    assert recorder.changed == [] and server.calls_to("goal") == []


async def test_a_due_timer_passes_through_to_the_body_callback() -> None:
    """模型用 timer 设的计时到点不挂在任何目标上：原样交给身体回调由游戏 Agent 叫醒模型，不去查目标。"""
    server, recorder = FakeMaicraft(), _Recorder()
    watch = _watch(server, recorder)
    await watch.step()
    server.body_event("timer_due", "计时 3 到点：看炉子烧好没（600 秒前设的；此刻白天）")

    await watch.step()

    assert [event["kind"] for event in recorder.body] == ["timer_due"]
    assert recorder.body[0]["message"] == "计时 3 到点：看炉子烧好没（600 秒前设的；此刻白天）"
    assert recorder.changed == [] and server.calls_to("goal") == []


async def test_food_taken_from_others_passes_through_to_the_body_callback() -> None:
    """饿急了从别人家箱子拿了吃的也不挂在目标上：连同明细交给身体回调，游戏 Agent 记一笔、主人来问时对得上号。"""
    server, recorder = FakeMaicraft(), _Recorder()
    watch = _watch(server, recorder)
    await watch.step()
    detail = {"whose": "player", "owner": "Alex", "at": {"x": 12, "y": 64, "z": -8}, "items": []}
    server.body_event("others_food_taken", "饿到饱食度 3，从 Alex 家的箱子拿了 2 个面包", {"others_food_taken": detail})

    await watch.step()

    assert [event["kind"] for event in recorder.body] == ["others_food_taken"]
    assert recorder.body[0]["others_food_taken"]["owner"] == "Alex"
    assert recorder.changed == [] and server.calls_to("goal") == []


async def test_player_body_language_passes_through_to_the_body_callback() -> None:
    """别的玩家冲角色做的肢体动作不挂在目标上：连同 player 字段交给身体回调，由游戏 Agent 叫醒模型回一个动作。"""
    server, recorder = FakeMaicraft(), _Recorder()
    watch = _watch(server, recorder)
    await watch.step()
    player = {"name": "Alex", "uuid": "00000000-0000-0000-0000-00000000a1ec", "id": "e4"}
    server.body_event("player_body_language", "玩家 Alex（e4）看着你蹲起 4 下；他在你前方 3 格", {"player": player})

    await watch.step()

    assert [event["kind"] for event in recorder.body] == ["player_body_language"]
    assert recorder.body[0]["player"]["name"] == "Alex"
    assert recorder.changed == [] and server.calls_to("goal") == []


async def test_items_tossed_passes_through_to_the_body_callback() -> None:
    """朝玩家扔出物品事件不挂目标编号：原样交给身体回调，让游戏 Agent 在上下文给出简明交付回执。"""
    server, recorder = FakeMaicraft(), _Recorder()
    watch = _watch(server, recorder)
    await watch.step()
    tossed = {
        "to": "PlayerA",
        "to_uuid": "uuid-player-a",
        "items": [{"id": "minecraft:diamond", "count": 3}],
    }
    server.body_event("items_tossed", "朝 PlayerA 扔出了 3 个 minecraft:diamond", {"items_tossed": tossed})

    await watch.step()

    assert [event["kind"] for event in recorder.body] == ["items_tossed"]
    assert recorder.body[0]["items_tossed"]["to_uuid"] == "uuid-player-a"
    assert recorder.changed == [] and server.calls_to("goal") == []


async def test_after_a_world_change_missing_goals_are_reported_gone() -> None:
    """事件流换了：逐个查在跟踪的目标，查不到的如实说不在了。"""
    server, recorder = FakeMaicraft(), _Recorder()
    watch = _watch(server, recorder)
    await watch.step()
    goal_id = await _launch(server, watch)
    server.change_world()

    await watch.step()

    assert [gone[0] for gone in recorder.gone] == [goal_id]
    assert not watch.tracking(goal_id)


async def test_only_a_changed_stream_is_reported_as_a_world_change() -> None:
    """撤离后挂的暂停是同一条流里的普通事件；重进世界后读回来先停着的目标，流编号变了，交回调时说明是换流后查到的。"""
    server, recorder = FakeMaicraft(), _Recorder()
    watch = _watch(server, recorder)
    await watch.step()
    goal_id = await _launch(server, watch)

    # 同一条流里的暂停事件：不是重进世界。
    server.pause(goal_id)
    await watch.step()
    assert [run.state for run in recorder.changed] == ["paused"]
    assert recorder.after_world_change == [False]

    # 连接重建后流没换（只是游标重建）：也不是重进世界。
    server.goals[goal_id]["state"] = "running"
    watch.forget_stream()
    await watch.step()
    assert recorder.after_world_change[-1] is False

    # 重进同一个世界：Mod 换了一条流，没做完的目标读回来先停着；连接重建后第一次读也认得出流换了。
    server.stream_id = "stream-2"
    server.events.clear()
    server.goals[goal_id]["state"] = "paused"
    watch.forget_stream()
    await watch.step()
    assert recorder.changed[-1].state == "paused"
    assert recorder.after_world_change[-1] is True
    assert watch.tracking(goal_id)


async def test_a_reused_id_for_another_ability_is_not_mistaken_for_the_old_goal() -> None:
    """换世界后编号撞上别的目标：能力都不一样，按原来的不在了处理。"""
    server, recorder = FakeMaicraft(), _Recorder()
    watch = _watch(server, recorder)
    await watch.step()
    goal_id = await _launch(server, watch, "maicraft:gather")
    server.change_world()
    await server._execute({"goal": {"ability": "maicraft:fight"}})

    await watch.step()

    assert recorder.gone and recorder.gone[0][0] == goal_id
    assert "另一个目标" in recorder.gone[0][1]
    assert recorder.changed == []


async def test_unreadable_or_failed_reads_do_not_raise() -> None:
    """读事件失败：退避后重试，不抛出、不改游标。"""
    recorder = _Recorder()

    async def failing(name: str, arguments: Dict[str, Any]) -> MaicraftReply:
        return MaicraftReply(ok=False, error_code="no_reply", error_message="连不上")

    watch = GoalWatch(
        call=failing,
        connected=lambda: True,
        on_goal_changed=recorder.on_changed,
        on_goal_gone=recorder.on_gone,
        on_body_event=recorder.on_body,
    )

    async def no_sleep() -> None:
        return None

    watch._back_off = no_sleep  # type: ignore[method-assign]
    await watch.step()

    assert watch._stream_id is None and recorder.changed == []


async def test_a_death_recovery_question_is_handed_over_without_tracking_it() -> None:
    """死亡恢复是 Mod 自己挂出的决策：死亡照常算身体事件，提问读一次交给决策回调，不进跟踪名单。"""
    server, recorder = FakeMaicraft(), _Recorder()
    watch = _watch(server, recorder)
    await watch.step()
    decision_id = server.die()

    await watch.step()

    assert [event["kind"] for event in recorder.body] == ["character_died"]
    assert [run.goal_id for run in recorder.decisions] == [decision_id]
    assert recorder.decisions[0].ability == "death_recovery"
    assert recorder.decisions[0].question["options"][0]["id"] == "respawn"
    assert recorder.changed == [] and watch.tracked_ids() == []


async def test_a_stalled_event_refreshes_the_goal_and_flags_the_callback() -> None:
    """Mod 的停滞判定：目标还在跟踪、查询刷新后带 stalled 标志位交给回调。"""
    server, recorder = FakeMaicraft(), _Recorder()
    watch = _watch(server, recorder)
    await watch.step()
    goal_id = await _launch(server, watch)
    server._append("stalled", goal_id, "目标很久没有新事件")

    await watch.step()

    assert [run.state for run in recorder.changed] == ["running"]
    assert recorder.stalled == [True], "停滞标志位随查询结果一起交给回调"
    assert watch.tracking(goal_id), "停滞不是结束，目标继续跟踪"


async def test_cancelling_tracked_goals_runs_concurrently_and_isolates_timeout() -> None:
    """并发直连取消多个在跑目标时，单个目标 cancel 挂起超时不阻塞其余目标停手与主控交回。"""

    class _HangingCancelMaicraft(FakeMaicraft):
        def __init__(self) -> None:
            super().__init__()
            self.hanging_goal_id: int | None = None
            self.hang_cancel_entered = asyncio.Event()
            self.release_hang = asyncio.Event()
            self.cancelled_goal_ids: List[int] = []

        async def _goal(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
            if arguments.get("operation") == "cancel":
                gid = int(arguments.get("goal_id") or 0)
                if gid == self.hanging_goal_id:
                    self.hang_cancel_entered.set()
                    await self.release_hang.wait()
                else:
                    self.cancelled_goal_ids.append(gid)
            return await super()._goal(arguments)

    class _DummyStreamer:
        name = "streamer"
        description = "占位主播"

        async def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

        def list_tools(self) -> List[Any]:
            return []

    server = _HangingCancelMaicraft()
    bus = EventBus(enable_stats=False)
    registry = ToolRegistry(event_bus=bus)
    manager = AgentManager(tool_registry=registry)
    manager.register(_DummyStreamer())
    coord = LeadCoordinator(manager, event_bus=bus)

    launched = [False]

    def _script(_messages: List[Dict[str, Any]]) -> Response:
        if not launched[0]:
            launched[0] = True
            return _resp(
                "同时下达两个目标",
                calls=[
                    _call("maicraft_execute", {"goal": {"ability": "mine", "purpose": "挖矿一"}}),
                    _call("maicraft_execute", {"goal": {"ability": "gather", "purpose": "砍树二"}}, "c2"),
                ],
            )
        return _resp("继续待命")

    agent, _llm, bus = await make_minecraft_agent(
        server,
        _script,
        bus=bus,
        registry=registry,
        lead_coordinator=coord,
        lead_idle_wakeup_s=0.0,
        cancel_goal_timeout_s=0.05,
    )
    manager.register(agent)
    try:
        assert await coord.request_game_lead(LeadHandoverContext(segment_title="并发取消测试"), target="minecraft")
        await _wait_until(lambda: len(agent.tracked_goal_ids) == 2 and not agent.batch_active)
        first_gid, second_gid = agent.tracked_goal_ids
        server.hanging_goal_id = first_gid

        await asyncio.wait_for(coord.reclaim_streamer_lead(reason="test_cancel_timeout"), timeout=1.0)
        # 主控交回不等待撤回发出。第二个目标在第一个仍卡住时独立结束。
        assert not agent.in_lead_mode
        await _wait_until(lambda: server.hang_cancel_entered.is_set() and second_gid in server.cancelled_goal_ids)
        assert second_gid in server.cancelled_goal_ids
        assert server.goals[second_gid]["result"]["status"] == "cancelled"
    finally:
        server.release_hang.set()
        await agent.stop()
        await bus.cleanup()


async def test_restart_rechecks_unanswered_death_without_replaying_backlog() -> None:
    server, recorder = FakeMaicraft(), _Recorder()
    decision_id = server.die()
    watch = _watch(server, recorder)
    await watch.step()
    await watch.step()
    assert [run.goal_id for run in recorder.decisions] == [decision_id]
    assert not recorder.body and not watch.tracked_ids()
    await server.invoke(
        ToolInvocation(
            tool_name="maicraft_goal",
            arguments={"operation": "answer", "goal_id": decision_id, "answer": "respawn"},
            source="test",
        )
    )
    watch.forget_stream()
    await watch.step()
    assert len(recorder.decisions) == 1
    assert not recorder.body


async def test_resume_uses_live_decision_after_asked_event_expired() -> None:
    server, recorder = FakeMaicraft(), _Recorder()
    watch = _watch(server, recorder)
    decision = server.die()
    server.events.clear()
    watch.resume_session()
    await watch.step()
    assert [run.goal_id for run in recorder.decisions] == [decision]
    assert recorder.body == [] and not watch.tracked_ids()


async def test_auto_respawn_retires_the_right_question_even_with_late_reads() -> None:
    """同一连接中先后死亡，过期页面与上一轮回答都不能盖掉新问题。"""
    server, recorder, work = FakeMaicraft(), _Recorder(), GameWork()
    assert work.visit((await server._goal({"operation": "list"}))["data"])
    watch = _watch(server, recorder, work)
    await watch.step()
    first = server.die()
    await watch.step()
    old_decision = work.decision()
    assert first in old_decision
    old_page = (await server._goal({"operation": "list"}))["data"]
    server._append("death_recovery_applied", first, "自动重生")
    await watch.step()
    assert first not in work.decision()
    with pytest.raises(ValueError, match="已结束"):
        work.start(
            "maicraft_goal",
            dict(operation="answer", goal_id=first, answer="respawn"),
            purpose="work",
            round_id="test",
            call_id="answer",
            decision=old_decision,
        )
    second = server.die()
    await watch.step()
    work.remember_view(old_page)
    assert set(work.decision()) == {second}
    server._append("finished", second, "角色已恢复")
    await watch.step()
    assert not work.decision()


async def test_gone_question_during_resync_does_not_hide_a_normal_goal() -> None:
    """旧版未发结束事件，补读时查询已失效，保留正常任务。"""
    server, recorder, work = FakeMaicraft(), _Recorder(), GameWork()
    assert work.visit((await server._goal({"operation": "list"}))["data"])
    watch = _watch(server, recorder, work)
    await watch.step()
    first = server.die()
    await watch.step()
    work.remember_view(dict(play_id=work.play, goal_id=8, revision=1, state="running"))
    del server.goals[first]
    watch.forget_stream()
    await watch.step()
    assert set(work.decision()) == {8}


def test_missing_decision_is_scoped_to_the_list_request_and_play() -> None:
    """迟到的列表只能了结查询前的死亡决策，不能影响新一轮死亡或其他现场。"""
    work = GameWork()
    identity = dict(goal_protocol=1, world={"id": "world"}, uuid="player")
    assert work.visit(dict(play_id="first", **identity))
    first = dict(play_id=work.play, goal_id=-2, revision=1, state="awaiting_answer", question={"text": "重生吗"})
    work.remember_view(first)
    before = work.open_decisions()
    work.remember_view(dict(first, goal_id=-3))
    work.reconcile_decisions(dict(play_id="another", goals=[]), before)
    assert work.open_decisions() == {-2, -3}
    work.reconcile_decisions(dict(play_id=work.play, goals=[]), before)
    assert work.open_decisions() == {-3}
    work.remember_view(first)
    assert set(work.decision()) == {-3}
    assert work.visit(dict(play_id="second", **identity))
    work.remember_view(dict(first, play_id=work.play))
    assert set(work.decision()) == {-2}
