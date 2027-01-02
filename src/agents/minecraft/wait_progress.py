"""挂起等待目标事件期间的进展监视。

游戏 Agent 让出回合等后台目标时，宿主在站桩期间监视目标是否仍在推进：
- 目标状态事件（提问、暂停、恢复、结束）、目标自身步数或动作阶段变化、角色在非急事抢占下的
  实际位移（三维移动不少于 2 格或跨维度），都算有效进展，刷新计时并重置退避；
- 游戏 Agent 主动用 ``maicraft:timer`` 设了未到期的计时器、且在跑目标并非卡在第 0 步被生存急事
  堵死时，尊重它设定的查看间隔，不在闹钟到点前抢先叫醒；
- 同一组目标连续无进展被叫醒后继续等待的，无进展阈值按指数退避拉长（30s → 60s → 120s → 240s），
  一旦目标集合改变或出现任何有效进展即恢复初始阈值。

叫醒只是请模型核对现场的机会：长途游泳、大范围作业仍在正常推进时可继续等待，宿主不替它取消目标。
时刻用注入的单调时钟（秒）；非线程安全，只在 Agent 事件循环里用。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from src.agents.minecraft.furnace_wait import TIMER_ABILITY
from src.agents.minecraft.lead_mode import format_open_todos_clause
from src.agents.minecraft.maicraft import GoalRun

__all__ = [
    "ActiveTimer",
    "POSITION_PROGRESS_BLOCKS",
    "USER_TIMER_SLACK_S",
    "WAIT_PROGRESS_LIMIT_S",
    "WAIT_PROGRESS_MAX_LIMIT_S",
    "Coords",
    "WaitProgress",
    "is_blocked_by_reflex",
    "self_coords",
    "watchdog_wakeup_notice",
]

#: 站桩无进展的初始上限（秒）
WAIT_PROGRESS_LIMIT_S = 30.0
#: 同一组目标连续叫醒时的最大退避上限（秒）：30 -> 60 -> 120 -> 240
WAIT_PROGRESS_MAX_LIMIT_S = 240.0
#: 同一维度内位移达到多少格算一次角色移动进展
POSITION_PROGRESS_BLOCKS = 2.0
#: 游戏 Agent 自设计时器的送达宽限（秒）：留出游戏刻抖动余量，超时仍未响则恢复看门狗兜底
USER_TIMER_SLACK_S = 15.0

#: 维度 + 三维坐标
Coords = Tuple[str, float, float, float]


@dataclass(frozen=True, slots=True)
class ActiveTimer:
    """一条由 ``maicraft:timer`` 登记、尚未到期的活跃等待计时器。"""

    timer_id: int
    due_at: float
    note: str = ""
    work: str = ""
    #: 挂钟域的目标时刻（形如 ``23:25:00``）：登记时按墙钟加剩余秒数换算，供到点通知报出约定时刻
    due_wall_hms: str = ""

    def remaining_seconds(self, now: float) -> float:
        """距离预计到点时刻还剩多少秒（单调时钟域，下限 0）。"""
        return max(0.0, self.due_at - now)


_TIMER_DUE_ID = re.compile(r"计时\s*(\d+)\s*到点")
_STEP_NUMBER = re.compile(r"第\s*(\d+)\s*步")


def self_coords(data: Mapping[str, Any]) -> Optional[Coords]:
    """从 ``observe(self)`` 的 ``data`` 取出 ``(维度, x, y, z)``；缺字段时返回 ``None``。"""
    pos = data.get("position")
    if not isinstance(pos, Mapping):
        return None
    dim = str(pos.get("dimension") or "")
    vals = [pos.get(axis) for axis in ("x", "y", "z")]
    if not dim or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in vals):
        return None
    return dim, float(vals[0]), float(vals[1]), float(vals[2])


def is_blocked_by_reflex(doing: str) -> bool:
    """目标此刻是否正被生存需求的临时任务抢占或处于已暂停态（此时角色位移来自自卫/换气，不算主目标推进）。"""
    text = (doing or "").strip()
    return text.startswith("生存需求的临时任务") or "已暂停" in text


def watchdog_wakeup_notice(
    goal_ids: Sequence[int],
    stalled_s: float,
    *,
    doings: Optional[Mapping[int, str]] = None,
    stop_loss_hint: str = "",
    open_todos: Sequence[str] = (),
) -> str:
    """生成中性的无进展核对提示：陈述等待时长与当前状态，不把取消作为默认导向；命中长搜寻阈值时附带开放式止损建议，有未完成待办时一并附在末尾。"""
    ids_text = ", ".join(str(g) for g in goal_ids)
    detail_parts = [f"{gid}: {text.strip()}" for gid in goal_ids if doings and (text := doings.get(gid, "").strip())]
    status_clause = f"当前状态：{'；'.join(detail_parts)}。" if detail_parts else ""
    extra_hint = stop_loss_hint if stop_loss_hint else ""
    todo_clause = format_open_todos_clause(open_todos)
    todo_suffix = f" {todo_clause}" if todo_clause else ""
    return (
        f"[系统] 挂起的目标（{ids_text}）已 {stalled_s:.0f} 秒未见新事件。{status_clause}"
        "请核对现场进展：若目标仍在正常推进（如长途赶路、连续作业或等待前置完成），"
        "可直接结束本轮继续等待（预计耗时较长也可用 timer 设定下次查看间隔）；"
        f"仅在确认目标确实受阻无法推进时，再调整办法或取消重下。{extra_hint}{todo_suffix}"
    )


class WaitProgress:
    """站桩期间的计时、多维进展识别、自设计时器礼让与指数退避。"""

    def __init__(
        self,
        clock: Callable[[], float],
        limit_s: float = WAIT_PROGRESS_LIMIT_S,
        max_limit_s: float = WAIT_PROGRESS_MAX_LIMIT_S,
        wall_clock_ms: Optional[Callable[[], int]] = None,
    ) -> None:
        self._clock = clock
        self._wall_clock_ms = wall_clock_ms
        self._limit_s = limit_s
        self._max_limit_s = max(limit_s, max_limit_s)
        self._standing_since: Optional[float] = None
        self._progress_by_goal: Dict[int, float] = {}
        self._goal_ids: List[int] = []
        self._anchor_pos: Optional[Coords] = None
        self._goal_doings: Dict[int, str] = {}
        self._alerts: dict[int, int] = {}
        self._active: dict[int, tuple[int, float]] = {}
        # 游戏 Agent 主动设定的 maicraft:timer 活跃计时器（timer_id -> ActiveTimer）
        self._user_timers: Dict[int, ActiveTimer] = {}
        self._synthetic_timer_seq: int = -1

    @property
    def limit_s(self) -> float:
        """基础无进展上限（秒）。"""
        return self._limit_s

    def _due_wall_hms(self, delay_s: float) -> str:
        """按墙钟把 ``delay_s`` 秒后的目标时刻换算成 ``HH:MM:SS``；未注入墙钟时返回空串。"""
        if self._wall_clock_ms is None:
            return ""
        due_ms = self._wall_clock_ms() + int(round(delay_s * 1000))
        return datetime.fromtimestamp(due_ms / 1000).strftime("%H:%M:%S")

    @property
    def current_limit_s(self) -> float:
        """当前生效的无进展上限（秒，含连续叫醒指数退避）。"""
        return min((self._limit(gid) for gid in self._goal_ids), default=self._limit_s)

    def _limit(self, gid: int) -> float:
        return min(self._max_limit_s, self._limit_s * 2 ** min(30, self._alerts.get(gid, 0)))

    @property
    def consecutive_alerts(self) -> int:
        return max(self._alerts.values(), default=0)

    @property
    def standing(self) -> bool:
        """当前是否在站桩（让出回合等目标事件）。"""
        return self._standing_since is not None

    @property
    def goal_ids(self) -> List[int]:
        """这次站桩在等的目标编号。"""
        return list(self._goal_ids)

    def stand(
        self,
        goal_ids: Sequence[int],
        *,
        initial_pos: Optional[Coords] = None,
        initial_doings: Optional[Mapping[int, str]] = None,
    ) -> None:
        """站桩开始：记录目标集合与起始位置/动作基线；若目标集合已变则清空连续退避计数。"""
        now = self._clock()
        self._alerts = {gid: self._alerts.get(gid, 0) for gid in goal_ids}
        self._active = {gid: self._active[gid] for gid in goal_ids if gid in self._active}
        self._standing_since = now
        # 普通聊天或另一个动作完成后再次让出时，不推迟原目标的核实时刻。
        self._progress_by_goal = {gid: self._progress_by_goal.get(gid, now) for gid in goal_ids}
        self._goal_ids = list(goal_ids)
        self._anchor_pos = initial_pos
        self._goal_doings = {}
        if initial_doings:
            for gid, doing in initial_doings.items():
                clean = (doing or "").strip()
                if clean and not is_blocked_by_reflex(clean):
                    self._goal_doings[int(gid)] = clean

    def resume(self) -> None:
        """站桩结束（Agent 醒来做事了；保留同目标退避计数，供确认继续等待时衔接）。"""
        self._standing_since = None
        self._goal_ids = []
        self._anchor_pos = None
        self._goal_doings = {}

    def reset(self, *, timers: bool = True) -> None:
        self.resume()
        self._progress_by_goal.clear()
        self._alerts.clear()
        self._active.clear()
        if timers:
            self.clear_timers()

    def observe_ticks(self, gid: int, ticks: int) -> None:
        # 只有真正推进该目标的游戏刻计入等待，打断、手操和离线时间从样本间隔扣除。
        now = self._clock()
        if gid in self._progress_by_goal:
            previous, at = self._active.get(gid, (ticks, now))
            eligible = max(0, ticks - previous) / 20
            start = self._progress_by_goal[gid]
            self._progress_by_goal[gid] += max(0, now - max(start, at) - eligible)
        self._active[gid] = (ticks, now)

    def note_progress(self, goal_id: Optional[int] = None) -> None:
        if goal_id is None and len(self._goal_ids) == 1:
            goal_id = self._goal_ids[0]
        if goal_id is not None:
            self._alerts.pop(goal_id, None)
            if goal_id in self._progress_by_goal:
                self._progress_by_goal[goal_id] = self._clock()

    def note_alert(self) -> None:
        for gid in self.overdue():
            self._progress_by_goal[gid] = self._clock()
            self._alerts[gid] = self._alerts.get(gid, 0) + 1

    # ---- 自设计时器（maicraft:timer）跟踪 ----

    def absorb_timer(self, run: GoalRun, arguments: Optional[Mapping[str, Any]] = None, *, work: str = "") -> None:
        """吸收一次 ``maicraft:timer`` 执行结果，同步当前挂着的自设计时器预计到期时刻。

        优先使用 Mod 回执里权威的 ``details.pending`` 全量核对（覆盖 set/cancel/list 与回炉计时）；
        老版本或无 ``pending`` 时回退按调用参数（兼容 ``goal.parameters`` 与顶层 ``goal`` 快捷字段）登记或核销。
        """
        if run.ability != TIMER_ABILITY or run.result_status not in ("done", ""):
            return
        now = self._clock()
        result = run.result or {}
        details = result.get("details") if isinstance(result.get("details"), Mapping) else {}
        pending = details.get("pending")
        if isinstance(pending, list):
            # 收到 Mod 回传的完整 pending 清单：以 Mod 权威列表重建本地活跃计时器集合
            updated: Dict[int, ActiveTimer] = {}
            for item in pending:
                if not isinstance(item, Mapping):
                    continue
                tid = item.get("timer_id")
                rem = item.get("remaining_seconds")
                if isinstance(tid, int) and not isinstance(tid, bool) and isinstance(rem, (int, float)):
                    rem_s = float(rem)
                    if rem_s <= 0:
                        continue
                    note = str(item.get("note") or "").strip()
                    old = self._user_timers.get(tid)
                    owner = (
                        old.work
                        if old
                        else work
                        if tid == details.get("timer_id")
                        or (
                            arguments
                            and tid not in self._user_timers
                            and (arguments.get("goal", {}).get("parameters", {}).get("operation") == "set")
                            and len(pending) == 1
                        )
                        else ""
                    )
                    updated[tid] = ActiveTimer(
                        timer_id=tid,
                        due_at=now + rem_s,
                        note=note,
                        work=owner,
                        due_wall_hms=self._due_wall_hms(rem_s),
                    )
            self._user_timers = updated
            return
        goal_arg = (arguments or {}).get("goal") if isinstance(arguments, Mapping) else None
        if not isinstance(goal_arg, Mapping):
            return
        raw_params = goal_arg.get("parameters")
        params: Mapping[str, Any] = raw_params if isinstance(raw_params, Mapping) else {}
        op = str(params.get("operation") or goal_arg.get("operation") or "set").strip().lower()
        if op == "set":
            after_s = params.get("after_seconds")
            if after_s is None:
                after_s = goal_arg.get("after_seconds")
            note = str(params.get("note") or goal_arg.get("note") or details.get("note") or "").strip()
            tid = details.get("timer_id")
            if isinstance(after_s, (int, float)) and not isinstance(after_s, bool) and after_s > 0:
                if not isinstance(tid, int) or isinstance(tid, bool):
                    tid = self._synthetic_timer_seq
                    self._synthetic_timer_seq -= 1
                self._user_timers[tid] = ActiveTimer(
                    timer_id=tid,
                    due_at=now + float(after_s),
                    note=note,
                    work=work,
                    due_wall_hms=self._due_wall_hms(float(after_s)),
                )
        elif op == "cancel":
            tid = params.get("timer_id")
            if tid is None:
                tid = goal_arg.get("timer_id")
            if isinstance(tid, int) and not isinstance(tid, bool):
                self._user_timers.pop(tid, None)

    def timer_due(self, event: Mapping[str, Any]) -> Optional[ActiveTimer]:
        """收到 ``timer_due``：划掉到点的自设计时器并记一次进展，返回被划掉的计时器（认不出时为 ``None``）。

        返回值供到点通知报出该计时的目标时刻；旧版事件没有 ``timer_id`` 或本地没有登记时给 ``None``。
        """
        tid = event.get("timer_id")
        if not isinstance(tid, int) or isinstance(tid, bool):
            matched = _TIMER_DUE_ID.search(str(event.get("message") or ""))
            tid = int(matched.group(1)) if matched is not None else None
        if tid is not None:
            return self._user_timers.pop(tid, None)
        now = self._clock()
        self._user_timers = {k: timer for k, timer in self._user_timers.items() if timer.due_at > now}
        return None

    def clear_timers(self) -> None:
        """换存档、退出主控或收手时清空本地维护的自设计时器集合。"""
        self._user_timers.clear()

    def active_timers(self, work: str | None = None) -> List[ActiveTimer]:
        """返回此刻仍未到点的活跃自设计时器列表（按到期先后排序）。

        到期后立刻不再视为合法等待态，避免 ``timer_due`` 意外丢失时永久静默挂起；
        超出宽限期的过期项同步清理，避免内部字典堆积。
        """
        now = self._clock()
        self._user_timers = {
            tid: timer for tid, timer in self._user_timers.items() if timer.due_at + USER_TIMER_SLACK_S > now
        }
        active = [
            timer for timer in self._user_timers.values() if timer.due_at > now and (work is None or timer.work == work)
        ]
        active.sort(key=lambda item: (item.due_at, item.timer_id))
        return active

    # ---- 位置与目标步数观测 ----

    def observe_state(
        self,
        position: Optional[Coords],
        goal_doings: Optional[Mapping[int, str]] = None,
    ) -> bool:
        """用最新角色坐标与在跑目标 ``doing`` 判断是否产生了新进展；有进展时刷新计时并返回 ``True``。"""
        advanced: set[int] = set()
        active_texts: List[str] = []
        if goal_doings:
            for gid in self._goal_ids or list(goal_doings):
                raw = str(goal_doings.get(gid) or "").strip()
                if not raw:
                    continue
                active_texts.append(raw)
                if is_blocked_by_reflex(raw):
                    continue
                prev = self._goal_doings.get(gid)
                if prev is None:
                    self._goal_doings[gid] = raw
                    # execute 当刻还未写出第 1 步文案、首次核对已走到第 2 步及以后：说明期间已完成前置步骤
                    matched_step = _STEP_NUMBER.search(raw)
                    if matched_step is not None and int(matched_step.group(1)) >= 2:
                        advanced.add(gid)
                elif raw != prev:
                    self._goal_doings[gid] = raw
                    advanced.add(gid)

        if position is not None:
            if self._anchor_pos is None:
                self._anchor_pos = position
            else:
                moved = (
                    position[0] != self._anchor_pos[0]
                    or math.dist(position[1:], self._anchor_pos[1:]) >= POSITION_PROGRESS_BLOCKS
                )
                if moved:
                    # 无论是否被生存急事占着都更新位置锚点，避免急事刚结束时把逃跑位移补算进主目标进展
                    self._anchor_pos = position
                    all_blocked = bool(active_texts) and all(is_blocked_by_reflex(t) for t in active_texts)
                    if not all_blocked and len(self._goal_ids) == 1:
                        advanced.add(self._goal_ids[0])

        for gid in advanced:
            self.note_progress(gid)
        return bool(advanced)

    def overdue(self) -> List[int]:
        """只提示确实没有进展的那几个目标。"""
        now = self._clock()
        return [gid for gid in self._goal_ids if now - self._progress_by_goal.get(gid, now) >= self._limit(gid)]

    # ---- 计时读数 ----

    def standing_seconds(self) -> float:
        """这一段站桩了多久（秒）。"""
        if self._standing_since is None:
            return 0.0
        return max(0.0, self._clock() - self._standing_since)

    def stalled_seconds(self) -> float:
        """距上一次进展过了多久（秒）。"""
        if not self.standing or not self._progress_by_goal:
            return 0.0
        return max(0.0, self._clock() - min(self._progress_by_goal.values()))

    def remaining_seconds(self) -> float:
        """距离当前生效的无进展上限还剩多久（秒；站桩中才有意义）。"""
        now = self._clock()
        return max(
            0.0,
            min(
                (self._limit(gid) - (now - self._progress_by_goal[gid]) for gid in self._goal_ids),
                default=self._limit_s,
            ),
        )

    def past_limit(self) -> bool:
        return self.standing and bool(self.overdue())

    def due(self, goal_doings: Optional[Mapping[int, str]] = None) -> bool:
        return self.past_limit()
