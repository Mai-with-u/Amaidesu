"""MaiGO 协议端口：桥接层只依赖这里声明的接口，请求与失败分类由 MaiGO 官方客户端包实现。"""

from __future__ import annotations

from typing import Any, AsyncIterator, Dict, List, Optional, Protocol, Tuple, runtime_checkable

from maigo_client import HttpMaiGOClient, MaiGOAuthError, MaiGORejected

__all__ = [
    "HttpMaiGOClient",
    "MaiGOAuthError",
    "MaiGOClient",
    "MaiGORejected",
]


@runtime_checkable
class MaiGOClient(Protocol):
    """与 MaiGO 共享记忆服务通信的异步协议端口。"""

    @property
    def base_url(self) -> str:
        """服务端根地址（观测面展示用）。"""
        ...

    async def checkout(self, payload: Dict[str, Any]) -> Dict[str, Any]: ...

    async def heartbeat(self, checkout_id: str, payload: Dict[str, Any]) -> Dict[str, Any]: ...

    async def checkin(self, checkout_id: str, payload: Dict[str, Any]) -> Dict[str, Any]: ...

    async def resolve_promise(
        self,
        anchor_id: int,
        *,
        status: str = "closed",
        note: str = "",
        branch_id: str = "",
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]: ...

    def stream_notifications(self) -> AsyncIterator[Tuple[str, Dict[str, Any]]]:
        """订阅 MaiGO SSE 实时通知流，逐帧产出 ``(event_name, data_dict)``。"""
        ...

    async def post_events(self, events: List[Dict[str, Any]]) -> Dict[str, Any]: ...

    async def ingest_archive(self, payload: Dict[str, Any]) -> Dict[str, Any]: ...

    async def ingest_knowledge(self, payload: Dict[str, Any]) -> Dict[str, Any]: ...

    async def recall(
        self,
        *,
        query: str,
        days: int = 30,
        limit: int = 5,
        target_visibility: str = "public",
        branch_id: str = "",
        high_confidence_only: bool = False,
        include_structured: bool = False,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]: ...

    async def list_signals(
        self,
        checkout_id: str,
        *,
        direction: str = "to_live",
        after_id: int = 0,
        statuses: str = "pending,delivered",
    ) -> Dict[str, Any]: ...

    async def patch_signal(self, checkout_id: str, signal_id: int, payload: Dict[str, Any]) -> Dict[str, Any]: ...

    async def post_signal(self, checkout_id: str, payload: Dict[str, Any]) -> Dict[str, Any]: ...

    async def upload_media(
        self,
        image_bytes: bytes,
        *,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]: ...

    async def get_context(
        self,
        *,
        branch_id: str,
        target_visibility: str = "public",
        include_topics: bool = True,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]: ...

    async def list_branches(self) -> Dict[str, Any]: ...

    async def post_board_message(
        self,
        payload: Dict[str, Any],
        *,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]: ...

    async def close(self) -> None: ...
