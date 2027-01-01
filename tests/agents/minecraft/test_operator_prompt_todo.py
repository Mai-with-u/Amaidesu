"""运营递话挂待办与逐请求时刻注入测试。

覆盖：递话记录保留时刻并带相对年龄渲染、运营递话到达后以待办形态渲染、
模型整表写标 done 后窗与渲染同步移除、整表写丢了标记仍渲染、
clear_todos_for_new_task 不清递话条目、递话标记与副屏便条编号互不串扰、
[现在 HH:MM:SS] 只挂本次请求不写历史。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List

from src.agents.minecraft.chat_gate import MinecraftChatGate
from src.modules.llm.payload import Response
from tests.agents.minecraft_v1_fakes import (
    ScriptLlm,
    _call,
    _resp,
    _wait_until,
    make_minecraft_agent,
)
from tests.helpers import FakeClock

_PROMPT_TEXT = "把熔炉里的铁取出来"
_PROMPT_MARKER = "递话#R1"


def _deliver_script() -> Any:
    """剧本：第一行动步直接交付，批即刻收尾。"""

    def script(messages: List[Dict[str, Any]]) -> Response:
        del messages
        return _resp(calls=[_call("minecraft_report", {"kind": "delivery", "content": "办完了"})])

    return script


# ---------------------------------------------------------------------------
# 层 1：递话记录保留时刻、渲染带相对年龄（chat_gate 单元级）
# ---------------------------------------------------------------------------


def test_suggestion_keeps_timestamp_and_renders_with_age() -> None:
    """递话记录保留记录时刻，渲染带相对年龄，不再以“刚说”的形态常驻。"""
    clock = FakeClock(1_000_000)
    gate = MinecraftChatGate(clock=clock.now_ms)

    gate.record_streamer_suggestion(_PROMPT_TEXT, source="operator", timestamp_ms=1_000_000)
    clock.tick(3 * 3_600_000)

    lines = gate.format_recent_human_lines()
    assert "- [运营交代·3小时前] 把熔炉里的铁取出来" in lines
    assert gate.recent_streamer_suggestions() == (_PROMPT_TEXT,)


def test_operator_prompt_renders_as_todo_entry_with_age() -> None:
    """运营递话挂账导出为待办条目：带编号标记、原文与相对年龄，status 恒为 pending。"""
    clock = FakeClock(2_000_000)
    gate = MinecraftChatGate(clock=clock.now_ms)
    gate.record_streamer_suggestion(_PROMPT_TEXT, source="operator", timestamp_ms=2_000_000)
    clock.tick(65 * 60_000)

    merged = gate.merged_todo_doc([{"content": "别的活", "status": "in_progress"}])
    assert {"content": "别的活", "status": "in_progress"} in merged
    operator_items = [item for item in merged if _PROMPT_MARKER in str(item.get("content", ""))]
    assert len(operator_items) == 1
    assert operator_items[0]["status"] == "pending"
    assert "把熔炉里的铁取出来" in operator_items[0]["content"]
    assert "1小时5分钟前" in operator_items[0]["content"]


# ---------------------------------------------------------------------------
# 层 2：递话挂待办、完成即消失（Agent 级，走真实接线）
# ---------------------------------------------------------------------------


async def test_operator_prompt_enters_todo_rendering() -> None:
    """运营递话到达后：补充原话窗记下原话，待办渲染出现带编号标记的条目。"""
    agent, _llm, _bus = await make_minecraft_agent(script=_deliver_script())
    try:
        assert agent.receive_prompt(content=_PROMPT_TEXT, source="operator") is True
        assert _PROMPT_TEXT in agent._chat_gate.recent_streamer_suggestions()

        merged = agent._merge_operator_todos(agent._mc_state.todo_doc()["todos"])
        assert any(_PROMPT_MARKER in str(item.get("content", "")) for item in merged)
        context = agent._current_task_context()
        assert any(_PROMPT_MARKER in str(item.get("content", "")) for item in context["todo"])
    finally:
        await agent.stop()


async def test_model_write_done_settles_operator_prompt() -> None:
    """模型整表写把递话标记条目标 done：补充原话窗移除该条，之后不再注入与渲染。"""
    agent, _llm, _bus = await make_minecraft_agent(script=_deliver_script())
    try:
        agent.receive_prompt(content=_PROMPT_TEXT, source="operator")
        result = await agent._tool_provider._invoke_todo_write(
            [{"content": f"{_PROMPT_MARKER}：{_PROMPT_TEXT}", "status": "done"}]
        )
        assert result["success"] is True
        assert agent._chat_gate.recent_streamer_suggestions() == ()
        merged = agent._merge_operator_todos(agent._mc_state.todo_doc()["todos"])
        operator_items = [item for item in merged if _PROMPT_MARKER in str(item.get("content", ""))]
        assert all(item.get("status") == "done" for item in operator_items), "递话不得再以未完成形态出现"
    finally:
        await agent.stop()


async def test_model_write_missing_marker_keeps_operator_prompt() -> None:
    """模型整表写整条丢了递话标记：挂账不得被覆盖抹掉，仍以未完成形态渲染。"""
    agent, _llm, _bus = await make_minecraft_agent(script=_deliver_script())
    try:
        agent.receive_prompt(content=_PROMPT_TEXT, source="operator")
        await agent._tool_provider._invoke_todo_write([{"content": "别的活", "status": "in_progress"}])
        assert _PROMPT_TEXT in agent._chat_gate.recent_streamer_suggestions()
        merged = agent._merge_operator_todos(agent._mc_state.todo_doc()["todos"])
        operator_items = [item for item in merged if _PROMPT_MARKER in str(item.get("content", ""))]
        assert len(operator_items) == 1 and operator_items[0]["status"] == "pending"
    finally:
        await agent.stop()


async def test_clear_todos_for_new_task_keeps_operator_prompt() -> None:
    """开新任务清空阶段待办时，运营递话挂账跨任务保留，渲染仍在。"""
    agent, _llm, _bus = await make_minecraft_agent(script=_deliver_script())
    try:
        agent.receive_prompt(content=_PROMPT_TEXT, source="operator")
        agent._mc_state.set_todos([{"content": "上一单的阶段待办", "status": "in_progress"}])
        agent._mc_state.clear_todos_for_new_task()

        assert agent._mc_state.todos == []
        merged = agent._merge_operator_todos(agent._mc_state.todo_doc()["todos"])
        assert any(_PROMPT_MARKER in str(item.get("content", "")) for item in merged)
    finally:
        await agent.stop()


async def test_operator_marker_does_not_trigger_note_status_sync() -> None:
    """递话标记不含「#纯数字」子串：同号便条终态同步不得误改递话条目。"""
    agent, _llm, _bus = await make_minecraft_agent(script=_deliver_script())
    try:
        agent._mc_state.set_todos(
            [
                {"content": f"{_PROMPT_MARKER}：{_PROMPT_TEXT}", "status": "pending"},
                {"content": "查一下铁价 #1", "status": "pending"},
            ]
        )
        assert agent._mc_state.sync_note_status(1, "done") is True
        statuses = {todo.content: todo.status for todo in agent._mc_state.todos}
        assert statuses[f"{_PROMPT_MARKER}：{_PROMPT_TEXT}"] == "pending"
        assert statuses["查一下铁价 #1"] == "done"
    finally:
        await agent.stop()


# ---------------------------------------------------------------------------
# 层 1：逐请求注入当前时刻（不落历史）
# ---------------------------------------------------------------------------


async def test_current_time_line_attached_per_request_not_in_history() -> None:
    """请求载荷末尾带 [现在 HH:MM:SS]（含秒），存进历史的消息里没有这一行。"""
    llm = ScriptLlm(_deliver_script())
    agent, _llm, _bus = await make_minecraft_agent(llm=llm)
    try:
        assert agent.receive_prompt(content=_PROMPT_TEXT, source="operator") is True
        await _wait_until(lambda: llm.seen)
        assert llm.seen, "至少应发出一次推理请求"
        tail = llm.seen[0][-1]
        assert tail.get("role") == "user"
        assert re.fullmatch(r"\[现在 \d{2}:\d{2}:\d{2}\]", str(tail.get("content"))) is not None
        history_texts = [str(message.get("content", "")) for message in agent._messages]
        assert not any(text.startswith("[现在 ") for text in history_texts)
    finally:
        await agent.stop()
