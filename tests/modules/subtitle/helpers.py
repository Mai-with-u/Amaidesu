"""字幕模块测试假对象。"""

from __future__ import annotations

from typing import Any, Callable, List, Optional


class FakeScheduler:
    """段切换兜底定时器替身：记录调度请求，测试显式触发，时间不真实流逝。"""

    def __init__(self) -> None:
        self._entries: List[dict] = []

    def schedule(self, delay_ms: int, callback: Callable[[], None]) -> Callable[[], None]:
        entry = {"delay_ms": delay_ms, "callback": callback, "cancelled": False, "fired": False}
        self._entries.append(entry)

        def cancel() -> None:
            entry["cancelled"] = True

        return cancel

    def pending(self) -> List[dict]:
        """当前未取消、未触发的定时请求。"""
        return [entry for entry in self._entries if not entry["cancelled"] and not entry["fired"]]

    def fire_next(self) -> Optional[dict]:
        """按调度顺序触发下一个未取消的定时；无定时可触发时返回 None。"""
        for entry in self._entries:
            if not entry["cancelled"] and not entry["fired"]:
                entry["fired"] = True
                entry["callback"]()
                return entry
        return None

    def delays(self) -> List[int]:
        """全部调度请求的延时毫秒表（含已取消/已触发的，按调度序）。"""
        return [entry["delay_ms"] for entry in self._entries]


class AutoFireScheduler(FakeScheduler):
    """与假钟联动的自动开火调度器：时钟越过 deadline 即触发回调。

    包装 :class:`FakeScheduler`，每个定时请求记录排程时刻 + 延时的绝对
    deadline；:meth:`fire_due` 按到期顺序触发所有已到期且未取消的回调。
    回调里会重排新定时，因此循环触发直到无到期者——次数上限防重入死循环。
    """

    def __init__(self, clock: Any) -> None:
        super().__init__()
        self._clock = clock

    def schedule(self, delay_ms: int, callback: Callable[[], None]) -> Callable[[], None]:
        cancel = super().schedule(delay_ms, callback)
        self._entries[-1]["deadline_ms"] = self._clock.now_ms() + delay_ms
        return cancel

    def fire_due(self, max_rounds: int = 100) -> int:
        """触发全部已到期定时（含触发过程中新排到期的）；返回触发次数。"""
        fired = 0
        while fired < max_rounds:
            due = [entry for entry in self.pending() if entry["deadline_ms"] <= self._clock.now_ms()]
            if not due:
                return fired
            entry = min(due, key=lambda e: e["deadline_ms"])
            entry["fired"] = True
            entry["callback"]()
            fired += 1
        return fired


class FakeModuleLogger:
    """ModuleLogger 替身：只提供跟随器用到的 debug/warning，均不输出。"""

    def debug(self, msg: str) -> None: ...

    def warning(self, msg: str) -> None: ...
