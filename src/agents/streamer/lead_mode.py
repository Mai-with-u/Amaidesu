"""主播 Agent 动态主从簇：主控权幂等评估与切换、周期巡检、交权记忆摘要组装、实况解说
直通 Replier（防抖 / 同轮去重 / 死亡代际拦截）、跨端便条分流与工具可见名单跟随。
"""

from __future__ import annotations

import asyncio
import re
from typing import (
    Any,
    Dict,
    List,
    Optional,
)

from src.modules.maigo_sync.board import render_board_messages_for_prompt
from src.modules.agents.lead import (
    CommentaryAck,
    CommentaryRequest,
    LeadHandoverContext,
)
from src.modules.events.payloads.agents import AgentLeadChangedPayload
from src.modules.utils.task_utils import spawn_background_task
from src.modules.storage.models.social_facts import is_social_fact_resident
from src.modules.types.game_save import GameSave

from .enter_welcome import _extract_commentary_players
from .plan import DecisionPlan
from .planner_context import age_text
from .replier import CommentaryNameGuard
from .speech_dispatcher import SPEECH_PRIORITY_HIGHLIGHT, SPEECH_PRIORITY_NORMAL
from .planner_render import render_social_facts
from .tools.reply_tool import coerce_emotion


# 周期巡检触发自动切权的最小重试间隔（毫秒）：游戏拒收或未就绪时不按 300ms tick 高频刷交权
_LEAD_SYNC_RETRY_INTERVAL_MS = 5_000

# 主播主动收回或人工显式覆盖的切权原因：与游戏断连/故障引起的被动降级区分（被动降级需唤醒主播圆场）
_INTENTIONAL_RECLAIM_REASONS = frozenset(
    {
        "live_ended",
        "rundown_changed",
        "streamer_stop",
        "lead_mode_streamer_only",
        "manual_override",
    }
)

# 便条正文"名字(名字)"式括号并列：括号前是一个连续短词（非空、不含括号和空白），
# 括号内也是非空、不含括号的一段话，全角/半角括号都算
_PAIRED_NAME_BRACKETS_PATTERN = re.compile(r"([^\s（）()]+)\s*[（(]([^（）()]+)[）)]")

# 便条正文命中括号并列双名时在回投文本末尾追加的核对提示。写便条的一方（含麦麦自己在 MaiGO 侧
# 创建的便条）可能把同一个人的账号名与常用称呼合并写成"晴猫(UneatenFish)"，也可能把两个人并在一起；
# 回投这一侧核对不了，按定案只追加一句提醒、不替她判断是同一人还是两个人，也不修改正文。
_PAIRED_NAME_CHECK_HINT = (
    "（注意：正文里出现了“X(Y)”式括号并列的两个名字，是同一个人还是两个人未核对——眼前玩家是谁以游戏感知实体名为准）"
)


def has_paired_name_brackets(text: str) -> bool:
    """判定便条正文里是否有"名字(名字)"式括号并列（全角/半角括号都算）。

    名字只按形状判定：括号前是连续短词（非空、不含括号和空白）、括号内也是非空、不含括号的一段话。
    刻意不判断两个名字是不是同一个人——"晴猫(春河晴)"式同人别名并列与"晴猫(UneatenFish)"式
    两人并列在这道判定里同形，核对交给她按感知实体名做。
    """
    return any(match.group(2).strip() for match in _PAIRED_NAME_BRACKETS_PATTERN.finditer(str(text or "")))


class StreamerLeadModeMixin:
    """动态主从：切权、交权摘要、实况解说与跨端便条。"""

    @property
    def is_game_lead_active(self) -> bool:
        """当前是否处于游戏自主主控态（只读只读观察者）。"""
        return self._is_game_lead_active()

    def _is_game_lead_active(self) -> bool:
        """当前是否由自主游戏 Agent 持有主控权（未注入协调器时恒 False）。"""
        return self._lead_coordinator is not None and self._lead_coordinator.is_game_lead

    def _active_game_lead_agent(self) -> Optional[str]:
        """返回当前主控游戏 Agent 注册名；主播主控态返回 None。"""
        if not self._is_game_lead_active() or self._lead_coordinator is None:
            return None
        return self._lead_coordinator.active_lead_agent

    def _on_spoken_echo(self, text: str, ts_ms: int, source: str) -> None:
        """发声出口每播出一句台词后，经协调器零唤醒同步给当前主控游戏侧防复读。"""
        if not self._lead_hooks_bound or self._lead_coordinator is None:
            return
        self._lead_coordinator.publish_spoken_echo(text, source=source, timestamp_ms=ts_ms)

    async def sync_lead_mode(self, *, reason: str = "manual_sync") -> None:
        """公开同步入口：根据当前开播态、流程单模式、配置开关与候选就绪态幂等对齐主控权。"""
        await self._sync_lead_mode(reason=reason)

    async def _on_lead_agent_ready(self, agent_name: str, reason: str) -> None:
        """候选自主游戏就绪通知回调：按现行开播态、流程单模式与覆盖策略幂等重评主控切换。

        触发条件：游戏侧在 live.started 后置位就绪或 MCP 重连恢复后经 LeadCoordinator 广播；
        若主播自身尚在执行 _on_live_started 初始化则直接返回，由初始化末尾统一调用 _sync_lead_mode，
        确保交权记忆摘要必定包含最新流程单与记忆摘要，且全路径严守 live_active/lead_mode/override/in_talk/in_closing 门禁。
        """
        del agent_name
        if not self._running or not self._lead_hooks_bound or self._live_guard.is_live_starting:
            return
        await self._sync_lead_mode(reason=reason)

    async def _maybe_periodic_lead_sync(self) -> None:
        """周期巡检健康恢复与状态对齐：检测到应切换时按防抖节奏调用 ``_sync_lead_mode``。"""
        # 未运行、动态主从回调尚未绑定或开播初始化仍在进行中时禁止抢跑交权
        if not self._running or not self._lead_hooks_bound or self._live_guard.is_live_starting:
            return
        coord = self._lead_coordinator
        if coord is None:
            return
        dynamic_enabled = self.typed_config.lead_mode == "dynamic"
        in_talk = self._rundown_coord.current_segment_mode() == "talk"
        in_closing = self._live_guard.is_closing
        override = coord.override

        should_reclaim = (
            not self._live_active
            or in_closing
            or not dynamic_enabled
            or override == "streamer"
            or (override == "auto" and in_talk)
        )
        if should_reclaim:
            if coord.is_game_lead:
                await self._sync_lead_mode(reason="periodic_sync")
            return

        ready = coord.ready_lead_agents()
        # 兜底检测：当前主控游戏已静默不再就绪（含 ready 为空）时立即触发不可用降级收权并唤醒圆场
        if coord.is_game_lead and coord.active_lead_agent not in ready:
            active_lead = coord.active_lead_agent
            if active_lead:
                summary = await coord.notify_agent_unavailable(active_lead, reason="game_unavailable")
                self._record_handover_summary_fallback(active_lead, summary)
            return
        # 准备下播中不向游戏新交主控权：门禁本身在 _sync_lead_mode（它也会挡住），这里提前
        # 返回是为了不占用巡检的重试防抖时间戳——取消后下一次巡检就能恢复交权，不必再等一个间隔
        if self._is_wrapup_in_progress():
            return
        if not ready:
            return
        if override not in ("auto", "streamer"):
            needs_enter = override in ready and not coord.is_agent_leading(override)
        else:
            needs_enter = not (coord.is_game_lead and coord.active_lead_agent in ready)
        if not needs_enter:
            return
        now = self._clock()
        if self._last_lead_sync_attempt_ms and (now - self._last_lead_sync_attempt_ms) < _LEAD_SYNC_RETRY_INTERVAL_MS:
            return
        self._last_lead_sync_attempt_ms = now
        await self._sync_lead_mode(reason="periodic_sync")

    async def _sync_lead_mode(self, *, reason: str) -> None:
        """评估并幂等同步当前动态主从态（进入游戏主控或收回主播主控）。

        触发条件与执行顺序：
        1. 同步 ``lead_mode`` 配置开关到协调器；
        2. 若未开播、正处收尾道别、配置为 ``streamer_only``、人工覆盖锁定 ``streamer``，
           或自动模式下流程单处于 ``talk`` 环节 → 当前在游戏主控则立即收权并记下收尾摘要；
        3. 若当前主控游戏已静默不再就绪（含候选为空）→ 兜底上报不可用降级回主播并唤醒圆场；
        4. 若全部条件满足且存在就绪的自主领航游戏候选 → 组装只读交权记忆摘要并交权给目标游戏。
        """
        coord = self._lead_coordinator
        if coord is None:
            return
        dynamic_enabled = self.typed_config.lead_mode == "dynamic"
        if hasattr(coord, "set_enabled"):
            coord.set_enabled(dynamic_enabled)

        in_talk = self._rundown_coord.current_segment_mode() == "talk"
        in_closing = self._live_guard.is_closing
        override = coord.override

        # 任一前提不满足时收回主播主控（人工锁定具体游戏时允许跨越 talk 环节，但下播/道别/禁用仍必收权）
        must_reclaim = (
            not self._live_active
            or in_closing
            or not dynamic_enabled
            or override == "streamer"
            or (override == "auto" and in_talk)
        )
        if must_reclaim:
            if coord.is_game_lead:
                prev_lead = coord.active_lead_agent or ""
                reclaim_reason = reason if dynamic_enabled else "lead_mode_streamer_only"
                summary = await coord.reclaim_streamer_lead(reason=reclaim_reason)
                self._record_handover_summary_fallback(prev_lead, summary)
            return

        ready = coord.ready_lead_agents()
        # 兜底检测：当前主控游戏已静默不再就绪（含 ready 为空）时立即上报不可用并降级回主播圆场
        if coord.is_game_lead and coord.active_lead_agent not in ready:
            active_lead = coord.active_lead_agent
            if active_lead:
                summary = await coord.notify_agent_unavailable(active_lead, reason="game_unavailable")
                self._record_handover_summary_fallback(active_lead, summary)
            return
        # 准备下播中不向游戏新交主控权：已在主控的不收（它正在收尾），不在主控的不交；
        # 取消或结束后恢复正常评估
        if self._is_wrapup_in_progress():
            return
        if not ready:
            return

        target_agent: Optional[str]
        if override not in ("auto", "streamer"):
            if override not in ready or coord.is_agent_leading(override):
                return
            target_agent = override
        else:
            if coord.is_game_lead and coord.active_lead_agent in ready:
                return
            if len(ready) != 1:
                self._logger.warning(f"存在多个就绪自主领航游戏候选 {ready}，自动模式不盲选，维持主播主控")
                return
            target_agent = ready[0]

        handover_ctx = await self._build_lead_handover_context(target_agent)
        if not handover_ctx.reason:
            handover_ctx = handover_ctx.model_copy(update={"reason": reason})
        entered = await coord.request_game_lead(handover_ctx, target=target_agent, reason=reason)
        if entered:
            self._last_lead_sync_attempt_ms = 0

    def _record_handover_summary_fallback(self, prev_lead: str, summary: str) -> None:
        """若协调器替身未回调 ``_on_lead_changed``，兜底把收权摘要记进游戏近况（同文幂等去重）。"""
        cleaned = (summary or "").strip()
        if not cleaned or not prev_lead or cleaned == self._last_recorded_handover_summary:
            return
        self._last_recorded_handover_summary = cleaned
        ts = self._clock()
        self._game_timeline.record_event(prev_lead, "lead_handover", f"游戏交回主控收尾摘要：{cleaned}", ts)
        if self._mouth is not None:
            self._mouth.note_game(f"游戏收尾：{cleaned}")

    def _refresh_rundown_tool_visibility(self) -> None:
        """主控切换后刷新 rundown_control 的可见名单（环节推进归当场主控）。

        Provider 的 ``visible_to`` 在 ``list_tools`` 时按当前主控态现算，注册表
        侧的快照经 ``refresh_provider_tools`` 重算登记；未注册工具清单（预启动
        窗口/未注入注册表）或刷新失败不阻断主控切换主链。
        """
        if self._tool_registry is None or self._rundown_tool_provider is None:
            return
        try:
            self._tool_registry.refresh_provider_tools(self._rundown_tool_provider)
        except Exception as exc:  # noqa: BLE001 - 名单刷新失败不阻断主控切换
            self._logger.warning(f"刷新 rundown_control 可见名单失败: {exc}", exc=True)

    def _refresh_memory_correct_tool_visibility(self) -> None:
        """主控切换后刷新 streamer_memory_correct 的可见名单（场内记忆更正跟随当场主控）。"""
        if self._tool_registry is None or self._memory_correct_tool_provider is None:
            return
        try:
            self._tool_registry.refresh_provider_tools(self._memory_correct_tool_provider)
        except Exception as exc:  # noqa: BLE001 - 名单刷新失败不阻断主控切换
            self._logger.warning(f"刷新 streamer_memory_correct 可见名单失败: {exc}", exc=True)

    def _refresh_maigo_tool_visibility(self) -> None:
        """主控切换后刷新 MaiGO 跨端实时工具可见名单（跟随当场主控开放给领航游戏 Agent）。"""
        if self._tool_registry is None or self._maigo_tool_provider is None:
            return
        try:
            self._tool_registry.refresh_provider_tools(self._maigo_tool_provider)
        except Exception as exc:  # noqa: BLE001 - 名单刷新失败不阻断主控切换
            self._logger.warning(f"刷新 maigo 跨端工具可见名单失败: {exc}", exc=True)

    def _is_self_signal_requester(self, requester: str) -> bool:
        """判断实时信令的发送方是否为主播本人（严格按角色名忽略大小写与首尾空白精确匹配，避免误伤名字前缀相近的观众）。"""
        bot_name = str(getattr(getattr(self.typed_config, "persona", None), "bot_name", "") or "").strip()
        cleaned = (requester or "").strip()
        return bool(bot_name and cleaned and cleaned.casefold() == bot_name.casefold())

    async def _on_maigo_live_signal(self, sig: Any) -> bool:
        """将副屏 QQ 群的实时事项或群友轻想法按当前主控态精准送达前线（不破坏前缀缓存）。

        触发条件：MaiGOBridge 经 SSE 或心跳游标拉到新的 ``to_live`` 信令时回调；
        执行顺序：按 ``kind`` 区分亲口答应的事项（``action``/``note`` -> ``self_note``）与群友顺口提的轻想法
        （``idea`` -> ``group_idea``，远低于 SC 与答应事项，不强制采纳也不要求结单） -> 若当前由游戏 Agent
        自主领航则直达 LeadCoordinator 建议通道 -> 否则走 StreamerAgent.receive_prompt 唤醒主播。
        """
        sig_id = int(getattr(sig, "id", 0) or 0)
        kind = str(getattr(sig, "kind", "action") or "action").strip().lower()
        content = str(getattr(sig, "content", "") or "").strip()
        requester = str(getattr(sig, "requester", "") or "").strip()
        if sig_id <= 0 or not content:
            return False

        # 群友轻想法：明确标为低权重顺口参考，不打断主线，也不要求调用 maigo_update_note 结单回传
        if kind == "idea":
            # 主播本人发到群里的感想经由群消息回流为 idea 时直接吞掉并标记已消费，避免"自己提醒自己去玩"。
            if self._is_self_signal_requester(requester):
                self._logger.info(f"忽略本人发出的群友轻想法 #{sig_id} 并标记已消费: {content[:50]}")
                return True
            who = f"群友{requester}" if requester else "群友"
            idea_text = f"{who}在群里随口提了个想法：{content}"
            if self._is_game_lead_active() and self._lead_coordinator is not None:
                try:
                    res = await self._lead_coordinator.send_suggestion(idea_text, source="group_idea")
                    if isinstance(res, dict) and res.get("accepted"):
                        self._logger.info(f"跨端群友轻想法 #{sig_id} 已低权送达游戏前线: {content[:50]}")
                        return True
                except Exception as exc:  # noqa: BLE001 - 游戏前线投递失败回落主播提醒队列
                    self._logger.warning(f"跨端群友轻想法 #{sig_id} 投递游戏前线失败，改投主播队列: {exc}", exc=True)
            delivered = self.receive_prompt(
                content=(
                    f"[群友提到的想法] {idea_text}"
                    "（优先级明显低于直播间 SC 和群里刚答应的事，与普通弹幕灵感同级；"
                    "顺路且觉得好玩再采纳，不想做直接略过，无需回传结单）"
                ),
                source="group_idea",
            )
            if delivered:
                self._logger.info(f"跨端群友轻想法 #{sig_id} 已低权投递至主播提醒队列: {content[:50]}")
            return delivered

        who = f"（QQ 端署名：{requester}）" if requester else ""
        # 补充说明可以澄清旧事项，不能据此再派一份相同的活。
        purpose = "补充说明" if kind == "note" else "待办"
        note_text = f"便条 #{sig_id}{who}：[{purpose}] {content}"
        if kind == "action":
            note_text += "（追问与交图用 maigo_update_note 的 reply 按编号回原群，核实对象并完成全部要求再结单；撤回时用 deferred 写明已按对方要求取消）"
        if has_paired_name_brackets(content):
            note_text += _PAIRED_NAME_CHECK_HINT
        if self._is_game_lead_active() and self._lead_coordinator is not None:
            try:
                res = await self._lead_coordinator.send_suggestion(note_text, source="self_note")
                if isinstance(res, dict) and res.get("accepted"):
                    self._logger.info(f"跨端实时事项 #{sig_id} 已直达主控游戏前线: {content[:50]}")
                    return True
            except Exception as exc:  # noqa: BLE001 - 游戏前线投递失败回落主播提醒队列
                self._logger.warning(f"跨端实时事项 #{sig_id} 投递游戏前线失败，改投主播队列: {exc}", exc=True)
        delivered = self.receive_prompt(
            content=f"[QQ 端转述] {note_text}（用 maigo_update_note 同步办理结果）",
            source="self_note",
        )
        if delivered:
            self._logger.info(f"跨端实时事项 #{sig_id} 已投递至主播提醒队列: {content[:50]}")
        return delivered

    async def _on_maigo_board_messages(self, entries: List[Any]) -> bool:
        """将留言板新留言整批渲染为一段提醒并按当前主控态投递（返回值仅影响留档判断，不重复投递）。

        触发条件：MaiGOBridge 拉到提及本端的未读留言时回调（签出简报里的留言走常驻摘要段，不经此处）；
        执行顺序：渲染整批 -> 游戏自主主控态直达 LeadCoordinator 建议通道 -> 否则走 StreamerAgent.receive_prompt。
        """
        if not entries:
            return False
        rendered = render_board_messages_for_prompt(list(entries))
        if not rendered:
            return False
        text = f"留言板 {len(entries)} 条新留言：\n{rendered}"
        if self._is_game_lead_active() and self._lead_coordinator is not None:
            try:
                res = await self._lead_coordinator.send_suggestion(text, source="board_message")
                if isinstance(res, dict) and res.get("accepted"):
                    self._logger.info(f"留言板 {len(entries)} 条新留言已直达主控游戏前线")
                    return True
            except Exception as exc:  # noqa: BLE001 - 游戏前线投递失败回落主播提醒队列
                self._logger.warning(f"留言板留言投递游戏前线失败，改投主播队列: {exc}", exc=True)
        delivered = self.receive_prompt(content=text, source="board_message")
        if delivered:
            self._logger.info(f"留言板 {len(entries)} 条新留言已投递至主播提醒队列")
        return delivered

    async def _forward_open_maigo_signals_to_game_lead(self) -> None:
        """切入游戏自主主控态时，把本场尚未结案的跨端便条带给新领航的游戏 Agent，防切权丢单。"""
        if self._maigo_agent_view is None or self._lead_coordinator is None or not self._is_game_lead_active():
            return
        open_fn = getattr(self._maigo_agent_view, "open_live_signals", None)
        if not callable(open_fn):
            return
        open_sigs = list(open_fn() or ())
        if not open_sigs:
            return
        # 逐条保留编号，后续更正只替换对应的事项。
        for sig in open_sigs[:5]:
            await self._on_maigo_live_signal(sig)

    def _reset_commentary_state(self) -> None:
        """清空主播侧实况解说闸门锚点及进房欢迎的近期活动快照，供开播、下播及主控切换共用。"""
        self._commentary_gate.reset()
        self._enter_welcome.clear_activity()
        self._enter_welcome.clear_danger()
        self._clear_game_wrapup_announcement()

    def _on_lead_changed(self, payload: AgentLeadChangedPayload) -> None:
        """动态主从状态变更监听：记录进入时刻、写入收权摘要，并在游戏故障被动降级时唤醒主播圆场。"""
        ts = payload.timestamp_ms or self._clock()
        # 环节推进与场内记忆更正工具跟随主控：名单切换（游戏主控态并入主控游戏 Agent、收权后移除）
        self._refresh_rundown_tool_visibility()
        self._refresh_memory_correct_tool_visibility()
        self._refresh_maigo_tool_visibility()
        if payload.mode == "game":
            self._game_lead_entered_ms = ts
            self._last_silence_nudge_ms = None
            self._last_recorded_handover_summary = ""
            # 切入游戏主控时清空上任主控滞留的解说缓冲与同轮防抖锚点，避免旧要点串台或同轮号误拦
            self._reset_commentary_state()
            # 游戏自主接管本环节后，清掉切环节瞬间挂起的旧 rundown/game 主动信号，避免未来被动降级时误触发旧开场白
            self._proactive_signals.clear_superseded_by_game_lead()
            # 若本场还有未结案的跨端便条，异步同步给刚接手领航的游戏 Agent 防切权失忆
            if self._maigo_agent_view is not None:
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    pass
                else:
                    spawn_background_task(
                        self._forward_open_maigo_signals_to_game_lead(),
                        logger=self._logger,
                        tasks=self._memory_tasks,
                        label="StreamerAgent.forward_maigo_signals_on_lead",
                    )
            self._logger.info(f"主播切换为轻从模式：当前由 '{payload.lead_agent}' 自主主控（reason={payload.reason}）")
            return

        # 游戏主控 → 主播主控：取消轻量欢迎通道、清进入锚点与静默提醒冷却、清解说防抖缓冲、记收尾摘要；
        # 若属开播期异常被动降级则唤醒主播圆场
        if payload.previous_lead and payload.previous_lead != self.name:
            self._cancel_enter_welcome_sync()
            self._game_lead_entered_ms = None
            self._last_silence_nudge_ms = None
            self._reset_commentary_state()
            summary = (payload.handover_summary or "").strip()
            if summary:
                self._last_recorded_handover_summary = summary
                self._game_timeline.record_event(
                    payload.previous_lead,
                    "lead_handover",
                    f"游戏交回主控收尾摘要：{summary}",
                    ts,
                )
                if self._mouth is not None:
                    self._mouth.note_game(f"游戏收尾：{summary}")
            reason = (payload.reason or "").strip()
            is_intentional = reason in _INTENTIONAL_RECLAIM_REASONS or reason.startswith("manual")
            if self._live_active and not is_intentional:
                self._game_timeline.record_event(
                    payload.previous_lead,
                    "lead_fallback",
                    f"游戏 {payload.previous_lead} 暂时不可用（{reason or 'game_unavailable'}），"
                    "主控权已自动交回主播，可自然圆场陪观众聊天",
                    ts,
                )
                self._proactive_signals.set_game()
                self._notify_fresh_input()
                self._logger.warning(
                    f"游戏 '{payload.previous_lead}' 异常退出主控（reason={reason}），已降级回主播主控并唤醒圆场"
                )

    async def _build_lead_handover_context(self, target_agent: str) -> LeadHandoverContext:
        """构建交给自主领航游戏 Agent 的只读现场记忆摘要（复用现有记忆摘要与社交事实视图，零游戏名硬编码）。"""
        segment = self._rundown_coord.current_segment()
        segment_id = segment.id if segment is not None else ""
        segment_title = segment.title if segment is not None else ""
        segment_goal = segment.task_description if segment is not None else ""
        segment_notes = (segment.notes or "").strip() if segment is not None else ""
        expected_ms = int(segment.expected_ms) if segment is not None else 0
        rundown_finished = self._rundown_coord.is_finished()

        # 只读刷新存档信息，取目标游戏当前存档名
        self._sync_current_saves()
        save = self._current_saves.get(target_agent)
        save_name = save.name if save is not None and save.name else ""

        # 复用现有记忆摘要（未了结承诺、上一场档案、运营备注）+ 该游戏当前存档的社交事实
        if not self._memory_brief_text and self._commitments_repo is not None and self._archive_repo is not None:
            await self._refresh_memory_brief()
        brief_parts: List[str] = []
        if self._memory_brief_text.strip():
            brief_parts.append(self._memory_brief_text.strip())

        social_block = await self._read_handover_social_facts(target_agent, save)
        if social_block:
            brief_parts.append(social_block)

        return LeadHandoverContext(
            segment_id=segment_id,
            segment_title=segment_title,
            segment_goal=segment_goal,
            segment_notes=segment_notes,
            rundown_finished=rundown_finished,
            expected_ms=expected_ms,
            save_name=save_name,
            memory_brief="\n\n".join(brief_parts),
            operator_notes=list(self._pending_operator_notes),
            recent_speech=self._spoken_log.recent_texts(limit=3),
        )

    async def _read_handover_social_facts(self, target_agent: str, save: Optional[GameSave]) -> str:
        """按目标游戏与当前存档只读拉取社交事实并复用既有渲染函数拼成紧凑段；读不到返回空串。"""
        if self._social_fact_repo is None or not target_agent:
            return ""
        try:
            save_id = save.id if save is not None and save.known else None
            raw_facts = await self._social_fact_repo.list_active_facts(game=target_agent, save_id=save_id)
            resident = [fact for fact in raw_facts if is_social_fact_resident(fact)]
            if not resident:
                return ""
            return render_social_facts(resident, self._clock(), age_text)
        except Exception as exc:  # noqa: BLE001 - 社交事实读取失败不阻断交权记忆摘要组装
            self._logger.warning(f"构建交权记忆摘要读取 '{target_agent}' 社交事实失败（已省略）: {exc}", exc=True)
            return ""

    async def _handle_game_commentary(self, req: CommentaryRequest) -> CommentaryAck:
        """受理主控游戏侧发来的实况解说素材，直通轻量 Replier 润色并送入统一发言管线（严禁走重型 Planner）。

        本方法只做编排：候场/维护与直播态的前置拦截在方法头，其余全部闸门判定
        （死亡代际拦截、同轮二连发防抖、短间隔重复摘要防抖、最小出声间隔防抖）
        内聚在解说闸门 ``_commentary_gate`` 的受理凭据上，本方法按凭据的放行
        结论调 Replier 润色并经 SpeechDispatcher.dispatch 出声。
        """
        summary = (req.summary or "").strip()
        if not summary:
            return CommentaryAck(accepted=False, spoken=False, reason="empty_summary")
        if not self._live_active:
            self._logger.debug(f"未在直播中，已拦截游戏实况解说: {summary[:40]!r}")
            return CommentaryAck(accepted=False, spoken=False, reason="not_live")
        if self._maintenance_active or self._is_prelive_active():
            self._logger.debug(f"处于候场或临时维护中，已拦截游戏实况解说: {summary[:40]!r}")
            return CommentaryAck(accepted=False, spoken=False, reason="maintenance_or_prelive")

        # 收尾宣告与突发高优、纠偏同样穿透防抖：它是收尾轮正在等待的必达素材，
        # 距上次出声不足最小间隔时也要照常播出，否则收尾轮等不到、退回规划器自写
        bypass_debounce = req.urgency == "high" or req.correction or req.wrapup_announcement
        suppress_death = getattr(self, "_suppress_duplicate_death_commentary", None)
        if not req.correction and req.urgency != "high" and callable(suppress_death) and suppress_death(summary):
            self._logger.info(f"同一死亡已由即时反应说明，普通解说不再重复: {summary[:40]!r}")
            return CommentaryAck(accepted=True, spoken=False, reason="death_already_explained")
        async with self._commentary_gate.admit() as admission:
            now = self._clock()
            game_name = (req.game or "").strip() or "game"
            self._note_game_activity(game_name)
            min_interval_ms = self.typed_config.game_lead_commentary_min_interval_ms
            req_round_id = (req.round_id or "").strip()

            # 死前普通解说拦截（入口闸）：生成于死亡时刻之前或在等锁期间遇死亡的普通解说直接丢弃，不污染近况也不播报
            if not bypass_debounce and admission.stale_before_death(req.timestamp_ms):
                self._logger.info(f"实况解说生成于角色死亡之前，已拦截防时间倒流: {summary[:40]!r}")
                return CommentaryAck(accepted=True, spoken=False, reason="stale_before_death")

            # 同轮二连发防抖：同一游戏推理轮次已播报过解说时，普通重复/延续解说不再记录也不触发 throttled_recorded；
            # 高紧急度、显式纠偏、同轮新玩家互动（about_player）或明确状态转折（误拆澄清/放弃改道/故障定位）按上限豁免放行；
            # 未带 round_id 但仍在短防抖窗内重复提交与刚播报内容实质重复的普通解说，同样直接去重忽略
            used_normal_exempt = False
            if not bypass_debounce and req_round_id:
                same_round_blocked, used_normal_exempt = admission.same_round_hit(req_round_id, req)
                if same_round_blocked:
                    self._logger.debug(f"实况解说命中同轮二连发防抖（round_id={req_round_id}），跳过重复记录与播报")
                    return CommentaryAck(accepted=True, spoken=False, reason="same_round_deduped")
            if (
                not bypass_debounce
                and not used_normal_exempt
                and admission.duplicate_recent_summary(summary, now, min_interval_ms)
            ):
                self._logger.debug(
                    f"实况解说命中短间隔重复摘要防抖（{now - admission.last_spoken_ms}ms < {min_interval_ms}ms），已去重忽略"
                )
                return CommentaryAck(accepted=True, spoken=False, reason="same_round_deduped")

            commentary_ts = req.timestamp_ms or now
            self._game_timeline.record_event(game_name, "commentary", summary, commentary_ts)
            self._enter_welcome.note_activity(summary, at_ms=commentary_ts)
            if self._mouth is not None:
                self._mouth.note_game(summary)

            # 普通实况解说防抖：距上次任意出声不足最小间隔时仅记入游戏近况，不把陈旧摘要堆积喂给后续回复器；
            # 突发高优（urgency == "high"）、即时纠偏（correction=True）或已获同轮高价值转折/互动豁免的解说直接穿透防抖立即播报
            last_speech_ms = self._room_state.last_speech_ms
            if (
                not bypass_debounce
                and not used_normal_exempt
                and min_interval_ms > 0
                and last_speech_ms is not None
                and (now - last_speech_ms) < min_interval_ms
            ):
                self._logger.debug(
                    f"实况解说命中最小出声间隔防抖（{now - last_speech_ms}ms < {min_interval_ms}ms），仅记近况不播报"
                )
                return CommentaryAck(accepted=True, spoken=False, reason="throttled_recorded")

            emotion, emotion_note = coerce_emotion(req.mood)
            if emotion_note:
                self._logger.debug(f"实况解说情绪归一化: {emotion_note}")
            intensity = 0.7 if req.urgency == "high" else 0.5
            plan = DecisionPlan(
                should_reply=True,
                target=None,
                topic_summary=summary,
                reply_guidance=(
                    "把这条要点讲成她在直播间当口会说出口的话：像随口说出的一句话，带上她自己此刻的反应；"
                    "要点里的事实、点名的玩家与对象及其归属、否定、比较方向、进行态与打算照原样保留；"
                    "把甲的主意或言行说成乙的属于改动事实；"
                    "要点里的数字只有它本身是重点时才说出口，专有名词保留原样；"
                    "要点没带的情绪不硬加，也不编造它没有的记忆、意图与事实"
                ),
                emotion=emotion,
                intensity=intensity,
            )
            raw_reply_to = (req.about_player or "").strip()
            players_by_key = await self._load_active_players_by_key()
            reply_to, mentioned_names, name_aliases = _extract_commentary_players(summary, raw_reply_to, players_by_key)
            recent_speeches = self._spoken_log.recent_texts(limit=8)
            # 已生成未出口的在途台词并入守卫比对：前一句还在等播放空档时这一句不能照抄（场115 实证）
            pending_speeches = self._speech.staged_texts()

            # 同伴称呼保护名单：要点涉及的同伴、已登记别名与活跃同伴表交给 Replier 解说通路，
            # 张冠李戴检测与重试决策在 Replier 内统一执行，本层不再自带重试循环
            name_guard = (
                CommentaryNameGuard(
                    summary=summary,
                    mentioned_names=tuple(mentioned_names),
                    name_aliases=name_aliases,
                    players_by_key=players_by_key,
                )
                if mentioned_names
                else None
            )

            # 净化盲人回复器输入面：只给本轮这一条干净解说要点 + 防复读最近口播（及必要的 reply_to），
            # 剥离过时流程单文本与陈旧节流堆积，避免盲人回复器被陈旧上下文带偏
            try:
                generated = await self._replier.generate(
                    plan=plan,
                    batch=[],
                    history=[],
                    rundown=None,
                    state_facts="",
                    recent_speeches=recent_speeches,
                    pending_speeches=pending_speeches,
                    reply_to=reply_to,
                    speech_mode="play",
                    commentary=True,
                    name_guard=name_guard,
                )
            except Exception as exc:  # noqa: BLE001 - 解说润色异常隔离，不反噬主控游戏循环
                self._logger.exception(f"实况解说调用 Replier 异常: {exc}")
                return CommentaryAck(accepted=True, spoken=False, reason=f"replier_error: {type(exc).__name__}")

            # 死前普通解说拦截（润色后闸）：润色挂起期间若角色死亡，整句作废不出口也不入 TTS 队列
            if not bypass_debounce and admission.died_since_entry():
                self._logger.info(f"实况解说润色期间角色已死亡，拦截死前过时台词不出口: {summary[:40]!r}")
                return CommentaryAck(accepted=True, spoken=False, reason="stale_before_death")

            if not generated or not isinstance(generated, dict):
                return CommentaryAck(accepted=True, spoken=False, reason="replier_empty_or_filtered")

            # 张冠李戴重试后仍错：Replier 已在解说通路内重调一次并安全丢弃，本层只翻译丢弃回执原因
            if generated.get("name_guard_dropped"):
                return CommentaryAck(accepted=True, spoken=False, reason="player_name_mismatch")

            raw_speech = str(generated.get("speech") or "").strip()
            if not raw_speech:
                return CommentaryAck(accepted=True, spoken=False, reason="empty_speech")

            if self._maintenance_active or self._is_prelive_active():
                self._logger.info(f"实况解说润色期间进入候场/维护，拦截出口: {summary[:40]!r}")
                return CommentaryAck(accepted=True, spoken=False, reason="maintenance_or_prelive")

            # 外层极端长文熔断与敏感词兜底：与 Replier 复用同一熔断口径，保护同伴称呼（含已登记别名）不被二次裁句误丢
            required_names = list(mentioned_names)
            final_speech = self._guard_replier_speech(
                raw_speech,
                reply_to=reply_to,
                required_names=required_names,
                name_aliases=name_aliases,
                log_label="实况解说",
            )
            if final_speech is None:
                return CommentaryAck(accepted=True, spoken=False, reason="word_filtered")
            if not final_speech:
                return CommentaryAck(accepted=True, spoken=False, reason="empty_speech")

            priority = SPEECH_PRIORITY_HIGHLIGHT if req.urgency == "high" else SPEECH_PRIORITY_NORMAL
            reply_payload: Dict[str, Any] = {
                "speech": final_speech,
                "emotion": {"name": emotion.value, "intensity": intensity},
                "llm_request_id": generated.get("llm_request_id"),
            }

            # 出口前最终闸：等待播放槽期间若切入维护/候场或角色死亡，立即拦截
            async def _abort_before_emit(candidate: str) -> Optional[str]:
                if self._maintenance_active or self._is_prelive_active():
                    self._logger.info(f"处于候场或临时维护中，出口前拦截游戏实况解说: {candidate[:40]!r}")
                    return None
                if not bypass_debounce and admission.died_since_entry():
                    self._logger.info(f"实况解说等待出口期间角色已死亡，拦截死前过时台词: {candidate[:40]!r}")
                    return None
                return candidate

            dispatched = await self._speech.dispatch(
                reply_payload,
                round_id=f"commentary_{now}",
                before_emit=_abort_before_emit,
                priority=priority,
                allow_hard_interrupt=False,
                source="game_commentary",
            )
            if dispatched is None:
                if self._maintenance_active or self._is_prelive_active():
                    return CommentaryAck(accepted=True, spoken=False, reason="maintenance_or_prelive")
                if not bypass_debounce and admission.died_since_entry():
                    return CommentaryAck(accepted=True, spoken=False, reason="stale_before_death")
                return CommentaryAck(accepted=True, spoken=False, reason="dispatch_empty")

            # 先完成所有异步记录，再在零 await 原子段内完成未送达/代际核对、锚点置位与回执返回，
            # 杜绝 remember_round 挂起期间收到 failed/dropped 或死亡事件后被旧解说事后锁死轮次
            await self._scope.remember_round([], speech=dispatched[0], batch_persisted=True)

            spoken_at = self._clock()
            dispatched_utterance_id = dispatched[2]
            self._room_state.record_speech(spoken_at)
            self._last_silence_nudge_ms = None
            if admission.undelivered_in_flight(dispatched_utterance_id):
                self._commentary_gate.release_round(reason="utterance_undelivered_in_flight", game=game_name)
                return CommentaryAck(accepted=True, spoken=False, reason="utterance_undelivered")
            # 收尾宣告已实际派发出发声：登记原文并唤醒等待中的进入收尾轮（未真正送达的
            # 路径已在上面早退，不算已宣告）
            if req.wrapup_announcement:
                self._note_game_wrapup_announcement(summary)
            if admission.dedup_epoch_changed():
                # 在途期间已发生死亡转折/主控切换/重置等释放事件：本句不锁定同轮去重，同步通知协调器防事后锁轮
                admission.notify_coordinator_round_released(game=game_name, round_id=req_round_id)
                note_death = getattr(self, "_note_commentary_death_explained", None)
                if callable(note_death):
                    note_death(summary)
                return CommentaryAck(
                    accepted=True,
                    spoken=True,
                    reason="dispatched",
                    utterance_id=dispatched_utterance_id,
                    delivery_pending=True,
                )
            admission.record_spoken(
                spoken_at_ms=spoken_at,
                summary=summary,
                utterance_id=dispatched_utterance_id,
                req=req,
                used_normal_exempt=used_normal_exempt,
            )
            note_death = getattr(self, "_note_commentary_death_explained", None)
            if callable(note_death):
                note_death(summary)
            return CommentaryAck(
                accepted=True,
                spoken=True,
                reason="dispatched",
                utterance_id=dispatched_utterance_id,
                delivery_pending=True,
            )

    def _note_game_wrapup_announcement(self, text: str) -> None:
        """登记游戏侧已派发出发声的收尾宣告原文并唤醒等待中的进入收尾轮。"""
        self._game_wrapup_announcement = (text or "").strip()
        self._game_wrapup_announcement_arrived.set()
        self._logger.info(f"已收到游戏侧收尾宣告: {self._game_wrapup_announcement[:60]}")

    def _clear_game_wrapup_announcement(self) -> None:
        """清空游戏侧收尾宣告暂存与到达信号；新一轮准备下播开始与场次边界各清一次防残留。"""
        self._game_wrapup_announcement = ""
        self._game_wrapup_announcement_arrived.clear()
