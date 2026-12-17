"""进房欢迎协调器：游戏主控态独立轻量欢迎通道的全部协调状态收在一处。

进房欢迎从观众进房到出声要经一条独立于重型 Planner 的轻量通道：进房消息去重
进待迎队列、首人拉起合批循环、循环内等短合并窗（防抖）后取一批未欢迎观众、
批量欢迎全程持串行锁防两批同时调 Replyer 撞词。这条通道的状态——待迎队列、
在途循环任务、防抖窗与等待注入、串行锁——加上欢迎话术要用的两组跨域供数状态
（近 30 秒受击/死亡危急时刻、最近一条游戏进展/解说活动摘要）过去全散在主播
Agent 构造器里声明、在进房回调、身体侧事件、主控切换、换存档各处读写。本模块
把这些状态收拢为属主：

- :class:`EnterWelcomeCoordinator` 持有全部协调状态。进房侧经 :meth:`queue_enter`
  去重入队并按需拉起合批循环；停机/下播/切主控时 :meth:`cancel_sync`（同步取消，
  供同步状态回调）或 :meth:`cancel_and_wait`（取消并等退出）清场；
- 游戏侧供数走动词化入口：身体侧高危事件经 :meth:`note_danger` 写危急时刻，
  里程碑/解说经 :meth:`note_activity` 记活动摘要（含术语脱敏），死亡/切维度/
  换存档经 :meth:`clear_activity` / :meth:`clear_danger` 失效旧值。

欢迎门禁（运行中 + 开播中 + 非维护非候场 + 非收尾 + 游戏主控）读的是主播 Agent
的流程状态，不属本模块：构造时以 ``should_welcome`` 可调用注入，循环在防抖前后
各查一次。欢迎话术的生成与播报（身份核查、实时现场、Replyer 调用）在主播 Agent
侧的 enter_welcome 簇，循环经 ``is_welcomed`` 与 ``speak_batch`` 可调用回调。
"""

from __future__ import annotations

import asyncio
from typing import Awaitable, Callable, List, Optional, Tuple

from src.modules.logging import get_logger

from .game_now import scrub_game_readings
from .room_state import ENTER_RENDER_CAP

__all__ = ["EnterWelcomeCoordinator"]


class EnterWelcomeCoordinator:
    """持有进房欢迎全部协调状态：待迎队列、在途合批循环、防抖窗、串行锁与危急/活动供数。"""

    def __init__(
        self,
        *,
        clock: Callable[[], int],
        debounce_ms: int,
        wait: Optional[Callable[[int], Awaitable[None]]] = None,
        should_welcome: Callable[[], bool],
        is_welcomed: Callable[[str, str], bool],
        speak_batch: Callable[[List[Tuple[str, str]]], Awaitable[None]],
    ) -> None:
        self._clock = clock
        # 短合并窗时长（毫秒）与可选的等待注入（测试用假时钟代替真实 sleep）
        self._debounce_ms = max(0, int(debounce_ms))
        self._wait = wait
        # 欢迎门禁（主播流程态判定）与批量欢迎回调由主播 Agent 注入
        self._should_welcome = should_welcome
        self._is_welcomed = is_welcomed
        self._speak_batch = speak_batch
        self._logger = get_logger("StreamerAgent.EnterWelcomeCoordinator")
        # 待迎队列：(user_id, user_name)，按用户去重，先到先迎
        self._pending: List[Tuple[str, str]] = []
        # 在途合批欢迎循环任务（无人排队时为 None，退出或取消时自清）
        self._task: Optional[asyncio.Task[None]] = None
        # 批量欢迎串行锁：避免短时间内两批欢迎同时调 Replyer 撞词
        self._lock = asyncio.Lock()
        # 最近受击/战斗/急救/死亡危急态时刻与来源：供欢迎话术在危急窗内切为极简纯打招呼
        self._last_danger_ms: int = 0
        self._last_danger_reason: str = ""
        # 最近一条非报错游戏进展或实况解说摘要及时刻：供欢迎话术对齐当下活动（零 I/O 快照）
        self._activity_summary: str = ""
        self._activity_ms: int = 0

    @property
    def task(self) -> Optional[asyncio.Task[None]]:
        """在途合批欢迎循环任务（只读观察，测试与停机收尾用）。"""
        return self._task

    @property
    def batch_lock(self) -> asyncio.Lock:
        """批量欢迎串行锁：批量话术生成与播报全程持锁，防两批同时调 Replyer 撞词。"""
        return self._lock

    @property
    def pending_entries(self) -> List[Tuple[str, str]]:
        """待迎队列快照（只读观察）。"""
        return list(self._pending)

    @property
    def last_danger_ms(self) -> int:
        """最近一次身体侧危急事件的时刻（毫秒；未发生过为 0）。"""
        return self._last_danger_ms

    @property
    def last_danger_reason(self) -> str:
        """最近一次身体侧危急事件的来源（died / attacked / reflex）。"""
        return self._last_danger_reason

    @property
    def latest_activity_summary(self) -> str:
        """最近一条游戏进展或实况解说摘要（无记录为空串）。"""
        return self._activity_summary

    @property
    def latest_activity_ms(self) -> int:
        """最近一条活动摘要的记录时刻（毫秒；无记录为 0）。"""
        return self._activity_ms

    def note_danger(self, at_ms: int, reason: str) -> None:
        """记录一次身体侧危急事件（高危受击/本能急救/意外阵亡）：取较晚时刻并刷新来源。"""
        self._last_danger_ms = max(self._last_danger_ms, at_ms)
        self._last_danger_reason = reason

    def clear_danger(self) -> None:
        """清空危急态时刻与来源（换存档、主控切换等"旧危险与新处境无关"场景）。"""
        self._last_danger_ms = 0
        self._last_danger_reason = ""

    def note_activity(self, summary: str, *, at_ms: int) -> None:
        """零 I/O 记录最近一条游戏进展或实况解说摘要及时间，供轻量进房欢迎对齐当下活动。"""
        cleaned = scrub_game_readings(summary).strip()
        if not cleaned:
            return
        if at_ms >= self._activity_ms:
            self._activity_summary = cleaned
            self._activity_ms = at_ms

    def clear_activity(self) -> None:
        """清空活动摘要（死亡、切维度、换存档、主控切换后旧摘要立即失效，防欢迎复述过时计划）。"""
        self._activity_summary = ""
        self._activity_ms = 0

    def queue_enter(self, user_id: str, user_name: str) -> None:
        """观众进房：按用户去重加入待迎队列，无人排队时拉起合批欢迎循环任务。"""
        key = user_id or user_name.lower()
        if not any((uid or uname.lower()) == key for uid, uname in self._pending):
            self._pending.append((user_id, user_name))
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run_loop(), name="StreamerAgent.enter_welcome")

    def cancel_sync(self) -> None:
        """同步取消在途欢迎循环并清空待迎队列（供同步状态切换回调调用）。"""
        self._pending.clear()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()

    async def cancel_and_wait(self) -> None:
        """取消在途欢迎循环并等待退出（停机、下播或新开场清场时调用，幂等）。"""
        self._pending.clear()
        task = self._task
        self._task = None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _run_loop(self) -> None:
        """游戏主控态进房合批欢迎循环：等待短合并窗后将同批刚进房观众交由回调合为一句播报。"""
        current_task = asyncio.current_task()
        try:
            while self._pending and self._should_welcome():
                if self._debounce_ms > 0:
                    if self._wait is not None:
                        await self._wait(self._debounce_ms)
                    else:
                        await asyncio.sleep(self._debounce_ms / 1000.0)
                if not self._should_welcome():
                    self._pending.clear()
                    return
                # 取出本批尚未被其他路径欢迎的观众，单批最多 ENTER_RENDER_CAP 位防点名过长
                batch_entries: List[Tuple[str, str]] = []
                seen_keys: set[str] = set()
                while self._pending and len(batch_entries) < ENTER_RENDER_CAP:
                    uid, uname = self._pending.pop(0)
                    if not uname or self._is_welcomed(uid, uname):
                        continue
                    key = uid or uname.lower()
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    batch_entries.append((uid, uname))
                if not batch_entries:
                    continue
                await self._speak_batch(batch_entries)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 轻量欢迎异常隔离，绝不阻断事件循环
            self._logger.exception(f"游戏主控轻量进房欢迎循环异常: {exc}")
        finally:
            if self._task is current_task:
                self._task = None
