"""MaiGO 跨端同步的只读观测：签出快照、待补推队列与远端分支在线态查询。"""

from __future__ import annotations

import asyncio
import copy
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.modules.logging import get_logger
from src.modules.maigo_sync.backfill import StartupHistoryBackfiller
from src.modules.maigo_sync.checkout import LiveRuntimeState
from src.modules.maigo_sync.client import MaiGOClient
from src.modules.maigo_sync.errors import ThrottledWarningLogger, format_exc as _format_exc
from src.modules.maigo_sync.pending_log import PendingCheckinLog

logger = get_logger("MaiGOBridge")


class ObservabilityCoordinator:
    """只读观测协作者；依赖经构造器显式注入，可独立实例化，不做网络 I/O（远端查询除外）。"""

    def __init__(
        self,
        *,
        client: MaiGOClient,
        branch_id: str,
        live: LiveRuntimeState,
        heartbeat_interval_ms: int,
        pending_log: PendingCheckinLog,
        file_lock: asyncio.Lock,
        backfiller: Optional[StartupHistoryBackfiller],
        warn: ThrottledWarningLogger,
        heartbeat_loop_alive: Callable[[], bool],
        sse_loop_alive: Callable[[], bool],
        open_live_signals: Callable[[], List[Dict[str, Any]]],
    ) -> None:
        self._client = client
        self._branch_id = branch_id
        self._live = live
        self._heartbeat_interval_ms = heartbeat_interval_ms
        self._pending_log = pending_log
        self._file_lock = file_lock
        self._backfiller = backfiller
        self._warn = warn
        self._heartbeat_loop_alive = heartbeat_loop_alive
        self._sse_loop_alive = sse_loop_alive
        self._open_live_signals = open_live_signals
        # 待补推摘要的派生缓存：与 PendingCheckinLog.stamp() 同键（文件 mtime_ns+size），
        # 文件未变时不再重复派生摘要；条目小，整体深拷贝返回防调用方污染
        self._pending_cache_key: Optional[Tuple[int, int]] = None
        self._pending_cache: List[Dict[str, Any]] = []

    def snapshot(self) -> Dict[str, Any]:
        """只读快照：本场签出状态、心跳健康、话头与便条计数（观测页轮询读，不做网络 I/O）。"""
        state = self._live.active_state()
        used_cards = sum(1 for card in (state.topic_cards if state else ()) if card.consumed)
        return {
            "branch_id": self._branch_id,
            "base_url": str(self._client.base_url or ""),
            "live": state is not None,
            "live_session_id": state.live_session_id if state else None,
            "session_title": state.title if state else "",
            "segment_title": state.segment_title if state else "",
            "started_at_ms": state.started_at_ms if state else None,
            "save_id": state.save_id if state else None,
            "checkout_id": state.checkout_id if state else "",
            "brief_etag": state.brief_etag if state else "",
            "checkout_failed_sessions": sorted(self._live.failed_checkout_sessions),
            "topic_cards": {
                "total": len(state.topic_cards) if state else 0,
                "used": used_cards,
            },
            "consumed_seed_count": len(self._live.all_consumed_seed_ids),
            "pending_seed_count": len(self._live.pending_consumed_seed_ids),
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
                for sig in self._open_live_signals()
            ],
            "heartbeat_interval_ms": self._heartbeat_interval_ms,
            "heartbeat_loop_alive": self._heartbeat_loop_alive(),
            "sse_loop_alive": self._sse_loop_alive(),
            "last_heartbeat_ok_ms": self._live.last_heartbeat_ok_ms,
            "last_error": self._warn.last_error_text,
            "sessions_pending_checkin": [
                {
                    "live_session_id": item.live_session_id,
                    "title": item.title,
                    "started_at_ms": item.started_at_ms,
                    "ended_at_ms": item.ended_at_ms,
                    "discarded": item.discarded,
                }
                for item in self._live.sessions.values()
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
        """读取待补推队列（签入重试用尽后落盘的待补推条目），返回带失败上下文的摘要行。"""
        if not self._pending_log.enabled:
            return []
        async with self._file_lock:
            stamp = await asyncio.to_thread(self._pending_log.stamp)
            if stamp is not None and stamp == self._pending_cache_key:
                return copy.deepcopy(self._pending_cache)
            records = await asyncio.to_thread(self._pending_log.read_all)
            items = self._pending_summaries(records)
            if stamp is not None:
                self._pending_cache_key = stamp
                self._pending_cache = items
        return copy.deepcopy(items)

    @staticmethod
    def _pending_summaries(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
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
        try:
            raw = await self._client.list_branches()
        except AttributeError:
            # 客户端缺协议声明的方法属装配缺陷，不当网络故障静默降级
            raise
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
