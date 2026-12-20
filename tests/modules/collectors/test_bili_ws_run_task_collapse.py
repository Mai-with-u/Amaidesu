"""B 站弹幕客户端 run() 任务收拢语义测试

覆盖任务组等待的三条路径（物理连接断开必须能走到重连）：
- 接收循环退出而应用心跳健康 → 立即收拢其余任务，进入既有重连路径
- 应用心跳单独正常退出（暂态失败）→ 不触发重连，继续等接收/WS 心跳
- 应用心跳抛 AppSessionExpiredError（会话级失效）→ 仍走既有 end → 重连路径
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import cast, Any, Callable, List, Optional

import pytest

from src.modules.collectors.bilibili.official.client.game_checkpoint import GameIdCheckpoint
from src.modules.collectors.bilibili.official.client.websocket_client import (
    AppSessionExpiredError,
    BiliWebSocketClient,
)


class _FakeResponse:
    """替代 requests.Response：只暴露 json() / raise_for_status()。"""

    def __init__(self, body: dict[str, Any]) -> None:
        self._body = body

    def json(self) -> dict[str, Any]:
        return self._body

    def raise_for_status(self) -> None:
        return None


class _FakeWebSocket:
    """替代 websockets 连接：recv 可注入行为，send/close 记录调用。"""

    def __init__(self, recv_exception: Optional[Exception] = None) -> None:
        self._recv_exception = recv_exception
        self.closed = False

    async def recv(self) -> bytes:
        if self._recv_exception is not None:
            raise self._recv_exception
        await asyncio.sleep(3600)
        return b""

    async def send(self, data: bytes) -> None:
        return None

    async def close(self) -> None:
        self.closed = True


def _make_client(
    checkpoint_path: Path, post_openapi: Optional[Callable[..., _FakeResponse]] = None
) -> BiliWebSocketClient:
    """构造客户端；openapi HTTP 传输经构造器接缝注入，不经真实网络。"""
    client = BiliWebSocketClient(
        id_code="test-code",
        app_id=123,
        access_key="ak",
        access_key_secret="sk",
        api_host="https://mock.biliapi.test",
        game_id_checkpoint=GameIdCheckpoint(path=checkpoint_path),
        post_openapi=cast(Any, post_openapi),
    )
    client.game_id = "game-run-1"  # 无 game_id 时 end/心跳直接跳过，测试前置一个
    return client


def _ok_post() -> Callable[..., _FakeResponse]:
    """end / 应用心跳等 HTTP 调用一律返回成功的传输替身。"""

    def fake_post(*, url: str, headers: dict[str, str], body: str, timeout: int) -> _FakeResponse:
        return _FakeResponse({"code": 0, "message": "0"})

    return fake_post


def _install_reconnect_recorder(client: BiliWebSocketClient, calls: List[int]) -> None:
    """记录重连等待的调用次数，并把 is_started 关掉以结束 run() 循环。"""

    async def fake_reconnect_delay(attempt: int, backoff: Any) -> None:
        calls.append(attempt)
        client.is_started = False

    client._reconnect_delay = fake_reconnect_delay  # type: ignore[method-assign]


def _install_single_connect(client: BiliWebSocketClient, websocket: _FakeWebSocket) -> None:
    """首次连接返回注入的假连接，之后返回 None（模拟重连尝试失败即止）。"""
    state = {"index": 0}

    async def fake_connect() -> Optional[_FakeWebSocket]:
        index = state["index"]
        state["index"] += 1
        return websocket if index == 0 else None

    client._connect = fake_connect  # type: ignore[method-assign]


async def test_recv_loop_exit_collapses_tasks_and_reconnects(tmp_path: Path) -> None:
    """接收循环退出（物理连接死）而应用心跳健康：收拢其余任务并进入重连。"""
    client = _make_client(tmp_path / "bili_game_id.json", post_openapi=_ok_post())
    reconnect_calls: List[int] = []
    _install_reconnect_recorder(client, reconnect_calls)

    websocket = _FakeWebSocket(recv_exception=RuntimeError("连接已断"))
    _install_single_connect(client, websocket)

    await asyncio.wait_for(client.run(lambda data: None), timeout=8)

    assert reconnect_calls == [1], "接收循环退出后必须走到重连等待"
    assert websocket.closed, "收拢时旧连接必须被 _cleanup 关闭"


async def test_app_heartbeat_alone_exit_does_not_reconnect(tmp_path: Path) -> None:
    """应用心跳暂态失败单独退出：不触发重连，run() 继续等接收/WS 心跳。"""
    client = _make_client(tmp_path / "bili_game_id.json", post_openapi=_ok_post())
    reconnect_calls: List[int] = []
    _install_reconnect_recorder(client, reconnect_calls)

    websocket = _FakeWebSocket()
    _install_single_connect(client, websocket)

    async def fake_app_heartbeat_loop() -> None:
        return None  # 模拟暂态失败 break 后的正常退出

    client._app_heartbeat_loop = fake_app_heartbeat_loop  # type: ignore[method-assign]

    async def fake_blocking_loop(*args: Any) -> None:
        while client.is_started:
            await asyncio.sleep(0.01)

    client._recv_loop = fake_blocking_loop  # type: ignore[method-assign]
    client._heartbeat_loop = fake_blocking_loop  # type: ignore[method-assign]

    run_task = asyncio.create_task(client.run(lambda data: None))
    try:
        # 0.3 秒内 run 未自行结束（还在等接收/心跳）即未触发重连收拢
        await asyncio.wait_for(run_task, timeout=0.3)
        pytest.fail("run() 在应用心跳单独退出后不应主动结束等待")
    except asyncio.TimeoutError:
        pass
    finally:
        run_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run_task

    assert reconnect_calls == [], "应用心跳单独正常退出不得触发重连"


async def test_app_session_expired_still_triggers_reconnect(tmp_path: Path) -> None:
    """应用心跳抛 AppSessionExpiredError：会话失效路径仍落重连。"""
    client = _make_client(tmp_path / "bili_game_id.json", post_openapi=_ok_post())
    reconnect_calls: List[int] = []
    _install_reconnect_recorder(client, reconnect_calls)

    websocket = _FakeWebSocket()
    _install_single_connect(client, websocket)

    async def fake_app_heartbeat_loop() -> None:
        raise AppSessionExpiredError("应用会话失效（code=7003 心跳过期）")

    client._app_heartbeat_loop = fake_app_heartbeat_loop  # type: ignore[method-assign]

    async def fake_blocking_loop(*args: Any) -> None:
        while client.is_started:
            await asyncio.sleep(0.01)

    client._recv_loop = fake_blocking_loop  # type: ignore[method-assign]
    client._heartbeat_loop = fake_blocking_loop  # type: ignore[method-assign]

    await asyncio.wait_for(client.run(lambda data: None), timeout=8)

    assert reconnect_calls == [1], "会话失效抛错必须走到既有重开（重连）路径"
    assert websocket.closed, "重开前旧连接必须被 _cleanup 关闭"
