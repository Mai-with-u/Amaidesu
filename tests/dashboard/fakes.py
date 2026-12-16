"""dashboard API 测试的假对象（全库只此一份，别在测试文件里现写）。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any


def database_stub(**repos: Any) -> SimpleNamespace:
    """存储门面替身：属性名与 SQLiteDatabase 门面一致（sessions / viewers / chat / ...）。

    ``DashboardServer(database=database_stub(...))`` 的测试装配入口；
    api 层经 ``server.repo(<属性名>)`` 取到对应替身仓储。
    """
    return SimpleNamespace(**repos)


class FakeClipSelector:
    """AI 选段替身：返回预设提议或抛预设错误，记录调用（ClippingService(selector=) 接缝用）。

    提议对象只需带 start_ms/end_ms/title/reason 属性（service 落库时逐个取值）。
    ``calls`` 记场次主键、``hints`` 记同序的运营补充指示（透传校验用）。
    """

    def __init__(self, *, suggestions: list[Any] | None = None, error: Exception | None = None) -> None:
        self.suggestions = suggestions if suggestions is not None else []
        self.error = error
        self.calls: list[int] = []
        self.hints: list[str] = []

    async def select(self, *, live_session_id: int, selection_hint: str = "") -> list[Any]:
        self.calls.append(live_session_id)
        self.hints.append(selection_hint)
        if self.error is not None:
            raise self.error
        return self.suggestions
