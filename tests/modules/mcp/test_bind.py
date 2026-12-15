"""bind_mcp_tools 装配入口（报告结构、单 server 隔离、同名工具不冲突、disabled 跳过）与 MCP 配置校验"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest
from pydantic import ValidationError

from src.modules.mcp import bind_mcp_tools, close_mcp_providers
from src.modules.mcp.config import McpExternalConfig, McpServerConfig
from src.modules.tools.models import ToolInvocation
from src.modules.tools.registry import ToolRegistry
from tests.modules.mcp.fakes import AnyConfig, FakeMcpClient, FakeTool


class PresetClients:
    """按 server 名登记替身客户端：未预置的名字默认暴露一个 ping 工具。"""

    def __init__(self) -> None:
        self._clients: Dict[str, FakeMcpClient] = {}
        self.requested: List[str] = []

    def preset(self, name: str, *, tools: Optional[List[FakeTool]] = None, connect_ok: bool = True) -> FakeMcpClient:
        """bind 之前预置替身客户端，装配时按 server 名取用。"""
        client = FakeMcpClient(name=name, config=AnyConfig())
        client.set_tools(list(tools) if tools else [])
        if not connect_ok:
            client.set_connected(False)
        self._clients[name] = client
        return client

    def factory(self, name: str, config: Any) -> FakeMcpClient:
        """bind_mcp_tools 的 client_factory 接缝入参：按 server 名取预置替身。"""
        self.requested.append(name)
        client = self._clients.get(name)
        if client is None:
            client = self.preset(name, tools=[FakeTool("ping")])
        return client


@pytest.fixture
def clients() -> PresetClients:
    """装配替身登记记录：经 bind_mcp_tools 的 client_factory 参数注入，不替换模块属性。"""
    return PresetClients()


def _servers(**enabled_by_name: bool) -> dict:
    return {
        "servers": {
            name: {"enabled": enabled, "transport": "http", "url": f"http://127.0.0.1:{i + 1}/mcp"}
            for i, (name, enabled) in enumerate(enabled_by_name.items())
        }
    }


async def test_servers_bind_independently_with_report_and_derived_full_names(clients: PresetClients) -> None:
    clients.preset("serverA", tools=[FakeTool("perceive"), FakeTool("execute")])
    clients.preset("broken", tools=[FakeTool("perceive")], connect_ok=False)
    registry = ToolRegistry()
    report = await bind_mcp_tools(
        registry, _servers(serverA=True, broken=True, other=True, off=False), client_factory=clients.factory
    )

    assert report["serverA"]["ok"] is True and report["serverA"]["tools"] == 2
    assert report["other"]["ok"] is True and report["other"]["tools"] == 1
    assert (
        report["broken"]["ok"] is False and report["broken"]["tools"] == 0 and "连接失败" in report["broken"]["error"]
    )
    assert report["broken"]["degraded"] is True and report["serverA"]["degraded"] is False
    assert "off" not in report  # disabled 不装配也不报告
    assert {s.full_name for s in registry.list_tools()} == {
        "serverA_perceive",
        "serverA_execute",
        "other_ping",
    }  # 单个失败不影响其它
    # 连不上的 server 占位登记并起后台重试；连上的不起
    providers = {p.name: p for p in registry._providers}
    assert set(providers) == {"serverA", "broken", "other"}
    assert providers["broken"].recovering and not providers["serverA"].recovering


async def test_same_raw_tool_name_on_two_servers_does_not_collide(clients: PresetClients) -> None:
    clients.preset("first", tools=[FakeTool("ping")])
    clients.preset("second", tools=[FakeTool("ping")])
    registry = ToolRegistry()
    report = await bind_mcp_tools(registry, _servers(first=True, second=True), client_factory=clients.factory)
    assert report["first"]["ok"] and report["second"]["ok"]
    assert {s.full_name for s in registry.list_tools()} == {"first_ping", "second_ping"}  # 全名带各自 provider 前缀


async def test_late_server_tools_are_registered_without_restart(clients: PresetClients) -> None:
    """server 晚于本进程启动：先 0 工具占位登记，连上后经连接态回调补注册，主播随即可见。"""
    late = clients.preset("late", connect_ok=False)
    registry = ToolRegistry()
    report = await bind_mcp_tools(registry, _servers(late=True), client_factory=clients.factory)
    try:
        assert report["late"]["degraded"] is True and registry.list_tools(for_agent="streamer") == []
        prov = next(p for p in registry._providers if p.name == "late")
        assert prov.recovering

        # 模拟 server 上线后的一轮恢复（真实恢复循环按 5s 起步退避，同一出口）
        late.set_tools([FakeTool("read_group"), FakeTool("send_group")])
        late.next_connect_result = True
        assert await prov.setup() == 2
        assert {s.full_name for s in registry.list_tools(for_agent="streamer")} == {
            "late_read_group",
            "late_send_group",
        }
        result = await registry.invoke(ToolInvocation(tool_name="late_send_group", arguments={"text": "hi"}))
        assert result.success and late.called == [{"name": "send_group", "arguments": {"text": "hi"}}]
    finally:
        await close_mcp_providers(registry)
    assert not prov.recovering  # 停机时恢复循环随连接一并取消


async def test_empty_config_binds_nothing(clients) -> None:
    registry = ToolRegistry()
    assert await bind_mcp_tools(registry, None) == {} and len(registry) == 0


async def test_reserved_server_names_are_skipped_without_affecting_other_servers(clients: PresetClients) -> None:
    """命中保留集合的 MCP server 在全局装配阶段跳过，不建连也不注册；其他 server 正常装配。"""
    clients.preset("maicraft", tools=[FakeTool("observe")])
    clients.preset("qq", tools=[FakeTool("send")])
    registry = ToolRegistry()

    report = await bind_mcp_tools(
        registry,
        _servers(maicraft=True, qq=True),
        client_factory=clients.factory,
        reserved_server_names={"maicraft"},
    )

    assert "maicraft" not in report
    assert report["qq"]["ok"] is True and report["qq"]["tools"] == 1
    assert {s.full_name for s in registry.list_tools()} == {"qq_send"}
    assert "maicraft" not in clients.requested
    assert "maicraft" not in {p.name for p in registry.providers()}
    assert "qq" in clients.requested


def test_server_config_validation() -> None:
    http = McpServerConfig(transport="http", url="http://127.0.0.1:8766/mcp")
    assert http.url == "http://127.0.0.1:8766/mcp" and http.enabled is True
    stdio = McpServerConfig(transport="stdio", command="npx", args=["-y", "server"])
    assert (stdio.transport, stdio.command) == ("stdio", "npx")
    assert http.timeout_seconds >= 1.0 and http.request_timeout_ms == 90_000  # 默认请求期限容纳主动等待

    for bad in (
        {"transport": "http", "url": "127.0.0.1:8766"},  # url 缺协议
        {"transport": "http", "url": "http://x/mcp", "unknown_key": 1},  # extra=forbid
        {"request_timeout_ms": 0},
    ):
        with pytest.raises(ValidationError):
            McpServerConfig(**bad)


def test_external_config_parsing_is_tolerant() -> None:
    cfg = McpExternalConfig.parse_extra(
        {
            "servers": {
                "serverA": {"transport": "http", "url": "http://127.0.0.1:8766/mcp"},
                "off": {"enabled": False, "url": "http://b/mcp"},
                "bad_server": {"transport": "stdio", "command": "npx", "args": ["-y", "mcp"]},
            },
            "future_key": 1,  # extra=allow：未知键不抛，为未来扩展容错
        }
    )
    assert len(cfg.servers) == 3 and cfg.enabled_servers() == ["serverA", "bad_server"]
    assert McpExternalConfig.parse_extra(None).servers == {} and McpExternalConfig.parse_extra("garbage").servers == {}
    assert McpExternalConfig.parse_extra({}).enabled_servers() == []
