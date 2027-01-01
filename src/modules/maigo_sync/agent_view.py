"""MaiGO 播中视图：主播 Agent 与跨端工具在直播期间读取签出内容、上报播中状态、调用跨端发送能力的对外接口。

与观测面（MaiGOSyncStatus，给观测页轮询）和生命周期入口（MaiGOLifecycle，管接线与签出/签入）
按消费角色分开：本类只承载播中会被 Agent 侧碰到的成员。HTTP 传输逻辑仍留在各协作者与本类对
客户端的直接调用里，本类不改变任何传输行为。
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from src.modules.logging import get_logger
from src.modules.maigo_sync.brief_format import format_brief_extension
from src.modules.maigo_sync.checkin_payload import CachedPromiseEntry
from src.modules.maigo_sync.checkout import (
    PRE_LIVE_SESSION_ID,
    LiveRuntimeState,
    _SessionCheckoutState,
    _normalize_external_id,
    _normalize_platform,
)
from src.modules.maigo_sync.client import MaiGOClient, MaiGORejected
from src.modules.maigo_sync.config_schema import GroupChannelConfig
from src.modules.maigo_sync.errors import ThrottledWarningLogger, format_exc as _format_exc
from src.modules.maigo_sync.live_signals import LiveSignalEntry, LiveSignalsCoordinator, _MAX_LIVE_HIGHLIGHTS
from src.modules.maigo_sync.photo_buffer import SharedPhotoBuffer
from src.modules.maigo_sync.sync_log import ReceivedItemLog
from src.modules.storage.models.talk_card import TalkCard

__all__ = ["MaiGOAgentView"]

logger = get_logger("MaiGOBridge")

_MAX_CARD_BODY_CHARS = 1000
_MAX_CARD_TITLE_CHARS = 120
# 高信号里程碑或交付总结的即时心跳最小间隔：避免副屏推送刷屏
_MILESTONE_HEARTBEAT_MIN_GAP_MS = 5_000


class MaiGOAgentView:
    """播中视图面：主播 Agent 与跨端工具的消费入口，播中心跳泵也由本面承载。

    触发条件：由 ``MaiGOBridge`` 装配构造，直播期间被主播 Agent、跨端工具提供者
    与问题反馈推送服务调用；执行顺序：签出后读冻结简报/虚拟话头卡/熟人映射 ->
    播中心跳回传已选话头与具身状态并拉回信令 -> 工具调用更新便条、发群、贴留言板。
    本面不做装配与事件接线，签出/签入排队与观测快照分别在生命周期入口与观测面。
    """

    def __init__(
        self,
        *,
        client: MaiGOClient,
        branch_id: str,
        live: LiveRuntimeState,
        signals: LiveSignalsCoordinator,
        clock_ms: Callable[[], int],
        warn: ThrottledWarningLogger,
        expose_tools: bool,
        inject_topic_cards: bool,
        inject_person_cues: bool,
        group_channels: Sequence[GroupChannelConfig],
        photo_buffer: SharedPhotoBuffer,
        received_log: Optional[ReceivedItemLog],
        heartbeat_interval_ms: int,
        background_tasks: Set[asyncio.Task[Any]],
    ) -> None:
        self._client = client
        self._branch_id = branch_id
        self._live = live
        self._signals = signals
        self._clock_ms = clock_ms
        self._warn = warn
        self._expose_tools = bool(expose_tools)
        self._inject_topic_cards = bool(inject_topic_cards)
        self._inject_person_cues = bool(inject_person_cues)
        # 主动发群频道名录：直播端只报别名，真正的群标识留在这里不外泄给提示词
        self._group_channels: Tuple[GroupChannelConfig, ...] = tuple(group_channels)
        self._group_target_by_id: Dict[str, str] = {c.id: c.target for c in self._group_channels}
        self._photo_buffer = photo_buffer
        # 观测留档：直播期收到内容（None = 不留档，零 I/O）
        self._received_log = received_log
        self._heartbeat_interval_ms = heartbeat_interval_ms
        self._heartbeat_task: Optional[asyncio.Task[None]] = None
        # 留言板端名册：启动后台拉取一次并缓存（(端标识, 显示名) 列表），失败留空不重试刷屏
        self._board_roster: List[Tuple[str, str]] = []
        self._background_tasks = background_tasks

    # ---- 配置与播中状态属性 ----

    @property
    def photo_buffer(self) -> SharedPhotoBuffer:
        """返回与游戏侧共享的近期干净截图缓存池（供 MinecraftAgent 写入与跨端工具读取）。"""
        return self._photo_buffer

    @property
    def expose_tools(self) -> bool:
        """是否允许注册播中跨端实时工具（``maigo_update_note`` / ``maigo_post_to_group`` / ``maigo_check_messages``）。"""
        return self._expose_tools

    @property
    def group_channels(self) -> Tuple[GroupChannelConfig, ...]:
        """返回已登记的主动发群频道名录（按配置顺序，空名录表示只能发往默认主互通群）。"""
        return self._group_channels

    @property
    def inject_topic_cards(self) -> bool:
        """是否启用向本地话题匣注入跨端话头卡。"""
        return self._inject_topic_cards

    @property
    def inject_person_cues(self) -> bool:
        """是否启用向本地线索推送注入跨端熟人线索。"""
        return self._inject_person_cues

    @property
    def branch_id(self) -> str:
        """本端在 MaiGO 的分支标识（留言板提及校验与观测展示用）。"""
        return self._branch_id

    @property
    def checkout_id(self) -> str:
        """当前活跃场次的 MaiGO 签出句柄；未签出时为空串。"""
        state = self._live.active_state()
        return state.checkout_id if state is not None else ""

    @property
    def brief_etag(self) -> str:
        """当前活跃场次签出的慢层简报 ETag；未签出时为空串。"""
        state = self._live.active_state()
        return state.brief_etag if state is not None else ""

    @property
    def is_live(self) -> bool:
        """当前是否处于已签出的正式开播状态。"""
        return self._live.active_state() is not None

    def resolve_group_target(self, channel_id: str) -> Optional[str]:
        """把直播端报的频道别名换成真实群标识；名录里没有这个别名时返回 None。"""
        return self._group_target_by_id.get((channel_id or "").strip())

    def open_live_signals(self) -> List[LiveSignalEntry]:
        """返回本场尚未结案的跨端实时事项列表（不含 ``kind="idea"`` 轻想法，避免把群友点子当成强制待办）。"""
        return self._signals.open_live_signals()

    # ---- 签出内容的播中读取 ----

    def render_brief_extension(self) -> str:
        """返回本场冻结的跨端记忆摘要扩展段（整场逐字节稳定，未签出或关闭时为空串）。"""
        state = self._live.active_state()
        return state.brief_extension_text if state is not None else ""

    def virtual_cards(self) -> List[TalkCard]:
        """将签出的未用跨端话头映射为负数 ID 的内存虚拟话题卡（不落本地库）。"""
        if not self._inject_topic_cards:
            return []
        state = self._live.active_state()
        if state is None:
            return []
        ts = state.started_at_ms or self._clock_ms()
        cards: List[TalkCard] = []
        for entry in state.topic_cards:
            # 运营内部话题卡不注入主播：跳过且不消费、不标记已用，跨端侧仍可正常使用
            if entry.consumed or entry.seed_id <= 0 or entry.internal:
                continue
            src_low = entry.source_branch.strip().lower()
            prefix = "[群里刚在聊]" if (src_low == "maibot" or "qq" in src_low) else "[今日见闻]"
            title = f"{prefix} {entry.title}".strip()[:_MAX_CARD_TITLE_CHARS]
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
        state = self._live.active_state()
        if state is not None:
            for item in state.topic_cards:
                if item.seed_id == seed_id:
                    item.consumed = True
                    card_title = item.title
        self._live.all_consumed_seed_ids.add(seed_id)
        if seed_id not in self._live.pending_consumed_seed_ids:
            self._live.pending_consumed_seed_ids.append(seed_id)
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
        state = self._live.active_state()
        if state is None:
            return None
        plat_key = _normalize_platform(platform)
        ext_key = _normalize_external_id(platform, external_id)
        if not plat_key or not ext_key:
            return None
        entry = state.person_index.get((plat_key, ext_key))
        return (entry.person_id, entry.prompt_hint) if entry is not None else None

    # ---- 跨端约定的播中了结 ----

    def mark_promise_resolved(self, anchor_id: int, *, status: str = "closed") -> None:
        """记录直播内确认兑现或作废的跨端约定，将在下播签入时一并回写。"""
        if status in ("closed", "void"):
            self._live.pending_resolved_promises[int(anchor_id)] = status

    def get_open_promise(self, anchor_id: int) -> Optional[CachedPromiseEntry]:
        """按锚点编号查询当前签出场次中尚未了结的跨端约定；未签出或已结案返回 None。"""
        state = self._live.active_state()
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
        self._live.resolved_anchor_ids_in_session.add(target_id)
        state.brief_extension_text = format_brief_extension(
            stable_brief=state.stable_brief,
            open_promises=state.open_promises,
            save_brief=state.save_brief,
            current_branch_id=self._branch_id,
            resolved_anchor_ids=set(self._live.resolved_anchor_ids_in_session),
            board_messages=state.board_messages,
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
        state = self._live.active_state()
        if state is None:
            return {"ok": False, "error": "当前未处于活跃直播签出状态，无法结案跨端约定"}
        target_id = int(anchor_id)
        entry = self.get_open_promise(target_id)
        if entry is None:
            return {"ok": False, "error": f"跨端约#{target_id} 不在本场未了结跨端约定清单中或已结案"}

        clean_note = " ".join((note or "").split()).strip()[:300]
        synced_now = False
        queued_for_checkin = False
        try:
            await self._client.resolve_promise(target_id, status=status, note=clean_note, branch_id=self._branch_id)
            synced_now = True
            self._live.pending_resolved_promises.pop(target_id, None)
        except MaiGORejected as exc:
            return {"ok": False, "error": f"MaiGO 服务端拒收跨端约#{target_id} 结案：{_format_exc(exc)}"}
        except Exception as exc:  # noqa: BLE001 - 服务端暂时离线/超时时转由下播签入回推兜底，并立即更新本场摘要
            self._warn.log(f"即时结案跨端约#{target_id} 失败（已转入下播签入回推并先行摘除本场摘要）", exc)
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

    # ---- 播中状态上报与跨端回忆 ----

    def update_save_id(self, save_id: Optional[str]) -> None:
        """记录游戏当前存档标识，供下一次心跳与签入附带。"""
        cleaned = (save_id or "").strip() or None
        self._live.current_save_id = cleaned
        state = self._live.active_state()
        if state is not None:
            state.save_id = cleaned

    async def flush_heartbeat(self, *, save_id: Optional[str] = None) -> bool:
        """主动向 MaiGO 上报当前环节、存档、播中实时近况与已选话头，并拉回未送达实时信令。"""
        state = self._live.active_state()
        if state is None:
            return False
        if save_id is not None:
            self.update_save_id(save_id)

        # 候场预签出期：只发保活心跳与阶段/倒计时快照，不上报播中活动也不提前消费话题卡
        if state.live_session_id == PRE_LIVE_SESSION_ID:
            prelive_body: Dict[str, Any] = {
                "title": state.title,
                "segment_title": self._live.current_segment_title or state.segment_title,
                "phase": state.phase,
                "countdown_ends_at_ms": state.countdown_ends_at_ms or 0,
            }
            if state.stream_url:
                prelive_body["stream_url"] = state.stream_url
            try:
                await self._client.heartbeat(state.checkout_id, prelive_body)
            except Exception as exc:  # noqa: BLE001 - 心跳失败仅告警，不中断候场
                self._warn.log("MaiGO 候场保活心跳失败", exc)
                return False
            self._warn.last_error_text = ""
            self._live.last_heartbeat_ok_ms = int(self._clock_ms())
            return True

        pending_seeds = list(self._live.pending_consumed_seed_ids)
        now_ms_val = int(self._clock_ms())
        speaking, hands_busy, attention_load, last_speech_end_ms = self._live.embodied_load_snapshot(now_ms_val)
        body: Dict[str, Any] = {
            "segment_title": self._live.current_segment_title or state.segment_title,
            "save_id": state.save_id if state.save_id is not None else self._live.current_save_id,
            "title": state.title,
            "phase": state.phase,
            "consumed_seed_ids": pending_seeds,
            "last_signal_id": self._live.last_signal_id,
            "live_activity": {
                "game": self._live.current_game,
                "current_activity": self._live.current_activity,
                "recent_highlights": list(self._live.recent_highlights[-_MAX_LIVE_HIGHLIGHTS:]),
                "speaking": speaking,
                "hands_busy": hands_busy,
                "attention_load": attention_load,
                "last_speech_end_ms": last_speech_end_ms,
                "updated_at_ms": now_ms_val,
            },
        }
        if self._inject_topic_cards:
            body["include_fresh_topics"] = True
            body["last_topic_id"] = int(self._live.last_topic_seed_id)
        try:
            resp = await self._client.heartbeat(state.checkout_id, body)
        except Exception as exc:  # noqa: BLE001 - 心跳失败仅告警，不中断直播
            self._warn.log("MaiGO 心跳上报失败", exc)
            return False

        if pending_seeds:
            sent = set(pending_seeds)
            self._live.pending_consumed_seed_ids = [s for s in self._live.pending_consumed_seed_ids if s not in sent]
        self._warn.last_error_text = ""
        self._live.last_heartbeat_ok_ms = int(self._clock_ms())
        if isinstance(resp, dict):
            raw_signals = resp.get("pending_signals")
            if isinstance(raw_signals, list) and raw_signals:
                await self._signals._ingest_incoming_signals(state.checkout_id, raw_signals)
            raw_topics = resp.get("fresh_topics")
            if self._inject_topic_cards and isinstance(raw_topics, list) and raw_topics:
                added = self._live.ingest_incremental_topics(raw_topics)
                if added > 0:
                    logger.info(f"播中心跳静默补充 {added} 张跨端公共话题卡进话题匣")
        return True

    async def recall_cross_branch(
        self,
        query: str,
        *,
        limit: int = 3,
        timeout_ms: int = 800,
    ) -> List[Dict[str, Any]]:
        """场中联邦回忆：向 MaiGO 短超时拉取其他分支（QQ群/B站/X/跨端约定）的高置信度记录。

        触发条件：主播调用 ``memory_recall(scope="all")`` 时并行执行；
        降级约束：服务端离线或超时均静默返回空列表，绝不拖慢直播决策。
        """
        cleaned = (query or "").strip()
        if not cleaned:
            return []
        try:
            raw = await self._client.recall(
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
            self._warn.log("MaiGO 场中跨端回忆查询失败", exc)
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
                # 跳过来自本地直播归档的条目，避免与 Amaidesu 本地混合检索重复注入同一条目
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

    # ---- 由跨端工具调用的播中操作 ----

    async def pull_pending_signals(self) -> int:
        """按游标从 MaiGO 增量拉取未送达的跨端实时信令（由 SSE 帧触发秒级拉取）。"""
        return await self._signals.pull_pending_signals()

    def session_receipts(self) -> List[str]:
        """返回本场通过 MaiGO 工具成功发群、更新便条或贴留言板的回执原文列表（只读副本）。"""
        return self._signals.session_receipts()

    async def update_live_signal(
        self,
        signal_id: int,
        *,
        status: str,
        result: str = "",
        photo_id: str = "",
    ) -> Dict[str, Any]:
        """由工具调用：更新某条跨端实时便条的办理进度或结单结果（可选附带游戏截图），并实时同步给副屏。"""
        return await self._signals.update_live_signal(signal_id, status=status, result=result, photo_id=photo_id)

    async def post_to_group(
        self,
        *,
        content: str,
        group_target: str = "",
        photo_id: str = "",
    ) -> Dict[str, Any]:
        """由工具调用：播中主动往副屏群聊发送一句动态或求助，可选附带近期干净游戏截图。

        ``group_target`` 是已解析好的群标识；留空表示发往副屏默认主互通群。
        """
        return await self._signals.post_to_group(content=content, group_target=group_target, photo_id=photo_id)

    async def post_board_message(
        self,
        *,
        content: str,
        targets: List[str],
        link_url: str = "",
        link_title: str = "",
        photo_id: str = "",
    ) -> Dict[str, Any]:
        """由工具调用：往 MaiGO 留言板贴一条留言并提及目标端，可选附链接或游戏截图。"""
        return await self._signals.post_board_message(
            content=content,
            targets=targets,
            link_url=link_url,
            link_title=link_title,
            photo_id=photo_id,
        )

    async def check_cross_branch_messages(self) -> Dict[str, Any]:
        """由工具调用：只读查看副屏近期动态与当前未结案的跨端便条清单。"""
        return await self._signals.check_cross_branch_messages()

    # ---- 播中心跳泵 ----

    def _start_heartbeat(self) -> None:
        if self._heartbeat_task is not None and not self._heartbeat_task.done():
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("当前无运行中事件循环，跳过启动 MaiGO 心跳任务")
            return
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(), name="maigo-sync-heartbeat")

    def _heartbeat_loop_alive(self) -> bool:
        return self._heartbeat_task is not None and not self._heartbeat_task.done()

    def _sse_loop_alive(self) -> bool:
        return self._signals._sse_task is not None and not self._signals._sse_task.done()

    async def _stop_heartbeat(self) -> None:
        task = self._heartbeat_task
        self._heartbeat_task = None
        if task is None or task.done():
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def _heartbeat_loop(self) -> None:
        while self._live.active_state() is not None:
            await asyncio.sleep(self._heartbeat_interval_ms / 1000)
            if self._live.active_state() is None:
                return
            await self.flush_heartbeat()

    async def _maybe_throttled_embodied_heartbeat(self, now_ts_ms: int) -> None:
        """在满足最小间隔时立即发一次心跳，让副屏及时感知说话态或双手忙碌态跳变。"""
        if self._live.active_state() is None:
            return
        if now_ts_ms - self._live.last_live_push_ms >= _MILESTONE_HEARTBEAT_MIN_GAP_MS:
            self._live.last_live_push_ms = now_ts_ms
            await self.flush_heartbeat()

    # ---- 留言板端名册 ----

    def board_roster(self) -> List[Tuple[str, str]]:
        """返回已缓存的留言板端名册（不含本端）；尚未拉到时为空列表。"""
        return list(self._board_roster)

    async def refresh_branch_roster(self) -> None:
        """从 MaiGO 拉取已知端名册并缓存（过滤本端）；失败只记 debug 日志、名册留空。"""
        try:
            raw = await self._client.list_branches()
        except Exception as exc:  # noqa: BLE001 - 名册拉取失败不影响直播，留言工具按无名册降级
            logger.debug(f"拉取留言板端名册失败（留言工具按无名册降级）: {_format_exc(exc)}")
            return
        known = raw.get("known_branches") if isinstance(raw, dict) else None
        roster: List[Tuple[str, str]] = []
        if isinstance(known, list):
            for item in known:
                if not isinstance(item, dict):
                    continue
                branch_id = str(item.get("branch_id") or "").strip().lower()
                if not branch_id or branch_id == self._branch_id:
                    continue
                label = str(item.get("label") or "").strip()
                roster.append((branch_id, label))
        self._board_roster = roster

    def _spawn_roster_refresh(self) -> None:
        """后台拉取一次留言板端名册（启动期调用，离线时不阻塞不报错刷屏）。"""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("当前无运行中事件循环，跳过留言板端名册拉取")
            return

        def _done(task: asyncio.Task[Any]) -> None:
            self._background_tasks.discard(task)
            if task.cancelled():
                return
            exc = task.exception()
            if exc is not None:
                logger.warning(f"MaiGO 后台任务 {task.get_name()} 异常退出: {_format_exc(exc)}", exc=exc)

        task = asyncio.create_task(self.refresh_branch_roster(), name="maigo-board-roster")
        self._background_tasks.add(task)
        task.add_done_callback(_done)
