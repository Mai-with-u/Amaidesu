"""MaiGO 同步生命周期入口：装配期事件接线与开播签出、下播签入、候场预签出的对外接口。

与播中视图（MaiGOAgentView，给 Agent 播中读取）和观测面（MaiGOSyncStatus，给观测页轮询）
按消费角色分开：本类只承载组合根与场次编排会碰到的成员。签出/签入的具体实现仍在
``CheckoutCoordinator``，本类负责总线订阅、启停与委托。
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, List, Optional, Set, Union

from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.body import BodyEventPayload
from src.modules.events.payloads.game import GamePayload
from src.modules.events.payloads.live import LiveEndedPayload, LiveStartedPayload
from src.modules.events.payloads.rundown import RundownChangedPayload
from src.modules.events.payloads.tasks import TaskChangedPayload
from src.modules.events.payloads.utterance import (
    UtteranceDroppedPayload,
    UtteranceFailedPayload,
    UtteranceFinishedPayload,
    UtterancePlaybackStartedPayload,
    UtteranceStartedPayload,
)
from src.modules.logging import get_logger
from src.modules.maigo_sync.agent_view import _MILESTONE_HEARTBEAT_MIN_GAP_MS, MaiGOAgentView
from src.modules.maigo_sync.board import BoardMessageEntry
from src.modules.maigo_sync.checkin_payload import SessionArtifacts
from src.modules.maigo_sync.checkout import (
    _ACTIVE_AGENT_TASK_STATUSES,
    CheckoutCoordinator,
    LiveRuntimeState,
)
from src.modules.maigo_sync.client import MaiGOClient
from src.modules.maigo_sync.errors import format_exc as _format_exc
from src.modules.maigo_sync.live_signals import LiveSignalEntry, LiveSignalsCoordinator
from src.modules.types.session_kind import SESSION_KIND_REHEARSAL

__all__ = ["MaiGOLifecycle"]

logger = get_logger("MaiGOBridge")


class MaiGOLifecycle:
    """生命周期入口面：事件接线、启停、候场预签出与签出/签入回推的消费入口。

    触发条件：由组合根装配构造并调用 ``setup()``，停机时调用 ``stop()``；场次事件
    （开播/换环节/下播）经总线订阅进入本类回调。签出/签入排队与重试逻辑在
    ``CheckoutCoordinator``，播中状态上报在 ``MaiGOAgentView``，本面只做接线与委托。
    """

    def __init__(
        self,
        *,
        event_bus: EventBus,
        client: MaiGOClient,
        live: LiveRuntimeState,
        checkout: CheckoutCoordinator,
        signals: LiveSignalsCoordinator,
        view: MaiGOAgentView,
        clock_ms: Callable[[], int],
        background_tasks: Set[asyncio.Task[Any]],
    ) -> None:
        self._event_bus = event_bus
        self._client = client
        self._live = live
        self._checkout = checkout
        self._signals = signals
        self._view = view
        self._clock_ms = clock_ms
        self._background_tasks = background_tasks
        self._subscribed = False

    # ---- 启停与接线 ----

    def setup(self) -> None:
        """挂载总线订阅（仅接线订阅，不在装配期发起网络请求）。"""
        if self._subscribed:
            return
        self._event_bus.on(CoreEvents.LIVE_STARTED, self._on_live_started, model_class=LiveStartedPayload)
        self._event_bus.on(CoreEvents.RUNDOWN_CHANGED, self._on_rundown_changed, model_class=RundownChangedPayload)
        self._event_bus.on(CoreEvents.LIVE_ENDED, self._on_live_ended, model_class=LiveEndedPayload)
        # 订阅低频游戏里程碑/交付总结/身体遭遇，在内存维护播中实时近况供心跳同步给副屏
        self._event_bus.on(CoreEvents.GAME_MILESTONE, self._on_game_progress, model_class=GamePayload)
        self._event_bus.on(CoreEvents.GAME_REPORT, self._on_game_progress, model_class=GamePayload)
        self._event_bus.on(CoreEvents.GAME_BODY_WILDCARD, self._on_body_progress, model_class=BodyEventPayload)
        # 仅记录单核说话态与游戏操作委派态用于同步副屏节律，绝不触发任何新决策（守住 TTS 终点防环契约）
        self._event_bus.on(
            CoreEvents.TTS_UTTERANCE_STARTED, self._on_utterance_started, model_class=UtteranceStartedPayload
        )
        self._event_bus.on(
            CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED,
            self._on_utterance_started,
            model_class=UtterancePlaybackStartedPayload,
        )
        self._event_bus.on(
            CoreEvents.TTS_UTTERANCE_FINISHED, self._on_utterance_ended, model_class=UtteranceFinishedPayload
        )
        self._event_bus.on(
            CoreEvents.TTS_UTTERANCE_FAILED, self._on_utterance_ended, model_class=UtteranceFailedPayload
        )
        self._event_bus.on(
            CoreEvents.TTS_UTTERANCE_DROPPED, self._on_utterance_ended, model_class=UtteranceDroppedPayload
        )
        self._event_bus.on(CoreEvents.TASK_CHANGED, self._on_task_changed, model_class=TaskChangedPayload)
        self._subscribed = True
        self._checkout._spawn_replay_if_loop_running()
        self._view._spawn_roster_refresh()

    async def stop(self) -> None:
        """退订事件、取消心跳/SSE 与后台任务并关闭 HTTP 客户端（幂等）。"""
        if self._subscribed:
            self._event_bus.off(CoreEvents.LIVE_STARTED, self._on_live_started)
            self._event_bus.off(CoreEvents.RUNDOWN_CHANGED, self._on_rundown_changed)
            self._event_bus.off(CoreEvents.LIVE_ENDED, self._on_live_ended)
            self._event_bus.off(CoreEvents.GAME_MILESTONE, self._on_game_progress)
            self._event_bus.off(CoreEvents.GAME_REPORT, self._on_game_progress)
            self._event_bus.off(CoreEvents.GAME_BODY_WILDCARD, self._on_body_progress)
            self._event_bus.off(CoreEvents.TTS_UTTERANCE_STARTED, self._on_utterance_started)
            self._event_bus.off(CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, self._on_utterance_started)
            self._event_bus.off(CoreEvents.TTS_UTTERANCE_FINISHED, self._on_utterance_ended)
            self._event_bus.off(CoreEvents.TTS_UTTERANCE_FAILED, self._on_utterance_ended)
            self._event_bus.off(CoreEvents.TTS_UTTERANCE_DROPPED, self._on_utterance_ended)
            self._event_bus.off(CoreEvents.TASK_CHANGED, self._on_task_changed)
            self._subscribed = False
        await self._signals._stop_sse()
        await self._view._stop_heartbeat()
        tasks = list(self._background_tasks)
        self._background_tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await self._client.close()
        except Exception as exc:  # noqa: BLE001 - 关闭清理阶段仅记录异常
            logger.warning(f"关闭 MaiGO HTTP 客户端失败: {_format_exc(exc)}", exc=exc)

    def bind_signal_handler(
        self,
        handler: Optional[Callable[[LiveSignalEntry], Awaitable[bool]]],
    ) -> None:
        """绑定收到跨端实时事项时的投递回调（由 StreamerAgent 在启动期挂载，停止期解绑）。"""
        self._signals.bind_signal_handler(handler)

    def bind_board_message_handler(
        self,
        handler: Optional[Callable[[List[BoardMessageEntry]], Awaitable[bool]]],
    ) -> None:
        """绑定收到留言板留言时的投递回调（由 StreamerAgent 在启动期挂载，停止期解绑）。"""
        self._signals.bind_board_handler(handler)

    # ---- 候场预签出与签出/签入 ----

    async def begin_prelive(
        self,
        *,
        kind: str,
        title: str = "",
        platform: str = "",
        room_id: str = "",
        stream_url: str = "",
        countdown_ends_at_ms: int = 0,
    ) -> bool:
        """开播前候场预签出：提前拉取简报/话头/熟人并让其他端知道正在候场。"""
        return await self._checkout.begin_prelive(
            kind=kind,
            title=title,
            platform=platform,
            room_id=room_id,
            stream_url=stream_url,
            countdown_ends_at_ms=countdown_ends_at_ms,
        )

    async def abort_prelive(self) -> bool:
        """候场取消时作废预签出，不在 MaiGO 留幽灵场次。"""
        return await self._checkout.abort_prelive()

    async def sync_phase(
        self,
        *,
        phase: str,
        countdown_ends_at_ms: Optional[int] = None,
        stream_url: Optional[str] = None,
    ) -> bool:
        """把最新直播阶段与倒计时同步到 MaiGO 签出记录。"""
        return await self._checkout.sync_phase(
            phase=phase,
            countdown_ends_at_ms=countdown_ends_at_ms,
            stream_url=stream_url,
        )

    async def ensure_checked_out(
        self,
        payload: LiveStartedPayload,
        *,
        save_id: Optional[str] = None,
    ) -> bool:
        """确保正式场已完成开播签出；彩排场直接跳过，服务端离线时仅记日志降级放行。"""
        return await self._checkout.ensure_checked_out(payload, save_id=save_id)

    async def push_settled_session(
        self,
        live_session_id: int,
        *,
        artifacts: SessionArtifacts,
        save_id: Optional[str] = None,
    ) -> bool:
        """下播整理完成后读取本场结构化成品、L0 原件与 L2 社交事实并执行签入；离线失败时落盘待补推。"""
        return await self._checkout.push_settled_session(live_session_id, artifacts=artifacts, save_id=save_id)

    async def replay_pending_checkins(self) -> int:
        """重放因离线落盘的待补推签入记录；返回成功补送条数。"""
        return await self._checkout.replay_pending_checkins()

    async def run_startup_backfill(self) -> int:
        """首次连通时后台低速回填历史库高信噪比记录；未配置时返回 0。"""
        return await self._checkout.run_startup_backfill()

    # ---- 总线事件回调 ----

    async def _on_live_started(self, event_name: str, payload: LiveStartedPayload, source: str) -> None:
        del event_name, source
        await self.ensure_checked_out(payload)

    async def _on_rundown_changed(self, event_name: str, payload: RundownChangedPayload, source: str) -> None:
        del event_name, source
        if (payload.total > 0 and payload.index >= payload.total) or payload.index < 0 or not payload.segment_id:
            self._live.current_segment_title = ""
        else:
            self._live.current_segment_title = payload.segment_title
        state = self._live.active_state()
        if state is None:
            return
        state.segment_title = self._live.current_segment_title
        await self._view.flush_heartbeat()

    async def _on_live_ended(self, event_name: str, payload: LiveEndedPayload, source: str) -> None:
        del event_name, source
        if payload.kind == SESSION_KIND_REHEARSAL:
            return
        sid = int(payload.live_session_id)
        if self._live.active_session_id == sid:
            self._live.active_session_id = None
        self._live.reset_embodied_state()
        await self._signals._stop_sse()
        await self._view._stop_heartbeat()
        state = self._live.sessions.get(sid)
        if state is None:
            return
        state.ended_at_ms = int(payload.ended_at_ms)
        state.discarded = bool(payload.empty_discarded or payload.deleted)
        if state.discarded and not state.checked_in:
            await self._checkout._submit_checkin(state, {"ended_at_ms": state.ended_at_ms, "discarded": True})

    async def _on_game_progress(self, event_name: str, payload: GamePayload, source: str) -> None:
        del source
        if self._live.active_state() is None:
            return
        msg = (payload.message or "").strip()
        if not msg:
            return
        # 失败通报（如任务失败转发的 milestone 或 undelivered/escalation 报告）是内部报错/协调信息，不污染副屏游戏动态摘要。
        if bool(getattr(payload, "is_failure", False)):
            return
        if (event_name == CoreEvents.GAME_REPORT or payload.event_type == "report") and payload.report_kind in (
            "undelivered",
            "escalation",
        ):
            return
        is_milestone = event_name == CoreEvents.GAME_MILESTONE or payload.event_type == "milestone"
        self._signals._record_live_highlight(msg, game=payload.game, as_current=not is_milestone)
        now = int(self._clock_ms())
        # 高信号里程碑或交付总结时做 5 秒节流即时心跳，让副屏 QQ 几秒内看到游戏进展
        if now - self._live.last_live_push_ms >= _MILESTONE_HEARTBEAT_MIN_GAP_MS:
            self._live.last_live_push_ms = now
            await self._view.flush_heartbeat()

    async def _on_body_progress(self, event_name: str, payload: BodyEventPayload, source: str) -> None:
        del event_name, source
        if self._live.active_state() is None:
            return
        kind = str(getattr(payload, "kind", "") or "").strip().lower()
        if kind not in ("died", "respawned"):
            return
        detail = str(getattr(payload, "detail", "") or getattr(payload, "message", "") or "").strip()
        summary = detail or ("在游戏里刚寄了一次" if kind == "died" else "刚重生回营地")
        self._signals._record_live_highlight(summary, game=str(getattr(payload, "game", "") or ""))

    async def _on_utterance_started(
        self,
        event_name: str,
        payload: Union[UtteranceStartedPayload, UtterancePlaybackStartedPayload],
        source: str,
    ) -> None:
        del event_name, source
        if self._live.active_state() is None:
            return
        uid = str(getattr(payload, "utterance_id", "") or "").strip()
        if not uid:
            return
        was_speaking = bool(self._live.active_utterance_ids)
        now_ts = int(self._clock_ms())
        self._live.active_utterance_ids.add(uid)
        self._live.utterance_started_at[uid] = now_ts
        if not was_speaking:
            await self._view._maybe_throttled_embodied_heartbeat(now_ts)

    async def _on_utterance_ended(
        self,
        event_name: str,
        payload: Union[UtteranceFinishedPayload, UtteranceFailedPayload, UtteranceDroppedPayload],
        source: str,
    ) -> None:
        del event_name, source
        uid = str(getattr(payload, "utterance_id", "") or "").strip()
        if not uid:
            return
        was_speaking = bool(self._live.active_utterance_ids)
        self._live.active_utterance_ids.discard(uid)
        self._live.utterance_started_at.pop(uid, None)
        now_ts = int(self._clock_ms())
        self._live.last_speech_ended_ms = now_ts
        if was_speaking and not self._live.active_utterance_ids:
            await self._view._maybe_throttled_embodied_heartbeat(now_ts)

    async def _on_task_changed(self, event_name: str, payload: TaskChangedPayload, source: str) -> None:
        del event_name, source
        if self._live.active_state() is None:
            return
        # 仅追踪游戏操作 Agent 委派任务，避免后台纯计算或工具调用误报双手被占
        if str(payload.source or "").strip().lower() != "agent":
            return
        was_busy = bool(self._live.active_game_task_ids)
        if str(payload.status or "").strip().lower() in _ACTIVE_AGENT_TASK_STATUSES:
            self._live.active_game_task_ids.add(payload.task_id)
        else:
            self._live.active_game_task_ids.discard(payload.task_id)
        if bool(self._live.active_game_task_ids) != was_busy:
            await self._view._maybe_throttled_embodied_heartbeat(int(self._clock_ms()))
