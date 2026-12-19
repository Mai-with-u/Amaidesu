"""MaiGO HTTP 客户端传输层测试：请求路由与鉴权拒收、超时分档与调用级覆盖。"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from src.modules.maigo_sync import HttpMaiGOClient, MaiGORejected


async def test_http_client_requests_and_4xx_rejection() -> None:
    received: List[Tuple[str, str, Dict[str, Any]]] = []

    async def handle(request: web.Request) -> web.Response:
        auth = request.headers.get("Authorization", "")
        if auth != "Bearer secret-tok":
            return web.json_response({"detail": "unauthorized"}, status=401)
        body = await request.json()
        received.append((request.method, request.path, body))
        return web.json_response({"ok": True, "checkout_id": "chk-http-1"})

    app = web.Application()
    app.router.add_post("/api/v1/sessions/checkout", handle)
    app.router.add_post("/api/v1/sessions/{cid}/heartbeat", handle)
    app.router.add_post("/api/v1/sessions/{cid}/checkin", handle)
    app.router.add_post("/api/v1/topics/{tid}/consume", handle)

    async with TestServer(app) as server:
        client = HttpMaiGOClient(base_url=str(server.make_url("")), token="secret-tok", timeout_ms=2_000)
        try:
            res = await client.checkout({"branch_id": "amaidesu", "external_session_id": "1"})
            assert res["checkout_id"] == "chk-http-1"
            await client.heartbeat("chk-http-1", {"consumed_seed_ids": [21]})
            await client.checkin("chk-http-1", {"ended_at_ms": 2_000, "discarded": False})
            await client.consume_topic(21, branch_id="amaidesu")
            assert len(received) == 4
        finally:
            await client.close()

        bad_client = HttpMaiGOClient(base_url=str(server.make_url("")), token="wrong-tok", timeout_ms=2_000)
        try:
            with pytest.raises(MaiGORejected):
                await bad_client.checkout({"branch_id": "amaidesu", "external_session_id": "2"})
        finally:
            await bad_client.close()


class _RecordingResponse:
    """记录请求参数用的最小异步 HTTP 响应替身。"""

    status = 200

    async def text(self) -> str:
        return "{}"

    async def json(self) -> Dict[str, Any]:
        return {"ok": True}

    async def __aenter__(self) -> _RecordingResponse:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None


class _RecordingSession:
    """记录每次请求方法、URL 与 timeout 参数的假 HTTP 会话。"""

    def __init__(self, default_timeout: aiohttp.ClientTimeout) -> None:
        self.default_timeout = default_timeout
        self.closed = False
        self.calls: List[Tuple[str, str, Optional[float]]] = []

    def _record(self, method: str, url: str, kwargs: Dict[str, Any]) -> _RecordingResponse:
        timeout = kwargs.get("timeout")
        total = timeout.total if isinstance(timeout, aiohttp.ClientTimeout) else None
        self.calls.append((method, url, total))
        return _RecordingResponse()

    def post(self, url: str, **kwargs: Any) -> _RecordingResponse:
        return self._record("POST", url, kwargs)

    def get(self, url: str, **kwargs: Any) -> _RecordingResponse:
        return self._record("GET", url, kwargs)

    def patch(self, url: str, **kwargs: Any) -> _RecordingResponse:
        return self._record("PATCH", url, kwargs)

    async def close(self) -> None:
        self.closed = True


async def test_http_client_applies_split_timeouts_and_allows_overrides() -> None:
    """重型写接口默认使用 30s 宽裕超时，高频实时接口保持 5s 短超时，且支持构造与单次调用覆盖。"""
    sessions: List[_RecordingSession] = []

    def _factory(default_timeout: aiohttp.ClientTimeout) -> _RecordingSession:
        sess = _RecordingSession(default_timeout)
        sessions.append(sess)
        return sess

    client = HttpMaiGOClient(base_url="http://maigo.local", token="tok", session_factory=_factory)
    try:
        assert client.timeout_ms == 5_000
        assert client.heavy_write_timeout_ms == 30_000

        # 高频/实时接口走短超时 5s
        await client.checkout({"branch_id": "amaidesu"})
        await client.heartbeat("chk-1", {"consumed_seed_ids": []})
        await client.consume_topic(1, branch_id="amaidesu")
        await client.recall(query="灯塔")
        await client.list_signals("chk-1")
        await client.patch_signal("chk-1", 3, {"status": "done"})
        await client.post_signal("chk-1", {"content": "hello"})
        await client.get_context(branch_id="amaidesu")

        # 重型写入与回填接口默认走 30s 宽裕超时
        await client.checkin("chk-1", {"discarded": False})
        await client.ingest_knowledge({"branch_id": "amaidesu", "entities": [], "relations": []})
        await client.ingest_archive({"branch_id": "amaidesu", "records": []})
        await client.post_events([{"idempotency_key": "k1"}])

        # 单次调用级 timeout_ms 覆盖
        await client.checkin("chk-1", {"discarded": False}, timeout_ms=45_000)
        await client.ingest_knowledge({"branch_id": "amaidesu", "relations": []}, timeout_ms=15_000)
        await client.heartbeat("chk-1", {}, timeout_ms=1_500)
        await client.recall(query="灯塔", timeout_ms=800)

        assert len(sessions) == 1
        recorded = [(path.replace("http://maigo.local", ""), total) for _, path, total in sessions[0].calls]
        assert recorded == [
            ("/api/v1/sessions/checkout", 5.0),
            ("/api/v1/sessions/chk-1/heartbeat", 5.0),
            ("/api/v1/topics/1/consume", 5.0),
            ("/api/v1/views/recall", 5.0),
            ("/api/v1/sessions/chk-1/signals", 5.0),
            ("/api/v1/sessions/chk-1/signals/3", 5.0),
            ("/api/v1/sessions/chk-1/signals", 5.0),
            ("/api/v1/views/context", 5.0),
            ("/api/v1/sessions/chk-1/checkin", 30.0),
            ("/api/v1/knowledge/ingest", 30.0),
            ("/api/v1/archive/ingest", 30.0),
            ("/api/v1/events", 30.0),
            ("/api/v1/sessions/chk-1/checkin", 45.0),
            ("/api/v1/knowledge/ingest", 15.0),
            ("/api/v1/sessions/chk-1/heartbeat", 1.5),
            ("/api/v1/views/recall", 0.8),
        ]
    finally:
        await client.close()

    # 构造参数显式覆盖两档超时
    custom = HttpMaiGOClient(
        base_url="http://maigo.local",
        timeout_ms=2_000,
        heavy_write_timeout_ms=25_000,
        session_factory=_factory,
    )
    try:
        assert custom.timeout_ms == 2_000
        assert custom.heavy_write_timeout_ms == 25_000
        await custom.heartbeat("chk-2", {})
        await custom.checkin("chk-2", {})
        assert [t for _, _, t in sessions[-1].calls] == [2.0, 25.0]
    finally:
        await custom.close()
