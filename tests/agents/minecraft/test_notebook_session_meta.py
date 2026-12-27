"""MinecraftAgentState 的跨场标记与展示辅助元数据：笔记改写计数、最近改写时刻、待办上一场标记、跨存档收展携带、新场次归零。"""

from __future__ import annotations

from src.agents.minecraft.state import MinecraftAgentState


def test_set_notebook_counts_and_stamps_each_write() -> None:
    """每次覆盖写计数 +1 并盖章当次时刻；上一场标记随第一次写入翻转。"""
    state = MinecraftAgentState()
    state.notebook_from_last_session = True
    state.set_notebook("第一条", now_ms=1000)
    assert state.notebook_write_count == 1
    assert state.notebook_updated_at_ms == 1000
    assert state.notebook_from_last_session is False
    state.set_notebook("第二条", now_ms=2000)
    assert state.notebook_write_count == 2
    assert state.notebook_updated_at_ms == 2000


def test_switch_world_carries_counters_both_ways() -> None:
    """收起与换回存档时，改写计数与时刻跟着各自的文档走，不串档。"""
    state = MinecraftAgentState()
    state.set_notebook("甲存档笔记", now_ms=1000)
    # 尚未认出过存档（world_id 为空）时写下的文档原地归属第一个认出的存档，不算"换"
    assert state.switch_world("save-b") is False
    assert state.notebook == "甲存档笔记"
    assert state.switch_world("save-c") is True
    assert state.notebook == ""
    assert state.notebook_write_count == 0
    assert state.notebook_updated_at_ms == 0
    state.set_notebook("乙存档笔记", now_ms=2000)
    assert state.switch_world("save-b") is True
    assert state.notebook == "甲存档笔记"
    assert state.notebook_write_count == 1
    assert state.notebook_updated_at_ms == 1000


def test_reset_session_notebook_writes_zeroes_current_and_shelved() -> None:
    """新场次归零只清计数：当前与收起存档都归零，笔记正文与最近改写时刻保留。"""
    state = MinecraftAgentState()
    state.set_notebook("甲", now_ms=1000)
    # 首次认出存档（save-b）不收起文档、原地归属；再切 save-c 才把甲收起
    assert state.switch_world("save-b") is False
    assert state.switch_world("save-c") is True
    state.set_notebook("乙", now_ms=2000)
    state.reset_session_notebook_writes()
    assert state.notebook_write_count == 0
    assert state.notebook == "乙"
    assert state.notebook_updated_at_ms == 2000
    state.switch_world("save-b")
    assert state.notebook_write_count == 0
    assert state.notebook == "甲"
    assert state.notebook_updated_at_ms == 1000


def _state_with_last_session_todos() -> MinecraftAgentState:
    """造一个待办读自上一场（记录非本场所写）的状态。"""
    state = MinecraftAgentState()
    state.apply_persisted_docs(
        notebook="",
        todos=[{"content": "取回熔炉里的铁", "status": "pending"}],
        from_last_session=True,
    )
    return state


def test_persisted_todos_mark_the_last_session_flag_by_record_session() -> None:
    """读库回填待办时按记录是否上一场所写打上一场标记：上一场写的打，本场所写的不打。"""
    state = _state_with_last_session_todos()
    assert state.todos_from_last_session is True
    assert [t.content for t in state.todos] == ["取回熔炉里的铁"]
    fresh = MinecraftAgentState()
    fresh.apply_persisted_docs(
        notebook="",
        todos=[{"content": "同场重启读回", "status": "pending"}],
        from_last_session=False,
    )
    assert fresh.todos_from_last_session is False


def test_todo_rewrite_and_new_task_clear_the_last_session_flag() -> None:
    """本场整表重写待办、或新任务开局清空待办后，上一场标记翻 False（本场待办已建立）。"""
    rewritten = _state_with_last_session_todos()
    rewritten.set_todos([{"content": "本场新待办"}])
    assert rewritten.todos_from_last_session is False

    cleared = _state_with_last_session_todos()
    cleared.clear_todos_for_new_task()
    assert cleared.todos == []
    assert cleared.todos_from_last_session is False


def test_switch_world_carries_todos_last_session_flag_both_ways() -> None:
    """收起与换回存档时，待办的上一场标记跟着各自的文档走，不串档。"""
    state = _state_with_last_session_todos()
    assert state.switch_world("save-b") is False  # 首次认出存档：文档原地归属
    assert state.todos_from_last_session is True
    assert state.switch_world("save-c") is True  # 收起甲存档，换到空档
    assert state.todos == []
    assert state.todos_from_last_session is False
    assert state.switch_world("save-b") is True  # 回到甲存档：连同标记一起还原
    assert state.todos_from_last_session is True
    assert [t.content for t in state.todos] == ["取回熔炉里的铁"]
