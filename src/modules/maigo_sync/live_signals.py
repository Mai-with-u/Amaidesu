"""MaiGO 跨端同步的播中实时信令：SSE 订阅、信令投递与向副屏群聊发消息。"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, replace
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Set, Tuple
from uuid import uuid4

from src.modules.logging import get_logger
from src.modules.maigo_sync.board import BoardMessageEntry, parse_board_messages
from src.modules.maigo_sync.checkout import LiveRuntimeState
from src.modules.maigo_sync.client import MaiGOClient
from src.modules.maigo_sync.errors import ThrottledWarningLogger, format_exc as _format_exc
from src.modules.maigo_sync.photo_buffer import DEFAULT_TTL_MS, SharedPhotoBuffer
from src.modules.maigo_sync.sync_log import ReceivedItemLog

logger = get_logger("MaiGOBridge")

_MAX_LIVE_HIGHLIGHTS = 6
_MAX_LIVE_RECEIPTS = 64
_POST_COOLDOWN_MS = 60_000
_POST_DEDUP_WINDOW_MS = 300_000
_POST_PUNCT_RE = re.compile(r"[\s·•\-—_:：,，。！？!?()（）【】\[\]「」《》\"'、/]+")


def _normalize_post_text(text: str) -> str:
    return _POST_PUNCT_RE.sub("", text.strip().lower())


def _post_bigrams(text: str) -> Set[str]:
    if len(text) < 2:
        return {text} if text else set()
    return {text[i : i + 2] for i in range(len(text) - 1)}


def _is_similar_post(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    if len(shorter) >= 8 and shorter in longer:
        return True
    ba = _post_bigrams(a)
    bb = _post_bigrams(b)
    if not ba or not bb:
        return False
    return (2.0 * len(ba & bb)) / (len(ba) + len(bb)) >= 0.72


def board_targets_include_self(branch_id: str, data: Dict[str, Any]) -> bool:
    """判断 SSE ``board_message`` 帧的 ``targets`` 端标识列表是否含本端。"""
    raw_targets = data.get("targets")
    if not isinstance(raw_targets, list):
        return False
    targets = {str(item).strip().lower() for item in raw_targets}
    return (branch_id or "").strip().lower() in targets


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


class LiveSignalsCoordinator:
    """实时信令协作者；依赖经构造器显式注入，可独立实例化。"""

    def __init__(
        self,
        *,
        client: MaiGOClient,
        branch_id: str,
        live: LiveRuntimeState,
        clock_ms: Callable[[], int],
        photo_buffer: SharedPhotoBuffer,
        received_log: Optional[ReceivedItemLog],
        sse_enabled: bool,
        warn: ThrottledWarningLogger,
        post_cooldown_ms: int = _POST_COOLDOWN_MS,
        post_dedup_window_ms: int = _POST_DEDUP_WINDOW_MS,
    ) -> None:
        self._client = client
        self._branch_id = branch_id
        self._live = live
        self._clock_ms = clock_ms
        self._photo_buffer = photo_buffer
        self._received_log = received_log
        self._sse_enabled = bool(sse_enabled)
        self._warn = warn
        self._post_cooldown_ms = max(0, int(post_cooldown_ms))
        self._post_dedup_window_ms = max(0, int(post_dedup_window_ms))
        self._group_locks: Dict[str, asyncio.Lock] = {}
        self._recent_posts: List[Tuple[int, str, str]] = []
        self._signal_handler: Optional[Callable[[LiveSignalEntry], Awaitable[bool]]] = None
        self._board_handler: Optional[Callable[[List[BoardMessageEntry]], Awaitable[bool]]] = None
        self._sse_task: Optional[asyncio.Task[None]] = None

    def bind_signal_handler(
        self,
        handler: Optional[Callable[[LiveSignalEntry], Awaitable[bool]]],
    ) -> None:
        """绑定收到跨端实时事项时的投递回调（由 StreamerAgent 在启动期挂载，停止期解绑）。"""
        self._signal_handler = handler

    def bind_board_handler(
        self,
        handler: Optional[Callable[[List[BoardMessageEntry]], Awaitable[bool]]],
    ) -> None:
        """绑定收到留言板留言时的投递回调（由 StreamerAgent 在启动期挂载，停止期解绑）。"""
        self._board_handler = handler

    def open_live_signals(self) -> List[LiveSignalEntry]:
        """返回本场尚未结案的跨端实时事项列表（不含 ``kind="idea"`` 轻想法，避免把群友点子当成强制待办）。"""
        return [
            sig
            for sig in self._live.active_signals.values()
            if sig.kind != "idea" and sig.status in ("pending", "delivered", "accepted")
        ]

    def _log_board_messages(self, entries: Sequence[BoardMessageEntry], *, received_via: str) -> None:
        """把收到的留言板留言逐条写接收留档（响应即已读，留档是本地唯一回溯凭据）。"""
        if not entries or self._received_log is None or not self._received_log.enabled:
            return
        self._received_log.append_board_messages(
            live_session_id=int(self._live.active_session_id or 0),
            messages=[asdict(item) for item in entries],
            received_via=received_via,
            received_at_ms=int(self._clock_ms()),
        )

    async def pull_board_messages(self) -> List[BoardMessageEntry]:
        """拉取留言板上提及本端的未读留言（拉进响应即已读），非空时写接收留档。"""
        try:
            raw = await self._client.get_context(
                branch_id=self._branch_id,
                target_visibility="public",
                include_topics=False,
                timeout_ms=2_500,
            )
        except Exception as exc:  # noqa: BLE001 - 留言拉取失败静默跳过，下帧 SSE 或下次工具调用再试
            self._warn.log("拉取留言板留言失败", exc)
            return []
        if not isinstance(raw, dict):
            return []
        entries = parse_board_messages(raw.get("board_messages"))
        self._log_board_messages(entries, received_via="live")
        return entries

    async def pull_pending_signals(self) -> int:
        """按游标从 MaiGO 增量拉取未送达的跨端实时信令（由 SSE 帧触发秒级拉取）。"""
        state = self._live.active_state()
        if state is None:
            return 0
        try:
            raw = await self._client.list_signals(
                state.checkout_id,
                direction="to_live",
                after_id=self._live.last_signal_id,
                statuses="pending,delivered",
            )
        except Exception as exc:  # noqa: BLE001
            self._warn.log("拉取 MaiGO 实时跨端便条失败", exc)
            return 0
        signals = raw.get("signals") if isinstance(raw, dict) else None
        if isinstance(signals, list) and signals:
            return await self._ingest_incoming_signals(state.checkout_id, signals)
        return 0

    async def _ingest_incoming_signals(self, checkout_id: str, raw_signals: Sequence[Any]) -> int:
        """解析、去重并投递收到的 ``to_live`` 信令，受理成功后回写 ``delivered``。"""
        delivered_count = 0
        for item in raw_signals:
            if not isinstance(item, dict):
                continue
            sig_id = int(item.get("id") or 0)
            content = str(item.get("content") or "").strip()
            if sig_id <= 0 or not content:
                continue
            if sig_id > self._live.last_signal_id:
                self._live.last_signal_id = sig_id
            # 私聊内容不进入公开直播的提醒、待办、历史和原群回执。
            if str(item.get("visibility") or "").strip().lower() == "private":
                logger.warning(f"跳过私密便条 #{sig_id}，不投递至公开直播")
                continue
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
            receipt = self._live.signal_update_receipts.get(sig_id)
            if receipt is not None:
                # 本地已成功回写的状态（done/deferred/accepted）优先于迟到的服务端旧快照
                entry.status = str(receipt.get("status") or entry.status)
                if receipt.get("result"):
                    entry.reply_note = str(receipt.get("result") or "")
            # 群友轻想法（kind="idea"）不计入本场必须结案的待办事项池，仅做一次性低权投递与去重
            if entry.kind != "idea":
                existing = self._live.active_signals.get(sig_id)
                if existing is not None and (receipt is not None or existing.status in ("done", "deferred")):
                    # 本地已更新或已结单的便条不被服务端迟到的 pending/delivered 快照覆盖
                    entry = replace(existing)
                self._live.active_signals[sig_id] = entry
                scope = str(item.get("source_scope") or "").strip()
                if entry.reply_back and scope.startswith("group:") and item.get("visibility", "group") == "group":
                    self._live.reply_groups.setdefault(sig_id, scope[6:].strip())
            if receipt is not None or entry.status in ("done", "deferred"):
                # 本地已回写过的便条（done/deferred/accepted）迟到的服务端快照只保留本地状态，不再次投递也不改回 delivered
                self._live.delivered_signal_ids.add(sig_id)
                continue
            if sig_id in self._live.delivered_signal_ids:
                continue
            if self._received_log is not None and self._received_log.enabled:
                self._received_log.append_signal(
                    live_session_id=int(self._live.active_session_id or 0),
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
                self._live.delivered_signal_ids.add(sig_id)
                entry.status = "delivered"
                delivered_count += 1
                try:
                    await self._client.patch_signal(checkout_id, sig_id, {"status": "delivered"})
                except Exception as exc:  # noqa: BLE001 - 回写状态失败不阻断已送达的提醒
                    logger.debug(f"回写信令 #{sig_id} delivered 状态失败（忽略）: {_format_exc(exc)}")
        return delivered_count

    async def _upload_photo_for_signal(self, photo_id: str, *, note_id: int = 0) -> Tuple[Optional[str], Optional[str]]:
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
            return None, f"找不到编号为 {cleaned} 的截图（可能已超过 {DEFAULT_TTL_MS // 60_000} 分钟过期）；{hint}"
        if not note_id and stashed.note_id is None:
            return None, "照片用途待选。QQ 委托用 reply 回原便条，确认主动分享时填 share_photo=true。"
        if stashed.note_id == 0 and note_id:
            return None, "这张图已选主动分享，请核对委托照片。"
        if stashed.note_id:
            # 同群也可能同时委托两件事，不能拿另一份委托的图交差。
            if stashed.note_id != note_id or not self._live.reply_groups.get(note_id):
                return (
                    None,
                    f"这张照片关联便条 #{stashed.note_id}，请用 maigo_update_note 的 reply 回原群。",
                )
        if note_id and not self._photo_buffer.bind(cleaned, note_id):
            return None, "照片已失效或与委托不符。"
        try:
            uploaded = await self._client.upload_media(stashed.image_bytes)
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
        state = self._live.active_state()
        if state is None:
            return {"ok": False, "error": "当前未处于活跃直播签出状态，无法更新跨端便条"}
        sig_id = int(signal_id)
        lock = self._live.signal_update_locks.get(sig_id)
        if lock is None:
            lock = asyncio.Lock()
            self._live.signal_update_locks[sig_id] = lock
        async with lock:
            if self._live.active_state() is not state:
                return {"ok": False, "error": "直播场次已经切换"}
            if photo_id and status not in ("reply", "done", "accepted"):
                return {"ok": False, "business": True, "error": "交图请单独回复原便条，延期和更正不附图。"}
            if status == "reply" or photo_id:
                # 带图办理先独立投递，回执确认前不把上层待办改成已完成。
                return await self._reply_to_group(sig_id, result, photo_id)
            if status == "done" and (missing := self._live.unqueued_photos.get(sig_id)):
                return {
                    "ok": False,
                    "business": True,
                    "error": f"原群尚未收到这些照片的发送请求：{'、'.join(sorted(missing))}。用 reply 补发，交付要求改变时用 correct 更正。",
                }
            if status == "done" and any(p["note_id"] == sig_id for p in self._live.outgoing_posts.values()):
                await self._refresh_posts()
                if self._live.active_state() is not state or any(
                    p["note_id"] == sig_id and p["photo_id"] and p["status"] != "sent"
                    for p in self._live.outgoing_posts.values()
                ):
                    return {
                        "ok": False,
                        "error": "原群消息尚未确认发送，请用 maigo_check_messages 核对发送结果",
                        "business": True,
                    }
            return await self._update_live_signal_locked(
                sig_id,
                state.checkout_id,
                status=status,
                result=result,
                photo_id=photo_id,
            )

    async def _update_live_signal_locked(
        self,
        sig_id: int,
        checkout_id: str,
        *,
        status: str,
        result: str = "",
        photo_id: str = "",
    ) -> Dict[str, Any]:
        """持有该便条互斥锁后的更新主体：检查回执 → 上传 → PATCH → 写本地回执。"""
        status = str(status or "").strip().lower()
        clean_res = " ".join((result or "").split()).strip()[:500]
        clean_photo = (photo_id or "").strip()
        entry = self._live.active_signals.get(sig_id)
        receipt = self._live.signal_update_receipts.get(sig_id)
        # 只有显式更正才能重开误结的事项。沿用服务端办理中状态，旧图片不能再充当交付依据。
        correcting = status == "correct"
        if correcting:
            if entry is None or entry.status == "deferred":
                return {"ok": False, "error": "只能更正本场收到且未撤回的便条"}
            if not clean_res or clean_photo:
                return {"ok": False, "error": "更正时填写核实后的对象与剩余事项，不附交付截图"}
            if len((result or "").strip()) > 400:
                return {"ok": False, "error": "更正内容需在 400 字内写明剩余工作"}
            status = "accepted"
            clean_res = f"更正：{clean_res}"
        if not correcting and entry is not None and entry.status == "done":
            if status == "done":
                return self._idempotent_signal_response(sig_id, entry.status, entry.reply_note)
            return {
                "ok": False,
                "error": f"便条 #{sig_id} 已结单（done），不能改回 {status}",
            }
        if receipt is not None:
            if not correcting and receipt.get("status") == "done":
                if status == "done":
                    return self._idempotent_signal_response(sig_id, "done", str(receipt.get("result") or ""))
                return {
                    "ok": False,
                    "error": f"便条 #{sig_id} 已结单（done），不能改回 {status}",
                }
            if (
                (not correcting or receipt.get("corrected"))
                and receipt.get("status") == status
                and receipt.get("result") == clean_res
                and receipt.get("photo_id") == clean_photo
            ):
                return self._idempotent_signal_response(sig_id, status, clean_res)
        if (
            not correcting
            and entry is not None
            and entry.status == status
            and entry.reply_note == clean_res
            and not clean_photo
        ):
            return self._idempotent_signal_response(sig_id, status, clean_res)
        patch_body: Dict[str, Any] = {"status": status, "reply_note": clean_res}
        if correcting:
            patch_body["corrected_content"] = clean_res.removeprefix("更正：")
        if correcting:
            patch_body["media_id"] = ""
        try:
            updated = await self._client.patch_signal(
                checkout_id,
                sig_id,
                patch_body,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"回写便条 #{sig_id} 的 {status} 状态失败：{_format_exc(exc)}", exc=exc)
            return {"ok": False, "error": f"同步便条状态给 MaiGO 失败：{_format_exc(exc)}"}
        if correcting and (
            updated.get("status") != status
            or updated.get("id") != sig_id
            or updated.get("checkout_id") != checkout_id
            or not updated.get("content")
        ):
            logger.warning(f"便条 #{sig_id} 更正未获确认，服务端返回 {updated.get('status')}")
            return {"ok": False, "error": "服务端未确认更正，保留现有待办"}

        if entry is not None:
            if correcting:
                # 更正后的交付要重新核对，旧图的收件情况不替代本次结果。
                self._live.unqueued_photos.pop(sig_id, None)
                for key in tuple(self._live.pending_uploads):
                    if key[0] == sig_id:
                        self._live.pending_uploads.pop(key)
                for post in self._live.outgoing_posts.values():
                    if post["note_id"] == sig_id:
                        post["note_id"] = None
                # 历史原文已留在接收日志。继续汇报进度时，也不能把旧对象重新带回待办。
                if entry.status == "done":
                    previous = (entry.reply_note or f"已完成：{entry.content}")[:160]
                    if previous in self._live.recent_highlights:
                        self._live.recent_highlights.remove(previous)
                    for old in (entry.reply_note, str((receipt or {}).get("message") or "")):
                        if old and old in self._live.recent_receipts:
                            self._live.recent_receipts.remove(old)
                entry.content = str(updated["content"])
                clean_res = f"更正：{entry.content}"
            entry.status = status
            if clean_res:
                entry.reply_note = clean_res
        self._live.signal_update_receipts[sig_id] = {
            "corrected": correcting,
            "status": status,
            "result": clean_res,
            "photo_id": clean_photo,
        }
        if status == "done":
            summary_hl = clean_res or (f"已完成：{entry.content}" if entry is not None else f"已完成便条 #{sig_id}")
            self._record_live_highlight(summary_hl)
        notify = updated.get("reply_back", True) and updated.get("notified_at_ms") is None
        resp: Dict[str, Any] = {
            "ok": True,
            "signal_id": sig_id,
            "status": str(updated.get("status") or status),
            "result": clean_res,
            "message": (
                f"便条 #{sig_id} 已更新为 {status}"
                + ("，已安排回传原群。" if notify and status in ("done", "deferred") else "。")
            ),
        }
        # 登记本场结单/更新回执，供场内更正 tools 按 game_receipt 核对逐字片段。
        self._live.signal_update_receipts[sig_id]["message"] = resp["message"]
        self._record_live_receipt(resp["message"])
        if clean_res:
            self._record_live_receipt(clean_res)
        return resp

    def _idempotent_signal_response(self, signal_id: int, status: str, result: str) -> Dict[str, Any]:
        """重复提交同一便条状态/结果时按幂等成功返回，不再次上传图片或回写外部群。"""
        logger.info(f"跨端便条 #{signal_id} 重复提交 {status}，按幂等成功处理且未重复外发")
        return {
            "ok": True,
            "idempotent": True,
            "signal_id": int(signal_id),
            "status": status,
            "result": result,
            "message": f"便条 #{signal_id} 已经是 {status}，本次重复提交按幂等成功处理，没有重复回传。",
        }

    async def _reply_to_group(self, sig_id: int, content: str, photo_id: str) -> Dict[str, Any]:
        """便条的中途询问和多张截图分别回原群，保留原来的办理状态。"""
        target = self._live.reply_groups.get(sig_id)
        entry = self._live.active_signals.get(sig_id)
        if (
            not target
            or len(target) > 120
            or not entry
            or not entry.reply_back
            or entry.status not in ("pending", "delivered", "accepted")
        ):
            return {"ok": False, "business": True, "error": "找不到本场可回复的原群便条，请核对编号和办理状态"}
        result = await self.post_to_group(content=content, group_target=target, photo_id=photo_id, note_id=sig_id)
        if result.get("ok"):
            result.update(signal_id=sig_id, status=entry.status)
            result["message"] += " 便条仍在办理中。"
        return result

    async def _refresh_posts(self) -> None:
        """只在查收或结单时核对 QQ 宿主的回执。缺少记录时保留待确认状态。"""
        state = self._live.active_state()
        posts = self._live.outgoing_posts
        pending = [i for i, p in posts.items() if p["status"] == "pending"]
        if not state or not pending:
            return
        # 最早一条未确认时，后来的发送结果可能已落在下一页。只取终态，查到本次最新编号即止。
        cursor, last = min(pending) - 1, max(pending)
        while cursor < last:
            try:
                raw = await self._client.list_signals(
                    state.checkout_id, direction="from_live", after_id=cursor, statuses="done,expired"
                )
            except Exception as exc:
                self._warn.log("读取发群回执失败", exc)
                return
            if self._live.active_state() is not state:
                return
            rows = raw.get("signals", [])
            ids = [r["id"] for r in rows if isinstance(r, dict) and type(r.get("id")) is int and r["id"] > cursor]
            if not ids:
                return
            self._apply_post_receipts(state.checkout_id, rows)
            cursor = max(ids)
            # 跳过本地没有待确认消息的区间。
            remaining = [i for i in pending if i > cursor]
            if remaining:
                cursor = min(remaining) - 1

    def _apply_post_receipts(self, checkout_id: str, rows: Sequence[Any]) -> None:
        posts = self._live.outgoing_posts
        for row in rows:
            if (
                not isinstance(row, dict)
                or row.get("checkout_id") != checkout_id
                or row.get("direction") != "from_live"
            ):
                continue
            post = posts.get(row.get("id"))
            if not post or post["status"] != "pending" or not row.get("notified_at_ms"):
                continue
            if post["note_id"] and row.get("source_scope") != f"signal:{post['note_id']}":
                continue
            if row.get("target_scope") != post["target"] or (row.get("media_id") or "") != post["media_id"]:
                continue
            if row.get("status") == "expired":
                post["status"] = "failed"
            elif row.get("status") == "done":
                if not post["photo_id"]:
                    post["status"] = "accepted"
                elif row.get("reply_note") == "图片已发送":
                    post["status"] = "sent"

    async def post_to_group(
        self,
        *,
        content: str,
        group_target: str = "",
        photo_id: str = "",
        note_id: int = 0,
    ) -> Dict[str, Any]:
        """由工具调用：播中主动往副屏群聊发送一句动态或求助，可选附带近期干净游戏截图。

        ``group_target`` 由调用方从频道名录解析好后传入；留空交给副屏默认主互通群。
        """
        state = self._live.active_state()
        if state is None:
            return {"ok": False, "error": "当前未处于活跃直播签出状态，暂不可向副屏群聊发消息"}
        target = (group_target or "").strip()
        if len(target) > 120:
            return {"ok": False, "business": True, "error": "目标群标识过长，请核对频道配置"}
        # 两个决策者可能同时分享同一张图。只串行同一目标的提交，不等待 QQ 回执。
        async with self._group_locks.setdefault(target, asyncio.Lock()):
            if self._live.active_state() is not state:
                return {"ok": False, "error": "场次已切换，未发群"}
            return await self._post_locked(content, target, photo_id, note_id)

    async def _post_locked(self, content: str, target: str, photo_id: str, note_id: int) -> Dict[str, Any]:
        state = self._live.active_state()
        if state is None:
            return {"ok": False, "error": "场次已结束"}
        clean_text = " ".join((content or "").split()).strip()[:600]
        if not clean_text:
            return {"ok": False, "error": "发送内容不能为空", "business": True}
        posts = self._live.outgoing_posts
        # 同一张图在同一份委托中改配文重试，复用原发送记录。明确失败后允许重发。
        retry_id = None
        photo_id = photo_id.strip()
        photo = self._photo_buffer.get(photo_id) if photo_id else None
        if photo is not None:
            # 只跟踪真正尝试发出的图。拍摄、选片和放弃构图都不产生交付义务。
            origin = photo.note_id if photo.note_id is not None else note_id
            if origin and origin not in self._live.reply_groups:
                return {"ok": False, "business": True, "error": f"请核实原便条 #{origin} 的来源和状态。"}
            if note_id and photo.note_id is None:
                # 选择原单后即保存用途，短期限频不应让下一次重试换单。
                self._photo_buffer.bind(photo_id, note_id)
            if origin and not any(p["note_id"] == origin and p["photo_id"] == photo_id for p in posts.values()):
                self._live.unqueued_photos.setdefault(origin, set()).add(photo_id)
            for i, post in posts.items():
                if post["target"] == target and post["photo_id"] == photo_id and post["note_id"] == note_id:
                    if post["status"] != "failed":
                        return {
                            "ok": True,
                            "post_id": i,
                            "delivery": post["status"],
                            "message": "已提交同一张图，未重复发送。用 maigo_check_messages 查收。",
                        }
                    retry_id = i
        now = int(self._clock_ms())
        norm_text = _normalize_post_text(clean_text)
        # 不同构图可以有相同的配文。只对相同文字消息去重，图片由照片编号去重。
        if photo_id:
            norm_text = ""
        # 清理超出窗口的发群记录，再按目标群分别校验短期冷却与近义重复，避免播中连续刷屏或复读雷同进度
        keep_window = max(self._post_cooldown_ms, self._post_dedup_window_ms)
        self._recent_posts = [(ts, t, txt) for ts, t, txt in self._recent_posts if now - ts <= keep_window]
        for prev_ts, prev_target, prev_text in reversed(self._recent_posts):
            if prev_target != target:
                continue
            elapsed = now - prev_ts
            if (
                norm_text
                and self._post_dedup_window_ms > 0
                and elapsed < self._post_dedup_window_ms
                and _is_similar_post(norm_text, prev_text)
            ):
                return {
                    "ok": False,
                    "business": True,
                    "error": "刚才几分钟内已经向这个群发过几乎相同的内容，不必重复刷群",
                }
            if self._post_cooldown_ms > 0 and elapsed < self._post_cooldown_ms:
                wait_s = max(1, (self._post_cooldown_ms - elapsed + 999) // 1000)
                return {
                    "ok": False,
                    "business": True,
                    "error": f"这个群刚刚才发过消息，请等约 {wait_s} 秒后再发，避免连续刷屏",
                }
            break
        # 上传和消息入队分两次请求。入队响应丢失时复用同一媒体和幂等键。
        attempt = (note_id, target, photo_id)
        media_id = self._live.pending_uploads.get(attempt) if photo else None
        if not media_id:
            media_id, upload_err = await self._upload_photo_for_signal(photo_id, note_id=note_id)
            if upload_err is not None:
                return {"ok": False, "error": upload_err, "business": True}
            if self._live.active_state() is not state:
                return {"ok": False, "error": "直播场次已切换，未提交群消息"}
            if media_id:
                self._live.pending_uploads[attempt] = media_id
        payload: Dict[str, Any] = {
            "direction": "from_live",
            "kind": "post",
            "source_branch": self._branch_id,
            "target_branch": "maibot",
            "target_scope": target,
            "visibility": "group",
            "content": clean_text,
            "reply_back": False,
        }
        if note_id:
            payload["reply_to_signal_id"] = note_id
        if media_id:
            payload["media_id"] = media_id
            payload["idempotency_key"] = f"photo:{media_id}"
        try:
            res = await self._client.post_signal(state.checkout_id, payload)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"发送群消息给 MaiGO 失败：{_format_exc(exc)}"}
        sig = res.get("signal") if isinstance(res, dict) else None
        if isinstance(res, dict) and res.get("ok") is False:
            return {"ok": False, "business": True, "error": str(res.get("message") or "MaiGO 拒绝此次群消息")}
        if not isinstance(sig, dict) or res.get("ok") is not True or not res.get("queued") or not sig.get("id"):
            return {"ok": False, "error": "MaiGO 未确认消息入队，发送结果未知"}
        if self._live.active_state() is not state:
            return {"ok": False, "error": "直播场次已切换，原场次发送结果尚未确认"}
        self._live.pending_uploads.pop(attempt, None)
        self._recent_posts.append((now, target, norm_text))
        post_id = int(sig["id"])
        if retry_id is not None:
            posts.pop(retry_id, None)
        if photo is not None:
            for linked in (note_id, photo.note_id):
                if linked in self._live.unqueued_photos:
                    self._live.unqueued_photos[linked].discard(photo_id)
        posts[post_id] = {
            "note_id": note_id,
            "target": target,
            "photo_id": photo_id,
            "media_id": media_id or "",
            "status": "pending",
        }
        destination = f"便条 #{note_id} 原群" if note_id else "所选频道"
        message = f"已提交至{destination}，QQ 发送待确认。用 maigo_check_messages 核对。"

        out: Dict[str, Any] = {
            "ok": True,
            "signal_id": sig.get("id"),
            "post_id": post_id,
            "delivery": "pending",
            "message": message,
        }
        if media_id:
            out["media_id"] = media_id
        # 保留含完整正文的发群回执，避免超 80 字的内容在逐字引文校验时被截断误拒。
        self._record_live_receipt(f"{message} {clean_text}")
        return out

    async def post_board_message(
        self,
        *,
        content: str,
        targets: List[str],
        link_url: str = "",
        link_title: str = "",
        photo_id: str = "",
    ) -> Dict[str, Any]:
        """由工具调用：往 MaiGO 留言板贴一条留言并提及目标端，可选附链接或游戏截图。

        ``targets`` 由上游按端名册校验后传入，这里再做一层兜底过滤（去自己、去空、去重）。
        """
        state = self._live.active_state()
        if state is None:
            return {"ok": False, "error": "当前未处于活跃直播签出状态，暂不可贴留言板留言"}
        clean_text = " ".join((content or "").split()).strip()[:600]
        if not clean_text:
            return {"ok": False, "error": "留言内容不能为空", "business": True}
        own = self._branch_id.strip().lower()
        cleaned_targets: List[str] = []
        for item in targets or ():
            cleaned = str(item).strip().lower()
            if not cleaned or cleaned == own or cleaned in cleaned_targets:
                continue
            cleaned_targets.append(cleaned)
        if not cleaned_targets:
            return {"ok": False, "error": "没有有效的提及目标（不能提及自己，也不能留空）"}

        materials: List[Dict[str, Any]] = []
        clean_link_url = (link_url or "").strip()
        if clean_link_url:
            materials.append({"kind": "link", "url": clean_link_url, "title": (link_title or "").strip()})
        media_id, upload_err = await self._upload_photo_for_signal(photo_id)
        if upload_err is not None:
            return {"ok": False, "error": upload_err}
        if media_id:
            materials.append({"kind": "image", "url": "", "title": "", "material_id": media_id, "mime_type": ""})

        payload: Dict[str, Any] = {
            "idempotency_key": uuid4().hex,
            "branch_id": self._branch_id,
            "occurred_at_ms": int(self._clock_ms()),
            "kind": "speech",
            "actor_role": "self",
            "visibility": "public",
            "summary": clean_text,
            "to": cleaned_targets,
        }
        if materials:
            payload["materials"] = materials
        try:
            res = await self._client.post_board_message(payload)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"贴留言板留言给 MaiGO 失败：{_format_exc(exc)}"}
        if not isinstance(res, dict) or not res.get("ok"):
            return {"ok": False, "error": f"MaiGO 未确认留言写入：{res}"}
        self._record_live_receipt(f"已贴到留言板并提及 {'、'.join(cleaned_targets)}：{clean_text}")
        return {
            "ok": True,
            "message_id": res.get("message_id"),
            "deduplicated": bool(res.get("deduplicated")),
            "message": f"已贴到留言板并提及 {'、'.join(cleaned_targets)}：{clean_text[:80]}",
        }

    async def check_cross_branch_messages(self) -> Dict[str, Any]:
        """由工具调用：只读查看副屏近期动态与当前未结案的跨端便条清单。"""
        await self._refresh_posts()
        open_notes = [
            {
                "signal_id": s.id,
                "status": s.status,
                "requester": s.requester,
                "content": s.content,
                "unqueued_photos": sorted(self._live.unqueued_photos.get(s.id, ())),
            }
            for s in self.open_live_signals()
        ]
        live_context = ""
        board_entries: List[BoardMessageEntry] = []
        try:
            raw = await self._client.get_context(
                branch_id=self._branch_id,
                target_visibility="public",
                include_topics=False,
                timeout_ms=2_500,
            )
            if isinstance(raw, dict):
                live_context = str(raw.get("live_context") or "").strip()
                board_entries = parse_board_messages(raw.get("board_messages"))
        except Exception as exc:  # noqa: BLE001
            self._warn.log("查看副屏动态失败", exc)
        # 这次 get_context 已经把提及本端的留言标为已读，必须随回执交给模型，否则内容就丢了
        self._log_board_messages(board_entries, received_via="check_tool")
        return {
            "ok": True,
            "open_notes": open_notes,
            "photos": [
                {"photo_id": photo["photo_id"], "photo_for": photo["note_id"]}
                for photo in self._photo_buffer.list_recent()
            ],
            "deliveries": [
                {"post_id": i, "note_id": p["note_id"], "photo_id": p["photo_id"], "status": p["status"]}
                for i, p in list(self._live.outgoing_posts.items())[-16:]
            ],
            "recent_cross_branch": live_context or "最近半小时副屏没有新的重要动态。",
            "board_messages": [asdict(item) for item in board_entries],
        }

    def session_receipts(self) -> List[str]:
        """返回本场已成功发群、更新便条或贴留言板的回执原文列表（只读副本）。"""
        return list(self._live.recent_receipts)

    def _record_live_receipt(self, text: str) -> None:
        clean = " ".join((text or "").split()).strip()[:600]
        if not clean:
            return
        if clean not in self._live.recent_receipts:
            self._live.recent_receipts.append(clean)
            del self._live.recent_receipts[:-_MAX_LIVE_RECEIPTS]

    def _record_live_highlight(self, text: str, *, game: str = "", as_current: bool = False) -> None:
        clean = " ".join((text or "").split()).strip()[:160]
        if not clean:
            return
        if game:
            self._live.current_game = game.strip()[:64]
        if as_current:
            self._live.current_activity = clean
        if clean not in self._live.recent_highlights:
            self._live.recent_highlights.append(clean)
            del self._live.recent_highlights[:-_MAX_LIVE_HIGHLIGHTS]

    def _start_sse(self) -> None:
        if not self._sse_enabled:
            return
        if self._sse_task is not None and not self._sse_task.done():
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

    async def _on_board_notification(self) -> None:
        """收到留言板 SSE 通知：拉取未读留言并投递给已绑定的回调（异常不中断 SSE 循环）。"""
        try:
            entries = await self.pull_board_messages()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"拉取留言板留言异常（跳过本轮投递）: {_format_exc(exc)}", exc=exc)
            return
        if not entries or self._board_handler is None:
            return
        try:
            await self._board_handler(entries)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"投递留言板留言异常（共 {len(entries)} 条，忽略）: {_format_exc(exc)}", exc=exc)

    async def _sse_loop(self) -> None:
        """开播期间订阅 MaiGO SSE 通知流，收到新 ``to_live`` 信令立即增量拉取投递。"""
        backoff_s = 2.0
        while self._live.active_state() is not None:
            try:
                async for event_name, data in self._client.stream_notifications():
                    backoff_s = 2.0
                    state = self._live.active_state()
                    if state is None:
                        return
                    if event_name == "session_signal":
                        if str(data.get("direction") or "") == "to_live" and (
                            not data.get("checkout_id") or str(data.get("checkout_id")) == state.checkout_id
                        ):
                            await self.pull_pending_signals()
                    elif event_name == "board_message":
                        if board_targets_include_self(self._branch_id, data):
                            await self._on_board_notification()
            except asyncio.CancelledError:
                return
            except Exception as exc:  # noqa: BLE001 - SSE 断连静默退避重连，期间由心跳兜底不丢单
                self._warn.log("MaiGO SSE 实时订阅断开（心跳兜底中）", exc)
                if self._live.active_state() is None:
                    return
                await asyncio.sleep(backoff_s)
                backoff_s = min(30.0, backoff_s * 2.0)
            else:
                # 服务端正常关流：退避后重连，避免 while 循环空转刷爆 CPU
                if self._live.active_state() is None:
                    return
                await asyncio.sleep(backoff_s)
                backoff_s = min(30.0, backoff_s * 2.0)
