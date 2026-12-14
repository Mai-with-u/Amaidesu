"""线索推送的发言人解析：本批发言人按外部 ID 解析成观众，管遗忘名单、熟悉度与来访统计缓存。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from src.modules.logging import get_logger

from .cue_types import MIN_SESSIONS_FOR_PRESENCE, _Sender, _forgetting

if TYPE_CHECKING:
    from src.modules.storage.privacy import PrivacyService
    from src.modules.storage.repos import ChatRepo, ViewerRepo

logger = get_logger("MemoryCueProvider")


class CueSenders:
    """本批发言人 → 观众信息的解析器：只读解析不建观众行；遗忘请求立即作废本场统计缓存。"""

    def __init__(
        self,
        *,
        viewer_repo: Optional["ViewerRepo"],
        privacy_service: Optional["PrivacyService"],
        chat_repo: "ChatRepo",
        note_name: Callable[[str], None],
    ) -> None:
        self._viewers = viewer_repo
        self._privacy = privacy_service
        self._chat = chat_repo
        self._note_name = note_name
        # 本场观众来访统计轻缓存：观众主键 → (行关键快照元组, ViewerPresenceStats)，遗忘或换场立即作废
        self._presence_stats_cache: Dict[int, Tuple[Tuple[Any, ...], Any]] = {}

    def reset(self) -> None:
        self._presence_stats_cache.clear()

    async def _resolve_senders(
        self, batch: Sequence[Any], *, current_session_id: Optional[int] = None
    ) -> List[_Sender]:
        """本批发言人解析成观众：模拟消息不解析，同一观众合并同批消息编号，遗忘请求立即作废缓存。"""
        forget_ext_keys: Set[Tuple[str, str]] = set()
        if self._privacy is not None:
            for message in batch:
                if bool(getattr(message, "simulated", False)):
                    continue
                if str(getattr(message, "message_type", "") or "") != "danmaku":
                    continue
                user = getattr(message, "user", None)
                ext_id = str(getattr(user, "id", "") or "").strip()
                content = str(getattr(message, "content", "") or "")
                if ext_id and content and self._privacy.is_forget_command(content):
                    forget_ext_keys.add((str(getattr(message, "platform", "") or ""), ext_id))

        senders: List[_Sender] = []
        by_ext: Dict[Tuple[str, str], _Sender] = {}
        by_viewer: Dict[int, _Sender] = {}
        for message in batch:
            if bool(getattr(message, "simulated", False)):
                continue
            user = getattr(message, "user", None)
            external_id = str(getattr(user, "id", "") or "").strip()
            if user is None or not external_id:
                continue
            platform = str(getattr(message, "platform", "") or "")
            message_id = str(getattr(message, "message_id", "") or "")
            content = str(getattr(message, "content", "") or "")
            message_type = str(getattr(message, "message_type", "") or "")
            ext_key = (platform, external_id)
            is_forget_cmd = ext_key in forget_ext_keys or (
                self._privacy is not None and message_type == "danmaku" and self._privacy.is_forget_command(content)
            )

            existing = by_ext.get(ext_key)
            if existing is not None:
                if is_forget_cmd:
                    self._evict_sender_cache(existing)
                elif message_id and not _forgetting(existing) and message_id not in existing.message_ids:
                    existing.message_ids.append(message_id)
                continue

            sender = _Sender(
                external_id=external_id,
                id_kind=str(getattr(user, "id_kind", "") or "account"),
                user_name=str(getattr(user, "name", "") or ""),
                content=content,
                message_id=message_id,
                message_type=message_type,
                platform=platform,
            )
            self._note_name(sender.user_name)
            if self._viewers is not None:
                await self._fill_viewer(
                    sender,
                    platform=platform,
                    current_session_id=current_session_id,
                )
            sender.forget_listed = is_forget_cmd or await self._on_forget_list(sender)
            if _forgetting(sender):
                self._evict_sender_cache(sender)
            elif message_id:
                sender.message_ids.append(message_id)

            by_ext[ext_key] = sender
            if sender.viewer_id is not None:
                dedup_ids = sender.cluster_viewer_ids or (sender.viewer_id,)
                matched_existing = next((by_viewer[vid] for vid in dedup_ids if vid in by_viewer), None)
                if matched_existing is not None:
                    by_ext[ext_key] = matched_existing
                    if _forgetting(sender):
                        self._evict_sender_cache(matched_existing)
                    elif (
                        message_id
                        and not _forgetting(matched_existing)
                        and message_id not in matched_existing.message_ids
                    ):
                        matched_existing.message_ids.append(message_id)
                    continue
                for vid in dedup_ids:
                    by_viewer[vid] = sender
            senders.append(sender)
        return senders

    def _evict_sender_cache(self, sender: _Sender) -> None:
        """收到遗忘请求或命中不记录名单时，立即清除该观众的本场统计缓存与熟悉度映射。"""
        sender.forget_listed = True
        sender.familiarity_tier = "none"
        sender.message_ids.clear()
        for vid in sender.cluster_viewer_ids or ((sender.viewer_id,) if sender.viewer_id is not None else ()):
            self._presence_stats_cache.pop(int(vid), None)

    @staticmethod
    def _build_familiarity_map(senders: Sequence[_Sender]) -> Dict[str, str]:
        """提取本批非遗忘老观众弹幕的 message_id → 熟悉度档位（仅 close 与 regular 入表）。"""
        mapping: Dict[str, str] = {}
        for sender in senders:
            if _forgetting(sender) or sender.familiarity_tier not in ("close", "regular"):
                continue
            for mid in sender.message_ids:
                if mid:
                    mapping[mid] = sender.familiarity_tier
        return mapping

    async def _fill_viewer(
        self,
        sender: _Sender,
        *,
        platform: str,
        current_session_id: Optional[int] = None,
    ) -> None:
        """按外部 ID 只读解析观众（合并待确认关联簇场次数与熟悉度，不建观众行）；解析失败按陌生人处理。"""
        assert self._viewers is not None  # noqa: S101 调用方已判空
        try:
            viewer_id = await self._viewers.find_viewer_id(platform=platform, external_id=sender.external_id)
        except Exception as exc:  # noqa: BLE001 - 解析失败按陌生人处理，不挡决策
            logger.warning(f"线索推送解析观众失败（按陌生人处理）: {exc}", exc=exc)
            return
        if viewer_id is None:
            return
        try:
            row = await self._viewers.get_viewer(viewer_id=int(viewer_id))
        except Exception as exc:  # noqa: BLE001 - 取不到详情就当不认识，不挡决策
            logger.warning(f"线索推送读观众 {viewer_id} 失败（按陌生人处理）: {exc}", exc=exc)
            return
        if row is None:
            return
        vid = int(viewer_id)
        sender.viewer_id = vid
        sender.primary_viewer_id = vid
        sender.cluster_viewer_ids = (vid,)
        sender.user_name = row.user_name or sender.user_name
        sender.forget_requested_at_ms = row.forget_requested_at_ms
        sender.sessions_count = int(row.sessions_count)
        sender.last_session_id = int(row.last_session_id) if row.last_session_id is not None else None
        sender.prev_seen_ms = row.prev_seen_ms
        if row.forget_requested_at_ms is not None:
            self._presence_stats_cache.pop(vid, None)
            return
        resolver = getattr(self._viewers, "resolve_presence_stats", None)
        if callable(resolver):
            row_sig = (
                current_session_id,
                int(row.sessions_count),
                int(getattr(row, "replied_count", 0) or 0),
                int(getattr(row, "paid_count", 0) or 0),
                str(row.user_name or ""),
                row.prev_seen_ms,
                row.forget_requested_at_ms,
            )
            cached = self._presence_stats_cache.get(vid)
            merged = cached[1] if cached is not None and cached[0] == row_sig else None
            if merged is None:
                try:
                    merged = await resolver(
                        viewer_id=vid,
                        current_session_id=current_session_id,
                    )
                    if merged is not None and merged.forget_requested_at_ms is None:
                        self._presence_stats_cache[vid] = (row_sig, merged)
                except Exception as exc:  # noqa: BLE001 - 合并查询失败退回单行计数
                    logger.debug(f"合并待确认观众场次数失败（退回单行计数）: {exc}", exc=exc)
            if merged is not None:
                sender.primary_viewer_id = int(merged.primary_viewer_id)
                sender.cluster_viewer_ids = merged.cluster_viewer_ids
                sender.earlier_sessions = merged.earlier_sessions
                sender.prev_seen_ms = merged.prev_seen_ms
                sender.familiarity_tier = str(getattr(merged, "familiarity_tier", "none") or "none")
                sender.former_names = tuple(getattr(merged, "former_names", ()) or ())
                if merged.forget_requested_at_ms is not None:
                    sender.forget_requested_at_ms = merged.forget_requested_at_ms
                    sender.familiarity_tier = "none"
                    self._presence_stats_cache.pop(vid, None)
                return
        # 假对象未实现 resolve_presence_stats 时，按单行场次数退回基础熟悉度判定
        fallback_earlier = sender.sessions_count
        if current_session_id is not None and sender.last_session_id == current_session_id:
            fallback_earlier = max(0, fallback_earlier - 1)
        if fallback_earlier >= MIN_SESSIONS_FOR_PRESENCE:
            sender.familiarity_tier = "regular"

    async def _on_forget_list(self, sender: _Sender) -> bool:
        """这位发言人的外部 ID 在不记录名单里就返回 True；没有隐私服务时只能靠观众行上的标记。

        查不了名单时按在名单里处理：宁可这条弹幕不拿来想起旧事，也不把可能要求过遗忘的人的话
        发给嵌入服务。
        """
        if self._privacy is None or not sender.external_id:
            return False
        try:
            return bool(
                await self._privacy.is_external_id_forgotten(id_kind=sender.id_kind, external_id=sender.external_id)
            )
        except Exception as exc:  # noqa: BLE001 - 查不了名单就当在名单里，这条弹幕不进查询
            logger.warning(f"线索推送查不记录名单失败（这条弹幕不拿来想起旧事）: {exc}", exc=exc)
            return True

    async def _replied_viewer_ids(self, session_id: int) -> Set[int]:
        """本场她回应过的观众。

        每批查一次、不整场缓存：缓存会让"这一批刚回应过 ta"晚一批才生效，
        老观众一行会在她已经回应之后又多冒一批；一次轻查询换时序正确。
        """
        try:
            ids = await self._chat.list_session_replied_viewer_ids(live_session_id=session_id)
        except Exception as exc:  # noqa: BLE001 - 查不到按都没回应过，最多多出一行提示
            logger.warning(f"读本场已回应的观众失败（本批不做回应过滤）: {exc}", exc=exc)
            return set()
        return {int(item) for item in ids}
