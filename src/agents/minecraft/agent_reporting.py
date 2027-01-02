"""MinecraftAgent 的上报、系统提示词与游戏事件上报方法（混入类，由 MinecraftAgent 继承）。

方法由 MinecraftAgent 继承组装；跨簇共享的常量与模块函数
分别落在 config.py 与各簇模块，经模块导入引用。
"""

from __future__ import annotations
from src.agents.minecraft.agent_actions import issuing

from typing import Any, Dict, List, Literal, Mapping, Optional, Sequence, Tuple

from src.agents.minecraft.commentary_guard import GuardRejection
from src.agents.minecraft.context import (
    prune_sent_chat_supplements,
)
from src.agents.minecraft.lead_mode import (
    LEAD_MODE_PROMPT_SECTION,
)
from src.agents.minecraft.maicraft import (
    EVENTS,
    EXECUTE,
    GOAL,
    GoalRun,
    events_page_of,
    goal_run_of,
)
from src.agents.minecraft.player_interactions import (
    spar_interaction,
)
from src.agents.minecraft.public_chat_split import (
    _MAX_SEQUENCE_GOAL_DEPTH,
    _ability_short_name,
)
from src.agents.minecraft.tools import (
    LEGACY_SETTLE_REPORT_KINDS,
    REPORT_KIND_DELEGATION_DONE,
)
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.game import GameCommentaryRejectedPayload, GamePayload
from src.modules.events.payloads.game_chat import GameSelfChattedPayload
from src.modules.llm.context_meter import SECTION_SKILLS
from src.modules.tools.tasks import TASK_CANCELLED, TASK_SUCCEEDED

from .agent_chat_gate import _CHAT_SUBMITTED_ATTEMPT_TRIED

# 同一个问题没人答、接着做又挂回等定夺满这么多次后，计时到点不再叫醒续原任务，只等主播回答：
# 每次叫醒至少两次模型调用，模型每批都给自己挂计时的话会一直周期性空转
MAX_REHOLDS_PER_QUESTION = 2

# 已登记 sequence 目标的去重保留上限（防止回复与事件流两头重复提取同一 sequence 的公屏发言）
_MAX_ANNOUNCED_SEQUENCE_CHATS = 64
# 翻页读回被折叠 /attempts 证据时的安全页数上限
_MAX_FOLDED_ATTEMPTS_PAGES = 20


def _has_folded_attempts(result: Any) -> bool:
    """判断目标结果是否因体积过大而将 ``attempts`` 折叠进了 ``result.folded``（需要按路径读回）。"""
    if not isinstance(result, Mapping):
        return False
    attempts = result.get("attempts")
    if isinstance(attempts, list) and attempts:
        return False
    folded = result.get("folded")
    if not isinstance(folded, list):
        return False
    return any(isinstance(entry, Mapping) and entry.get("path") == "/attempts" for entry in folded)


def _extract_submitted_chats_from_steps(steps: Any, *, _depth: int = 0) -> List[str]:
    """兼容从带结构化步骤明细的 ``result.steps`` 提取已确认提交的普通公屏 chat 正文。"""
    if _depth > _MAX_SEQUENCE_GOAL_DEPTH or not isinstance(steps, list):
        return []
    found: List[str] = []
    for step in steps:
        if not isinstance(step, Mapping):
            continue
        ability = _ability_short_name(str(step.get("ability") or ""))
        step_result = step.get("result") if isinstance(step.get("result"), Mapping) else step
        if ability == "chat":
            details = step_result.get("details")
            if isinstance(details, Mapping) and details.get("submitted") is True and "to" not in details:
                message = str(details.get("message") or "").strip()
                if message and not message.startswith("/"):
                    found.append(message)
        elif ability == "sequence":
            found.extend(_extract_submitted_chats_from_steps(step_result.get("steps"), _depth=_depth + 1))
    return found


def _extract_sequence_self_chats(run: GoalRun, *, extra_attempts: Optional[Sequence[Any]] = None) -> List[str]:
    """从已结束的 ``sequence`` 目标结果提取实际已提交的普通游戏公屏发言（按执行先后）。

    只信任已实际执行并写入结果的提交事实，未执行到被中断的步骤不会进入 ``attempts``，绝不误记：
    - 主通道：MaiCraft ``ChatTask`` 仅在非命令普通公屏消息真正提交成功时写入
      ``{"tried": "提交聊天", "result": message}``，并由 ``GoalRunner.settle`` 合并进 ``sequence`` 的
      ``result.attempts``（命令记为「提交命令」，对生物说话不写此项，打字中途取消不写此项）；
    - 兼容通道：若未在 ``attempts`` 命中且结果带结构化 ``steps``，仅提取 ``submitted=True`` 且非私聊/非命令项。
    """
    if not run.finished or _ability_short_name(run.ability) != "sequence":
        return []
    result = run.result if isinstance(run.result, Mapping) else {}
    raw_attempts = extra_attempts if extra_attempts is not None else result.get("attempts")
    messages: List[str] = []
    if isinstance(raw_attempts, Sequence) and not isinstance(raw_attempts, (str, bytes)):
        for attempt in raw_attempts:
            if not isinstance(attempt, Mapping):
                continue
            if str(attempt.get("tried") or "").strip() != _CHAT_SUBMITTED_ATTEMPT_TRIED:
                continue
            message = str(attempt.get("result") or "").strip()
            if message and not message.startswith("/"):
                messages.append(message)
    if messages:
        return messages
    return _extract_submitted_chats_from_steps(result.get("steps"))


# 主播直发游戏公屏的确认等待：覆盖 Mod 侧 chat 任务的逐字打字与提交（确认窗约 5 秒），
# 超出即按"没等到结果"收场——发送与否由发起方决定，不自动重发
_CHAT_CONFIRM_WAIT_MS = 12_000


class ReportingMixin:
    """MinecraftAgent 的上报、系统提示词与游戏事件上报方法。"""

    # 上报
    # ==================================================================

    def _set_open_question(self, question: str) -> None:
        """换上（或清掉）在等主播回答的问题：挂回等定夺的次数跟着清零，新问题重新算。"""
        self._open_question = question
        self._open_question_reholds = 0

    def _only_waiting_for_answer(self) -> bool:
        """同一个问题没人答、已挂回等定夺满上限：这时计时到点不再续原任务，只等主播回答。"""
        return (
            self._task_run_state.suspended
            and bool(self._open_question)
            and self._open_question_reholds >= MAX_REHOLDS_PER_QUESTION
        )

    async def _suspend_with_report(self, reason: str) -> None:
        """角色已停止自动行动：主动上报待定夺，并保留原委派。"""
        self._task_run_state.suspended = True
        self._set_open_question(reason)
        self._delegations.hold(reason)
        await self._emit_report("escalation", reason)

    def _pending_legacy_delegations(self) -> List[Dict[str, Any]]:
        """汇总当前可由游戏侧按编号自行结掉的遗留委派（去重保序，排除已终态与在手追踪项）。

        合并框架任务记录表、GameWork 持久化中断清单与待办恢复清单三处来源：
        主控态包含切入主控前搁下的委派与跨场恢复项；非主控态仅包含带中断标记的跨场遗留项，
        不触碰主播在非主控态正常排队的待办。
        """
        seen: set[str] = set()
        tracked = set(self._delegations.tracked_ids())
        items: List[Dict[str, Any]] = []

        def _add(raw: Mapping[str, Any]) -> None:
            task_id = str(raw.get("task_id") or "").strip()
            if not task_id or task_id in seen or task_id in tracked:
                return
            if self._delegations.settled_status(task_id) is not None:
                return
            seen.add(task_id)
            raw_progress = raw.get("progress")
            progress = list(raw_progress) if isinstance(raw_progress, list) else []
            items.append(
                {
                    "task_id": task_id,
                    "instruction": str(raw.get("instruction") or ""),
                    "status": str(raw.get("status") or ""),
                    "progress": progress,
                    "shelved_progress": str(raw.get("shelved_progress") or ""),
                }
            )

        for entry in self._delegations.pending_delegations(include_shelved=self._in_lead_mode):
            _add(entry)
        for entry in self._work.interrupted_records():
            _add(entry)
        for entry in self._work.board():
            if not isinstance(entry, Mapping):
                continue
            snapshot = entry.get("snapshot") if isinstance(entry.get("snapshot"), Mapping) else {}
            is_interrupted = bool(snapshot.get("interrupted")) or str(entry.get("status") or "") == "interrupted"
            if not self._in_lead_mode and not is_interrupted:
                continue
            _add(
                {
                    "task_id": entry.get("task_id"),
                    "instruction": snapshot.get("instruction", ""),
                    "status": entry.get("status", ""),
                    "progress": snapshot.get("game_progress_notes", []),
                    "shelved_progress": snapshot.get("shelved_progress", ""),
                }
            )
        return items

    async def _settle_legacy_delegation_report(self, kind: str, task_id: str, content: str) -> Dict[str, Any]:
        """按编号自行结掉待处理清单里的遗留委派：写委派记录终态、同步清理持久化中断清单。

        仅更新委派记录与本地持久化状态，不发射 game.report，也不结束当前批次推进。
        """
        clean_kind = (kind or "").strip()
        clean_id = (task_id or "").strip()
        clean_note = (content or "").strip()
        if clean_kind not in LEGACY_SETTLE_REPORT_KINDS:
            return {"success": False, "error": f"不支持的遗留委派结单类型: {clean_kind!r}", "kind": clean_kind}
        if not clean_id:
            return {
                "success": False,
                "error": f"{clean_kind} 需要 task_id（填写待处理清单里的遗留委派编号）",
                "kind": clean_kind,
            }
        if not clean_note:
            return {
                "success": False,
                "error": "结单需要 content 说明（简短写清已完成或不再需要的原因）",
                "kind": clean_kind,
            }

        target_status = TASK_SUCCEEDED if clean_kind == REPORT_KIND_DELEGATION_DONE else TASK_CANCELLED
        inspection = self._delegations.inspect_settle_target(clean_id)
        if not inspection["eligible"]:
            reason = inspection["reason"]
            if reason == "already_terminal":
                prev = inspection.get("status") or "终态"
                return {
                    "success": False,
                    "error": f"委派 {clean_id} 已终态（{prev}），无需重复结单",
                    "kind": clean_kind,
                    "task_id": clean_id,
                }
            if reason == "provider_goal":
                return {
                    "success": False,
                    "error": f"编号 {clean_id} 是游戏内子目标，不是遗留委派；子目标请用 maicraft_goal 管理",
                    "kind": clean_kind,
                    "task_id": clean_id,
                }
            if reason == "wrong_executor":
                return {
                    "success": False,
                    "error": f"编号 {clean_id} 不属于当前游戏 Agent 的委派，无法结单",
                    "kind": clean_kind,
                    "task_id": clean_id,
                }
            if reason == "in_hand":
                msg = (
                    f"委派 {clean_id} 处于在途执行态，主控态不能按遗留委派结单"
                    if self._in_lead_mode
                    else f"委派 {clean_id} 是当前在手执行的委派，请直接用 minecraft_report(kind=delivery) 交付，或用 kind=escalation 上报困难"
                )
                return {"success": False, "error": msg, "kind": clean_kind, "task_id": clean_id}

        in_records = bool(inspection.get("in_records"))
        is_interrupted_record = bool(inspection.get("interrupted"))
        if in_records and not self._in_lead_mode and not is_interrupted_record:
            return {
                "success": False,
                "error": f"委派 {clean_id} 当前由主播待办队列管理，非主控态不按遗留委派结单",
                "kind": clean_kind,
                "task_id": clean_id,
            }

        in_interrupted = any(item.get("task_id") == clean_id for item in self._work.interrupted_records())
        in_board = False
        for entry in self._work.board():
            if not isinstance(entry, Mapping) or entry.get("task_id") != clean_id:
                continue
            snapshot = entry.get("snapshot") if isinstance(entry.get("snapshot"), Mapping) else {}
            if (
                self._in_lead_mode
                or bool(snapshot.get("interrupted"))
                or str(entry.get("status") or "") == "interrupted"
            ):
                in_board = True
                break
        if not (in_records or in_interrupted or in_board):
            return {
                "success": False,
                "error": f"待处理遗留委派清单里找不到编号 {clean_id}（可能不存在或已结单）",
                "kind": clean_kind,
                "task_id": clean_id,
            }

        action_label = "游戏侧自行确认已完成" if target_status == TASK_SUCCEEDED else "游戏侧自行确认不再需要"
        summary = f"{action_label}：{clean_note}"
        settled = self._delegations.settle_pending(clean_id, target_status, summary=summary)
        if not settled:
            return {
                "success": False,
                "error": f"委派 {clean_id} 未能写入终态（可能刚被其他路径结单或状态已变化）",
                "kind": clean_kind,
                "task_id": clean_id,
            }
        # 同步清理持久化待办恢复清单与中断清单并立刻刷盘，避免重启或下一场开播恢复成僵尸待办
        self._work.clear_delegation(clean_id)
        flushed = await self._work.flush()
        if not flushed:
            self._logger.warning(f"遗留委派 {clean_id} 已在内存结单，但持久化清理尚未落盘（error={self._work.error}）")
        remaining = [item["task_id"] for item in self._pending_legacy_delegations()]
        self._logger.info(
            f"MinecraftAgent 自行结掉遗留委派（task_id={clean_id}, status={target_status}, "
            f"in_lead={self._in_lead_mode}, remaining={len(remaining)}）：{clean_note[:80]}"
        )
        result: Dict[str, Any] = {
            "success": True,
            "settled": True,
            "kind": clean_kind,
            "task_id": clean_id,
            "status": target_status,
            "remaining_task_ids": remaining,
        }
        if not flushed:
            result["persistence_warning"] = "内存与委派记录已更新，但本地工作表清理尚未落盘"
        return result

    async def _handle_report(self, kind: str, content: str, scene: str, *, task_id: str = "") -> Optional[str]:
        """minecraft_report：交付门禁通过后发射 game.report；遗留委派按编号自行结单。返回拒绝原因；None = 受理。"""
        clean_kind = (kind or "").strip()
        clean_task_id = (task_id or "").strip()
        if clean_kind in LEGACY_SETTLE_REPORT_KINDS:
            outcome = await self._settle_legacy_delegation_report(clean_kind, clean_task_id, content)
            return None if outcome.get("success") else str(outcome.get("error") or "遗留委派结单失败")
        if self._in_lead_mode:
            # 主控态下无遗留委派时隐藏 minecraft_report，若模型编名直调 delivery/escalation 在此兜底拒收并引导改用 framework_commentary
            return (
                "当前处于游戏自主主控态，无需使用 minecraft_report 交付或请示；"
                "要把值得分享的现场进展或转折告诉观众，请调用 framework_commentary。"
            )
        if clean_task_id:
            return (
                "delivery / escalation 不接受 task_id；"
                "按编号结掉遗留委派请改用 kind=delegation_done 或 kind=delegation_cancel"
            )
        if self._interaction_only:
            return (
                "这一轮只是回应别的玩家冲你做的动作，不是一件要交付的活：不交付也不上报，直播间那边已经知道了；"
                "回完动作就结束这一轮（不调工具），要说话用 chat"
            )
        # 收手与重接可以在工具调度等待期间完成，按原轮次核对，禁止替另一件交付。
        current = issuing.get()
        if current and current[:2] != (self._release_epoch, self._work.execution):
            return "本次执行已结束，不能提交交付"
        if kind == "delivery" and self._drawing_builder.in_progress():
            return "本件图纸仍在生成，等设计提交结果或先上报困难"
        requests = [r for r in self._work.selected(self._work.work) if r["role"] != "interaction"]
        if kind == "delivery" and any(r["status"] == "pending" for r in requests):
            return "本件动作的效果仍待核实，请先查看现场或说明困难"
        running = [r["goal_id"] for r in requests if r["status"] == "active"]
        if kind == "delivery" and running:
            return (
                f"还有 {len(running)} 个目标在跑（{', '.join(str(goal_id) for goal_id in running)}），不能交付——"
                "等它们结束、取消它们，或改用 escalation 说明情况"
            )
        # 发布通知之前封住本轮并写入受理决定，保留结单前的原委派号。
        delegation_ids = self._delegations.finished_ids
        self._task_run_state.reported = True
        self._task_run_state.finished = kind == "delivery"
        self._task_run_state.suspended = kind == "escalation"
        if kind == "delivery":
            # 交付了：撤下本单问题，独立计时继续等实际到点
            self._set_open_question("")
            self._delegations.finish("succeeded", summary=f"{kind}: {content}")
            # 保留已提交互动的观察关系，旧协程不能再借已交付工作发起新动作。
            self._work.close_work(self._work.work)
            self._work.take("", "")
        else:
            # 报卡住：这次问的就是在等主播回答的问题（叫醒后遇到新卡点再报，就换成新的问题）
            self._set_open_question(f"{kind}: {content}")
            self._delegations.hold(self._open_question)
        await self._emit_game_event("report", content, scene=scene, report_kind=kind, delegation_ids=delegation_ids)
        return None

    # ==================================================================
    # 系统提示词
    # ==================================================================

    def _system_message(self) -> Dict[str, Any]:
        """任务历史开头的系统消息；附技能目录时带计量标注，上下文面板据此把它记入技能段。"""
        catalog = self._skill_support.catalog_section()
        message: Dict[str, Any] = {
            "role": "system",
            "content": self._system_prompt()
            + "\n\n近期记录之外的经历可用 minecraft_context_recall 按关键词或编号查阅。带省略标记的清单只展示部分内容。"
            + catalog,
        }
        if catalog:
            message["context_parts"] = [{"section": SECTION_SKILLS, "name": "技能目录", "text": catalog}]
        return message

    def _system_prompt(self) -> str:
        """系统提示词：渲染 prompt_manager 模板（无则用内建兜底）；游戏主控态附加自主领航段。"""
        base_prompt = ""
        if self._prompt is not None:
            try:
                base_prompt = self._prompt.render("amaidesu_minecraft_agent")
            except Exception as exc:  # noqa: BLE001 - 渲染失败降级内建
                self._logger.warning(f"MinecraftAgent 提示词渲染失败，降级内建: {type(exc).__name__}: {exc}")
        if not base_prompt:
            # 模板不可用时仍要守住的底线：工具怎么用、什么才算交付、卡住怎么办、不走捷径。
            base_prompt = (
                "你是 Minecraft 世界中的 AI 玩家，用工具玩 Minecraft。"
                "maicraft_observe 看自己与周围，maicraft_lookup 查能力，maicraft_execute 下达目标，"
                "maicraft_goal 查看、回答、暂停、继续或取消目标。你自己同一时间只做一件事（body_language 和游戏公屏说话的 chat 是插一下，不替换手上的目标）；需要动手的目标在后台推进，"
                "它结束、提问或被暂停时会有通知送到；没有可做的事就结束这一轮（不调工具），等通知。"
                "复杂任务用 minecraft_todo 维护阶段。本次目标要的结果真的达成才交付，用 minecraft_report(kind=delivery)；"
                "拿别的顶替或只做一半不算，附带原话与本次目标冲突时听本次目标。"
                "卡住时读清失败原因、对症改一处、再换实质不同的办法；至少试过两种办法再用 "
                "minecraft_report(kind=escalation) 上报，写清试过什么，然后停止。"
                "像生存玩家一样玩：不用 /tp、/give 这类管理员命令，也不用创造模式专属的物品和方块走捷径。"
            )
        if self._in_lead_mode:
            return base_prompt + LEAD_MODE_PROMPT_SECTION
        return base_prompt

    # ==================================================================
    # 事件上报（GamePayload(game="minecraft")）
    # ==================================================================

    def _take_self_chats(self, run: GoalRun, *, extra_attempts: Optional[Sequence[Any]] = None) -> List[str]:
        """从已结束的目标提取本方实际发出的普通游戏公屏句列表（兼容直接 chat 与 sequence 内嵌 chat，按 goal_id 去重）。"""
        if not run.finished:
            return []
        short = _ability_short_name(run.ability)
        if short == "chat":
            message = self._self_chats.take(run)
            return [message] if message else []
        if short != "sequence":
            return []
        if run.goal_id in self._seen_sequence_chat_goals:
            return []
        # 同步回执里若 attempts 被折叠进 folded，暂不提前标已处理，留给异步 _emit_self_chat 翻页取回后再登记
        if extra_attempts is None and _has_folded_attempts(run.result):
            return []
        messages = _extract_sequence_self_chats(run, extra_attempts=extra_attempts)
        self._seen_sequence_chat_goals[run.goal_id] = None
        while len(self._seen_sequence_chat_goals) > _MAX_ANNOUNCED_SEQUENCE_CHATS:
            self._seen_sequence_chat_goals.pop(next(iter(self._seen_sequence_chat_goals)))
        return messages

    async def _read_folded_attempts(self, goal_id: int) -> List[Any]:
        """当 sequence 结束结果的 ``attempts`` 因超长被折叠进 ``result.folded`` 时，按路径翻页读回全部尝试记录。"""
        collected: List[Any] = []
        offset = 0
        for _ in range(_MAX_FOLDED_ATTEMPTS_PAGES):
            reply = await self._call_maicraft(
                GOAL,
                {"operation": "get", "goal_id": goal_id, "path": "/attempts", "offset": offset},
            )
            if not reply.ok:
                self._logger.warning(
                    f"读取 sequence 目标 {goal_id} 被折叠的 /attempts 失败：{reply.error_code} {reply.error_message}"
                )
                break
            value = reply.data.get("value")
            if isinstance(value, list):
                collected.extend(value)
            next_offset = reply.data.get("next_offset")
            if not isinstance(next_offset, int) or isinstance(next_offset, bool) or next_offset <= offset:
                break
            offset = next_offset
        return collected

    async def _emit_self_chat(self, run: GoalRun) -> None:
        """游戏公屏说话目标（含 sequence 内嵌 chat 步骤）结束且已交出：逐条登记并广播给存储、对话窗与主播时间线。"""
        extra_attempts: Optional[List[Any]] = None
        if (
            run.finished
            and _ability_short_name(run.ability) == "sequence"
            and run.goal_id not in self._seen_sequence_chat_goals
            and _has_folded_attempts(run.result)
        ):
            extra_attempts = await self._read_folded_attempts(run.goal_id)
        for message in self._take_self_chats(run, extra_attempts=extra_attempts):
            await self._send_self_chat(message)

    def _queue_self_chats_from_reply(self, run: GoalRun) -> None:
        """在同步回复吸收阶段收集已结束目标的公屏发言；若 sequence 的 /attempts 被折叠，排队留待异步读回。"""
        if (
            run.finished
            and _ability_short_name(run.ability) == "sequence"
            and run.goal_id not in self._seen_sequence_chat_goals
            and _has_folded_attempts(run.result)
        ):
            self._pending_folded_self_chat_runs.append(run)
            return
        for message in self._take_self_chats(run):
            self._pending_self_chats.append(message)

    async def _flush_self_chats(self) -> None:
        """把回复登记时排下的游戏公屏说话发出去（含需异步读回折叠 /attempts 的已结束 sequence）。"""
        while self._pending_folded_self_chat_runs:
            await self._emit_self_chat(self._pending_folded_self_chat_runs.pop(0))
        while self._pending_self_chats:
            await self._send_self_chat(self._pending_self_chats.pop(0))

    async def _send_self_chat(self, message: str, *, from_streamer: bool = False) -> None:
        # 纯游戏公屏回话类的补充指令在原话发出后即已完成，从固定层摘掉免得一直占在指令清单里
        self._task_instructions[:] = prune_sent_chat_supplements(self._task_instructions, message)
        text = message.strip()
        # 己方游戏公屏发出一律同步写入近期双向对话窗与本场短期记忆，避免后续历史移出或状态刷新时忘掉自己回过话；
        # 记入 _recorded_self_chats 供 _on_self_chatted 判重，无论是否来自主播直发都不会在回调里二次写入；
        # 游戏 Agent 自己经 maicraft:chat 发出时额外记入 _own_emitted_chats，供 _on_self_chatted 过滤回声防自唤醒。
        if text:
            now_tick_ms = self._clock_ms()
            self._chat_gate.record_self_chat(text, now_ms=now_tick_ms)
            self._short_term_memory.record_self_chat(text, timestamp_ms=now_tick_ms)
            # 游戏公屏发出一句话即是对外发言：记下时刻供防空转判定（含主播直发与目标完成回放）
            self._lead_idle_state.note_speech(now_tick_ms)
            if from_streamer:
                # 主播经 minecraft_chat_send 直发游戏公屏不走 _handle_maicraft_tool_call，在此同步刷亮互动同伴窗
                self._note_chat_partners_for_messages((text,))
            if self._event_bus is not None:
                self._recorded_self_chats.append(text)
        if text and not from_streamer:
            self._own_emitted_chats.append(text)
        if self._event_bus is None:
            return
        save_id, save_name = self._world.save_fields()
        await self.emit_event(
            CoreEvents.GAME_SELF_CHATTED,
            GameSelfChattedPayload(game="minecraft", message=message, save_id=save_id, save_name=save_name),
        )

    async def _send_streamer_chat(self, text: str, reply_player: str = "") -> Dict[str, Any]:
        """minecraft_chat_send 的执行器：主播直发游戏公屏，不经本 Agent 的 ReAct 决策循环。

        与她自己说话共用同一条执行路径（``maicraft_execute`` 的 chat 能力，只执行动作、
        推理循环不参与）与同一落库口径：确认交出去后发 GAME_SELF_CHATTED，存储记进
        游戏公屏（direction=streamer），主播下一轮上下文看得到自己说过什么。
        游戏侧没有回报交出去（没结束、被取消、打成了对某人的私聊）一律报错误，
        不当作已发送；以 ``/`` 开头是游戏命令，这个工具只发文本，直接拒绝。

        ``execute`` 是下达即回（返回时目标多半还在逐字打字），这里用事件流按目标编号
        长轮询等它结束，再按结束时的结果判断那句话交出去没有——不等就判，刚下达的
        目标永远不满足"已结束"，会把发出去的话误报成失败、招来同一句话的重发。
        """
        message = text.strip()
        if not message:
            return {"success": False, "error": "chat_send 需要 text 字符串"}
        if message.startswith("/"):
            return {"success": False, "error": "chat_send 只发游戏公屏文本，不执行游戏命令"}
        if reply_player:
            account = self._chat_gate.current_account(reply_player)
            if not account:
                return {"success": False, "error": "未能核实这个账号近期在服，未发出。可查看游戏现场或核对发言来源。"}
            message = f"{account}，{message}"
        reply = await self._submit_action(
            EXECUTE,
            {"goal": {"ability": "chat", "parameters": {"message": message}}},
            source="minecraft-host",
            role="interaction",
        )
        if not reply.ok:
            return {"success": False, "error": f"游戏没有受理发送：{reply.error_message}"}
        run = goal_run_of(reply.data)
        if run is None:
            return {"success": False, "error": "发送未确认：游戏没有返回目标编号"}
        if not run.finished:
            # 逐字打字目标仍在运行：经事件流按编号长轮询等其结束再核对提交结果；当场结束则无需轮询
            run = await self._await_goal_finished(run.goal_id)
        if run is None:
            # 确认窗内没等到结束不等于没发出去（提交可能在收场后才落地）；如实说不确定，
            # 让发起方决定要不要再发——赌"没发出去"自动重发会造出游戏公屏重复句。
            return {"success": False, "error": "发送未确认：等待期内游戏没有回报这句话的结果"}
        details = (run.result or {}).get("details") if isinstance(run.result, dict) else None
        submitted = isinstance(details, dict) and details.get("submitted") is True and "to" not in details
        if not submitted:
            return {"success": False, "error": "发送未确认：游戏侧没有回报这句话已交出去"}
        await self._publish_streamer_chat(run)
        return {"success": True, "message": message}

    async def _publish_streamer_chat(self, run: GoalRun) -> None:
        # 可能先由核实循环看到完成，也可能先收到主动查询结果，按同一次发言只登记一次。
        if message := self._self_chats.take(run):
            await self._send_self_chat(message, from_streamer=True)

    async def _await_goal_finished(self, goal_id: int, wait_ms: int = _CHAT_CONFIRM_WAIT_MS) -> Optional[GoalRun]:
        """等一个刚下达的目标结束：事件流按编号过滤长轮询，超时前查一次目标本体兜底。

        每页事件只认这个编号的 finished，见到就查目标拿完整结果（事件行只有状态，
        结果细节在目标里）。事件可能被挤出最近一页（首次读取只给最近几条），超时前
        无论等到没有都查一次目标本体——已结束时它就是结果，没结束才按超时收场。
        等待期挂起、Mod 断连都按超时同款收场——发送判定交回调用方。
        """
        play = self._work.play
        deadline = self._clock() + wait_ms / 1000  # 时钟是秒，等待参数是毫秒
        after_cursor = 0
        while self._clock() < deadline:
            # Mod 侧 wait_ms 校验只收整数，时钟是浮点秒，换算后必须取整否则长轮询每次被拒
            remaining_ms = int(max(deadline - self._clock(), 0) * 1000)
            reply = await self._call_maicraft(
                EVENTS, {"topic": "self", "goal_id": goal_id, "after_cursor": after_cursor, "wait_ms": remaining_ms}
            )
            if not reply.ok:
                break
            page = events_page_of(reply.data)
            if page is None:
                break
            after_cursor = page.cursor
            if any(
                str(event.get("kind") or "") == "finished" and event.get("goal_id") == goal_id for event in page.events
            ):
                break
        final = await self._call_maicraft(GOAL, {"operation": "get", "goal_id": goal_id, "play_id": play})
        if final.ok:
            run = goal_run_of(final.data)
            if run is not None and run.finished and play == self._work.play:
                self._work.merge(run.data)
                self._work.acknowledge({key: value for key, value in self._work.notices().items() if value == run.data})
                return run
        return None

    async def _emit_spar_interaction(self, run: GoalRun) -> None:
        """切磋收手：按结果里 Mod 认出的对手（旧版 Mod 退回下令时点的名字）发一条玩家互动，只给存储登记，主播不订阅。"""
        named = self._spar_opponents.pop(run.goal_id)
        if self._event_bus is None:
            return
        save_id, save_name = self._world.save_fields()
        # 收手 -> 认对手（结果里的 UUID 优先）-> 记谁赢、各打中几下；按观察编号点的对手也靠结果认出
        interaction = spar_interaction(
            run, named, save_id=save_id, save_name=save_name, online_mode=self._world.online_mode
        )
        if interaction is not None:
            await self.emit_event(CoreEvents.GAME_PLAYER_INTERACTED, interaction)

    async def _emit_game_event(
        self,
        event_type: Literal["milestone", "report", "attention_required", "error", "suspend_no_progress"],
        message: str,
        *,
        scene: str = "",
        report_kind: Optional[Literal["delivery", "escalation", "undelivered"]] = None,
        is_failure: bool = False,
        already_resolved: bool = False,
        include_body_events: bool = True,
        delegation_ids: Tuple[str, ...] = (),
    ) -> None:
        """emit game.* 事件；叙事面事件带上本批任务期间的身体事件，主播据此讲"做着做着遇到了什么"。

        ``include_body_events`` 为假时不带（叫停回执只讲叫停的结果，带上会让她把路上的事再讲一遍）。
        """
        if self._event_bus is None:
            return
        body_events: List[Dict[str, Any]] = []
        if include_body_events and event_type in ("report", "attention_required"):
            body_events = [dict(item) for item in self._batch_body_events]
        # 事件发生时所在的存档由本 Agent 自己填（旧版 Mod 与不明时为空串）
        save_id, save_name = self._world.save_fields()
        payload = GamePayload(
            game="minecraft",
            event_type=event_type,
            message=message,
            scene=scene,
            save_id=save_id,
            save_name=save_name,
            report_kind=report_kind,
            is_failure=is_failure,
            already_resolved=already_resolved,
            body_events=body_events,
            delegation_ids=list(delegation_ids),
        )
        if event_type == "report":
            self._mc_state.add_report(report_kind or "", message, scene)
            await self.emit_event(CoreEvents.GAME_REPORT, payload)
        elif event_type == "attention_required":
            await self.emit_event(CoreEvents.GAME_ATTENTION_REQUIRED, payload)
        elif event_type == "milestone":
            await self.emit_event(CoreEvents.GAME_MILESTONE, payload)
        elif event_type == "no_progress":
            await self.emit_event(CoreEvents.GAME_SUSPEND_NO_PROGRESS, payload)
        else:
            await self.emit_event(CoreEvents.GAME_ERROR, payload)

    async def _emit_report(
        self, kind: Literal["delivery", "escalation", "undelivered"], message: str, *, scene: str = ""
    ) -> None:
        # 上报带上这一批在做的委派任务号：主播侧按它对上手头那件，对不上的不改写
        await self._emit_game_event(
            "report", message, scene=scene, report_kind=kind, delegation_ids=self._delegations.finished_ids
        )

    async def emit_attention_required(self, message: str, *, scene: str = "") -> None:
        await self._emit_game_event("attention_required", message, scene=scene)

    async def emit_error(self, message: str, *, scene: str = "") -> None:
        await self._emit_game_event("error", message, scene=scene)

    async def _emit_commentary_guard_rejected(self, rejection: GuardRejection, *, round_id: str = "") -> None:
        """发布解说前提守卫拒回观测事件（纯复盘统计旁路，失败仅记告警不阻断推理循环）。"""
        if self._event_bus is None:
            return
        payload = GameCommentaryRejectedPayload(
            game="minecraft",
            condition=rejection.condition,
            blocking_goal_ids=list(rejection.blocking_goal_ids),
            window_ms=rejection.window_ms,
            reason=rejection.message,
            round_id=round_id,
        )
        try:
            await self.emit_event(CoreEvents.GAME_COMMENTARY_REJECTED, payload)
        except Exception as exc:  # noqa: BLE001 - 观测旁路失败不影响主循环
            self._logger.warning(
                f"发布 {CoreEvents.GAME_COMMENTARY_REJECTED} 事件失败"
                f"（condition={rejection.condition}, goals={list(rejection.blocking_goal_ids)}）: {exc}",
                exc=True,
            )

    # ==================================================================
