"""框架级 Agent 控制接口（AgentControl）：pause / resume / 停机 / 递话 / 运营直派 / 急停等直接调用接口。

不进 ToolRegistry、不暴露给 LLM 工具清单，由 Dashboard 控制端点（REST）直调；
委派与递话经 delegation_core 的 DelegationCore 单例受理，与工具清单共享同一委派记录。
"""

from __future__ import annotations

from typing import Any, Callable, List, Optional

from src.modules.agents.delegation_core import DelegationCore, _emit_prompted
from src.modules.agents.lead import LeadCoordinator
from src.modules.agents.manager import AgentManager
from src.modules.logging import get_logger
from src.modules.tools.tasks import TaskRecords

logger = get_logger("AgentControl")


class AgentControl:
    """框架级控制——直接调用接口（不进 ToolRegistry，供 Dashboard REST 控制接口使用）。"""

    def __init__(
        self,
        manager: AgentManager,
        task_records: Optional[TaskRecords] = None,
        event_bus: Optional[Any] = None,
        clock: Optional[Callable[[], int]] = None,
        *,
        delegation_core: Optional[DelegationCore] = None,
        lead_coordinator: Optional[LeadCoordinator] = None,
    ) -> None:
        self._manager = manager
        self._task_records = (
            task_records
            if task_records is not None
            else (delegation_core._task_records if delegation_core is not None else None)
        )
        self._event_bus = event_bus
        self._delegation = delegation_core or DelegationCore(manager, self._task_records, event_bus, clock)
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
        """向指定 Agent 递话（控制接口直调，供运营 REST）。"""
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
        """硬取消指定 Agent 的任务（控制接口直调，供运营 REST）。

        委派记录在位且该任务是委派单时走统一 ``DelegationCore.settle(outcome='drop')``：
        待办件直接移除不碰执行者，在做件收手后自动送达下一件待办；
        无委派记录或非委派任务走执行 Agent 的 ``cancel_task_now``。
        """
        agent = self._manager.get_agent_by_name(name)
        if agent is None:
            logger.warning(f"cancel_task: 未找到 Agent '{name}'")
            return {"ok": False, "error": "agent_not_found", "message": f"Agent 不存在: {name}"}
        if self._task_records is not None:
            rec = self._task_records.get(task_id)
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

    async def resume_actions(self, name: str) -> bool:
        """只有运营者明确继续才解除急停，普通事件不能恢复旧动作。"""
        agent = self._manager.get_agent_by_name(name)
        return bool(agent and await agent.resume_actions())

    async def stop_actions(self, name: str, reason: str = "", *, cancel_delegations: bool = False) -> dict:
        """急停指定 Agent（控制接口直调，供运营 REST）。"""
        agent = self._manager.get_agent_by_name(name)
        if agent is None:
            logger.warning(f"stop_actions: 未找到 Agent '{name}'")
            return {"ok": False, "error": "agent_not_found", "message": f"Agent 不存在: {name}"}
        stopped = await agent.stop_actions(reason, cancel_delegations=cancel_delegations)
        if not stopped:
            logger.info(f"stop_actions: Agent '{name}' 不支持急停")
            return {"ok": False, "error": "not_supported", "message": f"Agent '{name}' 不支持急停"}
        # 操作受理和动作已停分别回报。只提供布尔结果的执行者直接返回停止确认。
        return {"ok": True, **(stopped if isinstance(stopped, dict) else {"stopped": stopped})}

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
        """运营直派任务（控制接口直调，供 REST）：与主播委派共用同一个 ``DelegationCore``。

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
            if initiator == "operator" and not outcome.queued:
                await self.resume_actions(name)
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
