"""LeadIdleState（主控防空转与短休眠状态属主）的打戳、计数与判据分支。

防空转判据：发言时刻严格晚于上次空轮计数时刻，该轮不计空转。这里逐分支锁住
判据与两个时刻的刷新时机，配 batch_termination 的场景测试（test_lead_idle_speech_exempt）
共同覆盖"有产出不算空转"。
"""

from __future__ import annotations

import pytest

from src.agents.minecraft.lead_idle_state import LeadIdleState


def test_initial_state_is_clean() -> None:
    """初始态：计数为 0、无短休眠等待；两个时刻同为 0，严格大于不成立，判据为 False。"""
    state = LeadIdleState()
    assert state.empty_turns == 0
    assert state.has_speech_since_last_count() is False
    assert state.waiting is False
    assert state.wakeup_at is None


@pytest.mark.parametrize(
    ("speech_ms", "count_ms", "expected"),
    [
        (1000, 2000, False),
        (2000, 2000, False),
        (3000, 2000, True),
    ],
)
def test_has_speech_requires_strictly_later_speech(speech_ms: int, count_ms: int, expected: bool) -> None:
    """判据是严格大于：发言晚于上次计数才豁免，同时刻或更早都不算产出。"""
    state = LeadIdleState()
    state.note_speech(speech_ms)
    state.count_empty_turn(count_ms)
    assert state.has_speech_since_last_count() is expected


def test_note_speech_keeps_latest_time_and_reopens_exemption() -> None:
    """多次发声只留最近时刻：计数晚于发言则豁免关闭，新发言晚于计数则豁免打开。"""
    state = LeadIdleState()
    state.note_speech(1000)
    state.count_empty_turn(2000)
    assert state.has_speech_since_last_count() is False
    state.note_speech(3000)
    assert state.has_speech_since_last_count() is True


def test_clear_empty_turns_zeroes_counter_without_refreshing_baseline() -> None:
    """调工具/合法等待只清零计数、不动计数基线：此前积累的发言对之后的轮次仍然豁免。"""
    state = LeadIdleState()
    state.count_empty_turn(1000)
    state.note_speech(1500)
    state.clear_empty_turns()
    assert state.empty_turns == 0
    assert state.has_speech_since_last_count() is True


def test_count_productive_turn_zeroes_counter_and_refreshes_baseline() -> None:
    """有产出的停轮：计数清零且计数基线刷新，旧发言不再豁免之后的空轮。"""
    state = LeadIdleState()
    state.note_speech(1000)
    state.count_productive_turn(2000)
    assert state.empty_turns == 0
    assert state.has_speech_since_last_count() is False


def test_count_empty_turn_increments_and_refreshes_baseline_each_round() -> None:
    """空轮计数：逐轮加一，且每轮都刷新基线——上一轮后的发言到下一轮计数时即失效。"""
    state = LeadIdleState()
    state.note_speech(1000)
    state.count_empty_turn(2000)
    assert state.empty_turns == 1
    assert state.has_speech_since_last_count() is False
    state.note_speech(2500)
    state.count_empty_turn(3000)
    assert state.empty_turns == 2
    assert state.has_speech_since_last_count() is False


def test_reset_clears_counter_and_sleep_wait_but_keeps_timestamps() -> None:
    """周期复位：清零计数与短休眠等待，两个时刻保持原样（判据只比较先后，随单调时钟仍可比）。"""
    state = LeadIdleState()
    state.note_speech(1000)
    state.count_empty_turn(2000)
    state.count_empty_turn(3000)
    state.waiting = True
    state.wakeup_at = 99.0
    state.reset()
    assert state.empty_turns == 0
    assert state.waiting is False
    assert state.wakeup_at is None
    assert state.has_speech_since_last_count() is False
    state.note_speech(4000)
    assert state.has_speech_since_last_count() is True


def test_empty_turns_is_read_only() -> None:
    """计数只经 count_*/reset 方法变化：对只读属性直接赋值被拒绝。"""
    state = LeadIdleState()
    with pytest.raises(AttributeError):
        state.empty_turns = 5
