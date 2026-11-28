"""MaiGO HTTP 协议客户端：封装签出、心跳、签入与话头消费接口。"""

from __future__ import annotations

import json
from typing import Any, AsyncIterator, Dict, List, Optional, Protocol, Tuple

import aiohttp

__all__ = ["HttpMaiGOClient", "MaiGOClient", "MaiGORejected"]


class MaiGORejected(RuntimeError):
    """服务端明确拒收（HTTP 4xx：鉴权或请求结构不合法），原样重试不会成功。"""


class MaiGOClient(Protocol):
    """与 MaiGO 跨端记忆中心通信的异步协议端口。"""

    async def checkout(self, payload: Dict[str, Any]) -> Dict[str, Any]: ...

    async def heartbeat(self, checkout_id: str, payload: Dict[str, Any]) -> Dict[str, Any]: ...

    async def checkin(self, checkout_id: str, payload: Dict[str, Any]) -> Dict[str, Any]: ...

    async def consume_topic(self, topic_id: int, *, branch_id: str) -> Dict[str, Any]: ...

    async def post_events(self, events: List[Dict[str, Any]]) -> Dict[str, Any]: ...

    async def ingest_archive(self, payload: Dict[str, Any]) -> Dict[str, Any]: ...

    async def ingest_knowledge(self, payload: Dict[str, Any]) -> Dict[str, Any]: ...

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

    async def get_context(
        self,
        *,
        branch_id: str,
        target_visibility: str = "public",
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]: ...

    async def close(self) -> None: ...


class HttpMaiGOClient:
    """基于 aiohttp 的 MaiGO REST JSON 客户端。

    触发条件：由 MaiGOBridge 在开播、场中心跳与下播收尾节点调用；
    执行顺序：按需懒建 ClientSession（带超时与可选 Bearer 鉴权头） -> 发起 HTTP 请求
    -> 4xx 抛 MaiGORejected 停止无意义重试，5xx 或网络错误抛异常交由上层退避或降级。
    """

    def __init__(self, *, base_url: str, token: str = "", timeout_ms: int = 5_000) -> None:
        self._base_url = base_url.strip().rstrip("/")
        cleaned_token = token.strip()
        self._headers: Dict[str, str] = {"Authorization": f"Bearer {cleaned_token}"} if cleaned_token else {}
        self._timeout = aiohttp.ClientTimeout(total=max(0.5, timeout_ms / 1000))
        self._session: Optional[aiohttp.ClientSession] = None

    async def _get_session(self) -> aiohttp.ClientSession:
        """懒加载复用的异步 HTTP 会话，避免在无事件循环的同步装配阶段提前创建连接池。"""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
        return self._session

    async def _post_json(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """统一执行 POST JSON 调用与状态码分级处理。"""
        session = await self._get_session()
        target = f"{self._base_url}{path}"
        async with session.post(target, json=payload, headers=self._headers) as response:
            if response.status >= 300:
                detail = (await response.text())[:300]
                if 400 <= response.status < 500:
                    raise MaiGORejected(f"HTTP {response.status}: {detail}")
                raise RuntimeError(f"HTTP {response.status}: {detail}")
            data = await response.json()
            return dict(data) if isinstance(data, dict) else {}

    async def checkout(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """调用开播签出接口一次性获取简报、承诺、话头卡与熟人目录。"""
        return await self._post_json("/api/v1/sessions/checkout", payload)

    async def heartbeat(self, checkout_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """上报直播中状态心跳与已选用的话头卡编号。"""
        return await self._post_json(f"/api/v1/sessions/{checkout_id}/heartbeat", payload)

    async def checkin(self, checkout_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """下播整理完成后回推本场档案、承诺变更与熟人互动。"""
        return await self._post_json(f"/api/v1/sessions/{checkout_id}/checkin", payload)

    async def consume_topic(self, topic_id: int, *, branch_id: str) -> Dict[str, Any]:
        """标记某条跨端话头卡已在当前分支消费。"""
        return await self._post_json(f"/api/v1/topics/{int(topic_id)}/consume", {"branch_id": branch_id})

    async def post_events(self, events: List[Dict[str, Any]]) -> Dict[str, Any]:
        """批量上报历史或增量经历事件（依赖服务端 idempotency_key 去重）。"""
        return await self._post_json("/api/v1/events", {"events": list(events)})

    async def ingest_archive(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """按场次批量写入 L0 原件书库（游戏事件、原话、分段实录、笔记与同伴名册）。"""
        return await self._post_json("/api/v1/archive/ingest", payload)

    async def ingest_knowledge(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """批量写入 L2 实体节点与关系事实（游戏社交事实与玩家互动详情）。"""
        return await self._post_json("/api/v1/knowledge/ingest", payload)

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
        """按关键词查询 MaiGO 跨端记忆（供场中联邦回忆，超时或故障由调用方降级放行）。"""
        session = await self._get_session()
        params: Dict[str, str] = {
            "query": query,
            "days": str(int(days)),
            "limit": str(int(limit)),
            "target_visibility": target_visibility,
        }
        if branch_id.strip():
            params["branch_id"] = branch_id.strip()
        if high_confidence_only:
            params["high_confidence_only"] = "true"
        if include_structured:
            params["include_structured"] = "true"
        req_timeout = (
            aiohttp.ClientTimeout(total=max(0.1, timeout_ms / 1000.0)) if timeout_ms is not None else self._timeout
        )
        target = f"{self._base_url}/api/v1/views/recall"
        async with session.get(target, params=params, headers=self._headers, timeout=req_timeout) as response:
            if response.status >= 300:
                detail = (await response.text())[:300]
                if 400 <= response.status < 500:
                    raise MaiGORejected(f"HTTP {response.status}: {detail}")
                raise RuntimeError(f"HTTP {response.status}: {detail}")
            data = await response.json()
            return dict(data) if isinstance(data, dict) else {}

    async def _patch_json(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        session = await self._get_session()
        target = f"{self._base_url}{path}"
        async with session.patch(target, json=payload, headers=self._headers) as response:
            if response.status >= 300:
                detail = (await response.text())[:300]
                if 400 <= response.status < 500:
                    raise MaiGORejected(f"HTTP {response.status}: {detail}")
                raise RuntimeError(f"HTTP {response.status}: {detail}")
            data = await response.json()
            return dict(data) if isinstance(data, dict) else {}

    async def list_signals(
        self,
        checkout_id: str,
        *,
        direction: str = "to_live",
        after_id: int = 0,
        statuses: str = "pending,delivered",
    ) -> Dict[str, Any]:
        """按游标增量拉取指定场次的实时跨端信令列表。"""
        session = await self._get_session()
        params: Dict[str, str] = {"after_id": str(max(0, int(after_id)))}
        if direction:
            params["direction"] = direction
        if statuses:
            params["statuses"] = statuses
        target = f"{self._base_url}/api/v1/sessions/{checkout_id}/signals"
        async with session.get(target, params=params, headers=self._headers) as response:
            if response.status >= 300:
                detail = (await response.text())[:300]
                if 400 <= response.status < 500:
                    raise MaiGORejected(f"HTTP {response.status}: {detail}")
                raise RuntimeError(f"HTTP {response.status}: {detail}")
            data = await response.json()
            return dict(data) if isinstance(data, dict) else {}

    async def patch_signal(self, checkout_id: str, signal_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
        """回写场次实时信令状态（delivered / accepted / done / deferred）与结果说明。"""
        return await self._patch_json(f"/api/v1/sessions/{checkout_id}/signals/{int(signal_id)}", payload)

    async def post_signal(self, checkout_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """向指定场次投递实时信令（供播中主动往副屏群聊发声）。"""
        return await self._post_json(f"/api/v1/sessions/{checkout_id}/signals", payload)

    async def get_context(
        self,
        *,
        branch_id: str,
        target_visibility: str = "public",
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """按需拉取 MaiGO 实时动态视图（供直播期间抽空查看副屏近期动态）。"""
        session = await self._get_session()
        params = {
            "branch_id": branch_id,
            "target_visibility": target_visibility,
            "include_topics": "false",
        }
        req_timeout = (
            aiohttp.ClientTimeout(total=max(0.2, timeout_ms / 1000.0)) if timeout_ms is not None else self._timeout
        )
        target = f"{self._base_url}/api/v1/views/context"
        async with session.get(target, params=params, headers=self._headers, timeout=req_timeout) as response:
            if response.status >= 300:
                detail = (await response.text())[:300]
                if 400 <= response.status < 500:
                    raise MaiGORejected(f"HTTP {response.status}: {detail}")
                raise RuntimeError(f"HTTP {response.status}: {detail}")
            data = await response.json()
            return dict(data) if isinstance(data, dict) else {}

    async def stream_notifications(self) -> AsyncIterator[Tuple[str, Dict[str, Any]]]:
        """订阅 MaiGO SSE 实时通知流，逐帧产出 ``(event_name, data_dict)``。"""
        sse_timeout = aiohttp.ClientTimeout(total=None, sock_connect=5.0, sock_read=None)
        target = f"{self._base_url}/api/v1/stream/notifications"
        async with aiohttp.ClientSession(timeout=sse_timeout) as stream_session:
            async with stream_session.get(target, headers=self._headers) as response:
                if response.status >= 300:
                    detail = (await response.text())[:300]
                    if 400 <= response.status < 500:
                        raise MaiGORejected(f"HTTP {response.status}: {detail}")
                    raise RuntimeError(f"HTTP {response.status}: {detail}")
                event_name = "message"
                data_lines: List[str] = []
                async for raw_bytes in response.content:
                    line = raw_bytes.decode("utf-8", errors="replace").rstrip("\r\n")
                    if not line:
                        if data_lines:
                            raw_data = "\n".join(data_lines)
                            try:
                                parsed = json.loads(raw_data)
                            except json.JSONDecodeError:
                                parsed = {"raw": raw_data}
                            yield event_name, (parsed if isinstance(parsed, dict) else {"value": parsed})
                        event_name = "message"
                        data_lines = []
                        continue
                    if line.startswith(":"):
                        continue
                    if line.startswith("event:"):
                        event_name = line[6:].strip() or "message"
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].lstrip())

    async def close(self) -> None:
        """关闭底层 HTTP 会话连接池（幂等）。"""
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
