"""
BaseAgent —— Agent 协议六项

框架对 Agent 的**唯一要求**（最小契约）；Agent 内部完全自由。

## 协议六项（最小契约）
- 生命周期：start / stop / cleanup + 可重建性（工厂重建崩溃实例）
- 工具提供：list_tools() → 声明暴露的工具
- 事件上报：自由 emit + 可选声明事件族
- 状态读写：框架给**状态写入口**，按 Agent 名字空间隔离
- 健康：统一心跳协议
- 元数据：name / description

## 接入方式：继承 + 构造注入
```python
class MinecraftAgent(BaseAgent):
    def __init__(self, engine: MinecraftEngine):
        self._engine = engine
        super().__init__()

    def list_tools(self): ...
```

## 关键决策
- 框架级统一控制（pause/resume/shutdown）：由 ``AgentControl`` 工具提供
  （provider="framework"——框架内置提供，非独立源）
- 无子 Agent（用户定）：Agent 只有一层
"""

from __future__ import annotations

import abc
import asyncio
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, ClassVar, Dict, Iterable, List, Mapping, Optional, Sequence

from src.modules.events.names import CoreEvents
from src.modules.events.payloads.base import BasePayload
from src.modules.events.payloads.tasks import TaskChangedPayload

from src.modules.config.core_schemas import AgentSupervisorConfig
from src.modules.logging import get_logger
from src.modules.utils.time_utils import now_ms
from src.modules.tools.models import ToolSpec

if TYPE_CHECKING:
    from src.modules.agents.lead import LeadHandoverContext, LeadReadiness

logger = get_logger("BaseAgent")

# 简化 EventBus 类型提示（避免循环依赖；实际注入由 AgentManager 完成）
EventBusLike = Any

# 守护参数默认值的唯一权威：AgentSupervisorConfig（infra.toml
# [agent_supervisor] 段的 Schema）。构造未显式传参时从此处解析，
# 避免框架代码里散落魔法数。
_SUPERVISOR_DEFAULTS = AgentSupervisorConfig()


class AgentState(str, Enum):
    """Agent 状态机（默认实现，子类钩子可选覆盖）"""

    CREATED = "created"
    STARTING = "starting"
    RUNNING = "running"
    PAUSED = "paused"
    STOPPING = "stopping"
    STOPPED = "stopped"
    ERRORED = "errored"


@dataclass(slots=True)
class AgentHeartbeat:
    """心跳记录（统一心跳协议）"""

    agent_name: str
    last_heartbeat_ms: int = 0
    is_alive: bool = True
    extra: Dict[str, Any] = field(default_factory=dict)


class BaseAgent(abc.ABC):
    """Agent 协议基类。

    子类必须实现：
    - ``list_tools()``（工具提供）
    - 至少 ``start()`` 的核心动作（生命周期）
    - 提供 ``name`` / ``description``（元数据）

    子类**可选**覆盖：
    - ``_on_pause`` / ``_on_resume`` / ``_on_shutdown`` 钩子
    - ``emit_event`` 事件族来源（默认使用构造器注入的 EventBus）
    - ``_cleanup()`` 额外清理
    """

    # ----- 元数据（子类**必须**覆写）-----
    name: str = ""  # 子类必填
    description: str = ""  # 子类必填

    # ----- 事件族声明（可选）-----
    emits_events: Iterable[str] = ()  # 子类可声明自己发哪些事件族

    # ----- 动态主从协议（可选能力：默认不支持自主领航）-----
    supports_autonomous_lead: ClassVar[bool] = False

    # ----- 面向 LLM 的拒收提示文案（默认不含具体游戏工具名，框架层不出现游戏名；子类覆写指向自己的工具）-----
    # 结单拒收：调用方填了执行方内部目标号时，指引它让执行方用什么收场
    SETTLEMENT_REFUSAL_HINT: ClassVar[str] = "让执行方用它自己的目标管理工具收场"
    # 收尾守卫拒回解说时，指引游戏侧把收尾安排记到哪里
    WRAPUP_NOTE_HINT: ClassVar[str] = "收尾安排请记进你自己的笔记工具"

    def settlement_refusal_hint(self) -> str:
        """结单拒收提示：指引调用方改用执行方自己的目标工具收场（默认不含具体工具名）。"""
        return self.SETTLEMENT_REFUSAL_HINT

    def wrapup_note_hint(self) -> str:
        """收尾守卫拒回提示：指引游戏侧把收尾安排记进自己的笔记工具（默认不含具体工具名）。"""
        return self.WRAPUP_NOTE_HINT

    # ----- 内部状态 -----
    def __init__(
        self,
        *,
        event_bus: Optional[EventBusLike] = None,
        heartbeat_interval_ms: Optional[int] = None,
    ) -> None:
        # name 由子类显式声明（class attr）；不在 __init__ 兜底，避免掩盖错误
        # AgentManager.register 会拒绝空名（更明确的错误位置）
        self._state: AgentState = AgentState.CREATED
        self._event_bus = event_bus
        # 心跳间隔（毫秒）；未显式传入时用守护配置默认值；<=0 关闭心跳任务
        self._heartbeat_interval_ms: int = (
            heartbeat_interval_ms if heartbeat_interval_ms is not None else _SUPERVISOR_DEFAULTS.heartbeat_interval_ms
        )
        # 心跳后台任务（start 创建 / stop 取消；None = 未运行）
        self._heartbeat_task: Optional["asyncio.Task[None]"] = None
        # 用子类声明的 name 初始化心跳（如未声明 → 防御用空串；Manager 拒绝）
        self._heartbeat = AgentHeartbeat(agent_name=self.name or "", last_heartbeat_ms=now_ms())
        self._restart_count: int = 0
        # task.changed 唤醒订阅句柄（start 订阅 / stop 退订；None = 未订阅）
        self._task_wakeup_handler: Any = None
        # 本 Agent 注册进 ToolRegistry 的 provider 登记（(provider, registry) 列表；
        # 经 register_tool_provider 登记，unregister_tool_providers 逐一摘除）
        self._registered_providers: list[Any] = []
        # 本 Agent 持有的 MCP 客户端（经 register_mcp_client 登记；
        # close_mcp_clients 统一关闭，供 stop/重建/disable 路径调用）
        self._registered_mcp_clients: list[Any] = []
        # 异步锁用于状态转移
        # 注：asyncio.Lock 在同步 __init__ 创建后，到第一次 await 才会在 loop 上绑定
        self._lock = asyncio.Lock()
        logger.debug(f"Agent '{self.name or '<未命名>'}' 构造完成（描述: {self.description[:40] or '<空>'}…）")

    # ---------------- 生命周期 ----------------

    async def start(self) -> None:
        """默认实现：状态机；子类应 ``super().start()`` 或覆写 _on_start。"""
        async with self._lock:
            if self._state not in (AgentState.CREATED, AgentState.STOPPED, AgentState.ERRORED):
                logger.warning(f"Agent '{self.name}' start() 状态不正确: {self._state}")
                return
            self._state = AgentState.STARTING

        try:
            await self._on_start()
        except Exception as exc:  # noqa: BLE001 - 边界
            self._state = AgentState.ERRORED
            logger.exception(f"Agent '{self.name}' 启动失败: {exc}")
            raise

        self._subscribe_task_wakeup()
        self._start_heartbeat_loop()

        async with self._lock:
            self._state = AgentState.RUNNING
        self._heartbeat.last_heartbeat_ms = now_ms()
        logger.info(f"Agent '{self.name}' 已启动")

    async def stop(self) -> None:
        """默认实现：状态机；子类覆写 _on_stop 可做额外工作。"""
        async with self._lock:
            if self._state == AgentState.STOPPED:
                return
            self._state = AgentState.STOPPING
        await self._stop_heartbeat_loop()

        try:
            await self._on_stop()
        except Exception as exc:  # noqa: BLE001 - 边界
            self._state = AgentState.ERRORED
            logger.exception(f"Agent '{self.name}' 停止失败: {exc}")
            raise

        self._unsubscribe_task_wakeup()

        async with self._lock:
            self._state = AgentState.STOPPED
        logger.info(f"Agent '{self.name}' 已停止")

    async def cleanup(self) -> None:
        """资源释放（连接/后台任务）。默认实现: 调用 _on_cleanup 钩子。"""
        # 心跳任务兜底取消（stop 未被调用的异常路径）
        await self._stop_heartbeat_loop()
        await self._on_cleanup()
        logger.debug(f"Agent '{self.name}' 资源已清理")

    # ----- 心跳后台任务 -----

    def _start_heartbeat_loop(self) -> None:
        """创建心跳后台任务（start 成功路径调用；幂等）。

        ``heartbeat_interval_ms <= 0`` 时不创建（心跳关闭）；已有存活任务
        时跳过（重复 start 防御）。
        """
        if self._heartbeat_interval_ms <= 0:
            logger.debug(f"Agent '{self.name}' 心跳已关闭（interval_ms<=0），不创建心跳任务")
            return
        if self._heartbeat_task is not None and not self._heartbeat_task.done():
            return
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(), name=f"heartbeat-{self.name}")

    async def _heartbeat_loop(self) -> None:
        """周期写心跳；任何异常只记日志，不拖垮 Agent（任务退出由 stop 取消）。"""
        interval_s = self._heartbeat_interval_ms / 1000
        while True:
            await asyncio.sleep(interval_s)
            try:
                self.note_heartbeat()
            except Exception as exc:  # noqa: BLE001 - 心跳异常不拖垮 Agent
                logger.warning(f"Agent '{self.name}' 心跳写入异常（忽略）: {type(exc).__name__}: {exc}")

    async def _stop_heartbeat_loop(self) -> None:
        """取消心跳后台任务（stop / cleanup 路径调用；幂等）。"""
        task = self._heartbeat_task
        self._heartbeat_task = None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass  # 预期取消路径

    # ----- 内部钩子（子类可选覆写）-----

    async def _on_start(self) -> None:
        """子类启动钩子（打开连接、恢复状态）"""
        return None  # 默认空操作：子类覆写

    async def _on_stop(self) -> None:
        """子类停止钩子（优雅退出）"""
        return None  # 默认空操作：子类覆写

    def receive_delegation(self, *, instruction: str, task_id: str) -> Optional[str]:
        """接收委派入口（framework_delegate 调用；**默认拒收**）。

        Returns:
            拒收原因字符串（None = 已接收）。子类按需实现——典型做法：
            指令入队 + 唤醒自己的执行循环 + 队列项携带任务号（供后续
            把任务推进/终态写回任务记录表）。
        """
        return f"{self.name or type(self).__name__} 不接收委派（未实现接收入口或明确拒收）"

    def receive_prompt(self, *, content: str, source: str = "") -> bool:
        """接收递话入口（纯文本留言：插话纠正/补充/提醒；**默认拒收**）。

        与委派并列的原语——不派新任务、不进委派记录；source 仅用于日志
        （如 "streamer" / "operator"）。子类按需实现：典型做法是文本入队
        或拼进下一轮决策参考块，消化方式由各 Agent 自定。
        """
        del content, source
        logger.debug(f"Agent '{self.name or type(self).__name__}' 拒收递话（未实现消化通道）")
        return False

    def cancel_task(self, task_id: str, source: str = "") -> bool:
        """硬取消入口（运营/发起方强制了结；**默认拒收**）。

        与 receive_delegation / receive_prompt 并列三件套。语义：从执行
        Agent 的委派追踪清单移除该任务 + 记录写 cancelled 终态 + 通知执行
        循环停手——单写者规则不动（取消经执行 Agent，框架不代写记录）。
        任务不在本 Agent 追踪范围（未知号/已终态）时返回 False。
        source 仅用于日志与记录摘要。
        """
        del task_id, source
        logger.debug(f"Agent '{self.name or type(self).__name__}' 拒收取消（未实现取消入口）")
        return False

    async def cancel_task_now(self, task_id: str, source: str = "", reason: str = "") -> bool:
        """急取消入口（控制接口异步直调）：默认与 ``cancel_task`` 同义。

        能在撤单记录前让外部执行体（如游戏 Mod）立刻停手的 Agent 覆写本方法，
        先停手再走 ``cancel_task``；默认实现直接转发同步取消。``reason`` 仅
        用于随停手通知转给执行循环，默认实现忽略。
        """
        del reason
        return self.cancel_task(task_id, source=source)

    def delegation_settled_status(self, task_id: str) -> Optional[str]:
        """查询执行者侧已落终态委派的结果状态（如 succeeded / cancelled）。

        发起方结单撞"不在追踪范围"（收手与急取消都失败）时，控制接口用它判断
        能否幂等补记：执行者已按成功落终态的在制件按"已正常完成"结单，不再报
        "未知号或已终态"。未落过终态（仍在追踪、从未吸收或实现不支持查询）返回
        None——默认实现不支持查询，恒返回 None。
        """
        del task_id
        return None

    async def resume_actions(self) -> bool:
        """解除运营急停，未接入的 Agent 不接受该指令。"""
        return False

    async def stop_actions(self, reason: str = "", *, cancel_delegations: bool = False) -> bool | dict:
        """急停入口（控制接口异步直调；**默认拒收**）。

        语义：停掉本 Agent 当前所有在跑目标并注入一条叫停理由（含原文，
        供决策循环下一轮读到），默认不撤委派单；``cancel_delegations`` 为真时
        连名下委派单一起撤。不支持急停的 Agent 返回 False（控制接口映射 409）。
        """
        del reason, cancel_delegations
        logger.debug(f"Agent '{self.name or type(self).__name__}' 拒收急停（未实现急停入口）")
        return False

    async def release_delegation(self, task_id: str, *, reason: str = "", handover: bool = False) -> Optional[str]:
        """对正在做的委派收手（换活、先搁下或发起方结单时调用；**默认不支持**，返回 None）。

        语义：停掉本任务正在跑的外部动作，把 ``task_id`` 从本 Agent 的未读队列与在办追踪清单里摘除，
        **不写委派记录终态**——记录接下来记认定完成、放回待办还是作废取消，或新件被拒收时把旧件
        原样送回，统一由委派受理核心写。``handover=True`` 仅在 ``when_busy="replace"`` 立即换活时
        由受理核心传入，表示允许子类为紧接着的新任务保留一份紧凑交接摘要；普通结单/撤单/搁下均为
        ``False``，新任务应保持干净开局。返回一句简短的"做到哪了"（空串表示还没做出可见进展）；
        返回 ``None`` 表示本 Agent 不支持收手或该任务不在手上。
        """
        del task_id, reason, handover
        logger.debug(f"Agent '{self.name or type(self).__name__}' 不支持委派收手（未实现 release_delegation）")
        return None

    # ----- 动态主从协议钩子（子类按需覆写；默认不支持自主领航）-----

    def can_take_lead(self) -> bool:
        """当前运行态是否具备自主领航条件（如外部连接就绪、游戏已进入可玩世界）。

        默认返回 False；声明 ``supports_autonomous_lead = True`` 的游戏 Agent
        应结合实时健康态覆写本方法。
        """
        return False

    def lead_readiness(self) -> LeadReadiness:
        """返回自主领航就绪明细（三态 + 分项结果），供主从快照向控制台呈现未就绪原因。

        默认实现以 ``can_take_lead()`` 为唯一判据：通过即 ready；不通过即 fault
        并给通用兜底文案。有明确分项判据的游戏 Agent 应覆写本方法给出逐项明细。
        实现要求：只读内存标志位，不做任何 IO/网络调用（高频巡检路径会调）。
        """
        # 函数内 import 规避循环依赖：lead.py 依赖本模块的 BaseAgent
        from src.modules.agents.lead import LeadReadiness, LeadReadinessItem

        if self.can_take_lead():
            return LeadReadiness(
                ready=True,
                state="ready",
                reason="",
                items=[LeadReadinessItem(label="就绪", ok=True)],
            )
        return LeadReadiness(
            ready=False,
            state="fault",
            reason="未就绪",
            items=[LeadReadinessItem(label="就绪", ok=False)],
        )

    async def enter_lead(self, context: LeadHandoverContext) -> bool:
        """接管游戏主控权并接收交接记忆摘要（返回 True 表示成功进入自主主控态）。

        触发条件：流程单进入游戏环节或运营手动切换至该游戏主控时由协调器调用。
        默认拒收返回 False，对既有非自主 Agent 保持完全兼容。
        """
        del context
        logger.debug(f"Agent '{self.name or type(self).__name__}' 不支持接管自主主控（默认拒收 enter_lead）")
        return False

    async def yield_lead(self, *, reason: str = "") -> str:
        """交出游戏主控权并返回紧凑收尾摘要（供主播无缝接回话题）。

        触发条件：游戏环节结束、人工切回主播主控或游戏断连回收时由协调器调用。
        """
        del reason
        return ""

    def receive_viewer_message(self, sender: str, content: str) -> None:
        """游戏主控可以旁听公开弹幕，用于核对转述。默认忽略。"""
        del sender, content

    def receive_spoken_echo(self, text: str, *, source: str = "", timestamp_ms: int = 0) -> None:
        """接收主播实时发声回声（纯同步旁路写入，不主动唤醒游戏决策循环）。

        触发条件：游戏主控期间主播完成一次发声后，协调器同步转发文本，让游戏侧
        知道刚才观众听到了什么，避免重复表述或冲突操作。
        """
        del text, source, timestamp_ms
        return None

    def receive_rundown_update(
        self,
        *,
        segment_id: str = "",
        segment_title: str = "",
        segment_goal: str = "",
        expected_ms: int = 0,
        segment_notes: str = "",
        rundown_finished: bool = False,
    ) -> None:
        """接收流程单环节变更同步通知（纯同步旁路写入，默认空操作）。

        触发条件：处于游戏自主主控期间流程单推进、续时或推进至结束（``rundown_finished=True``）时，
        由动态主从协调器同步给当前主控游戏 Agent，防止游戏侧交接记忆摘要整场停留在旧环节。
        ``segment_notes`` 承载当前环节的导演备注，``rundown_finished`` 标识整场流程单已结束。
        """
        del segment_id, segment_title, segment_goal, expected_ms, segment_notes, rundown_finished
        return None

    def receive_silence_nudge(self, *, silent_ms: int) -> None:
        """接收直播间静默暖场提醒（纯同步旁路写入，默认空操作）。

        触发条件：处于游戏自主主控期间全场连续无声达到配置阈值且无观众弹幕/运营提醒待处理时，
        由动态主从协调器通知当前主控游戏 Agent 按需提交一句实况解说，不强行打断当前游戏行动。
        """
        del silent_ms
        return None

    def receive_wrapup_notice(self, *, cancelled: bool) -> None:
        """接收直播间准备下播通知（纯同步旁路写入，默认只记日志）。

        触发条件：运营发起准备下播（进入或取消）时，主播侧经动态主从协调器
        通知当前主控游戏 Agent 开始安排游戏内收尾（或恢复常规推进）；
        支持自主主控的子类应覆写本方法把通知送进自己的决策循环。
        """
        logger.debug(f"BaseAgent 收到准备下播通知（cancelled={cancelled}，默认实现仅记录）")

    def receive_rundown_nudge(
        self,
        *,
        segment_id: str = "",
        segment_title: str = "",
        elapsed_ms: int = 0,
        expected_ms: int = 0,
        next_segment_id: str = "",
        next_segment_title: str = "",
    ) -> None:
        """接收流程单环节到期/超时提醒（纯同步旁路写入，默认空操作）。

        触发条件：处于游戏自主主控期间流程单当前非杂谈环节停留超期时，
        由动态主从协调器按节流间隔通知当前主控游戏 Agent，提示其自主调用
        ``rundown_control`` 选择切换下一环节（``next``）或为本环节续期（``renew``）。
        """
        del segment_id, segment_title, elapsed_ms, expected_ms, next_segment_id, next_segment_title
        return None

    async def receive_suggestion(
        self,
        content: str,
        *,
        source: str = "streamer",
        source_dialogue: Optional[List[str]] = None,
    ) -> bool:
        """接收非强杀建议（观众点菜/善意提醒，不建委派记录、不打断当前行动）。

        支持自主主控的子类应覆写本方法以按自身节奏吸收建议；未覆写时回退到
        ``receive_prompt``（未覆写 ``receive_prompt`` 的基类默认拒收返回 False）。
        """
        del source_dialogue
        return self.receive_prompt(content=content, source=source)

    def capability_notes(self) -> Sequence[str]:
        """供系统能力目录读取的额外能力说明（默认空；游戏 Agent 可暴露运行时能力清单）。

        只读内存或已有缓存，不做 IO，不写入模型上下文；AgentControlProvider 的
        framework_capabilities 对查询做匹配时使用，让其他 Agent 的能力能被发现。
        """
        return ()

    async def query_short_term_memory(
        self,
        query: str,
        *,
        scope: str = "all",
        limit: int = 6,
    ) -> Sequence[Mapping[str, Any]]:
        """查询本 Agent 持有的本场短期记忆只读条目（默认空实现，供跨 Agent 记忆回忆聚合）。

        返回只读字典序列，约定包含 ``text`` / ``timestamp_ms`` / ``source_label`` / ``private``
        等结构化字段；未实现或无记忆时返回空元组，框架层不耦合任何具体游戏实现。
        """
        del query, scope, limit
        return ()

    def on_task_notification(self, payload: TaskChangedPayload) -> None:
        """任务变化通知钩子（``task.changed``，仅发起方是自己时被调）。

        默认实现只记日志。子类覆写做**注入消息 + 唤醒**（把任务变化送进
        自己的决策/执行循环；通知是提示，需要事实再查任务记录表）。
        """
        logger.debug(
            f"Agent '{self.name}' 收到任务变化通知: task_id={getattr(payload, 'task_id', '?')} "
            f"status={getattr(payload, 'status', '?')}"
        )

    def _subscribe_task_wakeup(self) -> None:
        """订阅 ``task.changed``（start 尾部调用；按发起方过滤后派发钩子）。"""
        if self._event_bus is None or self._task_wakeup_handler is not None:
            return
        agent = self

        async def _on_task_changed(event_name: str, payload: TaskChangedPayload, source: str) -> None:
            if payload.initiator != agent.name:
                return  # 只唤醒发起方（其他人任务的变化与本 Agent 无关）
            agent.on_task_notification(payload)

        self._task_wakeup_handler = _on_task_changed
        self._event_bus.on(CoreEvents.TASK_CHANGED, _on_task_changed, model_class=TaskChangedPayload)

    def _unsubscribe_task_wakeup(self) -> None:
        """退订 ``task.changed``（stop 尾部调用；幂等）。"""
        if self._event_bus is None or self._task_wakeup_handler is None:
            return
        try:
            self._event_bus.off(CoreEvents.TASK_CHANGED, self._task_wakeup_handler)
        except Exception as exc:  # noqa: BLE001 - 退订失败不阻断停机
            logger.warning(f"Agent '{self.name}' task.changed 退订异常（忽略）: {exc}")
        self._task_wakeup_handler = None

    async def _on_cleanup(self) -> None:
        """子类资源清理钩子"""
        return None  # 默认空操作：子类覆写

    async def _on_pause(self) -> None:
        """子类暂停钩子（默认空操作，仅切状态）"""
        return None  # 默认空操作：子类覆写

    async def _on_resume(self) -> None:
        """子类恢复钩子"""
        return None  # 默认空操作：子类覆写

    async def _on_shutdown(self) -> None:
        """子类停机钩子（更严格，可能停止外部资源）"""
        return None  # 默认空操作：子类覆写

    # ----- 控制操作（框架统一控制，由 AgentControl 工具调用） -----

    async def pause(self) -> None:
        async with self._lock:
            if self._state != AgentState.RUNNING:
                logger.warning(f"Agent '{self.name}' pause() 非法转移，拒绝（当前状态: {self._state}）")
                return
            self._state = AgentState.PAUSED
        await self._on_pause()
        logger.info(f"Agent '{self.name}' 已暂停")

    async def resume(self) -> None:
        async with self._lock:
            if self._state != AgentState.PAUSED:
                logger.warning(f"Agent '{self.name}' resume() 非法转移，拒绝（当前状态: {self._state}）")
                return
            self._state = AgentState.RUNNING
        await self._on_resume()
        logger.info(f"Agent '{self.name}' 已恢复")

    async def shutdown(self) -> None:
        """比 stop 更严格的停机（外部资源/进程）"""
        await self.stop()
        await self._on_shutdown()
        logger.info(f"Agent '{self.name}' 已 shutdown")

    # ---------------- 工具提供 ----------------

    def register_tool_provider(
        self,
        provider: Any,
        *,
        registry: Any,
        replace_existing: bool = False,
    ) -> int:
        """经基类入口把 provider 注册进 ToolRegistry 并登记归属。

        Agent 子类在启动期用本方法替代直调 ``registry.register_provider``；
        登记后 ``unregister_tool_providers`` 可在 stop 路径逐一摘除，
        避免 disable/重建时 registry 里残留本 Agent 的工具。
        registry 为 None（未注入）时不注册也不登记，返回 0。
        ``replace_existing=True`` 用于 Agent 私有提供者显式接管同名工具槽位。
        可见名单由各 ToolSpec 的 ``visible_to`` 字段声明（见
        ``ToolRegistry.register_provider``），注册表从 spec 现算。
        """
        if registry is None:
            return 0
        count = (
            registry.register_provider(provider, replace_existing=True)
            if replace_existing
            else registry.register_provider(provider)
        )
        if not any(p is provider for p, _ in self._registered_providers):
            self._registered_providers.append((provider, registry))
        return count

    def registered_tool_providers(self) -> list[Any]:
        """本 Agent 登记进 ToolRegistry 的工具提供者对象（只读快照）。

        连接健康墙的 Agent 依赖聚合读此口径：Agent 依赖哪些外部连接
        由其登记的提供者名单表达（如游戏 Agent 的 MCP 提供者），无需
        各 Agent 包另维护一份依赖映射。"""
        return [provider for provider, _ in self._registered_providers]

    def unregister_tool_providers(self) -> int:
        """从 registry 摘除本 Agent 登记的全部 provider（stop/清理路径调用；幂等）。"""
        removed = 0
        for provider, registry in self._registered_providers:
            try:
                removed += registry.unregister_provider(provider)
            except Exception as exc:  # noqa: BLE001 - 摘除失败不阻断停机
                logger.warning(f"Agent '{self.name}' 摘除 provider '{provider.name}' 异常: {exc}")
        self._registered_providers.clear()
        return removed

    def register_mcp_client(self, client: Any) -> None:
        """登记本 Agent 持有的 MCP 客户端（重复登记同一实例自动去重）。"""
        if client is not None and not any(c is client for c in self._registered_mcp_clients):
            self._registered_mcp_clients.append(client)

    async def close_mcp_clients(self) -> None:
        """关闭本 Agent 登记的全部 MCP 客户端（重建/disable 前调用；幂等）。

        单个客户端关闭失败仅记日志，不影响其余客户端关闭。
        """
        for client in self._registered_mcp_clients:
            try:
                await client.close()
            except Exception as exc:  # noqa: BLE001 - 关闭失败不阻断停机
                logger.warning(f"Agent '{self.name}' 关闭 MCP 客户端异常: {type(exc).__name__}: {exc}")
        self._registered_mcp_clients.clear()

    @abc.abstractmethod
    def list_tools(self) -> Iterable[ToolSpec]:
        """声明本 Agent 暴露的工具。空集合表示不暴露。"""

    # ---------------- 事件上报 ----------------

    async def emit_event(
        self,
        event_name: str,
        payload: BasePayload,
        source: Optional[str] = None,
    ) -> None:
        """封装 emit：子类直接调，无需关心 bus 是否为 None。"""
        if self._event_bus is None:
            logger.debug(f"Agent '{self.name}' 无 EventBus，跳过 emit: {event_name}")
            return
        await self._event_bus.emit(
            event_name,
            payload,
            source=source or self.name,
        )

    # ---------------- 状态读写 ----------------

    @property
    def state(self) -> AgentState:
        return self._state

    @property
    def heartbeat(self) -> AgentHeartbeat:
        return self._heartbeat

    def note_heartbeat(self) -> None:
        """统一心跳：写入当前时刻。"""
        self._heartbeat.last_heartbeat_ms = now_ms()
        self._heartbeat.is_alive = True

    def is_alive(self, *, dead_threshold_ms: int = 60_000) -> bool:
        """粗略存活判定（last_heartbeat 距今超过阈值 → 死）。"""
        delta = now_ms() - self._heartbeat.last_heartbeat_ms
        return delta < dead_threshold_ms

    # ----- 工厂重建（崩溃重启前提） -----

    def increment_restart_counter(self) -> None:
        self._restart_count += 1

    def carry_restart_count(self, count: int) -> None:
        """继承前实例的重启计数（AgentManager.rebuild 换实例后调用）。

        重建产出的是全新实例（计数归零）；由 manager 把累计次数搬运到
        新实例上，保证 restart_count 只读观察者跨重建连续。
        """
        self._restart_count = max(0, count)

    @property
    def restart_count(self) -> int:
        return self._restart_count

    def __repr__(self) -> str:
        return f"<{self.__class__.__name__} name='{self.name}' state={self._state.value}>"


__all__ = ["AgentState", "AgentHeartbeat", "BaseAgent"]
