"""maigo_sync 域共用假对象：MaiGOClient 协议的内存替身。"""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

__all__ = ["StubMaiGOClient"]


class StubMaiGOClient:
    """实现 MaiGOClient 协议的内存替身，支持预设响应与故障注入。"""

    def __init__(self, checkout_response: Optional[Dict[str, Any]] = None) -> None:
        self.checkout_response = checkout_response or {
            "checkout_id": "chk-101",
            "brief_etag": "etag-v1",
            "stable_brief": "# 麦麦的今日生活（截至目前）\n- 下午：在B站刷到用粘土捏鱼的视频并留言夸手艺逼真。",
            "live_context": "",
            "open_promises": [
                {
                    "id": 9,
                    "anchor_type": "promise",
                    "content": "今晚直播在 MC 里建一座新灯塔",
                    "status": "open",
                    "source_branch": "maibot",
                    "save_id": "save-ocean-1",
                }
            ],
            "topic_cards": [
                {
                    "id": 21,
                    "title": "粘土手工甲鱼视频",
                    "summary": "下午刷到粘土手工视频并留过评",
                    "reaction": "想顺便聊聊自己以前手工翻车",
                    "source_branch": "bilibili_ops",
                    "consumed_branches": ["maibot"],
                    "transition_hint": "（群里提过一嘴）",
                }
            ],
            "person_directory": [
                {
                    "person_id": 7,
                    "platform": "bilibili",
                    "external_id": "20002",
                    "display_name": "老熟人甲",
                    "prompt_hint": "老熟人甲：在群里聊过下午的手工视频，刚在游戏里见过。",
                },
                {
                    "person_id": 7,
                    "platform": "minecraft",
                    "external_id": "00000000-0000-0000-0000-000000000001",
                    "display_name": "老熟人甲",
                    "prompt_hint": "老熟人甲：在群里聊过下午的手工视频，也是B站同一位好友。",
                },
            ],
            "save_brief": "save-ocean-1：今天群里聊过沿海建灯塔计划。",
        }
        self.checkouts: List[Dict[str, Any]] = []
        self.heartbeats: List[Tuple[str, Dict[str, Any]]] = []
        self.checkins: List[Tuple[str, Dict[str, Any]]] = []
        self.posted_batches: List[List[Dict[str, Any]]] = []
        self.archive_batches: List[Dict[str, Any]] = []
        self.knowledge_batches: List[Dict[str, Any]] = []
        self.recall_calls: List[Dict[str, Any]] = []
        self.recall_response: Dict[str, Any] = {"ok": True, "text": "", "strong_hit": False, "hits": []}
        self.pending_signals: List[Dict[str, Any]] = []
        self.outbound_signals: List[Dict[str, Any]] = []
        self.fresh_topics: List[Dict[str, Any]] = []
        self.signal_patches: List[Tuple[str, int, Dict[str, Any]]] = []
        self.lose_next_post_response = False
        self.posted_signals: List[Tuple[str, Dict[str, Any]]] = []
        self.uploaded_media: List[bytes] = []
        self.notification_frames: List[Tuple[str, Dict[str, Any]]] = []
        self.resolved_promises: List[Tuple[int, Dict[str, Any]]] = []
        self.context_response: Dict[str, Any] = {"live_context": "群里刚聊了新建筑计划"}
        self.context_requests: List[Dict[str, Any]] = []
        self.fail_checkout: Optional[Exception] = None
        self.fail_heartbeat: Optional[Exception] = None
        self.fail_signal_patch: Optional[Exception] = None
        self.fail_checkin_times: int = 0
        self.fail_resolve_error: Optional[Exception] = None
        self.fail_post_after: Optional[int] = None
        self.fail_post_error: Optional[Exception] = None
        self.fail_archive_error: Optional[Exception] = None
        self.fail_world_archive_after: Optional[int] = None
        self.fail_world_archive_error: Optional[Exception] = None
        self.fail_knowledge_after: Optional[int] = None
        self.fail_knowledge_error: Optional[Exception] = None
        self._world_archive_count: int = 0
        self.checkin_error: Exception = RuntimeError("MaiGO 离线")
        self.base_url: str = ""
        self.branches_response: Dict[str, Any] = {"branches": [], "recent_sessions": []}
        self.posted_board_messages: List[Dict[str, Any]] = []
        self.board_response: Dict[str, Any] = {
            "ok": True,
            "message_id": 12,
            "event_id": 40,
            "deduplicated": False,
        }
        self.fail_board_error: Optional[Exception] = None
        self.fail_list_branches_error: Optional[Exception] = None
        self.closed = False

    async def checkout(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.checkouts.append(dict(payload))
        if self.fail_checkout is not None:
            raise self.fail_checkout
        return dict(self.checkout_response)

    async def heartbeat(self, checkout_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.heartbeats.append((checkout_id, dict(payload)))
        if self.fail_heartbeat is not None:
            raise self.fail_heartbeat
        after_id = int(payload.get("last_signal_id") or 0)
        pending = [dict(s) for s in self.pending_signals if int(s.get("id") or 0) > after_id]
        topics: List[Dict[str, Any]] = []
        if payload.get("include_fresh_topics"):
            after_topic_id = int(payload.get("last_topic_id") or 0)
            topics = [dict(t) for t in self.fresh_topics if int(t.get("id") or t.get("seed_id") or 0) > after_topic_id]
        return {
            "ok": True,
            "checkout_id": checkout_id,
            "consumed_count": len(payload.get("consumed_seed_ids") or []),
            "pending_signals": pending,
            "fresh_topics": topics,
        }

    async def list_signals(
        self,
        checkout_id: str,
        *,
        direction: str = "to_live",
        after_id: int = 0,
        statuses: str = "pending,delivered",
    ) -> Dict[str, Any]:
        if direction == "from_live":
            return {"signals": [row for row in self.outbound_signals if row["id"] > after_id][:50]}
        del statuses
        return {
            "ok": True,
            "checkout_id": checkout_id,
            "signals": [dict(s) for s in self.pending_signals if int(s.get("id") or 0) > int(after_id)],
        }

    async def patch_signal(self, checkout_id: str, signal_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.signal_patches.append((checkout_id, int(signal_id), dict(payload)))
        if self.fail_signal_patch is not None:
            raise self.fail_signal_patch
        response = {"id": int(signal_id), "checkout_id": checkout_id, **payload}
        if "corrected_content" in payload:
            response["content"] = response.pop("corrected_content")
        return response

    async def post_signal(self, checkout_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        key = payload.get("idempotency_key")
        for i, (checkout, old) in enumerate(self.posted_signals, 501):
            if key and checkout == checkout_id and old.get("idempotency_key") == key:
                return {"ok": True, "queued": True, "signal": {"id": i}}
        self.posted_signals.append((checkout_id, dict(payload)))
        if self.lose_next_post_response:
            self.lose_next_post_response = False
            raise TimeoutError("入队后丢失响应")
        return {"ok": True, "queued": True, "signal": {"id": 500 + len(self.posted_signals)}}

    async def upload_media(
        self,
        image_bytes: bytes,
        *,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        del timeout_ms
        self.uploaded_media.append(image_bytes)
        return {"ok": True, "media_id": f"media-{len(self.uploaded_media)}"}

    async def stream_notifications(self) -> AsyncIterator[Tuple[str, Dict[str, Any]]]:
        """通知流替身：先吐完 ``notification_frames`` 再挂起（模拟服务端不再推送），由调用方取消收尾。"""
        for frame in self.notification_frames:
            yield frame
        await asyncio.Event().wait()

    async def get_context(
        self,
        *,
        branch_id: str,
        target_visibility: str = "public",
        include_topics: bool = True,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        self.context_requests.append({"branch_id": branch_id, "include_topics": include_topics})
        del target_visibility, timeout_ms
        return dict(self.context_response)

    async def checkin(self, checkout_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.checkins.append((checkout_id, dict(payload)))
        if self.fail_checkin_times > 0:
            self.fail_checkin_times -= 1
            raise self.checkin_error
        return {"ok": True, "checkout_id": checkout_id}

    async def resolve_promise(
        self,
        anchor_id: int,
        *,
        status: str = "closed",
        note: str = "",
        branch_id: str = "",
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        del timeout_ms
        if self.fail_resolve_error is not None:
            raise self.fail_resolve_error
        body = {"status": status, "note": note, "branch_id": branch_id}
        self.resolved_promises.append((int(anchor_id), body))
        return {"ok": True, "anchor_id": int(anchor_id), "status": status}

    async def consume_topic(self, topic_id: int, *, branch_id: str) -> Dict[str, Any]:
        return {"ok": True, "topic_id": topic_id, "branch_id": branch_id}

    async def post_events(self, events: List[Dict[str, Any]]) -> Dict[str, Any]:
        if self.fail_post_after is not None and len(self.posted_batches) >= self.fail_post_after:
            raise self.fail_post_error or ConnectionError("MaiGO 暂不可达")
        self.posted_batches.append([dict(item) for item in events])
        return {"ok": True, "accepted": len(events), "deduplicated": 0}

    async def ingest_archive(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if payload.get("episode") is not None and self.fail_archive_error is not None:
            raise self.fail_archive_error
        is_world_batch = payload.get("episode") is None and "external_episode_id" not in payload
        if is_world_batch:
            if self.fail_world_archive_after is not None and self._world_archive_count >= self.fail_world_archive_after:
                raise self.fail_world_archive_error or TimeoutError()
            if self.fail_world_archive_after is None and self.fail_world_archive_error is not None:
                raise self.fail_world_archive_error
            self._world_archive_count += 1
        self.archive_batches.append(dict(payload))
        return {"ok": True, "accepted": len(payload.get("records") or [])}

    async def ingest_knowledge(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if self.fail_knowledge_after is not None and len(self.knowledge_batches) >= self.fail_knowledge_after:
            raise self.fail_knowledge_error or TimeoutError()
        if self.fail_knowledge_after is None and self.fail_knowledge_error is not None:
            raise self.fail_knowledge_error
        self.knowledge_batches.append(dict(payload))
        return {"ok": True, "relations_accepted": len(payload.get("relations") or [])}

    async def recall(
        self,
        *,
        query: str,
        days: int = 30,
        limit: int = 3,
        target_visibility: str = "public",
        branch_id: str = "",
        high_confidence_only: bool = True,
        include_structured: bool = True,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        self.recall_calls.append(
            {
                "query": query,
                "days": days,
                "limit": limit,
                "target_visibility": target_visibility,
                "branch_id": branch_id,
                "high_confidence_only": high_confidence_only,
                "include_structured": include_structured,
                "timeout_ms": timeout_ms,
            }
        )
        return dict(self.recall_response)

    async def list_branches(self) -> Dict[str, Any]:
        if self.fail_list_branches_error is not None:
            raise self.fail_list_branches_error
        return dict(self.branches_response)

    async def post_board_message(
        self,
        payload: Dict[str, Any],
        *,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        del timeout_ms
        self.posted_board_messages.append(dict(payload))
        if self.fail_board_error is not None:
            raise self.fail_board_error
        return dict(self.board_response)

    async def close(self) -> None:
        self.closed = True


_BOARD_RAW_MESSAGES = [
    {
        "id": 12,
        "source_branch": "maibot",
        "kind": "browsed",
        "summary": "群里聊过粘土手工视频",
        "reaction": "想顺带聊聊翻车经历",
        "created_at_ms": 1795488000000,
        "materials": [
            {"kind": "link", "url": "https://example.com/v", "title": "视频页", "material_id": None, "mime_type": ""},
            {"kind": "image", "url": "", "title": "", "material_id": 3, "mime_type": "image/png"},
        ],
    },
    {"id": 13, "source_branch": "bilibili_ops", "kind": "milestone", "summary": "B站粉丝过千"},
]
