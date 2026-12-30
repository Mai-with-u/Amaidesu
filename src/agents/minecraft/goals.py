"""后台目标跟踪：本 Agent 下达给 MaiCraft 的目标，靠 ``events`` 长轮询知道它们何时需要处理。

MaiCraft v1 把目标运行的处境变化写进一条事件流（``events``），宿主带着上次读到的游标去读，
没有新事件时服务端最多等一会儿再空手返回。这里只盯本 Agent 自己下达、还没结束的目标：

- 目标提问、被暂停、恢复、结束时，再用 ``goal(get)`` 取它此刻的样子交给回调——
  事件只说"变了"，结果（变化、问题、剩下的部分）以查询为准；结束事件另带结束那一刻角色的一行自身摘要
  （``self_brief``：在哪、血、饱食、手上拿着什么、开着什么界面），查询里没有这一行，跟着一起交过去；
- 与目标无关的事件（生存需求插进来的临时任务、角色自己处理不了的需求、角色死亡、跟随的处境变化、天色变了、
  计时到点）原样交给身体事件回调；
- Mod 自己挂出的决策（死亡恢复：编号是负数，不是谁下达的目标）提问时，读一次交给决策回调，等模型按选项回答；
- 事件流换了（换世界、重进世界）时游标作废，逐个重新查询在跟踪的目标：查得到就照常交回调，
  查不到或已经不是原来那个目标，就按"不在了"交给回调，不让它挂在待办里永远等不到结果；
  流编号真变了（连接重建后也和之前读到的比）时告诉回调这是换流后查到的，目标停着多半是读回来先停着，
  别的暂停不说成重进世界。

连接没就绪或读取失败时退避重试，不抛出；跟踪循环本身不调用模型，空闲时只是一条挂着的长轮询。
"""

from __future__ import annotations

import asyncio
from src.agents.minecraft.game_work import GameWork
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from src.modules.logging import get_logger
from src.modules.utils.time_utils import now_ms

from .chosen_death import SuicideWatch, is_chosen_death
from .commentary_guard import is_guarded_ability
from .maicraft import AWAITING_ANSWER, EVENTS, GOAL, EventsPage, GoalRun, MaicraftReply, events_page_of, goal_run_of

logger = get_logger("MinecraftGoals")

# 一次长轮询最多等多久：远低于 MCP 请求超时（默认 90 秒），服务端上限是 60 秒。
DEFAULT_WAIT_MS = 25_000
# 连接没就绪或读取失败后，隔多久再试；连续失败时逐步放慢，最慢半分钟一次。
_RETRY_DELAYS_S = (1.0, 2.0, 5.0, 10.0, 30.0)
# 一次长轮询空手返回得比这还快，说明服务端没有等：停这么久再读，避免空转。
_EMPTY_READ_FLOOR_S = 1.0
# 已做选择或直接被救活都结束本轮死亡决策。
_DECISION_END = frozenset({"death_recovery_applied", "finished"})
# 这些事件说明目标的处境变了，需要取它此刻的完整样子。
_GOAL_CHANGE_KINDS = frozenset({"asked", "paused", "resumed", "finished"})
# Mod 侧停滞判定（目标长时间没有任何新事件仍未结束）：目标处境也算变了，
# 取它此刻的样子交给回调（回调据此记录中间态并转发叙事），不唤醒模型另做决策。
_GOAL_STALLED_KIND = "stalled"
# 与目标无关的身体事件：生存需求的临时任务开始与结束、处理不了的需求、角色死亡；
# 跟随中的处境变化（跟不过去、跟丢了、过门、上下车、帮打）也不带目标编号，同样交给身体事件回调；
# 天色变了（天黑到了能睡的时间、天亮、开始下雨、雨停）只在变的那一刻来一条，也不带目标编号，同样交过去；
# 计时到点（模型用 timer 设的"过 N 秒叫我"到了，消息带计时编号、备注、设了多少秒、此刻天色）不挂在任何目标上，
# 也交过去，由游戏 Agent 叫醒模型。
# 饿急了从别人家箱子拿了吃的也不带目标编号：交过去记一笔，主人回头来问时游戏 Agent 对得上号。
# 别的玩家冲角色做的肢体动作（蹲起、拍一下、扔东西过来）也不带目标编号：交过去，由游戏 Agent 叫醒模型回一个动作。
# 装备用坏同样不带目标编号：交过去，由路由表决定注入模型与发主播素材。
# 朝玩家扔出物品（items_tossed）同样不带目标编号：交过去，由游戏 Agent 给上下文补一条简明交付回执并登记交互对象。
_BODY_EVENT_KINDS = frozenset(
    {
        "temporary_task_started",
        "temporary_task_finished",
        "need_unhandled",
        "character_died",
        "follow_status",
        "sky_changed",
        "timer_due",
        "others_food_taken",
        "others_things_touched",
        "player_body_language",
        "gear_broken",
        "items_tossed",
    }
)

McpCall = Callable[[str, Dict[str, Any]], Awaitable[MaicraftReply]]
# 第二个参数：这次是事件流换了编号（重进世界或游戏重启）后重新核对时查到的。
# 第三个参数：结束事件带来的那一行自身摘要；不是结束事件、重新核对时查到的、Mod 没写时为空串。
# 第四个参数：这条变化由 Mod 的停滞事件（stalled）引来。
GoalChanged = Callable[[GoalRun, bool, str, bool], Awaitable[None]]
GoalGone = Callable[[int, str], Awaitable[None]]
DecisionAsked = Callable[[GoalRun], Awaitable[None]]
BodyEvent = Callable[[Dict[str, Any]], Awaitable[None]]
# 每读到一页事件就把这一页交出去：页里带着角色眼下在哪个存档（认存档的唯一喂入点）
PageSeen = Callable[[EventsPage], Awaitable[None]]


@dataclass(slots=True)
class TrackedGoal:
    """一个在跟踪的目标：编号、下达它时是哪种能力（换世界后用来认出是不是同一个）、下达时刻（单调毫秒）。"""

    goal_id: int
    ability: str
    purpose: str
    issued_at_ms: int


class GoalWatch:
    """读事件流、认出本 Agent 的目标、在它们需要处理时交给回调。"""

    def __init__(
        self,
        *,
        call: McpCall,
        connected: Callable[[], bool],
        on_goal_changed: GoalChanged,
        on_goal_gone: GoalGone,
        on_body_event: BodyEvent,
        on_decision_asked: Optional[DecisionAsked] = None,
        on_page: Optional[PageSeen] = None,
        work: GameWork | None = None,
        wait_ms: int = DEFAULT_WAIT_MS,
        clock_ms: Optional[Callable[[], int]] = None,
    ) -> None:
        self._work = work
        self._reads = asyncio.Semaphore(4)
        self._call = call
        self._connected = connected
        self._on_goal_changed = on_goal_changed
        self._on_goal_gone = on_goal_gone
        self._on_body_event = on_body_event
        self._on_decision_asked = on_decision_asked
        self._on_page = on_page
        self._wait_ms = wait_ms
        # 下达时刻的取时入口（单调毫秒域）：解说前提守卫要判断目标是不是刚下达
        self._clock_ms: Callable[[], int] = clock_ms if clock_ms is not None else now_ms
        self._goals: Dict[int, TrackedGoal] = {}
        self._chosen_death = SuicideWatch(self._clock_ms)
        self._stream_id: Optional[str] = None
        # 读到过的最后一个流编号：连接重建（forget_stream）时也留着，拿来认出 Mod 是不是换了流。
        self._seen_stream_id: Optional[str] = None
        self._cursor = 0
        self._failures = 0
        self._resuming_session = False
        self._task: Optional[asyncio.Task[None]] = None

    # ----- 跟踪名单 -----

    def track(self, run: GoalRun) -> None:
        """登记一个刚下达（或恢复）的目标；已经结束的不登记。下达时刻取登记当时。"""
        if run.finished:
            return
        self._goals[run.goal_id] = TrackedGoal(run.goal_id, run.ability, run.purpose, self._clock_ms())

    def untrack(self, goal_id: int) -> None:
        self._goals.pop(goal_id, None)

    def tracking(self, goal_id: int) -> bool:
        return goal_id in self._goals

    def tracked_ids(self) -> List[int]:
        return sorted(self._goals)

    def tracked_goals(self) -> List[TrackedGoal]:
        """在跟踪的目标（按编号排）：急停逐个叫停时要知道每个在做什么，回执才说得出哪个没停下。"""
        return [self._goals[goal_id] for goal_id in sorted(self._goals)]

    def tracked_abilities(self) -> List[str]:
        """在跟踪的目标各是哪种能力（死讯到时据此认出是不是自己在寻死）。"""
        return [goal.ability for goal in self._goals.values()]

    def pending_issuance(self) -> Dict[int, int]:
        """受解说前提守卫管辖的在跟踪目标（已下达、未收到终态）下达时刻表：编号 → 下达时刻（单调毫秒）。

        排除发游戏公屏、查找、肢体动作、设倒计时等非世界状态变更辅助能力，确保它们既不触发条件①
        瞬态暂扣窗，也不进入条件②步开始快照误杀正常解说。
        """
        return {goal_id: goal.issued_at_ms for goal_id, goal in self._goals.items() if is_guarded_ability(goal.ability)}

    def clear(self) -> None:
        """换了逻辑任务或连接重建：名单清空，游标保留（流没变时不重读旧事件）。"""
        self._goals.clear()
        self._chosen_death.clear()

    # ----- 运行 -----

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001 - 停机时的循环异常只记日志
            logger.warning(f"目标跟踪循环退出异常: {type(exc).__name__}: {exc}")

    def resume_session(self) -> None:
        """进程可能在开播通知之前就读过事件。续播时按当前决策恢复，不依赖旧事件还在。"""
        self._resuming_session = True
        self.forget_stream()

    def forget_stream(self) -> None:
        """连接重建后服务端可能换了进程：下次读取当作首次，重新建立游标并核对在跟踪的目标。"""
        self._stream_id = None
        self._cursor = 0

    async def _loop(self) -> None:
        while True:
            if not self._connected():
                await self._back_off()
                continue
            try:
                await self.step()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 单次读取异常不杀死跟踪循环
                logger.warning(f"读取任务事件出错，稍后重试: {type(exc).__name__}: {exc}", exc=True)
                await self._back_off()

    async def _back_off(self) -> None:
        delay = _RETRY_DELAYS_S[min(self._failures, len(_RETRY_DELAYS_S) - 1)]
        self._failures += 1
        await asyncio.sleep(delay)

    async def step(self) -> None:
        """读一页事件并处理；首次读取与事件流更换时只建立游标，在跟踪的目标逐个重新查询。"""
        first = self._stream_id is None
        arguments: Dict[str, Any] = {"wait_ms": 0 if first else self._wait_ms}
        if not first:
            arguments["stream_id"] = self._stream_id
            arguments["after_cursor"] = self._cursor
        started = asyncio.get_running_loop().time()
        reply = await self._call(EVENTS, arguments)
        if not reply.ok:
            logger.warning(f"读取任务事件失败：{reply.error_code} {reply.error_message}")
            await self._back_off()
            return
        page = events_page_of(reply.data)
        if page is None:
            logger.warning(f"任务事件的回复读不懂，稍后重试：{reply.raw}")
            await self._back_off()
            return
        self._failures = 0
        await self._see_page(page)
        if self._work and self._work.play:
            saved = self._work.previous.pop("cursor/" + self._work.play, None)
            if first and saved and saved["stream"] == page.stream_id:
                # 从最后可靠游标补读宕机窗口，查不到的旧页转入缺口核实。
                self._stream_id = self._seen_stream_id = page.stream_id
                self._cursor = saved["cursor"]
                if not self._resuming_session:
                    return
        if self._work:
            # 进程可能在事件落盘与回调之间退出，先履行上次未完成的核实义务。
            for key, event in list(self._work.inbox.items()):
                if event.get("play_id") == self._work.play:
                    if await self._consume(event) is not False:
                        self._work.processed(key)
        if first or page.cursor_status != "valid" or page.stream_id != self._stream_id:
            self._chosen_death.clear()
            # 首次读取：之前的事件发生在本 Agent 接手之前，不补发；事件流换了：旧游标作废，
            # 在跟踪的目标可能随换世界不在了，逐个查清楚。
            changed = not first
            # 换没换流看编号本身：连接重建后首次读到的编号和之前的不一样，也是重进了世界或 Mod 重启过；
            # 同一条流只是游标失效、或接手时第一次读，都不算。
            world_changed = self._seen_stream_id is not None and page.stream_id != self._seen_stream_id
            self._stream_id = self._seen_stream_id = page.stream_id
            self._cursor = page.cursor
            decision = await self._skip_backlog(page)
            if self._stream_id is None:
                return
            before = self._work.open_decisions() if self._work else set()
            if self._resuming_session or before:
                self._resuming_session = False
                # 事件可能已滚出保留范围。只核对 Mod 挂着的决策，不把其他目标当成本次委派。
                current = await self._call(GOAL, {"operation": "list"})
                if current.ok:
                    if self._work:
                        self._work.reconcile_decisions(current.data, before)
                    decision = next(
                        (
                            g["goal_id"]
                            for g in current.data.get("goals") or []
                            if isinstance(g, dict)
                            and isinstance(g.get("goal_id"), int)
                            and g["goal_id"] < 0
                            and g.get("state") == AWAITING_ANSWER
                        ),
                        None,
                    )
                else:
                    logger.warning(
                        f"续播核对未决目标失败，按现有事件查询：{current.error_code} {current.error_message}"
                    )
            if decision is not None:
                await self._decision_asked(decision)
            if changed or self._goals:
                await self._resync(world_changed)
            await self._checkpoint(self._stream_id, self._cursor)
            return
        play = self._work.play if self._work else None
        await self._absorb_page(page.events)
        if (self._work and play != self._work.play) or page.stream_id != self._stream_id:
            return
        await self._checkpoint(page.stream_id, page.cursor)
        self._cursor = page.cursor
        if not page.events and asyncio.get_running_loop().time() - started < _EMPTY_READ_FLOOR_S:
            # 服务端没按要求等就空手返回（旧版本或异常）：停一下再读，不让跟踪循环空转。
            await asyncio.sleep(_EMPTY_READ_FLOOR_S)

    async def _checkpoint(self, stream: str | None, cursor: int) -> None:
        if not self._work or not self._work.play:
            return
        self._work.page(stream, cursor)
        if not await self._work.flush():
            self.forget_stream()
            raise RuntimeError("事件页尚未保存，将重新核实")

    async def _see_page(self, page: EventsPage) -> None:
        """把这一页交给页回调（认存档）；回调出错只记日志，不打断目标跟踪。"""
        if self._on_page is None:
            return
        try:
            await self._on_page(page)
        except Exception as exc:  # noqa: BLE001 - 认存档出错不影响读事件、跟踪目标
            logger.warning(f"处理事件页上的存档信息出错: {type(exc).__name__}: {exc}", exc=True)

    async def _skip_backlog(self, page: EventsPage) -> Optional[int]:
        """不重播旧事件。只带出最近的死亡决策编号，由实时查询确认是否仍待回答。"""
        pending = None
        while True:
            for event in page.events:
                if self._work:
                    if event.get("goal_id") in self._goals and event.get("play_id") == self._work.play:
                        await self._absorb(event)
                    else:
                        self._work.event(page.stream_id, event, observe_only=True)
                goal_id = event.get("goal_id")
                if isinstance(goal_id, int) and goal_id < 0 and event.get("kind") in _DECISION_END:
                    # 补读时也收回已经了结的问题，不重放死亡通知。
                    if self._work and event.get("play_id", self._work.play) == self._work.play:
                        self._work.retire_decision(goal_id)
                    if goal_id == pending:
                        pending = None
                elif isinstance(goal_id, int) and goal_id < 0 and event.get("kind") == "asked":
                    pending = goal_id
                elif pending is not None and goal_id == pending and event.get("kind") == "resumed":
                    pending = None
            if not page.has_more:
                return pending
            reply = await self._call(EVENTS, {"stream_id": self._stream_id, "after_cursor": self._cursor, "wait_ms": 0})
            page = events_page_of(reply.data) if reply.ok else None
            if page is None or page.stream_id != self._stream_id:
                # 翻页途中流又换了或读失败：下一轮按首次读取重来。
                self.forget_stream()
                return None
            self._cursor = page.cursor

    async def _absorb_page(self, events: List[Dict[str, Any]]) -> None:
        # 不同目标的查询可以并行。同一目标按游标处理，身体事件保留与紧邻步骤的先后关系。
        groups: dict[int, list[dict]] = {}

        async def consume(group: list[dict]) -> None:
            async with self._reads:
                for event in group:
                    await self._absorb(event)

        async def drain() -> None:
            async with asyncio.TaskGroup() as tasks:
                for group in groups.values():
                    tasks.create_task(consume(group))
            groups.clear()

        for event in events:
            gid = event.get("goal_id")
            if isinstance(gid, int) and event.get("kind") in _GOAL_CHANGE_KINDS:
                groups.setdefault(gid, []).append(event)
            else:
                await drain()
                await self._absorb(event)
        await drain()

    async def _absorb(self, event: Dict[str, Any]) -> None:
        if not self._work or not event.get("play_id"):
            await self._consume(event)
            return
        if event["play_id"] != self._work.play:
            return
        event = {**event, "stream_id": self._stream_id}
        key = self._work.event(self._stream_id, event)
        if key is None:
            return
        if await self._consume(event) is not False:
            self._work.processed(key)

    async def _consume(self, event: Dict[str, Any]) -> bool | None:
        kind = str(event.get("kind") or "")
        goal_id = event.get("goal_id")
        # 外层目标在整个序列期间都叫 sequence。按事件顺序认实际步骤，避免重查时下一步已开始。
        if isinstance(goal_id, int) and goal_id in self._goals:
            self._chosen_death.observe(event)
        if kind in _BODY_EVENT_KINDS:
            # 只有 watch 判定在本侧标 intentional；其余来源（intentional 标识、跟踪名单、原文兜底）
            # 交给下游按同一判定函数自认（判定统一走 is_chosen_death）
            if kind == "character_died" and is_chosen_death(watch_chosen=self._chosen_death.chosen()):
                event = {**event, "intentional": True}
            await self._on_body_event(event)
            return
        if kind in _DECISION_END and isinstance(goal_id, int) and goal_id < 0:
            # 自动重生与玩家救活都能结束提问，不触发普通目标的完成回调。
            if self._work:
                self._work.retire_decision(goal_id)
            return
        if kind == "asked" and isinstance(goal_id, int) and goal_id < 0 and goal_id not in self._goals:
            # 负数编号是 Mod 自己挂出的决策（死亡恢复），不是谁下达的目标：不跟踪，读一次交给决策回调。
            await self._decision_asked(goal_id)
            return
        if (
            not isinstance(goal_id, int)
            or goal_id not in self._goals
            or (kind not in _GOAL_CHANGE_KINDS and kind != _GOAL_STALLED_KIND)
        ):
            return
        # 目标结束时 Mod 在事件上附一行"结束那一刻角色怎样"，goal(get) 里没有：记下来随查询结果一起交给回调；
        # 刚进世界还没看清自己时 Mod 不带这个字段，就交空串。
        brief = event.get("self_brief") if kind == "finished" else None
        return await self.refresh(
            goal_id, self_brief=brief.strip() if isinstance(brief, str) else "", stalled=kind == _GOAL_STALLED_KIND
        )

    async def refresh(
        self, goal_id: int, after_world_change: bool = False, self_brief: str = "", stalled: bool = False
    ) -> bool | None:
        """取目标此刻的样子交给回调；结束了就不再跟踪。查询失败留着，等下一条事件或重新同步。"""
        args = {"operation": "get", "goal_id": goal_id}
        if self._work and self._work.play:
            args["play_id"] = self._work.play
        before = self._goals.get(goal_id)
        reply = await self._call(GOAL, args)
        if before is not self._goals.get(goal_id):
            return
        tracked = self._goals.get(goal_id)
        if tracked is None:
            return
        if not reply.ok:
            if reply.error_code == "unknown_id":
                self.untrack(goal_id)
                await self._on_goal_gone(goal_id, "MaiCraft 里查不到这个目标了")
            else:
                logger.warning(f"查询目标 {goal_id} 失败，保留事件等待核实：{reply.error_code} {reply.error_message}")
                return False
            return
        run = goal_run_of(reply.data)
        if run is None or run.goal_id != goal_id:
            logger.warning(f"目标 {goal_id} 的查询结果读不懂：{reply.raw}")
            return False
        if tracked.ability and run.ability and run.ability != tracked.ability:
            # 换了世界后编号可能撞上别的目标：能力都不一样，说明原来那个目标已经不在这个世界里。
            self.untrack(goal_id)
            await self._on_goal_gone(goal_id, f"现在这个编号是另一个目标（{run.ability}），原来的目标不在这个世界里")
            return
        if self._work and run.data.get("play_id"):
            merged = self._work.merge(run.data)
            if not merged:
                known = self._work.goals.get(f"{self._work.play}/{goal_id}")
                if not stalled or known != run.data or run.finished:
                    return
            run = merged or run
            self_brief = self_brief or self._work.brief(goal_id)
        if run.finished:
            self.untrack(goal_id)
        await self._on_goal_changed(run, after_world_change, self_brief, stalled)

    async def _decision_asked(self, decision_id: int) -> None:
        """取 Mod 挂出的决策此刻的样子：还在等回答就交给决策回调；读不到或已答复就不打扰模型。"""
        if self._on_decision_asked is None:
            return
        play = self._work.play if self._work else ""
        args = {"operation": "get", "goal_id": decision_id}
        if play:
            args["play_id"] = play
        reply = await self._call(GOAL, args)
        if self._work and (play != self._work.play or reply.data.get("play_id", play) != play):
            return
        run = goal_run_of(reply.data) if reply.ok else None
        if self._work and (
            reply.error_code == "unknown_id" or (run and run.goal_id == decision_id and run.finished)
        ):
            self._work.retire_decision(decision_id)
        if run is None or run.goal_id != decision_id or run.state != AWAITING_ANSWER:
            logger.info(
                f"决策 {decision_id} 已经不在等回答，不唤醒任务：{reply.error_code or (run.state if run else '读不懂')}"
            )
            return
        if self._work:
            self._work.remember_view(run.data)
            if decision_id not in self._work.views:
                return
        await self._on_decision_asked(run)

    async def _resync(self, after_world_change: bool = False) -> None:
        async def read(gid: int) -> None:
            async with self._reads:
                await self.refresh(gid, after_world_change)

        await asyncio.gather(*(read(gid) for gid in list(self._goals)))


__all__ = ["DEFAULT_WAIT_MS", "GoalWatch", "TrackedGoal"]
