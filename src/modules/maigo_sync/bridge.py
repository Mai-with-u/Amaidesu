"""MaiGO 跨端记忆同步桥接器：开播签出、场中心跳、话题与熟人投影及下播签入。"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.body import BodyEventPayload
from src.modules.events.payloads.game import GamePayload
from src.modules.events.payloads.live import LiveEndedPayload, LiveStartedPayload
from src.modules.events.payloads.rundown import RundownChangedPayload
from src.modules.logging import get_logger
from src.modules.maigo_sync.backfill import StartupHistoryBackfiller
from src.modules.maigo_sync.client import MaiGOClient, MaiGORejected
from src.modules.maigo_sync.pending_log import (
    CachedPersonEntry,
    CachedPromiseEntry,
    CachedTopicCard,
    PendingCheckinLog,
    extract_archive_lines,
    extract_game_events,
    extract_interactions,
    extract_key_speeches,
    extract_promises,
    extract_session_meta,
    extract_social_facts,
    extract_work_docs,
    format_brief_extension,
    format_exc as _format_exc,
)
from src.modules.maigo_sync.photo_buffer import SharedPhotoBuffer
from src.modules.maigo_sync.sync_log import CheckinSentLog, ReceivedItemLog
from src.modules.storage.models.talk_card import TalkCard
from src.modules.types.session_kind import SESSION_KIND_REHEARSAL
from src.modules.utils.time_utils import now_ms

__all__ = [
    "CachedPersonEntry",
    "CachedPromiseEntry",
    "CachedTopicCard",
    "LiveSignalEntry",
    "MaiGOBridge",
]

logger = get_logger("MaiGOBridge")

_MAX_CARD_BODY_CHARS = 1000
_MAX_CARD_TITLE_CHARS = 120
_MAX_LIVE_HIGHLIGHTS = 6
_MILESTONE_HEARTBEAT_MIN_GAP_MS = 5_000
_DEFAULT_RETRY_DELAYS_MS: Tuple[int, ...] = (5_000, 30_000)


@dataclass
class LiveSignalEntry:
    """播中经 MaiGO 实时送达的跨端事项或口信（来自副屏群聊/私聊）。"""

    id: int
    kind: str
    requester: str
    content: str
    status: str = "pending"
    reply_back: bool = True
    reply_note: str = ""
    created_at_ms: int = 0


@dataclass
class _SessionCheckoutState:
    """单场直播的跨端签出状态（贯穿开播至下播整理完成后签入）。"""

    live_session_id: int
    checkout_id: str
    started_at_ms: int
    brief_etag: str
    stable_brief: str
    live_context: str
    save_brief: str
    brief_extension_text: str
    open_promises: List[CachedPromiseEntry]
    topic_cards: List[CachedTopicCard]
    person_index: Dict[Tuple[str, str], CachedPersonEntry]
    title: str = ""
    segment_title: str = ""
    save_id: Optional[str] = None
    ended_at_ms: Optional[int] = None
    discarded: bool = False
    checked_in: bool = False


def _normalize_platform(platform: str) -> str:
    return (platform or "").strip().lower()


def _normalize_external_id(platform: str, external_id: str) -> str:
    cleaned = (external_id or "").strip()
    if _normalize_platform(platform) == "minecraft":
        return cleaned.lower()
    return cleaned


class MaiGOBridge:
    """Amaidesu 与 MaiGO 之间的薄同步桥梁。

    触发条件：由组合根或测试构建并调用 ``setup()``，随后在开播、换环节与下播整理节点同步；
    执行顺序：正式场开播签出冻结简报、鲜活话头与熟人字典驻留内存 -> 播中只读消费并随心跳
    回传已选用话头 -> 下播整理完成后回推档案、承诺与互动，失败落盘待补推并全路径降级不阻断直播。
    """

    def __init__(
        self,
        *,
        event_bus: EventBus,
        client: MaiGOClient,
        branch_id: str = "amaidesu",
        heartbeat_interval_ms: int = 20_000,
        sse_enabled: bool = True,
        expose_tools: bool = True,
        inject_topic_cards: bool = True,
        inject_person_cues: bool = True,
        pending_log_path: Optional[Path] = None,
        checkin_sent_log: Optional[CheckinSentLog] = None,
        received_log: Optional[ReceivedItemLog] = None,
        backfill_db_path: Optional[Path] = None,
        backfill_state_path: Optional[Path] = None,
        backfill_on_startup: bool = False,
        backfill_days: int = 30,
        backfill_batch_interval_ms: int = 500,
        retry_delays_ms: Sequence[int] = _DEFAULT_RETRY_DELAYS_MS,
        clock_ms: Callable[[], int] = now_ms,
        photo_buffer: Optional[SharedPhotoBuffer] = None,
    ) -> None:
        self._event_bus = event_bus
        self._client = client
        self._branch_id = (branch_id or "amaidesu").strip().lower() or "amaidesu"
        self._heartbeat_interval_ms = max(5_000, int(heartbeat_interval_ms))
        self._sse_enabled = bool(sse_enabled)
        self._expose_tools = bool(expose_tools)
        self._inject_topic_cards = bool(inject_topic_cards)
        self._inject_person_cues = bool(inject_person_cues)
        self._pending_log = PendingCheckinLog(pending_log_path)
        # 观测留档：签入成功载荷与直播期收到内容（None = 不留档，零 I/O）
        self._checkin_sent_log = checkin_sent_log
        self._received_log = received_log
        self._backfiller: Optional[StartupHistoryBackfiller] = (
            StartupHistoryBackfiller(
                db_path=backfill_db_path,
                state_path=backfill_state_path or Path(backfill_db_path).with_name("maigo_backfill_state.json"),
                client=client,
                branch_id=self._branch_id,
                since_days=backfill_days,
                batch_interval_ms=backfill_batch_interval_ms,
                clock_ms=clock_ms,
            )
            if backfill_on_startup and backfill_db_path is not None
            else None
        )
        self._retry_delays_ms = tuple(max(0, int(d)) for d in retry_delays_ms)
        self._clock_ms = clock_ms

        self._subscribed = False
        self._checkout_lock = asyncio.Lock()
        self._file_lock = asyncio.Lock()
        self._heartbeat_task: Optional[asyncio.Task[None]] = None
        self._sse_task: Optional[asyncio.Task[None]] = None
        self._background_tasks: set[asyncio.Task[Any]] = set()

        self._active_session_id: Optional[int] = None
        self._sessions: Dict[int, _SessionCheckoutState] = {}
        self._failed_checkout_sessions: set[int] = set()
        self._pending_consumed_seed_ids: List[int] = []
        self._all_consumed_seed_ids: set[int] = set()
        self._pending_resolved_promises: Dict[int, str] = {}
        self._resolved_anchor_ids_in_session: set[int] = set()
        self._current_segment_title: str = ""
        self._current_save_id: Optional[str] = None
        self._last_error_text: str = ""
        # 播中双向实时通道状态：未结案跨端便条、已投递去重集合与内存实时游戏近况滚动窗
        self._last_signal_id: int = 0
        self._active_signals: Dict[int, LiveSignalEntry] = {}
        self._delivered_signal_ids: set[int] = set()
        self._signal_handler: Optional[Callable[[LiveSignalEntry], Awaitable[bool]]] = None
        self._current_game: str = ""
        self._current_activity: str = ""
        self._recent_highlights: List[str] = []
        self._last_live_push_ms: int = 0
        # 观测面用：最近一次成功心跳的时刻（0 = 本次签出后从未成功过）
        self._last_heartbeat_ok_ms: int = 0
        # 播中待分享的干净游戏截图内存缓冲池：与游戏 Agent 共享实例，随新场次开播自动清空
        self._photo_buffer: SharedPhotoBuffer = (
            photo_buffer if photo_buffer is not None else SharedPhotoBuffer(clock_ms=clock_ms)
        )

    @property
    def photo_buffer(self) -> SharedPhotoBuffer:
        """返回与游戏侧共享的近期干净截图缓存池（供 MinecraftAgent 写入与跨端工具读取）。"""
        return self._photo_buffer

    @property
    def expose_tools(self) -> bool:
        """是否允许注册播中跨端实时工具（``maigo_update_note`` / ``maigo_post_to_group`` / ``maigo_check_messages``）。"""
        return self._expose_tools

    def bind_signal_handler(
        self,
        handler: Optional[Callable[[LiveSignalEntry], Awaitable[bool]]],
    ) -> None:
        """绑定收到跨端实时事项时的投递回调（由 StreamerAgent 在启动期挂载，停止期解绑）。"""
        self._signal_handler = handler

    def open_live_signals(self) -> List[LiveSignalEntry]:
        """返回本场尚未结案的跨端实时事项列表（不含 ``kind="idea"`` 轻想法，避免把群友点子当成强制待办）。"""
        return [
            sig
            for sig in self._active_signals.values()
            if sig.kind != "idea" and sig.status in ("pending", "delivered", "accepted")
        ]

    @property
    def inject_topic_cards(self) -> bool:
        """是否启用向本地话题匣注入跨端话头卡。"""
        return self._inject_topic_cards

    @property
    def inject_person_cues(self) -> bool:
        """是否启用向本地线索推送注入跨端熟人线索。"""
        return self._inject_person_cues

    @property
    def checkout_id(self) -> str:
        """当前活跃场次的 MaiGO 签出句柄；未签出时为空串。"""
        state = self._active_state()
        return state.checkout_id if state is not None else ""

    @property
    def brief_etag(self) -> str:
        """当前活跃场次签出的慢层简报 ETag；未签出时为空串。"""
        state = self._active_state()
        return state.brief_etag if state is not None else ""

    @property
    def is_live(self) -> bool:
        """当前是否处于已签出的正式开播状态。"""
        return self._active_state() is not None

    def snapshot(self) -> Dict[str, Any]:
        """只读快照：本场签出状态、心跳健康、话头与便条计数（观测页轮询读，不做网络 I/O）。"""
        state = self._active_state()
        used_cards = sum(1 for card in (state.topic_cards if state else ()) if card.consumed)
        return {
            "branch_id": self._branch_id,
            "base_url": str(getattr(self._client, "base_url", "") or ""),
            "live": state is not None,
            "live_session_id": state.live_session_id if state else None,
            "session_title": state.title if state else "",
            "segment_title": state.segment_title if state else "",
            "started_at_ms": state.started_at_ms if state else None,
            "save_id": state.save_id if state else None,
            "checkout_id": state.checkout_id if state else "",
            "brief_etag": state.brief_etag if state else "",
            "checkout_failed_sessions": sorted(self._failed_checkout_sessions),
            "topic_cards": {
                "total": len(state.topic_cards) if state else 0,
                "used": used_cards,
            },
            "consumed_seed_count": len(self._all_consumed_seed_ids),
            "pending_seed_count": len(self._pending_consumed_seed_ids),
            "open_signals": [
                {
                    "signal_id": sig.id,
                    "kind": sig.kind,
                    "requester": sig.requester,
                    "content": sig.content,
                    "status": sig.status,
                    "reply_back": sig.reply_back,
                    "reply_note": sig.reply_note,
                    "created_at_ms": sig.created_at_ms,
                }
                for sig in self.open_live_signals()
            ],
            "heartbeat_interval_ms": self._heartbeat_interval_ms,
            "heartbeat_loop_alive": self._heartbeat_task is not None and not self._heartbeat_task.done(),
            "sse_loop_alive": self._sse_task is not None and not self._sse_task.done(),
            "last_heartbeat_ok_ms": self._last_heartbeat_ok_ms,
            "last_error": self._last_error_text,
            "sessions_pending_checkin": [
                {
                    "live_session_id": item.live_session_id,
                    "title": item.title,
                    "started_at_ms": item.started_at_ms,
                    "ended_at_ms": item.ended_at_ms,
                    "discarded": item.discarded,
                }
                for item in self._sessions.values()
                if not item.checked_in
            ],
        }

    async def backfill_status(self) -> Dict[str, Any]:
        """历史回填观测：运行态（本轮回填跑到哪）+ 落盘断点计数；回填器未装配时按缺席降级。"""
        backfiller = self._backfiller
        if backfiller is None:
            return {"available": False}
        runtime = backfiller.runtime_snapshot()
        completed = await backfiller.completed_counts()
        return {"available": True, **runtime, "completed": completed}

    async def pending_checkins(self) -> List[Dict[str, Any]]:
        """读取待补推队列（签入重试用尽后落盘的欠账），返回带失败上下文的摘要行。"""
        if not self._pending_log.enabled:
            return []
        async with self._file_lock:
            records = await asyncio.to_thread(self._pending_log.read_all)
        items: List[Dict[str, Any]] = []
        for item in records:
            payload = item.get("payload")
            payload = payload if isinstance(payload, dict) else {}
            items.append(
                {
                    "checkout_id": str(item.get("checkout_id") or ""),
                    "live_session_id": int(item.get("live_session_id") or 0),
                    "title": str(item.get("title") or ""),
                    "failed_at_ms": int(item.get("failed_at_ms") or 0),
                    "error_text": str(item.get("error_text") or ""),
                    "overview_head": " ".join(str(payload.get("overview") or "").split())[:200],
                    "archive_line_count": len(payload.get("archive_lines") or []),
                    "record_count": len(payload.get("archive_records") or []),
                    "promise_count": len(payload.get("promises") or []),
                    "interaction_count": len(payload.get("interactions") or []),
                    "social_fact_count": len(payload.get("social_facts") or []),
                    "discarded": bool(payload.get("discarded")),
                }
            )
        return items

    async def remote_overview(self) -> Dict[str, Any]:
        """查询 MaiGO 服务端各接入分支在线态与近期签出场次；查询失败按 unreachable 降级。"""
        list_fn = getattr(self._client, "list_branches", None)
        if not callable(list_fn):
            return {"ok": False, "error": "MaiGO 客户端未实现分支查询接口", "branches": [], "recent_sessions": []}
        try:
            raw = await list_fn()
        except Exception as exc:  # noqa: BLE001 - 服务端离线/超时是观测页的常态输入，不抛给 HTTP 层
            return {"ok": False, "error": _format_exc(exc), "branches": [], "recent_sessions": []}
        branches = raw.get("branches") if isinstance(raw, dict) else None
        recent = raw.get("recent_sessions") if isinstance(raw, dict) else None
        return {
            "ok": True,
            "error": "",
            "branches": [item for item in (branches or ()) if isinstance(item, dict)],
            "recent_sessions": [item for item in (recent or ()) if isinstance(item, dict)],
        }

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
        self._subscribed = True
        self._spawn_replay_if_loop_running()

    async def stop(self) -> None:
        """退订事件、取消心跳/SSE 与后台任务并关闭 HTTP 客户端（幂等）。"""
        if self._subscribed:
            self._event_bus.off(CoreEvents.LIVE_STARTED, self._on_live_started)
            self._event_bus.off(CoreEvents.RUNDOWN_CHANGED, self._on_rundown_changed)
            self._event_bus.off(CoreEvents.LIVE_ENDED, self._on_live_ended)
            self._event_bus.off(CoreEvents.GAME_MILESTONE, self._on_game_progress)
            self._event_bus.off(CoreEvents.GAME_REPORT, self._on_game_progress)
            self._event_bus.off(CoreEvents.GAME_BODY_WILDCARD, self._on_body_progress)
            self._subscribed = False
        await self._stop_sse()
        await self._stop_heartbeat()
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

    async def ensure_checked_out(
        self,
        payload: LiveStartedPayload,
        *,
        save_id: Optional[str] = None,
    ) -> bool:
        """确保正式场已完成开播签出；彩排场直接跳过，服务端离线时仅记日志降级放行。"""
        if payload.kind == SESSION_KIND_REHEARSAL:
            return False

        sid = int(payload.live_session_id)
        async with self._checkout_lock:
            existing = self._sessions.get(sid)
            if existing is not None:
                self._active_session_id = sid
                return True
            if sid in self._failed_checkout_sessions and not payload.resumed:
                return False

            if save_id is not None:
                self._current_save_id = save_id.strip() or None

            request_body: Dict[str, Any] = {
                "branch_id": self._branch_id,
                "external_session_id": str(sid),
                "kind": "live",
                "visibility": "public",
                "title": payload.title or "",
                "platform": payload.platform or "bilibili",
                "room_id": payload.room_id or "",
                "segment_title": self._current_segment_title,
                "save_id": self._current_save_id,
            }
            try:
                raw = await self._client.checkout(request_body)
            except Exception as exc:  # noqa: BLE001 - 服务端不可达或拒收时安全降级为单机模式
                self._failed_checkout_sessions.add(sid)
                logger.warning(f"MaiGO 开播签出失败（场次 {sid} 降级为单机模式）: {_format_exc(exc)}", exc=exc)
                return False

            checkout_id = str(raw.get("checkout_id") or "").strip()
            if not checkout_id:
                self._failed_checkout_sessions.add(sid)
                logger.warning(f"MaiGO 开播签出响应缺少 checkout_id（场次 {sid} 降级）")
                return False

            state = self._parse_checkout_state(sid=sid, payload=payload, raw=raw, checkout_id=checkout_id)
            self._failed_checkout_sessions.discard(sid)
            self._sessions[sid] = state
            self._active_session_id = sid
            if self._received_log is not None and self._received_log.enabled:
                self._received_log.append_checkout_brief(
                    live_session_id=sid,
                    title=state.title,
                    stable_brief=state.stable_brief,
                    live_context=state.live_context,
                    save_brief=state.save_brief,
                    open_promises=[asdict(item) for item in state.open_promises],
                    topic_cards=[asdict(item) for item in state.topic_cards],
                    person_count=len(state.person_index),
                    received_at_ms=int(self._clock_ms()),
                )
            self._pending_consumed_seed_ids.clear()
            self._all_consumed_seed_ids.clear()
            self._pending_resolved_promises.clear()
            self._resolved_anchor_ids_in_session.clear()
            self._last_signal_id = 0
            self._active_signals.clear()
            self._delivered_signal_ids.clear()
            self._photo_buffer.clear()
            self._current_activity = ""
            self._recent_highlights.clear()
            self._last_live_push_ms = 0
            self._last_error_text = ""
            self._last_heartbeat_ok_ms = 0
            self._start_heartbeat()
            self._start_sse()
            logger.info(
                f"MaiGO 开播签出完成: session={sid}, checkout={checkout_id}, "
                f"话题卡={len(state.topic_cards)} 张, 跨端熟人={len(state.person_index)} 项"
            )
            return True

    def render_brief_extension(self) -> str:
        """返回本场冻结的跨端记忆摘要扩展段（整场逐字节稳定，未签出或关闭时为空串）。"""
        state = self._active_state()
        return state.brief_extension_text if state is not None else ""

    def virtual_cards(self) -> List[TalkCard]:
        """将签出的未用跨端话头映射为负数 ID 的内存虚拟话题卡（不落本地库）。"""
        if not self._inject_topic_cards:
            return []
        state = self._active_state()
        if state is None:
            return []
        ts = state.started_at_ms or self._clock_ms()
        cards: List[TalkCard] = []
        for entry in state.topic_cards:
            if entry.consumed or entry.seed_id <= 0:
                continue
            title = f"[今日见闻] {entry.title}".strip()[:_MAX_CARD_TITLE_CHARS]
            body_parts = [p for p in (entry.summary.strip(),) if p]
            if entry.reaction.strip():
                body_parts.append(f"感想：{entry.reaction.strip()}")
            if entry.transition_hint.strip():
                body_parts.append(entry.transition_hint.strip())
            cards.append(
                TalkCard(
                    id=-int(entry.seed_id),
                    kind="episode",
                    title=title,
                    body="；".join(body_parts)[:_MAX_CARD_BODY_CHARS],
                    asker="",
                    tags=[entry.source_branch] if entry.source_branch else [],
                    enabled=True,
                    created_at_ms=ts,
                    updated_at_ms=ts,
                )
            )
        return cards

    def mark_card_used(self, card_id: int) -> None:
        """标记负数虚拟话题卡已选用，并登记待随心跳或签入回传的话头编号。"""
        cid = int(card_id)
        if cid >= 0:
            return
        seed_id = -cid
        card_title = ""
        state = self._active_state()
        if state is not None:
            for item in state.topic_cards:
                if item.seed_id == seed_id:
                    item.consumed = True
                    card_title = item.title
        self._all_consumed_seed_ids.add(seed_id)
        if seed_id not in self._pending_consumed_seed_ids:
            self._pending_consumed_seed_ids.append(seed_id)
        if self._received_log is not None and self._received_log.enabled:
            self._received_log.append_topic_used(
                live_session_id=state.live_session_id if state is not None else 0,
                seed_id=seed_id,
                title=card_title,
                used_at_ms=int(self._clock_ms()),
            )

    def lookup_person_cue(self, platform: str, external_id: str) -> Optional[Tuple[int, str]]:
        """零网络 I/O 查询内存中已签出的跨端熟人映射，命中返回 ``(person_id, prompt_hint)``。"""
        if not self._inject_person_cues:
            return None
        state = self._active_state()
        if state is None:
            return None
        plat_key = _normalize_platform(platform)
        ext_key = _normalize_external_id(platform, external_id)
        if not plat_key or not ext_key:
            return None
        entry = state.person_index.get((plat_key, ext_key))
        return (entry.person_id, entry.prompt_hint) if entry is not None else None

    def mark_promise_resolved(self, anchor_id: int, *, status: str = "closed") -> None:
        """记录直播内确认兑现或作废的跨端约定，将在下播签入时一并回写。"""
        if status in ("closed", "void"):
            self._pending_resolved_promises[int(anchor_id)] = status

    def get_open_promise(self, anchor_id: int) -> Optional[CachedPromiseEntry]:
        """按锚点编号查询当前签出场次中尚未了结的跨端约定；未签出或已结案返回 None。"""
        state = self._active_state()
        if state is None:
            return None
        target_id = int(anchor_id)
        for entry in state.open_promises:
            if entry.anchor_id == target_id and entry.status == "open":
                return entry
        return None

    def _mark_local_promise_resolved(
        self,
        state: _SessionCheckoutState,
        anchor_id: int,
        *,
        status: str,
    ) -> None:
        """在本地签出缓存里更新跨端约定状态并立刻重算扩展简报，将其从注入摘要移除。"""
        target_id = int(anchor_id)
        state.open_promises = [
            replace(item, status=status) if item.anchor_id == target_id else item for item in state.open_promises
        ]
        self._resolved_anchor_ids_in_session.add(target_id)
        state.brief_extension_text = format_brief_extension(
            stable_brief=state.stable_brief,
            open_promises=state.open_promises,
            save_brief=state.save_brief,
            current_branch_id=self._branch_id,
            resolved_anchor_ids=set(self._resolved_anchor_ids_in_session),
        )

    async def resolve_promise_now(
        self,
        anchor_id: int,
        *,
        status: str = "closed",
        note: str = "",
    ) -> Dict[str, Any]:
        """播中即时向 MaiGO 结案一条跨端公开约定，并在离线时自动转入下播签入兜底队列。"""
        if status not in ("closed", "void"):
            return {"ok": False, "error": f"不支持的跨端约定状态: {status}"}
        state = self._active_state()
        if state is None:
            return {"ok": False, "error": "当前未处于活跃直播签出状态，无法结案跨端约定"}
        target_id = int(anchor_id)
        entry = self.get_open_promise(target_id)
        if entry is None:
            return {"ok": False, "error": f"跨端约#{target_id} 不在本场未了结跨端约定清单中或已结案"}

        clean_note = " ".join((note or "").split()).strip()[:300]
        resolve_fn = getattr(self._client, "resolve_promise", None)
        synced_now = False
        queued_for_checkin = False
        if callable(resolve_fn):
            try:
                await resolve_fn(target_id, status=status, note=clean_note, branch_id=self._branch_id)
                synced_now = True
                self._pending_resolved_promises.pop(target_id, None)
            except MaiGORejected as exc:
                return {"ok": False, "error": f"MaiGO 服务端拒收跨端约#{target_id} 结案：{_format_exc(exc)}"}
            except Exception as exc:  # noqa: BLE001 - 服务端暂时离线/超时时转由下播签入回推兜底，并立即更新本场摘要
                self._log_throttled_warning(
                    f"即时结案跨端约#{target_id} 失败（已转入下播签入回推并先行摘除本场摘要）", exc
                )
                self.mark_promise_resolved(target_id, status=status)
                queued_for_checkin = True
        else:
            self.mark_promise_resolved(target_id, status=status)
            queued_for_checkin = True

        self._mark_local_promise_resolved(state, target_id, status=status)
        return {
            "ok": True,
            "anchor_id": target_id,
            "status": status,
            "content": entry.content,
            "synced_now": synced_now,
            "queued_for_checkin": queued_for_checkin,
        }

    def update_save_id(self, save_id: Optional[str]) -> None:
        """记录游戏当前存档标识，供下一次心跳与签入附带。"""
        cleaned = (save_id or "").strip() or None
        self._current_save_id = cleaned
        state = self._active_state()
        if state is not None:
            state.save_id = cleaned

    async def flush_heartbeat(self, *, save_id: Optional[str] = None) -> bool:
        """主动向 MaiGO 上报当前环节、存档、播中实时近况与已选话头，并拉回未送达实时信令。"""
        state = self._active_state()
        if state is None:
            return False
        if save_id is not None:
            self.update_save_id(save_id)
        pending_seeds = list(self._pending_consumed_seed_ids)
        body: Dict[str, Any] = {
            "segment_title": self._current_segment_title or state.segment_title,
            "save_id": state.save_id if state.save_id is not None else self._current_save_id,
            "title": state.title,
            "consumed_seed_ids": pending_seeds,
            "last_signal_id": self._last_signal_id,
        }
        if self._current_activity or self._recent_highlights:
            body["live_activity"] = {
                "game": self._current_game,
                "current_activity": self._current_activity,
                "recent_highlights": list(self._recent_highlights[-_MAX_LIVE_HIGHLIGHTS:]),
                "updated_at_ms": int(self._clock_ms()),
            }
        try:
            resp = await self._client.heartbeat(state.checkout_id, body)
        except Exception as exc:  # noqa: BLE001 - 心跳失败仅告警，不中断直播
            self._log_throttled_warning("MaiGO 心跳上报失败", exc)
            return False

        if pending_seeds:
            sent = set(pending_seeds)
            self._pending_consumed_seed_ids = [s for s in self._pending_consumed_seed_ids if s not in sent]
        self._last_error_text = ""
        self._last_heartbeat_ok_ms = int(self._clock_ms())
        if isinstance(resp, dict):
            raw_signals = resp.get("pending_signals")
            if isinstance(raw_signals, list) and raw_signals:
                await self._ingest_incoming_signals(state.checkout_id, raw_signals)
        return True

    async def pull_pending_signals(self) -> int:
        """按游标从 MaiGO 增量拉取未送达的跨端实时信令（由 SSE 帧触发秒级拉取）。"""
        state = self._active_state()
        list_fn = getattr(self._client, "list_signals", None)
        if state is None or not callable(list_fn):
            return 0
        try:
            raw = await list_fn(
                state.checkout_id,
                direction="to_live",
                after_id=self._last_signal_id,
                statuses="pending,delivered",
            )
        except Exception as exc:  # noqa: BLE001
            self._log_throttled_warning("拉取 MaiGO 实时跨端信令失败", exc)
            return 0
        signals = raw.get("signals") if isinstance(raw, dict) else None
        if isinstance(signals, list) and signals:
            return await self._ingest_incoming_signals(state.checkout_id, signals)
        return 0

    async def _ingest_incoming_signals(self, checkout_id: str, raw_signals: Sequence[Any]) -> int:
        """解析、去重并投递收到的 ``to_live`` 信令，受理成功后回写 ``delivered``。"""
        delivered_count = 0
        patch_fn = getattr(self._client, "patch_signal", None)
        for item in raw_signals:
            if not isinstance(item, dict):
                continue
            sig_id = int(item.get("id") or 0)
            content = str(item.get("content") or "").strip()
            if sig_id <= 0 or not content:
                continue
            if sig_id > self._last_signal_id:
                self._last_signal_id = sig_id
            entry = LiveSignalEntry(
                id=sig_id,
                kind=str(item.get("kind") or "action"),
                requester=str(item.get("requester") or "").strip(),
                content=content,
                status=str(item.get("status") or "pending"),
                reply_back=bool(item.get("reply_back", True)),
                reply_note=str(item.get("reply_note") or "").strip(),
                created_at_ms=int(item.get("created_at_ms") or self._clock_ms()),
            )
            # 群友轻想法（kind="idea"）不计入本场必须结案的待办事项池，仅做一次性低权投递与去重
            if entry.kind != "idea":
                self._active_signals[sig_id] = entry
            if sig_id in self._delivered_signal_ids:
                continue
            if self._received_log is not None and self._received_log.enabled:
                self._received_log.append_signal(
                    live_session_id=int(self._active_session_id or 0),
                    signal_id=sig_id,
                    kind=entry.kind,
                    requester=entry.requester,
                    content=entry.content,
                    status=entry.status,
                    reply_back=entry.reply_back,
                    reply_note=entry.reply_note,
                    created_at_ms=entry.created_at_ms,
                    received_at_ms=int(self._clock_ms()),
                )
            if self._signal_handler is None:
                continue
            try:
                accepted = await self._signal_handler(entry)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"投递跨端实时信令 #{sig_id} 异常: {_format_exc(exc)}", exc=exc)
                continue
            if accepted:
                self._delivered_signal_ids.add(sig_id)
                entry.status = "delivered"
                delivered_count += 1
                if callable(patch_fn):
                    try:
                        await patch_fn(checkout_id, sig_id, {"status": "delivered"})
                    except Exception as exc:  # noqa: BLE001 - 回写状态失败不阻断已送达的提醒
                        logger.debug(f"回写信令 #{sig_id} delivered 状态失败（忽略）: {_format_exc(exc)}")
        return delivered_count

    async def _upload_photo_for_signal(self, photo_id: str) -> Tuple[Optional[str], Optional[str]]:
        """按 ``photo_id`` 从本地干净截图缓存池取出图片并上传至 MaiGO 临时媒体接口，返回 ``(media_id, error)``。"""
        cleaned = (photo_id or "").strip()
        if not cleaned:
            return "", None
        stashed = self._photo_buffer.get(cleaned)
        if stashed is None:
            recent = self._photo_buffer.list_recent()
            hint = (
                f"当前仍可用的照片编号：{', '.join(item['photo_id'] for item in recent)}"
                if recent
                else "当前缓存池里没有有效截图，请先调用 maicraft:photograph 拍一张再发"
            )
            return None, f"找不到编号为 {cleaned} 的截图（可能已超过 5 分钟过期）；{hint}"
        upload_fn = getattr(self._client, "upload_media", None)
        if not callable(upload_fn):
            return None, "当前 MaiGO 客户端未实现临时图片上传通道，请去掉 photo_id 改发纯文字"
        try:
            uploaded = await upload_fn(stashed.image_bytes, mime_type=stashed.mime_type)
        except Exception as exc:  # noqa: BLE001 - 上传失败明确回报调用方，绝不静默丢图
            return None, f"上传截图 {cleaned} 到 MaiGO 失败：{_format_exc(exc)}"
        media_id = str(uploaded.get("media_id") or "").strip() if isinstance(uploaded, dict) else ""
        if not media_id:
            return None, f"MaiGO 未返回有效的 media_id（photo_id={cleaned}）"
        return media_id, None

    async def update_live_signal(
        self,
        signal_id: int,
        *,
        status: str,
        result: str = "",
        photo_id: str = "",
    ) -> Dict[str, Any]:
        """由工具调用：更新某条跨端实时便条的办理进度或结单结果（可选附带游戏截图），并实时同步给副屏。"""
        state = self._active_state()
        patch_fn = getattr(self._client, "patch_signal", None)
        if state is None or not callable(patch_fn):
            return {"ok": False, "error": "当前未处于活跃直播签出状态，无法更新跨端便条"}
        clean_res = " ".join((result or "").split()).strip()[:500]
        media_id, upload_err = await self._upload_photo_for_signal(photo_id)
        if upload_err is not None:
            return {"ok": False, "error": upload_err}
        patch_body: Dict[str, Any] = {"status": status, "reply_note": clean_res}
        if media_id:
            patch_body["media_id"] = media_id
        try:
            updated = await patch_fn(
                state.checkout_id,
                int(signal_id),
                patch_body,
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"同步便条状态给 MaiGO 失败：{_format_exc(exc)}"}

        entry = self._active_signals.get(int(signal_id))
        if entry is not None:
            entry.status = status
            if clean_res:
                entry.reply_note = clean_res
        if status == "done":
            summary_hl = clean_res or (f"已完成：{entry.content}" if entry is not None else f"已完成便条 #{signal_id}")
            self._record_live_highlight(summary_hl)
        photo_clause = "（已附带游戏截图，原群会先收到图再看到回复）" if media_id else ""
        resp: Dict[str, Any] = {
            "ok": True,
            "signal_id": int(signal_id),
            "status": str(updated.get("status") or status),
            "result": clean_res,
            "message": (
                f"便条 #{signal_id} 已更新为 {status}"
                + (f"，结果会自动回传给原群{photo_clause}。" if status in ("done", "deferred") else "。")
            ),
        }
        if media_id:
            resp["media_id"] = media_id
        return resp

    async def post_to_group(
        self,
        *,
        content: str,
        group_name: str = "",
        photo_id: str = "",
    ) -> Dict[str, Any]:
        """由工具调用：播中主动往副屏群聊发送一句动态或求助，可选附带近期干净游戏截图。"""
        state = self._active_state()
        post_fn = getattr(self._client, "post_signal", None)
        if state is None or not callable(post_fn):
            return {"ok": False, "error": "当前未处于活跃直播签出状态，暂不可向副屏群聊发消息"}
        clean_text = " ".join((content or "").split()).strip()[:600]
        if not clean_text:
            return {"ok": False, "error": "发送内容不能为空"}
        media_id, upload_err = await self._upload_photo_for_signal(photo_id)
        if upload_err is not None:
            return {"ok": False, "error": upload_err}
        payload: Dict[str, Any] = {
            "direction": "from_live",
            "kind": "post",
            "source_branch": self._branch_id,
            "target_branch": "maibot",
            "target_scope": group_name.strip()[:120],
            "visibility": "group",
            "content": clean_text,
            "reply_back": False,
        }
        if media_id:
            payload["media_id"] = media_id
        try:
            res = await post_fn(state.checkout_id, payload)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"发送群消息给 MaiGO 失败：{_format_exc(exc)}"}
        sig = res.get("signal") if isinstance(res.get("signal"), dict) else {}
        photo_clause = "（附带游戏截图，群里会先发图紧跟配文）" if media_id else ""
        out: Dict[str, Any] = {
            "ok": True,
            "signal_id": sig.get("id"),
            "target_group": group_name.strip() or "默认互通群",
            "message": f"已发往副屏群聊（{group_name.strip() or '默认互通群'}）{photo_clause}：{clean_text[:80]}",
        }
        if media_id:
            out["media_id"] = media_id
        return out

    async def check_cross_branch_messages(self) -> Dict[str, Any]:
        """由工具调用：只读查看副屏近期动态与当前未结案的跨端便条清单。"""
        open_notes = [
            {
                "signal_id": s.id,
                "status": s.status,
                "requester": s.requester,
                "content": s.content,
            }
            for s in self.open_live_signals()
        ]
        live_context = ""
        get_ctx_fn = getattr(self._client, "get_context", None)
        if callable(get_ctx_fn):
            try:
                raw = await get_ctx_fn(branch_id=self._branch_id, target_visibility="public", timeout_ms=2_500)
                if isinstance(raw, dict):
                    live_context = str(raw.get("live_context") or "").strip()
            except Exception as exc:  # noqa: BLE001
                self._log_throttled_warning("查看副屏动态失败", exc)
        return {
            "ok": True,
            "open_notes": open_notes,
            "recent_cross_branch": live_context or "最近半小时副屏没有新的重要动态。",
        }

    def _record_live_highlight(self, text: str, *, game: str = "", as_current: bool = False) -> None:
        clean = " ".join((text or "").split()).strip()[:160]
        if not clean:
            return
        if game:
            self._current_game = game.strip()[:64]
        if as_current:
            self._current_activity = clean
        if clean not in self._recent_highlights:
            self._recent_highlights.append(clean)
            del self._recent_highlights[:-_MAX_LIVE_HIGHLIGHTS]

    async def _on_game_progress(self, event_name: str, payload: GamePayload, source: str) -> None:
        del source
        if self._active_state() is None:
            return
        msg = (payload.message or "").strip()
        if not msg:
            return
        is_milestone = event_name == CoreEvents.GAME_MILESTONE or payload.event_type == "milestone"
        self._record_live_highlight(msg, game=payload.game, as_current=not is_milestone)
        now = int(self._clock_ms())
        # 高信号里程碑或交付总结时做 5 秒节流即时心跳，让副屏 QQ 几秒内看到游戏进展
        if now - self._last_live_push_ms >= _MILESTONE_HEARTBEAT_MIN_GAP_MS:
            self._last_live_push_ms = now
            await self.flush_heartbeat()

    async def _on_body_progress(self, event_name: str, payload: BodyEventPayload, source: str) -> None:
        del event_name, source
        if self._active_state() is None:
            return
        kind = str(getattr(payload, "kind", "") or "").strip().lower()
        if kind not in ("died", "respawned"):
            return
        detail = str(getattr(payload, "detail", "") or getattr(payload, "message", "") or "").strip()
        summary = detail or ("在游戏里刚寄了一次" if kind == "died" else "刚重生回营地")
        self._record_live_highlight(summary, game=str(getattr(payload, "game", "") or ""))

    async def recall_cross_branch(
        self,
        query: str,
        *,
        limit: int = 3,
        timeout_ms: int = 800,
    ) -> List[Dict[str, Any]]:
        """场中联邦回忆：向 MaiGO 短超时拉取其他分支（QQ群/B站/X/跨端约定）的高置信度记录。

        触发条件：主播调用 ``memory_recall(scope="all")`` 时并行执行；
        降级约束：客户端未实现 ``recall``、服务端离线或超时均静默返回空列表，绝不拖慢直播决策。
        """
        cleaned = (query or "").strip()
        recall_fn = getattr(self._client, "recall", None)
        if not cleaned or not callable(recall_fn):
            return []
        try:
            raw = await recall_fn(
                query=cleaned[:120],
                days=0,
                limit=max(1, min(int(limit), 5)),
                target_visibility="public",
                branch_id=self._branch_id,
                high_confidence_only=True,
                include_structured=True,
                timeout_ms=timeout_ms,
            )
        except Exception as exc:  # noqa: BLE001 - 联邦回忆失败静默放行，不影响本地检索
            self._log_throttled_warning("MaiGO 场中跨端回忆查询失败", exc)
            return []

        if not isinstance(raw, dict):
            return []
        hits = raw.get("hits")
        results: List[Dict[str, Any]] = []
        if isinstance(hits, list):
            for item in hits:
                if not isinstance(item, dict):
                    continue
                text = str(item.get("text") or "").strip()
                if not text:
                    continue
                # 跳过来自本地直播归档的条目，避免与 Amaidesu 本地混合检索重复占坑
                if "· 直播《" in text or "· 直播间" in text:
                    continue
                results.append(
                    {
                        "item_type": str(item.get("item_type") or "cross_branch"),
                        "item_id": int(item.get("item_id") or 0),
                        "text": text,
                        "occurred_at_ms": int(item.get("occurred_at_ms") or self._clock_ms()),
                    }
                )
        return results[: max(1, int(limit))]

    async def push_settled_session(
        self,
        live_session_id: int,
        *,
        archive_repo: Any = None,
        commitments_repo: Any = None,
        sessions_repo: Any = None,
        game_player_repo: Any = None,
        event_repo: Any = None,
        social_fact_repo: Any = None,
        chat_repo: Any = None,
        viewer_repo: Any = None,
        work_docs_repo: Any = None,
        save_id: Optional[str] = None,
    ) -> bool:
        """下播整理完成后读取本场结构化成品、L0 原件与 L2 社交事实并执行签入；离线失败时落盘待补推。"""
        sid = int(live_session_id)
        state = self._sessions.get(sid)
        if state is None or state.checked_in:
            return False

        if state.discarded:
            return await self._submit_checkin(
                state,
                {"ended_at_ms": state.ended_at_ms or self._clock_ms(), "discarded": True},
            )

        effective_save = (save_id or "").strip() or state.save_id or self._current_save_id
        ended_ms = state.ended_at_ms or self._clock_ms()
        overview = ""
        if sessions_repo is not None:
            overview, repo_ended_ms = await extract_session_meta(sessions_repo, sid)
            if repo_ended_ms is not None and repo_ended_ms > 0:
                ended_ms = repo_ended_ms

        archive_lines = await extract_archive_lines(archive_repo, sid, fallback_save=effective_save)
        promises = await extract_promises(
            commitments_repo,
            sid=sid,
            started_at_ms=state.started_at_ms,
            open_promises=state.open_promises,
            resolved_promises=self._pending_resolved_promises,
            fallback_save=effective_save,
        )
        interactions = await extract_interactions(game_player_repo, sid)
        game_event_records = await extract_game_events(event_repo, sid, fallback_save=effective_save)
        speech_records = await extract_key_speeches(
            chat_repo, sid, viewer_repo=viewer_repo, fallback_save=effective_save
        )
        work_doc_records = await extract_work_docs(
            work_docs_repo, sid, save_id=effective_save, occurred_at_ms=int(ended_ms)
        )
        social_facts = await extract_social_facts(social_fact_repo, sid=sid, save_id=effective_save)
        consumed = sorted(self._all_consumed_seed_ids | set(self._pending_consumed_seed_ids))
        payload: Dict[str, Any] = {
            "ended_at_ms": int(ended_ms),
            "overview": overview,
            "save_id": effective_save,
            "save_summary": "",
            "archive_lines": archive_lines,
            "archive_records": [*game_event_records, *speech_records, *work_doc_records],
            "promises": promises,
            "interactions": interactions,
            "social_facts": social_facts,
            "consumed_seed_ids": consumed,
            "discarded": False,
        }
        return await self._submit_checkin(state, payload)

    async def replay_pending_checkins(self) -> int:
        """重放因离线落盘的待补推签入记录；返回成功补送条数。"""
        if not self._pending_log.enabled:
            return 0
        async with self._file_lock:
            records = await asyncio.to_thread(self._pending_log.read_all)
            if not records:
                return 0
            remaining: List[Dict[str, Any]] = []
            delivered = 0
            stop_batch = False
            for idx, item in enumerate(records):
                if stop_batch:
                    remaining.append(item)
                    continue
                checkout_id = str(item.get("checkout_id") or "").strip()
                body = item.get("payload")
                if not checkout_id or not isinstance(body, dict):
                    continue
                try:
                    await self._client.checkin(checkout_id, body)
                    delivered += 1
                except MaiGORejected as exc:
                    logger.warning(f"MaiGO 补推签入被服务端拒收（丢弃记录 {checkout_id}）: {_format_exc(exc)}")
                except Exception as exc:  # noqa: BLE001 - 服务端仍离线则保留后续记录留待下次启动
                    logger.warning(f"MaiGO 补推签入失败（保留 {len(records) - idx} 条待下次启动）: {_format_exc(exc)}")
                    remaining.append(item)
                    stop_batch = True
            await asyncio.to_thread(self._pending_log.rewrite, remaining)
            return delivered

    async def run_startup_backfill(self) -> int:
        """首次连通时后台低速回填历史库高信噪比记录；未配置时返回 0。"""
        if self._backfiller is None:
            return 0
        return await self._backfiller.run()

    async def _run_startup_sync(self) -> None:
        if self._pending_log.enabled:
            await self.replay_pending_checkins()
        await self.run_startup_backfill()

    async def _on_live_started(self, event_name: str, payload: LiveStartedPayload, source: str) -> None:
        del event_name, source
        await self.ensure_checked_out(payload)

    async def _on_rundown_changed(self, event_name: str, payload: RundownChangedPayload, source: str) -> None:
        del event_name, source
        if (payload.total > 0 and payload.index >= payload.total) or payload.index < 0 or not payload.segment_id:
            self._current_segment_title = ""
        else:
            self._current_segment_title = payload.segment_title
        state = self._active_state()
        if state is None:
            return
        state.segment_title = self._current_segment_title
        await self.flush_heartbeat()

    async def _on_live_ended(self, event_name: str, payload: LiveEndedPayload, source: str) -> None:
        del event_name, source
        if payload.kind == SESSION_KIND_REHEARSAL:
            return
        sid = int(payload.live_session_id)
        if self._active_session_id == sid:
            self._active_session_id = None
        await self._stop_sse()
        await self._stop_heartbeat()
        state = self._sessions.get(sid)
        if state is None:
            return
        state.ended_at_ms = int(payload.ended_at_ms)
        state.discarded = bool(payload.empty_discarded or payload.deleted)
        if state.discarded and not state.checked_in:
            await self._submit_checkin(state, {"ended_at_ms": state.ended_at_ms, "discarded": True})

    def _active_state(self) -> Optional[_SessionCheckoutState]:
        return self._sessions.get(self._active_session_id) if self._active_session_id is not None else None

    def _parse_checkout_state(
        self,
        *,
        sid: int,
        payload: LiveStartedPayload,
        raw: Dict[str, Any],
        checkout_id: str,
    ) -> _SessionCheckoutState:
        stable_brief = str(raw.get("stable_brief") or "").strip()
        live_context = str(raw.get("live_context") or "").strip()
        save_brief = str(raw.get("save_brief") or "").strip()
        brief_etag = str(raw.get("brief_etag") or "").strip()

        promises = [
            CachedPromiseEntry(
                anchor_id=int(item.get("id") or 0),
                content=str(item.get("content") or ""),
                status=str(item.get("status") or "open"),
                source_branch=str(item.get("source_branch") or ""),
                save_id=item.get("save_id"),
            )
            for item in (raw.get("open_promises") or ())
            if isinstance(item, dict)
        ]

        topic_cards: List[CachedTopicCard] = []
        for item in raw.get("topic_cards") or ():
            if not isinstance(item, dict):
                continue
            seed_id = int(item.get("seed_id") or item.get("id") or 0)
            if seed_id > 0:
                topic_cards.append(
                    CachedTopicCard(
                        seed_id=seed_id,
                        title=str(item.get("title") or ""),
                        summary=str(item.get("summary") or ""),
                        reaction=str(item.get("reaction") or ""),
                        source_branch=str(item.get("source_branch") or ""),
                        transition_hint=str(item.get("transition_hint") or ""),
                    )
                )

        person_index: Dict[Tuple[str, str], CachedPersonEntry] = {}
        for item in raw.get("person_directory") or ():
            if not isinstance(item, dict):
                continue
            plat = str(item.get("platform") or "")
            ext = str(item.get("external_id") or "")
            hint = str(item.get("prompt_hint") or "").strip()
            key = (_normalize_platform(plat), _normalize_external_id(plat, ext))
            if key[0] and key[1] and hint:
                person_index[key] = CachedPersonEntry(
                    person_id=int(item.get("person_id") or 0),
                    platform=plat,
                    external_id=ext,
                    display_name=str(item.get("display_name") or ""),
                    prompt_hint=hint,
                )

        extension = format_brief_extension(
            stable_brief=stable_brief,
            open_promises=promises,
            save_brief=save_brief,
            current_branch_id=self._branch_id,
        )
        return _SessionCheckoutState(
            live_session_id=sid,
            checkout_id=checkout_id,
            started_at_ms=int(payload.started_at_ms),
            brief_etag=brief_etag,
            stable_brief=stable_brief,
            live_context=live_context,
            save_brief=save_brief,
            brief_extension_text=extension,
            open_promises=promises,
            topic_cards=topic_cards,
            person_index=person_index,
            title=payload.title or "",
            segment_title=self._current_segment_title,
            save_id=self._current_save_id,
        )

    def _start_heartbeat(self) -> None:
        if self._heartbeat_task is not None and not self._heartbeat_task.done():
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("当前无运行中事件循环，跳过启动 MaiGO 心跳任务")
            return
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(), name="maigo-sync-heartbeat")

    async def _stop_heartbeat(self) -> None:
        task = self._heartbeat_task
        self._heartbeat_task = None
        if task is None or task.done():
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def _heartbeat_loop(self) -> None:
        while self._active_state() is not None:
            await asyncio.sleep(self._heartbeat_interval_ms / 1000)
            if self._active_state() is None:
                return
            await self.flush_heartbeat()

    def _start_sse(self) -> None:
        if not self._sse_enabled:
            return
        if self._sse_task is not None and not self._sse_task.done():
            return
        if not callable(getattr(self._client, "stream_notifications", None)):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._sse_task = asyncio.create_task(self._sse_loop(), name="maigo-sync-sse")

    async def _stop_sse(self) -> None:
        task = self._sse_task
        self._sse_task = None
        if task is None or task.done():
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def _sse_loop(self) -> None:
        """开播期间订阅 MaiGO SSE 通知流，收到新 ``to_live`` 信令立即增量拉取投递。"""
        backoff_s = 2.0
        stream_fn = getattr(self._client, "stream_notifications", None)
        if not callable(stream_fn):
            return
        while self._active_state() is not None:
            try:
                async for event_name, data in stream_fn():
                    backoff_s = 2.0
                    state = self._active_state()
                    if state is None:
                        return
                    if event_name == "session_signal":
                        if str(data.get("direction") or "") == "to_live" and (
                            not data.get("checkout_id") or str(data.get("checkout_id")) == state.checkout_id
                        ):
                            await self.pull_pending_signals()
            except asyncio.CancelledError:
                return
            except Exception as exc:  # noqa: BLE001 - SSE 断连静默退避重连，期间由心跳兜底不丢单
                self._log_throttled_warning("MaiGO SSE 实时订阅断开（心跳兜底中）", exc)
                if self._active_state() is None:
                    return
                await asyncio.sleep(backoff_s)
                backoff_s = min(30.0, backoff_s * 2.0)

    def _spawn_replay_if_loop_running(self) -> None:
        if not self._pending_log.enabled and self._backfiller is None:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("当前无运行中事件循环，启动时延迟补推与回填")
            return
        task = asyncio.create_task(self._run_startup_sync(), name="maigo-startup-sync")
        self._background_tasks.add(task)
        task.add_done_callback(self._on_bg_task_done)

    def _on_bg_task_done(self, task: asyncio.Task[Any]) -> None:
        self._background_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning(f"MaiGO 后台任务 {task.get_name()} 异常退出: {_format_exc(exc)}", exc=exc)

    def _log_throttled_warning(self, prefix: str, exc: Exception) -> None:
        msg = _format_exc(exc)
        if msg != self._last_error_text:
            self._last_error_text = msg
            logger.warning(f"{prefix}（后续同因降为 debug）: {msg}")
        else:
            logger.debug(f"{prefix}（同因）: {msg}")

    async def _submit_checkin(self, state: _SessionCheckoutState, payload: Dict[str, Any]) -> bool:
        last_error_text = ""
        try:
            for delay_ms in (0, *self._retry_delays_ms):
                if delay_ms > 0:
                    await asyncio.sleep(delay_ms / 1000)
                try:
                    await self._client.checkin(state.checkout_id, payload)
                    state.checked_in = True
                    self._sessions.pop(state.live_session_id, None)
                    logger.info(f"MaiGO 下播签入成功: session={state.live_session_id}, checkout={state.checkout_id}")
                    if self._checkin_sent_log is not None and self._checkin_sent_log.enabled:
                        self._checkin_sent_log.append_sent(
                            live_session_id=state.live_session_id,
                            title=state.title,
                            checkout_id=state.checkout_id,
                            sent_at_ms=int(self._clock_ms()),
                            discarded=bool(state.discarded),
                            payload=payload,
                        )
                    return True
                except MaiGORejected as exc:
                    logger.warning(f"MaiGO 下播签入被服务端拒收（不再重试）: {_format_exc(exc)}")
                    state.checked_in = True
                    self._sessions.pop(state.live_session_id, None)
                    return False
                except Exception as exc:  # noqa: BLE001 - 暂时失败继续下一档退避，最后落盘待补推
                    last_error_text = _format_exc(exc)
                    logger.warning(f"MaiGO 下播签入失败（checkout={state.checkout_id}）: {last_error_text}")
        except asyncio.CancelledError:
            # 停机取消时若尚未签入，立即同步落盘进待补推队列，避免 30s 签入中途被取消导致整场成果丢失
            if not state.checked_in:
                state.checked_in = True
                self._sessions.pop(state.live_session_id, None)
                if self._pending_log.enabled:
                    try:
                        self._pending_log.append(
                            state.checkout_id,
                            payload,
                            live_session_id=state.live_session_id,
                            title=state.title,
                            failed_at_ms=int(self._clock_ms()),
                            error_text="cancelled_during_shutdown",
                        )
                        logger.warning(f"MaiGO 下播签入在取消停机时已同步落盘待补推队列: checkout={state.checkout_id}")
                    except OSError as exc:
                        logger.warning(f"取消时写入 MaiGO 待补推队列失败: {_format_exc(exc)}", exc=exc)
            raise

        state.checked_in = True
        self._sessions.pop(state.live_session_id, None)
        if self._pending_log.enabled:
            async with self._file_lock:
                try:
                    await asyncio.to_thread(
                        self._pending_log.append,
                        state.checkout_id,
                        payload,
                        live_session_id=state.live_session_id,
                        title=state.title,
                        failed_at_ms=int(self._clock_ms()),
                        error_text=last_error_text,
                    )
                    logger.info(f"MaiGO 下播签入已写入待补推队列: checkout={state.checkout_id}")
                except OSError as exc:
                    logger.warning(f"写入 MaiGO 待补推队列失败: {_format_exc(exc)}", exc=exc)
        return False
