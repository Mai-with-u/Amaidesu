"""
MaicraftEventsCollector —— 常驻长轮询 MaiCraft v1 一条事件流的采集器基类

MaiCraft v1 的 ``events`` 按 ``topic`` 分两条流：``self`` 是角色身上发生的事（身体事件从这里挑），``chat`` 是聊天栏
收到的消息。两种采集器做的事一样：自带一份连接、带游标长轮询、首次读取与事件流更换只建立游标（接手前的事件
不补发）、读失败游标不动并重连、服务端没按要求等就空手返回时停一下；不一样的只有读哪条流、一条事件怎么转出去，
由子类给出 ``topic`` 与 ``_forward``。

代码归属：读的是 Minecraft 的事件流，是**游戏相关**的外部世界接入，故放在 Minecraft Agent 包内。
它们是 Minecraft Agent 的**附属采集器**：不在 ``collectors.toml`` 里单独开关，Minecraft Agent 启用就装上、
停用就停掉（声明见 ``companions.py``）；连接参数直接取 ``[agents.minecraft.mcp]``，等待与重试间隔取
``[agents.minecraft]`` 的 ``events_wait_ms`` / ``events_retry_interval_ms``。开关跟的是"Agent 在不在启用名单里"，
不跟 Agent 实例的忙碌或重建——游戏 Agent 空闲、重建时，这些流照样有人读。
"""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator, Callable, ClassVar, Dict, Optional

from pydantic import Field

from src.agents.minecraft.config import DEFAULT_MAICRAFT_MCP_URL
from src.agents.minecraft.maicraft import EVENTS, events_page_of, reply_of
from src.agents.minecraft.world_identity import WorldRef, world_ref_of
from src.modules.collectors.base import BaseCollector
from src.modules.config.schemas.base import BaseConfig
from src.modules.events.event_bus import EventBus
from src.modules.logging import get_logger
from src.modules.mcp.config import McpServerConfig
from src.modules.tools.models import ToolInvocation
from src.modules.utils.backoff import ExponentialBackoff

#: 连接失败的退避上限（秒）。Mod 常年不开时按最短间隔硬重连纯属空转：
#: 退避到 60 秒一次，游戏后启动仍能在 1 分钟内接上。
_RETRY_MAX_S: float = 60.0

#: 一次长轮询空手返回得比这还快，说明服务端没有等：停这么久再读，避免空转。
_EMPTY_READ_FLOOR_S: float = 1.0

#: 角色身上发生的事（目标处境、临时任务、处理不了的需求、死亡）是 events 的默认 topic（self）：读它时不带 topic。
_DEFAULT_TOPIC = "self"


class MaicraftEventsCollector(BaseCollector):
    """常驻长轮询 MaiCraft 的一条事件流；子类给出读哪条流（``topic``）与一条事件怎么转出（``_forward``）。"""

    #: 读 events 的哪条流
    topic: ClassVar[str] = _DEFAULT_TOPIC
    #: 日志里怎么称呼这条流
    stream_label: ClassVar[str] = "事件流"

    class ConfigSchema(BaseConfig):
        """采集器配置：由 Minecraft Agent 的配置换算而来（见 ``companions.py``），不单独写进配置文件。

        连接与 ``[agents.minecraft.mcp]`` 是同一份（地址、传输方式、请求头、超时都一样），
        但本采集器自带一条独立连接：事件流按读者各自的游标读，和游戏 Agent 互不影响。
        """

        mcp: McpServerConfig = Field(
            default_factory=lambda: McpServerConfig(url=DEFAULT_MAICRAFT_MCP_URL),
            description="Mod 的 MCP 服务（取自 agents.minecraft.mcp）",
        )
        retry_interval_ms: int = Field(default=5000, ge=200, description="连接/读取失败后的重试间隔（毫秒）")
        wait_ms: int = Field(
            default=25_000,
            ge=1000,
            le=55_000,
            description="一次读事件流最多等多久（毫秒；没有新事件就空手返回再读，MaiCraft 上限 60 秒）",
        )

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        event_bus: Optional[EventBus] = None,
        client_factory: Optional[Callable[..., Any]] = None,
    ) -> None:
        super().__init__(event_bus=event_bus)
        self.config = config or {}
        self.logger = get_logger(self.__class__.__name__)
        self.typed_config = self.ConfigSchema.from_dict(self.config)
        # MCP 客户端构造工厂（形态与 ``McpClient(name, config)`` 一致）：测试注入进程内替身；
        # 缺省 None 走本类的默认构造路径
        self._client_factory = client_factory

        self._client: Optional[Any] = None
        self._provider: Optional[Any] = None
        # 增量游标：跨读取、跨重连保留；事件流换了（换世界、Mod 重启）时重新建立
        self._stream_id: Optional[str] = None
        self._cursor: int = 0
        self._emitted_total: int = 0
        # 最近读到的一页所在的存档（旧版 Mod 不报、不在世界里时为 None）
        self._page_world: Optional[WorldRef] = None
        # 不可用原因特征串：Mod 长期不在时同因失败只报一次，避免常驻刷屏
        self._unavailable_reason: str = ""

    # ==================== 生命周期 ====================

    async def _on_start(self) -> None:
        """启动后台采集循环（连接在循环内按需建立，避免启动期硬依赖游戏在跑）。"""
        await self._start_collect_task()

    async def _on_stop(self) -> None:
        await self._stop_collect_task()
        await self._teardown()

    async def collect(self) -> AsyncIterator[Any]:
        """采集循环：确保连接 → 长轮询读一页事件 → 转发。

        单轮异常不外抛：基类消费任务遇异常会终止循环，采集中断会静默丢事件流；
        这里逐轮兜底并把连接拆掉，下一轮重新连接（游戏可能后启动）。
        连接失败按指数退避重试（5 → 10 → 20 → 40 → 60 秒封顶），连上一次即复位。
        """
        base_ms = self.typed_config.retry_interval_ms
        backoff = ExponentialBackoff(base_delay_ms=base_ms, cap_delay_ms=int(_RETRY_MAX_S * 1000))
        while True:
            if not await self._ensure_ready():
                await asyncio.sleep(backoff.next_delay_ms() / 1000)
                continue
            backoff.reset()
            try:
                await self._drain()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 单轮失败降级重连，不终止采集
                self.logger.debug(f"{self.stream_label}读取未完成，保留读取位置后重连", exc=exc)
                self._report_unavailable(f"读取失败（{type(exc).__name__}: {exc}）")
                await self._teardown()
                # 此分支到达时必为 ready 复位后首轮：取 base 后即复位，与原
                # "睡当前值但不推进"的语义逐字节等价
                await asyncio.sleep(backoff.next_delay_ms() / 1000)
                backoff.reset()
            yield None

    async def drain_once(self) -> bool:
        """单步处理一批：确保连接后带游标读一页并逐条转发。

        返回连接是否就绪（False = 未连上，本轮什么都没读）。
        首次调用只建立游标，接手前的事件不补发；与采集循环走同一条读取路径。
        """
        if not await self._ensure_ready():
            return False
        await self._drain()
        return True

    @property
    def stream_position(self) -> tuple[Optional[str], int]:
        """当前游标位置 ``(stream_id, cursor)`` 的只读快照；尚未建立游标时 ``stream_id`` 为 ``None``。"""
        return (self._stream_id, self._cursor)

    def _report_unavailable(self, reason: str) -> None:
        """记录"流不可用"：同因只 warning 一次，重复降 debug；恢复时 ``_ensure_ready`` 复位特征串。"""
        if reason == self._unavailable_reason:
            self.logger.debug(f"{self.stream_label}仍不可用（同因）: {reason}")
            return
        self._unavailable_reason = reason
        self.logger.warning(
            f"{self.stream_label}不可用（{reason}）：暂时读不到，将退避重试（最长 {_RETRY_MAX_S:.0f} 秒一次）"
        )

    # ==================== 连接 ====================

    async def _ensure_ready(self) -> bool:
        """确保连接与工具清单就绪；未就绪返回 False（由循环稍后重试）。"""
        if self._client is not None:
            return True
        # 函数内 import：mcp 客户端涉及 fastmcp 重型依赖，且仅在本采集器启用时使用
        from src.modules.mcp.client import McpClient
        from src.modules.mcp.provider import McpToolProvider

        # 只有 Agent 的 MCP 开着才会装上本采集器；这里照抄一份并确保是开着的，独立连接不改动 Agent 那份
        server = self.typed_config.mcp.model_copy(update={"enabled": True})
        client = (
            self._client_factory("maicraft", server)
            if self._client_factory is not None
            else McpClient(name="maicraft", config=server)
        )
        provider = McpToolProvider(client=client, server_name="maicraft", provider="maicraft")
        try:
            count = await provider.setup()
        except Exception as exc:  # noqa: BLE001 - 连接失败只降级重试
            self._report_unavailable(f"连接失败（{type(exc).__name__}: {exc}）")
            await self._close_client(client)
            return False
        if count == 0:
            self._report_unavailable("连接成功但 Mod 未暴露任何工具")
            await self._close_client(client)
            return False
        if not any(spec.full_name == EVENTS for spec in provider.list_tools()):
            self._report_unavailable("Mod 未暴露 events 工具（不是 MaiCraft v1？），读不了事件流")
            await self._close_client(client)
            return False

        self._client = client
        self._provider = provider
        self._unavailable_reason = ""  # 接上了：失败特征串复位
        self.logger.info(f"{self.stream_label}已接入（{self.typed_config.mcp.url or self.typed_config.mcp.command}）")
        return True

    async def _teardown(self) -> None:
        """拆掉连接：下一轮 collect 会重新建立；游标保留，流没变就接着读。"""
        client = self._client
        provider = self._provider
        self._client = None
        self._provider = None
        if provider is not None:
            # 经 provider.close 拆连接：invoke 发现断连会让 provider 拉起后台恢复循环，
            # 裸关 client 会把恢复循环连同它随后重连出的新连接漏在后台（每次断连周期泄漏一条无人持有的连接）
            try:
                await provider.close()
            except Exception as exc:  # noqa: BLE001 - 关闭失败不阻断停机
                self.logger.warning(f"关闭{self.stream_label}连接失败（忽略）: {exc}")
        elif client is not None:
            await self._close_client(client)

    async def _close_client(self, client: Any) -> None:
        try:
            await client.close()
        except Exception as exc:  # noqa: BLE001 - 关闭失败不阻断停机
            self.logger.warning(f"关闭{self.stream_label}连接失败（忽略）: {exc}")

    # ==================== 增量读取与转发 ====================

    async def _read(self, arguments: Dict[str, Any]) -> Any:
        """读一页事件；读失败或回复读不懂时抛出，让采集循环重连（游标不动，那一段事件不丢）。"""
        provider = self._provider
        if provider is None:
            raise RuntimeError(f"{self.stream_label}连接已不可用")
        if self.topic != _DEFAULT_TOPIC:
            arguments = {"topic": self.topic, **arguments}
        reply = reply_of(
            await provider.invoke(
                ToolInvocation(tool_name=EVENTS, arguments=arguments, source=self.name, invoking_agent="minecraft")
            )
        )
        if not reply.ok:
            raise RuntimeError(f"events 读取失败：{reply.error_code} {reply.error_message}")
        page = events_page_of(reply.data)
        if page is None:
            raise ValueError(f"events 的回复读不懂：{reply.raw}")
        return page

    async def _drain(self) -> None:
        """带着游标读一页并逐条转发；首次读取与事件流更换只建立游标，接手前的事件不补发。"""
        first = self._stream_id is None
        arguments: Dict[str, Any] = {"wait_ms": 0 if first else self.typed_config.wait_ms}
        if not first:
            arguments["stream_id"] = self._stream_id
            arguments["after_cursor"] = self._cursor
        started = asyncio.get_running_loop().time()
        page = await self._read(arguments)
        # 这一页的事件发生在哪个存档：子类转发里程碑时按它填存档（旧版 Mod 与不明时为 None）
        self._page_world = world_ref_of(page.world_fields.get("world"))
        if first or page.cursor_status != "valid" or page.stream_id != self._stream_id:
            # 不带游标读到的是流里最早保留的一页：一页页翻到最新再开始转发。
            self._stream_id = page.stream_id
            self._cursor = page.cursor
            while page.has_more:
                page = await self._read({"stream_id": self._stream_id, "after_cursor": self._cursor, "wait_ms": 0})
                self._cursor = page.cursor
            self.logger.info(
                f"{self.stream_label}游标{'首次建立' if first else '重新同步'}：stream={self._stream_id} "
                f"cursor={self._cursor}，之前的事件不转发"
            )
            return

        forwarded = 0
        for event in page.events:
            if await self._forward(event):
                forwarded += 1
                self._emitted_total += 1
        self._cursor = page.cursor
        if forwarded:
            self.logger.info(f"{self.stream_label}转发 {forwarded} 条（cursor={self._cursor}）")
        if not page.events and asyncio.get_running_loop().time() - started < _EMPTY_READ_FLOOR_S:
            # 服务端没按要求等就空手返回（旧版本或异常）：停一下再读，不让常驻循环空转。
            await asyncio.sleep(_EMPTY_READ_FLOOR_S)

    async def _forward(self, event: Dict[str, Any]) -> bool:
        """一条上游事件转成本系统的事件；不转发的返回 False。由子类实现。"""
        raise NotImplementedError


__all__ = ["MaicraftEventsCollector"]
