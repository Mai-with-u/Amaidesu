"""MaiGO 跨端同步的签出/签入生命周期：开播签出、下播整理签入与离线待补推。"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

from src.modules.events.payloads.live import LiveStartedPayload
from src.modules.logging import get_logger
from src.modules.maigo_sync.backfill import StartupHistoryBackfiller
from src.modules.maigo_sync.board import BoardMessageEntry, parse_board_messages
from src.modules.maigo_sync.brief_format import format_brief_extension
from src.modules.maigo_sync.checkin_payload import (
    CachedPersonEntry,
    CachedPromiseEntry,
    CachedTopicCard,
    SessionArtifacts,
    extract_archive_lines,
    extract_game_events,
    extract_interactions,
    extract_key_speeches,
    extract_promises,
    extract_session_meta,
    extract_social_facts,
    extract_work_docs,
)
from src.modules.maigo_sync.client import MaiGOAuthError, MaiGOClient, MaiGORejected
from src.modules.maigo_sync.errors import ThrottledWarningLogger, format_exc as _format_exc
from src.modules.maigo_sync.pending_log import PendingCheckinLog
from src.modules.maigo_sync.photo_buffer import SharedPhotoBuffer
from src.modules.maigo_sync.sync_log import CheckinSentLog, ReceivedItemLog
from src.modules.types.session_kind import SESSION_KIND_REHEARSAL

if TYPE_CHECKING:
    from src.modules.maigo_sync.live_signals import LiveSignalEntry

logger = get_logger("MaiGOBridge")

# 超时兜底阈值：单句发声若异常漏掉结束事件，45 秒后自动清除该发声记录，结束说话状态
_STALE_UTTERANCE_MS = 45_000
# 候场预签出用的伪场次主键：开播前还没有 live_sessions 行，先以它承载签出态；
# 正式开播时 ensure_checked_out 会把状态改挂到真实场次主键上
PRE_LIVE_SESSION_ID = 0
# 句末换气余韵窗口：话音刚落几秒内维持中等注意力负荷，避免副屏误判立刻秒回
_POST_SPEECH_ATTENTION_WINDOW_MS = 8_000
# 播中内存虚拟话题卡上限：超额时淘汰最老未用卡，防止长时间开播无限膨胀
_MAX_ACTIVE_TOPIC_CARDS = 24
_ACTIVE_AGENT_TASK_STATUSES = ("accepted", "running", "waiting_for_decision")


def parse_topic_cards(raw_topics: Any) -> List[CachedTopicCard]:
    """将服务端返回的话题投影列表规范化为本地虚拟话头卡对象。

    ``internal`` 标记运营内部话题：键缺失或值非布尔时按 False 解析，向后兼容旧服务端。
    """
    cards: List[CachedTopicCard] = []
    for item in raw_topics or ():
        if not isinstance(item, dict):
            continue
        seed_id = int(item.get("seed_id") or item.get("id") or 0)
        if seed_id <= 0:
            continue
        cards.append(
            CachedTopicCard(
                seed_id=seed_id,
                title=str(item.get("title") or ""),
                summary=str(item.get("summary") or ""),
                reaction=str(item.get("reaction") or ""),
                source_branch=str(item.get("source_branch") or ""),
                transition_hint=str(item.get("transition_hint") or ""),
                internal=item.get("internal") is True,
            )
        )
    return cards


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
    board_messages: List[BoardMessageEntry] = field(default_factory=list)
    phase: str = "live"
    countdown_ends_at_ms: Optional[int] = None
    stream_url: str = ""


class LiveRuntimeState:
    """桥内播中可变共享状态：三个协作者与桥各自持有同一实例的引用，标量字段经此对象读写保持一致。"""

    def __init__(self) -> None:
        self.sessions: Dict[int, _SessionCheckoutState] = {}
        self.failed_checkout_sessions: Set[int] = set()
        self.active_session_id: Optional[int] = None
        self.pending_consumed_seed_ids: List[int] = []
        self.all_consumed_seed_ids: Set[int] = set()
        self.pending_resolved_promises: Dict[int, str] = {}
        self.resolved_anchor_ids_in_session: Set[int] = set()
        self.current_segment_title: str = ""
        self.current_save_id: Optional[str] = None
        self.last_signal_id: int = 0
        self.active_signals: Dict[int, LiveSignalEntry] = {}
        # 群标识只在传输时使用，不放进交给模型的便条和回执。
        self.reply_groups: Dict[int, str] = {}
        self.pending_uploads: Dict[tuple[int, str, str], str] = {}
        self.outgoing_posts: Dict[int, Dict[str, Any]] = {}
        # 发送被拒时还没有外发编号，只能按原便条和本地照片编号核对。
        self.unqueued_photos: Dict[int, Set[str]] = {}
        self.delivered_signal_ids: Set[int] = set()
        # 最近一次已成功回写 MaiGO 的便条状态快照：重复更新/重复 done 在本地幂等返回，不再二次外发
        self.signal_update_receipts: Dict[int, Dict[str, Any]] = {}
        # 同一便条的更新串行化：两个 Agent 并发调用时后到者看到前者的回执，避免重复上传/PATCH
        self.signal_update_locks: Dict[int, asyncio.Lock] = {}
        self.current_game: str = ""
        self.current_activity: str = ""
        self.recent_highlights: List[str] = []
        self.recent_receipts: List[str] = []
        self.last_live_push_ms: int = 0
        self.last_heartbeat_ok_ms: int = 0
        self.active_utterance_ids: Set[str] = set()
        self.utterance_started_at: Dict[str, int] = {}
        self.last_speech_ended_ms: int = 0
        self.active_game_task_ids: Set[str] = set()
        self.last_topic_seed_id: int = 0

    def active_state(self) -> Optional[_SessionCheckoutState]:
        """返回当前活跃场次的签出状态；未签出时为 None。"""
        return self.sessions.get(self.active_session_id) if self.active_session_id is not None else None

    def reset_embodied_state(self) -> None:
        """清空单核身体占用状态（开播重签或下播结束时调用）。"""
        self.active_utterance_ids.clear()
        self.utterance_started_at.clear()
        self.last_speech_ended_ms = 0
        self.active_game_task_ids.clear()

    def embodied_load_snapshot(self, now_ts_ms: int) -> Tuple[bool, bool, str, Optional[int]]:
        """计算当前单核具身负荷快照 ``(speaking, hands_busy, attention_load, last_speech_end_ms)``。

        触发条件：心跳上报前调用；先清理超过 45 秒未收到结束事件的孤儿发声记录，
        防止 TTS 回调丢失时永久锁死说话态。
        """
        stale_ids = [
            uid
            for uid, started_ms in self.utterance_started_at.items()
            if now_ts_ms - started_ms >= _STALE_UTTERANCE_MS
        ]
        for uid in stale_ids:
            self.utterance_started_at.pop(uid, None)
            self.active_utterance_ids.discard(uid)

        speaking = bool(self.active_utterance_ids)
        hands_busy = bool(self.active_game_task_ids)
        recently_spoke = self.last_speech_ended_ms > 0 and (
            now_ts_ms - self.last_speech_ended_ms <= _POST_SPEECH_ATTENTION_WINDOW_MS
        )
        if hands_busy:
            attention_load = "high"
        elif speaking or recently_spoke:
            attention_load = "medium"
        else:
            attention_load = "low"
        last_end = self.last_speech_ended_ms if self.last_speech_ended_ms > 0 else None
        return speaking, hands_busy, attention_load, last_end

    def ingest_incremental_topics(self, raw_topics: Any) -> int:
        """将播中心跳带回的增量跨端公共话题热插进当前场次话头池，返回新增条数。"""
        state = self.active_state()
        if state is None or not raw_topics:
            return 0
        parsed = parse_topic_cards(raw_topics)
        if not parsed:
            return 0
        existing_ids = {card.seed_id for card in state.topic_cards}
        added = 0
        for card in parsed:
            if card.seed_id > self.last_topic_seed_id:
                self.last_topic_seed_id = card.seed_id
            if card.seed_id in existing_ids or card.seed_id in self.all_consumed_seed_ids:
                continue
            # 未用卡达到上限时移除最早的未用卡，保持话题匣始终留有空间接新话题
            unconsumed_indices = [idx for idx, item in enumerate(state.topic_cards) if not item.consumed]
            if len(unconsumed_indices) >= _MAX_ACTIVE_TOPIC_CARDS:
                del state.topic_cards[unconsumed_indices[0]]
            state.topic_cards.append(card)
            existing_ids.add(card.seed_id)
            added += 1
        return added


def _normalize_platform(platform: str) -> str:
    return (platform or "").strip().lower()


def _normalize_external_id(platform: str, external_id: str) -> str:
    cleaned = (external_id or "").strip()
    if _normalize_platform(platform) == "minecraft":
        return cleaned.lower()
    return cleaned


class CheckoutCoordinator:
    """签出/签入生命周期协作者；依赖经构造器显式注入，可独立实例化。"""

    def __init__(
        self,
        *,
        client: MaiGOClient,
        branch_id: str,
        live: LiveRuntimeState,
        clock_ms: Callable[[], int],
        retry_delays_ms: Tuple[int, ...],
        pending_log: PendingCheckinLog,
        checkin_sent_log: Optional[CheckinSentLog],
        received_log: Optional[ReceivedItemLog],
        backfiller: Optional[StartupHistoryBackfiller],
        checkout_lock: asyncio.Lock,
        file_lock: asyncio.Lock,
        background_tasks: Set[asyncio.Task[Any]],
        photo_buffer: SharedPhotoBuffer,
        warn: ThrottledWarningLogger,
        start_heartbeat: Callable[[], None],
        start_sse: Callable[[], None],
        stop_heartbeat: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> None:
        self._client = client
        self._branch_id = branch_id
        self._live = live
        self._clock_ms = clock_ms
        self._retry_delays_ms = retry_delays_ms
        self._pending_log = pending_log
        self._checkin_sent_log = checkin_sent_log
        self._received_log = received_log
        self._backfiller = backfiller
        self._checkout_lock = checkout_lock
        self._file_lock = file_lock
        self._background_tasks = background_tasks
        self._photo_buffer = photo_buffer
        self._warn = warn
        self._start_heartbeat = start_heartbeat
        self._start_sse = start_sse
        self._stop_heartbeat = stop_heartbeat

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
            existing = self._live.sessions.get(sid)
            if existing is not None:
                self._live.active_session_id = sid
                return True
            if sid in self._live.failed_checkout_sessions and not payload.resumed:
                return False

            if save_id is not None:
                self._live.current_save_id = save_id.strip() or None

            # 候场阶段已预签出（伪场次 0）：正式开播时改挂到真实场次上，不重复签出
            if await self._adopt_prelive_state(payload, sid=sid):
                return True

            request_body: Dict[str, Any] = {
                "branch_id": self._branch_id,
                "external_session_id": str(sid),
                "kind": "live",
                "visibility": "public",
                "title": payload.title or "",
                "platform": payload.platform or "bilibili",
                "room_id": payload.room_id or "",
                "segment_title": self._live.current_segment_title,
                "save_id": self._live.current_save_id,
            }
            try:
                raw = await self._client.checkout(request_body)
            except Exception as exc:  # noqa: BLE001 - 服务端不可达或拒收时安全降级为单机模式
                self._live.failed_checkout_sessions.add(sid)
                logger.warning(f"MaiGO 开播签出失败（场次 {sid} 降级为单机模式）: {_format_exc(exc)}", exc=exc)
                return False

            checkout_id = str(raw.get("checkout_id") or "").strip()
            if not checkout_id:
                self._live.failed_checkout_sessions.add(sid)
                logger.warning(f"MaiGO 开播签出响应缺少 checkout_id（场次 {sid} 降级）")
                return False

            state = self._parse_checkout_state(sid=sid, payload=payload, raw=raw, checkout_id=checkout_id)
            self._live.failed_checkout_sessions.discard(sid)
            self._live.sessions[sid] = state
            self._live.active_session_id = sid
            self._append_checkout_received_log(sid, state)
            self._reset_session_runtime(state)
            self._start_heartbeat()
            self._start_sse()
            logger.info(
                f"MaiGO 开播签出完成: session={sid}, checkout={checkout_id}, "
                f"话题卡={len(state.topic_cards)} 张, 跨端熟人={len(state.person_index)} 项"
            )
            return True

    def _append_checkout_received_log(self, sid: int, state: _SessionCheckoutState) -> None:
        """把签出响应里的简报与留言板留言记入本地接收回溯留档。"""
        if self._received_log is None or not self._received_log.enabled:
            return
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
        # 签出响应里的留言板留言单独留档（放进响应即已读，留档是本地唯一回溯凭据）
        self._received_log.append_board_messages(
            live_session_id=sid,
            messages=[asdict(item) for item in state.board_messages],
            received_via="checkout",
            received_at_ms=int(self._clock_ms()),
        )

    def _reset_session_runtime(self, state: _SessionCheckoutState) -> None:
        """新签出（候场预签出或正式开播）后重置本场播中可变状态。"""
        self._live.pending_consumed_seed_ids.clear()
        self._live.all_consumed_seed_ids.clear()
        self._live.pending_resolved_promises.clear()
        self._live.resolved_anchor_ids_in_session.clear()
        self._live.last_signal_id = 0
        self._live.active_signals.clear()
        self._live.reply_groups.clear()
        self._live.pending_uploads.clear()
        self._live.outgoing_posts.clear()
        self._live.unqueued_photos.clear()
        self._live.delivered_signal_ids.clear()
        self._live.signal_update_receipts.clear()
        self._live.signal_update_locks.clear()
        self._photo_buffer.clear()
        self._live.current_activity = ""
        self._live.recent_highlights.clear()
        self._live.recent_receipts.clear()
        self._live.last_live_push_ms = 0
        self._warn.last_error_text = ""
        self._live.last_heartbeat_ok_ms = 0
        self._live.reset_embodied_state()
        self._live.last_topic_seed_id = max((c.seed_id for c in state.topic_cards), default=0)

    async def _adopt_prelive_state(self, payload: LiveStartedPayload, *, sid: int) -> bool:
        """把候场预签出态改挂到正式场次上，并回写真实场次编号与正式开播时刻。

        候场预签出发生在 play 之前（场次还没建），状态挂在伪场次 ``0`` 上；正式
        开播时改为真实主键，服务端异步更新 ``external_session_id``/``started_at_ms``
        （失败不挡直播，下播签入仍带着原 checkout_id）。返回是否认领成功。
        """
        if payload.resumed:
            return False
        prelive_state = self._live.sessions.pop(PRE_LIVE_SESSION_ID, None)
        if prelive_state is None:
            return False
        adopted = replace(
            prelive_state,
            live_session_id=sid,
            title=(payload.title or prelive_state.title),
            started_at_ms=int(payload.started_at_ms),
            segment_title=self._live.current_segment_title,
            phase="live",
            countdown_ends_at_ms=None,
        )
        self._live.sessions[sid] = adopted
        self._live.active_session_id = sid
        self._append_checkout_received_log(sid, adopted)
        try:
            await self._client.heartbeat(
                adopted.checkout_id,
                {
                    "phase": "live",
                    "external_session_id": str(sid),
                    "started_at_ms": int(payload.started_at_ms),
                    "countdown_ends_at_ms": 0,
                    "title": payload.title or "",
                    "segment_title": self._live.current_segment_title,
                },
            )
        except Exception as exc:  # noqa: BLE001 - 回写失败只降级，下播签入仍有效
            self._warn.log("候场预签出改挂正式场次失败（继续直播）", exc)
        self._reset_session_runtime(adopted)
        self._start_heartbeat()
        self._start_sse()
        logger.info(
            f"MaiGO 候场预签出已转正式场次: session={sid}, checkout={adopted.checkout_id}, "
            f"话题卡={len(adopted.topic_cards)} 张"
        )
        return True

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
        """开播前预签出：提前拉好简报/话头/熟人并让其他端知道正在候场。

        启动保活心跳防止候场超过过期阈值被其他端误判离线；正式开播后才启动
        SSE 与播中话题消费。服务端离线时降级返回 False，不阻断候场。
        """
        async with self._checkout_lock:
            if self._live.sessions:
                return True
            now = int(self._clock_ms())
            payload = LiveStartedPayload(
                live_session_id=PRE_LIVE_SESSION_ID,
                kind=kind,
                title=title or None,
                platform=platform,
                room_id=room_id,
                started_at_ms=now,
            )
            request_body: Dict[str, Any] = {
                "branch_id": self._branch_id,
                "external_session_id": f"prelive-{now}",
                "kind": "live",
                "visibility": "public",
                "title": title or "",
                "platform": platform or "bilibili",
                "room_id": room_id or "",
                "segment_title": self._live.current_segment_title,
                "save_id": self._live.current_save_id,
                "phase": "prelive",
                "countdown_ends_at_ms": int(countdown_ends_at_ms),
                "stream_url": stream_url or "",
            }
            try:
                raw = await self._client.checkout(request_body)
            except Exception as exc:  # noqa: BLE001 - 服务端不可达时降级为单机候场
                logger.warning(f"MaiGO 候场预签出失败（降级为单机候场）: {_format_exc(exc)}", exc=exc)
                return False
            checkout_id = str(raw.get("checkout_id") or "").strip()
            if not checkout_id:
                logger.warning("MaiGO 候场预签出响应缺少 checkout_id（降级为单机候场）")
                return False
            state = self._parse_checkout_state(
                sid=PRE_LIVE_SESSION_ID, payload=payload, raw=raw, checkout_id=checkout_id
            )
            state.phase = "prelive"
            state.countdown_ends_at_ms = int(countdown_ends_at_ms) if countdown_ends_at_ms > 0 else None
            state.stream_url = stream_url or ""
            self._live.sessions[PRE_LIVE_SESSION_ID] = state
            self._live.active_session_id = PRE_LIVE_SESSION_ID
            self._reset_session_runtime(state)
            self._start_heartbeat()
            logger.info(
                f"MaiGO 候场预签出完成: checkout={checkout_id}, "
                f"话题卡={len(state.topic_cards)} 张, 跨端熟人={len(state.person_index)} 项"
            )
            return True

    async def sync_phase(
        self,
        *,
        phase: str,
        countdown_ends_at_ms: Optional[int] = None,
        stream_url: Optional[str] = None,
    ) -> bool:
        """同步最新直播阶段（prelive / live / maintenance）与倒计时到 MaiGO。"""
        state = self._live.active_state()
        if state is None:
            return False
        state.phase = phase
        if countdown_ends_at_ms is not None:
            state.countdown_ends_at_ms = None if countdown_ends_at_ms <= 0 else int(countdown_ends_at_ms)
        if phase == "live":
            state.countdown_ends_at_ms = None
        if stream_url is not None:
            state.stream_url = stream_url
        body: Dict[str, Any] = {
            "phase": state.phase,
            "title": state.title,
            "segment_title": self._live.current_segment_title or state.segment_title,
        }
        if countdown_ends_at_ms is not None or phase == "live":
            body["countdown_ends_at_ms"] = state.countdown_ends_at_ms or 0
        if stream_url is not None:
            body["stream_url"] = state.stream_url
        try:
            await self._client.heartbeat(state.checkout_id, body)
        except Exception as exc:  # noqa: BLE001 - 阶段同步失败仅降级告警，不挡本地状态机
            self._warn.log("MaiGO 阶段同步心跳失败", exc)
            return False
        self._live.last_heartbeat_ok_ms = int(self._clock_ms())
        return True

    async def abort_prelive(self) -> bool:
        """候场取消：停掉候场保活心跳并把预签出以 ``discarded=true`` 作废。"""
        async with self._checkout_lock:
            state = self._live.sessions.pop(PRE_LIVE_SESSION_ID, None)
            if state is None:
                return False
            if self._live.active_session_id == PRE_LIVE_SESSION_ID:
                self._live.active_session_id = None
            state = replace(state, ended_at_ms=int(self._clock_ms()))
        if self._stop_heartbeat is not None:
            await self._stop_heartbeat()
        return await self._submit_checkin(state, {"ended_at_ms": state.ended_at_ms, "discarded": True})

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
                source_group=str(item.get("source_group") or ""),
            )
            for item in (raw.get("open_promises") or ())
            if isinstance(item, dict)
        ]

        topic_cards = parse_topic_cards(raw.get("topic_cards"))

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

        board_messages = parse_board_messages(raw.get("board_messages"))

        extension = format_brief_extension(
            stable_brief=stable_brief,
            open_promises=promises,
            save_brief=save_brief,
            current_branch_id=self._branch_id,
            board_messages=board_messages,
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
            board_messages=board_messages,
            title=payload.title or "",
            segment_title=self._live.current_segment_title,
            save_id=self._live.current_save_id,
        )

    async def push_settled_session(
        self,
        live_session_id: int,
        *,
        artifacts: SessionArtifacts,
        save_id: Optional[str] = None,
    ) -> bool:
        """下播整理完成后读取本场结构化成品、L0 原件与 L2 社交事实并执行签入；离线失败时落盘待补推。"""
        sid = int(live_session_id)
        state = self._live.sessions.get(sid)
        if state is None or state.checked_in:
            return False

        if state.discarded:
            return await self._submit_checkin(
                state,
                {"ended_at_ms": state.ended_at_ms or self._clock_ms(), "discarded": True},
            )

        effective_save = (save_id or "").strip() or state.save_id or self._live.current_save_id
        ended_ms = state.ended_at_ms or self._clock_ms()
        overview, repo_ended_ms = await extract_session_meta(artifacts, sid)
        if repo_ended_ms is not None and repo_ended_ms > 0:
            ended_ms = repo_ended_ms

        archive_lines = await extract_archive_lines(artifacts, sid, fallback_save=effective_save)
        promises = await extract_promises(
            artifacts,
            sid=sid,
            started_at_ms=state.started_at_ms,
            open_promises=state.open_promises,
            resolved_promises=self._live.pending_resolved_promises,
            fallback_save=effective_save,
        )
        interactions = await extract_interactions(artifacts, sid)
        game_event_records = await extract_game_events(artifacts, sid, fallback_save=effective_save)
        speech_records = await extract_key_speeches(artifacts, sid, fallback_save=effective_save)
        work_doc_records = await extract_work_docs(artifacts, sid, save_id=effective_save, occurred_at_ms=int(ended_ms))
        social_facts = await extract_social_facts(artifacts, sid=sid, save_id=effective_save)
        consumed = sorted(self._live.all_consumed_seed_ids | set(self._live.pending_consumed_seed_ids))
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

    async def _submit_checkin(self, state: _SessionCheckoutState, payload: Dict[str, Any]) -> bool:
        last_error_text = ""
        try:
            for delay_ms in (0, *self._retry_delays_ms):
                if delay_ms > 0:
                    await asyncio.sleep(delay_ms / 1000)
                try:
                    await self._client.checkin(state.checkout_id, payload)
                    state.checked_in = True
                    self._live.sessions.pop(state.live_session_id, None)
                    logger.info(f"MaiGO 下播签入成功: session={state.live_session_id}, checkout={state.checkout_id}")
                    # 签入已把本场 L1/L0/L2 同步至 MaiGO，写入回填断点防止下次启动以 backfill 键双写
                    if self._backfiller is not None and not state.discarded and state.live_session_id > 0:
                        try:
                            await asyncio.to_thread(self._backfiller.mark_session_synced, state.live_session_id)
                        except OSError as exc:
                            logger.warning(f"回填断点登记已签入场次 {state.live_session_id} 失败: {_format_exc(exc)}")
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
                except MaiGOAuthError as exc:
                    # 鉴权失败（401/403）不可永久丢弃签入载荷，立即落盘待令牌修正后补推
                    last_error_text = _format_exc(exc)
                    logger.warning(f"MaiGO 下播签入鉴权失败（写入待补推队列）: {last_error_text}")
                    break
                except MaiGORejected as exc:
                    logger.warning(f"MaiGO 下播签入被服务端拒收（不再重试）: {_format_exc(exc)}")
                    state.checked_in = True
                    self._live.sessions.pop(state.live_session_id, None)
                    return False
                except Exception as exc:  # noqa: BLE001 - 暂时失败继续下一档退避，最后落盘待补推
                    last_error_text = _format_exc(exc)
                    logger.warning(f"MaiGO 下播签入失败（checkout={state.checkout_id}）: {last_error_text}")
        except asyncio.CancelledError:
            # 停机取消时若尚未签入，立即同步落盘进待补推队列，避免 30s 签入中途被取消导致整场成果丢失
            if not state.checked_in:
                state.checked_in = True
                self._live.sessions.pop(state.live_session_id, None)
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
        self._live.sessions.pop(state.live_session_id, None)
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
                    rec_sid = int(item.get("live_session_id") or 0)
                    if self._backfiller is not None and rec_sid > 0 and not bool(body.get("discarded")):
                        try:
                            await asyncio.to_thread(self._backfiller.mark_session_synced, rec_sid)
                        except OSError as exc:
                            logger.warning(f"补推后登记回填断点失败（session={rec_sid}）: {_format_exc(exc)}")
                except MaiGOAuthError as exc:
                    # 鉴权失败保留当前及后续待补推记录，避免错误令牌清空整份待补推历史
                    logger.warning(
                        f"MaiGO 补推签入鉴权失败（保留 {len(records) - idx} 条待令牌修正）: {_format_exc(exc)}"
                    )
                    remaining.append(item)
                    stop_batch = True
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
