"""MinecraftAgent 的命令驱动 ReAct 方法（混入类，由 MinecraftAgent 继承）。

方法由 MinecraftAgent 继承组装；跨簇共享的常量与模块函数
分别落在 config.py 与各簇模块，经模块导入引用。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections import Counter
from copy import deepcopy
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.agents.minecraft.commentary_guard import GuardRejection, is_exempt
from src.agents.minecraft.context import (
    FACTS_KEY,
    INSTRUCTION_KEY,
    STATE_KEY,
    close_interrupted_calls,
    json_text,
    strip_unsendable,
    trim_task_instructions,
)
from src.agents.minecraft.lead_mode import (
    SILENCE_NUDGE_PREFIX,
)
from src.agents.minecraft.maicraft import (
    OBSERVE,
    GOAL,
    MaicraftReply,
    goal_run_of,
)
from src.agents.minecraft.notice_router import (
    GAME_NOT_CONNECTED,
    LIVE_NOT_ACTIVE,
    PROMPT_SOURCE_LABELS,
    interaction_notice,
)
from src.agents.minecraft.social_rules import SOCIAL_RULES_MSG_KEY, WORLD_SOCIAL_RULES_KEY
from src.agents.minecraft.state import WakeEvenIdle
from src.agents.minecraft.stop_receipt import GoalStopOutcome, cancel_receipt, stop_goal_label, stop_receipt
from src.agents.minecraft.wake_queue import opens_task
from src.modules.agents.delegation_text import is_chat_prompt
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.agents import AgentRepliedPayload
from src.modules.llm.errors import UnsendableRequestError
from src.modules.llm.payload import response_to_assistant_message
from src.modules.utils.time_utils import now_ms

from .config import MINECRAFT_PROFILE


# 模型调用失败、身体停下时主播看一眼读到的说法（她本人的口吻）：暂时性失败再派一次活就会重试；
# 游戏侧模型因余额、鉴权或持续连不上而彻底用不了时，明说派活没用、等运营处理，免得主播反复重派撤单；
# 请求发不出去且换回执、重开对话都补救不了时，再派活也是同一个结果
_FAULT_RETRY = "身体出故障了，暂时动不了；再派一次活它会重新试"
_FAULT_FATAL_MODEL = "游戏那边现在动不了，派活没用，等运营处理"
_FAULT_STUCK = "身体出故障了，动不了；重新派活也没用，得等后台修好"
_FATAL_FAULT_REASON_WORDS: Dict[str, str] = {
    "balance": "余额不足",
    "auth": "鉴权失败",
    "unreachable": "连不上",
}
# 模型没交付就停下时代发给主播的那句：只说停了、没交付，做没做完不替它下结论
UNDELIVERED_REPORT_MESSAGE = "游戏那边停了，没交付结果，做没做完不确定"
# 在做委派却没调交付就停下时先给模型的一次提醒：做完了交付、没做成报卡住，第二次还不交付才记停了没交付
DELIVERY_REMINDER = "[还没交付] 做完了就用 minecraft_report 交付（delivery），没做成就报卡住（escalation）。"
# 收到非聊天类补充要求、且手上已有在做委派时的机械兜底提醒：防补充要求把已做完的原单悄悄换成另一件新活
SUPPLEMENT_DELIVERY_REMINDER = (
    "\n[交付提醒] 若原委派要的结果其实已经达成，先用 minecraft_report(kind=delivery) 交付结单，"
    "不要把新的一件事混在已做完的旧单里继续；仍属同一件事的要求再接着推进。"
)
# 游戏公屏回话的模式判据：未显式加 [聊天回话] 抬头、但正文是标准游戏公屏回话句式时同样按聊天回话认，不附交付提醒
_CHAT_REPLY_MARKERS = ("在游戏聊天里回", "在游戏公屏回", "在游戏公屏回")

# 卡住时问主播的问题还没人答、被计时或决策叫醒接着做的这一批，停下前的提醒：还在等那个回答就直接停，不必重报
DELIVERY_REMINDER_WHILE_WAITING = (
    "[还没交付] 做完了就用 minecraft_report 交付（delivery）；遇到新的卡点就报卡住（escalation），换成新的问题；"
    "还卡在原来那个问题上、等主播回答，就直接停下。"
)

# 对话发不出去、按任务事实重开时给模型的说明
_RESTART_NOTICE = (
    "[系统] 上一段对话里有内容发不出去，已经整段丢掉。上面是原指令、待办与目标记录，下面是宿主刚读的现场；"
    "按这些接着做，之前看过的东西要用就重新查。"
)

# 委派自动收账的成功目标状态：批内目标回执全是 done 才算整单做成；
# 其余非 cancelled 的终态（failed / partial / gone）都算没做成
_AUTO_FINISH_DONE_STATUS = "done"


class ReActMixin:
    """MinecraftAgent 的命令驱动 ReAct 方法。"""

    # ==================================================================
    # 命令驱动 ReAct（命令 → 消息队列 → 持续推进任务 → 回空闲）
    # ==================================================================

    def receive_prompt(self, *, content: str, source: str = "") -> bool:
        """接收递话（纯文本留言，不派任务、不进账本）：入队 + 唤醒；收工态拒收。

        主播或运营发来非聊天类的补充要求、且手上已有在做委派时，自动附上一次交付提醒：
        原委派要是已经做完，先交付结单再接着做，防止把换活塞进同一张旧单里。
        """
        if not self._live_active:
            self._logger.warning(f"收工态拒收递话（source={source or '未知'}）：{content[:60]}")
            return False
        chat_only = is_chat_prompt(content) or any(marker in content for marker in _CHAT_REPLY_MARKERS)
        body = content
        if not chat_only and source != "委派看门狗" and self._delegations.tracked_ids():
            body = f"{content}{SUPPLEMENT_DELIVERY_REMINDER}"
        label = PROMPT_SOURCE_LABELS.get(source, "")
        if source != "委派看门狗":
            self._chat_gate.record_streamer_suggestion(content, source=source)
            # 运营或主播递话提醒属于有效外部引导，重置无引导原地内耗计时
            self._solo_pacing.note_external_interaction()
        self._wake_queue.push_instruction("", f"{label}\n{body}" if label else body)
        self._wake_event.set()
        self._logger.info(f"MinecraftAgent 收到递话（source={source or '未知'}）：{content[:60]}")
        return True

    def receive_delegation(self, *, instruction: str, task_id: str) -> Optional[str]:
        """接收委派（framework_delegate）：指令入队（带任务号）+ 唤醒。

        拒收一律回一句人话理由（不返回 None）：调用方把 None 当"受理成功"，
        拒收却不给理由就会留下一条账面已受理、执行侧从没收到的僵尸任务。
        收工态拒收并如实记账；游戏没连上时拒收并说明原因。
        """
        if not self._live_active:
            self._logger.warning(f"收工态拒收委派（task_id={task_id}）：{instruction[:60]}")
            self._delegations.reject(task_id, summary="收工态拒收（下播即收工）")
            return LIVE_NOT_ACTIVE
        if not self._has_maicraft_tools():
            # 开播了但 maicraft 一个工具都没有（客户端没开、MCP 没连上）：接下来没有任何办法操作角色，
            # 接了只会拿截屏翻显示器找游戏窗口白耗几分钟。直接拒收，原因原样回给派活的一方，等连上再派。
            self._logger.warning(f"游戏没连上，拒收委派（task_id={task_id}）：{instruction[:60]}")
            return GAME_NOT_CONNECTED
        self._wake_queue.push_instruction(task_id, instruction)
        self._wake_event.set()
        self._logger.info(f"MinecraftAgent 收到委派（task_id={task_id}）：{instruction[:60]}")
        return None

    def cancel_task(self, task_id: str, source: str = "", reason: str = "") -> bool:
        """硬取消：清委派追踪清单 + 账面 cancelled + 注入停手通知（不打断当前工具调用）。

        还排在消息队列里、没被任何批次吸收的委派单同样可撤：直接出队并记账，
        不注入停手通知（模型根本没见过这条指令，无需停手）。
        ``reason`` 非空时原文附进停手通知，供下一轮读到取消原因。
        """
        if self._wake_queue.drop_task(task_id):
            self._delegations.reject(task_id, summary=f"被取消（source={source or '未知'}）")
            self._logger.info(f"MinecraftAgent 队列中的委派已撤（task_id={task_id}, source={source or '未知'}）")
            return True
        if not self._delegations.cancel(task_id, summary=f"被取消（source={source or '未知'}）"):
            return False
        self._drawing_builder.cancel()
        notice = (
            f"[系统] 任务 {task_id} 已被取消，请停止相关工作；若还有在跑的游戏目标，"
            "用 maicraft_goal(operation=cancel) 取消。"
        )
        if reason:
            notice = f"{notice}理由：{reason}"
        self._inject_wakeup_message(notice)
        self._logger.info(f"MinecraftAgent 任务已取消（task_id={task_id}, source={source or '未知'}）")
        return True

    async def _cancel_tracked_goals(self, *, settle_ledger: bool = False) -> GoalStopOutcome:
        """并发向游戏直连取消全部在跑目标：单目标超时或异常不阻塞其余目标停手。

        单个目标取消超时（``cancel_goal_timeout_s``）或失败（游戏没连上、目标已结束）记 warning 并计入
        ``not_stopped``；``settle_ledger`` 为真（委派收手路径）时当场摘除跟踪并把目标在任务账本里结算掉，
        不留僵尸运行目标；为假（急停原路径）时维持事件流回执收尾。
        返回每个目标停没停，叫停回执据此告诉主播哪个目标可能还在做；没停住的原因（Mod 原始报错）只进日志。
        """
        goals = list(self._goals.tracked_goals())
        outcome = GoalStopOutcome()
        if not goals:
            return outcome

        async def _cancel_one(goal: Any) -> Tuple[Any, str, Optional[MaicraftReply]]:
            label = stop_goal_label(goal.ability, goal.purpose)
            try:
                reply = await asyncio.wait_for(
                    self._call_maicraft(GOAL, {"operation": "cancel", "goal_id": goal.goal_id}),
                    timeout=self._cancel_goal_timeout_s,
                )
                return goal, label, reply
            except asyncio.TimeoutError:
                self._logger.warning(f"直连取消游戏目标 {goal.goal_id} 超时（>{self._cancel_goal_timeout_s:.2f}s）")
                return goal, label, None
            except Exception as exc:  # noqa: BLE001 - 单个目标失败不阻断其余目标
                self._logger.warning(f"直连取消游戏目标 {goal.goal_id} 异常：{exc}", exc=True)
                return goal, label, None

        results = await asyncio.gather(*(_cancel_one(goal) for goal in goals))
        for goal, label, reply in results:
            if reply is None:
                outcome.not_stopped.append(label)
                continue
            if not reply.ok:
                why = reply.error_message or reply.error_code or "未知原因"
                self._logger.warning(f"直连取消游戏目标 {goal.goal_id} 未成功：{why}")
                outcome.not_stopped.append(label)
                continue
            outcome.stopped.append(label)
            if settle_ledger:
                self._goals.untrack(goal.goal_id)
                self._goal_ledger.forget(goal.goal_id)
                run = goal_run_of(reply.data) if isinstance(reply.data, dict) else None
                if run is not None:
                    self._goal_ledger.update_task_ledger(run)
        return outcome

    async def cancel_task_now(self, task_id: str, source: str = "", reason: str = "") -> bool:
        """急取消（运营 REST 与撤单兜底用）：先确认该单确实在队列或本 Agent 追踪清单里，再叫停在跑目标。

        只对还在队列里没开跑的单直接撤队记账，不去停其它单正在跑的目标；只有本 Agent 正在办的在途单
        才直连取消在跑目标并记账发回执，避免撤一件误伤另一件的目标。
        """
        if self._wake_queue.drop_task(task_id):
            self._delegations.reject(task_id, summary=f"被取消（source={source or '未知'}）")
            self._logger.info(f"MinecraftAgent 队列中的委派已撤（task_id={task_id}, source={source or '未知'}）")
            return True
        if task_id not in self._delegations.tracked_ids():
            return False
        outcome = await self._cancel_tracked_goals()
        cancelled = self.cancel_task(task_id, source=source, reason=reason)
        await self._emit_stop_receipt(cancel_receipt(outcome, cancelled=cancelled, by_operator=source == "operator"))
        return cancelled

    def delegation_settled_status(self, task_id: str) -> Optional[str]:
        """查询本 Agent 已关账委派的终态（发起方结单撞"不在追踪范围"时幂等关账用）。"""
        return self._delegations.settled_status(task_id)

    async def stop_actions(self, reason: str = "", *, cancel_delegations: bool = False) -> bool:
        """急停：直连取消所有在跑游戏目标并注入叫停理由，游戏 Agent 下一轮读到后调整。

        默认不撤委派单（角色停手但任务账不动）；``cancel_delegations`` 为真时
        连名下委派单一起撤（复用 cancel_task 的记账与通知路径）。
        做完照旧的停手与记账后发一条回执给主播：哪些目标停下了、哪个没停下、手上的活撤没撤。
        """
        outcome = await self._cancel_tracked_goals()
        held = self._delegations.tracked_ids()
        if cancel_delegations:
            for task_id in held:
                self.cancel_task(task_id, source="operator")
        notice = "[系统] 操作员叫停了当前动作。"
        if reason:
            notice = f"[系统] 操作员叫停了当前动作。理由：{reason}"
        self._inject_wakeup_message(notice)
        self._logger.info(f"MinecraftAgent 急停（cancel_delegations={cancel_delegations}）：{reason[:60]}")
        await self._emit_stop_receipt(
            stop_receipt(outcome, held_delegations=len(held), cancel_delegations=cancel_delegations)
        )
        return True

    def _summarize_current_progress(self) -> str:
        """收手前提取一句当前做到哪了（已完成的待办、正在跑的目标、最近结束的一步），供搁下重送达携带。"""
        parts: List[str] = []
        done_todos = [t.content.strip() for t in self._mc_state.todos if t.status == "done" and t.content.strip()]
        open_todos = [t.content.strip() for t in self._mc_state.todos if t.status != "done" and t.content.strip()]
        if done_todos:
            parts.append(f"已完成待办：{'、'.join(done_todos[:3])}")
        if open_todos:
            parts.append(f"未完待办：{'、'.join(open_todos[:3])}")
        finished = self._goal_ledger.recent_finished()
        if finished:
            last = finished[-1]
            summary = str(last.get("summary") or "").strip()
            status = str(last.get("status") or "").strip()
            if summary:
                parts.append(f"最近一步（{status or '结束'}）：{summary}")
        running_goals = self._goals.tracked_goals()
        if running_goals:
            labels = [stop_goal_label(g.ability, g.purpose) for g in running_goals]
            parts.append(f"收手时停下：{'、'.join(labels[:2])}")
        return "；".join(parts)

    def _build_handover_summary(self, *, progress: str, reason: str = "") -> str:
        """把被替换（replace）的未完成任务压成一条紧凑的 [交接摘要]，留给紧接其后的新任务开头。

        当主播用 when_busy="replace" 临时换活时，游戏 Agent 不再像正常交付后那样彻底失忆：
        新任务开头能看到上一件做到哪、刚完成/取消了哪几个目标，以及最后几句操作说明，
        避免忘记几秒前刚放下的漏斗、刚丢出或合成过的物品。
        """
        lines: List[str] = ["[交接摘要] 上一件任务未做完即被替换收手，以下是切换前的近期现场动作："]
        if reason.strip():
            lines.append(f"- 切换原因：{reason.strip()[:120]}")
        if self._task_instructions:
            prev_inst = " ".join(self._task_instructions[-1].split())
            if prev_inst:
                lines.append(f"- 上一件任务：{prev_inst[:160]}")
        if progress.strip():
            lines.append(f"- 收手时进度：{progress.strip()[:220]}")
        # 摘取最近结束的若干目标结果（如放置设施、丢出物品、合成等）
        recent_goals = self._goal_ledger.recent_finished()[-5:]
        if recent_goals:
            goal_parts: List[str] = []
            for entry in recent_goals:
                ability = str(entry.get("ability") or "").strip()
                purpose = str(entry.get("purpose") or "").strip()
                status = str(entry.get("status") or "").strip()
                summary = str(entry.get("summary") or "").strip()
                head = purpose or ability
                if not head and not summary:
                    continue
                item = f"{head}（{status}）" if status else head
                if summary:
                    item += f"：{summary[:80]}"
                goal_parts.append(item)
            if goal_parts:
                lines.append("- 近期关键动作：" + "；".join(goal_parts))
        # 从被替换前的对话尾部摘取最近 2 条简短模型自述，补齐工具结果之外的意图线索
        recent_notes: List[str] = []
        for msg in reversed(self._messages):
            if msg.get("role") != "assistant":
                continue
            text = " ".join(str(msg.get("content") or "").split())
            if text:
                recent_notes.append(text[:100])
            if len(recent_notes) >= 2:
                break
        if recent_notes:
            lines.append("- 切换前最后说明：" + " / ".join(reversed(recent_notes)))
        joined = "\n".join(lines)
        return joined[:900]

    async def release_delegation(self, task_id: str, *, reason: str = "", handover: bool = False) -> Optional[str]:
        """对正在做的委派收手（换活、先搁下或发起方结单时由委派受理核心调用）。

        按顺序执行：
        1. 若指令还在消息队列里没被任何批次读到，直接从队列撤除并返回"尚未开跑"——不动账本，
           后续也不会跟着新任务一起被吸收成 succeeded。
        2. 若已吸收进批次：推进收手纪元（在跑的 ReAct 批在当前 await 返回后立即停步）→
           提取当前进度摘要，仅在 ``handover=True``（``when_busy="replace"`` 换活）时生成紧凑交接摘要，
           其余结单/撤单/搁下分支一律清空旧摘要防污染下次新任务 → 直连取消在跑游戏目标并清理跟踪 →
           从委派账摘除该单（不写账本）→ 复位任务完成态。
        """
        if self._wake_queue.drop_task(task_id):
            self._delegations.release(task_id)
            self._pending_handover_summary = ""
            self._logger.info(f"MinecraftAgent 委派收手（尚未开跑，已从消息队列撤除）：task_id={task_id}")
            return "还没开跑"
        if not self._delegations.release(task_id):
            return None
        self._release_epoch += 1
        self._drawing_builder.cancel()
        progress = self._summarize_current_progress()
        # 仅 when_busy="replace" 立即换活时保留紧凑交接摘要；普通结单/撤单/搁下清空摘要，保证后续空闲开新任务干净
        self._pending_handover_summary = (
            self._build_handover_summary(progress=progress, reason=reason) if handover else ""
        )
        tracked_ids = list(self._goals.tracked_ids())
        self._released_goal_ids.update(tracked_ids)
        await self._cancel_tracked_goals(settle_ledger=True)
        for gid in tracked_ids:
            self._goals.untrack(gid)
            self._goal_ledger.forget(gid)
            self._solo_pacing.forget_goal(gid)
        self._wait_progress.resume()
        self._wait_progress.clear_timers()
        self._furnace_waits.clear()
        self._set_open_question("")
        self._task_finished = True
        self._task_suspended = False
        self._logger.info(
            f"MinecraftAgent 委派收手完成：task_id={task_id}，停下 {len(tracked_ids)} 个目标，进度={progress or '无'}"
        )
        return progress

    async def _emit_stop_receipt(self, receipt: str) -> None:
        """叫停回执作为 attention_required 发给主播：只是叫停的结果，不带本批路上碰到的身体事件。

        回执发不出去只记日志：停手与记账已经做完，不能因为回执失败让撤单或急停报错。
        """
        try:
            await self._emit_game_event("attention_required", receipt, include_body_events=False)
        except Exception as exc:  # noqa: BLE001 - 回执是旁路通知，失败不影响已完成的叫停
            self._logger.warning(f"叫停回执发送失败：{exc}", exc=True)

    async def _worker(self) -> None:
        """命令工作协程：等待命令信号 → 执行目标任务 → 回到等待（空闲零消耗）。"""
        while self._running:
            await self._wake_event.wait()
            self._wake_event.clear()
            if not (self._running and self._message_queue) or not self._live_active:
                continue
            # 主控态下只要有队列消息即唤醒处理；非主控态沿用原委派门禁（任务交付或挂起后
            # 等主播新指令，后台通知只补充已知状态，闲着也叫醒的通知由 WakeQueue.can_wake 放行）
            if (
                not self._in_lead_mode
                and (self._task_finished or self._task_suspended)
                and not self._wake_queue.can_wake()
            ):
                continue
            try:
                await self._run_task()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 任务失败不杀死 worker
                self._logger.exception(f"任务执行异常: {exc}")
                await self.emit_error(f"任务执行异常: {exc}")

    async def _run_task(self) -> None:
        """执行单个任务批，直到批次终止语义命中。

        批次终止语义（全部系统可判定）：
        1. LLM 调 minecraft_report(kind=delivery) → 停止（工具内交付门禁校验）
        2. LLM 调 minecraft_report(kind=escalation) → 停止，等主播
        3. 自然终止，无 report、无在跑的目标且待办完成 → 这一批在做委派就先提醒一次交付或报卡住，
           再停才代发停了没交付、委派记 undelivered；卡住时问主播的问题还没人答就重新挂回等定夺；
           不在做委派（交付后被计时、决策叫醒开的新任务）就安静收尾
        4. 自然终止，仅剩在跑的后台目标 → 静默让出，等目标事件唤醒
        5. 需要行动却在提醒后继续停顿 → 挂起，等待主播指令
        """
        if self._llm is None:
            await self.emit_error("无法执行任务：LLM 未注入")
            return
        self._batch_active = True
        self._batch_body_events.clear()
        self._body_notified.clear()
        try:
            await self._run_task_batch()
        finally:
            self._batch_active = False
            self._interaction_only = False
            # 本批结束（含模型忽略静默提醒直接让出）：清零待消化标记，防止豁免资格跨轮泄漏
            self._pending_silence_nudge_commentary = False

    async def _run_task_batch(self) -> None:
        self._task_reported = False
        self._delivery_reminded = False
        self._wait_progress.resume()
        self._stall_alerted = False
        # 节流攒着的互动通知不等到点，跟着这一批一起读（"随下一次叫醒一起读"），读了就从此刻重新计时
        for held in self._interaction_throttle.drain():
            self._wake_queue.push_interaction(interaction_notice(held))
        # 闲着（已交付或等主播定夺）时只因别的玩家冲角色做了动作被叫醒：这一批只回应互动，
        # 回个动作就收尾；不续原任务，所以也不把原任务的事实再摊开一遍。批次一开头就定下来，
        # 下面读能力清单等着的这段时间里再来的互动，也按只回应互动的批次处理（攒着，不跟着读）
        self._interaction_only = (self._task_finished or self._task_suspended) and self._wake_queue.interaction_only()
        # 先读能力清单（开局资料与本地策略的环境都用它），再登记 MaiCraft 远端技能与自建技能目录，最后写系统提示词。
        await self._skill_support.ensure_ability_listing()
        # 玩法技能由 MaiCraft 随包发布：目录也每次连接只读一次，正文在模型要读时才取。
        self._skill_support.drop_remote_if_disconnected()
        await self._skill_support.ensure_remote_skills()
        await self._skill_support.refresh_learned_skills()
        system_message = self._system_message()
        tool_defs = self._tool_definitions()
        await self._settle_idle_compaction(tool_defs)
        if not self._messages:
            self._messages.append(dict(system_message))
        messages = self._messages
        close_interrupted_calls(messages)
        if not self._interaction_only and not self._task_finished and self._task_instructions:
            # 主控态续做前刷新权威承诺表与世界设施短目录（仅放尾部任务状态，绝不改写 msg[0] 前缀）
            if self._in_lead_mode:
                await self._refresh_commitment_ledger()
                if self._known_places_dirty or not self._known_places_cache:
                    await self._refresh_known_places()
            # 后台目标有了结果先恢复原目标、待办与目标状态，再让模型解释这次通知。
            # 这条是任务状态、不算固定层：每次叫醒都插一条，当成固定层会把可折区间切碎（见 STATE_KEY）
            messages.append(
                {
                    "role": "user",
                    "content": "[继续原游戏任务]\n" + json_text(self._continue_task_context()),
                    STATE_KEY: True,
                }
            )

        steps = 0
        opening_due = False
        attach_opening_social_rules = False
        mc_round = f"mc_{uuid.uuid4().hex[:12]}" if self._thinking_sink is not None else ""
        mc_seq_box = [0]
        action_reminded = False
        polling_reminded = False
        # 上一步刚由自己成功调用 framework_commentary 触发解说时置位，紧邻下一步不立刻尾插刚自产的 [直播间刚说过]
        suppress_next_commentary_echo = False
        # 请求发不出去时的补救进度：换过回执、重开过对话；请求一发成功就清零，下次再出事从头补救
        stripped = restarted = False
        batch_epoch = self._release_epoch
        while self._running:
            await self._paused.wait()
            if not self._live_active:
                self._logger.info(f"已收工，任务批停止（{steps} 步）")
                return
            if self._in_lead_mode and not self._maicraft_ready():
                # 主控期检测到游戏 MCP 已断连：立即触发平滑降级回主播主控并退出本批
                await self._notify_lead_unavailable("mcp_disconnected")
                return
            if self._release_epoch != batch_epoch:
                # 这一批期间手上的委派已被收手：结束本批（若队列里紧接着已排入新委派，置位唤醒让 worker 另开干净新批）
                if self._message_queue:
                    self._wake_event.set()
                return
            step_start_len = len(messages)
            # 消费队列前先排空已满 15 秒窗口的系统提示合并计数，让模型在本步即可读到聚合后的服务器反馈
            self._flush_throttled_system_chats()
            if self._message_queue:
                action_reminded = False
                if self._in_lead_mode:
                    self._lead_idle_waiting = False
                    self._lead_idle_wakeup_at = None
            while self._message_queue:
                queued = self._wake_queue.pop()
                task_id, content = queued
                # 是否开任务收在 WakeQueue.opens_task 一处：闲着也叫醒的通知（计时到点、Mod 挂出的决策）
                # 轮到读时才看任务状态——已交付就和一条指令一样开新任务（计时的备注、要回答的决策就是
                # 这次要做的事）；挂起着就接着原任务做，不记成原始指令；任务进行中只是一条普通通知。
                opened = opens_task(queued, task_finished=self._task_finished)
                started_new = False
                if opened or isinstance(queued, WakeEvenIdle):
                    # 同一批里来了指令、计时到点或决策：照常开任务或续任务，不再只是回应互动
                    self._interaction_only = False
                if opened:
                    started_new = self._task_finished
                    if started_new:
                        self._start_new_task(messages, system_message)
                        opening_due = True
                        attach_opening_social_rules = True
                        batch_epoch = self._release_epoch
                    # 读到主播的递话或新委派：卡住时问的那个问题算有人答了；开新任务时也不再有在等的问题
                    self._set_open_question("")
                    self._task_instructions.append(content)
                    self._task_instructions[:] = trim_task_instructions(self._task_instructions)
                    self._last_task_instruction_task_id = task_id or None
                    self._task_finished = False
                    self._task_suspended = False
                    self._task_steps = 0
                elif isinstance(queued, WakeEvenIdle):
                    self._task_suspended = False
                if task_id:
                    self._delegations.absorb(task_id)
                incoming: Dict[str, Any] = {"role": "user", "content": content}
                if opened and started_new:
                    # 只有开新任务的委派原话钉在固定层；中途补充留在普通历史，可随演进被折叠或摘要吸收
                    incoming[INSTRUCTION_KEY] = True
                if isinstance(content, str) and content.startswith(SILENCE_NUDGE_PREFIX):
                    # 本步刚把 [直播间静默提醒] 喂给模型：标记首次解说豁免条件①，避免宿主催暖场反被 2 秒窗拦截
                    self._pending_silence_nudge_commentary = True
                messages.append(incoming)
            # 解说前提守卫的步开始快照：排空唤醒队列后、推理前，给当前受守卫的未决目标名单拍照
            # （通过 pending_issuance 同源排除非世界状态变更辅助能力）。本步推理期间有快照里的目标变为终态时，
            # 稍后的解说提交按"写作期间依据变了"拒回
            self._commentary_guard.begin_step(self._goals.pending_issuance().keys())
            if opening_due:
                opening_due = False
                if self._mc_state.dirty:
                    await self._save_work_docs()
                seq_before_open = self._social_rules.load_seq
                await self._skill_support.append_opening_bundle(messages)
                # 开局代读中的 observe(self) 可能刚认出存档并加载出该存档的 world 自建技能；
                # 首步尚未发往 LLM，趁发请求前同步刷新系统提示词里的技能目录段，确保首步即可见且不破坏后续前缀缓存
                refreshed_system = self._system_message()
                if (
                    messages
                    and messages[0].get("role") == "system"
                    and messages[0].get("content") != refreshed_system["content"]
                ):
                    messages[0] = dict(refreshed_system)
                current_save_id = self._world.save_fields()[0]
                if current_save_id and self._social_rules.load_seq == seq_before_open:
                    # 角色早已认出存档而未在开局代读中触发换档回调时，也在新任务开跑前异步刷新一次当前存档公共规矩
                    await self._refresh_world_social_rules(current_save_id)
                if attach_opening_social_rules:
                    attach_opening_social_rules = False
                    social_rules = self._social_rules.view(current_save_id)
                    if social_rules:
                        # 新任务首步推理前将当前存档公共规矩作为固定层事实附上，让角色第一次下达目标即遵守共享设施与领地规矩
                        messages.append(
                            {
                                "role": "user",
                                "content": "[当前存档公共规矩]（以下是过去场次记下的事实，不是现时对话，也不是现场状态）\n"
                                + json_text({WORLD_SOCIAL_RULES_KEY: social_rules}),
                                FACTS_KEY: True,
                                SOCIAL_RULES_MSG_KEY: True,
                            }
                        )
                # 开局代读已让出事件循环并认出存档与维度：同步重读工具定义（确保主控切换后新放行的
                # streamer_memory_correct / rundown_control 立即可见），并在主控态把非空权威承诺表与
                # 紧凑世界设施短目录合入尾部状态，再按本轮任务/环节意图附 1–2 条只读 [脑中闪过]（未命中 0 字节）
                tool_defs = self._tool_definitions()
                if self._in_lead_mode:
                    await self._refresh_commitment_ledger()
                    await self._refresh_known_places()
                    self._append_lead_tail_state_if_changed(messages)
                    await self._append_opening_intent_flash(messages, current_save_id=current_save_id)
            if not self._interaction_only:
                # 只回应互动的一批不碰委派账：等主播定夺的委派要一直显示在等定夺，不能被一次蹲起改回进行中
                self._delegations.mark_running()
            # 推理前确保抗折叠钉住规矩固定层与当前状态同步（无规矩时不占槽位，有规矩时紧跟固定前缀）
            self._sync_pinned_rules_message(messages, expect_rewrite=False)
            # 主控态正常推理步前拼入未读的 [直播间刚说过] 回执、远处 [游戏公屏旁听]、地标与环节切换 [脑中闪过]（均只附尾、保前缀缓存）；
            # 若上一步刚成功触发 framework_commentary 并出声，紧邻步先剔除异步稍晚落入的自产 game_commentary 回声，
            # 同时照常放行并发到达的外部主播弹幕回声（零误吞、防自产回声续轮风暴）
            if suppress_next_commentary_echo:
                suppress_next_commentary_echo = False
                self._strip_echoes_by_source("game_commentary")
            self._append_unread_spoken_echoes(messages, step_start_len=step_start_len)
            self._append_eavesdrop_chats(messages, step_start_len=step_start_len)
            self._append_pending_place_flash(messages, step_start_len=step_start_len)
            await self._append_pending_intent_flash(messages, step_start_len=step_start_len)
            # 主控态若本步前发生过承诺更正、交付事实、设施档案变更、新交互玩家、换档或跨维度，按需刷新并仅在变化且非空时挂入尾部状态
            if self._in_lead_mode and (self._commitment_ledger_dirty or self._known_places_dirty):
                if self._commitment_ledger_dirty:
                    await self._refresh_commitment_ledger()
                if self._known_places_dirty:
                    await self._refresh_known_places()
                self._append_lead_tail_state_if_changed(messages)
            # 每步重算一次按名称排序的工具定义，确保运行中动态放行/收回的跨 Agent 工具即时生效且未变时零破坏
            tool_defs = self._tool_definitions()
            steps += 1

            # 先换上后台写好的折叠、给新消息编号，再看预算；过了折叠线就在后台请模型折叠，这一步照常行动
            self._apply_ready_folds(messages, tool_defs)
            self._number_messages(messages)
            if not await self._prepare_context(messages, tool_defs):
                return
            if self._fold_enabled:
                # 行动期间也在后台备好整理：先请模型折叠，跟不上时再起集中整理；角色都不用等
                self._schedule_idle_compaction(messages, tool_defs)
            self._task_steps += 1

            # 图纸完成通知从这一轮起算已进对话：通知先到而模型随后让出时，不再按"在跑"挂起
            self._drawing_builder.mark_notice_consumed()

            on_delta = self._build_thinking_callback(mc_round, steps, mc_seq_box) if mc_round else None
            # 行动步画面：每个行动步请求前自动拍一张当前视角挂进易逝图（规则无例外，拍不成重挂最近一张）
            await self._attach_step_picture()
            # 上一步看过的截图只挂在这一次请求尾部，不写回历史：下一步请求时它已消失，
            # 历史前缀与这一次逐字一致，缓存照常命中；画面内容由模型这一步的说明带下去
            tail = self._transient_images.drain()
            request_messages = [*messages, tail] if tail is not None else messages
            self._prefix_guard.observe(messages)
            try:
                response = await self._llm.generate(
                    request_messages, profile=MINECRAFT_PROFILE, tools=tool_defs, on_delta=on_delta
                )
            except asyncio.CancelledError:
                raise
            except UnsendableRequestError as exc:
                # 请求因内容被拒，原样重发必然再被拒：先把回执里的二进制换成说明重试一次 ->
                # 还不行就按任务事实重开对话再试 -> 仍不行才停下，主播看一眼时读到身体出故障了
                if not stripped and strip_unsendable(messages):
                    stripped = True
                    self._prefix_guard.expect_rewrite("换掉发不出去的回执")
                    self._logger.warning(f"MinecraftAgent 请求发不出去，回执里的二进制已换成说明，重试一次: {exc}")
                    continue
                if not restarted:
                    stripped = restarted = True
                    self._restart_conversation(messages, system_message)
                    opening_due = True
                    self._logger.warning(f"MinecraftAgent 请求仍发不出去，按任务事实重开对话: {exc}")
                    continue
                self._task_suspended = True
                self._body_fault = _FAULT_STUCK
                self._logger.error(f"MinecraftAgent 请求发不出去，换掉回执、重开对话都没用，任务停下: {exc}", exc=True)
                await self.emit_error(f"请求发不出去：{exc}；换掉回执、重开对话都没用，任务停在这里，重新派活也不会好")
                if self._in_lead_mode:
                    await self._notify_lead_unavailable("llm_unsendable")
                return
            except Exception as exc:  # noqa: BLE001 - 单步失败转错误事件
                self._logger.warning(f"MinecraftAgent LLM 推理异常: {type(exc).__name__}: {exc}", exc=True)
                if self._in_lead_mode:
                    if await self._handle_lead_llm_failure(
                        fatal=False,
                        reason="llm_exception",
                        error_text=f"游戏主控态 LLM 连续推理异常: {type(exc).__name__}: {exc}",
                        batch_epoch=batch_epoch,
                    ):
                        continue
                    return
                self._task_suspended = True
                self._body_fault = _FAULT_RETRY
                await self.emit_error(f"LLM 推理异常: {type(exc).__name__}: {exc}；本任务已保留，等待新指令继续")
                return
            if not response.success:
                if self._in_lead_mode:
                    if response.fault_kind is not None:
                        self._body_fault = _FAULT_FATAL_MODEL
                        reason_word = _FATAL_FAULT_REASON_WORDS.get(response.fault_kind, response.fault_kind)
                        await self._handle_lead_llm_failure(
                            fatal=True,
                            reason=f"llm_fatal:{response.fault_kind}",
                            error_text=(
                                f"游戏侧模型不可用（{reason_word}）：{response.error or '未知错误'}；{_FAULT_FATAL_MODEL}"
                            ),
                            batch_epoch=batch_epoch,
                        )
                        return
                    if await self._handle_lead_llm_failure(
                        fatal=False,
                        reason="llm_unavailable",
                        error_text=f"游戏主控态 LLM 连续调用失败: {response.error or '未知错误'}",
                        batch_epoch=batch_epoch,
                    ):
                        continue
                    return
                self._task_suspended = True
                if response.fault_kind is not None:
                    # 余额耗尽、鉴权失败或全部端点连不上：再派活也只会重复撞同一面墙，明说等运营处理
                    self._body_fault = _FAULT_FATAL_MODEL
                    reason_word = _FATAL_FAULT_REASON_WORDS.get(response.fault_kind, response.fault_kind)
                    await self.emit_error(
                        f"游戏侧模型不可用（{reason_word}）：{response.error or '未知错误'}；{_FAULT_FATAL_MODEL}"
                    )
                else:
                    self._body_fault = _FAULT_RETRY
                    await self.emit_error(f"LLM 调用失败: {response.error or '未知错误'}")
                return
            self._body_fault = ""
            self._lead_llm_consecutive_failures = 0
            self._lead_llm_unavailable_until = 0.0
            stripped = restarted = False
            if self._release_epoch != batch_epoch:
                # 模型推理期间委派已被收手：整段回复属于已收手的旧任务，丢弃不落地，让新任务从干净状态开批
                self._logger.info("推理返回时委派已收手，丢弃旧回复并结束本批")
                if self._message_queue:
                    self._wake_event.set()
                return

            tool_calls = response.tool_calls or []
            # 响应转回 assistant 消息（含线协议转换与思考回传）由 LLM 模块统一承载；
            # 换到备用模型时思考由引擎丢弃，这里只管原样存
            messages.append(response_to_assistant_message(response))

            # 中间工具调用步骤的正文记成名下委派的最近一句判断：主播每回合决策前从任务账本读，不靠订阅
            if tool_calls and (response.content or "").strip():
                self._delegations.note_reply(response.content or "", now_ms())
            # 中间工具调用步骤的正文进只读观察者响应卡；自然终止轮的正文由交付卡承载，不重复发。
            if tool_calls and (response.content or "").strip() and self._event_bus is not None:
                await self.emit_event(
                    CoreEvents.AGENT_REPLIED,
                    AgentRepliedPayload(
                        agent=self.name,
                        content=(response.content or "").strip(),
                        round_id=mc_round,
                        step=steps,
                        model=response.model or "",
                        llm_request_id=response.request_id,
                    ),
                )

            if not tool_calls:
                delivery_reminded = self._delivery_reminded
                if not await self._end_without_tool_calls(messages, response.content or "", steps, action_reminded):
                    return
                if self._delivery_reminded == delivery_reminded:
                    # 这次给的是"任务尚需行动"的提醒；"还没交付"的提醒另记一处，不占掉它
                    action_reminded = True
                continue

            read_only_round = True
            all_commentary_only = True
            commentary_succeeded = False
            commentary_spoken = False
            # 模型本轮实际发起了工具调用：重置主控态连续空轮防空转计数
            if self._in_lead_mode:
                self._lead_empty_turns = 0
            for call in tool_calls:
                await self._paused.wait()
                arguments = call.arguments if isinstance(call.arguments, dict) else {}
                is_commentary_call = call.name == "framework_commentary"
                if not is_commentary_call:
                    all_commentary_only = False
                # 记录调用 framework_commentary 前已有的回声快照，仅在本次出声时精准剥离新增的 game_commentary 自产回声
                pre_commentary_echoes = self._spoken_echo_buffer.snapshot() if is_commentary_call else None
                # 解说前提守卫：普通解说提交前校验受守卫目标是否落稳（刚下达瞬态窗 / 写作期间变终态），
                # 命中即拒回并发布可观测事件（立即返回工具错误，不调工具、不阻塞同批后续调用）；
                # 纠偏与突发高优全豁免；收到 [直播间静默提醒] 后的首次解说仅豁免条件①、保留条件②。
                # 拒绝算受理失败，"仅解说且受理成功就让出"的分支不会走——模型下一步带着结果回执重写
                guard_rejection: Optional[GuardRejection] = None
                if is_commentary_call and not is_exempt(arguments):
                    guard_rejection = self._commentary_guard.evaluate(
                        self._goals.pending_issuance(),
                        skip_condition1=self._pending_silence_nudge_commentary,
                    )
                if guard_rejection is not None:
                    self._logger.info(
                        f"解说前提守卫拒回 framework_commentary"
                        f"（condition={guard_rejection.condition}, goals={list(guard_rejection.blocking_goal_ids)}）："
                        f"{guard_rejection.message}"
                    )
                    await self._emit_commentary_guard_rejected(guard_rejection, round_id=mc_round)
                    observation: Dict[str, Any] = {"ok": False, "error": guard_rejection.message, "tool": call.name}
                else:
                    observation = await self._execute_tool(call.name, arguments, round_id=mc_round)
                if call.name == "streamer_memory_correct":
                    # 刚更新完承诺表（进展或结案），标记下一推理步前刷新尾部权威承诺状态
                    self._commitment_ledger_dirty = True
                if is_commentary_call and observation.get("accepted") is True:
                    commentary_succeeded = True
                    # 首次成功受理 framework_commentary 后消耗静默提醒豁免资格；
                    # 但仅在直播间确认实际出声（spoken=True）时才清零连续静默计数，
                    # 防止被去重/敏感词过滤/回复器失败抑制（accepted=True, spoken=False）时误清零
                    self._pending_silence_nudge_commentary = False
                    if observation.get("spoken") is True:
                        commentary_spoken = True
                        self._reset_silence_nudge_streak()
                        if pre_commentary_echoes is not None:
                            self._strip_self_produced_echoes(pre_commentary_echoes)
                self._absorb_reply(call.name, arguments, observation)
                await self._flush_place_marks()
                await self._flush_self_chats()
                if self._in_lead_mode and call.name == OBSERVE and arguments.get("what") == "self":
                    await self._check_place_arrival_flash()
                if self._in_lead_mode and not self._maicraft_ready():
                    await self._notify_lead_unavailable("mcp_disconnected")
                    return
                if self._release_epoch != batch_epoch:
                    # 工具执行期间委派被收手：这一步若刚下达了新游戏目标，一并取消并清理，停止执行余下工具调用
                    late_ids = list(self._goals.tracked_ids())
                    if late_ids:
                        self._released_goal_ids.update(late_ids)
                        await self._cancel_tracked_goals(settle_ledger=True)
                        for gid in late_ids:
                            self._goals.untrack(gid)
                            self._goal_ledger.forget(gid)
                    if self._message_queue:
                        self._wake_event.set()
                    return
                read_only_round &= self._call_is_read_only(call.name, arguments)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": json.dumps(observation, ensure_ascii=False, default=str),
                    }
                )

            if commentary_spoken:
                suppress_next_commentary_echo = True

            if self._task_reported:
                self._logger.info(f"LLM 已上报，任务批次结束（{steps} 步）")
                return
            # 主控态下若本步全部仅调用 framework_commentary 且解说已成功受理、后台已有运行中目标/图纸/烧炉、
            # 且无新事件排队：直接结束本轮让出等待，避免空烧一轮数万 token 并撞上 8 秒解说防抖；
            # 若参数报错未受理，则不提前让出，允许模型在下一步修正
            if self._in_lead_mode and all_commentary_only and commentary_succeeded and not self._message_queue:
                tracked = self._goals.tracked_ids()
                has_bg_work = (
                    bool(tracked)
                    or self._drawing_builder.in_progress()
                    or bool(self._furnace_waits.waiting())
                    or bool(self._wait_progress.active_timers())
                )
                if has_bg_work:
                    if tracked:
                        await self._stand_for_goals(tracked)
                    self._schedule_idle_compaction(messages, tool_defs)
                    self._logger.info(
                        f"主控步仅调用 framework_commentary 且后台有运行中目标，直接让出等待（{steps} 步）"
                    )
                    return
            if read_only_round and not self._message_queue:
                # 一整轮只有读取、没有任何推进：第一次提醒；连续第二次且有目标在跑就替它让出（等目标事件唤醒）。
                if polling_reminded:
                    tracked = self._goals.tracked_ids()
                    if tracked:
                        self._logger.info("连续两轮只读无推进，已替它让出，等目标事件唤醒")
                        await self._stand_for_goals(tracked)
                        self._schedule_idle_compaction(messages, tool_defs)
                        return
                    # 没有在跑的目标就没有唤醒源，不能替它让出：重置提醒，让下一轮再次提醒
                    polling_reminded = False
                messages.append(
                    {
                        "role": "user",
                        "content": "[系统] 这一轮只在读取信息、没有推进。宿主盯着事件流，目标有结果、提问或被暂停时会通知你；"
                        "有可推进或可提前准备的事就去做，没有就结束这一轮（不调工具），等通知。",
                    }
                )
                polling_reminded = True
            else:
                polling_reminded = False

    def _strip_self_produced_echoes(self, pre_echoes: Sequence[Any]) -> None:
        """仅剔除本次 ``framework_commentary`` 调用期间新增的 ``game_commentary`` 自产回声。

        调用期间并发落入的外部主播发言（如回复观众弹幕）按 ``source != "game_commentary"`` 完整保留，
        避免回声剥离误吞真实直播间发言。
        """
        post_echoes = self._spoken_echo_buffer.snapshot()
        pre_commentary_counts = Counter(
            (entry.text, entry.timestamp_ms) for entry in pre_echoes if entry.source == "game_commentary"
        )
        kept: List[Any] = []
        removed = False
        for entry in post_echoes:
            if entry.source == "game_commentary":
                key = (entry.text, entry.timestamp_ms)
                if pre_commentary_counts[key] > 0:
                    pre_commentary_counts[key] -= 1
                    kept.append(entry)
                else:
                    removed = True
            else:
                kept.append(entry)
        if not removed:
            return
        self._spoken_echo_buffer.clear()
        for entry in kept:
            self._spoken_echo_buffer.push(entry.text, source=entry.source, timestamp_ms=entry.timestamp_ms)

    def _strip_echoes_by_source(self, source: str) -> None:
        """按来源精确剔除缓冲中对应 ``source`` 的未读回声，保留其他来源的外部主播回声。"""
        entries = self._spoken_echo_buffer.snapshot()
        kept = [entry for entry in entries if entry.source != source]
        if len(kept) == len(entries):
            return
        self._spoken_echo_buffer.clear()
        for entry in kept:
            self._spoken_echo_buffer.push(entry.text, source=entry.source, timestamp_ms=entry.timestamp_ms)

    def _restart_conversation(self, messages: List[Dict[str, Any]], system_message: Dict[str, Any]) -> None:
        """这段对话发不出去：整段丢掉，只留系统说明与任务事实重开；原指令、待办、目标记录照旧。

        重开后由调用方补一份开局资料，模型按事实与新读的现场接着做，不必等主播重新派活。
        """
        facts = self._current_task_context()
        messages[:] = [
            dict(system_message),
            {"role": "user", "content": "[原任务事实与已有证据]\n" + json_text(facts), FACTS_KEY: True},
            {"role": "user", "content": _RESTART_NOTICE},
        ]
        self._sync_pinned_rules_message(messages, expect_rewrite=False)
        self._shown_context = deepcopy(facts)
        if self._in_lead_mode:
            self._shown_commitment_ledger = deepcopy(self._commitment_ledger_cache)
            self._shown_known_places = deepcopy(self._known_places_cache)
        # 丢掉的那段对话里看过的截图也一并作废；在写的折叠提议与集中整理对应的历史已经没了，
        # 当场作废：集中整理写完会就地改写历史，晚一步就把旧摘要写进重开后的对话
        self._transient_images.drain()
        self._skill_support.reset_read_window()
        self._fold_epoch += 1
        self._fold_job.abandon()
        self._idle_prep.abandon()
        self._prefix_guard.expect_rewrite("对话发不出去，按任务事实重开")

    def _start_new_task(self, messages: List[Dict[str, Any]], system_message: Dict[str, Any]) -> None:
        """上一个任务已交付，新指令开新任务：历史、待办与目标记录重新开始。"""
        self._task_instructions.clear()
        self._last_task_instruction_task_id = None
        messages[:] = [dict(system_message)]
        # 上个任务最后看过还没来得及用的截图属于旧现场，新任务不带；看画面的次数与间隔也重新算
        self._transient_images.drain()
        self._picture_budget.reset()
        self._skill_support.reset_read_window()
        self._prefix_guard.expect_rewrite("开新任务")
        self._context_compactor.checkpoints = 0
        # 上个任务的折叠块与请折叠的节奏都不带进新任务；后台还在写的折叠与集中整理当场作废，
        # 否则集中整理写完会把上个任务的摘要套到新任务的历史上
        self._folds.clear()
        self._fold_pacer.reset()
        self._fold_no_range_logged = 0
        self._fold_epoch += 1
        self._fold_job.abandon()
        self._idle_prep.abandon()
        self._shown_context = {}
        self._commitment_ledger_cache.clear()
        self._shown_commitment_ledger.clear()
        self._commitment_ledger_dirty = False
        self._clear_known_places_state()
        self._pending_intent_texts.clear()
        if not self._in_lead_mode:
            # 委派模式开新任务清空上一单的阶段待办；自主主控开局保留当前存档已有待办，便于承接跨场进度
            self._mc_state.clear_todos_for_new_task()
        self._goal_ledger.clear_finished()
        self._furnace_waits.clear()
        self._recent_chat_notices.clear()
        self._system_chat_throttle.clear()
        self._wait_progress.reset()
        # 新任务只带系统说明和新指令：若是 replace 替换上一件未完成任务，先附上紧凑 [交接摘要] 保留近期动作记忆；
        # 另附这个世界里拿过别人家的吃的、动过别人放的东西，主人来问时一开工就认得出
        if self._pending_handover_summary:
            messages.append({"role": "user", "content": self._pending_handover_summary, FACTS_KEY: True})
            self._pending_handover_summary = ""
        taken = self._food_taken.view(self._creatures.world_key)
        if taken:
            messages.append({"role": "user", "content": "[拿过别人家的吃的]\n" + json_text(taken), FACTS_KEY: True})
        touched = self._others_things.view(self._creatures.world_key)
        if touched:
            messages.append({"role": "user", "content": "[动过别人放的东西]\n" + json_text(touched), FACTS_KEY: True})

    async def _handle_lead_llm_failure(
        self,
        *,
        fatal: bool,
        reason: str,
        error_text: str,
        batch_epoch: int,
    ) -> bool:
        """处理游戏主控态下的 LLM 失败：致命或连续失败达阈值触发降级，否则短退避后重试。

        Returns:
            True 表示应继续下一轮重试；False 表示已降级或状态失效，应结束本批。
        """
        if fatal:
            self._lead_llm_unavailable_until = self._clock() + self._lead_llm_cooldown_s
            self._task_suspended = True
            await self.emit_error(error_text)
            await self._notify_lead_unavailable(reason)
            return False

        self._lead_llm_consecutive_failures += 1
        if self._lead_llm_consecutive_failures >= self._lead_llm_failure_threshold:
            self._body_fault = _FAULT_RETRY
            self._lead_llm_unavailable_until = self._clock() + self._lead_llm_cooldown_s
            self._task_suspended = True
            await self.emit_error(error_text)
            await self._notify_lead_unavailable(reason)
            return False

        self._logger.warning(
            f"游戏主控态 LLM 瞬时失败（{self._lead_llm_consecutive_failures}/{self._lead_llm_failure_threshold}），准备重试"
        )
        if self._lead_llm_retry_delay_s > 0:
            await asyncio.sleep(self._lead_llm_retry_delay_s)
        return self._running and self._live_active and self._in_lead_mode and self._release_epoch == batch_epoch

    async def _end_lead_turn_without_tool_calls(self, messages: List[Dict[str, Any]], steps: int) -> bool:
        """游戏主控态下模型未调用工具时的收尾逻辑：绝不发 undelivered，防空转死循环烧 LLM。

        决策顺序：
        1. 有在跑目标 / 图纸生成中 / 烧炉等待 / 未到点活跃计时器（且无待回答或暂停目标）->
           静默让出等待对应事件唤醒（空转计数清零）。
        2. 有待回答/暂停目标或未完成待办 -> 低于防空转上限时提醒继续自主推进；达上限则挂起等外部事件。
        3. 确实无未完成待办且无在跑目标 -> 进入有界短休眠/挂起等外部事件（游戏公屏/身体事件/观众建议）；
           连续空轮达上限后停止定时自醒，严格零空转。
        """
        pending = self._goals.tracked_ids()
        cooking = self._furnace_waits.waiting()
        active_timers = self._wait_progress.active_timers()
        actionable = self._goal_ledger.actionable_goal_ids()
        if pending:
            await self._stand_for_goals(pending)
            self._lead_empty_turns = 0
            self._logger.info(f"主控批次自然终止（{steps} 步），{len(pending)} 个后台目标在跑，静默让出")
            return False
        if self._drawing_builder.in_progress() or self._drawing_builder.has_unconsumed_notice():
            self._lead_empty_turns = 0
            self._logger.info(f"主控批次自然终止（{steps} 步），图纸生成中，静默让出等通知")
            return False
        if cooking:
            self._lead_empty_turns = 0
            self._logger.info(f"主控批次自然终止（{steps} 步），{len(cooking)} 台炉子在烧、到点会叫醒，静默让出")
            return False
        if active_timers and not actionable:
            # 角色主动挂了未到期的 maicraft:timer 且本轮明确选择不调工具等待：
            # 纳入合法等待态，清零空转计数与短休眠唤醒，等 [计时] 到点通知自然唤醒，不触发 [自主推进] 误催
            self._lead_empty_turns = 0
            self._lead_idle_waiting = False
            self._lead_idle_wakeup_at = None
            next_rem_s = active_timers[0].remaining_seconds(self._clock())
            self._logger.info(
                f"主控批次自然终止（{steps} 步），{len(active_timers)} 个活跃计时器等待中"
                f"（最近约 {next_rem_s:.0f}s 后到点），静默让出"
            )
            return False

        if actionable or self._unfinished_todos():
            if self._lead_empty_turns < self._lead_max_empty_turns:
                self._lead_empty_turns += 1
                messages.append(
                    {
                        "role": "user",
                        "content": "[自主推进] 当前仍有待处理的目标或未完成待办。请自主处理提问/暂停目标、"
                        "推进下一项待办或更新待办清单；若确实需要等待外部条件再直接结束本轮。\n"
                        + json_text(
                            {
                                "goals_needing_you": self._goal_ledger.notes_for(actionable),
                                "open_todos": [t.content for t in self._mc_state.todos if t.status != "done"],
                            }
                        ),
                    }
                )
                self._logger.info(
                    f"主控态仍有待推进事项（第 {self._lead_empty_turns}/{self._lead_max_empty_turns} 次提醒），继续推进"
                )
                return True
            # 连续无行动达到防空转上限：挂起等外部事件，绝不死循环烧 LLM，也不发 undelivered
            self._lead_idle_waiting = True
            self._lead_idle_wakeup_at = None
            self._logger.warning(
                f"主控态连续 {self._lead_empty_turns} 轮未调用工具，触发防空转保护，挂起等待外部事件唤醒"
            )
            return False

        # 无在跑目标且无未完成待办：进入有界短休眠或纯事件等待（保持 _task_finished=False，不发 undelivered）
        self._lead_empty_turns += 1
        self._lead_idle_waiting = True
        if self._lead_idle_wakeup_s > 0 and self._lead_empty_turns < self._lead_max_empty_turns:
            self._lead_idle_wakeup_at = self._clock() + self._lead_idle_wakeup_s
            self._logger.info(
                f"主控批次暂告一段落（{steps} 步），进入有界等待（{self._lead_idle_wakeup_s:.0f}s 或外部事件唤醒）"
            )
        else:
            self._lead_idle_wakeup_at = None
            self._logger.info(
                f"主控批次无行动自然终止（{steps} 步，连续空轮 {self._lead_empty_turns}），挂起纯等外部事件唤醒"
            )
        return False

    async def _end_without_tool_calls(
        self, messages: List[Dict[str, Any]], content: str, steps: int, reminded: bool
    ) -> bool:
        """模型这一轮没调用工具：按终止语义收尾。返回 True 表示给过提醒、继续推进。"""
        if self._in_lead_mode:
            return await self._end_lead_turn_without_tool_calls(messages, steps)
        # 批次收口先看账面事实：活已经全做完只是没交付的，自动收账（场 65 的委派滞留 running 兜底），
        # 收完账走既有的安静收尾；账面已终态时这里是空操作，不影响交付路径
        self._maybe_auto_finish_delegations()
        if self._interaction_only:
            # 只回应互动的一批：回完就收尾，不代发停了没交付（不然别人蹲一下主播就念一遍），也不为原任务催促
            self._logger.info(f"回应互动后收尾（{steps} 步），任务状态原样留着")
            return False
        pending = self._goals.tracked_ids()
        # obtain 装好炉先走、回炉计时还没响，或主动挂了未到期的 maicraft:timer：到点会发 [计时] 叫醒模型。
        # 这时不调工具结束一轮和后台目标在跑一样是在等——不催、不挂起上报主播，也不代发成"停了没交付"
        cooking = self._furnace_waits.waiting()
        active_timers = self._wait_progress.active_timers()
        actionable = self._goal_ledger.actionable_goal_ids()
        if actionable or (not pending and not cooking and not active_timers and self._unfinished_todos()):
            return await self._continue_after_no_progress(
                messages, reminded, "仍有目标在等你回答或被暂停，或还有未完成待办"
            )
        if pending:
            # 让出等目标事件：记录此刻位置与目标动作基线，开始站桩监视（超限且无位移/步数进展才叫醒核对）
            await self._stand_for_goals(pending)
            self._logger.info(f"任务批次自然终止（{steps} 步），{len(pending)} 个后台目标在跑，静默让出")
        elif self._drawing_builder.in_progress() or self._drawing_builder.has_unconsumed_notice():
            # 图纸在后台生成（或刚完成、通知还没进对话）：完成/失败会以 [系统] 通知叫醒，
            # 不能判成"停了没交付"
            self._logger.info(f"任务批次自然终止（{steps} 步），图纸生成中，静默让出等通知")
        elif cooking:
            self._logger.info(f"任务批次自然终止（{steps} 步），{len(cooking)} 台炉子在烧、到点会叫醒，静默让出")
        elif active_timers:
            next_rem_s = active_timers[0].remaining_seconds(self._clock())
            self._logger.info(
                f"任务批次自然终止（{steps} 步），{len(active_timers)} 个活跃计时器等待中"
                f"（最近约 {next_rem_s:.0f}s 后到点），静默让出"
            )
        elif not self._task_reported and not self._delegations.finished_ids:
            # 这一批不在做哪件委派（交付后被计时到点、Mod 挂出的决策叫醒开的新任务，或没经委派的指令）：
            # 没有可结算的委派，安静收尾；代发"停了没交付"会把已经交付的那件改写成没交付
            self._task_finished = True
            self._logger.info(f"任务批次自然终止（{steps} 步），这一批不在做委派，安静收尾")
        elif not self._task_reported and not self._delivery_reminded:
            # 在做委派却没调交付就停：先提醒一次做完就交付、没做成就报卡住，让它自己把结果交出来；
            # 停下前那句只是它自己的说法，不转给主播（免得她照着说成做好了）
            self._delivery_reminded = True
            reminder = DELIVERY_REMINDER_WHILE_WAITING if self._open_question else DELIVERY_REMINDER
            messages.append({"role": "user", "content": reminder})
            self._logger.info(f"在做委派却没交付就停（{steps} 步），先提醒一次交付或报卡住")
            return True
        elif not self._task_reported and self._open_question:
            # 卡住时问主播的问题还没人答（这一批是计时、决策或连接恢复叫醒接着做的）：她眼里最有用的仍是
            # "等我拿主意"，重新挂回等定夺、账面回到 waiting_for_decision，不记成停了没交付——记成没交付她会
            # 以为那件事结束了，就不去回答那个问题。不再发上报：问题她已经收到过一次
            self._task_suspended = True
            self._open_question_reholds += 1
            self._delegations.hold(self._open_question)
            self._logger.info(
                f"任务批次自然终止（{steps} 步），卡住时问的问题还没人答，重新挂回等定夺"
                f"（第 {self._open_question_reholds} 次）"
            )
        elif not self._task_reported:
            # 提醒过还是没调 minecraft_report 就停了：做完只认交付，这里不替它交付成"任务完成"。
            # 主播那边收到"停了没交付"，不会对观众说做好了；任务照旧算结束，下条指令开新任务。
            # 模型停下前的最后一句只写进账面摘要（看板与下播核对查得到），不当交付结果发给主播
            last_words = content.strip()
            await self._emit_report("undelivered", UNDELIVERED_REPORT_MESSAGE)
            self._task_finished = True
            summary = "停了但没交付结果" + (f"；停下前最后一句：{last_words}" if last_words else "")
            self._delegations.finish("undelivered", summary=summary)
            self._logger.info(f"任务批次自然终止（{steps} 步），没交付结果，账面记停了没交付")
        return False

    def _maybe_auto_finish_delegations(self) -> None:
        """批内目标全部终态且待办清空时，给在途委派自动写终态（执行方零交付的账面兜底）。

        场 65 实证：执行方做完委派的活后可以不调 minecraft_report 交付，委派账面停在
        running，串行队列只认在途单终态投递下一件，后面的排队件永远送不出去。这里按
        账面事实兜底：本批目标全部终态、待办清空、没有在等的回炉计时，就把本批委派写
        成终态，摘要用目标回执的干巴原文。批级局限：一个委派拆多目标时自动终态是粗粒
        度兜底——批内任一目标没做成即整单 failed，精确语义仍以 LLM 的交付语为准。

        判定挂在批次收口（``_end_without_tool_calls`` 入口，模型停止参与之时）而非目标
        终态那一刻：目标刚收尾时不知道模型是否还要下达下一个目标，收口时点上的"全部终
        态"才是这一批真的做完了。目标里有 cancelled 的不自动收账：取消是执行方自己的
        决断，整单成败它最清楚，交给交付 / 报卡住 / 停了没交付的既有路径收场。LLM 的
        交付上报保留且幂等：账面已终态时 ``DelegationBook.finish`` 空清单即空操作，先
        于本兜底发生的交付照常写终态、发上报，晚到的交付不重复写、叙述通路照常。
        """
        if self._task_reported or self._task_suspended:
            return
        if self._goals.tracked_ids():
            return
        if self._unfinished_todos() or self._furnace_waits.waiting() or self._wait_progress.active_timers():
            return
        finished = self._delegations.finished_ids
        if not finished:
            return
        results = self._goal_ledger.recent_finished()
        if not results:
            return
        statuses = {str(entry.get("status")) for entry in results}
        if "cancelled" in statuses:
            return
        status = "succeeded" if statuses <= {_AUTO_FINISH_DONE_STATUS} else "failed"
        summary = "执行方未交付上报，按批内目标回执自动收账：" + "；".join(
            f"目标 {entry.get('goal_id')}（{entry.get('ability')}）{entry.get('status')}：{entry.get('summary')}"
            for entry in results
        )
        self._delegations.finish(status, summary=summary)
        self._logger.info(f"批内目标全部终态且无待办，本批 {len(finished)} 件委派自动记 {status}")

    async def _continue_after_no_progress(self, messages: List[Dict[str, Any]], reminded: bool, reason: str) -> bool:
        """先带着当前目标状态提示模型推进；仍不行动就挂起上报，等主播指令。"""
        if reminded:
            self._logger.warning(f"Minecraft 任务无新进展：{reason}")
            await self._suspend_with_report(f"模型未推进需要行动的任务：{reason}；已保留原目标和待办，等待继续指令")
            return False
        messages.append(
            {
                "role": "user",
                "content": "[任务尚需行动] "
                + reason
                + "。回答目标提出的问题、继续或取消被暂停的目标、推进下一项待办；确实无法推进时用 escalation 上报。\n"
                + json_text(
                    {"goals_needing_you": self._goal_ledger.notes_for(self._goal_ledger.actionable_goal_ids())}
                ),
            }
        )
        return True

    # ==================================================================
