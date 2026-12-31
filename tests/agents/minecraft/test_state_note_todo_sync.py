"""副屏便条终态与游戏待办按 #编号 同步、未完结待办按判定查挂事条目的单元测试。"""

from __future__ import annotations

from typing import Callable, List

import pytest

from src.agents.minecraft.state import MinecraftAgentState, TodoItem


def test_done_note_marks_matching_todo_done_and_preserves_others() -> None:
    state = MinecraftAgentState(
        todos=[
            TodoItem(content="#46 补拍鸟居和紫水晶灯柱正面照发群", status="in_progress"),
            TodoItem(content="修好热力发电机", status="pending"),
        ]
    )

    assert state.sync_note_status(46, "done") is True
    assert [(todo.content, todo.status) for todo in state.todos] == [
        ("#46 补拍鸟居和紫水晶灯柱正面照发群", "done"),
        ("修好热力发电机", "pending"),
    ]
    assert state.dirty is True


def test_deferred_or_withdrawn_note_removes_matching_todo() -> None:
    state = MinecraftAgentState(
        todos=[
            TodoItem(content="#41 给营地补一箱甜浆果", status="pending"),
            TodoItem(content="#46 补拍鸟居正面照", status="pending"),
            TodoItem(content="修好热力发电机", status="pending"),
        ]
    )

    assert state.sync_note_status(46, "deferred") is True
    assert [todo.content for todo in state.todos] == [
        "#41 给营地补一箱甜浆果",
        "修好热力发电机",
    ]
    assert state.dirty is True


def test_note_sync_ignores_unknown_id_and_non_terminal_status() -> None:
    state = MinecraftAgentState(todos=[TodoItem(content="#46 补拍鸟居正面照", status="pending")])

    assert state.sync_note_status(46, "accepted") is False
    assert state.sync_note_status(99, "done") is False
    assert state.todos[0].status == "pending"
    assert state.dirty is False


def test_first_unfinished_todo_text_returns_first_hit_skipping_done() -> None:
    """已完成条目跳过，第一条挂名待办按空白折叠后的正文返回。"""
    state = MinecraftAgentState(
        todos=[
            TodoItem(content="给 UnCLAS 的 107 个硅", status="done"),
            TodoItem(content="  给 UnCLAS   的备用工具箱  ", status="in_progress"),
            TodoItem(content="给 UnCLAS 的道歉", status="pending"),
        ]
    )

    hit = state.first_unfinished_todo_text(lambda text: "unclas" in text.casefold())

    assert hit == "给 UnCLAS 的备用工具箱"


@pytest.mark.parametrize(
    ("todos", "concerns_player"),
    [
        pytest.param([], lambda _text: True, id="empty_todos"),
        pytest.param([TodoItem(content="修补东侧围墙", status="done")], lambda _text: True, id="all_done"),
        pytest.param([TodoItem(content="修补东侧围墙", status="pending")], lambda _text: False, id="no_match"),
    ],
)
def test_first_unfinished_todo_text_without_hit_returns_none(
    todos: List[TodoItem], concerns_player: Callable[[str], bool]
) -> None:
    """空待办表、全已完成或判定不认可任何正文时返回 None。"""
    assert MinecraftAgentState(todos=todos).first_unfinished_todo_text(concerns_player) is None


def test_correction_affects_only_exact_note_and_restores_pending_work() -> None:
    state = MinecraftAgentState(
        todos=[TodoItem("#9 送给旧对象", "done"), TodoItem("#90 其他事"), TodoItem("约#9 其他约定")]
    )
    assert state.sync_note_status(9, "correct", "改交给 PineBot")
    assert [(t.content, t.status) for t in state.todos] == [
        ("#9 改交给 PineBot", "pending"),
        ("#90 其他事", "pending"),
        ("约#9 其他约定", "pending"),
    ]
    assert state.sync_note_status(9, "deferred")
    assert [t.content for t in state.todos] == ["#90 其他事", "约#9 其他约定"]
