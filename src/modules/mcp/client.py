"""MCP 客户端封装（基于 FastMCP）

职责：只做"通道"——按配置建立连接、拉取工具元数据、转发工具调用。
**不含任何具体 MCP server 的知识**（不硬编码工具名 / 能力名 / 资源名）。

- transport 选择：http（Streamable HTTP；MaiCraft 等远程服务）
  / stdio（子进程拉起，如 npx）
- 生命周期：``connect()`` 建立连接并预拉工具列表；``close()`` 关闭；
  ``call_tool()`` 转发调用并返回 mcp 原始结果（由 mapper 转换）
- 资源订阅（标准 MCP resources/subscribe）：``subscribe_resource(uri, callback)``
  登记"举旗"回调，server 推送资源更新通知时分发；活跃订阅集合持久于实例，
  重连成功后自动重发订阅请求（尽力而为）。通知只表达"资源变了"，内容
  核实由消费方负责（通知是提示，不是事实源）。

设计要点：
- FastMCP 的 ``Client`` 用 ``async with`` 上下文管理连接；本类内部持有
  client 实例，由 ``connect()`` / ``close()`` 显式开关（不用 with 语法，
  便于 Provider 长期持有并使用）。
- 连接超时 / 自动重连：FastMCP transport 层内建基础重试，本类只管理
  生命周期与工具缓存；更复杂的重连策略（退避/jitter）留给未来
  （v1 有参考实现，第一步保持精简）。
"""

from __future__ import annotations

import asyncio
import ssl
from functools import partial
from typing import Any, Awaitable, Callable, Dict, List, Optional

from src.modules.logging import get_logger
from src.modules.mcp.config import DEFAULT_REQUEST_TIMEOUT_MS, McpServerConfig
from src.modules.mcp.requests import McpRequestTimeout, bounded_request

logger = get_logger("McpClient")

# 资源更新通知回调（参数 = 资源 URI）。约定"举旗"级极简动作（set 事件/入队），
# 业务核实留在消费方自己的协程——本回调跑在 fastmcp 消息循环内。
ResourceUpdateCallback = Callable[[str], None]


# 传输对象 / fastmcp.Client 的构造函数签名：测试注入进程内替身、或换用
# 其他传输实现时经构造参数传入；缺省 None 时走本类的默认构造路径。
TransportFactory = Callable[[], Any]

# 共用的 SSL 上下文（见 shared_ssl_context）；进程内只建一次
_shared_ssl: Optional[ssl.SSLContext] = None
ClientFactory = Callable[..., Any]


# 最近一次连接失败特征串（server 名 → 特征串）：按 server 名跨实例共享。
# 长驻调用方（如事件流采集器）每轮重试会新建客户端实例，去重状态若挂在实例上，
# 实例一换就被当成"首次失败"，同因告警会持续刷屏；挂在 server 名上才贴合
# "同一个 server 因同一个原因连不上，warning 只该出现一次"的语义。
_last_connect_failures: Dict[str, str] = {}

# 服务端空闲会话回收 / 会话终止的明确错误特征（不区分大小写）
_SESSION_TERMINATED_MARKERS: tuple[str, ...] = (
    "session terminated",
    "unknown or expired mcp session",
    "session expired",
    "session not found",
)


def is_session_terminated_error(exc: BaseException) -> bool:
    """判断异常是否为 MCP 服务端明确回收/终止空闲会话导致的错误。

    排除本地超时（远端结果未知）与任务取消；沿异常链逐层检查消息与底层 JSON-RPC ErrorData，
    仅命中明确会话失效特征时返回 True，供幂等只读调用安全触发重连并重试 1 次。
    """
    if isinstance(exc, (McpRequestTimeout, asyncio.CancelledError)):
        return False
    current: Optional[BaseException] = exc
    visited: set[int] = set()
    for _ in range(6):
        if current is None or id(current) in visited:
            break
        visited.add(id(current))
        candidates: List[str] = [str(current)]
        err_data = getattr(current, "error", None)
        err_msg = getattr(err_data, "message", None) if err_data is not None else None
        if isinstance(err_msg, str):
            candidates.append(err_msg)
        for text in candidates:
            lowered = text.lower()
            if any(marker in lowered for marker in _SESSION_TERMINATED_MARKERS):
                return True
        current = current.__cause__ if current.__cause__ is not None else current.__context__
    return False


class McpClient:
    """单个 MCP server 的客户端封装。

    Attributes:
        name: server 别名（来自配置的 key；日志/诊断用）
        config: 该 server 的配置（McpServerConfig）
    """

    def __init__(
        self,
        name: str,
        config: McpServerConfig,
        *,
        transport_factory: Optional[TransportFactory] = None,
        client_factory: Optional[ClientFactory] = None,
    ) -> None:
        self.name = name
        self.config = config
        self._client: Any = None  # fastmcp.Client（延迟构造）
        self._connected = False
        # 构造注入的传输/客户端工厂：缺省 None 保持默认行为不变
        self._transport_factory = transport_factory
        self._client_factory = client_factory
        # 活跃资源订阅（uri → 举旗回调）：持久于实例，重连成功后据此重发订阅请求
        self._subscriptions: Dict[str, ResourceUpdateCallback] = {}
        # 只使用通道配置设置期限，不读取工具参数来猜测游戏动作需要等待多久。
        self._request_timeout_ms = getattr(config, "request_timeout_ms", DEFAULT_REQUEST_TIMEOUT_MS)
        # 兼容既有配置的秒单位，进入通道后统一保存毫秒，直到 SDK 边界才换算。
        self._connection_timeout_ms = int(
            getattr(config, "timeout_seconds", McpServerConfig.model_fields["timeout_seconds"].default) * 1000
        )
        # 多个消费者发现断线时串行建立会话，避免后来的连接请求关闭刚恢复的通道。
        self._connection_lock = asyncio.Lock()
        # 握手（initialize）应答里对方自报的服务端版本；未握上手或对方没报时为空串
        self._server_version = ""

    @staticmethod
    def _build_message_handler(subscriptions: Dict[str, ResourceUpdateCallback]) -> Any:
        """构造 fastmcp MessageHandler 实例：资源更新通知按 URI 分发到注册表。

        以工厂函数封闭注册表引用（同一 dict 对象与实例共享，增删即时可见）；
        回调异常兜底吞掉——通知处理抛错会干扰 fastmcp 消息循环。
        """
        # 延迟 import：fastmcp 为可选重型依赖（与 Client 同策略）
        from fastmcp.client.client import MessageHandler

        class _ResourceUpdateHandler(MessageHandler):
            async def on_resource_updated(self, message: Any) -> None:
                uri = str(getattr(getattr(message, "params", None), "uri", ""))
                callback = subscriptions.get(uri)
                if callback is None:
                    return
                try:
                    callback(uri)
                except Exception as exc:  # noqa: BLE001 - 通知回调边界兜底
                    logger.warning(f"MCP 资源更新回调执行失败（uri={uri}）: {type(exc).__name__}: {exc}")

        return _ResourceUpdateHandler()

    async def _resubscribe_all(self) -> None:
        """重连后对活跃订阅集合逐个重发订阅请求（尽力而为，失败记日志）。

        失败的订阅保留在集合中——下次重连再试；断连窗口内的资源变化由
        消费方的周期兜底覆盖（通知本就是可丢的提示）。
        """
        if not self._subscriptions or self._client is None:
            return
        session = getattr(self._client, "session", None)
        if session is None:
            logger.warning(f"MCP server '{self.name}' session 不可用，重订阅跳过")
            return
        for uri in list(self._subscriptions):
            try:
                await self._request("resources/subscribe", partial(session.subscribe_resource, uri))
                logger.info(f"MCP server '{self.name}' 重连后重发订阅 '{uri}'")
            except McpRequestTimeout:
                # 通道已因无回执失效，结束本次建连；不能把订阅恢复超时报告成连接就绪。
                raise
            except Exception as exc:  # noqa: BLE001 - 单订阅失败不阻断其余
                logger.warning(f"MCP server '{self.name}' 重连后重订阅 '{uri}' 失败: {type(exc).__name__}: {exc}")

    @property
    def connected(self) -> bool:
        """是否已建立连接。"""
        return self._connected

    @property
    def last_connect_error(self) -> str:
        """最近一次连接失败的特征串（无失败历史为空串；运营面展示降级原因用）。"""
        return _last_connect_failures.get(self.name, "")

    @property
    def server_version(self) -> str:
        """握手应答里对方自报的服务端版本（``serverInfo.version``）；未握上手或对方没报时为空串。"""
        return self._server_version

    def _read_server_version(self) -> str:
        """从握手应答取对方自报的服务端版本（fastmcp ``Client.initialize_result``）。

        SDK 的字段名是 ``serverInfo``（mcp.types.InitializeResult）；属性读不到
        （旧替身/异常形状）或对方没报时返回空串，不影响连接本身。
        """
        if self._client is None:
            return ""
        initialize_result = getattr(self._client, "initialize_result", None)
        server_info = getattr(initialize_result, "serverInfo", None)
        version = getattr(server_info, "version", None)
        return str(version) if version else ""

    async def _request(self, operation: str, call: Callable[[], Awaitable[Any]]) -> Any:
        """所有协议请求共用总期限；超时只使所用会话失效，供后续调用重新连接。"""
        active_client = self._client
        try:
            return await bounded_request(
                call, server=self.name, operation=operation, timeout_ms=self._request_timeout_ms
            )
        except McpRequestTimeout:
            if self._client is active_client:
                self._connected = False
            raise

    def _build_transport(self, verify: Optional[ssl.SSLContext] = None) -> Any:
        """构造 FastMCP transport 对象（按配置的传输方式）。

        Args:
            verify: HTTP 传输用的 SSL 上下文（传入共用的那份，免得每次重连重新加载证书）

        Returns:
            fastmcp.client.transports 的 transport 实例
        """
        # 延迟 import：避免模块加载时强制依赖 fastmcp（可选重型依赖惯例）
        from fastmcp.client.transports import StdioTransport, StreamableHttpTransport

        cfg = self.config
        if cfg.transport == "http":
            if not cfg.url:
                raise ValueError(f"MCP server '{self.name}' transport=http 需要配置 url")
            return StreamableHttpTransport(
                url=cfg.url,
                headers=cfg.headers or None,
                verify=verify,
            )
        # stdio
        if not cfg.command:
            raise ValueError(f"MCP server '{self.name}' transport=stdio 需要配置 command")
        return StdioTransport(
            command=cfg.command,
            args=list(cfg.args or []),
            env=dict(cfg.env or {}),
        )

    async def connect(self, timeout_seconds: Optional[float] = None) -> bool:
        """有界建立会话并恢复订阅，工具目录仍由 Provider 随后拉取。

        失败按**特征串去重**记日志：调用方可能每几秒重试一次，同一个
        server 因同一个原因连不上，warning 只该出现一次；原因变了（如从
        拒绝连接变成超时）或成功连上一次之后再失败，才重新 warning。

        Returns:
            是否连接成功；失败返回 False，调用者主动中断继续向上传播
        """
        timeout_ms = self._connection_timeout_ms if timeout_seconds is None else int(timeout_seconds * 1000)
        try:
            # 期限覆盖锁等待、旧实例退出、握手和订阅恢复，不只覆盖建立套接字的阶段。
            async with asyncio.timeout(timeout_ms / 1000):
                async with self._connection_lock:
                    if self._connected and self._client is not None:
                        return True
                    return await self._connect_once(timeout_ms)
        except Exception as exc:  # noqa: BLE001 - 连接边界兜底
            failure = f"{type(exc).__name__}: {exc} (timeout_ms={timeout_ms})"
            if failure == _last_connect_failures.get(self.name, ""):
                logger.debug(f"MCP server '{self.name}' 仍然连接失败（同因）: {failure}")
            else:
                _last_connect_failures[self.name] = failure
                # 首次失败是可预期告警（服务端未启动等），failure 串已含异常类型与原因，不附堆栈
                logger.warning(f"MCP server '{self.name}' 连接失败（后续同因失败降为 debug）: {failure}")
            return False

    async def _connect_once(self, timeout_ms: int) -> bool:
        """在生命周期锁内回收旧会话，再建立新会话；失败时留下可清理的实例。"""
        # FastMCP 是可选依赖，只在连接服务时加载。
        from fastmcp import Client

        try:
            if self._client is not None:
                old, self._client = self._client, None
                try:
                    await old.__aexit__(None, None, None)
                except Exception as exc:  # noqa: BLE001 - 旧会话失败不能阻止尝试恢复
                    logger.debug(f"旧 MCP 实例释放失败（继续重连）: {exc}", exc=exc)
            if self._transport_factory is not None:
                transport = self._transport_factory()
            else:
                verify = await shared_ssl_context() if self.config.transport == "http" else None
                transport = self._build_transport(verify)
            client_ctor = self._client_factory if self._client_factory is not None else Client
            self._client = client_ctor(
                transport,
                message_handler=self._build_message_handler(self._subscriptions),
                init_timeout=timeout_ms / 1000,
            )
            await self._client.__aenter__()
            await self._resubscribe_all()
            self._server_version = self._read_server_version()
            self._connected = True
            _last_connect_failures[self.name] = ""
            logger.info(f"MCP server '{self.name}' 已连接（transport={self.config.transport}）")
            return self._connected
        except (Exception, asyncio.CancelledError):
            # 在释放锁之前登记失败，避免迟到的失败覆盖另一个消费者刚恢复的连接。
            self._connected = False
            raise

    async def list_tools(self) -> List[Any]:
        """拉取 server 暴露的工具元数据列表（FastMCP Tool 对象）。

        Returns:
            mcp.types.Tool 列表；未连接时返回空列表
        """
        if not self._connected or self._client is None:
            logger.warning(f"MCP server '{self.name}' 未连接，list_tools 返回空")
            return []
        try:
            tools = await self._request("tools/list", self._client.list_tools)
            return list(tools or [])
        except Exception as exc:  # noqa: BLE001 - 通道边界兜底
            logger.warning(f"MCP server '{self.name}' list_tools 失败: {type(exc).__name__}: {exc}")
            return []

    async def probe(self) -> bool:
        """主动探活：先看本地连接状态，未连接则尝试一次重连。

        Returns:
            当前连接是否可用（True=健康）

        语义：
        - 已连接 + client 实例存在 → 立即返回 True（不走网络，纯本地判据）
        - 否则记 info 日志并复用 ``self.connect()``（不会抛异常）做一次重连，
          返回其 bool 结果。复用 connect 即可保持"释放旧实例 / 失败兜底"等
          现有生命周期行为一致
        """
        if self._connected and self._client is not None:
            return True
        logger.info(f"MCP server '{self.name}' 探活：未连接，尝试重连")
        return await self.connect()

    async def subscribe_resource(self, uri: str, callback: ResourceUpdateCallback) -> Callable[[], Any]:
        """订阅资源更新通知（标准 MCP resources/subscribe），返回退订句柄。

        通知到达时按 URI 分发调用 ``callback(uri)``（举旗级，见模块 docstring）。
        订阅登记持久于实例：断连重连后自动重发订阅请求。

        Args:
            uri: 资源 URI（如 "maicraft://attention"）
            callback: 更新通知回调（参数 = uri 字符串）

        Returns:
            退订句柄（async callable）：移除本地登记 + 发标准退订请求；
            网络退订失败仅记日志（本地登记已除名，通知不再分发）。

        Raises:
            RuntimeError: 未连接或 fastmcp session 不可用——订阅是显式动作，
                失败让消费方感知（可降级为周期轮询兜底）。
        """
        if not self._connected or self._client is None:
            raise RuntimeError(f"MCP server '{self.name}' 未连接，无法订阅资源 '{uri}'")
        session = getattr(self._client, "session", None)
        if session is None:
            raise RuntimeError(f"MCP server '{self.name}' fastmcp session 不可用，无法订阅资源 '{uri}'")
        await self._request("resources/subscribe", lambda: session.subscribe_resource(uri))
        self._subscriptions[uri] = callback
        logger.info(f"MCP server '{self.name}' 已订阅资源 '{uri}'")

        async def unsubscribe() -> None:
            self._subscriptions.pop(uri, None)
            if self._connected and self._client is not None:
                current = getattr(self._client, "session", None)
                if current is not None:
                    try:
                        await self._request("resources/unsubscribe", lambda: current.unsubscribe_resource(uri))
                    except Exception as exc:  # noqa: BLE001 - 退订失败不影响本地除名
                        logger.warning(f"MCP server '{self.name}' 退订 '{uri}' 失败: {type(exc).__name__}: {exc}")
            logger.info(f"MCP server '{self.name}' 已退订资源 '{uri}'")

        return unsubscribe

    async def read_resource(self, uri: str) -> Optional[List[Any]]:
        """读取资源内容（直通 fastmcp 的 ``Client.read_resource``）。

        Returns:
            内容项列表（``TextResourceContents`` 带 ``text``、
            ``BlobResourceContents`` 带 ``blob``）——fastmcp 已经拆掉了
            ``ReadResourceResult`` 外壳，消费方直接遍历列表，不要再取 ``.contents``；
            未连接/读取失败返回 None（原因已记 warning，由消费方兜底）
        """
        if not self._connected or self._client is None:
            logger.warning(f"MCP server '{self.name}' 未连接，read_resource 返回 None")
            return None
        try:
            return await self._request("resources/read", lambda: self._client.read_resource(uri))
        except Exception as exc:  # noqa: BLE001 - 通道边界兜底
            logger.warning(f"MCP server '{self.name}' read_resource '{uri}' 失败: {type(exc).__name__}: {exc}")
            return None

    async def list_resources(self) -> List[Any]:
        """列出 server 暴露的资源元数据（直通 fastmcp）。

        Returns:
            mcp.types.Resource 列表；未连接/失败返回空列表
        """
        if not self._connected or self._client is None:
            logger.warning(f"MCP server '{self.name}' 未连接，list_resources 返回空")
            return []
        try:
            resources = await self._request("resources/list", self._client.list_resources)
            return list(resources or [])
        except Exception as exc:  # noqa: BLE001 - 通道边界兜底
            logger.warning(f"MCP server '{self.name}' list_resources 失败: {type(exc).__name__}: {exc}")
            return []

    async def call_tool(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        *,
        idempotent: bool = False,
    ) -> Any:
        """调用 server 上的工具，返回 FastMCP CallToolResult（原始结果）。

        Args:
            tool_name: MCP 侧工具原名（Provider 从注册名→原名映射表查得）
            arguments: 工具参数 dict
            idempotent: 是否为幂等只读查询。为 True 且遇服务端明确空闲会话回收
                （如 ``Session terminated``）时，自动重连并无感重试 1 次；
                为 False（默认，涵盖所有写操作）时绝不自动重放，避免重复下单。

        Returns:
            CallToolResult；未连接 / 传输层调用失败时返回 None（由 Provider 转换为错误结果）

        Raises:
            ToolError: server 正常应答的业务错误（参数错/状态冲突等）——
                round-trip 完整、连接无恙，不标记断连；由 Provider 转为失败结果
        """
        if not self._connected or self._client is None:
            # 长时间运行后连接可能静默断开：惰性重连一次，失败才放弃
            logger.info(f"MCP server '{self.name}' 未连接，尝试重连后调用 '{tool_name}'")
            if not await self.connect():
                return None
        # fastmcp 为可选重型依赖：业务异常类在调用点延迟获取（与 connect 的延迟导入同策略）
        from fastmcp.exceptions import ToolError

        active_client = self._client
        try:
            return await self._request(f"tools/call {tool_name}", lambda: active_client.call_tool(tool_name, arguments))
        except McpRequestTimeout:
            # 工具超时需要保留远端结果未知，不能在这里降格成缺少诊断的 None。
            raise
        except ToolError as exc:
            # server 正常应答的业务错误（参数错/状态冲突等）：round-trip 完整，连接无恙——
            # 保持连接不断开，错误上抛由 Provider 转述给调用方（LLM 据此自纠）
            logger.warning(f"MCP server '{self.name}' 工具 '{tool_name}' 业务错误（连接保持）: {exc}")
            raise
        except Exception as exc:  # noqa: BLE001 - 通道边界兜底
            # 传输层故障或空闲会话被服务端回收：先标记断开
            if self._client is active_client:
                self._connected = False
            if idempotent and is_session_terminated_error(exc):
                # 仅对显式声明幂等只读的调用在会话回收后重连并无感重试 1 次，写操作绝不自动重放
                logger.info(
                    f"MCP server '{self.name}' 会话已过期或被回收（{tool_name}: {exc}），"
                    "自动重连并无感重试 1 次（幂等只读调用）"
                )
                if not await self.connect():
                    logger.warning(f"MCP server '{self.name}' 会话回收后重连失败，放弃重试 '{tool_name}'")
                    return None
                reconnected_client = self._client
                if reconnected_client is None:
                    return None
                try:
                    return await self._request(
                        f"tools/call {tool_name}",
                        lambda: reconnected_client.call_tool(tool_name, arguments),
                    )
                except McpRequestTimeout:
                    raise
                except ToolError as retry_exc:
                    logger.warning(
                        f"MCP server '{self.name}' 工具 '{tool_name}' 重试后业务错误（连接保持）: {retry_exc}"
                    )
                    raise
                except Exception as retry_exc:  # noqa: BLE001 - 重试仍失败则直接按原语义收口，绝不循环
                    logger.warning(
                        f"MCP server '{self.name}' 重连后重试工具 '{tool_name}' 仍失败: "
                        f"{type(retry_exc).__name__}: {retry_exc}"
                    )
                    if self._client is reconnected_client:
                        self._connected = False
                    return None
            logger.warning(f"MCP server '{self.name}' 调用工具 '{tool_name}' 失败: {type(exc).__name__}: {exc}")
            return None

    async def close(self) -> None:
        """串行且有界关闭连接，远端不退出也不能永久阻塞宿主停止。"""
        was_connected = self._connected
        try:
            async with asyncio.timeout(self._connection_timeout_ms / 1000):
                async with self._connection_lock:
                    old, self._client = self._client, None
                    self._connected = False
                    self._server_version = ""
                    if old is not None:
                        await old.__aexit__(None, None, None)
        except Exception as exc:  # noqa: BLE001 - 关闭边界兜底
            # 连接从未建立时，释放失败实例会重抛当初的连接错误（连接失败当时已告警过），
            # 只记 debug；已连接后的关闭异常才 warning。两者都是可预期的边界失败，单行不附堆栈。
            reason = f"{type(exc).__name__}: {exc}"
            if was_connected:
                logger.warning(f"MCP server '{self.name}' 关闭连接时异常: {reason}")
            else:
                logger.debug(f"MCP server '{self.name}' 释放未建立的连接时异常: {reason}")
            return
        logger.info(f"MCP server '{self.name}' 已关闭")


async def shared_ssl_context() -> ssl.SSLContext:
    """所有 MCP HTTP 连接共用的 SSL 上下文（第一次在工作线程里建，之后复用）。

    httpx 每建一个客户端都会在当前线程里重新加载一遍证书（实测 60~100 毫秒），而建客户端发生在
    事件循环线程里：连不上的 server 按退避重连时，每次都让同一循环上的形象逐帧驱动、弹幕处理顿一下。
    """
    global _shared_ssl
    if _shared_ssl is None:
        # httpx 随 FastMCP 这个可选依赖安装，只在真要连 HTTP 服务时加载
        import httpx

        _shared_ssl = await asyncio.to_thread(httpx.create_ssl_context)
    return _shared_ssl


__all__ = [
    "ClientFactory",
    "McpClient",
    "ResourceUpdateCallback",
    "TransportFactory",
    "is_session_terminated_error",
    "shared_ssl_context",
]
