"""
AgentControl —— 框架级 Agent 控制与委派/递话/结单

- framework_delegate / framework_task_settle / framework_task_status：
  跨 Agent 委派原语——每个执行者任何时刻至多一件【在做】，其余都在【待办】（还没开工的、
  先搁下带进度的）；换活必须同时交代在做那件怎么结（做完了 / 先搁下 / 不做了），
  日常结单与撤单直接报短编号（"在做"、"待办1"……），不把内部任务号念给模型
- framework_prompt：递话原语——纯文本留言（给正在做的同一件事补充要求，或在聊天里回话），
  不派新任务、不进账本；与委派共享 Agent 侧文本接缝，记账分家
- provider="framework"（框架内置提供，非独立源；可见名单默认仅主播侧）
- pause / resume / shutdown / 状态查询等控制能力由 ``AgentControl`` 类本体承载，
  不进 LLM 工具面；控制面（DashboardServer）经 API 直调，并与工具面共用同一个
  ``DelegationCore`` 单例

LLM 工具面注册方式（framework provider 含 delegate/prompt/task_status/task_settle 四个 spec）：
```python
core = DelegationCore(manager, task_ledger, event_bus=event_bus)
provider = build_agent_control_provider(manager, task_ledger, event_bus=event_bus, delegation_core=core)
tool_registry.register_provider(provider)
```
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, ClassVar, Dict, Iterable, List, Mapping, Optional, Sequence

from src.modules.agents.base import BaseAgent
from src.modules.agents.delegation_board import find_item, read_board
from src.modules.agents.delegation_core import DelegationCore, _emit_prompted
from src.modules.agents.delegation_text import mark_prompt
from src.modules.agents.game_tools import business_fail_result
from src.modules.agents.lead import STREAMER_AGENT_NAME, CommentaryRequest, LeadCoordinator
from src.modules.agents.manager import AgentManager
from src.modules.logging import get_logger
from src.modules.tools.models import ToolCallAttachment, ToolExecutionResult, ToolInvocation, ToolSpec
from src.modules.tools.provider import BaseToolProvider
from src.modules.tools.tasks import TaskLedger, TaskRecord
from src.modules.types.emotion_vocab import Emotion
from src.modules.utils.time_utils import now_ms

logger = get_logger("AgentControl")

# 提供者标识统一来源（ToolSpec.provider / 注册名前缀；主播 Planner 据此识别委派工具面）
PROVIDER_NAME = "framework"

_VALID_COMMENTARY_URGENCY = frozenset({"normal", "high"})

#: 解说素材工具说明（仅游戏主控 Agent 可见）
_COMMENTARY_DESCRIPTION = (
    "把当前游戏现场值得向观众聊的 1-2 句客观动态、阶段打算或结果进展提交给主播，由主播按人设润色发声。"
    "调用回执里 spoken=true 表示这条要点已经交给主播润色并向观众发声；spoken=false 表示没有发声——"
    "通常是同一轮里主播已经发过声、这条被去重，或距上一次发声太近被转为仅记录；"
    "这条内容你确实希望观众听到时，把 urgency 填 high 或在下一轮重新提交一次。"
    "打算开展新行动或切换阶段目标时，可先提交解说交代打算，再调用执行工具发起目标（或同一步把解说放在执行之前）；"
    "进行时只陈述打算或正在推进的进度，不提前夹带未确认的完成结论。"
    "画面只是一眼的参考：认出眼前是什么、有多少，以查证类目标的回执为准，未查证的第一眼印象不提交给观众。"
    "只在自己正处于游戏自主主控态时可用；不直接对观众喊话。"
)

#: 游戏主控态建议工具说明（仅主播可见）
_SUGGEST_DESCRIPTION = (
    "在游戏自主主控期间，向当前主控游戏 Agent 转达观众建议、点菜或善意提醒。"
    "不建委派账本、不强杀或打断游戏正在执行的行动，由游戏方结合当前局面自行决定是否采纳。"
)


# -------------------- 工具规格 --------------------

#: 委派工具的固定说明
_DELEGATE_DESCRIPTION = (
    "安排目标 Agent 做一件事（给目标与完成标准，不给步骤），或把【待办】里已有的一件提上来做。"
    "每个目标任何时刻至多一件【在做】，其余都在【待办】。目标手上已有【在做】时："
    "when_busy='queue'（默认）排进待办后面，轮到时自动送达，不用重复派；"
    "when_busy='replace' 停下手上那件换成这件——此时必须同时填 current 交代当前【在做】怎么结："
    "'done'（已经做完了结单）/ 'shelve'（先搁下放回待办最前，保留做到哪）/ 'drop'（不做了作废）。"
)

#: 递话工具的固定说明
_PROMPT_DESCRIPTION = (
    "向目标 Agent 递话：不派新任务、不改账面单子。分两种（kind）："
    "'requirement'（默认）只给当前【在做】的同一件事补充要求、限制或回答卡点，要做的事变了（完成标准变了）"
    "必须改用 framework_delegate 换单；'chat' 只是在游戏聊天里回一句话，不改手上的事。"
)

#: 任务状态工具规格
_TASK_STATUS_SPEC: ToolSpec = ToolSpec(
    name="task_status",
    description=(
        "查询委派任务或回执型工具任务的当前状态与快照：可填 item（短编号如 '在做'、'待办1'）或 task_id。"
        "查询执行方的工作文档（待办/笔记/近期上报）用各游戏 Agent 自己的读取工具。"
    ),
    parameters_schema={
        "type": "object",
        "properties": {
            "agent": {"type": "string", "description": "目标 Agent 注册名（用 item 查询且仅有一个可委派目标时可留空）"},
            "item": {"type": "string", "description": "看板短编号（'在做' 或 '待办1'、'待办2'……）"},
            "task_id": {"type": "string", "description": "受理回执返回的任务号（可选，与 item 二选一）"},
        },
    },
    kind="sync",
    provider=PROVIDER_NAME,
)

#: 任务结单/搁下/撤单工具规格（取代旧 task_cancel，支持短编号三选一）
_TASK_SETTLE_SPEC: ToolSpec = ToolSpec(
    name="task_settle",
    description=(
        "按短编号处置一件委派（不用内部任务号，直接填【我手头在游戏里做的事】或【待办】里的 '在做'、'待办1'……）。"
        "outcome 三选一：'done'=认定这件已经做完了结单（在做的会收手并自动送达下一件待办）；"
        "'shelve'=把【在做】先停下搁回待办最前（保留做到哪）；"
        "'drop'=这件不做了撤单作废（待办件直接移除，不影响正在做的另一件）。"
        "执行方自己在游戏里挂的子目标不归这里管。"
    ),
    parameters_schema={
        "type": "object",
        "properties": {
            "agent": {"type": "string", "description": "目标 Agent 注册名（仅有一个可委派目标时可留空）"},
            "item": {
                "type": "string",
                "description": "要处置哪一件：填短编号 '在做' 或 '待办1'、'待办2'……",
            },
            "outcome": {
                "type": "string",
                "enum": ["done", "shelve", "drop"],
                "description": "处置结果：'done'=做完了结单，'shelve'=先搁下回待办最前，'drop'=不做了作废",
            },
            "progress": {
                "type": "string",
                "description": "选填：outcome='shelve' 时记一句做到哪了，或结单备注",
            },
        },
        "required": ["item", "outcome"],
    },
    kind="sync",
    provider=PROVIDER_NAME,
)


class AgentControl:
    """框架级控制——直接调用接口（不进 ToolRegistry，供 Dashboard REST 控制面使用）。"""

    def __init__(
        self,
        manager: AgentManager,
        task_ledger: Optional[TaskLedger] = None,
        event_bus: Optional[Any] = None,
        clock: Optional[Callable[[], int]] = None,
        *,
        delegation_core: Optional[DelegationCore] = None,
        lead_coordinator: Optional[LeadCoordinator] = None,
    ) -> None:
        self._manager = manager
        self._task_ledger = (
            task_ledger
            if task_ledger is not None
            else (delegation_core._task_ledger if delegation_core is not None else None)
        )
        self._event_bus = event_bus
        self._delegation = delegation_core or DelegationCore(manager, self._task_ledger, event_bus, clock)
        self._lead_coordinator = lead_coordinator

    @property
    def delegation_core(self) -> DelegationCore:
        return self._delegation

    @property
    def lead_coordinator(self) -> Optional[LeadCoordinator]:
        """动态主从协调器（未注入时返回 None）。"""
        return self._lead_coordinator

    async def pause(self, name: str) -> bool:
        agent = self._manager.get_agent_by_name(name)
        if agent is None:
            logger.warning(f"pause_agent: 未找到 Agent '{name}'")
            return False
        await agent.pause()
        return True

    async def resume(self, name: str) -> bool:
        agent = self._manager.get_agent_by_name(name)
        if agent is None:
            logger.warning(f"resume_agent: 未找到 Agent '{name}'")
            return False
        await agent.resume()
        return True

    async def shutdown(self, name: str) -> bool:
        agent = self._manager.get_agent_by_name(name)
        if agent is None:
            logger.warning(f"shutdown_agent: 未找到 Agent '{name}'")
            return False
        await agent.shutdown()
        return True

    async def prompt(self, name: str, content: str, *, source: str = "operator") -> dict:
        """向指定 Agent 递话（控制面直调，供运营 REST）。"""
        agent = self._manager.get_agent_by_name(name)
        if agent is None:
            logger.warning(f"prompt: 未找到 Agent '{name}'")
            return {"ok": False, "error": "not_found", "message": f"Agent 不存在: {name}"}
        delivered = agent.receive_prompt(content=content, source=source)
        if not delivered:
            logger.info(f"prompt: Agent '{name}' 拒收递话（source={source}）")
            return {"ok": False, "error": "refused", "message": f"Agent '{name}' 拒收递话（未实现消化通道或留言已满）"}
        _emit_prompted(self._event_bus, target=name, content=content, source=source)
        return {"ok": True, "delivered": True, "executor": name}

    async def cancel_task(self, name: str, task_id: str, *, source: str = "operator", reason: str = "") -> dict:
        """硬取消指定 Agent 的任务（控制面直调，供运营 REST）。

        账本在位且该任务是委派单时走统一 ``DelegationCore.settle(outcome='drop')``：
        待办件直接移除不碰执行者，在做件收手后自动送达下一件待办；
        无账本或非委派任务走执行 Agent 的 ``cancel_task_now``。
        """
        agent = self._manager.get_agent_by_name(name)
        if agent is None:
            logger.warning(f"cancel_task: 未找到 Agent '{name}'")
            return {"ok": False, "error": "agent_not_found", "message": f"Agent 不存在: {name}"}
        if self._task_ledger is not None:
            rec = self._task_ledger.get(task_id)
            if rec is not None and rec.source == "agent" and rec.tool == "framework_delegate":
                settled = await self._delegation.settle(
                    target_name=name, item_ref=task_id, outcome="drop", caller=source, progress=reason
                )
                if settled.ok:
                    return {"ok": True, "cancelled": True}
                return {"ok": False, "error": "task_not_found", "message": settled.message}
        cancelled = await agent.cancel_task_now(task_id, source=source, reason=reason)
        if not cancelled:
            logger.info(f"cancel_task: Agent '{name}' 拒收取消（task_id={task_id}）")
            return {
                "ok": False,
                "error": "task_not_found",
                "message": f"任务不存在或已终态: {task_id}（Agent '{name}' 未在追踪）",
            }
        return {"ok": True, "cancelled": True}

    async def stop_actions(self, name: str, reason: str = "", *, cancel_delegations: bool = False) -> dict:
        """急停指定 Agent（控制面直调，供运营 REST）。"""
        agent = self._manager.get_agent_by_name(name)
        if agent is None:
            logger.warning(f"stop_actions: 未找到 Agent '{name}'")
            return {"ok": False, "error": "agent_not_found", "message": f"Agent 不存在: {name}"}
        stopped = await agent.stop_actions(reason, cancel_delegations=cancel_delegations)
        if not stopped:
            logger.info(f"stop_actions: Agent '{name}' 不支持急停")
            return {"ok": False, "error": "not_supported", "message": f"Agent '{name}' 不支持急停"}
        return {"ok": True, "stopped": True}

    async def delegate(
        self,
        name: str,
        instruction: str,
        *,
        initiator: str = "operator",
        urgent: bool = False,
        when_busy: str = "queue",
        current: str = "",
        progress: str = "",
    ) -> dict:
        """运营直派任务（控制面直调，供 REST）：与主播委派共用同一个 ``DelegationCore``。

        门禁：目标正处于游戏自主主控态时返回 ``game_in_lead`` 业务拒绝（口径与工具路径
        门禁 ``_guard_target_in_game_lead`` 一致）——不接受直派强杀，请走建议通道。
        """
        lead_coordinator = self._lead_coordinator
        if lead_coordinator is not None and lead_coordinator.is_agent_leading(name):
            logger.info(f"delegate: 目标 '{name}' 正在游戏自主主控态，拒绝运营直派（game_in_lead）")
            return {
                "ok": False,
                "error": "game_in_lead",
                "message": (
                    f"当前由游戏 Agent '{name}' 自主主控游戏节奏，暂不接受运营直派委派或强杀操作；"
                    "请改用建议通道（POST /api/v1/agents/lead/suggest）转达建议，不要干预或强杀它的执行。"
                ),
            }
        outcome = await self._delegation.delegate(
            target_name=name,
            instruction=instruction,
            caller=initiator,
            when_busy=when_busy,
            current=current,
            progress=progress,
            urgent=urgent,
        )
        if outcome.ok:
            receipt: dict = {
                "ok": True,
                "accepted": True,
                "task_id": outcome.task_id,
                "executor": outcome.executor,
                "item": outcome.item,
            }
            if outcome.queued:
                receipt["queued"] = True
                receipt["queue_position"] = outcome.queue_position
            return receipt
        logger.info(f"delegate: 运营直派未受理（{outcome.error}）: {initiator} -> {name}")
        return {"ok": False, "error": outcome.error, "message": outcome.message}

    def list_agents(self) -> List[str]:
        return self._manager.list_agents()

    def state_of(self, name: str) -> Optional[dict]:
        agent = self._manager.get_agent_by_name(name)
        if agent is None:
            return None
        alive = self._manager.is_agent_alive(name)
        return {
            "name": agent.name,
            "state": agent.state.value,
            "heartbeat_ms": agent.heartbeat.last_heartbeat_ms,
            "is_alive": alive if alive is not None else agent.is_alive(),
            "restart_count": agent.restart_count,
        }


# -------------------- Provider：注册进 ToolRegistry --------------------


@dataclass(slots=True)
class SuggestAttachment(ToolCallAttachment):
    """framework_suggest 随调用单附带的宿主材料（不暴露给 LLM 工具参数 Schema）。

    主播 Planner 在调用 framework_suggest 时把本回合观众原话经本附件递给 AgentControlProvider，
    使坐标、物品名与原始诉求逐字送达主控游戏侧，同时不污染 LLM 工具声明。
    """

    source_dialogue: List[str] = field(default_factory=list)


@dataclass(slots=True)
class AgentControlProvider(BaseToolProvider):
    """把 framework LLM 工具面（delegate / prompt / task_status / task_settle 及动态主从工具）注册到 ToolRegistry。"""

    manager: AgentManager
    task_ledger: Optional[TaskLedger] = None
    event_bus: Optional[Any] = None
    clock: Optional[Callable[[], int]] = None
    delegation_core: Optional[DelegationCore] = None
    lead_coordinator: Optional[LeadCoordinator] = None
    # 收尾状态查询（True = 直播正处准备下播）：收尾闸的事实源注入面（构造注入，
    # 生产组合根接场次管理器的 wrapup_active_pk）；缺席时视为不在收尾（不拦）
    wrapup_active_provider: Optional[Callable[[], bool]] = None
    _delegation: DelegationCore = field(init=False, repr=False)

    category: ClassVar[str] = "framework"
    # 名册增删时由 AgentManager 触发 ToolRegistry.refresh_provider_tools，动态刷新候选列表与主从工具
    syncs_with_agent_roster: ClassVar[bool] = True

    def __post_init__(self) -> None:
        if self.delegation_core is not None:
            self._delegation = self.delegation_core
            if self.task_ledger is None:
                self.task_ledger = self.delegation_core._task_ledger
        else:
            self._delegation = DelegationCore(self.manager, self.task_ledger, self.event_bus, self.clock)

    def _now_ms(self) -> int:
        """统一取当前毫秒时间戳（优先走注入的假时钟，便于确定性测试）。"""
        return self.clock() if self.clock is not None else now_ms()

    @property
    def name(self) -> str:
        return PROVIDER_NAME

    async def setup(self) -> None:
        """随 ToolRegistry.start_providers 启动看门狗低频巡检循环。"""
        self._delegation.start()

    async def cleanup(self) -> None:
        """随 ToolRegistry.stop_providers 停止看门狗低频巡检循环。"""
        await self._delegation.stop()

    def list_tools(self) -> Iterable[ToolSpec]:
        """基础四件（委派/递话/状态/结单）；启用动态主从且存在自主候选时追加解说与建议工具。"""
        specs: List[ToolSpec] = [self._delegate_spec(), self._prompt_spec(), _TASK_STATUS_SPEC, _TASK_SETTLE_SPEC]
        if self.lead_coordinator is not None:
            candidates = [name for name in self.lead_coordinator.lead_capable_agents() if name != STREAMER_AGENT_NAME]
            if candidates:
                specs.append(self._commentary_spec(candidates))
                specs.append(self._suggest_spec(candidates))
        return specs

    def _roster(self, hook: str) -> Dict[str, str]:
        """当前名册 {注册名: 描述}，仅含覆写了 ``hook`` 接收入口的 Agent。"""
        roster: Dict[str, str] = {}
        list_agents = getattr(self.manager, "list_agents", None)
        descriptions = getattr(self.manager, "descriptions", {}) or {}
        get_agent = getattr(self.manager, "get_agent_by_name", None)
        if not (callable(list_agents) and callable(get_agent)):
            return roster
        base_fn = getattr(BaseAgent, hook, None)
        if base_fn is None:
            return roster
        for name in list_agents():
            agent = get_agent(name)
            if agent is None:
                continue
            if getattr(type(agent), hook, None) is base_fn:
                continue
            roster[name] = str(descriptions.get(name, "") or "")
        return roster

    def _agent_target_description(self, roster: Dict[str, str]) -> str:
        if roster:
            listed = "；".join(f"{name}={desc or '（无描述）'}" for name, desc in roster.items())
            return (
                f"目标 Agent 注册名（当前可委派：{listed}；留空 = 当前唯一启用的游戏 Agent，"
                "有多个候选时必须点名；不能指定自己）"
            )
        return "目标 Agent 注册名（当前没有能接收的 Agent：启用的游戏若不走委派，直接用它自己的操作工具）"

    def has_tools_for(self, agent_name: str) -> bool:
        """按运行态决定是否向 ``agent_name`` 的 LLM 工具表暴露 framework 工具。

        - 正在自主主控的游戏 Agent：返回 True，使其在主控期内可见 ``framework_commentary``（非主控期隐藏）。
        - 游戏主控态下的主播：返回 True，使其可见 ``framework_suggest`` 与主控态说明（即使该游戏不走委派）。
        - 其余情形沿用原委派名册判定：纯杂谈场或仅遥控型游戏时隐藏委派四件。
        """
        if self.lead_coordinator is not None:
            if self.lead_coordinator.is_agent_leading(agent_name):
                return True
            if agent_name == STREAMER_AGENT_NAME and self.lead_coordinator.is_game_lead:
                return True
        return any(name != agent_name for name in self._roster("receive_delegation"))

    @staticmethod
    def _format_delegation_guide(roster: Dict[str, str]) -> str:
        """拼装标准委派型游戏使用说明（主播主控态或存在非主控委派目标时使用）。"""
        listed = "；".join(f"{name}={desc or '（无描述）'}" for name, desc in sorted(roster.items()))
        return (
            f"委派型游戏（可以把一件事交给它在后台做）：{listed}。"
            "每个目标任何时刻至多一件【在做】，其余在【待办】。"
            "用 framework_delegate 安排新的一件事或把待办提上来（目标忙时 when_busy 选 'queue' 排后面，"
            "或选 'replace' 换活并用 current 交代在做那件是 'done' 做完了 / 'shelve' 先搁下 / 'drop' 不做了）；"
            "用 framework_task_settle 报短编号（'在做'、'待办1'……）直接结单、先搁下或撤单；"
            "用 framework_prompt 只给当前【在做】的同一件事补充要求（kind='requirement'）或在聊天里回话（kind='chat'），不拿它换活；"
            "进度以它的上报与 framework_task_status 的查询结果为准，不要自己推测。"
        )

    def guide_for(self, agent_name: str) -> str:
        """framework 工具面的使用说明：随动态主从状态自动切换，主播主控态保持原样。"""
        if self.lead_coordinator is not None and self.lead_coordinator.is_game_lead:
            lead_name = self.lead_coordinator.active_lead_agent or ""
            if agent_name == lead_name:
                return (
                    "当前由你自主主控游戏节奏：遇到值得和观众分享的现场进展、突发状况或趣事时，"
                    "调用 framework_commentary 提交 1-2 句客观要点交给主播润色解说，无需自己对观众喊话。"
                )
            if agent_name == STREAMER_AGENT_NAME:
                lead_guide = (
                    f"当前由游戏 Agent（{lead_name}）自主主控游戏，你无需给它下达委派指令，也不要强杀或替代它的执行。"
                    "观众提出点菜、建议或善意提醒时，用 framework_suggest 转达给它，由它结合当前局面自行决定是否采纳。"
                )
                non_leading = {
                    name: desc
                    for name, desc in self._roster("receive_delegation").items()
                    if name not in (agent_name, lead_name)
                }
                if not non_leading:
                    return lead_guide
                return f"{lead_guide}\n{self._format_delegation_guide(non_leading)}"

        roster = {name: desc for name, desc in self._roster("receive_delegation").items() if name != agent_name}
        if not roster:
            return ""
        return self._format_delegation_guide(roster)

    def _delegate_spec(self) -> ToolSpec:
        roster = self._roster("receive_delegation")
        schema: Dict[str, Any] = {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "description": self._agent_target_description(roster)},
                "instruction": {
                    "type": "string",
                    "description": (
                        "工作指令（自然语言：目标与完成标准，不规定步骤与次序）。"
                        "新派一件事时填；把【待办】里已有的一件提上来做时可省略并改填 item"
                    ),
                },
                "item": {
                    "type": "string",
                    "description": "要把【待办】里哪一件提上来做（填短编号，如 '待办1'、'待办2'；新派一件事时不填）",
                },
                "when_busy": {
                    "type": "string",
                    "enum": ["queue", "replace"],
                    "description": (
                        "目标手上有【在做】时怎么办：'queue'（默认）排进待办后面；"
                        "'replace' 停下手上那件换成这件（选 'replace' 时必须填 current 交代在做那件怎么结）"
                    ),
                },
                "current": {
                    "type": "string",
                    "enum": ["done", "shelve", "drop"],
                    "description": (
                        "when_busy='replace' 时必填，交代当前【在做】怎么结："
                        "'done'=已经做完了结单，'shelve'=先搁下放回待办最前，'drop'=不做了作废"
                    ),
                },
                "progress": {
                    "type": "string",
                    "description": "选填：current='shelve' 时记一句在做那件做到哪了（不填则采用执行侧回报的进度）",
                },
                "urgent": {
                    "type": "boolean",
                    "description": "急事简写（可选）：设为 true 等同于 when_busy='replace' 且默认 current='shelve'",
                },
            },
        }
        if roster:
            schema["properties"]["agent"]["enum"] = sorted(roster)
        return ToolSpec(
            name="delegate",
            description=_DELEGATE_DESCRIPTION,
            parameters_schema=schema,
            kind="sync",
            provider=PROVIDER_NAME,
        )

    def _prompt_spec(self) -> ToolSpec:
        roster = self._roster("receive_prompt")
        schema: Dict[str, Any] = {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "description": self._agent_target_description(roster)},
                "content": {"type": "string", "description": "递话内容（自然语言：补充给手上的事的要求，或聊天回话）"},
                "kind": {
                    "type": "string",
                    "enum": ["requirement", "chat"],
                    "description": (
                        "递话种类：'requirement'（默认）给当前【在做】的同一件事补充要求；"
                        "'chat' 只是在游戏聊天里回一句话、不改手上的事"
                    ),
                },
            },
            "required": ["content"],
        }
        if roster:
            schema["properties"]["agent"]["enum"] = sorted(roster)
        return ToolSpec(
            name="prompt",
            description=_PROMPT_DESCRIPTION,
            parameters_schema=schema,
            kind="sync",
            provider=PROVIDER_NAME,
        )

    def _commentary_spec(self, candidates: List[str]) -> ToolSpec:
        """构造 framework_commentary 规格：仅对支持自主领航的游戏 Agent 可见，绝不对主播暴露。"""
        visible = sorted(name for name in candidates if name != STREAMER_AGENT_NAME)
        schema: Dict[str, Any] = {
            "type": "object",
            "properties": {
                "summary": {
                    "type": "string",
                    "description": "必填：1-2 句客观现场进展与值得向观众聊的点（不替主播写完整台词）",
                },
                "independent_observation": {
                    "type": "boolean",
                    "description": "可选。整段只讲已独立核实的现场，当前任务的进展或成败完全不影响这段内容时填 true。",
                },
                "mood": {
                    "type": "string",
                    "enum": [emotion.value for emotion in Emotion],
                    "description": (
                        "可选：此刻画面或处境的情绪倾向，从标准情绪词表选取（默认 'neutral'）；"
                        "没有明确场景情绪时保持 'neutral'"
                    ),
                },
                "urgency": {
                    "type": "string",
                    "enum": ["normal", "high"],
                    "description": "可选：紧迫度，默认 'normal'；突发危险/重要转折填 'high'",
                },
                "about_player": {
                    "type": "string",
                    "description": (
                        "可选：涉及的游戏内其他玩家名（无则留空）；"
                        "填写前先核对【游戏里的熟人】或公屏抬头的账号名与常用称呼，确认指向同一位玩家"
                    ),
                },
                "correction": {
                    "type": "boolean",
                    "description": (
                        "可选：是否为即时纠偏（默认 false）；刚播出的解说出现事实偏差需要立刻纠正时设 true，"
                        "可直接穿透常规出声间隔防抖立即播报"
                    ),
                },
            },
            "required": ["summary"],
        }
        return ToolSpec(
            name="commentary",
            description=_COMMENTARY_DESCRIPTION,
            parameters_schema=schema,
            kind="sync",
            provider=PROVIDER_NAME,
            visible_to=visible,
        )

    def _suggest_spec(self, candidates: List[str]) -> ToolSpec:
        """构造 framework_suggest 规格：仅对主播可见，用于游戏主控态下转达观众建议。"""
        schema: Dict[str, Any] = {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "必填：要转达给当前主控游戏 Agent 的观众建议、点菜或提醒",
                },
                "agent": {
                    "type": "string",
                    "enum": sorted(candidates),
                    "description": "可选：目标主控游戏 Agent 注册名（留空自动解析当前主控游戏）",
                },
            },
            "required": ["content"],
        }
        return ToolSpec(
            name="suggest",
            description=_SUGGEST_DESCRIPTION,
            parameters_schema=schema,
            kind="sync",
            provider=PROVIDER_NAME,
            visible_to=[STREAMER_AGENT_NAME],
        )

    async def invoke(self, invocation: ToolInvocation) -> ToolExecutionResult:
        args = invocation.arguments or {}
        name = invocation.tool_name
        try:
            if name == "framework_delegate":
                return await self._invoke_delegate(
                    args, caller=invocation.source, invoking_agent=invocation.invoking_agent
                )
            if name == "framework_prompt":
                return self._invoke_prompt(args, caller=invocation.source, invoking_agent=invocation.invoking_agent)
            if name == "framework_task_status":
                return self._invoke_task_status(args, caller=invocation.source)
            if name == "framework_task_settle":
                return await self._invoke_task_settle(
                    args, caller=invocation.source, invoking_agent=invocation.invoking_agent
                )
            if name == "framework_commentary":
                return await self._invoke_commentary(
                    args,
                    caller=invocation.source,
                    invoking_agent=invocation.invoking_agent,
                    round_id=invocation.round_id,
                )
            if name == "framework_suggest":
                return await self._invoke_suggest(
                    args,
                    caller=invocation.source,
                    invoking_agent=invocation.invoking_agent,
                    attachment=invocation.attachment,
                )
            return ToolExecutionResult(
                tool_name=name,
                success=False,
                error_message=f"未知 AgentControl 工具 '{name}'",
            )
        except Exception as exc:  # noqa: BLE001 - 边界兜底
            logger.exception(f"AgentControl 工具 '{name}' 执行失败: {exc}")
            return ToolExecutionResult(
                tool_name=name,
                success=False,
                error_message=f"{type(exc).__name__}: {exc}",
            )

    def _guard_target_in_game_lead(
        self,
        tool_name: str,
        target_name: str,
        *,
        caller: str,
        invoking_agent: str,
        started_ms: int,
        item_ref: str = "",
    ) -> Optional[ToolExecutionResult]:
        """游戏主控态门禁：若委派或结单指向正在自主主控的游戏，返回结构化业务拒绝。"""
        if self.lead_coordinator is None or not self.lead_coordinator.is_game_lead:
            return None

        resolved = target_name.strip()
        if not resolved and item_ref.startswith("deleg_") and self.task_ledger is not None:
            rec = self.task_ledger.get(item_ref)
            if rec is not None and rec.source == "agent":
                resolved = rec.executor
        if not resolved:
            exclusion = (invoking_agent or "").strip() or caller
            candidates = [name for name in self._roster("receive_delegation") if name != exclusion]
            if len(candidates) == 1:
                resolved = candidates[0]

        if not resolved or not self.lead_coordinator.is_agent_leading(resolved):
            return None

        msg = (
            f"当前由游戏 Agent '{resolved}' 自主主控游戏节奏，暂不接受 {tool_name} 委派或强杀操作；"
            "请改用 framework_suggest 转达观众建议，不要干预或强杀它的执行。"
        )
        finished_ms = self._now_ms()
        return ToolExecutionResult(
            tool_name=tool_name,
            success=False,
            failure_kind="business",
            error_message=msg,
            structured_content={
                "error": "game_in_lead",
                "lead_agent": resolved,
                "suggested_tool": "framework_suggest",
                "message": msg,
            },
            timestamp_ms=finished_ms,
            duration_ms=max(0, finished_ms - started_ms),
        )

    async def _invoke_delegate(
        self, args: Dict[str, Any], *, caller: str, invoking_agent: str = ""
    ) -> ToolExecutionResult:
        started_ms = self._now_ms()
        target_name = str(args.get("agent", "") or "")
        item_ref = str(args.get("item", "") or "").strip()
        blocked = self._guard_target_in_game_lead(
            "framework_delegate",
            target_name,
            caller=caller,
            invoking_agent=invoking_agent,
            started_ms=started_ms,
            item_ref=item_ref,
        )
        if blocked is not None:
            return blocked

        instruction = str(args.get("instruction", "") or "").strip()
        if not instruction and not item_ref:
            return business_fail_result(
                "framework_delegate",
                started_ms,
                "delegate 需要 instruction（新事的自然语言指令）或 item（待办短编号，如 '待办1'）",
            )
        raw_instruction = str(args.get("instruction", "") or "")
        outcome = await self._delegation.delegate(
            target_name=target_name,
            instruction=raw_instruction,
            caller=caller,
            roster=self._roster("receive_delegation"),
            item_ref=item_ref,
            when_busy=str(args.get("when_busy", "") or "queue"),
            current=str(args.get("current", "") or ""),
            progress=str(args.get("progress", "") or ""),
            urgent=bool(args.get("urgent", False)),
            invoking_agent=invoking_agent,
        )
        if outcome.ok:
            receipt: Dict[str, Any] = {
                "accepted": True,
                "task_id": outcome.task_id,
                "executor": outcome.executor,
                "item": outcome.item,
            }
            if outcome.own_words:
                receipt["own_words"] = outcome.own_words
            if outcome.queued:
                receipt["queued"] = True
                receipt["queue_position"] = outcome.queue_position
                receipt["note"] = (
                    f"目标手上有事，这件已排进待办（{outcome.item}，第 {outcome.queue_position} 位），轮到时自动送达；不要重复派。"
                )
            return ToolExecutionResult(
                tool_name="framework_delegate",
                success=True,
                structured_content=receipt,
            )
        if outcome.error == "no_ledger":
            return ToolExecutionResult(
                tool_name="framework_delegate",
                success=False,
                error_message=outcome.message,
            )
        return business_fail_result("framework_delegate", started_ms, outcome.message)

    def _invoke_prompt(self, args: Dict[str, Any], *, caller: str, invoking_agent: str = "") -> ToolExecutionResult:
        started_ms = now_ms()
        content = str(args.get("content", "") or "")
        if not content:
            return business_fail_result("framework_prompt", started_ms, "prompt 需要 content（递话文本）")
        kind = str(args.get("kind", "") or "").strip()
        if kind and kind not in ("requirement", "chat"):
            return business_fail_result(
                "framework_prompt", started_ms, f"prompt 的 kind 只能是 'requirement' 或 'chat'（收到 '{kind}'）"
            )
        target_name = str(args.get("agent", "") or "")
        target, failure = self._delegation.resolve_target(
            target_name, caller, self._roster("receive_prompt"), invoking_agent=invoking_agent
        )
        if failure is not None:
            return business_fail_result("framework_prompt", started_ms, failure.message)
        assert target is not None
        outbound = mark_prompt(content, chat=True) if kind == "chat" else content
        delivered = target.receive_prompt(content=outbound, source=caller or "unknown")
        if not delivered:
            return business_fail_result(
                "framework_prompt",
                started_ms,
                f"目标 '{target.name}' 拒收递话（未实现消化通道或留言已满）",
            )
        _emit_prompted(self.event_bus, target=target.name, content=content, source=caller or "unknown")
        return ToolExecutionResult(
            tool_name="framework_prompt",
            success=True,
            structured_content={"delivered": True, "executor": target.name},
        )

    async def _invoke_task_settle(
        self, args: Dict[str, Any], *, caller: str, invoking_agent: str = ""
    ) -> ToolExecutionResult:
        started_ms = self._now_ms()
        tool_name = "framework_task_settle"
        target_name = str(args.get("agent", "") or "")
        item_ref = str(args.get("item", "") or "")
        blocked = self._guard_target_in_game_lead(
            tool_name,
            target_name,
            caller=caller,
            invoking_agent=invoking_agent,
            started_ms=started_ms,
            item_ref=item_ref.strip(),
        )
        if blocked is not None:
            return blocked

        settled = await self._delegation.settle(
            target_name=target_name,
            item_ref=item_ref,
            outcome=str(args.get("outcome", "") or ""),
            caller=caller,
            progress=str(args.get("progress", "") or ""),
            roster=self._roster("receive_delegation"),
            invoking_agent=invoking_agent,
        )
        if settled.ok:
            return ToolExecutionResult(
                tool_name=tool_name,
                success=True,
                structured_content={
                    "settled": True,
                    "outcome": settled.outcome,
                    "status": settled.status,
                    "item": settled.item,
                    "task_id": settled.task_id,
                    "executor": settled.executor,
                },
            )
        if settled.error == "no_ledger":
            return ToolExecutionResult(tool_name=tool_name, success=False, error_message=settled.message)
        return business_fail_result(tool_name, started_ms, settled.message)

    async def _invoke_commentary(
        self,
        args: Dict[str, Any],
        *,
        caller: str,
        invoking_agent: str = "",
        round_id: str = "",
    ) -> ToolExecutionResult:
        """执行 framework_commentary：校验调用方正处于主控态后转发解说素材给主播。"""
        tool_name = "framework_commentary"
        started_ms = self._now_ms()
        if self.lead_coordinator is None:
            return ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                error_message="动态主从协调器未装配，解说通道不可用",
            )
        # 收尾闸：准备下播激活期间游戏侧解说一律拒回——主播侧收尾强制决策轮已在出
        # 告别词，游戏侧再交解说会背靠背双告别（场 90 实证）；收尾交代改入笔记
        wrapup_active_fn = self.wrapup_active_provider
        if callable(wrapup_active_fn):
            try:
                in_wrapup = bool(wrapup_active_fn())
            except Exception as exc:  # noqa: BLE001 - 状态查询失败按不在收尾放行，不卡解说主链
                logger.warning(f"收尾状态查询失败（按不在收尾放行）: {exc}")
                in_wrapup = False
            if in_wrapup:
                return business_fail_result(
                    tool_name,
                    started_ms,
                    "直播已进入收尾，解说不再转述给观众；收尾安排请用 minecraft_notebook 记录",
                )
        summary = str(args.get("summary", "") or "").strip()
        if not summary:
            return business_fail_result(tool_name, started_ms, "commentary 需要非空的 summary（1-2 句现场要点）")
        urgency = str(args.get("urgency", "normal") or "normal").strip()
        if urgency not in _VALID_COMMENTARY_URGENCY:
            return business_fail_result(
                tool_name, started_ms, f"commentary 的 urgency 只能是 'normal' 或 'high'（收到 '{urgency}'）"
            )
        mood = str(args.get("mood", "neutral") or "neutral").strip() or "neutral"
        about_player = str(args.get("about_player", "") or "").strip()
        raw_correction = args.get("correction", False)
        if isinstance(raw_correction, bool):
            correction = raw_correction
        elif isinstance(raw_correction, str):
            correction = raw_correction.strip().lower() in ("true", "1", "yes")
        else:
            correction = bool(raw_correction)
        caller_agent = (invoking_agent or "").strip() or (caller or "").strip().removesuffix("-react")

        # 透传调用轮次标识 round_id，使主从协调器可在同轮内过滤重复普通解说
        req = CommentaryRequest(
            game=caller_agent,
            summary=summary,
            mood=mood,
            urgency=urgency,  # type: ignore[arg-type]
            about_player=about_player,
            correction=correction,
            timestamp_ms=started_ms,
            round_id=str(round_id or "").strip(),
        )
        ack = await self.lead_coordinator.submit_commentary(caller_agent, req)
        finished_ms = self._now_ms()
        if ack.accepted:
            return ToolExecutionResult(
                tool_name=tool_name,
                success=True,
                structured_content=ack.model_dump(),
                timestamp_ms=finished_ms,
                duration_ms=max(0, finished_ms - started_ms),
            )
        reason_text = (
            f"当前调用方 '{caller_agent}' 未处于游戏主控态，不能使用 framework_commentary"
            if ack.reason == "not_in_lead"
            else f"解说素材未受理（{ack.reason or 'unknown'}）"
        )
        return ToolExecutionResult(
            tool_name=tool_name,
            success=False,
            failure_kind="business",
            error_message=reason_text,
            structured_content=ack.model_dump(),
            timestamp_ms=finished_ms,
            duration_ms=max(0, finished_ms - started_ms),
        )

    @staticmethod
    def _extract_source_dialogue(attachment: Any, args: Dict[str, Any]) -> Optional[List[str]]:
        """提取并规范化观众原话列表：优先读宿主 attachment，未携带时兼容读 args['source_dialogue']。

        支持字符串、字符串序列或含 content 字段的对话消息映射序列，清洗空白并过滤无效项；
        无有效原话时返回 None。
        """
        raw: Any = None
        if isinstance(attachment, Mapping):
            raw = attachment.get("source_dialogue")
        elif attachment is not None:
            raw = getattr(attachment, "source_dialogue", None)
        if raw is None:
            raw = args.get("source_dialogue")
        if raw is None:
            return None
        if isinstance(raw, str):
            cleaned = raw.strip()
            return [cleaned] if cleaned else None
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
            lines: List[str] = []
            for item in raw:
                if isinstance(item, str):
                    text = item.strip()
                elif isinstance(item, Mapping):
                    text = str(item.get("content") or "").strip()
                else:
                    continue
                if text:
                    lines.append(text)
            return lines or None
        return None

    async def _invoke_suggest(
        self,
        args: Dict[str, Any],
        *,
        caller: str,
        invoking_agent: str = "",
        attachment: Any = None,
    ) -> ToolExecutionResult:
        """执行 framework_suggest：向当前主控游戏 Agent 转达非强杀观众建议并透传观众原话。"""
        tool_name = "framework_suggest"
        started_ms = self._now_ms()
        if self.lead_coordinator is None:
            return ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                error_message="动态主从协调器未装配，观众建议通道不可用",
            )
        content = str(args.get("content", "") or "").strip()
        if not content:
            return business_fail_result(tool_name, started_ms, "suggest 需要非空的 content（观众建议或提醒）")
        target = str(args.get("agent", "") or "").strip() or None
        source = (invoking_agent or "").strip() or (caller or "").strip() or STREAMER_AGENT_NAME
        source_dialogue = self._extract_source_dialogue(attachment, args)
        result = await self.lead_coordinator.send_suggestion(
            content,
            target=target,
            source=source,
            source_dialogue=source_dialogue,
        )
        finished_ms = self._now_ms()
        if result.get("accepted"):
            return ToolExecutionResult(
                tool_name=tool_name,
                success=True,
                structured_content=result,
                timestamp_ms=finished_ms,
                duration_ms=max(0, finished_ms - started_ms),
            )
        reason = str(result.get("reason") or "refused")
        if reason == "not_in_game_lead":
            msg = "当前为主播主控态，没有正在自主主控的游戏 Agent，请使用常规委派或递话工具"
        elif reason == "target_not_leading":
            msg = f"目标 '{result.get('target', '')}' 当前并非主控游戏（当前主控为 '{result.get('lead_agent', '')}'）"
        else:
            msg = f"主控游戏未能受理建议（{reason}）"
        return ToolExecutionResult(
            tool_name=tool_name,
            success=False,
            failure_kind="business",
            error_message=msg,
            structured_content=result,
            timestamp_ms=finished_ms,
            duration_ms=max(0, finished_ms - started_ms),
        )

    def _invoke_task_status(self, args: Dict[str, Any], *, caller: str) -> ToolExecutionResult:
        started_ms = now_ms()
        if self.task_ledger is None:
            return ToolExecutionResult(
                tool_name="framework_task_status",
                success=False,
                error_message="任务基建未装配（task_ledger 未注入），查状态不可用",
            )
        task_id = str(args.get("task_id", "") or "").strip()
        item_ref = str(args.get("item", "") or "").strip()
        if not task_id and not item_ref:
            return business_fail_result(
                "framework_task_status",
                started_ms,
                "task_status 需要 item（短编号如 '在做'、'待办1'）或 task_id",
            )
        record: Optional[TaskRecord] = None
        label = ""
        if task_id:
            record = self.task_ledger.get(task_id)
        else:
            target, failure = self._delegation.resolve_target(
                str(args.get("agent", "") or ""), caller, self._roster("receive_delegation")
            )
            if failure is not None:
                return business_fail_result("framework_task_status", started_ms, failure.message)
            assert target is not None
            found = find_item(read_board(self.task_ledger, target.name), item_ref)
            if found is not None:
                record = found.record
                label = found.label
        if record is None:
            key = task_id or item_ref
            return business_fail_result(
                "framework_task_status",
                started_ms,
                f"任务不存在: '{key}'（未知编号或已终态移除）",
            )
        payload: Dict[str, Any] = {
            "task_id": record.task_id,
            "status": record.status,
            "initiator": record.initiator,
            "executor": record.executor,
            "snapshot": record.snapshot,
            "updated_at_ms": record.updated_at_ms,
        }
        if label:
            payload["item"] = label
        return ToolExecutionResult(
            tool_name="framework_task_status",
            success=True,
            structured_content=payload,
        )


def build_agent_control_provider(
    manager: AgentManager,
    task_ledger: Optional[TaskLedger] = None,
    event_bus: Optional[Any] = None,
    clock: Optional[Callable[[], int]] = None,
    *,
    delegation_core: Optional[DelegationCore] = None,
    lead_coordinator: Optional[LeadCoordinator] = None,
    wrapup_active_provider: Optional[Callable[[], bool]] = None,
) -> AgentControlProvider:
    """工厂：构造 AgentControlProvider；传入 ``delegation_core`` 与 ``lead_coordinator`` 时与控制面共享单例。"""
    return AgentControlProvider(
        manager=manager,
        task_ledger=task_ledger,
        event_bus=event_bus,
        clock=clock,
        delegation_core=delegation_core,
        lead_coordinator=lead_coordinator,
        wrapup_active_provider=wrapup_active_provider,
    )


__all__ = [
    "PROVIDER_NAME",
    "DelegationCore",
    "AgentControl",
    "SuggestAttachment",
    "AgentControlProvider",
    "build_agent_control_provider",
]
