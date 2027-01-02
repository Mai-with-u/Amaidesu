"""主播 Agent 决策循环簇：后台 flush 循环（批次放行与主动发言判定序）、游戏主控期的流程单
超时与静默提醒、一轮决策的执行与轮内上下文变量管理、收场结束落地。
"""

from __future__ import annotations

import asyncio
from typing import (
    Any,
    Dict,
    List,
    Optional,
)

from src.modules.events.payloads.room import RoomMessagePayload

from .name_mentions import looks_like_viewer_greeting
from .session_scope import ClosingSession
from .trigger_cause import (
    OPENING_SUPPRESSED_PROACTIVE_KINDS,
    ROUND_TRIGGER_CAUSE,
    TriggerCause,
    TriggerKind,
    cause_for_batch_flush,
)

from .round_context import (
    _CLOSING_SESSION,
    _ROUND_BATCH_NAMES,
    _ROUND_LIVE_EPOCH,
    _ROUND_WRAPUP_END_REQUESTED,
)


def _reply_exempt_name_of(msg: RoomMessagePayload) -> str:
    """取一条批消息可获得"回礼豁免"的发送者昵称；不可豁免返回空串。

    进房通知不豁免；普通弹幕仅内容为问候/报到时豁免；礼物/SC/上舰等指向本人的
    结构化消息保持豁免。空昵称一律不豁免。
    """
    message_type = str(getattr(msg, "message_type", "") or "") or "danmaku"
    if message_type == "enter":
        return ""
    name = (getattr(getattr(msg, "user", None), "name", "") or "").strip()
    if not name:
        return ""
    if message_type == "danmaku" and not looks_like_viewer_greeting(str(getattr(msg, "content", "") or "")):
        return ""
    return name


class StreamerDecisionLoopMixin:
    """决策循环：flush 循环与一轮决策执行。"""

    async def _flush_loop(self) -> None:
        """后台循环：周期性检查缓冲并触发批次决策；递话/外部触发到达即提前唤醒。"""
        interval = max(self.typed_config.batch.tick_interval_ms / 1000.0, 0.05)
        try:
            while self._running:
                # 唤醒位等待：有 kick 时立即醒来，否则照旧按 tick 间隔轮询
                # （批次聚合窗口不受影响——唤醒只提前评估，不改变批次放行条件）
                try:
                    await asyncio.wait_for(self._flush_kick.wait(), timeout=interval)
                except asyncio.TimeoutError:
                    pass
                self._flush_kick.clear()
                try:
                    await self._maybe_flush()
                except Exception as exc:
                    self._logger.exception(f"批次决策异常: {exc}")
        except asyncio.CancelledError:
            raise

    async def _maybe_flush(self) -> None:
        """判断是否应该取出一批并做两阶段决策。"""
        # 候场与临时维护期间不跑任何决策：候场弹幕已在入口丢弃，维护期间
        # 观众消息只留档不回；恢复由维护结束事件触发专门一轮。
        if self._maintenance_active or self._is_prelive_active():
            return
        # 下方 ``locked()`` + ``async with`` 是 check-then-act：单事件循环下
        # ``locked()`` 与 ``async with`` 之间存在 TOCTOU 窗口，仅作尽力快路径。
        # 真正的互斥闸门是紧随其后的 ``async with self._flush_lock``。
        # 当前唯一调用方是 ``_flush_loop``（单点、串行 tick），故此快路径无害；
        # 若新增并发调用方需重新评估。
        if self._flush_lock.locked():
            return

        async with self._flush_lock:
            # 动态主从周期评估：若游戏从断连/不健康恢复就绪或状态需要对齐，先完成切权再跑本 tick 判定
            if self._live_active and self._lead_coordinator is not None:
                await self._maybe_periodic_lead_sync()
                # 游戏主控期且当前为非杂谈环节时，若流程单已超时则节流向主控游戏侧推送超时提醒
                # （放在缓冲判空前检查，避免直播间弹幕活跃时饿死游戏侧流程单时间感知）
                self._maybe_publish_game_lead_rundown_nudge()

            # 递话评估移出判空闸：提醒队列非空时每个 tick 先走主动判定序——
            # 弹幕批次滞留期间递话到达也照常成轮，批次原地不动继续等自己的
            # 放行条件。只有这一轮真的执行了才结束本 tick：递话被防接龙挡住时
            # 接着看弹幕批次，到期就照常开窗，递话随这一窗送达（决策执行器在
            # 任何决策回合入口都取空提醒队列）。否则她每说一句都刷新防接龙计时，
            # 递话一直排着，弹幕回复和礼物感谢跟着停到防接龙放行为止
            reminder_evaluated = False
            if self._reminder_queue:
                reminder_evaluated = True
                if await self._evaluate_proactive_round():
                    return

            if not self._buffer.is_empty:
                # 弹幕聚合 → 两阶段决策
                now = self._clock()
                avg_interval_ms = self._estimate_avg_interval_ms()
                flush_due, flush_reason = self._buffer.should_flush(now, avg_interval_ms=avg_interval_ms)
                if not flush_due:
                    return

                forced = self._buffer.force
                batch = self._buffer.drain()
                if not batch:
                    return
                self._stats.total_batches += 1

                await self._execute_round(batch, forced=forced, trigger_cause=cause_for_batch_flush(flush_reason))
                return

            # buffer 空：queue 空且未开播才早退——早退不消费 pending 信号，
            # 环节变更/游戏待定夺信号保留到开播后首个 tick 生效。未开播的
            # 递话窗里环节/游戏 pending 不参与判定（不能在未开播时说开场白/
            # 推进游戏），也因此不会被误消费。
            if not self._live_active:
                return
            # 本 tick 带着递话已经判过一次、没有触发：同样的信号再判一遍结果不变，不重复判
            if reminder_evaluated:
                return
            if await self._evaluate_proactive_round():
                return
            # 游戏自主主控态下：弹幕与提醒队列均为空且主播未触发主动发言时，检查连续无声是否达到静默提醒阈值
            self._maybe_publish_game_lead_silence_nudge()

    def _can_mutate_rundown(self) -> bool:
        """流程单控制工具写操作闸门：仅直播进行中且非收播道别期允许变更流程单。"""
        return self._live_active and not self._live_guard.is_closing

    def _maybe_publish_game_lead_rundown_nudge(self) -> None:
        """游戏自主主控期流程单超时提醒：仅在后续仍有游戏阶段可切时节流推送给当前主控游戏 Agent。

        若当前游玩段已是流程单末段、或下一段是收尾/杂谈段（``mode == "talk"``），
        不通过超时闹钟催促游戏 Agent 自动推进到收尾段，保持游玩流畅并把收尾切段权留给运营者或下播流程。
        """
        coord = self._lead_coordinator
        if coord is None or not self._running or not self._live_active or self._live_guard.is_closing:
            return
        if not self._is_game_lead_active():
            return
        if self._rundown_coord.current_segment_mode() == "talk":
            return
        info = self._rundown_coord.overdue_nudge_info(now_ms=self._clock())
        if info is None:
            return
        # 末段或下一段为非游戏收尾段（talk）时静默不催促游戏侧自动切段
        if not info["next_segment_id"] or info.get("next_segment_mode") == "talk":
            return
        coord.publish_rundown_nudge(
            segment_id=info["segment_id"],
            segment_title=info["segment_title"],
            elapsed_ms=info["elapsed_ms"],
            expected_ms=info["expected_ms"],
            next_segment_id=info["next_segment_id"],
            next_segment_title=info["next_segment_title"],
            min_interval_ms=self.typed_config.proactive.rundown_overdue_interval_ms,
        )

    def _maybe_publish_game_lead_silence_nudge(self) -> None:
        """游戏自主主控态静默暖场提醒：全场连续无声满阈值且过冷却时通知前线游戏侧按需解说。"""
        coord = self._lead_coordinator
        if coord is None or not self._running or not self._live_active or self._live_guard.is_closing:
            return
        if not self._is_game_lead_active():
            return
        if not self._buffer.is_empty or self._reminder_queue:
            return
        nudge_ms = int(self.typed_config.game_lead_silence_nudge_ms)
        if nudge_ms <= 0:
            return
        last_speech_ms = self._room_state.last_speech_ms
        reference_ms = last_speech_ms if last_speech_ms is not None else self._game_lead_entered_ms
        if reference_ms is None:
            return
        now = self._clock()
        silent_ms = now - reference_ms
        if silent_ms < nudge_ms:
            return
        if self._last_silence_nudge_ms is not None and (now - self._last_silence_nudge_ms) < nudge_ms:
            return
        if coord.publish_silence_nudge(silent_ms=silent_ms):
            self._last_silence_nudge_ms = now

    def _is_dynamic_game_lead_segment(self) -> bool:
        """当前流程单环节是否应由动态游戏主控承接（动态模式开启、有自主候选、未锁回主播且当前为非 talk 环节）。

        用于给 ProactiveTrigger 提供段类型主控归属门禁：仅在该由游戏自主主控接管的动态游玩段
        拦截主播的 rundown_pending / rundown_ready，避免开播或切段竞态窗口产双开场白；
        纯杂谈场、streamer_only 模式、人工锁回主播或流程单已结束态均返回 False，保持主播原有推进行为。
        """
        coord = self._lead_coordinator
        if coord is None or self.typed_config.lead_mode != "dynamic":
            return False
        if coord.override == "streamer":
            return False
        if not coord.lead_capable_agents():
            return False
        segment = self._rundown_coord.current_segment()
        if segment is None:
            return False
        return segment.mode != "talk"

    def _arm_opening_planner_suppression(self) -> None:
        """开播时按配置装定抑制窗截止时刻：窗口内计划复述类主动触发被丢弃（场115 开场互斥线）。

        开场的第一句归解说要点通道（游戏侧提交、主播润色播出）；规划器与解说通道被
        同一个 live.started 并发唤醒，谁先说互相不知道，既有防重又只认已播样本——
        并发生成时无可比对。窗口从开播回调时刻起算（回调内初始化完成前主动判定本就
        不跑），配置为 0 即关闭抑制、恢复开播即开轮的旧行为。
        """
        window_ms = int(self.typed_config.opening_planner_suppress_ms)
        self._opening_suppress_until_ms = self._clock() + window_ms if window_ms > 0 else None

    def _opening_planner_suppression_active(self) -> bool:
        """开播抑制窗是否仍有效：截止时刻非空且当前时刻未过。"""
        until_ms = self._opening_suppress_until_ms
        return until_ms is not None and self._clock() < until_ms

    async def _evaluate_proactive_round(self) -> bool:
        """一个 tick 的主动发言判定序：读信号 → 判定 → 命中即执行一轮主动决策。

        读信号 → 下播折参 → 判定 → 确认消费的完整判定序收在
        ProactiveSignals.evaluate_tick 单点；Agent 只按结果执行。返回这一轮
        有没有真的执行（调用方据此决定本 tick 还要不要看弹幕批次）。
        """
        # 开播初始化进行中（流程单恢复、存档同步、记忆摘要刷新与首次切权尚未完成）不得抢跑触发主动发言
        if self._live_guard.is_live_starting:
            return False
        # 临时维护期间保持静默，恢复由维护结束事件单独触发一轮
        if self._maintenance_active:
            return False
        # 读信号 → 下播折参 → 判定 → 确认消费的完整判定序收在
        # ProactiveSignals.evaluate_tick 单点；Agent 只按结果执行。
        reason = self._proactive_signals.evaluate_tick(
            live=self._live_active,
            trigger=self._proactive_trigger,
            room_state=self._room_state,
            now_ms=self._clock(),
            rundown_overdue=self._rundown_coord.is_overdue(now_ms=self._clock()),
            rundown_ready=self._rundown_coord.is_active(),
            # 提醒队列非空即催醒；防接龙阻塞时队列保留，下一 tick 重试
            # （送达在决策执行器取空队列处发生，任何决策回合都会消费）
            reminder_pending=bool(self._reminder_queue),
            talk_mode=self._current_speech_mode() == "talk",
            viewer_waiting_since_ms=None if self._buffer.is_empty else self._buffer.first_arrival_ms,
            in_game_lead=self._is_game_lead_active(),
            lead_since_ms=self._game_lead_entered_ms,
            rundown_segment_talk=not self._is_dynamic_game_lead_segment(),
        )
        if reason is None:
            return False
        # 开播抑制窗：开场第一句归解说要点通道，窗内计划复述类主动触发整轮丢弃。
        # 流程单开场信号随窗消费不保留——留着会在窗后补触发，把重复从并发变成延迟。
        # 运营递话、外部点播、游戏待定夺与游戏主控自醒类不在抑制集合内，照常放行
        if self._opening_planner_suppression_active() and reason in OPENING_SUPPRESSED_PROACTIVE_KINDS:
            if reason is TriggerKind.RUNDOWN:
                self._proactive_signals.discard_rundown()
            self._logger.info(f"开播抑制窗内丢弃计划复述类主动触发: {reason.value}")
            return False
        self._stats.total_proactive += 1
        self._logger.info(f"主动发言触发: {reason.value}")
        await self._execute_round(
            [],
            forced=False,
            trigger_cause=TriggerCause(kind=reason),
            proactive=True,
        )
        return True

    async def _execute_round(
        self,
        batch: List[RoomMessagePayload],
        *,
        forced: bool,
        trigger_cause: TriggerCause,
        proactive: bool = False,
        batch_persisted: bool = True,
        closing_session: Optional[ClosingSession] = None,
    ) -> Dict[str, Any]:
        """执行一轮决策，并把本轮观众消息与主播发言记入尚未落库的对话轮。

        ``batch_persisted`` 表示本批消息是否经 room.message 事件进了落库链路；
        调试注入传 False——即使开着场次，这些消息也不在 live_chat 里。

        ``closing_session`` 只在收播道别那一轮给出（正在结束的那一场）。决策执行器开窗按
        这一场读历史、道别句带这一场的编号；reply 工具经 :meth:`_read_history` 给回复器取
        历史、回忆工具取场次类型，也都按这一场——这两处不经参数传递，靠 ``_CLOSING_SESSION``
        这个上下文变量读到。

        每一轮开头都把上下文变量设成本轮的值（常规轮次设 None），跑完（含出错）用 token
        复位：并发的轮次各在自己的任务里，互相看不见对方的值；两场相继手动结束、两个道别轮
        重叠时也各管各的，前一轮复位不会清掉后一轮的场次。道别那一轮不持决策锁，与下播瞬间
        的常规轮次照旧可以并发（她不用等手头那一轮答完才道别）；下播前开窗的常规轮说完时
        那一场已经下播，台词作废不出声（见 :meth:`_round_session_still_live`），道别句是本场最后一句。
        """
        token = _CLOSING_SESSION.set(closing_session)
        # 开窗时在直播的常规轮记下这一场的开播计数，说完出声前再比对一次（见 _ROUND_LIVE_EPOCH）；
        # 道别轮不记：它就是下播后那唯一一句
        is_signoff = trigger_cause.kind is TriggerKind.SIGNOFF
        live_token = _ROUND_LIVE_EPOCH.set(
            self._live_guard.session_epoch if self._live_active and not is_signoff else None
        )
        cause_token = ROUND_TRIGGER_CAUSE.set(trigger_cause)
        # 结束请求登记位先清零：只有本轮自己的结束工具回调能置位，轮尾也只由本轮消费
        # （见 _ROUND_WRAPUP_END_REQUESTED）；准备下播触发轮的相位（进入/取消）在
        # trigger_cause.wrapup_phase 上，Planner 经 ROUND_TRIGGER_CAUSE 读
        end_token = _ROUND_WRAPUP_END_REQUESTED.set(False)
        # 提取本轮弹幕批里可获得"回礼豁免"的观众昵称，供出声前欢迎去重保护对观众问候的正常回礼首句。
        # 进房通知 enter 一律不豁免（避免已欢迎观众重连进房消息放宽弱迎客词判定）；
        # 普通弹幕只有问候/报到类内容才豁免——已欢迎观众发普通话题弹幕（问进度、闲聊）时，
        # 口播顺带的欢迎句不再因他的弹幕在场而放行（场107：弹幕问期末考，9 秒后仍顺带欢迎一遍）；
        # 礼物/SC/上舰等始终指向本人，保持豁免
        batch_names = tuple(dict.fromkeys(name for msg in batch if (name := _reply_exempt_name_of(msg))))
        batch_names_token = _ROUND_BATCH_NAMES.set(batch_names)
        try:
            # 回合开始前先看各游戏眼下在哪个存档（换了存档清掉那个游戏手头的事），再按记录快照重渲
            # 记忆摘要（直播中纠错下一窗生效；表没变、存档没换时逐字节相同，缓存不失效）
            self._sync_current_saves()
            await self._refresh_memory_brief()
            result = await self._rounds.execute(
                batch,
                forced=forced,
                trigger_cause=trigger_cause,
                proactive=proactive,
                closing_session=closing_session,
            )
            scope_pk = closing_session.live_session_id if closing_session is not None else None
            await self._scope.remember_round(
                batch, speech=result.get("speech"), batch_persisted=batch_persisted, scope_pk=scope_pk
            )
            # 本轮台词派发与补记都完成后才登记结束请求的读取：结束工具只登记、不立即结束，
            # 否则同一步并列说的那句台词会按"开窗时的场次已下播"作废
            wrapup_end_requested = _ROUND_WRAPUP_END_REQUESTED.get()
        finally:
            _ROUND_WRAPUP_END_REQUESTED.reset(end_token)
            _ROUND_BATCH_NAMES.reset(batch_names_token)
            ROUND_TRIGGER_CAUSE.reset(cause_token)
            _ROUND_LIVE_EPOCH.reset(live_token)
            _CLOSING_SESSION.reset(token)
        if wrapup_end_requested:
            await self._finish_wrapup_end()
        return result

    async def _finish_wrapup_end(self) -> None:
        """主播收尾后结束场次（结束工具登记的请求在本轮收场时落到这里）。"""
        if self._session_manager is None:
            self._logger.warning("主播请求收场结束，但场次管理器未装配，无法结束场次")
            return
        if not self._is_wrapup_in_progress():
            self._logger.info("收场结束请求落地时已不在准备下播中（被取消或场次已结束），不再结束场次")
            return
        closed = await self._session_manager.close_session(reason="主播收尾后结束")
        if not closed:
            self._logger.info("主播收场结束请求落地时场次已不可结束（已结束或行已不存在）")

    def _round_session_still_live(self) -> bool:
        """本轮说完时还能不能出声：候场或临时维护中一律禁声；开窗时没在直播或这是道别轮的一律能；
        开窗时在直播的，要那一场还在播（没下播、也没换成下一场）。"""
        if self._maintenance_active or self._is_prelive_active():
            return False
        epoch = _ROUND_LIVE_EPOCH.get()
        return epoch is None or (self._live_active and self._live_guard.is_epoch_current(epoch))

    def _estimate_avg_interval_ms(self) -> Optional[float]:
        """估算缓冲内消息平均间隔（供 idle 补偿公式使用）。"""
        buf = self._buffer
        if buf.size < 2:
            return None
        span = buf.last_arrival_ms - buf.first_arrival_ms
        if span <= 0:
            return None
        return span / (buf.size - 1)
