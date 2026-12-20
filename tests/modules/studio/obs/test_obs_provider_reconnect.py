"""OBSProvider.connect / disconnect / supports_reconnect 单测。

连接走生产 ``connect``/``setup`` 路径，底层 ``ObsClient`` 构造经模块级替换为
脚本化替身（不发真实 WebSocket 请求）——验证：
- connect 走真实 ``_connect_obs``，透传底层连接成败
- disconnect 仅关 obs_connection，**不动** _has_started（保持 setup 语义）
- supports_reconnect 因覆写 connect → True
"""

from __future__ import annotations

from typing import Any, Optional
from unittest.mock import MagicMock

import pytest

from src.modules.studio.obs import obs_client
from src.modules.studio.obs import obs_provider as obs_mod


class _ScriptedObsClientFactory:
    """ObsClient 构造替身：前 ``fail_times`` 次构造即抛连接类异常，之后成功。"""

    def __init__(self, fail_times: int = 0) -> None:
        self.fail_times = fail_times
        self.calls = 0

    def __call__(self, **_kwargs: Any) -> MagicMock:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise ConnectionResetError("连接被重置")
        client = MagicMock()
        client.disconnect = MagicMock()
        return client


def _make_obs_provider(
    monkeypatch: pytest.MonkeyPatch, client_factory: Optional[_ScriptedObsClientFactory] = None
) -> "obs_mod.OBSProvider":
    """构造 Provider：底层 ObsClient 构造经模块级替换为替身（缺省恒成功）。"""
    monkeypatch.setattr(obs_client, "ObsClient", client_factory or MagicMock())
    return obs_mod.OBSProvider(
        config={
            "type": "obs_control",
            "host": "127.0.0.1",
            "port": 4455,
            "password": "",
            "text_source_name": "text",
            "typewriter_enabled": False,
            "typewriter_speed": 0.1,
            "typewriter_delay": 0.5,
            "test_on_connect": False,
            "expose_llm_tools": True,
        },
        event_bus=None,
    )


# supports_reconnect


def test_obs_supports_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    """OBSProvider 覆写 connect → supports_reconnect=True。"""
    provider = _make_obs_provider(monkeypatch)
    assert provider.supports_reconnect is True


# connect


async def test_obs_connect_delegates_to_internal(monkeypatch: pytest.MonkeyPatch) -> None:
    """connect 委托 _connect_obs：成功时返回 True，底层客户端恰好构造一次。"""
    factory = _ScriptedObsClientFactory()
    provider = _make_obs_provider(monkeypatch, factory)
    assert await provider.connect() is True
    assert factory.calls == 1


async def test_obs_connect_returns_false_on_internal_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """_connect_obs 失败（握手抛连接类异常）→ connect 同步返回 False。"""
    provider = _make_obs_provider(monkeypatch, _ScriptedObsClientFactory(fail_times=1))
    assert await provider.connect() is False


async def test_obs_connect_does_not_reset_has_started(monkeypatch: pytest.MonkeyPatch) -> None:
    """connect 不重置 _has_started（手动连接是 setup 内的刷新动作）。"""
    provider = _make_obs_provider(monkeypatch, _ScriptedObsClientFactory())
    await provider.setup()  # 经生产装配路径进入"已启动"态
    await provider.connect()
    assert provider._has_started is True  # noqa: SLF001 - _has_started 无公有观察点


# disconnect


async def test_obs_disconnect_closes_connection_and_keeps_has_started(monkeypatch: pytest.MonkeyPatch) -> None:
    """disconnect 关闭 obs_connection + 清连接标志（_connected=False），**不重置** _has_started。"""
    provider = _make_obs_provider(monkeypatch, _ScriptedObsClientFactory())
    await provider.setup()
    conn = provider.obs_connection

    assert await provider.disconnect() is True
    assert conn is not None
    conn.disconnect.assert_called_once()  # type: ignore[union-attr]
    assert provider.obs_connection is None
    assert provider._connected is False
    assert provider._has_started is True  # 关键：不重置  # noqa: SLF001 - _has_started 无公有观察点


async def test_obs_disconnect_handles_no_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    """disconnect：obs_connection 为 None 时安全返回 True。"""
    provider = _make_obs_provider(monkeypatch)
    provider.obs_connection = None
    assert await provider.disconnect() is True


async def test_obs_disconnect_swallows_close_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    """disconnect：obs_connection.disconnect 抛异常时也置本地句柄清空。"""
    provider = _make_obs_provider(monkeypatch)
    conn = MagicMock()
    conn.disconnect = MagicMock(side_effect=RuntimeError("boom"))
    provider.obs_connection = conn
    provider.mark_connected()

    assert await provider.disconnect() is True
    assert provider.obs_connection is None
    assert provider._connected is False


# reconnect 默认组合


async def test_obs_reconnect_default_compose(monkeypatch: pytest.MonkeyPatch) -> None:
    """reconnect 默认组合：先 disconnect 后 connect，透传 connect bool。"""
    factory = _ScriptedObsClientFactory()
    provider = _make_obs_provider(monkeypatch, factory)
    await provider.setup()
    conn = provider.obs_connection

    assert await provider.reconnect() is True
    assert conn is not None
    conn.disconnect.assert_called_once()  # type: ignore[union-attr]
    assert factory.calls == 2  # 断开后经 _connect_obs 重新构造底层客户端
