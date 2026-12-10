"""McpToolProvider：工具缓存与调用转发、连接/重连、健康转发、适配器声明（任务查询与资源订阅）、业务拒绝不熔断"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from src.modules.events.event_bus import EventBus
from src.modules.events.payloads.tool_result import ToolResultPayload
from src.modules.mcp.client import McpClient
from src.modules.mcp.provider import McpToolProvider
from src.modules.mcp.requests import McpRequestTimeout
from src.modules.tools import ToolInvocation, ToolRegistry, ToolSpec
from tests.modules.mcp.fakes import (
    AnyConfig,
    FakeMcpClient,
    FakeResult,
    FakeTool,
    recording_client_factory,
    scripted_client_factory,
)


def _provider(
    server: str = "serverA", provider: Optional[str] = None, **extra: Any
) -> tuple[FakeMcpClient, McpToolProvider]:
    client = FakeMcpClient(name=server, config=AnyConfig())
    return client, McpToolProvider(client=client, server_name=server, provider=provider, **extra)


async def test_setup_caches_specs_with_raw_names_and_derived_full_names() -> None:
    client, prov = _provider()
    client.set_tools([FakeTool("perceive", "观察"), FakeTool("execute", "执行", input_schema={"type": "object"})])
    assert await prov.setup() == 2
    specs = list(prov.list_tools())
    assert [s.name for s in specs] == ["perceive", "execute"]  # 声明名 = server 原始名
    assert [s.full_name for s in specs] == ["serverA_perceive", "serverA_execute"]  # 全名派生 <provider>_<原始名>
    assert specs[0].provider == "serverA" and specs[1].parameters_schema == {"type": "object"}
    assert prov.name == "serverA"

    broken_client, broken = _provider()
    broken_client.set_connected(False)
    assert await broken.setup() == 0 and list(broken.list_tools()) == []  # 连不上：降级为 0 工具

    overridden_client, overridden = _provider(provider="game")
    overridden_client.set_tools([FakeTool("perceive", "观察")])
    await overridden.setup()
    assert overridden.name == "game" and list(overridden.list_tools())[0].full_name == "game_perceive"


async def test_invoke_calls_server_with_raw_name_and_fails_softly() -> None:
    client, prov = _provider()
    client.set_tools([FakeTool("perceive", "观察"), FakeTool("maicraft_task", "")])  # server 原名自带前缀的回归形态
    assert (
        await prov.invoke(ToolInvocation(tool_name="serverA_perceive"))
    ).success is False  # 未 setup：不属于本 Provider
    await prov.setup()

    result = await prov.invoke(ToolInvocation(tool_name="serverA_perceive", arguments={"view": "situation"}))
    assert result.success is True and result.structured_content == {"raw": "perceive"}
    await prov.invoke(ToolInvocation(tool_name="serverA_maicraft_task"))
    assert client.called == [
        {"name": "perceive", "arguments": {"view": "situation"}},
        {"name": "maicraft_task", "arguments": {}},  # 声明名原样保留，不做前缀拼接/解析
    ]

    unknown = await prov.invoke(ToolInvocation(tool_name="serverA_nonexistent"))
    assert unknown.success is False and "不属于" in unknown.error_message and len(client.called) == 2

    client.set_connected(False)  # 模拟断连 → call_tool 返回 None
    dropped = await prov.invoke(ToolInvocation(tool_name="serverA_perceive"))
    assert dropped.success is False and "失败" in dropped.error_message


async def test_connect_disconnect_and_reconnect_delegate_to_client() -> None:
    client, prov = _provider()
    assert prov.supports_reconnect is True
    assert await prov.connect() is True and client.connect_calls == 0  # 已连接短路，不穿透

    client.set_connected(False)
    client.next_connect_result = True
    assert await prov.connect() is True and client.connect_calls == 1
    client.set_connected(False)
    client.next_connect_result = False
    assert await prov.connect() is False  # 底层失败透传

    assert await prov.disconnect() is True and await prov.disconnect() is True  # 幂等，每次都委托 close
    assert client.close_calls == 2


async def test_reconnect_rebuilds_channel_resyncs_specs_and_notifies() -> None:
    client, prov = _provider()
    client.set_tools([FakeTool("t1"), FakeTool("t2")])
    client.next_connect_result = True
    fired: List[bool] = []
    prov.on_connection_changed = fired.append
    assert await prov.reconnect() is True
    assert (client.close_calls, client.connect_calls) == (1, 1)
    # 重拉清单后统一通知绑定处：断开半步摘除（False）→ 连上补注册（True）
    assert [s.name for s in prov.list_tools()] == ["t1", "t2"] and fired == [False, True]

    failing_client, failing = _provider()
    failing_client.set_connected(False)
    failing_client.next_connect_result = False
    assert await failing.reconnect() is False  # 连不上：不拉清单

    empty_client, empty = _provider()
    empty_client.set_connected(False)
    empty_client.next_connect_result = True
    assert await empty.reconnect() is False and empty.list_tools() == []  # 连上但无工具：视为重连未成


async def test_health_check_forwards_to_client_probe() -> None:
    class StubClient:
        def __init__(self, result: bool) -> None:
            self.result = result
            self.probe_calls = 0

        async def probe(self) -> bool:
            self.probe_calls += 1
            return self.result

    for result in (True, False):
        stub = StubClient(result)
        prov = McpToolProvider(client=stub, server_name="serverA")  # type: ignore[arg-type]
        assert await prov.health_check() is result and stub.probe_calls == 1


# 适配器声明：任务查询与资源订阅


class AdapterFakeClient(FakeMcpClient):
    """可记录订阅/退订、返回可配结构化结果的替身。"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.subscribed: List[str] = []
        self.unsubscribed: List[str] = []
        self.callbacks: List[Any] = []
        self.structured: Any = {"state": "running", "task_id": "t1"}

    async def call_tool(self, tool_name: str, arguments: Dict[str, Any]) -> Any:
        self.called.append({"name": tool_name, "arguments": arguments})
        return FakeResult(content=[], structured=self.structured)

    async def subscribe_resource(self, uri: str, callback: Any) -> Any:
        self.subscribed.append(uri)
        self.callbacks.append(callback)

        async def unsubscribe() -> None:
            self.unsubscribed.append(uri)

        return unsubscribe


async def _adapter_provider() -> tuple[AdapterFakeClient, McpToolProvider]:
    client = AdapterFakeClient(name="maicraft", config=AnyConfig())
    prov = McpToolProvider(client=client, server_name="maicraft", provider="maicraft")
    client.set_tools([FakeTool("task", "任务"), FakeTool("perceive", "观察")])
    await prov.setup()
    return client, prov


async def test_public_declarations_after_setup_drive_the_adapters() -> None:
    """绑定处只有在 setup 拉到工具清单后才认得全名，所以适配器字段必须支持"构造后按公开名赋值"。
    曾经字段私有、绑定处赋公开名，两边不同名 → 查询恒返回 None、订阅恒不建立且不报错，只有真实 provider 能拦住。"""
    client, prov = await _adapter_provider()
    prov.task_query_tool = "maicraft_task"
    prov.task_status_map = {"running": "running"}
    prov.attention_uri = "maicraft://attention"
    prov.attention_read_tool = "maicraft_perceive"
    prov.attention_read_arguments = {"view": "attention"}

    snapshot = await prov.query_task("t1")
    assert snapshot is not None and snapshot["status"] == "running"  # 必须真的调用 server 侧工具
    assert client.called[-1] == {"name": "task", "arguments": {"action": "get", "task_id": "t1"}}

    assert await prov.read_attention(stream_id="s-1", after_cursor=3, limit=5) == client.structured
    assert client.called[-1]["arguments"] == {
        "view": "attention",
        "after_cursor": 3,
        "limit": 5,
        "wait_ms": 0,
        "stream_id": "s-1",
    }

    assert prov.subscribe_task_notifications(lambda task_id: None) is not None
    await asyncio.sleep(0)
    assert client.subscribed == ["maicraft://attention"]


async def test_notifications_fan_out_and_only_last_unsubscribe_drops_the_resource() -> None:
    client, prov = await _adapter_provider()
    prov.attention_uri = "maicraft://attention"
    first: List[str] = []
    second: List[str] = []
    drop_first = prov.subscribe_task_notifications(first.append)
    drop_second = prov.subscribe_task_notifications(second.append)
    await asyncio.sleep(0)
    assert client.subscribed == ["maicraft://attention"]  # 多个订阅方共用一条资源订阅

    for callback in client.callbacks:
        callback("maicraft://attention")
    assert first == [""] and second == [""]

    assert drop_first is not None and drop_second is not None
    drop_first()
    for callback in client.callbacks:
        callback("maicraft://attention")
    assert first == [""] and second == ["", ""] and client.unsubscribed == []  # 还有订阅方时不断开

    drop_second()
    await asyncio.sleep(0)
    assert client.unsubscribed == ["maicraft://attention"]


async def test_read_attention_without_declaration_never_guesses_a_tool() -> None:
    client, prov = await _adapter_provider()
    assert await prov.read_attention() is None and client.called == []


# 业务拒绝不熔断，传输故障仍熔断


@pytest.mark.parametrize("as_exception", [True, False])
async def test_business_rejections_keep_tool_available_and_emit_errors(as_exception: bool) -> None:
    from fastmcp.exceptions import ToolError  # 可选依赖，只在需要模拟业务异常时加载

    async def call_tool(tool_name: str, arguments: dict[str, Any]) -> Any:
        if arguments.get("valid"):
            return SimpleNamespace(is_error=False, content=[], structured_content={"value": 1})
        if as_exception:
            raise ToolError('{"error":{"code":"invalid_arguments","message":"choose a valid field"}}')
        return SimpleNamespace(
            is_error=True,
            content=[{"type": "text", "text": "choose a valid field"}],
            structured_content={"error": {"code": "invalid_arguments"}},
        )

    client = McpClient(
        name="reference",
        config=AnyConfig(),
        transport_factory=lambda: None,  # 替身不读 transport
        client_factory=scripted_client_factory(call_tool),
    )
    assert await client.connect() is True  # 经公开路径建立连接，不手撕内部状态
    provider = McpToolProvider(
        client=client,
        server_name="reference",
        specs=[ToolSpec(name="read", description="", provider="reference")],  # 构造接缝注入缓存清单
    )
    provider.mark_connected()  # 连接态语义：登记的 specs 只有在已连接态才对外可见
    bus = EventBus(enable_stats=False)
    events: list[ToolResultPayload] = []
    delivered = asyncio.Event()

    async def observe(name: str, payload: ToolResultPayload, source: str) -> None:
        events.append(payload)
        if len(events) == 5:
            delivered.set()

    bus.on("tool.result.#", observe, ToolResultPayload)
    registry = ToolRegistry(event_bus=bus, failure_threshold=3)
    registry.register_provider(provider)
    try:
        for _ in range(4):  # 业务拒绝留给调用者纠正，次数超过熔断阈值也不能让健康工具从名单消失
            result = await registry.invoke(ToolInvocation(tool_name="reference_read"))
            assert not result.success and "choose a valid field" in result.error_message
            assert not registry.is_tripped("reference_read")
        assert client.connected and any(t.full_name == "reference_read" for t in registry.list_tools())
        assert (await registry.invoke(ToolInvocation(tool_name="reference_read", arguments={"valid": True}))).success
        await asyncio.wait_for(delivered.wait(), timeout=1)
        assert [e.status for e in events] == ["error"] * 4 + ["success"]  # 免熔断不能把请求失败伪装成成功
    finally:
        await bus.cleanup()


async def test_transport_failures_degrade_and_remove_tool_from_registry() -> None:
    """传输故障：invoke 出口就地降级——工具从注册表摘除并转入后台恢复循环，由恢复链路替代旧熔断路径。"""
    client = McpClient(
        name="reference",
        config=AnyConfig(),
        transport_factory=lambda: None,  # 替身不读 transport
        client_factory=recording_client_factory([]),  # 替身 call_tool 恒抛传输错误
    )
    provider = McpToolProvider(
        client=client,
        server_name="reference",
        specs=[ToolSpec(name="read", description="", provider="reference")],  # 构造接缝注入缓存清单
    )
    provider.mark_connected()  # 连接态语义：登记的 specs 只有在已连接态才对外可见
    registry = ToolRegistry(failure_threshold=3)
    registry.register_provider(provider)
    provider.on_connection_changed = lambda _connected: registry.refresh_provider_tools(provider)  # 绑定侧接线
    assert await client.connect() is True
    result = await registry.invoke(ToolInvocation(tool_name="reference_read"))
    assert not result.success and not client.connected
    assert not any(t.full_name == "reference_read" for t in registry.list_tools())  # 降级摘工具
    assert provider.recovering  # 后台恢复循环接管重试，失败不必累计到熔断
    await provider.close()


async def _wait_until(predicate: Any, timeout_s: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "等待超时"
        await asyncio.sleep(0.005)


async def test_recovery_retries_until_tools_arrive_then_reports_once() -> None:
    client, prov = _provider()
    client.set_connected(False)
    assert await prov.setup() == 0
    fired: List[bool] = []
    prov.on_connection_changed = fired.append

    prov.start_recovery(base_delay_ms=1, cap_delay_ms=2)
    prov.start_recovery(base_delay_ms=1, cap_delay_ms=2)  # 幂等：不会起第二个循环
    await _wait_until(lambda: client.connect_calls >= 3)
    assert prov.recovering and fired == []

    client.set_tools([FakeTool("read_group", "读群")])
    client.next_connect_result = True
    await _wait_until(lambda: not prov.recovering)
    assert fired == [True] and [s.full_name for s in prov.list_tools()] == ["serverA_read_group"]


async def test_recovery_stops_quietly_when_reconnected_elsewhere() -> None:
    client, prov = _provider()
    client.set_connected(False)
    await prov.setup()
    prov.start_recovery(base_delay_ms=20, cap_delay_ms=20)
    client.set_tools([FakeTool("read_group", "读群")])
    client.next_connect_result = True
    assert await prov.reconnect() is True  # 面板手动重连先一步恢复
    calls = client.connect_calls
    await _wait_until(lambda: not prov.recovering)
    assert client.connect_calls == calls  # 循环发现已恢复就退出，不再重连


async def test_close_cancels_recovery_loop() -> None:
    client, prov = _provider()
    client.set_connected(False)
    await prov.setup()
    prov.start_recovery(base_delay_ms=1, cap_delay_ms=2)
    await _wait_until(lambda: client.connect_calls >= 2)
    await prov.close()
    assert not prov.recovering and client.close_calls == 1
    calls = client.connect_calls
    await asyncio.sleep(0.02)
    assert client.connect_calls == calls


async def test_setup_failure_logs_cache_clearing(loguru_capture: Any) -> None:
    """连接失败路径：工具缓存被清空必须有 INFO 日志（2026-11-05 事故 specs 清空全程无日志）。"""
    client, prov = _provider()
    client.set_connected(False)
    client.next_connect_result = False
    assert await prov.setup() == 0 and not prov.recovering  # 降级为 0 工具，缓存清空
    info = [r for r in loguru_capture.records if r["level"] == "INFO" and "工具缓存已清空" in r["message"]]
    assert info and "连接失败" in info[0]["message"]


async def test_reconnect_with_empty_toolset_restarts_recovery() -> None:
    """首次恢复成功后循环退出；此后断连且清单拉空，恢复循环应重新拉起。"""
    client, prov = _provider(recover_base_delay_ms=1, recover_cap_delay_ms=2)
    client.set_connected(False)
    await prov.setup()  # 首次降级（specs 空），恢复循环由装配处拉起
    client.set_tools([FakeTool("read_group", "读群")])
    client.next_connect_result = True
    assert await prov.reconnect() is True  # 手动重连恢复，specs 缓存换血成功

    client.set_tools([])  # 再次断连：连接成功但 server 未暴露工具
    client.next_connect_result = True
    assert await prov.reconnect() is False
    assert prov.recovering  # 清单拉空分支的断连路径已重新拉起后台恢复循环
    client.set_tools([FakeTool("read_group", "读群")])
    client.next_connect_result = True
    await _wait_until(lambda: not prov.recovering)  # 工具回来了，循环自行收尾
    assert [s.full_name for s in prov.list_tools()] == ["serverA_read_group"]


async def test_mark_disconnected_with_empty_specs_never_duplicates_recovery_loop() -> None:
    """specs 为空时断连拉起恢复循环；循环已在跑则不重复启动（恢复成功只回调一次）。"""
    client, prov = _provider(recover_base_delay_ms=1, recover_cap_delay_ms=2)
    client.set_connected(False)
    await prov.setup()  # specs 空
    fired: List[bool] = []
    prov.on_connection_changed = fired.append
    prov.mark_disconnected()  # 拉起恢复循环
    prov.mark_disconnected()  # 再次断连：幂等，不起第二个循环
    assert prov.recovering
    client.set_tools([FakeTool("read_group", "读群")])
    client.next_connect_result = True
    await _wait_until(lambda: not prov.recovering)
    assert [f for f in fired if f] == [True]  # 恢复成功只回调一次 True；两个循环的话会收到两次


async def test_mark_disconnected_with_specs_keeps_recovery_idle() -> None:
    """specs 缓存非空（手动重连的断开半步）不起恢复循环，交由重连后半步处置。"""
    client, prov = _provider()
    client.set_tools([FakeTool("read_group", "读群")])
    assert await prov.setup() == 1
    prov.mark_disconnected()
    await asyncio.sleep(0.02)
    assert not prov.recovering
    await prov.close()


# 调用时发现断连：invoke 出口就地降级（防"标志门 + 惰性重连"死锁）


class TimeoutFakeClient(FakeMcpClient):
    """call_tool 模拟请求超时：与 client._request 超时路径一致——先置断连再抛 McpRequestTimeout。"""

    async def call_tool(self, tool_name: str, arguments: Dict[str, Any], *, idempotent: bool = False) -> Any:
        del idempotent
        self.set_connected(False)
        raise McpRequestTimeout(request_id="r1", operation="tools/call", timeout_ms=1000, elapsed_ms=1001)


async def test_invoke_degrades_when_transport_dies_mid_call() -> None:
    """调用走完发现 client 已断连：就地摘工具、通知绑定侧并转入后台恢复循环；恢复成功回调 True。"""
    client, prov = _provider(recover_base_delay_ms=1, recover_cap_delay_ms=1)
    client.set_tools([FakeTool("perceive", "观察")])
    await prov.setup()
    fired: List[bool] = []
    prov.on_connection_changed = fired.append

    client.set_connected(False)  # 传输层静默死亡：call_tool 返回 None
    result = await prov.invoke(ToolInvocation(tool_name="serverA_perceive"))
    assert result.success is False and "失败" in result.error_message  # 返回形状不变，降级是副作用
    assert fired == [False] and prov.list_tools() == [] and prov.recovering

    await prov.invoke(ToolInvocation(tool_name="serverA_perceive"))  # specs 已空：早退，不重复触发回调
    assert fired == [False]

    # 端口恢复：后台循环沿既有链路换血并通知绑定侧
    client.set_connected(True)
    client.set_tools([FakeTool("read_group", "读群")])
    await _wait_until(lambda: not prov.recovering)
    assert fired == [False, True] and [s.full_name for s in prov.list_tools()] == ["serverA_read_group"]
    await prov.close()


async def test_invoke_timeout_degrades_when_client_marks_disconnected() -> None:
    """超时路径：_request 已把 client 置断连，invoke 出口同样就地降级，否则同型死锁。"""
    client = TimeoutFakeClient(name="serverA", config=AnyConfig())
    prov = McpToolProvider(client=client, server_name="serverA", recover_base_delay_ms=1, recover_cap_delay_ms=1)
    client.set_tools([FakeTool("perceive", "观察")])
    await prov.setup()
    fired: List[bool] = []
    prov.on_connection_changed = fired.append

    result = await prov.invoke(ToolInvocation(tool_name="serverA_perceive"))
    error = result.structured_content["error"]
    assert result.success is False and error["code"] == "mcp_request_timeout" and error["outcome_known"] is False
    assert fired == [False] and prov.list_tools() == [] and prov.recovering
    await prov.close()  # 收尾取消后台恢复循环，不留活任务
