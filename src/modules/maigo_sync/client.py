"""MaiGO HTTP 协议客户端：封装签出、心跳、签入与话头消费接口。"""

from __future__ import annotations

import base64
import json
from typing import Any, AsyncIterator, Callable, Dict, List, NoReturn, Optional, Protocol, Tuple, runtime_checkable

import aiohttp

__all__ = [
    "DEFAULT_HEAVY_WRITE_TIMEOUT_MS",
    "DEFAULT_REQUEST_TIMEOUT_MS",
    "HttpMaiGOClient",
    "MaiGOAuthError",
    "MaiGOClient",
    "MaiGORejected",
]

# 常规实时接口默认超时（毫秒）：覆盖心跳、联邦回忆、跨端信令与视图拉取，避免拖慢直播主循环
DEFAULT_REQUEST_TIMEOUT_MS = 5_000
# 重型写入与历史回填接口默认超时（毫秒）：覆盖下播签入与 L0/L1/L2 批量入库落盘耗时
DEFAULT_HEAVY_WRITE_TIMEOUT_MS = 30_000


class MaiGORejected(RuntimeError):
    """服务端明确拒收（HTTP 4xx：鉴权或请求结构不合法），原样重试不会成功。"""


class MaiGOAuthError(MaiGORejected):
    """服务端返回鉴权或权限失败（HTTP 401/403），须等待配置修正，不可跳过游标或丢弃待补推记录。"""


def _raise_for_http_status(status: int, detail: str) -> NoReturn:
    """按 HTTP 状态码分级抛出异常：401/403 独立为鉴权故障，其余 4xx 为报文拒收，5xx 为可重试服务端故障。"""
    if status in (401, 403):
        raise MaiGOAuthError(f"HTTP {status}: {detail}")
    if 400 <= status < 500:
        raise MaiGORejected(f"HTTP {status}: {detail}")
    raise RuntimeError(f"HTTP {status}: {detail}")


@runtime_checkable
class MaiGOClient(Protocol):
    """与 MaiGO 跨端记忆中心通信的异步协议端口。"""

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


class HttpMaiGOClient:
    """基于 aiohttp 的 MaiGO REST JSON 客户端。

    触发条件：由 MaiGOBridge 在开播、场中心跳与下播收尾节点调用；
    执行顺序：按需懒建 ClientSession（带常规短超时与可选 Bearer 鉴权头） -> 按接口分档挑选超时
    （高频/实时接口走常规短超时；下播签入与 L0/L1/L2 批量回填走独立宽裕写超时） -> 发起 HTTP 请求
    -> 4xx 抛 MaiGORejected 停止无意义重试，5xx 或网络错误抛异常交由上层退避或降级。
    """

    def __init__(
        self,
        *,
        base_url: str,
        token: str = "",
        timeout_ms: int = DEFAULT_REQUEST_TIMEOUT_MS,
        heavy_write_timeout_ms: Optional[int] = None,
        session_factory: Optional[Callable[[aiohttp.ClientTimeout], Any]] = None,
    ) -> None:
        self._base_url = base_url.strip().rstrip("/")
        cleaned_token = token.strip()
        self._headers: Dict[str, str] = {"Authorization": f"Bearer {cleaned_token}"} if cleaned_token else {}
        self._timeout_ms = max(500, int(timeout_ms))
        # 重型写接口默认至少 30 秒，防止 L2 关系回填与下播签入在 5 秒默认窗内被提前截断；
        # 调用方显式指定 heavy_write_timeout_ms 时按指定值覆盖（仍保底 500ms）
        self._heavy_write_timeout_ms = (
            max(500, int(heavy_write_timeout_ms))
            if heavy_write_timeout_ms is not None
            else max(self._timeout_ms, DEFAULT_HEAVY_WRITE_TIMEOUT_MS)
        )
        self._timeout = aiohttp.ClientTimeout(total=self._timeout_ms / 1000.0)
        self._heavy_write_timeout = aiohttp.ClientTimeout(total=self._heavy_write_timeout_ms / 1000.0)
        self._session_factory = session_factory
        self._session: Optional[Any] = None

    @property
    def base_url(self) -> str:
        """服务端根地址（观测面展示用；无协议语义）。"""
        return self._base_url

    @property
    def timeout_ms(self) -> int:
        """常规实时接口的默认超时上限（毫秒）。"""
        return self._timeout_ms

    @property
    def heavy_write_timeout_ms(self) -> int:
        """重型写入与批量回填接口的默认超时上限（毫秒）。"""
        return self._heavy_write_timeout_ms

    def _resolve_timeout(
        self,
        *,
        timeout_ms: Optional[int],
        default_timeout: aiohttp.ClientTimeout,
        min_seconds: float = 0.5,
    ) -> aiohttp.ClientTimeout:
        """按单次调用覆盖值或接口档位构造请求超时对象。"""
        if timeout_ms is None:
            return default_timeout
        return aiohttp.ClientTimeout(total=max(min_seconds, timeout_ms / 1000.0))

    async def _get_session(self) -> Any:
        """懒加载复用的异步 HTTP 会话，避免在无事件循环的同步装配阶段提前创建连接池。"""
        if self._session is None or self._session.closed:
            if self._session_factory is not None:
                self._session = self._session_factory(self._timeout)
            else:
                self._session = aiohttp.ClientSession(timeout=self._timeout)
        return self._session

    async def _post_json(
        self,
        path: str,
        payload: Dict[str, Any],
        *,
        timeout: Optional[aiohttp.ClientTimeout] = None,
    ) -> Dict[str, Any]:
        """统一执行 POST JSON 调用与状态码分级处理。"""
        session = await self._get_session()
        target = f"{self._base_url}{path}"
        req_timeout = timeout if timeout is not None else self._timeout
        async with session.post(target, json=payload, headers=self._headers, timeout=req_timeout) as response:
            if response.status >= 300:
                detail = (await response.text())[:300]
                _raise_for_http_status(response.status, detail)
            data = await response.json()
            return dict(data) if isinstance(data, dict) else {}

    async def checkout(self, payload: Dict[str, Any], *, timeout_ms: Optional[int] = None) -> Dict[str, Any]:
        """调用开播签出接口一次性获取简报、承诺、话头卡与熟人目录。"""
        req_timeout = self._resolve_timeout(timeout_ms=timeout_ms, default_timeout=self._timeout)
        return await self._post_json("/api/v1/sessions/checkout", payload, timeout=req_timeout)

    async def heartbeat(
        self,
        checkout_id: str,
        payload: Dict[str, Any],
        *,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """上报直播中状态心跳与已选用的话头卡编号（保持短超时以免阻塞主循环）。"""
        req_timeout = self._resolve_timeout(timeout_ms=timeout_ms, default_timeout=self._timeout)
        return await self._post_json(f"/api/v1/sessions/{checkout_id}/heartbeat", payload, timeout=req_timeout)

    async def checkin(
        self,
        checkout_id: str,
        payload: Dict[str, Any],
        *,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """下播整理完成后回推本场档案、承诺变更与熟人互动（走重型写超时）。"""
        req_timeout = self._resolve_timeout(timeout_ms=timeout_ms, default_timeout=self._heavy_write_timeout)
        return await self._post_json(f"/api/v1/sessions/{checkout_id}/checkin", payload, timeout=req_timeout)

    async def consume_topic(
        self,
        topic_id: int,
        *,
        branch_id: str,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """标记某条跨端话头卡已在当前分支消费。"""
        req_timeout = self._resolve_timeout(timeout_ms=timeout_ms, default_timeout=self._timeout)
        return await self._post_json(
            f"/api/v1/topics/{int(topic_id)}/consume",
            {"branch_id": branch_id},
            timeout=req_timeout,
        )

    async def resolve_promise(
        self,
        anchor_id: int,
        *,
        status: str = "closed",
        note: str = "",
        branch_id: str = "",
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """播中即时结案一条跨端公开约定，防止已兑现事项持续停留在简报。"""
        req_timeout = self._resolve_timeout(timeout_ms=timeout_ms, default_timeout=self._timeout)
        return await self._post_json(
            f"/api/v1/promises/{int(anchor_id)}/resolve",
            {"status": status, "note": note, "branch_id": branch_id},
            timeout=req_timeout,
        )

    async def post_events(
        self,
        events: List[Dict[str, Any]],
        *,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """批量上报历史或增量经历事件（依赖服务端 idempotency_key 去重，走重型写超时）。"""
        req_timeout = self._resolve_timeout(timeout_ms=timeout_ms, default_timeout=self._heavy_write_timeout)
        return await self._post_json("/api/v1/events", {"events": list(events)}, timeout=req_timeout)

    async def ingest_archive(
        self,
        payload: Dict[str, Any],
        *,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """按场次批量写入 L0 原件书库（走重型写超时）。"""
        req_timeout = self._resolve_timeout(timeout_ms=timeout_ms, default_timeout=self._heavy_write_timeout)
        return await self._post_json("/api/v1/archive/ingest", payload, timeout=req_timeout)

    async def ingest_knowledge(
        self,
        payload: Dict[str, Any],
        *,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """批量写入 L2 实体节点与关系事实（走重型写超时）。"""
        req_timeout = self._resolve_timeout(timeout_ms=timeout_ms, default_timeout=self._heavy_write_timeout)
        return await self._post_json("/api/v1/knowledge/ingest", payload, timeout=req_timeout)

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
        req_timeout = self._resolve_timeout(timeout_ms=timeout_ms, default_timeout=self._timeout, min_seconds=0.1)
        target = f"{self._base_url}/api/v1/views/recall"
        async with session.get(target, params=params, headers=self._headers, timeout=req_timeout) as response:
            if response.status >= 300:
                detail = (await response.text())[:300]
                _raise_for_http_status(response.status, detail)
            data = await response.json()
            return dict(data) if isinstance(data, dict) else {}

    async def _patch_json(
        self,
        path: str,
        payload: Dict[str, Any],
        *,
        timeout: Optional[aiohttp.ClientTimeout] = None,
    ) -> Dict[str, Any]:
        session = await self._get_session()
        target = f"{self._base_url}{path}"
        req_timeout = timeout if timeout is not None else self._timeout
        async with session.patch(target, json=payload, headers=self._headers, timeout=req_timeout) as response:
            if response.status >= 300:
                detail = (await response.text())[:300]
                _raise_for_http_status(response.status, detail)
            data = await response.json()
            return dict(data) if isinstance(data, dict) else {}

    async def list_signals(
        self,
        checkout_id: str,
        *,
        direction: str = "to_live",
        after_id: int = 0,
        statuses: str = "pending,delivered",
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """按游标增量拉取指定场次的实时跨端信令列表（保持短超时）。"""
        session = await self._get_session()
        params: Dict[str, str] = {"after_id": str(max(0, int(after_id)))}
        if direction:
            params["direction"] = direction
        if statuses:
            params["statuses"] = statuses
        req_timeout = self._resolve_timeout(timeout_ms=timeout_ms, default_timeout=self._timeout)
        target = f"{self._base_url}/api/v1/sessions/{checkout_id}/signals"
        async with session.get(target, params=params, headers=self._headers, timeout=req_timeout) as response:
            if response.status >= 300:
                detail = (await response.text())[:300]
                _raise_for_http_status(response.status, detail)
            data = await response.json()
            return dict(data) if isinstance(data, dict) else {}

    async def patch_signal(
        self,
        checkout_id: str,
        signal_id: int,
        payload: Dict[str, Any],
        *,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """回写场次实时信令状态（delivered / accepted / done / deferred）与结果说明。"""
        req_timeout = self._resolve_timeout(timeout_ms=timeout_ms, default_timeout=self._timeout)
        return await self._patch_json(
            f"/api/v1/sessions/{checkout_id}/signals/{int(signal_id)}",
            payload,
            timeout=req_timeout,
        )

    async def post_signal(
        self,
        checkout_id: str,
        payload: Dict[str, Any],
        *,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """向指定场次投递实时信令（供播中主动往副屏群聊发声）。"""
        req_timeout = self._resolve_timeout(timeout_ms=timeout_ms, default_timeout=self._timeout)
        return await self._post_json(f"/api/v1/sessions/{checkout_id}/signals", payload, timeout=req_timeout)

    async def upload_media(
        self,
        image_bytes: bytes,
        *,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """上传临时图片至 MaiGO 中转通道（``POST /api/v1/media``），返回 ``media_id`` 等元信息。

        请求体只带 ``image_base64``：MaiGO 自己按文件头魔数判定 JPEG/PNG，多传
        ``mime_type`` 会被它的严格校验判为未知字段整单拒收。
        """
        # 传图比普通 JSON 信令略慢，默认给至少 10 秒超时以免局域网抖动导致晒图超时失败
        effective_ms = timeout_ms if timeout_ms is not None else max(self._timeout_ms, 10_000)
        req_timeout = self._resolve_timeout(timeout_ms=effective_ms, default_timeout=self._timeout)
        payload = {
            "image_base64": base64.b64encode(image_bytes).decode("ascii"),
        }
        return await self._post_json("/api/v1/media", payload, timeout=req_timeout)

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
        req_timeout = self._resolve_timeout(timeout_ms=timeout_ms, default_timeout=self._timeout, min_seconds=0.2)
        target = f"{self._base_url}/api/v1/views/context"
        async with session.get(target, params=params, headers=self._headers, timeout=req_timeout) as response:
            if response.status >= 300:
                detail = (await response.text())[:300]
                _raise_for_http_status(response.status, detail)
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

    async def list_branches(self, *, timeout_ms: Optional[int] = None) -> Dict[str, Any]:
        """查询 MaiGO 各接入分支在线态与近期签出场次（供观测面展示，保持短超时）。"""
        session = await self._get_session()
        req_timeout = self._resolve_timeout(timeout_ms=timeout_ms, default_timeout=self._timeout)
        target = f"{self._base_url}/api/v1/dashboard/branches"
        async with session.get(target, headers=self._headers, timeout=req_timeout) as response:
            if response.status >= 300:
                detail = (await response.text())[:300]
                _raise_for_http_status(response.status, detail)
            data = await response.json()
            return dict(data) if isinstance(data, dict) else {}

    async def post_board_message(
        self,
        payload: Dict[str, Any],
        *,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """往 MaiGO 留言板贴一条留言并提及目标端（依赖服务端 idempotency_key 去重）。"""
        req_timeout = self._resolve_timeout(timeout_ms=timeout_ms, default_timeout=self._heavy_write_timeout)
        return await self._post_json("/api/v1/board/messages", payload, timeout=req_timeout)

    async def close(self) -> None:
        """关闭底层 HTTP 会话连接池（幂等）。"""
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
