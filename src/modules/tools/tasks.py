"""
异步任务基建（回执型工具的受理-跟踪-通知）

适用对象：调用拿到的是**任务号**而非结果的工具（如 maicraft_execute）与
跨 Agent 委派。六件套：

1. 受理约定：结构化结果 ``accepted=true + task_id``（回合不阻塞）
2. 任务记录表（``TaskRecords``）：内存 dict；终态移除条目
3. 查询适配器（``BaseToolProvider.query_task`` 可选钩子）：向事实源查询
   任务快照（MCP = 调 server 的任务查询工具）
4. 通知适配器（``BaseToolProvider.subscribe_task_notifications`` 可选钩子）：
   订阅执行侧的通知（通知只是提示、查询才是事实源）
5. 跟踪循环（``TaskTracker``，照 ``ToolHealthMonitor`` 形态：后台循环 +
   可测单步 ``step()``）：周期兜底 + 通知举旗双通道；订阅起停归它
6. 事件与唤醒：``task.changed``（仅状态真变化时发）→ BaseAgent 默认按
   ``payload.initiator == self.name`` 过滤唤醒

单写者规则（按事实源定）：
- **provider 型**（真相在外部系统，如 maicraft）：跟踪循环唯一写入，
  执行 Agent 只被通知
- **agent 型**（委派，真相 = 执行 Agent 的状态）：执行 Agent 唯一写入，
  循环不代写

状态词表：受理 ``accepted`` → 进行中 ``running``（含子态
``waiting_for_decision``，决策点等待）→ 终态 ``{succeeded / closed_by_initiator /
failed / cancelled / timeout / undelivered}``。委派另有一个进行中状态 ``queued``：目标
手上有在做的事，这件在待办里（从没送达过还没开工的，或做过一段后先搁下放回的），占一条记录且必须走到终态。
``undelivered`` 是执行 Agent 自己停了却没交付结果：委派只有走过交付才记 ``succeeded``，
停下不等于做完。``closed_by_initiator`` 是发起方认定这件做完了、执行 Agent 并没有交付：
和 ``succeeded`` 分开记，事后核对"说做完了"的凭据时分得出是谁认定的。
写入规则：终态粘滞（终态后的任何写入被忽略）；``accepted`` 不可回退；同状态重复写入幂等（快照刷新、不重发事件）。

红线：本模块只存发起方/执行者**名字字符串**（路由用）并经事件叫醒——
不 import Agent 层、不感知 LLM/Config；任务事实源是记录表查询，事件
只做通知（重启丢跟踪 = 有意取舍，已知边界）。
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Collection, Deque, Dict, List, Literal, Mapping, Optional

from src.modules.events.names import CoreEvents
from src.modules.events.payloads.tasks import TaskChangedPayload
from src.modules.logging import get_logger
from src.modules.utils.time_utils import now_ms

if TYPE_CHECKING:
    from src.modules.events.event_bus import EventBus
    from src.modules.tools.registry import ToolRegistry

logger = get_logger("TaskTracker")


# ---------------------------------------------------------------------------
# 状态词表与数据契约
# ---------------------------------------------------------------------------

# 任务状态：受理 → 进行中（含决策点等待子态）→ 终态
TaskStatus = Literal[
    "accepted",
    "running",
    "waiting_for_decision",
    "queued",
    "succeeded",
    "closed_by_initiator",
    "failed",
    "cancelled",
    "timeout",
    "undelivered",
    "interrupted",
]

TERMINAL_TASK_STATES = frozenset({"succeeded", "closed_by_initiator", "failed", "cancelled", "timeout", "undelivered"})
# 中断结束本次执行并移出活动表，原委派仍能接续，不触发结单自动派下一件。
ENDED_EXECUTION_STATES = TERMINAL_TASK_STATES | {"interrupted"}
IN_PROGRESS_TASK_STATES = frozenset({"accepted", "running", "waiting_for_decision", "queued"})
# 已送到执行方、执行方手上正在做的状态（待办里的还没轮到，不算）：每个执行者任何时刻至多一件
DELIVERED_TASK_STATES = frozenset({"accepted", "running", "waiting_for_decision"})

# 单个状态值的命名常量：比较与写入点引用常量而非裸字符串，词表改动时全局可检索
TASK_ACCEPTED: TaskStatus = "accepted"
TASK_RUNNING: TaskStatus = "running"
TASK_WAITING_FOR_DECISION: TaskStatus = "waiting_for_decision"
TASK_QUEUED: TaskStatus = "queued"
TASK_SUCCEEDED: TaskStatus = "succeeded"
TASK_CLOSED_BY_INITIATOR: TaskStatus = "closed_by_initiator"
TASK_FAILED: TaskStatus = "failed"
TASK_CANCELLED: TaskStatus = "cancelled"
TASK_TIMEOUT: TaskStatus = "timeout"
TASK_UNDELIVERED: TaskStatus = "undelivered"

# 执行 Agent 最近说的一句判断与时刻（记录旁注，见 annotate）：发起方每回合决策前读它当参考；
# 它是没脱敏的推理原文（坐标、工具名都在里面），不算进展，也不进拒受理与队列清单理由
REPLY_NOTE_KEY = "latest_reply"
REPLY_NOTE_AT_KEY = "latest_reply_at_ms"

# 事实源归属：provider 型 = 跟踪循环写；agent 型 = 执行 Agent 写
TaskSource = Literal["provider", "agent"]

# 终态移除后保留的最近 provider 目标结果上限（条）：供观察方跨委派核对最近几步到底成没成
_RECENT_PROVIDER_OUTCOMES_MAX = 30


def _outcome_last_output(snapshot: Any) -> str:
    """终态快照里最后一步的产出明细：``result.changes`` 的末条（物品条目 "what×count"，文本条目照抄）。

    Mod 的终态摘要常是"按顺序做完了全部 N 步"这类泛化结论，产出了什么是观察方把
    "做成了"对上实物的关键凭据。快照不是目标运行形状（无 ``result.changes``）或
    changes 为空时为空串；条目形状不认识时不猜，返回空串。
    """
    if not isinstance(snapshot, Mapping):
        return ""
    result = snapshot.get("result")
    if not isinstance(result, Mapping):
        return ""
    changes = result.get("changes")
    if not isinstance(changes, (list, tuple)) or not changes:
        return ""
    last = changes[-1]
    if isinstance(last, str):
        return last.strip()
    if isinstance(last, Mapping):
        what = str(last.get("what") or "").strip()
        count = last.get("count")
        if what:
            if isinstance(count, int) and not isinstance(count, bool) and count > 1:
                return f"{what}×{count}"
            return what
    return ""


@dataclass(frozen=True, slots=True)
class ProviderTaskOutcome:
    """最近结束的一条 provider 型任务结果（终态移除主表条目后保留在有界环形缓冲供查询）。

    ``last_output`` 是终态快照里最后一步的产出明细（如 "minecraft:oak_log×5"）：
    summary 常是"按顺序做完了全部 N 步"这类泛化结论，不带具体拿到了什么。
    """

    task_id: str
    initiator: str
    provider: str
    status: TaskStatus
    result_status: str = ""
    purpose: str = ""
    summary: str = ""
    last_output: str = ""
    at_ms: int = 0


@dataclass(slots=True)
class TaskRecord:
    """任务记录表条目（内存态；终态移除）。"""

    task_id: str
    provider: str  # 提供者名（工具所属）
    tool: str  # 受理工具全名（定位归属 provider 用）
    initiator: str  # 发起方 Agent 注册名（变化通知谁）
    executor: str  # 执行者（provider 型 = 提供者名；agent 型 = 执行 Agent 名）
    status: TaskStatus
    source: TaskSource
    snapshot: Dict[str, Any] = field(default_factory=dict)  # 执行侧自由 dict（嵌套任务在此带内层任务号）
    updated_at_ms: int = 0
    created_at_ms: int = 0


def owner_agent_of(*, source: str, initiator: str, executor: str) -> str:
    """任务归属 Agent（只读观察者按它过滤"这个 Agent 的任务记录"）。

    executor 是执行侧标识（provider 型 = 提供者名，路由/通知用），不表归属：
    - agent 型（委派）：活归执行的 Agent → executor
    - provider 型（发起 Agent 自驱执行）：活归发起的 Agent → initiator
    """
    return initiator if source == "provider" else executor


# ---------------------------------------------------------------------------
# 任务记录表（单写者按 source 分工；状态单调 + 幂等 + 终态移除）
# ---------------------------------------------------------------------------


class TaskRecords:
    """任务记录表（内存 dict；核对副本——事实源在执行侧）。

    写入规则（``update``）：
    - 终态粘滞：已终态的任务忽略后续写入（记录已移除，按未知任务处理）
    - 同状态重复写入幂等：刷新快照与时间戳，**不**发事件
    - ``accepted``/``running`` 组内迁移静默记录（受理后转入进行中不值得
      唤醒发起方）；决策点与终态才是唤醒级变化
    - 真变化（唤醒级迁移）：更新记录 + 发 ``task.changed``；终态写入在
      发事件后移除条目

    登记（``register``）只对 agent 型（委派）广播一次 ``accepted``：落库据此记下
    委派的起点与指令全文，下播整理与续播认领才有受理那一头可对；provider 型
    目标由执行 Agent 自己挂、自己知道，登记不广播。
    """

    def __init__(
        self,
        event_bus: Optional["EventBus"] = None,
        *,
        clock: Optional[Callable[[], int]] = None,
    ) -> None:
        self._event_bus = event_bus
        self._clock = clock or now_ms
        self._records: Dict[str, TaskRecord] = {}
        self._recent_provider_outcomes: Deque[ProviderTaskOutcome] = deque(maxlen=_RECENT_PROVIDER_OUTCOMES_MAX)

        self._checkpoints = {}

    def restores_own_tasks(self, executor: str) -> bool:
        """由执行侧核实现场才能恢复的委派，通用续播流程不重复登记。"""
        return executor in self._checkpoints

    def checkpoint_for(self, executor: str, callback: Callable[[TaskRecord], None] | None) -> None:
        """执行者订阅本方委派的同步快照，静默排队和旁注也要能恢复。"""
        if callback is None:
            self._checkpoints.pop(executor, None)
        else:
            self._checkpoints[executor] = callback

    def _checkpoint(self, record: TaskRecord) -> None:
        if record.source == "agent" and (callback := self._checkpoints.get(record.executor)):
            callback(record)

    def register(
        self,
        *,
        task_id: str,
        provider: str,
        tool: str,
        initiator: str,
        executor: str,
        status: TaskStatus = "accepted",
        source: TaskSource,
        snapshot: Optional[Dict[str, Any]] = None,
        summary: str = "已受理",
    ) -> TaskRecord:
        """登记新任务（重复 task_id 幂等：保留先登记，返回既有记录）。"""
        existing = self._records.get(task_id)
        if existing is not None:
            logger.debug(f"任务 {task_id} 已登记（保留先登记，source={existing.source}）")
            return existing
        ts = self._clock()
        record = TaskRecord(
            task_id=task_id,
            provider=provider,
            tool=tool,
            initiator=initiator,
            executor=executor,
            status=status,
            source=source,
            snapshot=dict(snapshot or {}),
            updated_at_ms=ts,
            created_at_ms=ts,
        )
        self._records[task_id] = record
        self._checkpoint(record)
        logger.info(
            f"任务已登记: task_id={task_id} tool={tool} 发起方={initiator} "
            f"执行者={executor} source={source} status={status}"
        )
        # 两种来源都播报受理：委派型的受理是"派活"，provider 型的受理就是这次工具调用
        # 真正开始的时刻。没有这条起点，只读观察者只拿得到终态回执，任务区间与时长无从谈起。
        self._emit_changed(
            TaskChangedPayload(
                task_id=task_id,
                status=status,
                summary=summary,
                initiator=initiator,
                executor=executor,
                source=source,
                snapshot=dict(record.snapshot),
                timestamp_ms=ts,
            )
        )
        return record

    def get(self, task_id: str) -> Optional[TaskRecord]:
        """按任务号查记录（终态已移除 → None）。"""
        return self._records.get(task_id)

    def active_task_ids(self) -> List[str]:
        """进行中任务号列表（快照排序，供跟踪循环遍历）。"""
        return sorted(self._records.keys())

    def annotate(self, task_id: str, notes: Mapping[str, Any]) -> bool:
        """执行侧往快照里补旁注（如执行 Agent 最近说的一句判断）：合并进快照，不算进展。

        不刷新 ``updated_at_ms``、不发事件：旁注不是任务往前走了。算成进展的话，执行 Agent 每推理一步就
        顺延一次停滞告警，发起方看到的"多久没有新进展"也会被一句句推理盖住，原地打转就看不出来了。
        未知或已终态移除的任务返回 False。
        """
        record = self._records.get(task_id)
        if record is None:
            return False
        record.snapshot = {**record.snapshot, **dict(notes)}
        self._checkpoint(record)
        return True

    def __contains__(self, task_id: object) -> bool:
        return task_id in self._records

    def __len__(self) -> int:
        return len(self._records)

    def update(
        self,
        task_id: str,
        status: TaskStatus,
        *,
        snapshot: Optional[Dict[str, Any]] = None,
        summary: str = "",
    ) -> Optional[TaskChangedPayload]:
        """写入状态变化（单写者按 source 分工：provider 型=跟踪循环、agent 型=执行 Agent）。

        Returns:
            真变化时返回已调度广播的 ``TaskChangedPayload``；幂等/回退/未知
            任务返回 ``None``（未发事件）。
        """
        record = self._records.get(task_id)
        if record is None:
            logger.debug(f"任务 {task_id} 不在记录表（未知或已终态移除），忽略写入 status={status}")
            return None

        if record.status == status:
            # 同状态幂等：不重发事件；快照**内容**变化才算新进展（刷新停滞
            # 计时基准），快照原样重复不刷新——无信息的轮询不应顺延停滞告警
            if snapshot is not None and dict(snapshot) != record.snapshot:
                record.snapshot = dict(snapshot)
                record.updated_at_ms = self._clock()
                self._checkpoint(record)
            return None

        # "继续后台跑"组内迁移（accepted <-> running）静默记录：受理后任务
        # 转入进行中不值得唤醒发起方——决策点（waiting_for_decision）与终态
        # 才是唤醒级变化（对齐 maicraft 既有行为：pending/running 不注入）
        _quiet_group = {"accepted", "running"}
        if record.status in _quiet_group and status in _quiet_group:
            record.status = status
            if snapshot is not None:
                record.snapshot = dict(snapshot)
            record.updated_at_ms = self._clock()
            self._checkpoint(record)
            logger.debug(f"任务 {task_id} 静默迁移到 {status}（不发事件）")
            return None

        # 排队待办轮到出队送达执行（queued -> accepted）是真实阶段跃迁，重新起算执行进展超时并广播变化；
        # 其余进行中状态（如 waiting_for_decision）禁止回退为 accepted
        delivered_from_queue = record.status == "queued" and status == "accepted"
        if status == "accepted" and record.status in IN_PROGRESS_TASK_STATES and not delivered_from_queue:
            logger.debug(f"任务 {task_id} 状态回退被忽略: {record.status} -> accepted")
            return None

        old_status = record.status
        record.status = status
        if snapshot is not None:
            record.snapshot = dict(snapshot)
        record.updated_at_ms = self._clock()

        self._checkpoint(record)
        text = summary or f"状态变化 {old_status} -> {status}"
        payload = TaskChangedPayload(
            task_id=task_id,
            status=status,
            summary=text,
            initiator=record.initiator,
            executor=record.executor,
            source=record.source,
            snapshot=dict(record.snapshot),
            timestamp_ms=record.updated_at_ms,
        )

        if status in ENDED_EXECUTION_STATES:
            if record.source == "provider":
                snap = record.snapshot or {}
                self._recent_provider_outcomes.append(
                    ProviderTaskOutcome(
                        task_id=task_id,
                        initiator=record.initiator,
                        provider=record.provider,
                        status=status,
                        result_status=str(snap.get("result_status") or "").strip(),
                        purpose=str(snap.get("purpose") or "").strip(),
                        summary=summary.strip(),
                        last_output=_outcome_last_output(snap),
                        at_ms=record.updated_at_ms,
                    )
                )
            # 终态：先移除条目再广播（订阅方拿到的即最终快照）
            del self._records[task_id]
            logger.info(f"任务终态: task_id={task_id} status={status}（条目已移除，执行者={record.executor}）")
        else:
            logger.info(f"任务状态变化: task_id={task_id} {old_status} -> {status}")

        self._emit_changed(payload)
        return payload

    def recent_provider_outcomes(
        self,
        *,
        since_ms: int = 0,
        initiators: Optional[Collection[str]] = None,
    ) -> List[ProviderTaskOutcome]:
        """按结单先后（旧→新）查询最近结束的 provider 型任务结果。"""
        allowed = set(initiators) if initiators is not None else None
        return [
            item
            for item in self._recent_provider_outcomes
            if item.at_ms >= since_ms and (allowed is None or item.initiator in allowed)
        ]

    def clear_provider_outcomes(self, initiator: Optional[str] = None) -> None:
        """清空保留的近期 provider 任务结果（场次复位全清；某个游戏换存档时只清该发起方）。"""
        if initiator is None:
            self._recent_provider_outcomes.clear()
            return
        kept = [item for item in self._recent_provider_outcomes if item.initiator != initiator]
        self._recent_provider_outcomes.clear()
        self._recent_provider_outcomes.extend(kept)

    def alert_stall(self, task_id: str, *, summary: str) -> None:
        """发停滞告警（状态不变；``payload.alert=True`` 标记唤醒类通知）。

        无进展提醒语义：不杀任务、不改进度——把"该看看了"送给发起方；
        刷新 ``updated_at_ms``（告警周期顺延由调用方的间隔记录控制）。
        """
        record = self._records.get(task_id)
        if record is None:
            return
        record.updated_at_ms = self._clock()
        payload = TaskChangedPayload(
            task_id=task_id,
            status=record.status,
            summary=summary,
            initiator=record.initiator,
            executor=record.executor,
            source=record.source,
            snapshot=dict(record.snapshot),
            timestamp_ms=record.updated_at_ms,
            alert=True,
        )
        logger.warning(f"任务停滞告警: task_id={task_id} status={record.status}")
        self._emit_changed(payload)

    def _emit_changed(self, payload: TaskChangedPayload) -> None:
        """广播 task.changed（后台任务调度，不阻塞写入方）；失败仅记日志。

        无事件总线或无运行循环（同步测试上下文）时跳过调度——记录表仍是
        事实源，事件只是通知。
        """
        if self._event_bus is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("无运行循环，task.changed 跳过调度（同步测试上下文）")
            return
        loop.create_task(self._emit_async(payload))

    async def _emit_async(self, payload: TaskChangedPayload) -> None:
        """异步广播（异常为观测旁路，不上抛）。"""
        try:
            await self._event_bus.emit(CoreEvents.TASK_CHANGED, payload, source="TaskRecords")  # type: ignore[arg-type]
        except Exception as exc:  # noqa: BLE001 - 观测旁路
            logger.warning(f"task.changed 广播失败（task_id={payload.task_id}）: {exc}")


# ---------------------------------------------------------------------------
# 跟踪循环（provider 型任务的周期兜底 + 通知触发；订阅起停归它）
# ---------------------------------------------------------------------------

# 通知适配器回调形态：收到执行侧提示（举旗级，可丢）→ 触发一次核实；
# 提供者级订阅（如 MCP attention 资源）不知道具体任务号，传空串即可
TaskNotificationCallback = Callable[[str], None]
# 退订句柄（订阅起停归跟踪循环；该提供者名下无进行中任务时退订）
Unsubscribe = Callable[[], None]


class TaskTracker:
    """provider 型任务的跟踪服务（照 ``ToolHealthMonitor``：循环 + 可测单步）。

    - ``track(...)``：登记进记录表并订阅执行侧通知（通知适配器按**提供者
      复用**——首个任务触发订阅，名下任务清空后退订）
    - ``step()``：单步核实——对每个进行中的 provider 型任务，经归属
      provider 的查询适配器拉取快照并写入记录表（真变化才发事件）；
      附带无进展提醒（``wait_timeout_ms`` 停滞 → 告警不杀任务，顺延一个
      周期）。**测试直接驱动本方法，无需 sleep**
    - ``notify(task_id)``：通知适配器回调（举旗级、非阻塞——可能跑在
      provider 消息循环内）；唤醒循环提前进入一次 ``step``
    - agent 型任务（委派）：执行 Agent 唯一写入，本循环不代写
    """

    def __init__(
        self,
        registry: "ToolRegistry",
        records: TaskRecords,
        *,
        poll_interval_ms: int = 2000,
        wait_timeout_ms: int = 1_800_000,
        clock: Optional[Callable[[], int]] = None,
    ) -> None:
        self._registry = registry
        self._records = records
        self._poll_interval_ms = poll_interval_ms
        self._wait_timeout_ms = wait_timeout_ms
        self._clock = clock or now_ms
        self._wakeup = asyncio.Event()
        # 订阅按提供者复用（非每任务）：provider 名 → 退订句柄
        self._subscriptions: Dict[str, Unsubscribe] = {}
        # 停滞告警间隔记录（告警后顺延一个 wait_timeout 周期）
        self._stall_alerted_at: Dict[str, int] = {}
        self._task: Optional[asyncio.Task[None]] = None
        self._stopping = False

    @property
    def poll_interval_ms(self) -> int:
        return self._poll_interval_ms

    @property
    def task_records(self) -> TaskRecords:
        """记录表引用（Agent 侧查询自己名下任务用；写入仍走单写者规则）。"""
        return self._records

    def start(self) -> None:
        """启动跟踪循环（非阻塞；已启动则跳过）。无进行中任务时靠周期兜底节拍。"""
        if self._task is not None and not self._task.done():
            return
        self._stopping = False
        self._task = asyncio.create_task(self._loop(), name="task-tracker")

    async def stop(self) -> None:
        """停止跟踪循环并退订全部通知（等待上限 5 秒）。"""
        self._stopping = True
        self._wakeup.set()
        task = self._task
        if task is not None:
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=5.0)
            except asyncio.TimeoutError:
                logger.warning("TaskTracker 循环取消等待超时（5s），放弃等待继续停机")
            self._task = None
        self._unsubscribe_all()

    def track(
        self,
        *,
        task_id: str,
        provider: str,
        tool: str,
        initiator: str,
        executor: Optional[str] = None,
        snapshot: Optional[Dict[str, Any]] = None,
    ) -> None:
        """登记 provider 型任务并订阅执行侧通知（受理回执路径调用）。

        执行者缺省 = 提供者名（provider 型任务的执行侧就是该提供者）。
        """
        self._records.register(
            task_id=task_id,
            provider=provider,
            tool=tool,
            initiator=initiator,
            executor=executor or provider,
            status="accepted",
            source="provider",
            snapshot=snapshot,
        )
        self._ensure_subscribed(provider, tool)
        self._wakeup.set()  # 登记即触发一次首查

    def notify(self, task_id: str = "") -> None:
        """通知适配器回调（举旗级、可丢）：触发一次核实。

        提供者级订阅（如 MCP attention 资源）不知道具体任务号——传空串
        即可（通知只是提示，核实由 step 对全部进行中任务做）。
        """
        self._wakeup.set()

    async def _loop(self) -> None:
        """跟踪主循环：醒 → 单步核实 → 等下一旗（通知举旗或周期兜底节拍）。"""
        try:
            while not self._stopping:
                try:
                    await self.step()
                except Exception as exc:  # noqa: BLE001 - 单步失败不杀循环
                    logger.exception(f"TaskTracker 单步核实异常: {exc}")
                # 先做后等：睡中到来的通知不会丢失（Event 在 wait 前已置位则立即醒）
                try:
                    await asyncio.wait_for(self._wakeup.wait(), timeout=self._poll_interval_ms / 1000)
                except asyncio.TimeoutError:
                    pass
                self._wakeup.clear()
        except asyncio.CancelledError:
            pass

    async def step(self) -> None:
        """单步核实全部进行中任务（provider 型经查询适配器；agent 型跳过）。

        附带：无进展提醒（``wait_timeout_ms`` 停滞 → 告警不杀任务，顺延
        一个周期）与孤立订阅退订（该提供者名下已无进行中任务）。
        拆出供测试直接驱动；无任务时为空操作。
        """
        active_providers: Dict[str, int] = {}
        for task_id in self._records.active_task_ids():
            record = self._records.get(task_id)
            if record is None:
                continue
            if record.source == "provider":
                await self._verify_one(record)
                if self._records.get(task_id) is not None:  # 终态核实后条目已移除
                    active_providers[record.provider] = active_providers.get(record.provider, 0) + 1
                else:
                    self._stall_alerted_at.pop(task_id, None)  # 任务收尾清告警记录
                    continue
            self._check_stall(record)
        # 订阅按提供者复用：名下无进行中任务的提供者退订
        for provider in list(self._subscriptions.keys()):
            if provider not in active_providers:
                self._release_subscription(provider)

    def _check_stall(self, record: TaskRecord) -> None:
        """无进展提醒：``updated_at_ms`` 距今超过 ``wait_timeout_ms`` → 停滞告警。

        告警经 ``task.changed`` 承载（``payload.alert=True``，status 保持
        当前值——告警是唤醒类通知不是状态变化）；不杀任务。同任务两个
        wait_timeout 周期内只告警一次（告警后顺延）。处于 ``queued`` 排队等待前序长任务
        释放通道的委派还没轮到开工，排队等待阶段不发无进展告警，真正出队执行后再重新起算。
        """
        if self._wait_timeout_ms <= 0:
            return
        # 还在待办队列等待前序任务释放执行通道时未开工，清除旧记录并跳过无进展巡检
        if record.status == "queued":
            self._stall_alerted_at.pop(record.task_id, None)
            return
        now = self._clock()
        if now - record.updated_at_ms < self._wait_timeout_ms:
            return
        last_alert_ms = self._stall_alerted_at.get(record.task_id, 0)
        if last_alert_ms >= record.updated_at_ms and now - last_alert_ms < self._wait_timeout_ms:
            return  # 本周期已告警过（顺延语义）
        self._stall_alerted_at[record.task_id] = now
        self._records.alert_stall(
            record.task_id,
            summary=(
                f"后台任务 {record.task_id} 已 {self._wait_timeout_ms // 1000}s 无进展（告警不终止任务，请检查或等待）"
            ),
        )

    async def _verify_one(self, record: TaskRecord) -> None:
        """核实单个 provider 型任务：查询适配器 → 记录表写入（真变化才发事件）。"""
        owner = self._registry.provider_of_tool(record.tool)
        if owner is None:
            logger.debug(f"任务 {record.task_id} 的工具 {record.tool} 无归属 provider，跳过核实")
            return
        query = getattr(owner, "query_task", None)
        if not callable(query):
            logger.debug(f"provider '{record.provider}' 不支持查询适配器（query_task），跳过核实")
            return
        try:
            result = await query(record.task_id)
        except Exception as exc:  # noqa: BLE001 - 查询失败按无新事实处理
            logger.warning(
                f"任务 {record.task_id} 查询适配器异常（provider={record.provider}）: {type(exc).__name__}: {exc}"
            )
            return
        if not isinstance(result, dict):
            return
        new_status = result.get("status")
        if new_status not in IN_PROGRESS_TASK_STATES and new_status not in TERMINAL_TASK_STATES:
            logger.debug(f"任务 {record.task_id} 查询返回未知状态 {new_status!r}，忽略")
            return
        snapshot = result.get("snapshot")
        self._records.update(
            record.task_id,
            new_status,
            snapshot=snapshot if isinstance(snapshot, dict) else None,
            summary=str(result.get("summary") or ""),
        )
        # 终态条目已移除；订阅退订统一由 step 尾部按提供者余量判定

    # ----- 订阅起停（归跟踪循环；按提供者复用） -----

    def _ensure_subscribed(self, provider: str, tool: str) -> None:
        """订阅执行侧通知（首个任务触发，重复调用幂等）。"""
        if provider in self._subscriptions:
            return
        owner = self._registry.provider_of_tool(tool)
        if owner is None:
            return
        subscribe = getattr(owner, "subscribe_task_notifications", None)
        if not callable(subscribe):
            return
        try:
            unsubscribe = subscribe(self.notify)
        except Exception as exc:  # noqa: BLE001 - 订阅失败降级周期兜底
            logger.warning(f"provider '{provider}' 通知订阅失败（降级周期兜底）: {type(exc).__name__}: {exc}")
            return
        if callable(unsubscribe):
            self._subscriptions[provider] = unsubscribe
            logger.debug(f"provider '{provider}' 已订阅执行侧通知（随任务起停复用）")

    def _release_subscription(self, provider: str) -> None:
        """退订指定提供者的执行侧通知（名下已无进行中任务）。"""
        unsubscribe = self._subscriptions.pop(provider, None)
        if unsubscribe is None:
            return
        try:
            unsubscribe()
            logger.debug(f"provider '{provider}' 已退订执行侧通知")
        except Exception as exc:  # noqa: BLE001 - 退订失败不阻断
            logger.warning(f"provider '{provider}' 退订异常（忽略）: {exc}")

    def _unsubscribe_all(self) -> None:
        for provider in list(self._subscriptions.keys()):
            self._release_subscription(provider)


# ---------------------------------------------------------------------------
# [tools.tasks] 配置兜底读取（正式配置段由配置线落，本函数只读不写）
# ---------------------------------------------------------------------------


def resolve_tasks_config(tools_cfg: Optional[Dict[str, Any]]) -> tuple[int, int, int]:
    """解析任务基建配置：``(poll_interval_ms, wait_timeout_ms, stall_auto_cancel_alerts)``。

    读取顺序：``[tools.tasks]`` 正式段 → 默认 ``(2000, 1800000, 3)``。
    节拍只认本模块自己的段：游戏 Agent 的执行节奏是它自己的事，
    框架不读任何游戏 Agent 的配置段（换游戏与框架无关）。
    ``stall_auto_cancel_alerts`` 是主播侧决断兜底的告警次数阈值：排队 /
    停着等定夺的委派连续收到这么多次停滞告警仍无决断即自动撤单。
    """
    tools = tools_cfg if isinstance(tools_cfg, dict) else {}

    tasks = tools.get("tasks")
    tasks = tasks if isinstance(tasks, dict) else {}

    def _pick(value: Any, default: int) -> int:
        return value if isinstance(value, int) and value > 0 else default

    poll = _pick(tasks.get("poll_interval_ms"), 2000)
    wait_timeout = _pick(tasks.get("wait_timeout_ms"), 1_800_000)
    stall_auto_cancel_alerts = _pick(tasks.get("stall_auto_cancel_alerts"), 3)
    return poll, wait_timeout, stall_auto_cancel_alerts


__all__ = [
    "TaskStatus",
    "TERMINAL_TASK_STATES",
    "ENDED_EXECUTION_STATES",
    "IN_PROGRESS_TASK_STATES",
    "DELIVERED_TASK_STATES",
    "REPLY_NOTE_KEY",
    "REPLY_NOTE_AT_KEY",
    "TaskSource",
    "ProviderTaskOutcome",
    "TaskRecord",
    "TaskRecords",
    "TaskTracker",
    "resolve_tasks_config",
]
