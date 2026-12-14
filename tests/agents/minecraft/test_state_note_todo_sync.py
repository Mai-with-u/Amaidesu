"""副屏便条终态与游戏待办按 #编号 同步，避免便条已结单或叫停后待办仍挂着。"""

from __future__ import annotations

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
