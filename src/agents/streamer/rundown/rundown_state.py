"""流程单（Rundown）运行时状态机

本模块是 ``RundownState``——流程单运行时**唯一变更边界**。

设计要点
- **可变字段仅五个**（公开四个 + 5th 进度锚点）：``rundown`` / ``index`` /
  ``segment_started_at_ms`` / ``paused_at_ms`` / ``rundown_started_at_ms``。
  加上若干私有字段（累计暂停 ms / 推进历史 deque / 注入时钟 / 注入回调）。
- **status 派生**：``"idle"`` / ``"armed"`` / ``"running"`` / ``"paused"`` /
  ``"done"`` 由上述字段即时算出，不另存枚举。
- **"场"对齐直播的"场"**：``load()`` 只装载结构不起算（双锚点保持
  ``None``，派生为 ``armed`` 待开播态）；``begin()`` 在开播时刻起算，
  ``goto`` / ``next`` / ``append_segment`` 在 armed 态实际推进时隐含起算。
  提前开机调试不虚涨整场进度。
- **变更方法统一五步走**：validate → mutate → append transition →
  emit ``rundown.changed`` → invoke ``on_changed``。
- **拒绝结构化**：未知环节 id / 未达 ``min_duration_ms`` 不抛异常，返回
  ``RundownReject``（含可用 id 列表 / 剩余等待 ms）——调用方拿到后注入
  Agent 上下文自纠。
- **可注入时钟**：方法 ``now_ms`` 参数 > ``clock()`` > 真实 ``now_ms``。
- **纯内存状态机**：本类自身不直连数据库，运行进度快照与变更事实行由外层 ``RundownCoordinator`` 异步直写持久化并支持崩溃恢复。
- **依赖注入**：``emit`` / ``on_changed`` / ``clock`` / ``remaining_beats_fn`` 均关键字参数可空，
  全部 fail-soft（None → no-op）；不依赖 ProactiveTrigger / 工具 / 配置 / Dashboard。

不在此处
- 调度循环（节奏提醒由 ProactiveTrigger 的 ``rundown_overdue`` 触发源承担）
- 工具调用接口（控制动作经 ``RundownControlTool`` 触达）
- 数据库 IO（落库与恢复由 ``RundownCoordinator`` 承担）
- EventBus 订阅（仅 `` emit ``，不订阅）
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, List, Literal, Optional, cast

from src.modules.logging import get_logger
from src.modules.storage.models.rundown import Rundown, RundownInstance, RundownSegment
from src.modules.utils.time_utils import now_ms as _real_now_ms


__all__ = [
    "RundownActor",
    "RundownReject",
    "RundownState",
    "SEGMENTS_MAX",
    "TRANSITIONS_MAXLEN",
]


# ---------------------------------------------------------------------------
# 拒绝结构（变更方法返回类型）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RundownReject:
    """变更方法拒绝的结构化原因。

    Attributes:
        reason: 人类可读原因码（如 ``"unknown_segment_id"`` / ``"min_duration_not_met"`` /
            ``"unspoken_beats_remaining"`` / ``"already_done"`` / ``"not_running"`` /
            ``"not_paused"`` / ``"blank_title_target"``）
        available_ids: 当前流程单的全部环节 id（未知 id 拒绝时填充）
        remaining_ms: 距 ``min_duration_ms`` 还差多少 ms（``min_duration`` 拒绝时填充）
        remaining_beats: 当前环节尚未展开聊过的提纲要点列表（``unspoken_beats_remaining`` 拒绝时填充）
    """

    reason: str
    available_ids: List[str] = field(default_factory=list)
    remaining_ms: int = 0
    remaining_beats: List[str] = field(default_factory=list)


def _blank_title_reject(segment: RundownSegment) -> Optional[RundownReject]:
    """空标题目标门禁（纵深防御）：``next`` / ``goto`` 的目标段标题必须非空。

    标题非空已由 ``RundownSegment`` 模型层校验拦住正常入口；此处拦绕过
    校验的脏数据形态（历史存量 / 原地改写的鸭子实例）。收敛在状态机
    （唯一变更边界）后，Agent 工具与 Dashboard 手动两条通路同拦。
    """
    if segment.title.strip():
        return None
    return RundownReject(reason="blank_title_target")


# ---------------------------------------------------------------------------
# 推进历史环形缓冲容量
# ---------------------------------------------------------------------------


#: 推进历史环形缓冲容量（最近 50 条；超出时 deque 自动丢弃最早条目）。
#: 用于 Dashboard 调试可观察性：展示"为什么跳到这里 / 上一段停留多久"。
TRANSITIONS_MAXLEN: int = 50


# ---------------------------------------------------------------------------
# 触发主体（by）：goto / next / pause / resume 的入参白名单
# ---------------------------------------------------------------------------


#: 触发主体类型。``"agent"``=Agent 工具 / ``"human"``=Dashboard 手动 / ``"system"``=装配层。
RundownActor = Literal["agent", "human", "system"]

_VALID_BY: frozenset[str] = frozenset({"agent", "human", "system"})

#: ``min_duration_ms`` 守卫只约束 Agent 抢跑；human / system（导演与装配层）免检
_MIN_GUARD_BY: frozenset[str] = frozenset({"agent"})

#: restart 的独立白名单：单的生死归导演（human / system），Agent 在单内自主但无权重开
_RESTART_VALID_BY: frozenset[str] = frozenset({"human", "system"})

#: begin 的独立白名单：起算是场次边界事件（开播翻转），归装配层（system）；
#: 导演也可手动预演起算（human）。Agent 无权——何时开播不是它说了算
_BEGIN_VALID_BY: frozenset[str] = frozenset({"system", "human"})

#: append 的独立白名单：追加是 Agent 的计划扩展权（导演改单走编辑界面直写通道）
_APPEND_VALID_BY: frozenset[str] = frozenset({"agent"})

#: insert 的独立白名单：插话题是导演的应急编排权（冷场时在当前环节后插一次性环节）
_INSERT_VALID_BY: frozenset[str] = frozenset({"human"})

#: 单场流程单环节总数上限：防止 Agent 无限追加把情境文本撑爆
SEGMENTS_MAX: int = 20


def _format_duration_ms(ms: int) -> str:
    """毫秒时长的口语化渲染（分钟粒度；不足 1 分钟显示秒）。"""
    if ms <= 0:
        return "0 秒"
    minutes = ms / 60_000
    if minutes >= 1:
        return f"约 {round(minutes)} 分钟"
    return f"约 {max(1, round(ms / 1000))} 秒"


# ---------------------------------------------------------------------------
# RundownState
# ---------------------------------------------------------------------------


# 注入契约：emit 为同步回调（接线层负责桥接到 EventBus 的异步 emit）；
# on_changed 用于上层（ProactiveTrigger）置位 proactive 待决信号
EmitFn = Callable[[str, Any], None]
ChangedFn = Callable[[str, str], None]
ClockFn = Callable[[], int]
RemainingBeatsFn = Callable[[str, List[str]], List[str]]


class RundownState:
    """流程单运行时状态机——唯一变更边界。

    非线程安全；仅在 StreamerAgent 单一 asyncio 事件循环内使用。
    通过方法调用驱动，**不**订阅 EventBus。

    Attributes:
        status: 派生状态（``"idle"`` / ``"armed"`` / ``"running"`` / ``"paused"`` / ``"done"``）
        rundown: 当前流程单（``None`` = 未启用）
        index: 当前环节下标（``-1``=未开始，``len(segments)``=已结束）
        segment_started_at_ms: 当前环节开始锚点（Unix 毫秒；``None`` = 尚未起算）
        paused_at_ms: 非空 = 暂停中（计时冻结）
        rundown_started_at_ms: 整场时间轴锚点——``begin()`` 起算时记录
            （``None`` = 已装载未开播，armed 态）
    """

    def __init__(
        self,
        *,
        emit: Optional[EmitFn] = None,
        on_changed: Optional[ChangedFn] = None,
        clock: Optional[ClockFn] = None,
        remaining_beats_fn: Optional[RemainingBeatsFn] = None,
    ) -> None:
        """Args:
        emit: 同步事件回调 ``(event_name: str, payload) -> None``，
            接收 ``RundownChangedPayload`` 实例；接线层负责桥接到 EventBus
            的异步 emit。``None`` 表示不发射（fail-soft）。
        on_changed: 同步状态切换通知 ``(segment_id: str, by: str) -> None``，
            用于上层（如 ProactiveTrigger）置位 ``rundown_pending`` 信号。
            ``None`` 表示不通知（fail-soft）。
        clock: 可选时钟回调（无参 → int 毫秒）。优先级：方法参数 ``now_ms``
            > ``clock()`` > 真实 ``now_ms``。``None`` 表示使用真实时钟。
        remaining_beats_fn: 可选的剩余未聊提纲要点查询回调 ``(segment_id, beats) -> unspoken``，
            装配话头工作台时注入；未注入时回退使用本类内置完成索引表。
        """
        self.rundown: Optional[Rundown] = None
        self.index: int = -1
        self.segment_started_at_ms: Optional[int] = None
        self.paused_at_ms: Optional[int] = None
        self.rundown_started_at_ms: Optional[int] = None

        self._accumulated_pause_ms: int = 0
        # 整场累计暂停时长：与环节累计同源（同一 paused_at_ms 区间）但独立累计，
        # 不随 goto/next/renew 的环节切换清零——整场进度口径据此扣除暂停
        self._accumulated_session_pause_ms: int = 0
        self._transitions: Deque[Dict[str, Any]] = deque(maxlen=TRANSITIONS_MAXLEN)
        self._completed_beats: Dict[str, set[int]] = {}

        self._clock: Optional[ClockFn] = clock
        self._emit: Optional[EmitFn] = emit
        self._on_changed: Optional[ChangedFn] = on_changed
        self._remaining_beats_fn: Optional[RemainingBeatsFn] = remaining_beats_fn
        self._logger = get_logger("RundownState")

    def set_remaining_beats_provider(self, fn: Optional[RemainingBeatsFn]) -> None:
        """设置或替换当前环节未聊提纲要点的查询回调（供话头工作台接线）。"""
        self._remaining_beats_fn = fn

    def mark_beat_done(self, beat_index: Optional[int] = None) -> None:
        """内置提纲要点完成标记：未传下标时按序将当前环节首个未完成要点记为已聊。"""
        seg = self.current_segment
        if seg is None or not seg.beats:
            return
        done = self._completed_beats.setdefault(seg.id, set())
        if beat_index is not None:
            if 0 <= beat_index < len(seg.beats):
                done.add(beat_index)
            return
        for idx in range(len(seg.beats)):
            if idx not in done:
                done.add(idx)
                return

    def _get_remaining_beats(self, seg: RundownSegment) -> List[str]:
        """查询指定环节尚未展开聊过的提纲要点列表。"""
        if not seg.beats:
            return []
        if self._remaining_beats_fn is not None:
            try:
                return list(self._remaining_beats_fn(seg.id, list(seg.beats)))
            except Exception as exc:
                self._logger.warning(f"查询剩余提纲要点回调异常，降级放行: {exc}", exc=True)
                return []
        done = self._completed_beats.get(seg.id, set())
        return [beat for idx, beat in enumerate(seg.beats) if idx not in done]

    def _unspoken_beats_reject(self, *, by: str, force: bool, now: int) -> Optional[RundownReject]:
        """防早退护栏：Agent 普通 next 在环节未超时且仍有未聊 beats 时结构化拒绝。"""
        if by not in _MIN_GUARD_BY or force:
            return None
        seg = self.current_segment
        if seg is None or not seg.beats:
            return None
        # 环节停留已达或超出预期时长时不再拦阻，避免超时仍无法收尾切换
        if self._segment_elapsed_ms(now) >= seg.expected_ms:
            return None
        unspoken = self._get_remaining_beats(seg)
        if unspoken:
            return RundownReject(reason="unspoken_beats_remaining", remaining_beats=unspoken)
        return None

    # ------------------------------------------------------------------
    # 时钟与派生状态
    # ------------------------------------------------------------------

    def _resolve_now(self, now_ms: Optional[int]) -> int:
        """解析可选的 ``now_ms``：参数 > 注入回调 > 真实时钟。"""
        if now_ms is not None:
            return now_ms
        if self._clock is not None:
            return self._clock()
        return _real_now_ms()

    @property
    def status(self) -> str:
        """派生状态：``"idle"`` / ``"armed"`` / ``"running"`` / ``"paused"`` / ``"done"``。

        armed = 已装载待开播（双锚点 ``None``），起算后进入 running；
        派生顺序保证 paused / done 等既有态的判定不受影响。
        """
        if self.rundown is None:
            return "idle"
        if self.rundown_started_at_ms is None:
            return "armed"
        if self.paused_at_ms is not None:
            return "paused"
        if self.index >= len(self.rundown.segments):
            return "done"
        return "running"

    @property
    def current_segment_id(self) -> str:
        """当前环节 id（``index < 0`` 或 ``>= total`` 时返回空字符串）。"""
        if self.rundown is None or self.index < 0 or self.index >= len(self.rundown.segments):
            return ""
        return self.rundown.segments[self.index].id

    @property
    def current_segment(self) -> Optional[RundownSegment]:
        """当前环节对象（无则返回 ``None``）。"""
        if self.rundown is None or self.index < 0 or self.index >= len(self.rundown.segments):
            return None
        return self.rundown.segments[self.index]

    def _segment_elapsed_ms(self, now: int) -> int:
        """当前环节已用时长（扣除累计暂停；暂停中以 paused_at_ms 为基准冻结）。

        未起算（锚点 ``None``，armed 态）返回 0——环节剩余自然等于完整预期时长。
        """
        if self.current_segment is None or self.segment_started_at_ms is None:
            return 0
        effective_now = self.paused_at_ms if self.paused_at_ms is not None else now
        return max(0, effective_now - self.segment_started_at_ms - self._accumulated_pause_ms)

    def _begin_if_armed(self, now: int) -> None:
        """armed 态隐含起算：双锚点置为 ``now``，不发单独 begin 事件。

        供 ``goto`` / ``next`` / ``append_segment`` 在 armed 态实际推进前调用——
        首条事实行的 action 即其自身动作，起算事实由首行的时间戳承载。
        """
        if self.rundown_started_at_ms is None:
            self.rundown_started_at_ms = now
            self.segment_started_at_ms = now

    def _min_duration_reject(self, *, by: str, now: int) -> Optional[RundownReject]:
        """Agent 抢跑守卫：``min_duration_ms`` 只约束 ``by="agent"``（导演/装配层免检）。

        当前环节未设下界、无当前环节、或停留已达标时返回 ``None``（放行）。
        armed 态（未起算，elapsed=0）对 Agent 一律按下界未达拒绝——还没开播
        无"已停留"可言，抢跑守卫按最保守口径执行。
        """
        if by not in _MIN_GUARD_BY:
            return None
        seg = self.current_segment
        if seg is None or seg.min_duration_ms is None:
            return None
        elapsed = self._segment_elapsed_ms(now)
        if elapsed < seg.min_duration_ms:
            return RundownReject(
                reason="min_duration_not_met",
                remaining_ms=seg.min_duration_ms - elapsed,
            )
        return None

    def _settle_pause_if_paused(self, now: int) -> None:
        """结算进行中的暂停区间：把 ``now - paused_at_ms`` 同时累加进环节累计与
        整场累计，并解除暂停冻结（``paused_at_ms = None``）。

        环节切换 / 整场定义替换在清暂停锚点前必须先经此结算，否则暂停时长
        既不进环节累计也不进整场累计，直接蒸发（进度与已播时长虚涨）。
        """
        if self.paused_at_ms is None:
            return
        delta = max(0, now - self.paused_at_ms)
        self._accumulated_pause_ms += delta
        self._accumulated_session_pause_ms += delta
        self.paused_at_ms = None

    # ------------------------------------------------------------------
    # 变更方法：validate → mutate → record → emit → notify
    # ------------------------------------------------------------------

    def load(self, rundown: Rundown, *, now_ms: Optional[int] = None) -> None:
        """装载流程单定义，重置游标到首段（index=0），清空暂停与环节/整场累计暂停时长。

        **只装载结构，不起算**：双锚点保持 ``None``，状态派生为 ``armed``
        （已装载待开播）——流程单的"场"对齐直播的"场"，提前开机调试不
        虚涨整场进度。起算由 :meth:`begin`（开播时刻）或 armed 态的实际
        推进隐含完成。

        总是允许（无前置条件）；调用方应在状态未启用时调一次。
        """
        self.rundown = rundown
        self.index = 0
        now = self._resolve_now(now_ms)
        self.segment_started_at_ms = None
        self.rundown_started_at_ms = None
        self.paused_at_ms = None
        self._accumulated_pause_ms = 0
        self._accumulated_session_pause_ms = 0
        self._completed_beats.clear()

        first = rundown.segments[0]
        self._apply_change(
            action="load",
            segment_id=first.id,
            segment_title=first.title,
            by="system",
            now_ms=now,
        )

    def begin(self, *, by: str, now_ms: Optional[int] = None) -> Optional[RundownReject]:
        """起算整场：双锚点置为 ``now``（armed → running），计时从此刻开始。

        仅 armed 态合法——已在计时（running / paused）或已结束（done）的
        场次重复起算被结构化拒绝（``already_begun``）；未加载同样拒绝。

        ``by`` 用独立白名单：``"system"``（装配层在 live.started 翻转处调用）
        或 ``"human"``（导演手动预演起算）；``"agent"`` 抛 ``ValueError``——
        何时开播不是 Agent 的决定。
        """
        if by not in _BEGIN_VALID_BY:
            raise ValueError(f"RundownState.begin: 非法 by={by!r}，仅接受 {_BEGIN_VALID_BY}")
        if self.rundown is None:
            return RundownReject(reason="no_rundown_loaded")
        if self.rundown_started_at_ms is not None:
            return RundownReject(reason="already_begun")
        now = self._resolve_now(now_ms)
        self.rundown_started_at_ms = now
        self.segment_started_at_ms = now
        first = self.rundown.segments[self.index] if 0 <= self.index < len(self.rundown.segments) else None
        self._apply_change(
            action="begin",
            segment_id=first.id if first is not None else "",
            segment_title=first.title if first is not None else "",
            by=cast(RundownActor, by),
            now_ms=now,
        )
        return None

    def goto(
        self,
        segment_id: str,
        *,
        by: str,
        now_ms: Optional[int] = None,
    ) -> Optional[RundownReject]:
        """跳到指定环节 id（不限方向）。

        ``by`` 仅接受 ``"agent"`` / ``"human"`` / ``"system"``，其他值抛
        ``ValueError``（程序员错误，不走结构化拒绝通道）。

        Returns:
            ``None`` 表示接受；``RundownReject`` 表示拒绝（不变更、不发事件）。
        """
        if by not in _VALID_BY:
            raise ValueError(f"RundownState.goto: 非法 by={by!r}，仅接受 {_VALID_BY}")
        by_actor = cast(RundownActor, by)
        if self.rundown is None:
            return RundownReject(reason="no_rundown_loaded")
        available = [seg.id for seg in self.rundown.segments]
        if segment_id not in available:
            return RundownReject(
                reason="unknown_segment_id",
                available_ids=available,
            )
        target_seg = next(seg for seg in self.rundown.segments if seg.id == segment_id)
        reject = _blank_title_reject(target_seg)
        if reject is not None:
            return reject

        now = self._resolve_now(now_ms)
        reject = self._min_duration_reject(by=by, now=now)
        if reject is not None:
            return reject

        target_idx = self.rundown.segments.index(target_seg)
        # armed 态实际推进隐含起算：双锚点 = 动作时刻，不发单独 begin 事件
        self._begin_if_armed(now)
        # 暂停态下切换环节先结算暂停时长（进整场累计，不蒸发）
        self._settle_pause_if_paused(now)
        self.index = target_idx
        self.segment_started_at_ms = now
        # 跳到目标后清空暂停计时与目标段提纲进度（目标段是新一段计时）
        self.paused_at_ms = None
        self._accumulated_pause_ms = 0
        self._completed_beats.pop(target_seg.id, None)

        self._apply_change(
            action="goto",
            segment_id=target_seg.id,
            segment_title=target_seg.title,
            by=by_actor,
            now_ms=now,
        )
        return None

    def next(
        self,
        *,
        by: str,
        force: bool = False,
        now_ms: Optional[int] = None,
    ) -> Optional[RundownReject]:
        """顺序推进到下一环节。

        - 若当前为末段（``index == total - 1``）：finish——``index = total``，
          发 ``rundown.changed``（``segment_id=""``，``index == total``）。
        - 若已 done（``index >= total``）：结构化拒绝。
        - Agent 调用且 ``force=False`` 时，若当前环节未超时且仍有未聊提纲要点，
          返回 ``unspoken_beats_remaining`` 结构化拒绝并附剩余要点。
        - 其他：推进到 ``index + 1``，发事件。
        """
        if by not in _VALID_BY:
            raise ValueError(f"RundownState.next: 非法 by={by!r}，仅接受 {_VALID_BY}")
        by_actor = cast(RundownActor, by)
        if self.rundown is None:
            return RundownReject(reason="no_rundown_loaded")
        total = len(self.rundown.segments)

        now = self._resolve_now(now_ms)
        reject = self._min_duration_reject(by=by, now=now)
        if reject is not None:
            return reject

        if self.index >= total:
            return RundownReject(reason="already_done")

        reject = self._unspoken_beats_reject(by=by, force=force, now=now)
        if reject is not None:
            return reject
        if self.index == total - 1:
            # finish：游标推到 total（status 派生为 done），发完成事件；
            # armed 态先隐含起算（单环节单直接被推完的边角）；
            # 暂停态下先结算暂停时长（进整场累计，不蒸发）
            self._begin_if_armed(now)
            self._settle_pause_if_paused(now)
            self.index = total
            self.paused_at_ms = None
            self._apply_change(
                action="finish",
                segment_id="",
                segment_title="",
                by=by_actor,
                now_ms=now,
            )
            return None

        # 普通推进（armed 态先隐含起算；暂停态下先结算暂停时长，进整场累计不蒸发）
        target_idx = self.index + 1
        target_seg = self.rundown.segments[target_idx]
        reject = _blank_title_reject(target_seg)
        if reject is not None:
            return reject
        self._begin_if_armed(now)
        self._settle_pause_if_paused(now)
        self.index = target_idx
        self.segment_started_at_ms = now
        self.paused_at_ms = None
        self._accumulated_pause_ms = 0
        self._completed_beats.pop(target_seg.id, None)
        self._apply_change(
            action="next",
            segment_id=target_seg.id,
            segment_title=target_seg.title,
            by=by_actor,
            now_ms=now,
        )
        return None

    def pause(self, *, by: str, now_ms: Optional[int] = None) -> Optional[RundownReject]:
        """暂停计时（仅在 running 时合法；paused / done / idle 均拒绝）。"""
        if by not in _VALID_BY:
            raise ValueError(f"RundownState.pause: 非法 by={by!r}，仅接受 {_VALID_BY}")
        if self.status != "running":
            return RundownReject(reason="not_running")
        self.paused_at_ms = self._resolve_now(now_ms)
        self._apply_change(
            action="pause",
            segment_id=self.current_segment_id,
            segment_title=self.current_segment.title if self.current_segment else "",
            by=cast(RundownActor, by),
            now_ms=self.paused_at_ms,
        )
        return None

    def resume(self, *, by: str, now_ms: Optional[int] = None) -> Optional[RundownReject]:
        """恢复计时（仅在 paused 时合法；把 ``now - paused_at_ms`` 计入环节累计与整场累计）。

        注：resume() 不重置 ``segment_started_at_ms``——它把暂停期间
        的时长折算到累计暂停里扣减，保持原锚点不变。
        """
        if by not in _VALID_BY:
            raise ValueError(f"RundownState.resume: 非法 by={by!r}，仅接受 {_VALID_BY}")
        if self.status != "paused" or self.paused_at_ms is None:
            return RundownReject(reason="not_paused")
        now = self._resolve_now(now_ms)
        # 恢复计时：暂停区间同记环节累计与整场累计
        self._settle_pause_if_paused(now)
        self._apply_change(
            action="resume",
            segment_id=self.current_segment_id,
            segment_title=self.current_segment.title if self.current_segment else "",
            by=cast(RundownActor, by),
            now_ms=now,
        )
        return None

    def renew(self, *, by: str, now_ms: Optional[int] = None) -> Optional[RundownReject]:
        """续期当前环节：计时锚点重置到 ``now``，本环节再给一个完整预期周期。

        与 ``pause``/``resume`` 的关系：pause/resume 冻结与恢复同一段计时，
        不改变环节的预期时长；renew 则把当前环节"重新起算"——锚点前移、
        累计暂停清零，``elapsed`` 归零、``expected_ms`` 不变。典型场景是
        环节超时后主播 agent 判断话题仍值得继续，主动为该环节续一个周期，
        而不是被"剩 0 秒"僵尸记忆线索住。

        仅 ``running`` 时合法；``paused`` / ``done`` / 未加载均结构化拒绝。
        """
        if by not in _VALID_BY:
            raise ValueError(f"RundownState.renew: 非法 by={by!r}，仅接受 {_VALID_BY}")
        if self.status != "running":
            reason = (
                "no_rundown_loaded"
                if self.rundown is None
                else ("already_done" if self.index >= len(self.rundown.segments) else "not_running")
            )
            return RundownReject(reason=reason)
        now = self._resolve_now(now_ms)
        self.segment_started_at_ms = now
        self._accumulated_pause_ms = 0
        self._apply_change(
            action="renew",
            segment_id=self.current_segment_id,
            segment_title=self.current_segment.title if self.current_segment else "",
            by=cast(RundownActor, by),
            now_ms=now,
        )
        return None

    def restart(self, *, by: str, now_ms: Optional[int] = None) -> Optional[RundownReject]:
        """整场重开（导演通道）：游标回 0、环节/整场锚点重置为 ``now``、暂停与累计清零。

        任意已起算状态（running / paused / done）都可 restart——导演可能中途
        整场重来；未加载（idle）拒绝 ``no_rundown_loaded``，armed（还没开播
        无从重开）拒绝 ``not_started``。``by`` 用独立白名单，仅接受
        ``"human"`` / ``"system"``（传 ``"agent"`` 抛 ``ValueError``）：
        done 是"内容排完了"的事实，重启是导演决策。
        """
        if by not in _RESTART_VALID_BY:
            raise ValueError(f"RundownState.restart: 非法 by={by!r}，仅接受 {_RESTART_VALID_BY}")
        if self.rundown is None:
            return RundownReject(reason="no_rundown_loaded")
        if self.rundown_started_at_ms is None:
            return RundownReject(reason="not_started")
        now = self._resolve_now(now_ms)
        self.index = 0
        first = self.rundown.segments[0]
        self.segment_started_at_ms = now
        self.rundown_started_at_ms = now
        self.paused_at_ms = None
        self._accumulated_pause_ms = 0
        self._accumulated_session_pause_ms = 0
        self._completed_beats.clear()
        self._apply_change(
            action="restart",
            segment_id=first.id,
            segment_title=first.title,
            by=cast(RundownActor, by),
            now_ms=now,
        )
        return None

    def append_segment(
        self,
        segment: RundownSegment,
        *,
        by: str,
        now_ms: Optional[int] = None,
    ) -> Optional[RundownReject]:
        """尾部追加环节（Agent 的计划扩展权）。

        ``by`` 用独立白名单，仅接受 ``"agent"``（与 ``restart`` 对称：导演
        改单走编辑界面直写通道，不在此处）；非法值抛 ``ValueError``。

        - 未加载 / ``seg_id`` 与现有环节冲突 / 环节总数达 :data:`SEGMENTS_MAX`
          → 结构化拒绝（不变更、不发事件）。
        - **running / paused 态游标不动**：新环节进入后续环节列表，Agent
          可 ``goto`` 过去；paused 态保持暂停冻结。
        - **done 态（index >= total）续命**：游标指向新追加环节（原 total
          位置）、``segment_started_at_ms`` 重置为 ``now``，status 派生回
          running——流程单走完后直播仍要继续时由此接续。

        Returns:
            ``None`` 表示接受；``RundownReject`` 表示拒绝（不变更、不发事件）。
        """
        if by not in _APPEND_VALID_BY:
            raise ValueError(f"RundownState.append_segment: 非法 by={by!r}，仅接受 {_APPEND_VALID_BY}")
        if self.rundown is None:
            return RundownReject(reason="no_rundown_loaded")
        available = [seg.id for seg in self.rundown.segments]
        if segment.id in available:
            return RundownReject(reason="duplicate_segment_id", available_ids=available)
        if len(available) >= SEGMENTS_MAX:
            return RundownReject(reason="limit_reached")

        now = self._resolve_now(now_ms)
        was_done = self.index >= len(self.rundown.segments)
        # armed 态实际推进隐含起算：双锚点 = 动作时刻，不发单独 begin 事件
        self._begin_if_armed(now)
        # model_copy 替换环节列表而非原地改：self.rundown 可能是内置
        # DEFAULT_RUNDOWN 常量，原地 append 会污染全局单例
        self.rundown = self.rundown.model_copy(update={"segments": [*self.rundown.segments, segment]})
        if was_done:
            # 续命：游标指到新环节（原 total 位置），锚点从现在起算；
            # paused_at_ms 在 done 态必为 None，无需处理
            self.index = len(available)
            self.segment_started_at_ms = now

        self._apply_change(
            action="append",
            segment_id=segment.id,
            segment_title=segment.title,
            by=cast(RundownActor, by),
            now_ms=now,
        )
        return None

    def insert_after_current(
        self,
        segment: RundownSegment,
        *,
        by: str,
        now_ms: Optional[int] = None,
    ) -> Optional[RundownReject]:
        """在当前环节之后插入一次性环节（导演的应急插话题权）。

        与 :meth:`append_segment` 的差异：插入位置是游标之后（``index + 1``）
        而非列表尾部——下一次 ``next`` 即落到该环节，无需 ``goto``。

        ``by`` 用独立白名单，仅接受 ``"human"``；非法值抛 ``ValueError``。

        - 未加载 / ``seg_id`` 与现有环节冲突 / 环节总数达 :data:`SEGMENTS_MAX`
          / 已 done（无"当前环节之后"可言）→ 结构化拒绝（不变更、不发事件）。
        - **游标不动**：当前环节继续播；armed 态（未起算）同 append 先隐含
          起算；paused 态保持暂停冻结，新环节计时在恢复后才开始。

        Returns:
            ``None`` 表示接受；``RundownReject`` 表示拒绝（不变更、不发事件）。
        """
        if by not in _INSERT_VALID_BY:
            raise ValueError(f"RundownState.insert_after_current: 非法 by={by!r}，仅接受 {_INSERT_VALID_BY}")
        if self.rundown is None:
            return RundownReject(reason="no_rundown_loaded")
        available = [seg.id for seg in self.rundown.segments]
        if segment.id in available:
            return RundownReject(reason="duplicate_segment_id", available_ids=available)
        if len(available) >= SEGMENTS_MAX:
            return RundownReject(reason="limit_reached")
        if self.index >= len(available):
            return RundownReject(reason="already_done")

        now = self._resolve_now(now_ms)
        # armed 态隐含起算（与 append 同款）；paused 冻结不结算——插入不动计时
        self._begin_if_armed(now)
        insert_at = self.index + 1
        # model_copy 替换环节列表而非原地改：防污染内置 DEFAULT_RUNDOWN 全局单例
        self.rundown = self.rundown.model_copy(
            update={
                "segments": [
                    *self.rundown.segments[:insert_at],
                    segment,
                    *self.rundown.segments[insert_at:],
                ]
            }
        )

        self._apply_change(
            action="insert",
            segment_id=segment.id,
            segment_title=segment.title,
            by=cast(RundownActor, by),
            now_ms=now,
        )
        return None

    def replace_definition(
        self,
        rundown: Rundown,
        *,
        now_ms: Optional[int] = None,
    ) -> Optional[RundownReject]:
        """替换运行中流程单的定义（直播中编辑界面直写），尽量保留当前进度。

        只更新"同一份流程单"的内容，换单走 :meth:`load`：

        - 异 ``rundown_id`` 结构化拒绝（``rundown_id_mismatch``）。
        - 游标按当前环节 id 对齐：id 存在于新定义 → ``index`` 对齐到新下标，
          计时锚点与暂停状态原样保留（当前环节计时连续，超时提醒按新
          ``expected_ms`` 重算）；id 不存在（或已 done 无当前环节）→ 游标
          重置为未开始（``index=-1``），由 Agent 从情境中重新定位——推进权
          归 Agent，本边界不替它挑环节。
        - 已 done（``index >= total``）时保持结束事实：``index`` 对齐到新
          总数，不因编辑把已结束的场次拉回进行中。

        Returns:
            ``None`` 表示接受；``RundownReject`` 表示拒绝（不变更、不发事件）。
        """
        if self.rundown is None:
            return RundownReject(reason="no_rundown_loaded")
        if self.rundown.rundown_id != rundown.rundown_id:
            return RundownReject(reason="rundown_id_mismatch")

        now = self._resolve_now(now_ms)
        total = len(rundown.segments)
        old_segment_id = self.current_segment_id

        if self.index >= len(self.rundown.segments):
            # 已 done：保持结束状态，游标对齐到新总数
            self.rundown = rundown
            self.index = total
        elif old_segment_id:
            new_index = next((i for i, seg in enumerate(rundown.segments) if seg.id == old_segment_id), -1)
            self.rundown = rundown
            if new_index >= 0:
                self.index = new_index
            else:
                # 当前环节已被删除：回未开始，清计时锚点；暂停态先结算暂停时长
                # （进整场累计不蒸发），环节累计随锚点一并清零
                self._settle_pause_if_paused(now)
                self.index = -1
                self.segment_started_at_ms = None
                self.paused_at_ms = None
                self._accumulated_pause_ms = 0
        else:
            self.rundown = rundown
            self.index = -1

        self._apply_change(
            action="reload",
            segment_id=self.current_segment_id,
            segment_title=self.current_segment.title if self.current_segment else "",
            by="human",
            now_ms=now,
        )
        return None

    # ------------------------------------------------------------------
    # 统一变更收口
    # ------------------------------------------------------------------

    def _apply_change(
        self,
        *,
        action: str,
        segment_id: str,
        segment_title: str,
        by: RundownActor,
        now_ms: int,
    ) -> None:
        """记录推进 + 构造 payload + 同步发射 + 通知 on_changed。

        事件发射与 on_changed 调用都做 fail-soft：注入缺失或抛错记日志，
        不阻断状态机本身已完成的变更。
        """
        # 函数体内 import 限 5 种情形之一——此处属"循环 import 规避"：
        # 顶层导入 events.payloads.rundown 会让本 Agent 内部契约模块顶层
        # 依赖 events 层，且 import 即触发 registry 注册副作用；仅在变更
        # 实际发生时按需导入，保持"无变更不发事件"的轻量化。
        from src.modules.events.names import CoreEvents  # noqa: PLC0415
        from src.modules.events.payloads.rundown import RundownChangedPayload  # noqa: PLC0415

        total = len(self.rundown.segments) if self.rundown is not None else 0

        self._transitions.append(
            {
                "action": action,
                "segment_id": segment_id,
                "by": by,
                "at_ms": now_ms,
            }
        )

        payload = RundownChangedPayload(
            action=action,
            rundown_id=self.rundown.rundown_id if self.rundown is not None else "",
            segment_id=segment_id,
            segment_title=segment_title,
            index=self.index,
            total=total,
            by=by,
            at_ms=now_ms,
        )

        if self._emit is not None:
            try:
                self._emit(CoreEvents.RUNDOWN_CHANGED, payload)
            except Exception as exc:
                self._logger.warning(f"rundown.changed 发射失败（状态已变更，本条事件丢弃）: {exc}")

        if self._on_changed is not None:
            try:
                self._on_changed(segment_id, by)
            except Exception as exc:
                self._logger.warning(f"rundown on_changed 回调失败（状态已变更）: {exc}")

    # ------------------------------------------------------------------
    # 崩溃恢复
    # ------------------------------------------------------------------

    def restore(
        self,
        rundown: Rundown,
        instance: RundownInstance,
        *,
        now_ms: Optional[int] = None,
    ) -> Optional[RundownReject]:
        """从实例快照还原运行时进度（崩溃恢复通道）。

        相比规格的 ``restore(instance)`` 多收一份 ``rundown``：状态机的
        ``self.rundown`` 契约是 :class:`Rundown`，而实例快照不含标题等
        模板字段——由调用方（已加载模板）把快照环节行换装进模板定义后传入，
        避免"标题回填模板 id"这类脏数据。

        快照损坏防御：``segments`` 为空或 ``seg_index`` 越界（不在
        ``[-1, len(segments)]``）返回 ``invalid_snapshot`` 拒绝且**完全不动
        现状**，调用方回退常规 load 路径。

        计时锚点取**绝对时刻语义**原样还原：恢复后 elapsed 自然包含宕机
        时间，超时闹钟照常报量，衔接决策归 Agent。``on_changed`` 照常置位
        proactive pending——Agent 醒来看到"第 N 环节 + 已超时 X 分钟"自行
        衔接，不重说开场白。快照必然开播后才直写持久层（armed 不落实例），锚点
        非空，还原后直接是 running / paused / done，不会落回 armed。
        """
        now = self._resolve_now(now_ms)
        if not instance.segments:
            return RundownReject(reason="invalid_snapshot")
        if instance.seg_index < -1 or instance.seg_index > len(instance.segments):
            return RundownReject(reason="invalid_snapshot")

        self.rundown = rundown
        self.index = instance.seg_index
        self.segment_started_at_ms = instance.segment_started_at_ms
        self.paused_at_ms = instance.paused_at_ms
        self.rundown_started_at_ms = instance.rundown_started_at_ms
        self._accumulated_pause_ms = instance.accumulated_pause_ms
        self._accumulated_session_pause_ms = instance.accumulated_session_pause_ms

        self._apply_change(
            action="restore",
            segment_id=self.current_segment_id,
            segment_title=self.current_segment.title if self.current_segment else "",
            by="system",
            now_ms=now,
        )
        return None

    def export_progress(self) -> Dict[str, Any]:
        """导出实例直写持久化所需的进度头字段（只读快照，最小暴露面）。

        返回 ``RundownInstance`` 头部对应的进度字段（不含 ``live_session_id``
        与 ``updated_at_ms``——前者由桥接层按场次补，后者由仓储层刷新）；
        未加载流程单或未起算（armed，锚点为 ``None`` 无法落非空整型列）
        返回空 dict，调用方据此跳过直写持久化。
        """
        if self.rundown is None or self.rundown_started_at_ms is None:
            return {}
        return {
            "template_id": self.rundown.rundown_id,
            "seg_index": self.index,
            "segment_started_at_ms": self.segment_started_at_ms,
            "paused_at_ms": self.paused_at_ms,
            "rundown_started_at_ms": self.rundown_started_at_ms,
            "accumulated_pause_ms": self._accumulated_pause_ms,
            "accumulated_session_pause_ms": self._accumulated_session_pause_ms,
        }

    # ------------------------------------------------------------------
    # 只读派生
    # ------------------------------------------------------------------

    def get_progress_percent(self, *, now_ms: Optional[int] = None) -> Optional[float]:
        """整场进度百分比（扣除整场累计暂停；暂停中以 ``paused_at_ms`` 冻结结算基准；夹取到 ``[0, 100]``）。"""
        if self.rundown is None or self.rundown_started_at_ms is None:
            return None
        total = sum(seg.expected_ms for seg in self.rundown.segments)
        if total <= 0:
            return None
        now = self._resolve_now(now_ms)
        effective_now = self.paused_at_ms if self.paused_at_ms is not None else now
        elapsed = max(0, effective_now - self.rundown_started_at_ms - self._accumulated_session_pause_ms)
        pct = elapsed / total * 100.0
        if pct < 0.0:
            return 0.0
        if pct > 100.0:
            return 100.0
        return pct

    def get_elapsed_live_ms(self, *, now_ms: Optional[int] = None) -> Optional[int]:
        """整场已播时长（Unix 毫秒；扣除整场累计暂停，与整场进度同口径）。

        未加载流程单返回 ``None``（装配层据此判断"未开播"）。
        """
        if self.rundown is None or self.rundown_started_at_ms is None:
            return None
        now = self._resolve_now(now_ms)
        effective_now = self.paused_at_ms if self.paused_at_ms is not None else now
        return max(0, effective_now - self.rundown_started_at_ms - self._accumulated_session_pause_ms)

    def get_current_remaining_ms(self, *, now_ms: Optional[int] = None) -> int:
        """当前环节剩余时长（毫秒；扣除累计暂停；超时或 done 返回 0）。"""
        seg = self.current_segment
        if seg is None:
            return 0
        elapsed = self._segment_elapsed_ms(self._resolve_now(now_ms))
        return max(0, seg.expected_ms - elapsed)

    def is_current_segment_overdue(self, *, now_ms: Optional[int] = None) -> bool:
        """当前环节停留是否已超预期（超时闹钟信号；仅 running 状态有意义）。"""
        if self.status != "running":
            return False
        seg = self.current_segment
        if seg is None:
            return False
        return self._segment_elapsed_ms(self._resolve_now(now_ms)) > seg.expected_ms

    def get_snapshot(self, *, now_ms: Optional[int] = None) -> Dict[str, Any]:
        """Dashboard / 情境注入使用的快照 dict。

        字段：status / rundown_id / title / current{id,title,expected_ms,elapsed_ms,remaining_ms}
        / index / total / progress_percent / paused。armed 态 status 为
        ``"armed"``，current 的 elapsed 为 0、remaining 为完整预期时长。
        """
        seg = self.current_segment
        current_dict: Optional[Dict[str, Any]] = None
        if seg is not None:
            now = self._resolve_now(now_ms)
            elapsed = self._segment_elapsed_ms(now)
            remaining = max(0, seg.expected_ms - elapsed)
            current_dict = {
                "id": seg.id,
                "title": seg.title,
                "expected_ms": seg.expected_ms,
                "elapsed_ms": elapsed,
                "remaining_ms": remaining,
                "mode": seg.mode,
                "beats": list(seg.beats),
            }

        return {
            "status": self.status,
            "rundown_id": self.rundown.rundown_id if self.rundown is not None else "",
            "title": self.rundown.title if self.rundown is not None else "",
            "current": current_dict,
            "index": self.index,
            "total": len(self.rundown.segments) if self.rundown is not None else 0,
            "progress_percent": self.get_progress_percent(now_ms=now_ms),
            "paused": self.paused_at_ms is not None,
        }

    def get_transitions(self) -> List[Dict[str, Any]]:
        """推进历史（旧→新；最多 ``TRANSITIONS_MAXLEN`` 条）。"""
        return list(self._transitions)

    # ------------------------------------------------------------------
    # 情境注入（Planner / Replier 提示词）
    # ------------------------------------------------------------------

    def build_context_text(self, *, now_ms: Optional[int] = None) -> Optional[str]:
        """渲染注入 Planner / Replier 的流程单情境文本。

        内容：当前环节位置与计时、目标、要点、备注、后续环节列表（Agent
        据此用 ``rundown_control`` 自主切换）。流程单未激活（未加载或未
        开始）返回 ``None``，调用方注入占位文本；done 返回完成事实块——
        完成不是断供，明确告知"进入自由互动"并封死"该重新开场"的误读。
        """
        if self.rundown is None:
            return None
        total = len(self.rundown.segments)
        if self.index >= total:
            n = self.index
            return (
                f"[流程单] 本场流程单已全部完成（{n}/{n} 环节）——进入自由互动："
                "呼应弹幕、闲聊、回顾本场内容；导演重启或切换流程单时会另行通知"
            )
        seg = self.current_segment
        if seg is None:
            return None
        now = self._resolve_now(now_ms)
        elapsed = self._segment_elapsed_ms(now)
        remaining = max(0, seg.expected_ms - elapsed)

        lines: List[str] = []
        paused_mark = "（计时暂停中）" if self.paused_at_ms is not None else ""
        # armed 态标注未起算：elapsed/remaining 显示的是"预期值"而非真实进度，
        # 提醒读者（Dashboard / 人工调试）此单已装载但还没开播
        armed_mark = "（未开播，待起算）" if self.status == "armed" else ""
        overdue_ms = elapsed - seg.expected_ms
        if overdue_ms > 0:
            # 超时不冻结显示：明确报出超时量与两条出路（续期/新建环节），
            # 避免渲染成"剩 0 秒"让 Agent 失去决策依据
            lines.append(
                f"[流程单] 环节 {self.index + 1}/{total}：{seg.title}"
                f"（已进行 {_format_duration_ms(elapsed)}，已超时 {_format_duration_ms(overdue_ms)}）"
                f"——本环节设计时长 {_format_duration_ms(seg.expected_ms)}，"
                f"可用 rundown_control 的 renew 延长当前环节，或 append 新建环节承接后续"
                f"{paused_mark}{armed_mark}"
            )
        else:
            lines.append(
                f"[流程单] 环节 {self.index + 1}/{total}：{seg.title}"
                f"（已进行 {_format_duration_ms(elapsed)}，剩 {_format_duration_ms(remaining)}）"
                f"{paused_mark}{armed_mark}"
            )
        if seg.task_description:
            lines.append(f"目标：{seg.task_description}")
        if seg.beats:
            beats_text = "；".join(f"{idx + 1}. {item}" for idx, item in enumerate(seg.beats))
            lines.append(f"本节提纲：{beats_text}")
        if seg.notes:
            lines.append(f"备注：{seg.notes}")
        upcoming = self.rundown.segments[self.index + 1 :]
        if upcoming:
            names = " → ".join(f"{s.title}({s.id})" for s in upcoming)
            lines.append(f"后续环节：{names}（可用 rundown_control 的 goto/next 切换）")
        elif self.status == "running" and overdue_ms <= 0:
            # 末段续期引导：末段 next = 整场 finish，引导"还想继续聊"时选 renew
            lines.append(
                "本环节是流程单最后一环，结束后进入自由互动；话题仍值得继续时可用 rundown_control 的 renew 延长本环节"
            )
        return "\n".join(lines)
