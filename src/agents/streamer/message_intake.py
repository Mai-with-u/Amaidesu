"""主播 Agent 消息入口簇：弹幕统一入口 handle_message、外部主动触发、运营递话受理与送达、
流程单环节变更分流，以及 Dashboard 调试决策门面。
"""

from __future__ import annotations

import asyncio
from typing import (
    Any,
    Dict,
    List,
    Optional,
)

from src.modules.events.names import CoreEvents
from src.modules.utils.task_utils import spawn_background_task
from src.modules.utils.time_utils import now_ms
from src.modules.events.payloads.room import RoomMessagePayload, RoomMessageUser
from src.modules.events.payloads.base import BasePayload
from src.modules.events.payloads.streamer import StreamerPromptDeliveredPayload, StreamerPromptReceivedPayload

from .trigger_cause import (
    TriggerCause,
    TriggerKind,
    TriggerSource,
)

from .round_context import (
    _REMINDER_QUEUE_MAX,
)


class StreamerMessageIntakeMixin:
    """消息入口：弹幕、递话与外部触发。"""

    async def _on_room_message_received(
        self,
        event_name: str,
        payload: RoomMessagePayload,
        source: str,
    ) -> None:
        """room.message.* 回调：推进 RoomState + 入缓冲（载荷即事件载荷，零映射）。

        danmaku / gift / super_chat / guard 全部进入决策链；强制响应与否由
        handle_message 内的强制名单按 message_type 判定，本回调不做过滤。
        """
        del event_name, source
        await self.handle_message(payload)

    async def handle_message(self, msg: RoomMessagePayload) -> None:
        """处理一条弹幕（collectors → Agent 入口；测试也可直接调）。"""
        # 候场与维护期间彻底隔离：不进缓冲、不促发决策、不更新热度。
        # 维护期间的房间消息仍由落库链路留档，只是不参与主播决策。
        if self._is_prelive_active() or self._maintenance_active:
            return
        # 命令分支（仅弹幕类型）：命中白名单 → 委派后短路，不进决策链；
        # 非命令按原路径继续（行为不变）
        if (
            msg.message_type == "danmaku"
            and self._command_router is not None
            and await self._command_router.try_dispatch(msg)
        ):
            return
        self._stats.total_messages += 1
        arrival_ms = self._clock()
        # RoomState 热度信号
        self._room_state.update(msg, now_ms=arrival_ms)
        # 强制触发判定：消息类型在强制名单内即强制
        forced = msg.message_type in self._force_message_types
        # 入缓冲
        self._buffer.add(msg, arrival_ms=arrival_ms, forced=forced)
        # 收到观众弹幕或付费消息时，立即打断正在等放行的旧自主独白，避免继续占用决策锁
        self._notify_fresh_input()
        # 普通弹幕和醒目留言仅作公开对话依据。维护期、命令与其他房间事件不转发。
        if msg.message_type in ("danmaku", "super_chat") and self._lead_coordinator is not None:
            self._lead_coordinator.publish_viewer_message(msg.user.name if msg.user else "", msg.content)
        # 弹幕一到就在后台算它的查询向量：攒批窗口几秒，组装线索时多半已算好，决策不等它
        if self._memory_cues is not None:
            await self._memory_cues.prefetch(msg)
        if self._mouth is not None:
            sender = msg.user.name if msg.user is not None else ""
            self._mouth.note_viewer(sender or "观众", msg.content)

    def trigger_external_proactive(self, topic_hint: Optional[str] = None) -> None:
        """外部 API 触发主动发言（Dashboard / API 调用）。"""
        self._proactive_signals.set_external()
        self._notify_fresh_input()
        if topic_hint:
            self._logger.info(f"外部主动发言触发: {topic_hint}")

    def _on_rundown_changed_proactive(self) -> None:
        """流程单环节变更通知（协调器回调）：按主控归属分流——游戏主控承接段或流程单结束同步游戏侧，其余归主播承接的有效环节置位发言信号。"""
        segment = self._rundown_coord.current_segment()
        is_finished = self._rundown_coord.is_finished()
        is_game_lead_segment = self._is_dynamic_game_lead_segment()
        # 人工强锁指定游戏（override 非 auto/streamer）且处于动态模式时，游戏主控可跨越 talk 段不收权
        forced_game_lead = (
            self._is_game_lead_active()
            and self._lead_coordinator is not None
            and self.typed_config.lead_mode == "dynamic"
            and self._lead_coordinator.override not in ("auto", "streamer")
        )

        # 环节推进归当场主控（与 _evaluate_proactive_round 的 _is_dynamic_game_lead_segment 口径对齐）：
        # 1) 动态游戏主控承接段或人工强锁游戏主控态：同步新环节（含备注）给游戏侧，不置位主播 rundown_pending
        #    （避免开播或切段竞态窗口产双开场白；未进入游戏主控时 publish 内部为空操作，交接记忆摘要会带环节信息）；
        # 2) 流程单已全部结束（is_finished=True，而非编辑删段造成的 segment is None）：显式通知游戏侧清空旧环节目标；
        # 3) 其余归主播承接的有效环节（talk 段、streamer_only、override=="streamer"、无自主候选场次或未装配协调器）：
        #    置位主播 rundown_pending 并立即通知新输入，触发新环节开场白。
        if segment is not None and (is_game_lead_segment or forced_game_lead):
            if self._lead_coordinator is not None:
                self._lead_coordinator.publish_rundown_update(
                    segment_id=segment.id,
                    segment_title=segment.title,
                    segment_goal=segment.task_description,
                    expected_ms=int(segment.expected_ms),
                    segment_notes=segment.notes or "",
                    rundown_finished=False,
                )
        elif is_finished:
            if self._lead_coordinator is not None:
                # 流程单已结束（无当前环节且 status == 'done'）：显式通知当前主控游戏 Agent 清除旧环节目标并重置超时提醒节流
                self._lead_coordinator.publish_rundown_update(rundown_finished=True)
        elif segment is not None:
            self._proactive_signals.set_rundown()
            self._notify_fresh_input()
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        # 开播初始化进行中（_on_live_started 正在同步存档与刷新记忆摘要）不得抢跑派发后台切权，
        # 避免将旧“未进存档”记忆摘要提前交权给游戏侧；交权由 _on_live_started 末尾统一执行
        if self._live_guard.is_live_starting:
            return
        if self._lead_coordinator is not None:
            spawn_background_task(
                self._sync_lead_mode(reason="rundown_changed"),
                logger=self._logger,
                tasks=self._memory_tasks,
                label="StreamerAgent.sync_lead_on_rundown",
            )
        next_mode = self._current_speaking_mode()
        if (
            self._memory_brief_speaking_mode
            and next_mode != self._memory_brief_speaking_mode
            and self._commitments_repo is not None
            and self._archive_repo is not None
        ):
            self._sync_current_saves()
            spawn_background_task(
                self._refresh_memory_brief(),
                logger=self._logger,
                tasks=self._memory_tasks,
                label="StreamerAgent.refresh_brief_on_mode_change",
            )

    def receive_prompt(self, *, content: str, source: str = "") -> bool:
        """接收递话（运营/跨 Agent 留言）：入提醒队列，下个决策回合必达。

        不冒充观众弹幕、不进对话历史——队列内容在决策回合入口取空，以
        【运营提醒】段注入 Planner 参考块（消费即送达，一次制）。队列
        满时拒收（返回 False）：必达语义不允许静默挤掉旧条目。
        """
        text = content.strip()
        if not text:
            self._logger.warning(f"递话内容为空，拒收（source={source or '未知'}）")
            return False
        if len(self._reminder_queue) >= _REMINDER_QUEUE_MAX:
            self._logger.warning(f"提醒队列已满（{_REMINDER_QUEUE_MAX}），拒收递话（source={source or '未知'}）")
            return False
        self._reminder_queue.append(text)
        # 运营从控制台发来的提醒除了进当窗【运营提醒】，还落成本场常驻更正提醒（本场未完不消失，下播整理按事实参考处理）
        if source in ("operator", "dashboard") and self._current_session_pk() is not None:
            self._pending_operator_notes.append(text)
        # 游戏自主主控态下运营/控制台递话额外异步转发一份非强杀建议给主控游戏侧，确保控制台指示直达前线
        if source in ("operator", "dashboard") and self._is_game_lead_active() and self._lead_coordinator is not None:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                self._logger.debug("无运行中的事件循环，跳过向主控游戏转发运营递话")
            else:
                spawn_background_task(
                    self._forward_operator_prompt_to_game_lead(text),
                    logger=self._logger,
                    tasks=self._memory_tasks,
                    label="StreamerAgent.forward_operator_prompt",
                )
        # 到达即唤醒放行等待与 flush 循环：递话不必陪弹幕批次或旧独白等完当前 tick
        self._notify_fresh_input()
        self._emit_prompt_received(text=text, source=source)
        self._logger.info(
            f"收到递话提醒（source={source or '未知'}，队列 "
            f"{len(self._reminder_queue)}/{_REMINDER_QUEUE_MAX}）：{text[:60]}"
        )
        return True

    async def _forward_operator_prompt_to_game_lead(self, text: str) -> None:
        """把运营/控制台递话以非强杀建议形式转发给当前主控游戏 Agent（异常隔离）。"""
        coord = self._lead_coordinator
        if coord is None or not self._is_game_lead_active():
            return
        try:
            await coord.send_suggestion(text, source="operator")
        except Exception as exc:  # noqa: BLE001 - 转发异常不阻断主播侧提醒主链
            self._logger.warning(f"向主控游戏转发运营递话失败（已忽略）: {exc}", exc=True)

    def _emit_prompt_received(self, *, text: str, source: str) -> None:
        """发递话到达事件（含全文原文，不截断；事件名注释见 events/names.py）。"""
        self._emit_from_sync(
            CoreEvents.STREAMER_PROMPT_RECEIVED, StreamerPromptReceivedPayload(content=text, source=source)
        )

    def _emit_from_sync(self, event_name: str, payload: BasePayload) -> None:
        """从同步入口发事件：派发任务挂到运行中的事件循环（递话受理与取空都是同步调用）。"""
        if self._event_bus is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._logger.warning(f"递话事件无运行中的事件循环可派发，本次未发 {event_name}", exc=True)
            return
        loop.create_task(self._event_bus.emit(event_name, payload, source="StreamerAgent"))

    def _drain_reminders(self) -> str:
        """取空提醒队列（决策执行器在决策回合入口调用；送达一次制）。"""
        if not self._reminder_queue:
            return ""
        items = list(self._reminder_queue)
        lines = [f"- {item}" for item in items]
        self._reminder_queue.clear()
        # 送达留痕：决策回合一取走就记一条送达事件，续播重放据此只补重启时还没送出去的
        self._emit_from_sync(CoreEvents.STREAMER_PROMPT_DELIVERED, StreamerPromptDeliveredPayload(contents=items))
        return "\n".join(lines)

    async def debug_test_decision(
        self,
        *,
        batch: Optional[List[Dict[str, str]]] = None,
        forced: bool = False,
        proactive: bool = False,
    ) -> Dict[str, Any]:
        """调试门面：手动驱动一次完整两阶段决策并回传中间产物（Dashboard 专用）。

        与真实链路的差异（有意为之，均为测试诉求）：
        - **绕过 MessageBuffer 聚合窗口**：弹幕批次直接进入决策，不等 3s 聚合；
        - **proactive=True 时绕过 ProactiveTrigger 四道限流**（proactive_enabled /
          防接龙间隔 / 每小时上限 / 话题要求）——测试"主播主动开口"不受配置卡死；
          测限流本身请走 ``trigger_external_proactive``（真实链路）；

        与真实链路的一致性（核心承诺）：Planner / Replier / 发言管线 /
        RoomState / 限流统计全部走同一份代码——本方法不复制任何决策编排逻辑，
        仅持有 ``_flush_lock`` 防止与后台 flush 循环并发决策。

        Args:
            batch: 模拟弹幕列表，元素 ``{"nickname": str, "text": str}``；
                ``proactive=True`` 时必须为空/None（主动发言无弹幕批次）。
            forced: 是否强制响应（透传 Planner 的 ``$forced``）。
            proactive: 是否主动发言决策（透传 Planner 的 ``$proactive``）。

        Returns:
            ``DecisionRoundExecutor.execute`` 的决策结果视图 + ``success`` /
            ``elapsed_ms`` 字段；入参校验失败时返回 ``success=False`` + ``error``。
        """
        if proactive and batch:
            return {
                "success": False,
                "error": "proactive 模式不接受弹幕批次（主动发言由房间状态驱动，batch 置空）",
            }
        if not proactive and not (batch and any(str(item.get("text", "")).strip() for item in batch)):
            return {"success": False, "error": "弹幕批次为空：请至少提供一条 text 非空的弹幕"}

        messages: List[RoomMessagePayload] = []
        for item in batch or []:
            text = str(item.get("text", "")).strip()
            if not text:
                continue
            nickname = str(item.get("nickname", "")).strip() or "测试观众"
            messages.append(
                RoomMessagePayload(
                    message_type="danmaku",
                    user=RoomMessageUser(id=f"debug_{nickname}", name=nickname),
                    content=text,
                    timestamp_ms=now_ms(),
                )
            )

        started_ms = now_ms()
        trigger_cause = TriggerCause(kind=TriggerKind.DASHBOARD_DEBUG, source=TriggerSource.DASHBOARD)
        try:
            async with self._flush_lock:
                # 调试注入不经 room.message 事件，观众这句不会落库；记入内存后下一轮仍能接上话
                result = await self._execute_round(
                    messages,
                    forced=forced,
                    trigger_cause=trigger_cause,
                    proactive=proactive,
                    batch_persisted=False,
                )
        except Exception as exc:
            self._logger.exception(f"调试决策执行异常: {exc}")
            return {"success": False, "error": f"debug_test_decision 执行异常: {exc}"}

        result["success"] = True
        result["elapsed_ms"] = now_ms() - started_ms
        return result
