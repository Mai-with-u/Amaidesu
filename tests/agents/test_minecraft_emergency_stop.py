"""本文件测 MinecraftAgent 的急停与急取消主题：撤单先经宿主直连通道让游戏立刻停手、急停注入叫停理由（可选连委派单一起撤）。"""

from __future__ import annotations

from typing import Any, List

from src.agents.minecraft.maicraft import goal_run_of
from src.modules.events.payloads.game import GamePayload
from src.modules.llm.payload import Response

from .minecraft_v1_fakes import (
    FakeMaicraft,
    _resp,
    make_minecraft_agent,
)


def _script_good(messages: List) -> Response:
    return _resp("好")


def _receipts(bus: Any) -> List[GamePayload]:
    """发给主播的叫停回执（attention_required 游戏事件）。"""
    return [
        call.args[1]
        for call in bus.emit.await_args_list
        if isinstance(call.args[1], GamePayload) and call.args[1].event_type == "attention_required"
    ]


async def test_cancel_task_now_stops_tracked_goals_at_the_mod_first() -> None:
    """急取消：逐个向游戏直连发目标取消（Mod 立刻停手），随后记录写 cancelled + 注入停手通知。"""
    server = FakeMaicraft()
    agent, _llm, bus = await make_minecraft_agent(server, _script_good)
    for goal_id, purpose in ((1, "砍树"), (2, "")):
        server.goals[goal_id] = {
            "goal_id": goal_id,
            "ability": "maicraft:gather",
            "purpose": purpose,
            "state": "running",
        }
        run = goal_run_of(server.goals[goal_id])
        assert run is not None
        agent._track_goal(run)
    agent._delegations.absorb("deleg_1")

    assert await agent.cancel_task_now("deleg_1", source="operator") is True

    cancels = server.calls_to("goal")
    assert {"operation": "cancel", "goal_id": 1} in cancels
    assert {"operation": "cancel", "goal_id": 2} in cancels
    receipt = _receipts(bus)[-1]
    assert receipt.message == "游戏里手上的活被撤掉了：在跑的目标都停下了（砍树、gather）"
    assert receipt.body_events == [], "回执只讲叫停结果，不带路上的身体事件"
    await agent.stop()


async def test_cancel_task_now_tolerates_single_goal_failure() -> None:
    """单个目标直连取消失败（游戏侧目标已不在）只跳过，不阻断其余目标、不抛异常；回执点名哪个没停住，
    Mod 的原始报错不进回执（她可能照着念）。"""
    server = FakeMaicraft()
    agent, _llm, bus = await make_minecraft_agent(server, _script_good)
    for goal_id in (1, 2):
        run = goal_run_of({"goal_id": goal_id, "ability": "maicraft:gather", "state": "running"})
        assert run is not None
        agent._track_goal(run)
    agent._delegations.absorb("deleg_1")

    assert await agent.cancel_task_now("deleg_1", source="operator") is True
    # 目标跟踪循环（GoalWatch）启动后的首次事件读取会对在跟踪目标逐个发 goal(get) 重新核对，
    # 与取消动作共用 fake 的同一个登记口，这里只数 cancel——get 是状态读取，不是取消动作
    cancels = [call for call in server.calls_to("goal") if call.get("operation") == "cancel"]
    assert len(cancels) == 2, "两个目标都尝试过直连取消"
    receipt = _receipts(bus)[-1].message
    assert "gather没停住，可能还在做" in receipt and "没有编号为 1 的目标" not in receipt
    await agent.stop()


async def test_stop_actions_injects_reason_and_keeps_delegations_by_default() -> None:
    """急停：直连取消所有在跑目标 + 注入带理由原文的叫停通知；默认不动委派单。"""
    server = FakeMaicraft()
    agent, _llm, bus = await make_minecraft_agent(server, _script_good)
    server.goals[7] = {"goal_id": 7, "ability": "maicraft:gather", "purpose": "挖铁矿", "state": "running"}
    run = goal_run_of(server.goals[7])
    assert run is not None
    agent._track_goal(run)
    agent._delegations.absorb("deleg_9")

    assert await agent.stop_actions("别再挖了，来门口接待") is True

    assert {"operation": "cancel", "goal_id": 7} in server.calls_to("goal")
    contents = [item[1] for item in agent._wake_queue if isinstance(item, tuple)]
    assert any("操作员叫停了当前动作" in content and "别再挖了，来门口接待" in content for content in contents)
    assert agent._delegations.tracked_ids() == ("deleg_9",), "默认不撤委派单"
    assert _receipts(bus)[-1].message == (
        "游戏里的动作被叫停了：在跑的目标都停下了（挖铁矿）；手上的活还留着，等下一步安排"
    )
    await agent.stop()


async def test_stop_actions_without_reason_uses_plain_notice() -> None:
    """理由为空时注入不含理由段的叫停通知。"""
    server = FakeMaicraft()
    agent, _llm, _bus = await make_minecraft_agent(server, _script_good)

    assert await agent.stop_actions() is True
    contents = [item[1] for item in agent._wake_queue if isinstance(item, tuple)]
    assert any(content == "[系统] 操作员叫停了当前动作。" for content in contents)
    await agent.stop()


async def test_stop_actions_with_cancel_delegations_revokes_tracked_delegations() -> None:
    """急停带撤单开关：名下委派单一并撤（记录写 cancelled + 出追踪清单）。"""
    server = FakeMaicraft()
    agent, _llm, bus = await make_minecraft_agent(server, _script_good)
    agent._delegations.absorb("deleg_9")

    assert await agent.stop_actions("", cancel_delegations=True) is True

    assert agent._delegations.tracked_ids() == ()
    assert _receipts(bus)[-1].message == "游戏里的动作被叫停了：当时没有在跑的目标；手上的活也撤了"
    await agent.stop()
