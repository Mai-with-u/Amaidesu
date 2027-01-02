"""委派记录：MinecraftAgent 名下委派任务的批内追踪与记录写入的单一管辖。

委派从受理到终态是一条完整生命周期：受理入批 → 批次开跑重写 running →
交付写终态 / 挂起写待定夺 / 收手移出由受理核心写入 / 撤单移除 / 下播强制结算。
记录写入走注入的 ``task_tracker``（框架侧委派记录）；``task_tracker`` 缺省 None =
不写框架记录（无任务基建的装配降级），此时追踪清单也保持为空。

两份清单是批的生命周期状态，时序契约在此锁定：
- 本批已吸收、还没标 running 的任务号（``absorb`` 进来）；
- 已标 running、批结束时等着写终态的任务号（``mark_running`` 归拢）。
任何时刻每个执行者至多一件【在做】，不再有急件暂放清单（搁下统一由委派受理核心先让本 Agent
收手，再放回待办最前，轮到时按新任务重送达）。

``finished_ids`` 只读视图供目标记录联动写进展备注：批内目标收尾一步时，
本批吸收的委派在快照里记一条游戏侧进展（状态不动，见
``GoalRecords._note_batch_progress``）。消息队列与停手通知的注入留在
Agent——那是消息路由的事，记录只管记录。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple

from src.modules.agents.delegation_board import SHELVED_AT_KEY, SHELVED_PROGRESS_KEY
from src.modules.logging import get_logger
from src.modules.tools.tasks import (
    DELIVERED_TASK_STATES,
    REPLY_NOTE_AT_KEY,
    REPLY_NOTE_KEY,
    TASK_CANCELLED,
    TASK_SUCCEEDED,
)

_SELF_SETTLE_STATUSES = frozenset({TASK_SUCCEEDED, TASK_CANCELLED})

__all__ = [
    "DelegationRecords",
    "LIVE_END_NOT_STARTED_TEXT",
    "LIVE_END_SHELVED_PROGRESS_MARK",
]

logger = get_logger("MinecraftDelegationRecords")

# 下播自动收尾摘要里待办两种形态的措辞；主播包开播【上次收尾】按同一措辞读回搁下进展（跨包共享的纯常量）
LIVE_END_SHELVED_PROGRESS_MARK = "待办，搁下了，做到："
LIVE_END_NOT_STARTED_TEXT = "待办，还没开工"


def _live_end_summary(record: Any) -> str:
    """下播收尾摘要：写明每张单当时是在做、待办还没开工，还是待办里搁下的，供下一场开播【上次收尾】读取。"""
    status = str(getattr(record, "status", "") or "")
    snapshot: Dict[str, Any] = getattr(record, "snapshot", None) or {}
    if status == "queued":
        if int(snapshot.get(SHELVED_AT_KEY) or 0) > 0:
            progress = str(snapshot.get(SHELVED_PROGRESS_KEY) or "").strip() or "未记进展"
            return f"下播自动收尾（{LIVE_END_SHELVED_PROGRESS_MARK}{progress}）"
        return f"下播自动收尾（{LIVE_END_NOT_STARTED_TEXT}）"
    return "下播自动收尾（当时在做）"


class DelegationRecords:
    """委派任务的批内追踪与记录写入。非线程安全；仅在 Agent 事件循环内使用。"""

    def __init__(self, *, task_tracker: Optional[Any] = None, agent_name: str = "") -> None:
        self._task_tracker = task_tracker
        self._agent_name = agent_name
        self._batch_ids: List[str] = []
        self._finished_ids: List[str] = []
        # 已落终态委派的结果留存（task_id → 终态）：落终态即移出追踪清单，留一份终态
        # 供"发起方结单撞不在追踪范围"时幂等补记查询（delegation_settled_status）
        self._settled_statuses: Dict[str, str] = {}

    def _framework_task_records(self) -> Optional[Any]:
        return getattr(self._task_tracker, "task_records", None)

    def task_records(self) -> Optional[Any]:
        """公开返回框架任务记录表（未装配任务基建时为 None）。"""
        return self._framework_task_records()

    # ----- 受理与批内生命周期 -----

    def absorb(self, task_id: str) -> None:
        """委派指令进入本批：登记待标记 running（无任务基建时也先记号，``mark_running`` 清空）。"""
        if task_id not in self._batch_ids and task_id not in self._finished_ids:
            self._batch_ids.append(task_id)

    @property
    def finished_ids(self) -> Tuple[str, ...]:
        """已写入 running、待本批写终态的任务号（只读快照，目标记录联动结算用）。"""
        return tuple(self._finished_ids)

    def tracked_ids(self) -> Tuple[str, ...]:
        """名下仍在追踪的委派任务号（待开跑 + 已写入 running；只读快照，收手/急停/撤单用）。"""
        return tuple(self._batch_ids) + tuple(self._finished_ids)

    def release(self, task_id: str) -> bool:
        """收手移出：把 ``task_id`` 从本 Agent 的待开跑与在办追踪清单里摘除，**不写委派记录**。

        供委派受理核心换活、先搁下或发起方结单时调用：记录后续写成认定完成、放回待办或回滚恢复，
        统一由受理核心写；从追踪清单摘除后，本批后续收尾不会把已收手的旧单误写成终态。
        返回该任务原本是否在本批追踪范围内。
        """
        found = False
        if task_id in self._batch_ids:
            self._batch_ids.remove(task_id)
            found = True
        if task_id in self._finished_ids:
            self._finished_ids.remove(task_id)
            found = True
        if found:
            logger.info(f"{self._agent_name} 委派 {task_id} 已收手移出追踪清单")
        return found

    def mark_running(self) -> None:
        """批次开跑：本批吸收的委派写 running 并入终态追踪清单；上批留下的待定夺任务恢复 running。"""
        records = self._framework_task_records()
        if records is None:
            self._batch_ids.clear()
            return
        for task_id in self._finished_ids:
            records.update(task_id, "running", summary="执行 Agent 已恢复原任务")
        for task_id in self._batch_ids:
            records.update(task_id, "running", summary="执行 Agent 已开始处理")
            if task_id not in self._finished_ids:
                self._finished_ids.append(task_id)
        self._batch_ids.clear()

    def note_reply(self, text: str, at_ms: int) -> None:
        """这一步说的话记成名下在跑的委派的旁注（只留最近一句，带时刻）：主播每回合决策前读，标明不一定对。

        走记录旁注，不算进展：每步推理都刷新进展的话，原地打转时停滞告警永远不响。
        """
        records = self._framework_task_records()
        content = text.strip()
        if records is None or not content:
            return
        for task_id in self._finished_ids:
            records.annotate(task_id, {REPLY_NOTE_KEY: content, REPLY_NOTE_AT_KEY: at_ms})

    def clear_reply_notes(self) -> None:
        """换存档时清空名下委派的推理旁注：旧存档里说的判断在新存档里不再成立。"""
        records = self._framework_task_records()
        if records is None:
            return
        for task_id in self._finished_ids:
            records.annotate(task_id, {REPLY_NOTE_KEY: "", REPLY_NOTE_AT_KEY: 0})

    # ----- 终态与中间态 -----

    def finish(self, status: str, *, summary: str) -> None:
        """批终态：追踪清单整体写终态并清空；终态留存供幂等补记查询。"""
        records = self._framework_task_records()
        if records is None:
            return
        for task_id in self._finished_ids:
            records.update(task_id, status, summary=summary)
            self._settled_statuses[task_id] = status
        self._finished_ids.clear()

    def settled_status(self, task_id: str) -> Optional[str]:
        """查已落终态委派的结果（succeeded/failed/cancelled）；未落过终态或仍在追踪返回 None。"""
        status = self._settled_statuses.get(task_id)
        return str(status) if status else None

    def pending_delegations(self, *, include_shelved: bool = False) -> List[Dict[str, Any]]:
        """列出名下未在手执行的遗留委派（不含当前批次追踪的在手委派）。

        ``include_shelved=True`` 用于游戏自主主控态：包含切入主控前搁下的委派与跨场恢复的中断委派；
        ``include_shelved=False`` 用于非主控态：仅包含带中断标记的跨场遗留委派，不触碰主播正常排队中的待办。
        """
        records = self._framework_task_records()
        if records is None:
            return []
        active_ids_fn = getattr(records, "active_task_ids", None)
        if not callable(active_ids_fn):
            return []
        tracked = set(self._batch_ids) | set(self._finished_ids)
        pending: List[Dict[str, Any]] = []
        for task_id in active_ids_fn():
            if task_id in tracked:
                continue
            record = records.get(task_id)
            if record is None or record.source != "agent" or record.executor != self._agent_name:
                continue
            if record.status in DELIVERED_TASK_STATES:
                continue
            snapshot = record.snapshot if isinstance(record.snapshot, dict) else {}
            is_interrupted = record.status == "interrupted" or bool(snapshot.get("interrupted"))
            if not include_shelved and not is_interrupted:
                continue
            raw_progress = snapshot.get("game_progress_notes")
            progress = list(raw_progress) if isinstance(raw_progress, list) else []
            pending.append(
                {
                    "task_id": task_id,
                    "instruction": str(snapshot.get("instruction") or ""),
                    "status": record.status,
                    "progress": progress,
                    "shelved_progress": str(snapshot.get("shelved_progress") or ""),
                }
            )
        return pending

    def inspect_settle_target(self, task_id: str) -> Dict[str, Any]:
        """核对指定编号是否可按遗留委派自行结单，返回结构化判定结果供调用方细化报错。"""
        settled = self.settled_status(task_id)
        if settled is not None:
            return {"eligible": False, "reason": "already_terminal", "status": settled}
        if task_id in self._batch_ids or task_id in self._finished_ids:
            return {"eligible": False, "reason": "in_hand"}
        records = self._framework_task_records()
        record = records.get(task_id) if records is not None else None
        if record is None:
            return {"eligible": True, "in_records": False, "interrupted": False}
        if record.source == "provider":
            return {"eligible": False, "reason": "provider_goal"}
        if record.source != "agent" or record.executor != self._agent_name:
            return {"eligible": False, "reason": "wrong_executor"}
        if record.status in DELIVERED_TASK_STATES:
            return {"eligible": False, "reason": "in_hand"}
        snapshot = record.snapshot if isinstance(record.snapshot, dict) else {}
        is_interrupted = record.status == "interrupted" or bool(snapshot.get("interrupted"))
        return {"eligible": True, "in_records": True, "record": record, "interrupted": is_interrupted}

    def settle_pending(self, task_id: str, status: str, *, summary: str) -> bool:
        """按编号把一条不在手执行的遗留委派写成终态（succeeded 或 cancelled），并留存终态结果。

        已在当前批次追踪清单内或已落终态时拒绝写入并返回 False；无任务基建时仅登记终态缓存，
        持久化清单由调用方经 ``GameWork.clear_delegation`` 同步移除。
        """
        if status not in _SELF_SETTLE_STATUSES:
            raise ValueError(f"遗留委派结单状态只能是 succeeded 或 cancelled（收到 {status!r}）")
        if task_id in self._batch_ids or task_id in self._finished_ids:
            return False
        if task_id in self._settled_statuses:
            return False
        records = self._framework_task_records()
        if records is not None:
            record = records.get(task_id)
            if record is not None:
                if (
                    record.source != "agent"
                    or record.executor != self._agent_name
                    or record.status in DELIVERED_TASK_STATES
                ):
                    return False
                records.update(task_id, status, summary=summary)
        self._settled_statuses[task_id] = status
        return True

    def hold(self, reason: str) -> None:
        """委派停在待定夺：记录 ``waiting_for_decision``，追踪清单保留（批次重启时重写 running）。"""
        records = self._framework_task_records()
        if records is None:
            return
        for task_id in self._finished_ids:
            record = records.get(task_id)
            current_snapshot = dict(record.snapshot) if record is not None and isinstance(record.snapshot, dict) else {}
            records.update(
                task_id,
                "waiting_for_decision",
                summary=reason,
                snapshot={**current_snapshot, "waiting_for_instruction": True, "reason": reason},
            )

    def reject(self, task_id: str, *, summary: str) -> None:
        """未受理即拒收（收工态 / 队列中被撤）：记录直接写 cancelled，不进追踪清单。"""
        records = self._framework_task_records()
        if records is not None:
            records.update(task_id, "cancelled", summary=summary)

    def cancel(self, task_id: str, *, summary: str) -> bool:
        """撤单：在追踪清单内则移除并写记录 cancelled；不在清单（未被本 Agent 吸收）返回 False。"""
        if task_id not in self._batch_ids and task_id not in self._finished_ids:
            return False
        if task_id in self._batch_ids:
            self._batch_ids.remove(task_id)
        if task_id in self._finished_ids:
            self._finished_ids.remove(task_id)
        self._settled_statuses[task_id] = "cancelled"
        records = self._framework_task_records()
        if records is not None:
            records.update(task_id, "cancelled", summary=summary)
        return True

    def interrupted(self) -> list[dict[str, Any]]:
        """本场收工前保留在做与待办，已明确撤销或交付的委派不在活动表里。"""
        records = self._framework_task_records()
        if records is None:
            return []
        return [
            {
                "task_id": task_id,
                "instruction": record.snapshot.get("instruction", ""),
                "status": record.status,
                "progress": record.snapshot.get("game_progress_notes", []),
                "shelved_progress": record.snapshot.get("shelved_progress", ""),
            }
            for task_id in records.active_task_ids()
            if (record := records.get(task_id)) and record.source == "agent" and record.executor == self._agent_name
        ]

    def checkpoint_for(self, callback: Callable | None) -> None:
        records = self._framework_task_records()
        if records is not None and hasattr(records, "checkpoint_for"):
            records.checkpoint_for(self._agent_name, callback)

    def restore(self, entries: list[dict]) -> None:
        """恢复的委派只回到待办，保留原编号和排队次序，等待明确重新接手。"""
        records = self._framework_task_records()
        if records is None:
            return
        for entry in entries:
            if not entry.get("task_id") or records.get(entry["task_id"]):
                continue
            snapshot = {**entry["snapshot"], "interrupted": True, "held": True}
            records.register(
                task_id=entry["task_id"],
                provider=entry["provider"],
                tool=entry["tool"],
                executor=self._agent_name,
                initiator=entry["initiator"],
                source="agent",
                status="queued",
                snapshot=snapshot,
                summary="上次执行中断，等待重新接手",
            )

    def suspend(self) -> int:
        """下播或切换角色时结束本次执行，保留中断工作，摘要区分当时是在做、没开工还是搁下。"""
        records = self._framework_task_records()
        if records is None:
            return 0
        settled = 0
        for task_id in records.active_task_ids():
            record = records.get(task_id)
            if record is None or record.source != "agent" or record.executor != self._agent_name:
                continue
            if records.update(task_id, "interrupted", summary=_live_end_summary(record)) is not None:
                settled += 1
            else:
                logger.debug(f"下播结算跳过任务 {task_id}（幂等或已终态移除）")
        self._batch_ids.clear()
        self._finished_ids.clear()
        return settled
