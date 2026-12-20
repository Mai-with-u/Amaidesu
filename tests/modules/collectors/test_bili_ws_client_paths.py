"""BiliWebSocketClient 各子流程路径测试（连接握手、认证、心跳、接收、关闭）。

覆盖目标（改前覆盖率 74%）：run() 重复启动短路、close() 全链路、_auth 成败、
_connect 的失败回退、两个心跳循环的异常退出、_recv_loop 的消息分发与断连、
_end_app / _clear_stale_game 的检查点语义、心跳失败登记。
HTTP 交互经构造器注入假传输函数（``post_openapi``）与回环死端口（无外部网络）。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, List, Optional

import pytest
import websockets

from src.modules.collectors.bilibili.official.client.game_checkpoint import GameIdCheckpoint
from src.modules.collectors.bilibili.official.client.proto import Proto
from src.modules.collectors.bilibili.official.client.websocket_client import (
    AppSessionExpiredError,
    BiliWebSocketClient,
    _is_session_expired,
)

# 回环死端口：连接立即被拒，不产生外部网络请求
_DEAD_HOST = "http://127.0.0.1:1"


class _FakeResponse:
    """替代 requests.Response：只暴露 json() / raise_for_status()。"""

    def __init__(self, body: dict, raise_error: Optional[Exception] = None) -> None:
        self._body = body
        self._raise_error = raise_error

    def json(self) -> dict:
        return self._body

    def raise_for_status(self) -> None:
        if self._raise_error is not None:
            raise self._raise_error


def make_client(
    tmp_path: Path,
    api_host: str = _DEAD_HOST,
    post_openapi: Optional[Any] = None,
    send_app_heartbeat: Optional[Any] = None,
) -> BiliWebSocketClient:
    return BiliWebSocketClient(
        id_code="test-code",
        app_id=123,
        access_key="ak",
        access_key_secret="sk",
        api_host=api_host,
        game_id_checkpoint=GameIdCheckpoint(path=tmp_path / "bili_game_id.json"),
        post_openapi=post_openapi,
        send_app_heartbeat=send_app_heartbeat,
    )


class _FakeWebSocket:
    """recv 按队列吐预置包 / 抛预置异常；send / close 记录调用。"""

    def __init__(
        self,
        recv_results: Optional[List[Any]] = None,
        send_error: Optional[Exception] = None,
    ) -> None:
        self.recv_results = list(recv_results or [])
        self.send_error = send_error
        self.sent: List[bytes] = []
        self.close_calls = 0

    async def recv(self) -> Any:
        if self.recv_results:
            item = self.recv_results.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        await asyncio.sleep(3600)
        return b""

    async def send(self, data: bytes) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(data)

    async def close(self) -> None:
        self.close_calls += 1


def make_packet(op: int, body: str = "") -> bytes:
    proto = Proto()
    proto.op = op
    proto.body = body
    return proto.pack()


def ok_post() -> tuple[Any, List[tuple]]:
    """假 HTTP 传输：一律返回成功应答；连同调用记录一起交给构造器注入。"""
    calls: List[tuple] = []

    def fake_post(*, url: str, headers: dict, body: str, timeout: int) -> _FakeResponse:
        calls.append((url, body))
        return _FakeResponse({"code": 0, "message": "0"})

    return fake_post, calls


# ---------------- run / close ----------------


async def test_run_returns_immediately_if_already_started(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    client.is_started = True
    await client.run(lambda data: None)  # 不发起任何连接动作即返回
    assert client.is_started is True


async def test_close_cancels_tasks_ends_app_and_cleans_up(tmp_path: Path) -> None:
    post, _ = ok_post()
    client = make_client(tmp_path, post_openapi=post)
    ws = _FakeWebSocket()
    client.websocket = ws
    client.is_started = True

    async def forever() -> None:
        await asyncio.sleep(3600)

    tasks = [asyncio.create_task(forever()) for _ in range(2)]
    # 生产属性为 Optional[Task[None]] 级标注；替身任务按鸭子类型进入
    client.heartbeat_task = tasks[0]  # type: ignore[assignment]
    client.recv_task = tasks[1]  # type: ignore[assignment]

    await client.close()

    assert client.is_started is False
    assert all(task.done() for task in tasks)
    # close() 与收尾 _cleanup 各关一次：幂等关闭
    assert ws.close_calls == 2
    assert client.websocket is None


async def test_close_websocket_close_error_is_swallowed(tmp_path: Path) -> None:
    post, _ = ok_post()
    client = make_client(tmp_path, post_openapi=post)

    class _BrokenWs:
        async def close(self) -> None:
            raise RuntimeError("关闭失败")

    client.websocket = _BrokenWs()
    await client.close()
    assert client.websocket is None


# ---------------- 认证 ----------------


async def test_auth_success_with_op8_reply() -> None:
    ws = _FakeWebSocket(recv_results=[make_packet(8)])
    client = BiliWebSocketClient("c", 1, "ak", "sk", _DEAD_HOST)
    assert await client._auth(ws, '{"uid":1}') is True
    proto = Proto()
    proto.unpack(ws.sent[0])
    assert proto.op == 7
    assert proto.body == '{"uid":1}'


async def test_auth_failure_with_non_auth_reply() -> None:
    ws = _FakeWebSocket(recv_results=[make_packet(5, "{}")])
    client = BiliWebSocketClient("c", 1, "ak", "sk", _DEAD_HOST)
    assert await client._auth(ws, "auth") is False


async def test_auth_recv_error_returns_false() -> None:
    ws = _FakeWebSocket(recv_results=[RuntimeError("recv 炸了")])
    client = BiliWebSocketClient("c", 1, "ak", "sk", _DEAD_HOST)
    assert await client._auth(ws, "auth") is False


# ---------------- 连接 ----------------


async def test_connect_returns_none_when_start_info_unavailable(tmp_path: Path) -> None:
    """app/start 打不通（回环死端口）：_connect 返回 None 并记录启动告警。"""
    alerts: List[str] = []
    client = make_client(tmp_path, api_host=_DEAD_HOST)

    async def record_alert(message: str) -> None:
        alerts.append(message)

    client.start_error_callback = record_alert
    assert await client._connect() is None
    assert len(alerts) == 1


async def test_connect_returns_none_when_ws_handshake_fails(tmp_path: Path) -> None:
    """app/start 成功（假 HTTP）但 WebSocket 握手失败（回环死端口）：回退 None。"""
    start_body = {
        "code": 0,
        "data": {
            "game_info": {"game_id": "game-7"},
            "websocket_info": {"wss_link": ["ws://127.0.0.1:1"], "auth_body": '{"uid":1}'},
        },
    }

    def fake_post(*, url: str, headers: dict, body: str, timeout: int) -> _FakeResponse:
        return _FakeResponse(start_body)

    client = make_client(tmp_path, post_openapi=fake_post)

    assert await client._connect() is None
    assert client.game_id == "game-7"


# ---------------- 心跳循环 ----------------


async def test_heartbeat_loop_breaks_on_send_error() -> None:
    client = BiliWebSocketClient("c", 1, "ak", "sk", _DEAD_HOST)
    client.is_started = True
    client.websocket = _FakeWebSocket(send_error=RuntimeError("发送失败"))

    await asyncio.wait_for(client._heartbeat_loop(), timeout=5)
    assert client.websocket.sent == []


async def test_app_heartbeat_loop_breaks_on_unexpected_error(tmp_path: Path) -> None:
    async def boom() -> None:
        raise RuntimeError("意外错误")

    client = make_client(tmp_path, send_app_heartbeat=boom)
    client.is_started = True
    await asyncio.wait_for(client._app_heartbeat_loop(), timeout=5)


async def test_app_heartbeat_loop_reraises_session_expired(tmp_path: Path) -> None:
    """心跳应答 code=7003（会话级失效）：真实心跳路径抛错穿出循环，触发重开。"""
    client = make_client(tmp_path)
    client.is_started = True

    def expired_post(*, url: str, headers: dict, body: str, timeout: int) -> _FakeResponse:
        return _FakeResponse({"code": 7003, "message": "心跳过期"})

    client = make_client(tmp_path, post_openapi=expired_post)
    client.is_started = True
    client.game_id = "game-1"
    with pytest.raises(AppSessionExpiredError):
        await asyncio.wait_for(client._app_heartbeat_loop(), timeout=5)


# ---------------- 接收循环 ----------------


async def test_recv_loop_dispatches_notification_to_handler_without_queue() -> None:
    received: List[dict] = []
    ws = _FakeWebSocket(
        recv_results=[make_packet(5, '{"cmd":"X"}'), websockets.exceptions.ConnectionClosed(None, None)]
    )
    client = BiliWebSocketClient("c", 1, "ak", "sk", _DEAD_HOST)
    client.is_started = True
    client.websocket = ws

    async def handler(data: dict, *args: Any) -> None:
        received.append(data)

    await asyncio.wait_for(client._recv_loop(handler), timeout=5)
    assert received == [{"cmd": "X"}]


async def test_recv_loop_passes_queue_to_handler() -> None:
    queue: asyncio.Queue = asyncio.Queue()
    seen_queues: List[Any] = []
    ws = _FakeWebSocket(
        recv_results=[make_packet(5, '{"cmd":"Y"}'), websockets.exceptions.ConnectionClosed(None, None)]
    )
    client = BiliWebSocketClient("c", 1, "ak", "sk", _DEAD_HOST)
    client.is_started = True
    client.websocket = ws

    async def handler(data: dict, msg_queue: Any) -> None:
        seen_queues.append(msg_queue)

    await asyncio.wait_for(client._recv_loop(handler, queue), timeout=5)
    assert seen_queues == [queue]


async def test_recv_loop_heartbeat_reply_and_other_ops() -> None:
    ws = _FakeWebSocket(
        recv_results=[
            make_packet(3),
            make_packet(9, "{}"),
            websockets.exceptions.ConnectionClosed(None, None),
        ]
    )
    client = BiliWebSocketClient("c", 1, "ak", "sk", _DEAD_HOST)
    client.is_started = True
    client.websocket = ws

    async def handler(data: dict, *args: Any) -> None:  # pragma: no cover - 不应有通知
        raise AssertionError("不应收到通知分发")

    await asyncio.wait_for(client._recv_loop(handler), timeout=5)


async def test_recv_loop_bad_json_body_is_skipped() -> None:
    ws = _FakeWebSocket(recv_results=[make_packet(5, "坏 json"), websockets.exceptions.ConnectionClosed(None, None)])
    client = BiliWebSocketClient("c", 1, "ak", "sk", _DEAD_HOST)
    client.is_started = True
    client.websocket = ws

    async def handler(data: dict, *args: Any) -> None:  # pragma: no cover - 不应被调用
        raise AssertionError("坏 json 不应分发")

    await asyncio.wait_for(client._recv_loop(handler), timeout=5)


async def test_recv_loop_handler_error_keeps_loop_running() -> None:
    ws = _FakeWebSocket(
        recv_results=[make_packet(5, '{"cmd":"Z"}'), websockets.exceptions.ConnectionClosed(None, None)]
    )
    client = BiliWebSocketClient("c", 1, "ak", "sk", _DEAD_HOST)
    client.is_started = True
    client.websocket = ws
    calls = 0

    async def handler(data: dict, *args: Any) -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("处理失败")

    await asyncio.wait_for(client._recv_loop(handler), timeout=5)
    assert calls == 1


# ---------------- end_app / 检查点 ----------------


async def test_end_app_success_clears_checkpoint(tmp_path: Path) -> None:
    checkpoint_path = tmp_path / "bili_game_id.json"
    checkpoint = GameIdCheckpoint(path=checkpoint_path)
    checkpoint.save("game-stale")
    post, calls = ok_post()
    client = make_client(tmp_path, post_openapi=post)
    client.game_id_checkpoint = checkpoint
    client.game_id = "game-stale"

    await client._end_app()

    assert checkpoint.load() == ""
    assert len(calls) == 1


async def test_end_app_failure_keeps_checkpoint(tmp_path: Path) -> None:
    checkpoint_path = tmp_path / "bili_game_id.json"
    checkpoint = GameIdCheckpoint(path=checkpoint_path)
    checkpoint.save("game-stale")

    def fail_post(*, url: str, headers: dict, body: str, timeout: int) -> _FakeResponse:
        return _FakeResponse({"code": 7001, "message": "冷却期"})

    client = make_client(tmp_path, post_openapi=fail_post)
    client.game_id_checkpoint = checkpoint
    client.game_id = "game-stale"

    await client._end_app()

    assert checkpoint.load() == "game-stale"


async def test_end_app_with_explicit_stale_game_id(tmp_path: Path) -> None:
    """清残留场景：end 的是外部 game_id，不依赖实例状态。"""
    post, calls = ok_post()
    client = make_client(tmp_path, post_openapi=post)

    await client._end_app(game_id="game-legacy")

    assert calls and "game-legacy" in calls[0][1]


async def test_end_app_without_game_id_is_noop(tmp_path: Path) -> None:
    post, calls = ok_post()
    client = make_client(tmp_path, post_openapi=post)
    await client._end_app()
    assert calls == []


async def test_clear_stale_game_ends_and_clears_checkpoint(tmp_path: Path) -> None:
    checkpoint = GameIdCheckpoint(path=tmp_path / "bili_game_id.json")
    checkpoint.save("game-leftover")
    post, _ = ok_post()
    client = make_client(tmp_path, post_openapi=post)
    client.game_id_checkpoint = checkpoint

    assert await client._clear_stale_game() is True
    assert checkpoint.load() == ""


async def test_clear_stale_game_without_checkpoint_is_noop(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    assert await client._clear_stale_game() is False


# ---------------- 应用心跳失败登记 ----------------


async def test_send_app_heartbeat_without_game_id_skips() -> None:
    client = BiliWebSocketClient("c", 1, "ak", "sk", _DEAD_HOST)
    await client._send_app_heartbeat()  # 无 game_id 直接返回，不发起请求


async def test_send_app_heartbeat_http_error_records_failure(tmp_path: Path) -> None:
    client = make_client(tmp_path, api_host=_DEAD_HOST)
    client.game_id = "game-1"

    await client._send_app_heartbeat()

    assert client._app_hb_fail_streak == 1  # noqa: SLF001 - 失败串无公有观察点


async def test_send_app_heartbeat_recovery_resets_streak(tmp_path: Path) -> None:
    """前 3 次心跳失败（真实登记）后恢复成功：失败串复位为 0。"""
    attempts: List[int] = []

    def fail_then_recover_post(*, url: str, headers: dict, body: str, timeout: int) -> _FakeResponse:
        attempts.append(1)
        if len(attempts) <= 3:
            return _FakeResponse({"code": 500, "message": "服务器忙"})
        return _FakeResponse({"code": 0, "message": "0"})

    client = make_client(tmp_path, post_openapi=fail_then_recover_post)
    client.game_id = "game-1"

    for _ in range(3):
        await client._send_app_heartbeat()
    assert client._app_hb_fail_streak == 3  # noqa: SLF001 - 失败串无公有观察点

    await client._send_app_heartbeat()

    assert client._app_hb_fail_streak == 0  # noqa: SLF001 - 失败串无公有观察点
    assert len(attempts) == 4


def test_is_session_expired_variants() -> None:
    assert _is_session_expired({"code": 7003}) is True
    assert _is_session_expired({"code": 0, "message": "心跳过期"}) is True
    assert _is_session_expired({"code": 1, "message": "GameId 错误"}) is True
    assert _is_session_expired({"code": 1, "message": "其他错误"}) is False
    assert _is_session_expired({}) is False


async def test_notify_start_error_without_callback_is_noop() -> None:
    client = BiliWebSocketClient("c", 1, "ak", "sk", _DEAD_HOST, start_error_callback=None)
    await client._notify_start_error("启动失败")  # 无回调不外溢
