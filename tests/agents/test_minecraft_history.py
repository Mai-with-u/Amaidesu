"""验证游戏行动在预算不足和后台多次唤醒时仍可查询完整原文。"""

from __future__ import annotations

import re
from typing import Any, Dict, List

import pytest

from src.agents.minecraft.config import MinecraftConfig, MinecraftContextConfig
from src.modules.llm.payload import Response

from .minecraft_v1_fakes import (
    FakeMaicraft,
    _call,
    _reports,
    _resp,
    _wait_until,
    make_minecraft_agent,
    offline_config,
)

FOLD_REQUEST = "[宿主整理请求]"


@pytest.fixture(autouse=True)
def _chars_as_tokens(chars_as_tokens: None) -> None:
    """整个文件按字符数计 token：转用 tests/conftest.py 的共享夹具。"""


def _config(**context: Any) -> MinecraftConfig:
    """小预算让几次大型观察就足以移出旧记录。"""
    settings: Dict[str, Any] = {"max_tokens": 30_000, "recent_turns": 1, **context}
    return offline_config(events_wait_ms=1000).model_copy(update={"context": MinecraftContextConfig(**settings)})


def _big_server() -> FakeMaicraft:
    """每次看现场都回一份两千字的观察，历史涨得快。"""
    server = FakeMaicraft()
    server.scene_view["summary"] = "前方：e1（minecraft:cow，6格）" + "草" * 2000
    return server


def _has_text(messages: List[Dict[str, Any]], text: str) -> bool:
    return any(text in str(message.get("content")) for message in messages)


async def test_budget_line_stows_instead_of_waiting_and_original_comes_back() -> None:
    """到预算线移出旧记录，任务照常交付，原文可以取回。"""
    server = _big_server()
    progress = {"steps": 0}

    def script(messages: List[Dict[str, Any]]) -> Response:
        assert "[宿主整理请求]" not in str(messages)
        progress["steps"] += 1
        if _has_text(messages, '"block":"b') or _has_text(messages, '"block": "b') or progress["steps"] > 40:
            return _resp(calls=[_call("minecraft_report", {"kind": "delivery", "content": "看完了"}, "d1")])
        stowed = re.findall(r"较早操作原文 (b\d+) 至", str(messages))
        if stowed:
            return _resp(calls=[_call("minecraft_context_recall", {"block": stowed[0]}, "r1")])
        return _resp(calls=[_call("maicraft_observe", {"what": "scene"}, f"c{progress['steps']}")])

    agent, llm, bus = await make_minecraft_agent(server, script, config=_config())
    try:
        agent.receive_prompt(content="把周围看清楚", source="test")
        await _wait_until(lambda: bool(_reports(bus)))
    finally:
        await agent.stop()
    assert _reports(bus)[0].message == "看完了"
    recalled = [message for message in llm.seen[-1] if message.get("tool_call_id") == "r1"]
    assert recalled and "草草草" in str(recalled[0]["content"])


def _running_goal(server: FakeMaicraft) -> int:
    """还在跑的目标编号；没有时为 0。"""
    return next((goal_id for goal_id, run in server.goals.items() if run["state"] == "running"), 0)


async def test_repeated_wakeups_keep_one_snapshot_and_last_result() -> None:
    """多次被叫醒时仍保留原始要求和实际结果，每轮只附一份当前状态。"""
    server = FakeMaicraft()
    server.scene_view["summary"] = "前方：e1（minecraft:cow，6格）"

    def script(messages: List[Dict[str, Any]]) -> Response:
        assert "[宿主整理请求]" not in str(messages)
        if _running_goal(server):
            return _resp(content="等这棵砍完")
        if _has_text(messages, "较早操作原文") and len(server.goals) >= 6:
            return _resp(calls=[_call("minecraft_report", {"kind": "delivery", "content": "砍完了"}, "d1")])
        return _resp(calls=[_call("maicraft_execute", {"goal": {"ability": "gather"}}, f"g{len(server.goals)}")])

    agent, llm, bus = await make_minecraft_agent(server, script, config=_config(max_tokens=30_000))
    try:
        agent.receive_prompt(content="一棵一棵砍，砍到我说停", source="test")
        for _ in range(80):
            await _wait_until(lambda: bool(_reports(bus)) or (not agent.batch_active and bool(_running_goal(server))))
            if _reports(bus):
                break
            server.finish(_running_goal(server), summary="砍了一棵" + "木" * 100)
        assert _reports(bus)
    finally:
        await agent.stop()
    assert len(server.goals) >= 6
    assert "一棵一棵砍，砍到我说停" in str(llm.seen[-1])
    assert "砍了一棵" in str(llm.seen[-1])
    assert "较早操作原文" in str(llm.seen[-1])
    assert all(sum(bool(m.get("_transient_state")) for m in turn) <= 1 for turn in llm.seen)
