"""MinecraftAgent 的后台目标跟踪与认出存档方法（混入类，由 MinecraftAgent 继承）。

方法由 MinecraftAgent 继承组装；跨簇共享的常量与模块函数
分别落在 config.py 与各簇模块，经模块导入引用。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional

from src.agents.minecraft.attention_matrix import items_tossed_line
from src.agents.minecraft.chosen_death import is_chosen_death
from src.agents.minecraft.context import (
    FACTS_KEY,
    is_pinned_message,
    json_text,
)
from src.agents.minecraft.cycle_reset import ENTRY_SCOPES, apply_cycle_reset
from src.agents.minecraft.furnace_wait import TIMER_DUE
from src.agents.minecraft.goal_records import (
    finish_notice,
    goal_failure_line,
    goal_label,
    pause_notice,
)
from src.agents.minecraft.interaction_throttle import player_key_of
from src.agents.minecraft.maicraft import (
    AWAITING_ANSWER,
    EXECUTE,
    GOAL,
    OBSERVE,
    PAUSED,
    GoalRun,
    goal_ref_of_task,
    goal_run_of,
    reply_of,
)
from src.agents.minecraft.notice_router import (
    MAX_BATCH_BODY_EVENTS,
    attention_notice,
    body_notice_content,
    interaction_notice,
    route_body_event,
)
from src.agents.minecraft.others_food import OTHERS_FOOD_TAKEN, food_taken_of
from src.agents.minecraft.others_things import OTHERS_THINGS_TOUCHED, others_things_of
from src.agents.minecraft.others_things import spoken_line as others_things_line
from src.agents.minecraft.player_body_language import PLAYER_BODY_LANGUAGE
from src.agents.minecraft.player_interactions import player_of, tossed_gift_fact
from src.agents.minecraft.social_gifts import gift_notice
from src.agents.minecraft.sparring import spar_outcome_line
from src.agents.minecraft.wait_progress import Coords, self_coords, watchdog_wakeup_notice
from src.agents.minecraft.world_identity import WorldChange
from src.modules.events.payloads.tasks import TaskChangedPayload
from src.modules.tools.models import ToolInvocation
from src.modules.utils.time_utils import now_ms

from .config import _GAME, MINECRAFT_PROFILE

# 固定规矩消息标记：挂在固定层（带 FACTS_KEY），随 minecraft_rules 变动原地刷新
PINNED_RULES_MSG_KEY = "_minecraft_pinned_rules"


class GoalTrackMixin:
    """MinecraftAgent 的后台目标跟踪与认出存档方法。"""

    # 后台目标（宿主盯事件流；变化回到这里，需要模型处理的才唤醒）
    # ==================================================================

    def _track_goal(self, run: GoalRun) -> None:
        self._goals.track(run)
        self._goal_records.track(run)
        if self._work.belongs(run.goal_id):
            self._lead_idle_state.note_main_goal_active()
        self._solo_pacing.note_goal_started(run.goal_id, run.ability, run.purpose)
        self._logger.info(f"开始跟踪目标 {run.goal_id}（{run.ability}）：{run.state}")

    async def _on_goal_changed(
        self, run: GoalRun, after_world_change: bool = False, self_brief: str = "", stalled: bool = False
    ) -> None:
        """事件流说目标变了：记录，并在需要模型处理时带着结果唤醒任务。

        ``after_world_change``：事件流换了编号（重进世界或游戏重启）后重新核对时查到的样子。
        ``self_brief``：结束事件带来的结束那一刻角色的一行自身摘要，没有时为空串。
        ``stalled``：Mod 侧停滞判定引来（目标长时间没有新事件仍未结束）——记录本中间态
        并转发"有目标停着没动静"给主播；不另唤醒模型（Mod 节流过，模型侧由任务记录
        的停滞告警兜底）。
        """
        if not self._work.belongs(run.goal_id, include_interaction=True):
            # 迟到的终态保留在原工作，不能替新工作报告进展。
            if run.finished:
                if any(
                    r["withdraw"] and r["goal_id"] == run.goal_id and r["play"] == self._work.play
                    for r in self._work.requests.values()
                ):
                    await self._emit_stop_receipt(
                        f"目标 {run.goal_id} 已结束，实际结果：{run.summary or run.result_status}"
                    )
                self._goal_records.forget(run.goal_id)
                self._goal_records.update_task_records(run)
            return
        self._notice_queued(run)
        if not stalled and self._work.belongs(run.goal_id):
            self._wait_progress.note_progress(run.goal_id)
        before = self._goal_records.note_of(run.goal_id)
        if run.finished:
            if not self._finish_goal(run):
                return
            notice = finish_notice(run, self_brief)
            if run.summary:
                self._note_evidence(run.summary)
            # photograph 后台完工：自动读取本地落盘 JPEG 写入晒图池并挂尾自检预览，让模型看清图再决定发不发群
            photo_addon = await self._format_photograph_addon(run)
            if photo_addon:
                notice = f"{notice}\n{photo_addon}"
            repeat_notice = self._repeat_failures.on_goal_finished(run)
            if repeat_notice:
                notice = f"{notice}\n{repeat_notice}"
            if self._work.belongs(run.goal_id, include_interaction=True):
                self._inject_wakeup_message(notice)
            failure_line = goal_failure_line(run)
            if failure_line:
                # 没做成/只做一半当场发给主播：做成走委派交付上报，失败没有别的实时通道，
                # 不发她要等下一个决策回合才知道（场 65 压机问题驻留 63 分钟的教训）
                await self._emit_game_event("milestone", failure_line, is_failure=True)
            spar = spar_outcome_line(run)
            if spar is not None:
                # 切磋中他打中她的不进挨打事件，主播只知道有人约切磋、不知道打得怎样：收手时把输赢告诉主播，
                # 不论这一场是在任务里打的还是闲着时接的
                await self._emit_game_event("milestone", spar)
            await self._emit_spar_interaction(run)
            await self._emit_self_chat(run)
            return
        self._goal_records.note(run)
        if stalled:
            self._goal_records.note_stalled(run)
            await self._emit_game_event(
                "attention_required",
                f"有目标停着没动静：目标 {run.goal_id}（{goal_label(run)}）很长时间没有新事件，还没结束。",
            )
            return
        self._goal_records.update_task_records(run)
        if run.state == AWAITING_ANSWER and (
            before.get("question") != run.question or before.get("revision") != run.data.get("revision")
        ):
            self._inject_wakeup_message(
                f"[系统] 目标 {run.goal_id}（{goal_label(run)}）在等你回答：{json_text(run.question)}。"
                f"用 maicraft_goal(operation=answer, goal_id={run.goal_id}, answer=选项编号) 回答。"
            )
        elif run.state == PAUSED and not self._goal_records.pause_notice_sent(run.goal_id):
            # 急事用一次就清掉，不拿去解释之后别的暂停；是否新鲜由通知函数按当下时刻判定。
            # 发没发过通知按通知列表判，不按记录状态——批内的目标查询会先把 paused 记上
            # （看门狗叫醒的批读一眼目标），随后才到的暂停事件不能因此被吞。
            self._goal_records.mark_pause_notified(run.goal_id)
            urgent, self._urgent_before_pause = self._urgent_before_pause, None
            self._inject_wakeup_message(pause_notice(run, after_world_change, urgent, self._clock()))

    async def _on_decision_asked(self, run: GoalRun) -> None:
        """Mod 自己挂出的决策（死亡恢复）在等回答：叫醒模型查看本轮仍有效的问题。

        决策不是本 Agent 下达的目标：不进跟踪名单、不写任务记录。
        闲着、挂起、任务进行中都要叫醒，极限模式等情形仍需选择。普通通知在交付或挂起后不开批，
        所以和计时到点一样排成闲着也叫醒的通知：交付过就由这条决策开一个新任务，挂起着就接着原任务做，
        进行中只是一条普通通知。
        """
        # 通知可能排到自动重生之后才读。编号和选项只放进随请求刷新的现场，避免写进长期指令。
        self._wake_even_idle(
            f"[系统] Mod 挂出的决策（{run.ability}）有更新。仅在本轮目标与问题里仍待回答时，"
            "按当前编号和选项用 maicraft_goal(operation=answer) 回答。"
        )

    async def _on_goal_gone(self, goal_id: int, reason: str) -> None:
        """在跟踪的目标查不到了（多半是换了世界）：如实告诉任务，不让它挂着等不来的结果。"""
        self._wait_progress.note_progress(goal_id)
        note = self._goal_records.mark_gone(goal_id, reason)
        self._solo_pacing.note_goal_finished(
            goal_id,
            str(note.get("ability") or ""),
            str(note.get("purpose") or ""),
            "gone",
        )
        self._inject_wakeup_message(f"[系统] 目标 {goal_id} 不在了：{reason}。按现场重新决定下一步。")

    async def _on_body_event(self, event: Dict[str, Any]) -> None:
        """身体事件记进本批上下文，并按路由表分派到通道。

        每类事件走哪条通道、对模型说什么话，由 ``notice_router`` 的路由表定义
        （唤醒语义与文案的取舍在那里一处可查）；本方法只执行通道动作。
        """
        kind = str(event.get("kind") or "")
        message = str(event.get("message") or kind)
        notice_message = message
        now_wall = self._wall_clock_ms()
        if kind in ("attacked", "hurt", "reflex_started", "temporary_task_started", "died", "character_died"):
            self._danger_until_ms = max(self._danger_until_ms, now_wall + 20_000)
        elif kind in ("attack_ended", "reflex_finished", "temporary_task_finished", "respawned"):
            self._danger_until_ms = 0
        if kind == TIMER_DUE:
            # 回炉计时与自设计时器响了：划掉到点的计时并记一次进展，叫醒照常走路由表
            self._furnace_waits.timer_due(event)
            due_timer = self._wait_progress.timer_due(event)
        if kind == OTHERS_FOOD_TAKEN:
            # 闲着时也要记：主人多半是过一阵才来问，那时候模型得从任务事实里认出是自己拿的
            self._food_taken.record(self._creatures.world_key, food_taken_of(event, now_ms()))
        if kind == OTHERS_THINGS_TOUCHED:
            # 闲着时（如生存临时任务）动了别人放的容器或方块同样登记，后续任务或认账都能查到
            entry = others_things_of(event, now_ms())
            self._others_things.record(self._creatures.world_key, entry)
            if entry.owner_uuid:
                self._note_active_player_uuid(entry.owner_uuid)
            if entry.action == "stored":
                self._commitment_ledger_dirty = True
                # 存物交付通知复用注意流同源口径（剥除括号坐标），确保模型直接摘录即可通过 game_receipt 逐字核验
                notice_message = others_things_line(entry)
        if kind in ("character_died", "died", "respawned", "dimension_changed"):
            # 死亡、重生、换维度后现场或可试的做法可能已经变了，允许后续失败按新状态重新计数
            self._repeat_failures.note_state_change()
            # 身体变化使旧位置和物品读数失效，原目标和已完成部分仍保留。
            self._last_self_coords = None
            self._inventory_readings_cache.clear()
            if kind in ("character_died", "died"):
                self._last_death_at_ms = self._wall_clock_ms()
        if kind == "items_tossed":
            # 朝玩家确认扔出物品后记录交互对象 UUID，并复用注意流同源剥离口径生成交付回执，
            # 与 StorageRecorder 落库的 game_events(item_delivery).message 逐字一致
            tossed_summary, tossed_facts = items_tossed_line(event)
            notice_message = tossed_summary
            tossed_uuid = str(tossed_facts.get("to_uuid") or "").strip()
            if not tossed_uuid:
                tossed_uuid, _ = player_of(event)
            if tossed_uuid:
                self._note_active_player_uuid(tossed_uuid)
            self._commitment_ledger_dirty = True
        if kind in (PLAYER_BODY_LANGUAGE, "follow_status"):
            actor_uuid, _ = player_of(event)
            if actor_uuid:
                self._note_active_player_uuid(actor_uuid)
        if kind != PLAYER_BODY_LANGUAGE:
            # 别的玩家的肢体动作不记进随上报带给主播的身体事件：一个人连着蹲能来十几条，会把饿了、死了这些挤掉，
            # 主播那边也已经由注意流采集器一条条知道了
            record = {"event_type": kind, "message": notice_message, "cursor": event.get("cursor")}
            self._batch_body_events.append(record)
            if len(self._batch_body_events) > MAX_BATCH_BODY_EVENTS:
                self._batch_body_events = self._batch_body_events[-MAX_BATCH_BODY_EVENTS:]
        # 优先认事件流里实际开始的步骤。旧版没有步骤开始事件，仍可从独立目标和死亡原文认出回城。
        chosen_death = kind == "character_died" and is_chosen_death(
            intentional=event.get("intentional"),
            tracked_abilities=self._goals.tracked_abilities(),
            message=message,
        )
        route = route_body_event(kind, chosen_death=chosen_death)
        if route.urgent_marker:
            # 急事收尾：撤离甩开追兵后人已不在原地，Mod 写"主任务停在半路等下一步指示"，紧接着把主任务挂成暂停。
            # 记下这句交给随后的暂停通知，游戏 Agent 才知道是撤离把角色带离了原地，不会猜成游戏重连。
            self._urgent_before_pause = (message, self._clock())
        if route.channel == "carry_sky":
            self._carry_sky_notice(route.template.format(message=message))
        elif route.channel == "wake_even_idle":
            notice = route.template.format(message=message)
            if kind == TIMER_DUE:
                # 计时到点报出精确时刻（登记时的目标时刻 + 当前时刻，含秒）：模型约定到秒的事要能对得上
                now_hms = datetime.fromtimestamp(self._wall_clock_ms() / 1000).strftime("%H:%M:%S")
                target_clause = f"目标时刻 {due_timer.due_wall_hms}，" if due_timer and due_timer.due_wall_hms else ""
                notice = f"{notice}（{target_clause}现在 {now_hms}）"
            if kind == TIMER_DUE and self._live_active and self._only_waiting_for_answer():
                # 同一个问题已挂回等定夺满上限：到点不再叫醒续原任务，记成普通通知，主播回答时一起读。
                # Mod 挂出的决策照旧叫醒——没人回答，角色就一直停在死亡屏幕
                self._wake_queue.push_notice(notice)
                self._logger.info(f"卡住时问的问题已挂回 {self._open_question_reholds} 次，计时到点只记下、不续原任务")
            else:
                key = self._work.body_notice(event, notice, idle=True)
                if key:
                    self._notified[key] = self._release_epoch
                self._wake_even_idle(notice)
        elif route.channel == "wake_for_interaction":
            self._offer_interaction(event, message)
        elif route.channel == "inject_if_busy":
            if self._batch_active or self._in_lead_mode or not self._task_run_state.finished:
                notice = body_notice_content(route, notice_message, history=self._messages, queue=self._message_queue)
                key = self._work.body_notice(event, notice, idle=False)
                if key:
                    self._notified[key] = self._release_epoch
                self._inject_wakeup_message(notice)
            if route.publish_material:
                # 必须传 Mod 原话：白话速览的分句改写器会整段丢弃排查类分句（实测 30 句输入只剩
                # 一句"有件事没办成"），排查细节全灭；长度交给素材发布器（长文压缩、短文直通）
                self._attention_material.schedule(message)
        elif route.channel == "attention_event":
            if not self._batch_active or (kind, message) in self._body_notified:
                return
            self._body_notified.add((kind, message))
            await self._emit_game_event("attention_required", attention_notice(route, message))
        self._retry_pending_gifts()

    def _wake_even_idle(self, content: str) -> None:
        """排一条闲着也要叫醒模型的通知（计时到点、Mod 挂出的决策），并叫醒 worker。

        排成 WakeEvenIdle 而不是普通通知：worker 认得它，交付或挂起后也开批；轮到读时再按任务状态
        决定开新任务、接着原任务做，还是当普通通知读。
        收工态不排：下一场开播时突然冒出一条上一场的提醒或决策，只会让模型去看过时的东西。
        """
        if not self._live_active:
            self._logger.info(f"收工态不叫醒：{content[:60]}")
            return
        if self._in_lead_mode:
            self._lead_idle_state.reset()
        self._wake_queue.push_wake_even_idle(content)
        self._wake_event.set()

    def _offer_interaction(self, event: Dict[str, Any], message: str) -> None:
        """别的玩家冲角色做了肢体动作：按人节流后排成互动通知并叫醒 worker。

        任务进行中它是一条普通通知；闲着时它也开批，但那一批只回应互动（见 ``_interaction_only``）。
        正在干活的批次跑着时照常跟着下一步一起读；没在跑、或跑的只是回应互动的那一批时，同一个人 20 秒内
        叫醒过就先攒着，到点再合成一条叫醒。
        收工态不排：下播后有人冲她蹲起没人看，开播时再冒出来只是过时的事。
        """
        if not self._live_active:
            self._logger.info(f"收工态不叫醒：{message[:60]}")
            return
        # 收到玩家肢体互动时记入近 2 分钟互动同伴窗，其后续游戏公屏即使超出 24 格仍可唤醒
        player_info = event.get("player")
        if isinstance(player_info, dict):
            actor_name = str(player_info.get("name") or "").strip()
            if actor_name:
                self._chat_gate.note_partner_interaction(actor_name)
        if str(event.get("kind") or "") == PLAYER_BODY_LANGUAGE:
            gift_fact = tossed_gift_fact(event)
            if gift_fact:
                actor_uuid, actor_name = player_of(event)
                obligation, created = self._social_gifts.observe(
                    player_uuid=actor_uuid,
                    player_name=actor_name,
                    fact=gift_fact,
                )
                if created or not obligation.prompted:
                    if self._in_danger():
                        self._logger.info(
                            f"收到明确送礼但当前处于危险/急事中，暂缓提醒：{actor_name or '未知玩家'} {gift_fact}"
                        )
                    else:
                        self._logger.info(f"收到明确送礼，等待语义回应：{actor_name or '未知玩家'} {gift_fact}")
                        self._social_gifts.mark_prompted()
                        self._push_interaction([gift_notice(obligation)])
                else:
                    self._logger.info(f"同一玩家短时多件礼物合并进待回应义务：{actor_name or '未知玩家'} {gift_fact}")
                return
        # 只有正在干活的批次才算"本来就要读"：只回应互动的那一批里再来的，照闲着时一样攒着，
        # 否则他一直蹲，每来一条就把那一批续上一步、或回完又开一批，20 秒节流等于没有
        reading_now = self._batch_active and not self._interaction_only
        ready = self._interaction_throttle.offer(player_key_of(event), message, reading_now=reading_now)
        if ready is None:
            self._logger.info(f"同一个人刚叫醒过，先攒着不叫醒：{message[:60]}")
        else:
            self._push_interaction(ready)
        # 顺便看看别人有没有攒满 20 秒的
        self._flush_due_interactions()

    def _push_interaction(self, messages: List[str]) -> None:
        """把一个人的一批肢体动作（一条，或攒下的几条合成一条）排成互动通知并叫醒 worker。"""
        if self._in_lead_mode:
            self._lead_idle_state.reset()
        self._wake_queue.push_interaction(interaction_notice(messages))
        self._wake_event.set()

    def _retry_pending_gifts(self) -> None:
        """安全时机补提尚未得到语义回应的送礼义务；有目标在跑或仍在批内时不抢跑。"""
        if not self._live_active or self._batch_active or not self._social_gifts.has_pending() or self._in_danger():
            return
        if self._goals.tracked_ids() or self._task_run_state.suspended:
            return
        reminder = self._social_gifts.retry_reminder()
        if reminder:
            self._logger.info("送礼义务尚未得到语义回应，补提一次")
            self._social_gifts.mark_prompted()
            self._wake_queue.push_interaction(interaction_notice([reminder]))
            self._wake_event.set()

    def _in_danger(self) -> bool:
        """当前是否处在挨打/濒死等危险窗口：危险时先让角色自保，送礼回应延后。"""
        return self._danger_until_ms > 0 and self._wall_clock_ms() < self._danger_until_ms

    def _flush_due_interactions(self) -> None:
        """攒着的互动通知到点（离那个人上次叫醒满 20 秒）的，各合成一条叫醒；收工态全部作废。

        每读回一页事件（目标跟踪的长轮询每次返回，空闲时也最多隔一个等待时长）、每来一条互动都来看一次，
        不另起定时器：到点时刻按注入的时钟判，攒着的最晚在到点后的下一页交出去，也会随别的叫醒提前读到。
        """
        if not self._live_active:
            self._interaction_throttle.clear()
            return
        for messages in self._interaction_throttle.due():
            self._push_interaction(messages)

    def _wake_for_overdue_furnaces(self) -> None:
        """回炉计时过了兜底期限还没响：手上的任务还在等它时叫醒模型去看一眼炉子，免得一直空等。

        计时可能随游戏重开被清掉、或回炉提前取走时被 Mod 摘掉，到点通知就不会来了。和攒着的互动通知一样，
        每读回一页事件来看一次，不另起定时器；模型正在推理时先不动，等这一批结束后的下一页再看。
        任务已交付或挂起等主播时只划掉不叫醒：交付过的不用回炉，挂起的由主播的新指令接着做。
        """
        if self._batch_active:
            return
        overdue = self._furnace_waits.take_overdue()
        if not overdue:
            return
        notes = "；".join(wait.note for wait in overdue)
        if self._task_run_state.finished or self._task_run_state.suspended or not self._live_active:
            self._logger.info(f"回炉计时过了期限还没响，任务不在等它，只划掉：{notes}")
            return
        self._logger.warning(f"回炉计时过了期限还没响，叫醒模型去看一眼：{notes}")
        self._inject_wakeup_message(
            f"[系统] 炉子的回炉计时过了预计时间还没响：{notes}。计时可能随游戏重开被清掉了，"
            "不会再叫你；去看一眼炉子，烧好了就再 obtain 同一样东西取回来，或按现场决定。"
        )

    def _carry_sky_notice(self, content: str) -> None:
        """挂一条不唤醒模型的通知，队列里只留最新一条（天色用）。

        随本批下一步或下一次唤醒（目标结束、提问、暂停、主播新指令）带给模型；
        任务已交付时不挂：空闲的游戏 Agent 不会处理它，等到下个任务才读到只会是过时的天色，
        还没被读到的上一条也一并撤下。替换与只留最新的记录收在 WakeQueue。
        """
        if not self._batch_active and self._task_run_state.finished:
            self._wake_queue.drop_sky_notice()
            return
        self._wake_queue.replace_sky_notice(content)

    def on_task_notification(self, payload: TaskChangedPayload) -> None:
        """记录的变化回到这里：目标的成败已经由事件流直接送达，记录只补"长时间没进展"的告警。"""
        ref = goal_ref_of_task(payload.task_id)
        if not ref or ref[0] != self._work.play:
            return
        _, goal_id = ref
        if goal_id is None or not getattr(payload, "alert", False) or not self._goals.tracking(goal_id):
            return
        self._inject_wakeup_message(
            f"[系统] 目标 {goal_id} 很久没有新进展：{payload.summary}。用 maicraft_goal(operation=get) 看看它在做什么，"
            "需要时取消或换办法。"
        )

    # ==================================================================
    # 认出存档
    # ==================================================================

    async def _on_events_page(self, page: Any) -> None:
        """GoalWatch 每读到一页：页里带着角色眼下在哪个存档（换存档时 Mod 会当场叫醒这次读取）。

        长轮询空闲时也按等待时长返回空页，所以这里也是攒着的互动通知与主控态有界休眠到点检查的落脚处。
        """
        if self._in_lead_mode and not self._maicraft_ready():
            await self._notify_lead_unavailable("mcp_disconnected")
            return
        await self._sync_world_fields(page.world_fields, from_observation=False)
        if (
            not self._visit_ready
            or page.cursor_status != "valid"
            or any(e.get("play_id") and e["play_id"] != self._work.play for e in page.events)
        ):
            await self._read_visit()
        self._flush_due_interactions()
        self._flush_throttled_system_chats()
        if self._in_lead_mode and self._chat_gate.next_flush_delay_ms() == 0:
            await self.flush_pending_chat()
        self._wake_for_overdue_furnaces()
        self._check_lead_idle_wakeup()
        self._check_solo_pacing_nudge()
        self._check_idle_todo_nudge()
        await self._wake_if_suspension_stalled()

    def _tracked_goal_doings(self, goal_ids: Optional[Iterable[int]] = None) -> Dict[int, str]:
        """在跟踪目标此刻的动作描述（含暂停态标记），供看门狗判进展与生成中性核对文案。"""
        ids = list(goal_ids) if goal_ids is not None else self._goals.tracked_ids()
        doings: Dict[int, str] = {}
        for gid in ids:
            note = self._goal_records.note_of(gid)
            doing = str(note.get("doing") or "").strip()
            if note.get("state") == PAUSED and "已暂停" not in doing:
                doing = f"{doing}（已暂停）" if doing else "已暂停"
            if doing:
                doings[gid] = doing
        return doings

    async def _stand_for_goals(self, goal_ids: List[int]) -> None:
        """进入站桩等待：若上一目标结束后还没重读过自身坐标，先读一次作位移锚点再开始计时。"""
        epoch = self._release_epoch
        if self._last_self_coords is None and self._maicraft_ready():
            body = await self._call_maicraft(OBSERVE, {"what": "self"})
            if body.ok:
                self._last_self_coords = self_coords(body.data)
                if self._last_self_coords is not None:
                    self._solo_pacing.note_position(self._last_self_coords)
        if (
            self._release_epoch != epoch
            or self._message_queue
            or any(not self._goals.tracking(gid) for gid in goal_ids)
        ):
            if self._message_queue:
                self._wake_event.set()
            return
        self._wait_progress.stand(
            goal_ids,
            initial_pos=self._last_self_coords,
            initial_doings=self._tracked_goal_doings(goal_ids),
        )
        for gid in goal_ids:
            goal = self._work.goals.get(f"{self._work.play}/{gid}", {})
            if isinstance(goal.get("active_ticks"), int):
                self._wait_progress.observe_ticks(gid, goal["active_ticks"])
        self._stall_alerted = False

    async def _probe_standing_progress(self) -> Dict[int, str]:
        """站桩到阈值前向本地 MaiCraft 核对一次当前位置与目标动作：长途游泳或步数推进在此直接刷新计时。"""
        if not self._maicraft_ready():
            return self._tracked_goal_doings(self._wait_progress.goal_ids)
        epoch = self._release_epoch
        coords: Optional[Coords] = None
        body = await self._call_maicraft(OBSERVE, {"what": "self"})
        if epoch != self._release_epoch:
            return {}
        if body.ok:
            coords = self_coords(body.data)
            if coords is not None:
                self._last_self_coords = coords
                self._solo_pacing.note_position(coords)
        goals_reply = await self._call_maicraft(GOAL, {"operation": "list"})
        if epoch != self._release_epoch or goals_reply.data.get("play_id", self._work.play) != self._work.play:
            return {}
        if goals_reply.ok:
            tracked = set(self._wait_progress.goal_ids)
            for item in goals_reply.data.get("goals") or []:
                run = goal_run_of(item) if isinstance(item, dict) else None
                if run is None or run.goal_id not in tracked:
                    continue
                if epoch != self._release_epoch:
                    return {}
                known = self._work.goals.get(f"{self._work.play}/{run.goal_id}", {})
                if item.get("revision", 0) < known.get("revision", 0):
                    continue
                if isinstance(item.get("active_ticks"), int):
                    self._wait_progress.observe_ticks(run.goal_id, item["active_ticks"])
                prev_state = self._goal_records.note_of(run.goal_id).get("state")
                if run.finished or run.state == AWAITING_ANSWER or (prev_state is not None and run.state != prev_state):
                    # 巡检已经看见变化，立即核实，不依赖另一条事件一定送达。
                    await self._goals.refresh(run.goal_id)
                else:
                    self._goal_records.note(run)
        doings = self._tracked_goal_doings(self._wait_progress.goal_ids)
        self._wait_progress.observe_state(coords, doings)
        return doings

    async def _wake_if_suspension_stalled(self) -> None:
        """挂起站桩的无进展看门狗：按目标核对位移和步骤后仍无进展才叫醒，按同目标指数退避。

        只在"有在跑目标的挂起"上计时（炉子在烧的等待有自己的精确计时叫醒，不归它管）；
        到阈值时先向本地 MaiCraft 读一次当前坐标与目标 doing——游泳赶路、连续作业步进会直接刷新计时，
        不白叫一次大模型；确无进展时才发中性核对提示，不默认导向取消。
        """
        if self._batch_active or self._stall_alerted or not self._wait_progress.past_limit():
            return
        doings = await self._probe_standing_progress()
        if not self._wait_progress.standing or not self._wait_progress.due(doings):
            return
        goal_ids = [gid for gid in self._wait_progress.overdue() if self._goals.tracking(gid)]
        if not goal_ids:
            return
        stalled_s = self._wait_progress.stalled_seconds()
        self._wait_progress.note_alert()
        next_limit_s = self._wait_progress.current_limit_s
        self._stall_alerted = True
        self._logger.warning(
            f"挂起无进展唤醒：目标 {goal_ids} 已 {stalled_s:.0f} 秒没有任何进展，叫醒核对现场"
            f"（同目标下次上限 {next_limit_s:.0f}s）"
        )
        await self._emit_game_event(
            "no_progress",
            f"挂起的目标 {goal_ids} 已 {stalled_s:.0f} 秒没有任何进展，叫醒核对现场",
            include_body_events=False,
        )
        stop_loss_hint = self._solo_pacing.search_stop_loss_hint(goal_ids, stalled_s)
        self._inject_wakeup_message(
            watchdog_wakeup_notice(
                goal_ids,
                stalled_s,
                doings=doings,
                stop_loss_hint=stop_loss_hint,
                open_todos=self._open_todo_texts(),
            )
        )

    async def _sync_world_fields(self, payload: Any, *, from_observation: bool) -> None:
        """在存档切换锁保护下吸收世界身份并完成工作文档/公共规矩/自建技能加载，防止事件页与开局代读并发抢跑。"""
        async with self._world_change_lock:
            change = self._world.absorb_observation(payload) if from_observation else self._world.absorb(payload)
            if change is not None:
                await self._on_world_identified(change)

    async def _apply_world_change(self, change: Optional[WorldChange]) -> None:
        """事件页或 observe(self) 认出了新的存档：切换工作文档；没变化什么也不做。"""
        if change is not None:
            await self._on_world_identified(change)

    async def _on_world_identified(self, change: WorldChange) -> None:
        """认出存档：进程启动后第一次认出加载该存档持久化的笔记与待办；换存档时先落库旧存档再切到新存档。"""
        if change.switched and change.before is not None:
            self._cancel_resume_dialogue()
            self._recent_history.switch_world(self._messages, self._history_archive)
            self._prefix_guard.expect_rewrite("切换存档，重新读取当前世界")
            self._short_term_memory.clear_session()
            self._chat_gate.clear_pending_windows()
            self._pending_chat_texts.clear()
            self._pending_chat_players.clear()
            self._pending_chat_senders.clear()
            self._inventory_readings_cache.clear()
            self._recent_evidence.clear()
            if self._mc_state.dirty:
                await self._save_work_docs_for(change.before.id, change.before.name)
        if change.switched:
            # 检测到角色切换到另一个存档时，先按复位登记表（换存档档）清空旧存档公共规矩、承诺表、
            # 上次位置与附近玩家等旧世界状态，防止旧世界维度与状态串进新世界（清理项清单见 cycle_reset.py 登记表）
            await apply_cycle_reset(self, ENTRY_SCOPES["world_identified"])
        self._commitment_ledger_dirty = True
        self._known_places_dirty = True
        self._mc_state.switch_world(change.after.id)
        self._start_resume_dialogue()
        await self._ensure_world_work_docs_loaded(change.after.id, change.after.name)
        await self._refresh_world_social_rules(change.after.id)
        await self._skill_support.refresh_learned_skills(change.after.id)
        # 认出或切换存档后立即同步固定层钉住规矩与本场短期记忆工作文档切片，防止旧存档残留
        self._sync_pinned_rules_message(self._messages, expect_rewrite=True)
        self._sync_short_term_work_docs()
        # 认出了（另一个）存档：手上记住的地点清单可能是别的存档的，整份丢掉，下一次速览按这个存档重读
        self._remembered_places.forget()
        if not change.switched or change.before is None:
            self._logger.info(f"认出所在存档：「{change.after.label()}」")
            return
        before, after = change.before.label(), change.after.label()
        self._logger.info(f"角色换了存档：「{before}」→「{after}」，工作文档已切换")
        # 离开世界时 Mod 清空了全部计时，旧存档里在烧的炉子与自设计时器不会再叫醒，坐标基线也作废
        self._furnace_waits.forget_world()
        self._wait_progress.clear_timers()
        self._last_self_coords = None
        # 换存档后旧存档的局部位置与目标样本作废；若仍在游戏主控态则立即以新存档重启节奏计时
        self._solo_pacing.reset()
        if self._in_lead_mode:
            self._solo_pacing.enter_lead()
        self._goal_records.clear_finished()
        self._delegations.clear_reply_notes()
        if not self._task_run_state.finished:
            self._inject_wakeup_message(
                f"[系统] 角色进了另一个世界「{after}」（原来在「{before}」）。在「{before}」记的待办和工作笔记已经收起，"
                f"回到「{before}」会还原；手上这个任务是在「{before}」里接的，先看看眼前再决定继续做还是用 escalation 上报。"
            )
        await self._emit_game_event("milestone", f"从存档「{before}」换到了「{after}」")

    async def _ensure_world_work_docs_loaded(self, save_id: str, save_name: str = "") -> None:
        """当前存档首次认出时从仓储读取持久化的工作笔记与待办；认出前已有内存改动的顺手写回。"""
        if not save_id or self._work_docs_repo is None:
            return
        if not self._mc_state.loaded_from_repo:
            try:
                record = await self._work_docs_repo.get_work_docs(game=_GAME, save_id=save_id)
            except Exception as exc:  # noqa: BLE001 - 读库失败降级空文档，不阻断游戏循环
                self._logger.warning(f"读存档工作文档失败（{save_id}），从空文档继续", exc=exc)
                record = None
            if record is not None:
                from_last_session = (
                    record.updated_session_id is None
                    or self._current_session_id is None
                    or record.updated_session_id != self._current_session_id
                )
                if self._mc_state.world_id != save_id:
                    return
                self._mc_state.apply_persisted_docs(
                    notebook=record.notebook,
                    todos=record.todos,
                    pinned_rules=record.pinned_rules,
                    from_last_session=from_last_session,
                    # 主控接续同一存档，即使已开始第一轮也要读回待办。独立委派仍只使用本单待办。
                    keep_active_todos=not self._in_lead_mode and not self._task_run_state.finished,
                )
            else:
                self._mc_state.loaded_from_repo = True
        if self._mc_state.dirty:
            await self._save_work_docs_for(save_id, save_name)
        self._sync_short_term_work_docs()

    def _format_pinned_rules_message(self) -> Optional[Dict[str, Any]]:
        """构造固定规矩消息（长期规矩 + 本场临时硬拒绝）；双空时返回 None 不占槽位。"""
        lines: List[str] = [f"- [P{idx}·长期] {text}" for idx, text in enumerate(self._mc_state.pinned_rules, start=1)]
        lines.extend(f"- [S{idx}·本场] {text}" for idx, text in enumerate(self._mc_state.session_rules, start=1))
        if not lines:
            return None
        return {
            "role": "user",
            "content": (
                "[钉住规矩与硬拒绝]（独立于工作笔记、常驻每轮上下文固定保留；行动与沟通须优先遵守；"
                "可用 minecraft_rules 增量增删）\n" + "\n".join(lines)
            ),
            FACTS_KEY: True,
            PINNED_RULES_MSG_KEY: True,
        }

    def _sync_pinned_rules_message(self, messages: List[Dict[str, Any]], *, expect_rewrite: bool = False) -> None:
        """在推理消息流的固定层前缀原地同步钉住规矩消息，独立于操作历史和笔记。"""
        if not messages:
            return
        new_msg = self._format_pinned_rules_message()
        existing_idx = next((idx for idx, msg in enumerate(messages) if msg.get(PINNED_RULES_MSG_KEY)), None)
        if new_msg is None:
            if existing_idx is not None:
                messages.pop(existing_idx)
                if expect_rewrite:
                    self._prefix_guard.expect_rewrite("清空钉住规矩固定层")
            return
        if existing_idx is not None:
            if messages[existing_idx].get("content") != new_msg["content"]:
                messages[existing_idx]["content"] = new_msg["content"]
                if expect_rewrite:
                    self._prefix_guard.expect_rewrite("刷新钉住规矩固定层")
            return
        # 插在头部固定层（系统说明、指令、既有固定事实与摘要）末尾，既不切碎可随请求预算移出的区间也不改动固定层前序位置
        insert_at = 0
        while insert_at < len(messages) and is_pinned_message(messages[insert_at]):
            insert_at += 1
        messages.insert(insert_at, new_msg)
        if expect_rewrite and insert_at < len(messages) - 1:
            self._prefix_guard.expect_rewrite("插入钉住规矩固定层")

    async def _on_rules_changed(self, durable_changed: bool) -> None:
        """minecraft_rules 增删后的统一回调：立即原地刷新固定层与本场短期记忆，并在长期规矩变化时落库当前存档。"""
        self._sync_pinned_rules_message(self._messages, expect_rewrite=True)
        self._sync_short_term_work_docs()
        if durable_changed:
            await self._save_work_docs()

    async def _refresh_world_social_rules(self, save_id: str) -> None:
        """按已认出的存档编号从仓储异步刷新公共规矩缓存；未认出存档或未装配仓储时保持空缓存。"""
        await self._social_rules.refresh(
            self._social_fact_repo,
            game=_GAME,
            save_id=save_id,
            logger=self._logger,
        )

    async def _save_work_docs(self) -> None:
        """把当前存档的工作笔记与待办写回仓储并同步本场短期记忆；还没认出存档或未装配仓储时只留在内存里。"""
        self._sync_short_term_work_docs()
        save_id, save_name = self._world.save_fields()
        await self._save_work_docs_for(save_id, save_name)

    def _work_docs_snapshot(self) -> Dict[str, Any]:
        return dict(
            notebook=self._mc_state.notebook,
            todos=self._mc_state.todo_doc()["todos"],
            pinned_rules=list(self._mc_state.pinned_rules),
            updated_session_id=self._current_session_id,
        )

    async def _save_work_docs_for(
        self, save_id: str, save_name: str = "", *, snapshot: Dict[str, Any] | None = None
    ) -> None:
        if self._work_docs_repo is None or not save_id:
            return
        try:
            await self._work_docs_repo.save_work_docs(
                game=_GAME,
                save_id=save_id,
                save_name=save_name,
                **(snapshot or self._work_docs_snapshot()),
            )
            if snapshot is None or snapshot == self._work_docs_snapshot():
                self._mc_state.dirty = False
        except Exception as exc:  # noqa: BLE001 - 写库失败保留内存态，下次修改再试
            self._logger.warning(f"写存档工作文档失败（{save_id}）", exc=exc)

    def _inject_wakeup_message(self, content: str) -> None:
        if self._in_lead_mode:
            self._lead_idle_state.reset()
        self._wake_queue.push_notice(content)
        self._wake_event.set()

    def _notify_drawing(self, content: str) -> None:
        """图纸生成完成/失败的通知：排成闲着也叫醒的通知——完成时模型多半在挂起等它。"""
        self._wake_even_idle(content)

    async def _maicraft_raw(self, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """后台生成用的 Mod 直调通道：绕开批次循环的暂停/收手检查，回执转成通用 dict。"""
        if self._tool_registry is None:
            return {"ok": False, "error": {"code": "no_registry", "message": "tool_registry 未注入"}}
        if tool_name == EXECUTE and arguments.get("dry_run") is not True:
            return (await self._submit_action(tool_name, arguments, source="minecraft-drawing")).raw
        result = await self._tool_registry.invoke(
            ToolInvocation(
                tool_name=tool_name,
                arguments=arguments,
                source="minecraft-drawing",
                caller_profile=MINECRAFT_PROFILE,
                invoking_agent="minecraft",
            )
        )
        reply = reply_of(result)
        if reply.ok:
            return {"ok": True, "data": reply.data}
        return {"ok": False, "error": {"code": reply.error_code, "message": reply.error_message}}

    # ==================================================================
