"""主控态防空转判定的状态属主。

防空转判据、两个时刻的打戳与连续空轮计数原先散在宿主 Agent 的字段和各写入点上，
每新增一个对外发声通道都要实现者自己记得盖发言戳、漏盖即陪聊轮次被误判空转挂起。
收拢到本类后判据成为代码：新增对外发声通道只需在发声落地后调用 note_speech()，
不再各自维护散落的时刻字段。
"""

from __future__ import annotations

from typing import Optional, Sequence

from src.agents.minecraft.lead_mode import format_idle_todo_nudge_notice


class LeadIdleState:
    """主控态防空转、短休眠与无主目标待办提醒状态。

    防空转判据：主控批次模型没调工具而停下时，用"上次空轮计数之后有没有对外发言"
    区分陪聊/解说间隙与真卡死——发言晚于上次计数则该轮不计空转（说话不算空转）。
    两个时刻由各自的事件发生点打戳：对外发声通道调 note_speech() 记发言时刻，
    count_* 方法在计数的同时刷新计数时刻，因此豁免只对"上次计数之后"的发言生效，
    不会被旧发言无限延续。

    无主目标待办提醒追踪连续处于"无在跑主目标 + 待办仍有未完成项"的起始单调毫秒时刻
    与上次提醒时刻，按阈值和冷却产出中性事实提醒；外部非目标唤醒调用 reset() 不抹掉
    这段计时，避免周期性静默提醒不断重置无目标计时导致提醒永远无法触发。
    """

    def __init__(self) -> None:
        self._empty_turns: int = 0
        # 最近一次对外发言与最近一次空轮计数的时刻（宿主注入时钟毫秒）：防空转判据的两端
        self._last_speech_at_ms: int = 0
        self._last_idle_count_at_ms: int = 0
        # 有界短休眠：挂起等外部事件时置位，由宿主按其秒级时钟写入唤醒时刻
        self.waiting: bool = False
        self.wakeup_at: Optional[float] = None
        # 主控态连续"无在跑主目标且有待办未完成"的起始单调毫秒时刻与上次提醒时刻
        self._no_goal_since_ms: Optional[int] = None
        self._last_todo_nudge_at_ms: Optional[int] = None

    @property
    def empty_turns(self) -> int:
        """当前连续空轮数（只读：计数变化一律经 count_*/reset 方法）。"""
        return self._empty_turns

    @property
    def no_goal_since_ms(self) -> Optional[int]:
        """当前连续无在跑主目标且有待办未完成的起始单调毫秒时刻（只读）。"""
        return self._no_goal_since_ms

    @property
    def last_todo_nudge_at_ms(self) -> Optional[int]:
        """上次发出无主目标待办提醒的单调毫秒时刻（只读）。"""
        return self._last_todo_nudge_at_ms

    def note_speech(self, now_ms: int) -> None:
        """对外发声落地（直播间口播回执、游戏公屏发言）后调用：记下发言时刻供防空转判定。"""
        self._last_speech_at_ms = now_ms

    def has_speech_since_last_count(self) -> bool:
        """上次空轮计数之后有没有对外发言：有则该轮不计空转。"""
        return self._last_speech_at_ms > self._last_idle_count_at_ms

    def clear_empty_turns(self) -> None:
        """本轮不算空转，只清零计数、不刷新计数基线：模型调了工具，或在跑目标/图纸/炉子/计时器等合法等待。

        不刷新计数时刻：这几种情形不产生新的计数事件，此前积累的发言对之后的轮次仍然有效。
        """
        self._empty_turns = 0

    def count_productive_turn(self, now_ms: int) -> None:
        """记一轮有产出的停轮（上次计数后有过对外发言）：不计空转，清零计数并刷新计数基线。

        刷新计数时刻让下一段空轮从零起算，豁免不会被一段旧发言无限延续。
        """
        self._empty_turns = 0
        self._last_idle_count_at_ms = now_ms

    def count_empty_turn(self, now_ms: int) -> None:
        """记一次空轮：计数加一，并刷新计数基线——此前积累的发言不再为之后的轮次豁免。"""
        self._empty_turns += 1
        self._last_idle_count_at_ms = now_ms

    def note_main_goal_active(self) -> None:
        """有主目标开始或正在运行时调用：清零无主目标起始时刻，结束本段空闲计时。"""
        self._no_goal_since_ms = None

    def note_no_open_todos(self) -> None:
        """待办清单没有未完成项时调用：清零无主目标起始时刻（保留上次提醒时刻以维持冷却约束）。"""
        self._no_goal_since_ms = None

    def clear_idle_todo_nudge(self) -> None:
        """切换主控、换存档、下播或停机时彻底复位无主目标待办提醒的计时与冷却记录。"""
        self._no_goal_since_ms = None
        self._last_todo_nudge_at_ms = None

    def maybe_build_idle_todo_nudge(
        self,
        *,
        has_main_goal: bool,
        open_todos: Sequence[str],
        now_ms: int,
        threshold_ms: int,
        cooldown_ms: int,
    ) -> Optional[str]:
        """评估主控态是否达到"无在跑主目标 + 有未完成待办"提醒条件；满足且过冷却时返回中性提醒文本。

        未达到阈值、有主目标在跑、无未完成待办、阈值关闭或仍在冷却期内时返回 None。
        """
        if threshold_ms <= 0 or has_main_goal:
            self._no_goal_since_ms = None
            return None
        has_open = any(str(item or "").strip() for item in open_todos)
        if not has_open:
            self._no_goal_since_ms = None
            return None
        if self._no_goal_since_ms is None:
            self._no_goal_since_ms = now_ms
            return None
        elapsed_ms = max(0, now_ms - self._no_goal_since_ms)
        if elapsed_ms < threshold_ms:
            return None
        if self._last_todo_nudge_at_ms is not None and max(0, now_ms - self._last_todo_nudge_at_ms) < max(
            0, cooldown_ms
        ):
            return None
        notice = format_idle_todo_nudge_notice(idle_ms=elapsed_ms, open_todos=open_todos)
        if not notice:
            self._no_goal_since_ms = None
            return None
        self._last_todo_nudge_at_ms = now_ms
        return notice

    def reset(self) -> None:
        """清零空轮计数与短休眠等待（收到外部事件、接/退主控等周期复位时调用）。

        两个发言/计数时刻与无主目标待办计时均不在此清零：外部事件唤醒（如周期性静默提醒）
        只复位防空转空轮计数，不应抹掉持续无主目标的累计时长；跨生命周期清理由
        ``clear_idle_todo_nudge()`` 负责。
        """
        self._empty_turns = 0
        self.waiting = False
        self.wakeup_at = None
