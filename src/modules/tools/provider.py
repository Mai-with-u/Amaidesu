"""
ToolProvider Protocol 与 BaseToolProvider 基类

每个提供方（builtin / game / mcp 等）实现 ``ToolProvider`` 接口。
本模块提供两套互补的能力：

- ``ToolProvider`` Protocol——结构性接口契约，运行时按方法名判定 duck typing；
  仍是所有 Provider 实现必须满足的最小集合
- ``BaseToolProvider`` ABC——所有经 ``ToolRegistry.register_provider`` 装配的
  Provider 的继承基类；带 ``category`` ClassVar 收敛、``health_check`` 探活钩子
  默认实现，以及连接动作契约（``connect`` / ``disconnect`` / ``reconnect`` 与
  ``supports_reconnect`` 单点判定）

## 探活契约
``BaseToolProvider.health_check`` 默认实现返回 ``True``，语义为
"无可检查之物，让流量决定"——熔断后冷却期满即恢复，再失败再熔断。

维护外部连接（WebSocket / HTTP / stdio 子进程等）的 Provider **必须**重写此方法做
真实检查：连接可用才返回 ``True``；不可用返回 ``False``；方法内抛异常视作检查
失败，由调用方按不健康处理。

## 可用性动作契约
维护外部连接的 Provider 覆写 ``connect`` / ``disconnect``（无连接语者沿用基类默认，
二者均返回 ``False``）即可启用手动重连。``supports_reconnect`` 属性以"本类是否覆
写了 ``connect``"为单点判定，子类只需覆写 ``connect`` 即自动启用重连支持，**不
需要额外打标。``reconnect`` 默认组合为 ``disconnect`` + ``connect``；维护特殊语
义（如 MCP 关闭整条 stream 后重新建立）的 Provider 可整体覆写。

手动重连的语义在 ``ToolOperations.reconnect_provider``：重连成功后对归属该 Provider
的全部已熔断工具调用 ``probe_tool`` 探活，通过者即刻 ``recover_tool`` 复位熔断，
联动熔断器恢复路径。手动重连与各 Provider 自身后台重连循环（如 VTS 的
``_reconnect_loop``、Warudo 的 ``_connection_loop``）属低频可接受并发场景，
不强制串行化。

## 简单工具路径（正典）
无状态、轻量的简单工具不必手写 Provider 类：

- ``as_tool_impl``——把普通 async 函数包装成标准工具实现（返回值归一化：
  str/None → content、异常 → 失败结果、自动计时）
- ``make_provider_from_specs``——用一组 ``(spec, impl)`` 构造固定 Provider，
  装配处一行 ``registry.register_provider(...)`` 完成注册

样板见 ``src/agents/streamer/memory/tools.py``（主播记忆工具）。
升级为手写 Provider 类的判据：需要连接重连 / 共享状态 / 动态工具表 / 任务适配器。

## 契约要点
- Provider 知道**自己的**工具；``ToolRegistry`` 负责聚合多个 Provider
- Provider 应保证：
  - ``invoke`` 对自己声明的工具有效（错误转为 ToolExecutionResult，不抛）
  - 未知工具名 → ToolExecutionResult(success=False, error_message=...)
- Provider 通常是无状态的；如有内部资源（连接/引擎），通过构造器注入
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    ClassVar,
    Dict,
    Iterable,
    List,
    Optional,
    Protocol,
    runtime_checkable,
)

from src.modules.logging import get_logger
from src.modules.utils.time_utils import now_ms
from src.modules.tools.models import ToolExecutionResult, ToolInvocation, ToolSpec

if TYPE_CHECKING:
    from src.modules.tools.registry import ToolRegistry

# MCP 外部扩展提供者的分类：工具页分组与上下文计量据此区分 MCP 工具与内置工具
MCP_CATEGORY = "mcp"

_logger = get_logger("ToolProvider")


# Provider 实现函数的统一签名
# 接收 ToolInvocation，返回 await ToolExecutionResult
ToolImpl = Callable[[ToolInvocation], Awaitable[ToolExecutionResult]]


@runtime_checkable
class ToolProvider(Protocol):
    """工具提供方协议（结构型接口）。"""

    # 提供者自声明归属分类（avatar / studio / vision / memory / game / mcp /
    # framework 等）。三个概念正交：provider = 提供者名（全局唯一，决定注册名
    # 前缀）、category = 分组（供查询/过滤）、tools.toml 段 = 配置地址。
    # 带默认值 → 实现方可省略；registry 以 getattr 兜底读取。
    category: ClassVar[str] = ""

    @property
    def name(self) -> str:
        """Provider 的标识（用于日志 / 去重）"""
        ...

    def list_tools(self) -> Iterable[ToolSpec]:
        """列出本 Provider 暴露的所有 ToolSpec（每次可动态变化）"""
        ...

    async def invoke(self, invocation: ToolInvocation) -> ToolExecutionResult:
        """执行工具调用。

        契约：
        - 工具归属此 Provider：执行并返回结果（成功或失败）
        - 工具不是自己的：返回失败 ToolExecutionResult，不抛异常
        - 永远不抛异常
        """
        ...

    async def health_check(self) -> bool:
        """探活钩子（**默认实现**即返回 True）。

        - 维护外部连接（WebSocket / HTTP / stdio 子进程等）的 Provider 必须
          重写此方法做真实检查：连接可用才返回 True；不可用返回 False
        - 无状态 Provider 沿用默认实现，语义为"无可检查之物，让流量决定"——
          熔断后冷却期满即恢复，再失败再熔断
        - 调用方对抛异常按不健康处理（不会上抛）
        """
        ...

    async def connect(self) -> bool:
        """建立通道连接——默认无连接可建，返回 False。

        维护外部连接的 Provider 应覆写：建立成功返回 True，失败返回 False
        （不抛异常）。与 ``BaseToolProvider.connect`` 行为一致；Protocol 上挂此
        签名仅为 duck-typed 完整性保证，runtime_checkable 不会强制所有实现覆写。
        """
        ...

    async def disconnect(self) -> bool:
        """断开通道连接——默认无连接可断，返回 False。

        维护外部连接的 Provider 应覆写：断开完成返回 True，未连接 / 失败返回
        False（不抛异常）。Protocol 签名仅供 duck-typed 完整性保证。
        """
        ...

    async def reconnect(self) -> bool:
        """手动重连——默认组合：先 ``disconnect`` 再 ``connect``。

        子类可整体覆写以表达特殊语义（如关闭底层 stream 后重建）。返回 bool
        等同 ``connect`` 的返回值。Protocol 签名仅供 duck-typed 完整性保证。
        """
        ...

    @property
    def supports_reconnect(self) -> bool:
        """是否支持手动重连——默认按"本类是否覆写了 ``connect``"判定。

        无须子类打标，覆写 ``connect`` 即自动启用。无状态 / 无连接语 Provider
        沿用基类默认（即不支持）。Protocol 上挂此 property 仅为 duck-typed
        完整性保证；运行时判定走 ``BaseToolProvider.supports_reconnect`` 的
        单点实现。
        """
        ...


# =============================================================================
# 抽象基类：所有注册到 ToolRegistry 的 Provider 都应继承
# =============================================================================


class BaseToolProvider(ABC):
    """所有经 ``ToolRegistry.register_provider`` 装配的 Provider 的继承基类。

    提供：
    - ``category`` ClassVar 收敛（实现方可继续用子类声明的具体值覆盖）
    - ``health_check`` 探活钩子默认实现（返回 True，语义见模块注释）
    - 生命周期契约默认实现（``setup`` / ``cleanup`` = no-op）：维护外部连接的
      Provider 覆写 ``setup`` 建立连接并启动后台循环，由组合根经
      ``ToolRegistry.start_providers`` 批量驱动；自管理生命周期的 Provider
      （装配期自行 setup，如 MCP）以 ``manages_own_lifecycle`` 退出批量启停
    - 连接动作契约默认实现（``connect`` / ``disconnect`` 沿用基类 = 不支持；
      ``reconnect`` = ``disconnect`` + ``connect``）；维护外部连接的 Provider
      覆写 ``connect`` 即可同时获得重连支持，``supports_reconnect`` 按"本类是
      否覆写了 ``connect``"自动判定
    - 抽象方法：``list_tools()`` / ``invoke()``——子类必须实现

    继承本类的 Provider 同时满足 ``ToolProvider`` Protocol（结构一致）：Protocol
    仍可用于外部 duck-typed 验证。``name`` 由子类按需提供（属性或字段均可），
    本类不强制抽象以避免与 ``@dataclass(slots=True)`` 子类字段注解的 property
    默认值冲突。
    """

    # 提供者自声明归属分类（avatar / studio / vision / memory / game / mcp /
    # framework 等）。三个概念正交：provider = 提供者名、category = 分组、
    # tools.toml 段 = 配置地址。子类可覆写具体值；默认空串（未分类）。
    category: ClassVar[str] = ""

    # 生命周期自管理标记：装配期自行 setup 并驱动注册对接的 Provider 置 True
    # （MCP——其 setup 返回工具数、由装配回调收尾），组合根的批量启停据此跳过，
    # 避免同一 Provider 被启动两次。
    manages_own_lifecycle: ClassVar[bool] = False

    # 最近一次连接失败摘要（``connect`` 失败时写、成功时清空）。仅供运营面
    # 展示降级原因；无连接语 Provider 恒为空串。
    last_error: str = ""

    @abstractmethod
    def list_tools(self) -> Iterable[ToolSpec]:
        """列出本 Provider 暴露的所有 ToolSpec——子类必须实现。"""
        ...

    @abstractmethod
    async def invoke(self, invocation: ToolInvocation) -> ToolExecutionResult:
        """执行工具调用——子类必须实现（永不抛异常）。"""
        ...

    async def query_task(self, task_id: str) -> Optional[dict]:
        """查询适配器（可选，默认不支持）：按任务号查执行侧任务快照。

        回执型工具的 provider（如 MCP 游戏 server）覆写本方法，返回
        ``{"status": <词表状态>, "snapshot": {...}, "summary": "..."}``；
        默认 ``None`` 表示不支持查询（跟踪循环跳过核实，仅靠通知/超时）。
        """
        return None

    def subscribe_task_notifications(self, callback: Callable[[str], None]) -> Optional[Callable[[], None]]:
        """通知适配器（可选，默认不支持）：订阅执行侧任务提示。

        覆写时返回退订句柄（无参可调用）；收到提示即调 ``callback(task_id)``
        （举旗级、可丢——提示只触发核实，事实以查询为准）。默认 ``None``
        表示不支持订阅（跟踪循环降级为纯周期兜底）。
        """
        return None

    def guide_for(self, agent_name: str) -> str:
        """工具组使用说明（可选，默认无）：这组工具合起来该怎么用。

        粒度粗于单个工具的 ``description``：单个说明讲"这个工具做什么"，
        工具组说明讲"这组工具之间的协议"。调用方 Agent 拼装自己的系统提示词时
        经 ``ToolRegistry.guides(for_agent=...)`` 收集对它可见的各工具组说明。
        典型用途是游戏 Agent 告诉主播这款游戏怎么玩：是先委派再等上报，还是
        直接按键遥控、没有后台任务。``agent_name`` 是读说明的 Agent 注册名，
        说明可按读者不同而不同；返回空串表示没有说明。
        """
        del agent_name
        return ""

    async def health_check(self) -> bool:
        """探活钩子默认实现：返回 True（无可检查之物）。

        维护外部连接（WebSocket / HTTP / stdio 子进程等）的 Provider **必须**
        重写此方法做真实检查（连接可用才返回 True；不可用返回 False）。无状态
        Provider 沿用默认实现——熔断后冷却期满即恢复，再失败再熔断，由流量决定。
        """
        return True

    def connection_summary(self) -> Dict[str, Any]:
        """连接态观测摘要（观测接口公共契约，Dashboard 等运营端只消费此方法）。

        返回 ``{"is_connected": bool | None, "stats": dict}``：

        - ``is_connected`` 三值：True / False / None——None 表示本 Provider
          不暴露连接态（无连接语义），消费方按 unknown 渲染，不得再自行
          探测私有成员
        - ``stats``：平台统计摘要（无则空 dict），供状态面板透传

        基类默认 = 无连接语义（``is_connected=None``、stats 空）；维护外部
        连接的 Provider 经 ``ConnectionToolProvider`` 中间层取连接标志，其余
        有自己连接/就绪语义的子类按需覆写。
        """
        return {"is_connected": None, "stats": {}}

    async def setup(self) -> None:
        """生命周期启动默认实现：no-op（无资源可建）。

        组合根在全部 Provider 注册完成后经 ``ToolRegistry.start_providers``
        逐个调用：维护外部连接的 Provider 覆写它建立连接、启动后台循环
        （幂等，重复调用自行短路）；无状态 Provider 沿用默认实现。
        ``McpToolProvider.setup``（返回工具数、装配期自调）是另一套语义，
        该类以 ``manages_own_lifecycle = True`` 退出批量启停，不与本钩子冲突。
        """
        return None

    async def cleanup(self) -> None:
        """生命周期收尾默认实现：no-op（无资源可释放）。

        停机时经 ``ToolRegistry.stop_providers`` 逐个调用，释放 ``setup``
        建立的连接与后台任务；实现须幂等（重复调用安全）。
        """
        return None

    async def connect(self) -> bool:
        """建立通道连接（默认实现 = 不支持）。

        维护外部连接（WebSocket / HTTP / stdio 子进程等）的 Provider **必须**
        重写此方法：建立成功返回 True，失败返回 False（不抛异常）。无连接
        语 / 无状态 Provider 沿用基类默认——``supports_reconnect`` 据此判定
        为 False，Dashboard 不暴露手动重连按钮。
        """
        return False

    async def disconnect(self) -> bool:
        """断开通道连接（默认实现 = 不支持）。

        与 ``connect`` 对称：维护外部连接的 Provider 重写为真实断开逻辑；无
        连接语 Provider 沿用基类默认。无须与 ``connect`` 同时覆写，但缺一会
        导致 ``reconnect`` 默认组合对缺项方短路失败——重连失败时调用方按返
        回值处理，不上抛。
        """
        return False

    async def reconnect(self) -> bool:
        """手动重连默认组合（先断开再建立）。

        子类整体覆写可表达特殊语义（如 MCP 关闭整条 stream 后重建；OBS 断开
        后通过 ``_connect_obs`` 重建）。返回 bool 等同 ``connect`` 的返回值。
        异常路径不上抛（由 ``connect`` / ``disconnect`` 各自的实现兜底）。
        """
        await self.disconnect()
        return await self.connect()

    @property
    def supports_reconnect(self) -> bool:
        """是否支持手动重连——单点判定：本类是否覆写了 ``connect``。

        通过 ``type(self).connect is not BaseToolProvider.connect`` 内省：不
        依赖子类额外打标，覆写 ``connect`` 即自动启用。``_SpecImplProvider``
        等未覆写 ``connect`` 的子类据此返回 False，与"无状态 Provider 无重连
        按钮"的前端契约一致。
        """
        return type(self).connect is not BaseToolProvider.connect


# =============================================================================
# 连接态中间层：ConnectionToolProvider
# =============================================================================


class ConnectionToolProvider(BaseToolProvider):
    """维护外部连接的 Provider 中间层：承载"连接态 → 工具表换血"公共行为。

    适用于工具只在连接建立后才可用、断开即整体摘除的 Provider（如 VTS /
    Warudo / OBS 的 avatar/studio 工具组）。子类只负责两件事：

    - 在自身连接检测点（连接成功 / 断开检测 / 手动 connect-disconnect /
      invoke 捕获连接类异常）调用 ``mark_connected`` / ``mark_disconnected``
    - 实现 ``_connected_tools()`` 返回连接建立后的全量工具清单

    换血契约：

    1. 未连接 → ``list_tools()`` 返回空（装配期降级登记 0 工具，Provider
       登记本体在册）
    2. 连接建立 → ``mark_connected()`` → ``on_connection_changed(True)`` →
       装配端经 ``registry.refresh_provider_tools`` 补注册全量
    3. 断开 → ``mark_disconnected()`` → ``on_connection_changed(False)`` →
       refresh 全摘除（登记保留）
    4. 回调异常吞掉放行（仓库错误隔离惯例）：换血失败不反噬连接态
    5. 触发时机由各平台自身检测机制决定，本层不收拢重连循环
    6. 手动重连路径不变：手动 connect 成功同样走 ``mark_connected``

    无连接工具的 Provider（reply / rundown / 游戏工具等）不继承本层，
    ``BaseToolProvider`` 保持干净。MCP（``McpToolProvider``）已收编进本层：
    工具清单同步成功即 ``mark_connected``，断开 / 清单拉空即
    ``mark_disconnected``，绑定侧经同一个 ``on_connection_changed`` 槽接回调。
    """

    # 连接态标志（初始未连接）：子类不再自建同语义标志；仍可另持协议层
    # 私有状态（如"正在连接中"），与本标志语义互补不重叠
    _connected: bool = False

    # 连接态变化回调槽（注册接线方注入，通常经 ``wire_connection_tools``）：
    # True=已连接 / False=已断开；返回值不参与连接流程（wire 接线的实现返回
    # refresh 的结果 dict，其余实现返回 None），None 槽 = 未接线（工具表停在
    # 装配期快照）
    on_connection_changed: Optional[Callable[[bool], Optional[Dict[str, Any]]]] = None

    # Provider 单名（全局唯一，注册名前缀）：由子类以 property 提供（OBS /
    # VTS / Warudo / MCP 均如此），本层声明以满足 ``ToolProvider`` 协议
    # （refresh_provider_tools 按 ``provider.name`` 读取）；声明为 property 而
    # 非裸注解 ``name: str``，避免与子类 property 覆写构成不兼容重载
    @property
    def name(self) -> str:
        """Provider 的标识。"""
        raise NotImplementedError("ConnectionToolProvider 子类必须提供 name")

    def mark_connected(self) -> None:
        """标记连接建立：置标志并触发回调（True）。"""
        self._set_connected(True)

    def mark_disconnected(self) -> None:
        """标记连接断开：清标志并触发回调（False）。"""
        self._set_connected(False)

    def _set_connected(self, connected: bool) -> None:
        """置标志并通知；回调异常隔离记录不上抛——通知失败只影响工具表
        刷新时机，不反噬连接流程。未接线（None）时静默跳过。"""
        self._connected = connected
        callback = self.on_connection_changed
        if callback is None:
            return
        try:
            callback(connected)
        except Exception as exc:  # noqa: BLE001 - 通知旁路，不反噬连接流程
            _logger.error(f"{type(self).__name__} 连接态回调异常（已忽略）: {type(exc).__name__}: {exc}", exc=True)

    def list_tools(self) -> Iterable[ToolSpec]:
        """未连接返回空清单（降级登记 0 工具）；连接后返回子类全量清单。"""
        if not self._connected:
            return []
        return self._connected_tools()

    def _connected_tools(self) -> Iterable[ToolSpec]:
        """连接建立后暴露的全量工具清单——子类必须实现。"""
        raise NotImplementedError("ConnectionToolProvider 子类必须实现 _connected_tools()")

    def connection_summary(self) -> Dict[str, Any]:
        """连接态观测摘要：is_connected 取本层连接标志，stats 透传子类统计面。

        子类可另带 ``get_stats()`` 统计摘要（VTS / Warudo 有，OBS 无）——同族
        内按方法存在性读取，读失败按空摘要处理；连接态一律以本层 ``_connected``
        标志为准（各平台在每个连接跃迁点经 ``mark_*`` 与其自身协议态保持同步）。
        """
        stats: Dict[str, Any] = {}
        stats_fn = getattr(self, "get_stats", None)
        if callable(stats_fn):
            try:
                value = stats_fn()
                if isinstance(value, dict):
                    stats = dict(value)
            except Exception:  # noqa: BLE001 - 统计面失败不反噬连接态报告
                _logger.warning(f"{type(self).__name__} get_stats 读取失败，按空摘要处理", exc=True)
        return {"is_connected": self._connected, "stats": stats}


def wire_connection_tools(provider: ConnectionToolProvider, registry: "ToolRegistry") -> None:
    """装配接线：连接态回调驱动注册表对 Provider 做工具集换血。

    连接成功经 ``registry.refresh_provider_tools`` 补注册全量，断开整体
    摘除（Provider 登记本体保留）——装配端标准写法收成单一定义。
    """
    provider.on_connection_changed = lambda _connected: registry.refresh_provider_tools(provider)


# =============================================================================
# 返回值归一化：as_tool_impl
# =============================================================================


def as_tool_impl(
    tool_name: str,
    fn: Callable[[ToolInvocation], Awaitable[Any]],
) -> ToolImpl:
    """把普通 async 函数包装成标准工具实现（简单工具正典路径的组成部分）。

    归一化规则：
    - 返回 ``ToolExecutionResult`` → 原样透传（自动补全缺省的时间戳/耗时）
    - 返回 str / None 等普通值 → 成功结果（``content=str(value)``，None → ""）
    - 抛出异常 → 失败结果（``error_message="异常类型: 信息"``，不外抛，
      异常细节记入日志）

    Args:
        tool_name: 工具名（结果的 ``tool_name`` 字段以它回显，保持溯源一致；
            与注册名形态对齐由调用方负责）
        fn: 普通 async 函数，接收 ``ToolInvocation``，返回任意值
    """

    async def _impl(invocation: ToolInvocation) -> ToolExecutionResult:
        started_ms = now_ms()
        try:
            value = await fn(invocation)
        except Exception as exc:  # noqa: BLE001 - 工具边界兜底，异常转失败结果
            finished_ms = now_ms()
            _logger.exception(f"工具 '{tool_name}' 执行抛出异常: {type(exc).__name__}: {exc}")
            return ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                error_message=f"{type(exc).__name__}: {exc}",
                timestamp_ms=finished_ms,
                duration_ms=finished_ms - started_ms,
            )
        if isinstance(value, ToolExecutionResult):
            if value.timestamp_ms == 0:
                value.timestamp_ms = now_ms()
            if value.duration_ms == 0:
                value.duration_ms = now_ms() - started_ms
            return value
        finished_ms = now_ms()
        return ToolExecutionResult(
            tool_name=tool_name,
            success=True,
            content=str(value) if value is not None else "",
            timestamp_ms=finished_ms,
            duration_ms=finished_ms - started_ms,
        )

    return _impl


# =============================================================================
# 工厂：make_provider_from_specs
# =============================================================================


@dataclass(slots=True)
class _SpecImplProvider(BaseToolProvider):
    """由 ``make_provider_from_specs`` 返回的固定 Provider。"""

    name: str
    spec_impl_pairs: List[tuple[ToolSpec, ToolImpl]]  # noqa: UP006 ——slots + List 在 3.12 兼容
    fallback_result_factory: Optional[Callable[[ToolInvocation], ToolExecutionResult]] = None
    category: str = ""

    def list_tools(self) -> Iterable[ToolSpec]:
        return [spec for spec, _impl in self.spec_impl_pairs]

    async def invoke(self, invocation: ToolInvocation) -> ToolExecutionResult:
        for spec, impl in self.spec_impl_pairs:
            # 调用方使用的就是派生全名（<provider>_<工具名>），等值对照分发
            if spec.full_name == invocation.tool_name:
                return await impl(invocation)
        # 未知：兜底失败（不抛）
        if self.fallback_result_factory is not None:
            return self.fallback_result_factory(invocation)
        return ToolExecutionResult(
            tool_name=invocation.tool_name,
            success=False,
            error_message=f"工具 '{invocation.tool_name}' 不属于 Provider '{self.name}'",
        )


def make_provider_from_specs(
    name: str,
    spec_impl_pairs: List[tuple[ToolSpec, ToolImpl]],  # noqa: UP006 ——见上
    category: str = "",
) -> ToolProvider:
    """用一组 ``(spec, impl)`` 构造一个固定的 Provider。

    简单工具正典路径：spec + 函数（经 ``as_tool_impl`` 包装）+ 本工厂 +
    装配处一行 ``register_provider``。适用于内置工具（无状态、轻）；
    GameAgent/MCP 推荐手写类实现 ``BaseToolProvider``
    （多状态/多步骤/有外部连接）。
    """
    return _SpecImplProvider(name=name, spec_impl_pairs=spec_impl_pairs, category=category)


__all__ = [
    "MCP_CATEGORY",
    "ToolProvider",
    "BaseToolProvider",
    "ConnectionToolProvider",
    "wire_connection_tools",
    "ToolImpl",
    "as_tool_impl",
    "make_provider_from_specs",
]


# 让 Pylance 不报 _ 变量未用
_ = Any
