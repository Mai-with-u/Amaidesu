"""主控态防空转判定的状态属主。

防空转判据、两个时刻的打戳与连续空轮计数原先散在宿主 Agent 的字段和各写入点上，
每新增一个对外发声通道都要实现者自己记得盖发言戳、漏盖即陪聊轮次被误判空转挂起。
收拢到本类后判据成为代码：新增对外发声通道只需在发声落地后调用 note_speech()，
不再各自维护散落的时刻字段。
"""

from __future__ import annotations

from typing import Optional


class LeadIdleState:
    """主控态防空转与有界短休眠状态：连续空轮计数、发言/计数两个时刻、短休眠等待标志。

    防空转判据：主控批次模型没调工具而停下时，用"上次空轮计数之后有没有对外发言"
    区分陪聊/解说间隙与真卡死——发言晚于上次计数则该轮不计空转（说话不算空转）。
    两个时刻由各自的事件发生点打戳：对外发声通道调 note_speech() 记发言时刻，
    count_* 方法在计数的同时刷新计数时刻，因此豁免只对"上次计数之后"的发言生效，
    不会被旧发言无限延续。
    """

    def __init__(self) -> None:
        self._empty_turns: int = 0
        # 最近一次对外发言与最近一次空轮计数的时刻（宿主注入时钟毫秒）：防空转判据的两端
        self._last_speech_at_ms: int = 0
        self._last_idle_count_at_ms: int = 0
        # 有界短休眠：挂起等外部事件时置位，由宿主按其秒级时钟写入唤醒时刻
        self.waiting: bool = False
        self.wakeup_at: Optional[float] = None

    @property
    def empty_turns(self) -> int:
        """当前连续空轮数（只读：计数变化一律经 count_*/reset 方法）。"""
        return self._empty_turns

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

    def reset(self) -> None:
        """清零空轮计数与短休眠等待（收到外部事件、接/退主控等周期复位时调用）。

        两个时刻不在此清零（复位清单历来不动它们）：判据只比较两时刻先后，
        时刻随宿主单调时钟保持可比即可。
        """
        self._empty_turns = 0
        self.waiting = False
        self.wakeup_at = None
