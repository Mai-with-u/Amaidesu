"""MinecraftAgent 的动态主从协议方法：游戏自主领航模式（混入类，由 MinecraftAgent 继承）。

方法由 MinecraftAgent 继承组装；跨簇共享的常量与模块函数
分别落在 config.py 与各簇模块，经模块导入引用。
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Mapping, Optional, Sequence

from src.agents.minecraft.context import (
    FACTS_KEY,
    INSTRUCTION_KEY,
    STATE_KEY,
)
from src.agents.minecraft.lead_mode import (
    SILENCE_NUDGE_PREFIX,
    WRAPUP_CANCELLED_NOTICE_PREFIX,
    WRAPUP_NOTICE_PREFIX,
    clean_segment_notes,
    format_lead_handover_brief,
    format_rundown_nudge_notice,
    format_rundown_update_notice,
    format_silence_nudge_notice,
    format_suggestion_message,
    format_wrapup_notice,
)
from src.agents.minecraft.maicraft import (
    OBSERVE,
)
from src.agents.minecraft.state import MinecraftInstruction
from src.agents.minecraft.stop_receipt import stop_goal_label
from src.modules.agents.lead import (
    LeadHandoverContext,
    LeadReadiness,
    LeadReadinessItem,
)

from .agent_react import _FAULT_FATAL_MODEL, _FAULT_STUCK


class LeadMixin:
    """MinecraftAgent 的动态主从协议方法：游戏自主领航模式。"""

    # ==================================================================
    # 动态主从协议（游戏自主领航模式）
    # ==================================================================

    @property
    def in_lead_mode(self) -> bool:
        """当前是否处于游戏自主主控态（只读只读观察者）。"""
        return self._in_lead_mode

    def _llm_available_for_lead(self) -> bool:
        """LLM 是否可用于自主领航：已注入、未遇致命模型故障且不在连续失败冷却期内。"""
        if self._llm is None:
            return False
        if self._body_fault in (_FAULT_FATAL_MODEL, _FAULT_STUCK):
            return False
        if self._lead_llm_unavailable_until > 0.0 and self._clock() < self._lead_llm_unavailable_until:
            return False
        return True

    def can_take_lead(self) -> bool:
        """当前运行态是否具备自主领航条件（单一事实源：委托 ``lead_readiness().ready``）。"""
        return self.lead_readiness().ready

    def lead_readiness(self) -> LeadReadiness:
        """返回自主领航就绪明细：开播、游戏连接、游戏工具、LLM 四项，顺序即判定顺序。

        只读内存标志位（``_live_active`` / MCP 客户端连接标志 / provider 工具名单 /
        LLM 熔断状态），无 IO/网络调用，可安全用于高频巡检与主从快照。
        state 三态：未开播 = pending_live（正常待命，非故障）；开播后其余项有未通过
        = fault（reason 取第一条未通过项）；全部通过 = ready。
        """
        items = [
            LeadReadinessItem(label="开播", ok=self._live_active),
            LeadReadinessItem(label="游戏连接", ok=self._maicraft_ready()),
            LeadReadinessItem(label="游戏工具", ok=self._has_maicraft_tools()),
            LeadReadinessItem(label="LLM 可用", ok=self._llm_available_for_lead()),
        ]
        if not items[0].ok:
            return LeadReadiness(ready=False, state="pending_live", reason="未开播，开播后可接管", items=items)
        fault_reasons = {
            "游戏连接": "游戏连接未建立",
            "游戏工具": "游戏工具不可用",
            "LLM 可用": "LLM 暂不可用",
        }
        for item in items[1:]:
            if not item.ok:
                return LeadReadiness(ready=False, state="fault", reason=fault_reasons[item.label], items=items)
        return LeadReadiness(ready=True, state="ready", reason="", items=items)

    async def _verify_world_presence_for_lead(self) -> bool:
        """接管主控前确认角色已进入世界：observe 自查一次，不在世界、连接不可用或回答读不懂一律视为未就绪。

        就绪判据（can_take_lead）只验连接层——断连恢复后连接先于角色回世界就绪，过早接管会让自主循环
        整段吃「角色不在世界里」报错。探测复用宿主读取通道（不进模型的工具记录）；角色不在世界时 Mod
        不做任何现场扫描即回答 not_in_world，探测代价可忽略。失败交由周期巡检按现有节奏重试。
        """
        reply = await self._call_maicraft(OBSERVE, {"what": "self"})
        if reply.ok:
            return True
        self._logger.info(
            f"接管主控前探测角色未就绪（error_code={reply.error_code or '未知'}），本轮不接管，等待巡检重试"
        )
        return False

    def _reset_lead_idle_state(self) -> None:
        """清零主控态防空转与有界休眠状态（收到外部事件、开局或退出主控时调用）。"""
        self._lead_empty_turns = 0
        self._lead_idle_waiting = False
        self._lead_idle_wakeup_at = None

    async def enter_lead(self, context: LeadHandoverContext) -> bool:
        """接管游戏主控权：校验就绪态 -> 幂等处理 -> 置位主控并投递 [主控交接简报] 唤醒自主循环。

        注意：最后置位 ``_wake_event`` 之后不做额外 ``await``，确保 ``LeadCoordinator`` 在
        ``enter_lead`` 返回后立即同步落位 ``mode="game"`` 与 ``active_lead_agent``，避免
        工作协程抢先构造工具列表时尚未看到 ``framework_commentary``。
        """
        if not self.can_take_lead():
            self._logger.info("MinecraftAgent 当前不具备自主领航条件，拒绝 enter_lead")
            return False
        normalized_context = context.model_copy(update={"segment_notes": clean_segment_notes(context.segment_notes)})
        if self._in_lead_mode:
            # 幂等：已在主控态只更新交接上下文（单一事实源含备注与结束态），不重复重置历史或重复开批
            self._lead_handover_context = normalized_context
            self._logger.debug("MinecraftAgent 已处于游戏主控态，enter_lead 幂等返回 True")
            return True

        # 首次接管前确认角色已进入世界：连接就绪不等于角色回世界（断连恢复窗口角色可能还在重生/存档外）
        if not await self._verify_world_presence_for_lead():
            return False

        # 切入主控前推进收手纪元、终止残留合批定时器并清理旧门控待发/旁听窗口，让自主循环以干净开局启动
        await self._cancel_chat_flush_task(await_done=True)
        self._chat_gate.clear_pending_windows()
        self._player_alias_cache_at = None
        self._pending_chat_texts.clear()
        self._pending_chat_players.clear()
        self._pending_chat_senders.clear()
        self._pending_place_flash = None
        self._pending_intent_texts.clear()
        self._commitment_ledger_cache.clear()
        self._shown_commitment_ledger.clear()
        self._commitment_ledger_dirty = False
        self._clear_known_places_state()
        self._wait_progress.clear_timers()
        self._release_epoch += 1
        self._wake_queue.clear()
        self._spoken_echo_buffer.clear()
        self._pending_silence_nudge_commentary = False
        self._reset_silence_nudge_streak()
        self._in_lead_mode = True
        self._lead_handover_context = normalized_context
        self._solo_pacing.enter_lead()
        self._lead_llm_consecutive_failures = 0
        self._lead_unavailable_notified = False
        self._reset_lead_idle_state()
        self._set_open_question("")
        self._task_finished = True
        self._task_suspended = False
        self._pending_handover_summary = ""

        fallback_save = self._world.save_fields()[1]
        brief = format_lead_handover_brief(
            normalized_context,
            fallback_save_name=fallback_save,
        )
        self._wake_queue.push_instruction("", brief)
        self._wake_event.set()
        self._logger.info(
            f"MinecraftAgent 进入游戏自主主控态（segment={context.segment_title or '未命名'}, reason={context.reason or '未标注'}）"
        )
        return True

    async def yield_lead(self, *, reason: str = "") -> str:
        """交出游戏主控权：提取客观收尾摘要 -> 退出主控态 -> 取消在跑图纸与目标 -> 清空临时缓冲回空闲态。"""
        if not self._in_lead_mode:
            return ""
        # 在取消目标前提取收尾摘要，保留当前做到哪与未完待办
        progress = self._summarize_current_progress()
        self._in_lead_mode = False
        self._lead_handover_context = None
        self._solo_pacing.reset()
        self._release_epoch += 1
        self._drawing_builder.cancel()

        tracked_ids = list(self._goals.tracked_ids())
        self._released_goal_ids.update(tracked_ids)
        await self._cancel_tracked_goals(settle_records=True)
        for gid in tracked_ids:
            self._goals.untrack(gid)
            self._goal_records.forget(gid)

        await self._save_work_docs()
        await self._cancel_chat_flush_task(await_done=True)
        self._chat_gate.clear_pending_windows()
        self._pending_chat_texts.clear()
        self._pending_chat_players.clear()
        self._pending_chat_senders.clear()
        self._pending_place_flash = None
        self._pending_intent_texts.clear()
        self._commitment_ledger_cache.clear()
        self._shown_commitment_ledger.clear()
        self._commitment_ledger_dirty = False
        self._clear_known_places_state()
        self._wait_progress.resume()
        self._wait_progress.clear_timers()
        self._furnace_waits.clear()
        self._set_open_question("")
        self._wake_queue.clear()
        self._spoken_echo_buffer.clear()
        self._pending_silence_nudge_commentary = False
        self._reset_silence_nudge_streak()
        self._reset_lead_idle_state()
        self._pending_handover_summary = ""
        self._task_finished = True
        self._task_suspended = False
        self._logger.info(
            f"MinecraftAgent 退出游戏自主主控态（reason={reason or '未标注'}，停下 {len(tracked_ids)} 个目标，摘要={progress or '无'}）"
        )
        return progress

    async def receive_suggestion(
        self,
        content: str,
        *,
        source: str = "streamer",
        source_dialogue: Optional[List[str]] = None,
    ) -> bool:
        """接收非强杀观众建议：仅在主控态或活跃任务态受理，包装为 [直播间建议] 入队唤醒，不打断在跑目标。"""
        text = (content or "").strip()
        if not text:
            return False
        if not self._live_active:
            self._logger.warning(f"收工态拒收直播间建议（source={source}）：{text[:60]}")
            return False
        if not (self._in_lead_mode or not self._task_finished):
            self._logger.debug(f"空闲非主控态拒收直播间建议（source={source}）：{text[:60]}")
            return False

        wrapped = format_suggestion_message(text, source=source, source_dialogue=source_dialogue)
        # 记入近期人类原话滚动窗，供集中整理或对话重开保真，不改写头部固定层；来源透传供渲染时标注身份
        self._chat_gate.record_streamer_suggestion(text, source=source)
        # 收到直播间观众建议属于有效外部引导，重置无引导原地内耗计时
        self._solo_pacing.note_external_interaction()
        # 用普通通知入队：不建委派记录、不触发新任务清历史、不取消当前在跑目标
        self._wake_queue.push_notice(wrapped)
        self._reset_lead_idle_state()
        if not self._task_suspended:
            self._wake_event.set()
        self._logger.info(f"MinecraftAgent 收到直播间建议（source={source}）：{text[:60]}")
        return True

    def receive_spoken_echo(self, text: str, *, source: str = "", timestamp_ms: int = 0) -> None:
        """接收主播实时发声回执：纯同步写入有界缓冲，绝不置位 _wake_event（零唤醒）。

        直播间一旦有非空实际发声，同步清零连续静默提醒计数，避免下次静默误用久静升级口径。
        进房欢迎词（source="enter_welcome"）不进缓冲：它是对个别观众的礼节性
        招呼，不是直播内容，喂进来会让游戏侧把观众进房误读成游戏内事件
        （场 90 "羊羊上线"误读实证），还白占防复读槽位。
        """
        if not self._in_lead_mode:
            return
        if (text or "").strip():
            self._reset_silence_nudge_streak()
        if (source or "").strip() == "enter_welcome":
            return
        self._spoken_echo_buffer.push(text, source=source, timestamp_ms=timestamp_ms)

    def receive_rundown_update(
        self,
        *,
        segment_id: str = "",
        segment_title: str = "",
        segment_goal: str = "",
        segment_notes: str = "",
        expected_ms: int = 0,
        rundown_finished: bool = False,
    ) -> None:
        """接收流程单切段更新或结束信号：刷新主控持有的环节信息、原地更新固定层交接简报并推送紧凑通知。

        触发条件：游戏自主主控期流程单切段、备注更新或整张流程单结束（``rundown_finished=True``）时调用；
        动作与边界：
        - ``rundown_finished=True`` 时绝不因字段全空而早退，强制清空末段环节目标与备注并把固定层简报
          切换为自由游玩阶段，防止旧环节或收尾总结目标残留；
        - 普通切段过滤纯占位模板备注后同步更新固定层简报、待消费队列与任务指令首条，并追加 ``[流程单切换]`` 通知。
        """
        if not self._in_lead_mode:
            return
        finished = bool(rundown_finished)
        if finished:
            seg_id = ""
            title = ""
            goal = ""
            notes = ""
            exp_ms = 0
        else:
            seg_id = (segment_id or "").strip()
            title = (segment_title or "").strip()
            goal = (segment_goal or "").strip()
            notes = clean_segment_notes(segment_notes)
            exp_ms = max(0, int(expected_ms or 0))
            if not (seg_id or title or goal or notes or exp_ms):
                return

        prev = self._lead_handover_context
        if prev is not None and (
            prev.segment_id,
            prev.segment_title,
            prev.segment_goal,
            clean_segment_notes(prev.segment_notes),
            prev.expected_ms,
            prev.rundown_finished,
        ) == (seg_id, title, goal, notes, exp_ms, finished):
            return

        update_fields: Dict[str, Any] = {
            "segment_id": seg_id,
            "segment_title": title,
            "segment_goal": goal,
            "segment_notes": notes,
            "expected_ms": exp_ms,
            "rundown_finished": finished,
        }
        if prev is not None:
            self._lead_handover_context = prev.model_copy(update=update_fields)
        else:
            self._lead_handover_context = LeadHandoverContext(**update_fields)

        fallback_save = self._world.save_fields()[1]
        updated_brief = format_lead_handover_brief(
            self._lead_handover_context,
            fallback_save_name=fallback_save,
        )

        # 若初始交接简报仍停在待消费队列中，直接原地替换该入队简报，避免重复推送过时开场信息
        replaced_in_queue = False
        queue_items = self._wake_queue.items
        for idx, item in enumerate(queue_items):
            if isinstance(item, MinecraftInstruction) and str(item.content).startswith("[主控交接简报]"):
                queue_items[idx] = MinecraftInstruction(item.task_id, updated_brief)
                replaced_in_queue = True
                break

        # 刷新固定层与任务指令列表里的主控交接简报，防止后台折叠与集中整理沿用旧环节描述
        if self._task_instructions and self._task_instructions[0].startswith("[主控交接简报]"):
            self._task_instructions[0] = updated_brief
        refreshed_fixed = False
        for msg in self._messages:
            if msg.get(INSTRUCTION_KEY) and isinstance(msg.get("content"), str):
                if msg["content"].startswith("[主控交接简报]"):
                    msg["content"] = updated_brief
                    refreshed_fixed = True
                    break
        if refreshed_fixed:
            rewrite_reason = "流程单结束清空交接简报" if finished else "流程单切段刷新交接简报"
            self._prefix_guard.expect_rewrite(rewrite_reason)

        # 初始简报已进入对话历史后，再追加一条紧凑 [流程单切换] 通知提醒模型转向最新状态
        if not replaced_in_queue:
            if finished:
                # 流程单已结束：清空旧环节待联想意图，防止后续步仍按旧环节词做记忆联想
                self._pending_intent_texts.clear()
            else:
                intent_parts = [part for part in (title, goal, notes) if part]
                if intent_parts:
                    self._pending_intent_texts = intent_parts
            notice = format_rundown_update_notice(
                segment_title=title,
                segment_goal=goal,
                segment_notes=notes,
                expected_ms=exp_ms,
                rundown_finished=finished,
            )
            self._wake_queue.push_notice(notice)
            if self._live_active and not self._task_suspended:
                self._reset_lead_idle_state()
                self._wake_event.set()
        if finished:
            self._logger.info("MinecraftAgent 收到流程单结束更新：已清空旧环节目标并切换为自由游玩简报")
        else:
            self._logger.info(
                f"MinecraftAgent 收到流程单切段更新（segment_id={seg_id or '未标'}, title={title or '未命名'}）"
            )

    def _reset_silence_nudge_streak(self) -> None:
        """清零连续静默提醒次数与起始时刻（实际开口、切换主控或下播时调用）。"""
        self._consecutive_silence_nudges = 0
        self._silence_nudge_first_at = None

    def _active_task_summary_for_silence_nudge(self) -> str:
        """提取当前进行中任务的紧凑进度摘要，供静默提醒附带给模型参考（无进行中事项返回空串）。"""
        parts: List[str] = []
        # 优先摘取正在执行的 Mod 后台目标及其最新进度说明
        for note in self._goal_records.all_notes_sorted():
            if note.get("state") == "finished":
                continue
            label = stop_goal_label(str(note.get("ability") or ""), str(note.get("purpose") or ""))
            doing = " ".join(str(note.get("doing") or "").split())
            if doing and doing != label:
                parts.append(f"{label}（{doing[:48]}）")
            elif label:
                parts.append(label)
            if len(parts) >= 2:
                break
        if self._drawing_builder.in_progress():
            parts.append("后台建筑图纸生成中")
        if self._furnace_waits.waiting():
            parts.append("熔炉烧炼等待中")
        # 若当前没有后台目标，兜底摘取正在推进或未完成的待办要点
        if not parts:
            ordered_todos = [
                t.content.strip() for t in self._mc_state.todos if t.status == "in_progress" and t.content.strip()
            ] or [t.content.strip() for t in self._mc_state.todos if t.status != "done" and t.content.strip()]
            parts.extend(ordered_todos[:2])
        return "；".join(parts)

    def receive_silence_nudge(self, *, silent_ms: int) -> None:
        """接收直播间连续静默提醒：主控态下以不堆积方式入队 ``[直播间静默提醒]`` 并按需唤醒等待中的循环。

        触发条件：游戏自主主控期直播间长时间无人发声时由主从协调器转达；
        动作与边界：
        - 追踪自上次实际开口以来连续收到的静默提醒次数与累计静默时长（使用注入单调时钟）；
          若队列中已有未读静默提醒则原地替换为最新文案而不重复递增次数；
        - 连续静默达到久静阈值时自动升级为久静提醒，取消消极放行句并附当前进行中任务摘要，
          唤醒长后台施工挂起中的推理循环，让游戏侧顺手提交 ``framework_commentary`` 而不打断在跑目标；
        - 非主控或收工态直接忽略。
        """
        if not (self._in_lead_mode and self._live_active):
            return
        now_s = self._clock()
        queue_items = self._wake_queue.items
        pending_idx: Optional[int] = None
        for idx, item in enumerate(queue_items):
            if isinstance(item, tuple) and len(item) == 2 and str(item[1]).startswith(SILENCE_NUDGE_PREFIX):
                pending_idx = idx
                break
        # 队列无未读提醒时说明上一轮提醒已被消费但仍未开口，累计次数加一；原地替换不重复计数
        if pending_idx is None:
            self._consecutive_silence_nudges += 1
            if self._silence_nudge_first_at is None:
                self._silence_nudge_first_at = now_s
        else:
            if self._consecutive_silence_nudges <= 0:
                self._consecutive_silence_nudges = 1
            if self._silence_nudge_first_at is None:
                self._silence_nudge_first_at = now_s

        elapsed_since_first_ms = max(0, int(round((now_s - self._silence_nudge_first_at) * 1000)))
        effective_silent_ms = max(0, int(silent_ms or 0))
        notice = format_silence_nudge_notice(
            silent_ms=effective_silent_ms,
            consecutive_count=self._consecutive_silence_nudges,
            elapsed_since_first_ms=elapsed_since_first_ms,
            active_task_summary=self._active_task_summary_for_silence_nudge(),
        )
        if pending_idx is not None:
            queue_items[pending_idx] = ("", notice)
        else:
            self._wake_queue.push_notice(notice)
        self._reset_lead_idle_state()
        if not self._task_suspended:
            self._wake_event.set()
        self._logger.debug(
            f"MinecraftAgent 收到直播间静默提醒（silent_ms={effective_silent_ms}, "
            f"consecutive={self._consecutive_silence_nudges}, elapsed_ms={elapsed_since_first_ms}）"
        )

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
        """接收流程单环节临近到期/超时提醒：主控态下以不堆积方式入队 ``[流程单超时提醒]`` 并按需唤醒循环。

        触发条件：游戏自主主控期当前环节已临近到期或超时，由 ``LeadCoordinator.publish_rundown_nudge`` 节流推送；
        动作与边界：若队列中已有未读的 ``[流程单超时提醒]`` 则原地替换为最新计时，防止重复堆积，
        并唤醒挂起中的游戏循环以便主动决定调用 ``rundown_control`` 的 ``next`` 或 ``renew``。
        """
        if not (self._in_lead_mode and self._live_active):
            return
        notice = format_rundown_nudge_notice(
            segment_id=segment_id,
            segment_title=segment_title,
            elapsed_ms=max(0, int(elapsed_ms or 0)),
            expected_ms=max(0, int(expected_ms or 0)),
            next_segment_id=next_segment_id,
            next_segment_title=next_segment_title,
        )
        queue_items = self._wake_queue.items
        replaced = False
        for idx, item in enumerate(queue_items):
            if isinstance(item, tuple) and len(item) == 2 and str(item[1]).startswith("[流程单超时提醒]"):
                queue_items[idx] = ("", notice)
                replaced = True
                break
        if not replaced:
            self._wake_queue.push_notice(notice)
        self._reset_lead_idle_state()
        if not self._task_suspended:
            self._wake_event.set()
        self._logger.debug(
            f"MinecraftAgent 收到流程单超时提醒（segment_id={segment_id or '未标'}, title={segment_title or '未命名'}, "
            f"elapsed_ms={max(0, int(elapsed_ms or 0))}, expected_ms={max(0, int(expected_ms or 0))}）"
        )

    def receive_wrapup_notice(self, *, cancelled: bool) -> None:
        """接收直播间准备下播通知：主控态下入队 ``[直播间收尾]`` / ``[直播间收尾取消]`` 消息并唤醒循环。

        触发条件：运营发起准备下播（进入或取消）时由主从协调器转达当前主控游戏 Agent；
        通知作为一条普通消息进唤醒队列，下一次推理步读到后按提示词里的收尾规则自行
        安排收束，不打断正在执行的目标。非主控或收工态直接忽略（主播主控态本就不经
        此旁路通知）。
        """
        if not (self._in_lead_mode and self._live_active):
            return
        notice = format_wrapup_notice(cancelled=bool(cancelled))
        self._wake_queue.push_notice(notice)
        self._reset_lead_idle_state()
        if not self._task_suspended:
            self._wake_event.set()
        self._logger.debug(
            f"MinecraftAgent 收到直播间准备下播通知（cancelled={bool(cancelled)}，前缀="
            f"{WRAPUP_CANCELLED_NOTICE_PREFIX if cancelled else WRAPUP_NOTICE_PREFIX}）"
        )

    def _schedule_lead_unavailable(self, reason: str) -> None:
        """从同步回调（如 MCP 断连）异步调度主控不可用上报，避免阻塞回调线程。"""
        if not self._in_lead_mode or self._lead_unavailable_notified:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._logger.warning(f"无运行事件循环，无法异步上报主控不可用（reason={reason}）")
            return
        task = loop.create_task(self._notify_lead_unavailable(reason))
        self._lead_unavailable_tasks.add(task)

        def _done(finished: asyncio.Task[None]) -> None:
            self._lead_unavailable_tasks.discard(finished)
            if not finished.cancelled() and finished.exception() is not None:
                exc = finished.exception()
                self._logger.warning(f"上报游戏主控不可用失败（reason={reason}）: {type(exc).__name__}: {exc}")

        task.add_done_callback(_done)

    async def _notify_lead_unavailable(self, reason: str) -> None:
        """主控期运行态故障（MCP 断连 / LLM 停摆）：主动通知协调器平滑降级回主播主控并本机兜底收手。"""
        if not self._in_lead_mode or self._lead_unavailable_notified:
            return
        self._lead_unavailable_notified = True
        self._logger.warning(f"游戏主控态运行异常（reason={reason}），触发平滑降级回主播主控")
        if self._lead_coordinator is not None:
            try:
                await self._lead_coordinator.notify_agent_unavailable(self.name, reason=reason)
            except Exception as exc:  # noqa: BLE001 - 协调器回调异常仍须保证本机安全收手
                self._logger.exception(f"调用 lead_coordinator.notify_agent_unavailable 异常: {exc}")
        if self._in_lead_mode:
            await self.yield_lead(reason=reason)

    def _schedule_lead_ready(self, reason: str) -> None:
        """从同步回调（如 MCP 重连恢复）异步调度候选就绪通知，不直接抢权。"""
        if not self._live_active or self._lead_coordinator is None or not self.can_take_lead():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._logger.warning(f"无运行事件循环，无法异步上报游戏就绪通知（reason={reason}）")
            return
        task = loop.create_task(self._notify_lead_ready(reason))
        self._lead_unavailable_tasks.add(task)

        def _done(finished: asyncio.Task[None]) -> None:
            self._lead_unavailable_tasks.discard(finished)
            if not finished.cancelled() and finished.exception() is not None:
                exc = finished.exception()
                self._logger.warning(f"上报游戏就绪通知失败（reason={reason}）: {type(exc).__name__}: {exc}")

        task.add_done_callback(_done)

    async def _notify_lead_ready(self, reason: str) -> None:
        """向主从协调器发送候选就绪通知，由监听方依据开播态、流程单与人工覆盖策略幂等重评切换。"""
        if self._lead_coordinator is None or not self.can_take_lead():
            return
        try:
            await self._lead_coordinator.notify_agent_ready(self.name, reason=reason)
        except Exception as exc:  # noqa: BLE001 - 就绪通知异常不反噬本地运行态
            self._logger.warning(f"调用 lead_coordinator.notify_agent_ready 异常（reason={reason}）: {exc}", exc=True)

    def _check_lead_idle_wakeup(self) -> None:
        """事件页巡检：主控态处于有界短休眠且到达唤醒时刻时投递自主检查提示，超空转上限不再自醒。"""
        if not (self._in_lead_mode and self._live_active):
            return
        if self._batch_active or not self._lead_idle_waiting or self._lead_idle_wakeup_at is None:
            return
        if self._wait_progress.active_timers():
            # 仍有未到点的活跃计时器在等待 [计时] 通知，不触发短休眠误唤醒
            return
        if self._clock() < self._lead_idle_wakeup_at:
            return
        self._lead_idle_waiting = False
        self._lead_idle_wakeup_at = None
        self._wake_queue.push_notice(
            "[系统] 短暂休整结束，请结合当前现场、待办与工作笔记自主决定下一步行动；"
            "若暂时仍无合适动作可直接结束本轮等待新事件。"
        )
        self._wake_event.set()

    def _check_solo_pacing_nudge(self) -> None:
        """事件页巡检：主控期长时间无外部引导且陷入原地内耗时，按冷却投递开放式换口味软提醒。"""
        if not (self._in_lead_mode and self._live_active):
            return
        if self._batch_active or self._task_suspended:
            return
        nudge = self._solo_pacing.maybe_build_nudge()
        if not nudge:
            return
        # 未读的 [节奏提醒] 原地替换避免堆积，不取消也不打断当前在跑后台目标
        queue_items = self._wake_queue.items
        replaced = False
        for idx, item in enumerate(queue_items):
            if isinstance(item, tuple) and len(item) == 2 and str(item[1]).startswith("[节奏提醒]"):
                queue_items[idx] = ("", nudge)
                replaced = True
                break
        if not replaced:
            self._wake_queue.push_notice(nudge)
        self._reset_lead_idle_state()
        self._wake_event.set()
        self._logger.info("无外部引导期触发原地内耗逃逸提醒，已投递开放式换口味软提醒")

    def _append_unread_spoken_echoes(self, messages: List[Dict[str, Any]], *, step_start_len: int) -> None:
        """主控态正常推理步前拼入 [直播间刚说过]（未读回执）与 [直播间更早已播]（本场已播归档）只读回执，
        不改动此前已发过的历史前缀。"""
        if not self._in_lead_mode:
            return
        echo_notice = self._spoken_echo_buffer.drain_notice()
        if not echo_notice:
            return
        self._append_tail_readonly_note(messages, echo_notice, step_start_len=step_start_len)

    def _append_eavesdrop_chats(self, messages: List[Dict[str, Any]], *, step_start_len: int) -> None:
        """主控态正常推理步前顺带附入远处非点名旁听滑窗（只读扫一眼，不主动唤醒、不改写前缀）。"""
        if not self._in_lead_mode:
            return
        eavesdrop = self._chat_gate.drain_eavesdrop()
        if eavesdrop is None or not eavesdrop.text:
            return
        # 旁听行已呈现在本轮视野里，顺带记录近期回复候选人，后续己方回话时能准确刷亮对方的互动同伴窗
        if eavesdrop.senders:
            merged = [name for name in self._last_chat_reply_candidates if name not in eavesdrop.senders]
            merged.extend(eavesdrop.senders)
            self._last_chat_reply_candidates = merged[-4:]
        self._append_tail_readonly_note(messages, eavesdrop.text, step_start_len=step_start_len)

    def _append_pending_place_flash(self, messages: List[Dict[str, Any]], *, step_start_len: int) -> None:
        """主控态刚走近记住地标产生只读 [脑中闪过] 线索时，顺带附到尾部新消息下方。"""
        if not self._in_lead_mode or not self._pending_place_flash:
            return
        flash = self._pending_place_flash
        self._pending_place_flash = None
        self._append_tail_readonly_note(messages, flash, step_start_len=step_start_len)

    def _opening_intent_texts(self) -> List[str]:
        """提取新任务开局或切入主控时的意图文本（主控交接仅取结构化环节标题/目标/运营提醒，全空时返回空列表避免回落模板原文）。"""
        texts: List[str] = []
        latest_instr = self._task_instructions[-1].strip() if self._task_instructions else ""
        if latest_instr and not latest_instr.startswith("[主控交接简报]"):
            texts.append(latest_instr)
            return texts
        ctx = self._lead_handover_context
        if ctx is not None:
            for part in (ctx.segment_title, ctx.segment_goal, *ctx.operator_notes):
                cleaned = " ".join(str(part or "").split())
                if cleaned and cleaned not in texts:
                    texts.append(cleaned)
        return texts

    async def _append_opening_intent_flash(self, messages: List[Dict[str, Any]], *, current_save_id: str) -> None:
        """新任务开局时按意图文本拉取 1–2 条只读 [脑中闪过] 挂到尾部（排除已展示公共规矩；未命中 0 字节）。"""
        if not self._in_lead_mode:
            return
        intent_texts = self._opening_intent_texts()
        if not intent_texts:
            return
        flash = await self._build_passive_flash_notice(
            texts=intent_texts,
            players=(),
            situation=self._current_situation(),
            exclude_texts=self._social_rules.view(current_save_id),
            max_items=2,
        )
        if flash:
            messages.append({"role": "user", "content": flash})

    async def _append_pending_intent_flash(self, messages: List[Dict[str, Any]], *, step_start_len: int) -> None:
        """流程单切换产生新环节意图时，按需在尾部附 1–2 条只读 [脑中闪过]（不命中 0 字节，不改写前缀）。"""
        if not self._in_lead_mode or not self._pending_intent_texts:
            return
        pending = list(self._pending_intent_texts)
        self._pending_intent_texts.clear()
        current_save_id = self._world.save_fields()[0]
        flash = await self._build_passive_flash_notice(
            texts=pending,
            players=(),
            situation=self._current_situation(),
            exclude_texts=self._social_rules.view(current_save_id),
            max_items=2,
        )
        if flash:
            self._append_tail_readonly_note(messages, flash, step_start_len=step_start_len)

    @staticmethod
    def _append_tail_readonly_note(
        messages: List[Dict[str, Any]],
        note: str,
        *,
        step_start_len: int,
    ) -> None:
        """把只读附注拼入本步刚追加的普通 user 尾消息（或新追加一条 user 尾消息），绝不触碰历史前缀、固定层或任务状态 JSON。"""
        if len(messages) > step_start_len:
            last = messages[-1]
            if (
                last.get("role") == "user"
                and isinstance(last.get("content"), str)
                and not last.get(INSTRUCTION_KEY)
                and not last.get(FACTS_KEY)
                and not last.get(STATE_KEY)
            ):
                last["content"] = f"{last['content']}\n\n{note}"
                return
        messages.append({"role": "user", "content": note})

    async def query_short_term_memory(
        self,
        query: str,
        *,
        scope: str = "all",
        limit: int = 6,
    ) -> Sequence[Mapping[str, Any]]:
        """供记忆回忆工具检索本场游戏公屏、折叠块摘要与当前存档/本场规矩（纯内存只读，绝不写跨场库）。"""
        del scope
        clean_query = (query or "").strip()
        if not clean_query or limit <= 0:
            return ()
        self._sync_short_term_work_docs()
        hits = await self._short_term_memory.search_entries(clean_query, limit=limit)
        source_labels = {
            "player_chat": "游戏公屏",
            "fold_block": "游戏折叠摘要",
            "work_doc": "游戏笔记与规矩",
        }
        return [
            {
                "text": hit.text,
                "timestamp_ms": hit.timestamp_ms,
                "source_label": source_labels.get(hit.kind, "本场游戏记忆"),
                "private": hit.private,
                "kind": hit.kind,
                "sender": hit.sender,
                "block_id": hit.block_id,
            }
            for hit in hits
        ]
