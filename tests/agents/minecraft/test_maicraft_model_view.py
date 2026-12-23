"""回执交给模型前的视图（model_view_of）：去掉指向宿主专用工具的 next 建议。

events 只给宿主读、不注册给模型，Mod 的动手回执却常建议接着调 events；
本文件守两条线：纯函数只剥这类建议、其余建议原样保留；agent 的各条回执出口
（单发 execute、宿主拆发 execute、observe picture）交给模型的观察都不带它；
问题反馈证据缓冲里，execute 两条出口记的仍是带建议的原始回执，picture 出口
记的仍是完整观察（含宿主追加的内容、不含 ``next``）。
"""

from __future__ import annotations

import copy
from typing import Any, Dict

import pytest

from src.agents.minecraft.maicraft import EXECUTE, OBSERVE, model_view_of
from tests.agents.minecraft_v1_fakes import FakeMaicraft, ScriptLlm, _resp, make_minecraft_agent

# 真实 Mod 对动手目标的回执形状：建议接着调 events（服务端原名）等结果
_EVENTS_NEXT = {"tool": "events", "arguments": {"goal_id": 1, "wait_ms": 30000}}

# 超过公屏拆发阈值且带句界的普通游戏公屏消息（宿主会自动拆成多条短句依次发）
_LONG_MESSAGE = "一二三四五六七八九十。" * 8


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            {"ok": True, "data": {"goal_id": 3}, "next": dict(_EVENTS_NEXT, arguments={"goal_id": 3})},
            {"ok": True, "data": {"goal_id": 3}},
        ),
        (
            {"ok": True, "data": {}, "next": {"tool": "lookup", "arguments": {"topic": "knowledge", "offset": 5}}},
            {"ok": True, "data": {}, "next": {"tool": "lookup", "arguments": {"topic": "knowledge", "offset": 5}}},
        ),
        (
            {"ok": True, "data": {"goal_id": 3}},
            {"ok": True, "data": {"goal_id": 3}},
        ),
        (
            {"ok": True, "data": {}, "next": "接着调 events 等结果"},
            {"ok": True, "data": {}, "next": "接着调 events 等结果"},
        ),
        (
            {"ok": True, "data": {}, "next": {"arguments": {"cursor": 1}}},
            {"ok": True, "data": {}, "next": {"arguments": {"cursor": 1}}},
        ),
    ],
    ids=["events建议去掉", "lookup建议保留", "无next原样", "next不是dict不抛错", "next缺tool保留"],
)
def test_model_view_of_strips_only_host_only_next(raw: Dict[str, Any], expected: Dict[str, Any]) -> None:
    """只剥掉换算成注册名后属于宿主专用工具的 next 建议；其余原样且不改传入的 dict。"""
    original = copy.deepcopy(raw)
    assert model_view_of(raw) == expected
    assert raw == original, "传入的原始回执不能被改动"


async def test_execute_observation_for_model_drops_host_only_next_and_receipt_keeps_raw() -> None:
    """maicraft_execute 单发回执：模型拿到的观察不带 events 建议，证据缓冲里仍是原始回执。"""
    server = FakeMaicraft()
    server.execute_next = dict(_EVENTS_NEXT)
    agent, _llm, _bus = await make_minecraft_agent(server, llm=None)

    observation = await agent._execute_tool(EXECUTE, {"goal": {"ability": "gather", "purpose": "砍树"}}, round_id="r1")

    assert observation["ok"] is True
    assert "next" not in observation, "模型照建议找 maicraft_events 会落空，观察里不能带它"
    receipt = agent._recent_tool_receipts[-1]
    assert receipt["tool"] == EXECUTE
    assert receipt["result"]["next"]["tool"] == "events", "问题反馈证据保留原始回执的 next"


@pytest.mark.parametrize(
    "arguments",
    [
        {"goal": {"ability": "chat", "parameters": {"message": _LONG_MESSAGE}}},
        {"goal": {"ability": "sequence", "steps": [{"ability": "chat", "parameters": {"message": _LONG_MESSAGE}}]}},
    ],
    ids=["顶层超长公屏拆多片", "sequence内嵌超长公屏原地展开"],
)
async def test_split_public_chat_observation_for_model_drops_host_only_next(arguments: Dict[str, Any]) -> None:
    """宿主拆发的 execute 回执同样剥掉 events 建议；证据缓冲里仍是带建议的原始回执。"""
    server = FakeMaicraft()
    server.execute_next = dict(_EVENTS_NEXT)
    agent, _llm, _bus = await make_minecraft_agent(server, llm=None)

    observation = await agent._execute_tool(EXECUTE, arguments, round_id="r1")

    assert observation["ok"] is True
    assert "next" not in observation
    receipt = agent._recent_tool_receipts[-1]
    assert receipt["result"]["next"]["tool"] == "events"


async def test_picture_observation_for_model_drops_host_only_next_and_receipt_keeps_full_observation() -> None:
    """observe picture 回执：模型拿到的观察不带 events 建议；证据缓冲记的是完整观察，换回原始回执会丢掉宿主追加的内容。"""
    server = FakeMaicraft()
    server.picture_next = dict(_EVENTS_NEXT)
    # 直接调 _execute_tool，剧本不会被问到；vision_reply 让不能看图的模型那条路转出具体的画面描述
    llm = ScriptLlm(lambda messages: _resp(), vision_reply="屋顶左边比右边低一格，箱子在门口，牛在屋后")
    agent, _llm, _bus = await make_minecraft_agent(server, llm=llm)

    observation = await agent._execute_tool(OBSERVE, {"what": "picture"}, round_id="r1")

    assert observation["ok"] is True
    assert "next" not in observation, "模型照建议找 maicraft_events 会落空，观察里不能带它"
    receipt = agent._recent_tool_receipts[-1]
    assert receipt["tool"] == OBSERVE
    assert receipt["result"] == observation, "问题反馈证据缓冲记的是完整观察（含宿主追加的内容）"
    assert receipt["result"]["picture_description"] == "屋顶左边比右边低一格，箱子在门口，牛在屋后", (
        "宿主追加的视觉转写留在证据里"
    )
