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


def test_idle_todo_nudge_triggers_after_threshold_respects_cooldown_and_survives_reset() -> None:
    """无主目标+有待办达阈值产出中性提醒；冷却期内不重复；外部唤醒 reset 不清计时；新主目标启动即清计时。"""
    state = LeadIdleState()
    assert state.no_goal_since_ms is None
    assert state.last_todo_nudge_at_ms is None

    todos = ["补甲鱼画墙最后一格", "凑齐重画材料"]

    # 首次观测只打起始戳，未满阈值不触发
    assert (
        state.maybe_build_idle_todo_nudge(
            has_main_goal=False, open_todos=todos, now_ms=10_000, threshold_ms=180_000, cooldown_ms=300_000
        )
        is None
    )
    assert state.no_goal_since_ms == 10_000

    # 中途收到静默提醒等外部非目标唤醒调用 reset()：不得抹掉无主目标计时
    state.reset()
    assert state.no_goal_since_ms == 10_000

    # 未满阈值（179.999s）仍不触发
    assert (
        state.maybe_build_idle_todo_nudge(
            has_main_goal=False, open_todos=todos, now_ms=189_999, threshold_ms=180_000, cooldown_ms=300_000
        )
        is None
    )

    # 达到阈值（180s）：触发中性提醒并记录冷却戳
    first = state.maybe_build_idle_todo_nudge(
        has_main_goal=False, open_todos=todos, now_ms=190_000, threshold_ms=180_000, cooldown_ms=300_000
    )
    assert first is not None
    assert first.startswith("[待办提醒]")
    assert "约 3 分钟" in first
    assert "补甲鱼画墙最后一格" in first and "凑齐重画材料" in first
    assert state.last_todo_nudge_at_ms == 190_000

    # 冷却期内（+299.999s）不重复触发
    assert (
        state.maybe_build_idle_todo_nudge(
            has_main_goal=False, open_todos=todos, now_ms=489_999, threshold_ms=180_000, cooldown_ms=300_000
        )
        is None
    )

    # 过冷却（+300s）再次触发，并带累计时长
    second = state.maybe_build_idle_todo_nudge(
        has_main_goal=False, open_todos=todos, now_ms=490_000, threshold_ms=180_000, cooldown_ms=300_000
    )
    assert second is not None
    assert "约 8 分钟" in second
    assert state.last_todo_nudge_at_ms == 490_000

    # 主目标开跑后清零无主目标起点，不再触发；待主目标结束后重新起算完整阈值
    state.note_main_goal_active()
    assert state.no_goal_since_ms is None
    assert (
        state.maybe_build_idle_todo_nudge(
            has_main_goal=True, open_todos=todos, now_ms=900_000, threshold_ms=180_000, cooldown_ms=300_000
        )
        is None
    )
    assert (
        state.maybe_build_idle_todo_nudge(
            has_main_goal=False, open_todos=todos, now_ms=910_000, threshold_ms=180_000, cooldown_ms=300_000
        )
        is None
    )
    assert state.no_goal_since_ms == 910_000
    assert (
        state.maybe_build_idle_todo_nudge(
            has_main_goal=False, open_todos=todos, now_ms=1_089_000, threshold_ms=180_000, cooldown_ms=300_000
        )
        is None
    )
    third = state.maybe_build_idle_todo_nudge(
        has_main_goal=False, open_todos=todos, now_ms=1_090_000, threshold_ms=180_000, cooldown_ms=300_000
    )
    assert third is not None and "约 3 分钟" in third


@pytest.mark.parametrize(
    ("has_main_goal", "open_todos", "threshold_ms"),
    [
        (False, ["补画墙"], 0),
        (False, [], 180_000),
        (False, ["   ", ""], 180_000),
        (True, ["补画墙"], 180_000),
    ],
    ids=["threshold-disabled", "no-todos", "blank-todos-only", "main-goal-running"],
)
def test_idle_todo_nudge_counterexamples_never_trigger(
    has_main_goal: bool, open_todos: list[str], threshold_ms: int
) -> None:
    """反例：关闭阈值、无未完成待办、纯空白待办或已有主目标在跑时，推进再久都不触发提醒。"""
    state = LeadIdleState()
    assert (
        state.maybe_build_idle_todo_nudge(
            has_main_goal=has_main_goal,
            open_todos=open_todos,
            now_ms=1_000,
            threshold_ms=threshold_ms,
            cooldown_ms=60_000,
        )
        is None
    )
    assert (
        state.maybe_build_idle_todo_nudge(
            has_main_goal=has_main_goal,
            open_todos=open_todos,
            now_ms=1_000_000,
            threshold_ms=threshold_ms,
            cooldown_ms=60_000,
        )
        is None
    )
    assert state.no_goal_since_ms is None


def test_clear_idle_todo_nudge_resets_timer_and_cooldown() -> None:
    """跨生命周期清理（clear_idle_todo_nudge）同时清空计时起点与冷却记录。"""
    state = LeadIdleState()
    assert (
        state.maybe_build_idle_todo_nudge(
            has_main_goal=False, open_todos=["补画墙"], now_ms=1_000, threshold_ms=10_000, cooldown_ms=300_000
        )
        is None
    )
    assert (
        state.maybe_build_idle_todo_nudge(
            has_main_goal=False, open_todos=["补画墙"], now_ms=11_000, threshold_ms=10_000, cooldown_ms=300_000
        )
        is not None
    )
    state.clear_idle_todo_nudge()
    assert state.no_goal_since_ms is None
    assert state.last_todo_nudge_at_ms is None
    # 清理后冷却不再抑制下一次满阈值触发
    assert (
        state.maybe_build_idle_todo_nudge(
            has_main_goal=False, open_todos=["补画墙"], now_ms=12_000, threshold_ms=10_000, cooldown_ms=300_000
        )
        is None
    )
    assert (
        state.maybe_build_idle_todo_nudge(
            has_main_goal=False, open_todos=["补画墙"], now_ms=22_000, threshold_ms=10_000, cooldown_ms=300_000
        )
        is not None
    )
