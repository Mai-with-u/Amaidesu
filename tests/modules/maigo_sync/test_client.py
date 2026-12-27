"""MaiGO 协议端口测试：客户端包的方法签名须接得住桥接层按端口发起的每一种调用。"""

from __future__ import annotations

import inspect

import pytest

from src.modules.maigo_sync import HttpMaiGOClient, MaiGOClient

_PORT_METHODS = sorted(
    name for name, member in vars(MaiGOClient).items() if inspect.isfunction(member) and not name.startswith("_")
)


@pytest.mark.parametrize("name", _PORT_METHODS)
def test_client_package_accepts_port_calls(name: str) -> None:
    """端口声明的参数在客户端包里同名、同传法、同默认值；升级客户端包后不一致会在这里失败。"""
    port = inspect.signature(getattr(MaiGOClient, name)).parameters
    actual = inspect.signature(getattr(HttpMaiGOClient, name)).parameters
    for param_name, param in port.items():
        assert param_name in actual, f"{name} 缺少参数 {param_name}"
        assert actual[param_name].kind == param.kind
        assert actual[param_name].default == param.default


def test_client_package_satisfies_port() -> None:
    """客户端包的实例满足协议端口，含只读属性。"""
    client = HttpMaiGOClient(base_url="http://maigo.local/", token="tok", timeout_ms=2_000)

    assert isinstance(client, MaiGOClient)
    assert client.base_url == "http://maigo.local"
    assert client.timeout_ms == 2_000
