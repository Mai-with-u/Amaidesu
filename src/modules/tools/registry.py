"""
ToolRegistry —— 工具注册中心

- 按名分发工具
- 去重（先注册保留）
- 调用失败兜底（不抛异常，返回失败 ``ToolExecutionResult``）
- 接受 ``ToolProvider`` 整体注册（Provider.list_tools 全量展开）
- 可选挂载 ``EventBus``：每次调用完成后 emit ``tool.result.<name>``，
  供 Dashboard 溯源（broadcaster 通配订阅 ``tool.result.#``）
- 可选熔断器（``ToolCircuitBreaker``，注册表持有并委托）：连续失败计数达
  阈值则摘除工具（tripped），配套 ``ToolHealthMonitor`` 做探活恢复
  （``src/modules/tools/tool_health_monitor.py``）
- 可见名单：每个 ``ToolSpec`` 自带 ``visible_to`` 字段声明可见给哪些 Agent
  （None = 默认 ``DEFAULT_VISIBLE_TO``，仅主播；fail-closed）；注册/刷新时
  注册表一律从 spec 现算名单写入，``list_tools(for_agent=...)`` 按 Agent
  计算工具列表。名单只约束可见性，``invoke()`` 不校验。

接口约定（窄面）：register（去重保留先注册）/ register_provider（注册键 = 派生
全名 + 提供者单名校验 + 记录 provider 声明的分类）
/ list_tools（for_agent 按名单计算工具列表；provider / category 过滤；运营全集
= 不传 for_agent） / list_categories / invoke（异常→error result 兜底）/
recover_tool（探活通过后复位熔断）/ probe_tool（按名定位 provider 并调用其
``health_check`` 拿回 bool）/ visible_to_of（按名查可见名单）。

运营面（提供者目录视图 / 健康快照 / Dashboard 标注投影 / 手动重连编排）不在
本类：见 ``ToolOperations``（``src/modules/tools/operations.py``，只读依赖本
类）；工具 → LLM 定义转换见 ``src/modules/tools/llm_defs.py``。
"""

from __future__ import annotations

import asyncio
import difflib
import inspect
import re
import time
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

from src.modules.events.payloads.tool_result import ToolResultPayload
from src.modules.logging import get_logger
from src.modules.tools.models import (
    TOOL_CALL_OUTCOME_CIRCUIT_TRIPPED,
    TOOL_CALL_OUTCOME_DISABLED,
    TOOL_CALL_OUTCOME_ERROR,
    TOOL_CALL_OUTCOME_SUCCESS,
    TOOL_CALL_OUTCOME_UNKNOWN_TOOL,
    ToolCallObservation,
    ToolExecutionResult,
    ToolInvocation,
    ToolSpec,
)
from src.modules.tools.provider import BaseToolProvider, ToolProvider
from src.modules.tools.tool_health_monitor import ToolCircuitBreaker, ToolHealthState
from src.modules.types.game_save import GameSave
from src.modules.types.game_situation import GameSituation

if TYPE_CHECKING:
    from src.modules.events.event_bus import EventBus

# 工具实现签名：接受 ToolInvocation，返回 await ToolExecutionResult
ToolImplCallable = Callable[[ToolInvocation], Awaitable[ToolExecutionResult]]

# 工具调用记录回调签名：接受一次调用的观测数据（场次归属与落库由回调方负责；
# registry 不感知存储细节）。落库形态见 storage 侧 ``ToolCallRecorder``。
ToolCallRecorderCallable = Callable[[ToolCallObservation], Awaitable[None]]

# 可见名单默认值：spec 未声明 visible_to 的工具只对主播可见（fail-closed）。
# 主播 Agent 是本项目核心、非热插拔（框架级事实，同 agents/factory 的
# SUPPORTED_AGENTS 常量）；绝大多数工具只属主播，特殊共享需求
# （如 vision_look_at_screen）由注册处显式声明 ``["*"]``。
DEFAULT_VISIBLE_TO: List[str] = ["streamer"]


logger = get_logger("ToolRegistry")


# =============================================================================
# 单例：默认全局注册器
# =============================================================================


_default_registry: Optional["ToolRegistry"] = None


def default_tool_registry() -> "ToolRegistry":
    """获取/创建默认注册器（进程内单例）。

    .. warning::
        **仅用于测试兼容**——生产代码禁止使用。

    生产路径应：
    1. 由组合根显式构造 ``ToolRegistry()`` 实例
    2. 调用 ``bind_core_tools(registry, config)`` 注入 L2 Provider

    该单例仅保留以兼容依赖 ``default_tool_registry()`` 的旧测试；
    ``set_default_registry(None)`` 可用于测试间重置隔离。
    """
    global _default_registry
    if _default_registry is None:
        _default_registry = ToolRegistry()
    return _default_registry


def set_default_registry(registry: Optional["ToolRegistry"]) -> None:
    """设置/清除默认注册器。

    .. warning::
        **仅用于测试兼容**——生产代码禁止使用。

    仅供测试在用例间重置默认注册器以保证隔离；
    生产路径应在组合根构造专属 registry，不依赖全局单例。
    """
    global _default_registry
    _default_registry = registry


# =============================================================================
# ToolRegistry 实现
# =============================================================================


class ToolRegistry:
    """工具注册中心。"""

    def __init__(
        self,
        event_bus: Optional["EventBus"] = None,
        *,
        failure_threshold: int = 3,
        call_recorder: Optional[ToolCallRecorderCallable] = None,
    ) -> None:
        # 按全名索引（全名 = ``spec.full_name`` 派生值，唯一实现见 models.py；
        # 首次注册优先，去重）
        self._tools: Dict[str, tuple[ToolSpec, ToolImplCallable]] = {}
        # Provider 引用（仅诊断 / 重复检测）
        self._providers: List[ToolProvider] = []
        # 提供者名 → 分类（provider 自声明；注册时记录，供 category 查询/过滤）
        self._categories: Dict[str, str] = {}
        # 停用的工具名集合：工具仍保留在注册表中（工具页可见全集），
        # 但对 LLM 不可见（list_tools 默认排除）且调用被拒绝
        self._disabled: set[str] = set()
        # 已声明停用但尚未注册的工具名（[tools].disabled_tools 中指向
        # 降级登记 Provider 的条目，如连接失败时的 vts_*）：工具日后经
        # register 进场时自动转正为停用，配置声明不因注册时序而失灵
        self._disabled_pending: set[str] = set()
        # 可选事件总线：挂载后每次调用完成 emit tool.result.<name>
        # 熔断/恢复时额外 emit tool.health.<name>
        self._event_bus = event_bus
        # 单工具熔断器（仅在 invoke 触发失败/成功后由其记录；熔断/恢复
        # 跃迁事件经其挂载的事件总线广播）
        self._health = ToolCircuitBreaker(event_bus=event_bus, failure_threshold=failure_threshold)
        # 注册名 → 所属 BaseToolProvider 实例（register_provider 时记录；
        # 探活按此直查归属，避免 provider.name 与 spec.provider 的字符串耦合）
        self._tool_owner: Dict[str, BaseToolProvider] = {}
        # 注册名 → 可见名单（注册/刷新时从 ``spec.visible_to`` 现算；None 落
        # ``DEFAULT_VISIBLE_TO``）。名单是生产侧代码事实：值为 Agent 注册名
        # 列表或 ["*"]；只约束可见性（for_agent 计算），invoke 不校验（编名
        # 直调是已知边界）。工具集刷新按当前 spec 重算，新工具天然携带
        # 自身的名单声明，不依赖注册期快照。
        self._visible_to: Dict[str, List[str]] = {}
        # 生命周期批量启停的一次性标志位（start_providers/stop_providers 幂等守卫）
        self._providers_started: bool = False
        # 可选调用记录回调（组合根注入）：invoke 出口埋点把 ToolCallObservation
        # 交给它做场次归属与落库；None = 不记录。观测旁路，失败只记 warning
        self._call_recorder = call_recorder

    # -------------------- 注册 --------------------

    def register(self, spec: ToolSpec, impl: ToolImplCallable, *, replace_existing: bool = False) -> bool:
        """注册一个工具。索引键 = ``spec.full_name``（派生值）。

        Args:
            spec: 工具声明规格
            impl: 工具执行实现
            replace_existing: True 时允许覆盖既有同名工具并重置其熔断态；
                False（默认）保持先注册保留策略，重复全名跳过并返回 False

        Returns:
            是否成功写入（写入新工具或显式替换既有工具返回 True，重复跳过返回 False）
        """
        registered_name = spec.full_name
        existing = self._tools.get(registered_name)
        if existing is not None and not replace_existing:
            logger.debug(f"工具 '{registered_name}' 已注册（保留先注册，跳过本次 provider={spec.provider}）")
            return False
        if existing is not None:
            # 显式替换旧主实现时清理旧主遗留的熔断计数，避免新提供者背负旧连接失败历史
            self._health.discard(registered_name)
            logger.info(
                f"工具 '{registered_name}' 已被显式覆盖接管"
                f"（新 provider={spec.provider}, 旧 provider={existing[0].provider}）"
            )
        self._tools[registered_name] = (spec, impl)
        # 停用声明转正：apply_disabled 先于本工具注册（连接型 Provider 降级
        # 登记后补注册）时，在此承接停用态，配置声明不因注册时序而失灵
        if registered_name in self._disabled_pending:
            self._disabled_pending.discard(registered_name)
            self._disabled.add(registered_name)
            logger.info(f"工具 '{registered_name}' 注册时承接既有的停用声明")
        logger.debug(f"工具 '{registered_name}' 已注册（provider={spec.provider}, kind={spec.kind}）")
        return True

    def register_provider(self, provider: ToolProvider, *, replace_existing: bool = False) -> int:
        """注册一个 Provider 的全部工具。返回新注册/接管数（被先注册跳过的不计）。

        命名模型：注册键 = 每个 spec 的派生全名（``<provider>_<工具名>``，
        唯一实现见 ``ToolSpec.full_name``）；spec **原样存储**（声明名保持
        裸名，不做任何改名拷贝）。provider 自声明的 ``category`` 一并记录
        （按 spec.provider 提供者名归组，供 ``list_categories()`` /
        ``list_tools(category=)`` 查询）。0 工具的 Provider 也照常登记
        （降级登记：连接失败的 MCP provider 先占位，恢复后经
        ``refresh_provider_tools`` 补注册）。

        提供者单名校验（fail-fast）：Provider 的 ``name`` 必须与其全部
        spec 的 ``provider`` 同值（同值同源）——不一致直接抛 ``ValueError``。
        这是"一个提供者一个短名"的注册期保证；探活/关闭/归属仍按对象
        引用（``_tool_owner``）工作，不依赖字符串。

        可见名单（生产侧声明）：每个 spec 自带 ``visible_to`` 字段（None =
        ``DEFAULT_VISIBLE_TO``，仅主播；共享工具由 spec 显式声明
        ``["*"]``），仅当工具实际注册或替换成功时才写入 ``_tool_owner`` 与
        ``_visible_to``；非法名单仍 fail-fast 抛 ``ValueError``。名单只约束
        可见性（``list_tools(for_agent=...)`` 按它计算工具列表）；``invoke()``
        不校验——LLM 幻觉编名直调保留工具是已知的受众治理边界。

        迁移完整性提示：传入对象非 ``BaseToolProvider`` 子类时记 WARNING
        （每次注册都记——迁移未完成的持续信号，提示补齐 BaseToolProvider 继承）。
        仍照常注册（向后兼容，不抛错）。
        """
        if provider in self._providers:
            logger.debug(f"Provider '{provider.name}' 已注册过（保留）")
            return 0
        specs = list(provider.list_tools())
        mismatched = [s for s in specs if s.provider != provider.name]
        if mismatched:
            detail = ", ".join(f"spec({s.provider!r}, {s.name!r})" for s in mismatched)
            raise ValueError(
                f"Provider 名与其 spec.provider 必须同值同源：provider.name={provider.name!r} "
                f"但声明了不同的 provider 值 [{detail}]"
            )
        if not isinstance(provider, BaseToolProvider):
            logger.warning(
                f"Provider '{provider.name}'（class={type(provider).__name__}）"
                "非 BaseToolProvider 子类，属迁移遗留，无法参与探活约定；"
                "请继承 BaseToolProvider 并按需覆写 health_check"
            )
        self._providers.append(provider)
        category = getattr(provider, "category", "") or ""
        # 分类在登记期就写入（0 工具降级登记也要可见于分类目录；显式接管时允许覆盖旧分类）
        self._record_category(provider.name, category, replace=replace_existing)
        new_count = 0
        for spec in specs:
            registered_name = spec.full_name
            validated_visible_to = self._validate_visible_to(spec.visible_to, spec.full_name)
            if not self.register(spec, provider.invoke, replace_existing=replace_existing):
                # 保留先注册时不得改写 _tool_owner 或 _visible_to，防止出现所有权与实现分裂
                continue
            new_count += 1
            self._record_category(spec.provider, category, replace=replace_existing)
            # 记录"全名 → Provider 实例"所有权：探活按此直查归属
            # （provider.name 与 spec.provider 同值同源，见注册校验）
            if isinstance(provider, BaseToolProvider):
                self._tool_owner[registered_name] = provider
            self._visible_to[registered_name] = validated_visible_to
        logger.info(f"Provider '{provider.name}' 已注册（含 {new_count} 个新工具，总数={len(self._tools)}）")
        return new_count

    def unregister_provider(self, provider: ToolProvider) -> int:
        """移除一个 Provider 及其名下全部工具；幂等（未注册 → 返回 0 不报错）。

        一致清理四类映射：``_providers``（引用）、``_tools``（工具实现）、
        ``_tool_owner``（归属）、``_visible_to``（可见名单），并连带清掉
        名下工具的熔断状态与无同名占用的分类记录——移除后工具对
        list/invoke/探活/可见性计算整体消失，不留悬挂条目。

        工具归属判定：若工具记录了 ``_tool_owner`` 对象引用，仅当归属正是本
        ``provider`` 时才摘除，防止已被同名新主接管的工具在卸载旧主时被误删；
        无 ``_tool_owner``（非 ``BaseToolProvider`` 兼容路径）时按 ``spec.provider`` 兜底。

        Returns:
            实际移除的工具数（provider 本身未注册 → 0）。
        """
        if provider not in self._providers:
            logger.debug(f"Provider '{provider.name}' 未注册，unregister 跳过（幂等）")
            return 0
        self._providers.remove(provider)
        owned = [
            name
            for name, (spec, _) in self._tools.items()
            if self._tool_owner.get(name) is provider
            or (name not in self._tool_owner and spec.provider == provider.name)
        ]
        for name in owned:
            self._tools.pop(name, None)
            self._tool_owner.pop(name, None)
            self._visible_to.pop(name, None)
            self._health.discard(name)
        if not any(p.name == provider.name for p in self._providers) and not any(
            spec.provider == provider.name for spec, _ in self._tools.values()
        ):
            self._categories.pop(provider.name, None)
        logger.info(f"Provider '{provider.name}' 已移除（摘除 {len(owned)} 个工具，总数={len(self._tools)}）")
        return len(owned)

    async def start_providers(self) -> Dict[str, bool]:
        """批量启动 Provider 生命周期（组合根在全部装配完成后调用一次）。

        对每个注册的 ``BaseToolProvider`` 调用 ``setup()``：维护外部连接的
        Provider 在其中建立连接、启动后台循环（如 VTS 建连 + 断线重连 +
        idle 动画）；无状态 Provider 沿用基类默认（no-op）。
        ``manages_own_lifecycle=True`` 的 Provider（MCP：装配期自行 setup 并
        回调收尾）跳过，避免同一连接被建立两次。

        单 Provider 失败不阻断其余（逐个异常隔离，失败记 ERROR 并入报告；
        连接型 Provider 自身应带后台重连兜底，启动失败不等于永久不可用）。
        幂等：进程内一次性——重复调用返回空报告（Provider 的 setup 亦各有
        自身短路守卫）。

        Returns:
            ``{provider名: 是否成功}``，只含本次实际调用的 Provider；
            已启动过（幂等短路）返回 ``{}``。
        """
        if self._providers_started:
            return {}
        self._providers_started = True
        report: Dict[str, bool] = {}
        for provider in list(self._providers):
            if not isinstance(provider, BaseToolProvider) or provider.manages_own_lifecycle:
                continue
            try:
                await provider.setup()
                report[provider.name] = True
            except Exception as exc:  # noqa: BLE001 — 单 Provider 隔离边界
                report[provider.name] = False
                logger.error(
                    f"Provider '{provider.name}' setup 失败（不阻断其余，交由其重连机制兜底）: "
                    f"{type(exc).__name__}: {exc}"
                )
        if report:
            ok_names = [name for name, ok in report.items() if ok]
            fail_names = [name for name, ok in report.items() if not ok]
            summary = f"Provider 生命周期启动完成: 成功 {len(ok_names)}/{len(report)}"
            if fail_names:
                summary += f"，失败: {fail_names}"
            logger.info(summary)
        return report

    async def stop_providers(self) -> None:
        """批量收尾 Provider 生命周期（停机路径调用，与 ``start_providers`` 对称）。

        对同一集合（``BaseToolProvider`` 且非自管理）逐个 ``cleanup()``，
        异常隔离不阻断其余；未启动过时跳过（装配失败中途退出的场景，
        Provider 自身无资源可释放）。MCP 的子进程关闭仍由
        ``close_mcp_providers`` 专责处理，不在此处。
        """
        if not self._providers_started:
            return
        self._providers_started = False
        for provider in list(self._providers):
            if not isinstance(provider, BaseToolProvider) or provider.manages_own_lifecycle:
                continue
            try:
                await provider.cleanup()
            except Exception as exc:  # noqa: BLE001 — 单 Provider 隔离边界
                logger.error(f"Provider '{provider.name}' cleanup 失败（继续其余）: {type(exc).__name__}: {exc}")

    def refresh_provider_tools(self, provider: ToolProvider) -> Dict[str, Any]:
        """重新登记已注册 Provider 的工具集（连接恢复 / 工具清单变化后的补注册）。

        与 ``register_provider`` 的分工：register 是首次装配（新增 Provider），
        refresh 是**常驻登记前提下的工具集换血**——摘除该 Provider 名下旧条目
        （工具 / 归属 / 可见名单；消失的工具连带清除熔断状态，存续工具保留
        "熔断待探活复位"），按 provider 当前 ``list_tools()`` 结果重新登记。
        Provider 对象与其分类记录保留（``_providers`` 不动）。
        可见名单随 spec 声明：新工具集逐 spec 现算名单写入，无需注册期快照
        或重派策略。

        前提：provider 自身的 specs 缓存已先行刷新（如 ``McpToolProvider``.
        ``reconnect`` 重拉工具清单后）才调用本方法。

        Returns:
            ``{"ok": True, "provider_id", "added": [新登记全名],
            "removed": [已消失全名], "count": 该 Provider 当前工具总数}``；
            未注册 → ``{"ok": False, "error": ...}``。spec 名单非法
            （校验不过）抛 ``ValueError``，由调用方兜底。
        """
        if provider not in self._providers:
            logger.warning(f"工具集刷新失败：未注册 Provider '{provider.name}'")
            return {"ok": False, "error": f"未注册 Provider: {provider.name}"}
        specs = list(provider.list_tools())
        mismatched = [s for s in specs if s.provider != provider.name]
        if mismatched:
            detail = ", ".join(f"spec({s.provider!r}, {s.name!r})" for s in mismatched)
            return {
                "ok": False,
                "error": f"Provider 名与其 spec.provider 必须同值同源: [{detail}]",
            }
        declared_full_names = {s.full_name for s in specs}
        old_names = self._tools_owned_by(provider)
        new_names = declared_full_names
        for name in old_names:
            self._tools.pop(name, None)
            self._tool_owner.pop(name, None)
            self._visible_to.pop(name, None)
            if name not in new_names:
                # 熔断历史只随工具消失而清除；存续工具保留"待探活复位"状态，
                # 不能借刷新把"熔断待核实"洗成"健康"（reconnect 流程随后探活）
                self._health.discard(name)
        # 分类写入保鲜（0 工具换血也不丢分类归属）
        category = getattr(provider, "category", "") or ""
        self._record_category(provider.name, category)
        # added 语义 = 新旧集合差（不是注册器去重计数——换血路径旧条目已摘除，
        # 存续工具也会重新走一遍 register）
        added = [n for n in new_names if n not in set(old_names)]
        for spec in specs:
            registered_name = spec.full_name
            validated_visible_to = self._validate_visible_to(spec.visible_to, spec.full_name)
            if not self.register(spec, provider.invoke):
                # 同名工具被其他主占用时保持先注者所有权与可见名单，不制造分裂状态
                continue
            if isinstance(provider, BaseToolProvider):
                self._tool_owner[registered_name] = provider
            self._visible_to[registered_name] = validated_visible_to
        removed = [n for n in old_names if n not in declared_full_names]
        logger.info(
            f"Provider '{provider.name}' 工具集已刷新"
            f"（旧 {len(old_names)} → 新 {len(specs)}，新增 {len(added)}，移除 {len(removed)}）"
        )
        return {
            "ok": True,
            "provider_id": provider.name,
            "added": added,
            "removed": removed,
            "count": len(specs),
        }

    def providers(self) -> List[ToolProvider]:
        """已登记 Provider 对象快照（窄接口上的只读访问器；连接健康墙等逐对象诊断消费）。

        与提供者目录视图（``ToolOperations.list_providers``，运营摘要 dict）
        的分工：这边给对象本体，供消费方调 ``connection_summary()`` 等逐对象
        观测契约；返回副本，外部不得借此改登记。
        """
        return list(self._providers)

    @staticmethod
    def _validate_visible_to(
        visible_to: Optional[List[str]],
        full_name: str,
    ) -> List[str]:
        """校验单个工具的可见名单并补默认（None 落 ``DEFAULT_VISIBLE_TO``）；非法即抛错。

        校验规则（fail-fast）：
        - 值必须是非空列表，元素为非空字符串（Agent 注册名）
        - ``"*"`` 表示全员，只能单独出现（``["*", "x"]`` 非法）
        """
        entries = visible_to if visible_to is not None else DEFAULT_VISIBLE_TO
        if not isinstance(entries, list) or not entries:
            raise ValueError(f"visible_to['{full_name}'] 必须是非空列表，得到 {entries!r}")
        if any((not isinstance(e, str)) or (not e) for e in entries):
            raise ValueError(f"visible_to['{full_name}'] 的元素必须是非空字符串，得到 {entries!r}")
        if "*" in entries and len(entries) > 1:
            raise ValueError(f"visible_to['{full_name}'] 含 '*' 时只能单独出现（全员），得到 {entries!r}")
        return list(entries)

    def _record_category(self, provider_name: str, category: str, *, replace: bool = False) -> None:
        """记录"提供者名 → 分类"映射（默认先注册保留；显式替换时允许更新分类）。"""
        if not provider_name or not category:
            return
        prev = self._categories.get(provider_name)
        if prev is None:
            self._categories[provider_name] = category
        elif prev != category:
            if replace:
                self._categories[provider_name] = category
                logger.info(f"提供者 '{provider_name}' 分类已随接管更新：'{prev}' → '{category}'")
            else:
                logger.warning(f"提供者 '{provider_name}' 分类冲突：已记录 '{prev}'，忽略新声明 '{category}'")

    # -------------------- 查询 --------------------

    def list_tools(
        self,
        provider: Optional[str] = None,
        category: Optional[str] = None,
        *,
        include_disabled: bool = False,
        include_tripped: bool = False,
        for_agent: Optional[str] = None,
        include_scoped: bool = False,
    ) -> List[ToolSpec]:
        """返回已注册工具的 spec（默认排除停用/熔断工具）。

        可见性按名单计算：
        - ``for_agent=None`` → 不做名单过滤（运营全集；Dashboard 工具页用）
        - ``for_agent="<Agent 注册名>"`` → 只返回名单包含该名或 ``["*"]``
          的工具（该 Agent 的工具列表；全体消费方统一从这里拿）

        Args:
            provider: 可选过滤（提供者标识，如 "vts" / "warudo" /
                "obs" / "vision" / "memory" / "maicraft"）；None 返回全部。
            category: 可选过滤（提供者自声明的分类，如 "avatar" /
                "studio" / "game"）；None 不按分类过滤。
            include_disabled: True 时包含已停用工具（工具页展示全集用）；
                LLM 可见性（Planner / Replier / llm_defs.to_llm_definitions）走默认
                排除路径。
            include_tripped: True 时包含熔断中的工具（Dashboard 工具页展示全集用）。
                默认排除以避免 LLM 看见已被摘除的工具。
            for_agent: 按 Agent 注册名计算工具列表（见上）；None 为运营全集。
            include_scoped: **已废弃，无效果**（保留形参兼容旧调用方；
                名单机制下全集即默认行为）。

        Returns:
            满足条件的 spec 列表（过滤条件为 AND 关系）。
        """
        specs = [spec for spec, _ in self._tools.values()]
        if not include_disabled:
            specs = [s for s in specs if s.full_name not in self._disabled]
        if not include_tripped:
            specs = [s for s in specs if not self.is_tripped(s.full_name)]
        if for_agent is not None:
            specs = [
                s
                for s in specs
                if self._is_visible_to(s.full_name, for_agent) and self._provider_ready_for(s.provider, for_agent)
            ]
        if provider is not None:
            specs = [s for s in specs if s.provider == provider]
        if category is not None:
            specs = [s for s in specs if self._categories.get(s.provider) == category]
        return specs

    def guides(self, for_agent: str) -> List[tuple[str, str]]:
        """收集对某 Agent 可见的各工具组使用说明，按提供者注册顺序返回 (提供者名, 说明)。

        只收录至少有一个工具对该 Agent 可见（未停用、未熔断）的提供者，说明为
        空串的跳过。调用方（如主播的 Planner）把它们拼进系统提示词，知道眼前这组
        工具合起来怎么用：游戏 Agent 由此告诉主播这款游戏是委派型还是遥控型，
        框架的委派类工具则只在有能接收委派的 Agent 时才给出说明。
        单个提供者读说明失败只记日志并跳过，不影响其余说明。
        """
        result: List[tuple[str, str]] = []
        for provider in self._providers:
            if not self.list_tools(provider=provider.name, for_agent=for_agent):
                continue
            guide_fn = getattr(provider, "guide_for", None)
            if not callable(guide_fn):
                continue
            try:
                text = str(guide_fn(for_agent) or "").strip()
            except Exception as exc:  # noqa: BLE001 - 单个提供者的说明失败不拖垮整份拼装
                logger.warning(f"Provider '{provider.name}' 使用说明读取失败（跳过）: {type(exc).__name__}: {exc}")
                continue
            if text:
                result.append((provider.name, text))
        return result

    def search_capabilities(
        self,
        *,
        for_agent: str,
        query: str = "",
        agent_names: Sequence[str] = (),
        agent_notes: Optional[Mapping[str, Sequence[str]]] = None,
        limit: int = 12,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """按现有工具注册与可见名单派生系统能力目录，并支持按自然语言关键词查询。

        返回 direct（当前 Agent 能直接用）、delegated（其他 Agent 能用，可转交）与
        unavailable（已注册但停用/熔断/提供方未就绪）三组；每项保留工具名、提供者、
        一句摘要与状态。descriptions 取自 ToolSpec 本身，不另维护手工能力表。
        """
        current = (for_agent or "").strip()
        all_specs = [spec for spec, _ in self._tools.values()]
        others = {name for name in agent_names if name and name != current}
        for spec in all_specs:
            for target in self._visible_to.get(spec.full_name, []) or []:
                if target not in ("*", current):
                    others.add(target)

        def _search_text(spec: ToolSpec, extra: str = "") -> str:
            parts = [spec.full_name, spec.description or "", extra]
            schema = spec.parameters_schema if isinstance(spec.parameters_schema, Mapping) else {}
            props = schema.get("properties") if isinstance(schema, Mapping) else None
            if isinstance(props, Mapping):
                for prop in props.values():
                    if isinstance(prop, Mapping):
                        parts.append(str(prop.get("description") or ""))
            return " ".join(parts).lower()

        tokens: List[str] = []
        raw_query = (query or "").strip().lower()
        if raw_query:
            for chunk in re.split(r"[\s,，。；;、!?！？()（）\[\]【】]+", raw_query):
                if not chunk:
                    continue
                tokens.append(chunk)
                if len(chunk) >= 2:
                    tokens.extend(chunk[idx : idx + 2] for idx in range(len(chunk) - 1))
            tokens = list(dict.fromkeys(tokens))

        def _score(text: str) -> int:
            if not tokens:
                return 1
            return sum(1 for token in tokens if token and token in text)

        def _spec_status(spec: ToolSpec, agent: str) -> str:
            if self.is_disabled(spec.full_name):
                return "disabled"
            if self.is_tripped(spec.full_name):
                return "tripped"
            if not self._provider_ready_for(spec.provider, agent):
                return "provider_unavailable"
            return "available"

        direct: List[tuple[int, str, str, Dict[str, Any]]] = []
        delegated: List[tuple[int, str, str, Dict[str, Any]]] = []
        unavailable: List[tuple[int, str, str, Dict[str, Any]]] = []
        for spec in all_specs:
            text = _search_text(spec)
            score = _score(text)
            if score <= 0:
                continue
            visible_to_current = self._is_visible_to(spec.full_name, current)
            if visible_to_current:
                status = _spec_status(spec, current)
                item = {
                    "tool": spec.full_name,
                    "provider": spec.provider,
                    "summary": str(spec.description or "").strip().split("。", 1)[0][:160],
                    "status": status,
                    "execution": "direct",
                }
                bucket = direct if status == "available" else unavailable
                bucket.append((score, spec.full_name, current, item))
            for other in sorted(others):
                if not self._is_visible_to(spec.full_name, other):
                    continue
                status = _spec_status(spec, other)
                item = {
                    "tool": spec.full_name,
                    "provider": spec.provider,
                    "agent": other,
                    "summary": str(spec.description or "").strip().split("。", 1)[0][:160],
                    "status": status,
                    "execution": "delegated",
                }
                bucket = delegated if status == "available" else unavailable
                bucket.append((score, spec.full_name, other, item))

        notes_by_agent = dict(agent_notes or {})
        for owner, notes in notes_by_agent.items():
            if owner == current:
                bucket = direct
                item_status = "available"
            elif owner in others:
                bucket = delegated
                item_status = "available"
            else:
                continue
            for note in notes:
                text = str(note or "").strip()
                if not text:
                    continue
                score = _score(text.lower())
                if score <= 0:
                    continue
                item = {
                    "tool": "",
                    "provider": owner,
                    "agent": owner,
                    "summary": text[:200],
                    "status": item_status,
                    "execution": "direct" if owner == current else "delegated",
                }
                bucket.append((score, "ability_note", owner, item))

        def _sorted(bucket: List[tuple[int, str, str, Dict[str, Any]]]) -> List[Dict[str, Any]]:
            ordered = sorted(bucket, key=lambda row: (-row[0], row[2], row[1]))[: max(1, int(limit))]
            return [row[3] for row in ordered]

        return {
            "direct": _sorted(direct),
            "delegated": _sorted(delegated),
            "unavailable": _sorted(unavailable),
        }

    def current_saves(self, for_agent: str) -> Dict[str, GameSave]:
        """对某 Agent 可见的各游戏眼下在哪个存档里：提供者名 → ``GameSave``。

        只收分存档的游戏（提供者有 ``current_save`` 且给出了 ``GameSave``）；不分存档的
        游戏、没启用或全部工具不可见的提供者不在结果里，读方按"不分存档"处理。存档只随
        人在游戏里的操作慢慢变，读它不触发任何动作——和 ``guides`` 一样是只读的发现信息。
        单个提供者读取失败只记日志并跳过。
        """
        result: Dict[str, GameSave] = {}
        for provider in self._providers:
            save_fn = getattr(provider, "current_save", None)
            if not callable(save_fn):
                continue
            if not self.list_tools(provider=provider.name, for_agent=for_agent):
                continue
            try:
                save = save_fn()
            except Exception as exc:  # noqa: BLE001 - 单个游戏读不到存档只当它不分存档
                logger.warning(f"Provider '{provider.name}' 当前存档读取失败（跳过）: {type(exc).__name__}: {exc}")
                continue
            if isinstance(save, GameSave):
                result[provider.name] = save
        return result

    def current_situations(self, for_agent: str) -> Dict[str, GameSituation]:
        """对某 Agent 可见的各游戏眼下的情境（离哪些记住的地点多远）：提供者名 → ``GameSituation``。

        与 ``current_saves`` 同一口径：只收给出了情境的提供者，没启用或全部工具不可见的不收；
        情境由游戏 Agent 从已有缓存现算，读它不触发任何动作、不向游戏发请求。
        单个提供者读取失败只记日志并跳过。
        """
        result: Dict[str, GameSituation] = {}
        for provider in self._providers:
            situation_fn = getattr(provider, "current_situation", None)
            if not callable(situation_fn):
                continue
            if not self.list_tools(provider=provider.name, for_agent=for_agent):
                continue
            try:
                situation = situation_fn()
            except Exception as exc:  # noqa: BLE001 - 单个游戏读不到情境只当这次没有
                logger.warning(f"Provider '{provider.name}' 当前情境读取失败（跳过）: {type(exc).__name__}: {exc}")
                continue
            if isinstance(situation, GameSituation):
                result[provider.name] = situation
        return result

    def _is_visible_to(self, full_name: str, agent_name: str) -> bool:
        """名单判定：未声明（不在表中）= 默认名单（仅主播）；声明则须命中该 Agent 名或 "*"。"""
        entries = self._visible_to.get(full_name)
        if entries is None:
            return agent_name in DEFAULT_VISIBLE_TO
        return "*" in entries or agent_name in entries

    def _provider_ready_for(self, provider_name: str, agent_name: str) -> bool:
        """提供者按运行期装配态决定是否向 ``agent_name`` 的 LLM 工具表暴露工具。

        例如没有可接收委派的业务 Agent 启用时，框架委派提供者对主播返回 False，
        纯杂谈场不会把委派四件挂进 Planner 请求；直连 invoke 与运营全集不受影响。
        """
        for provider in self._providers:
            if provider.name != provider_name:
                continue
            check = getattr(provider, "has_tools_for", None)
            if not callable(check):
                return True
            try:
                return bool(check(agent_name))
            except Exception as exc:  # noqa: BLE001 - 单个提供者探测失败按可见降级
                logger.warning(f"Provider '{provider.name}' 工具可用性判断失败（按可见处理）: {exc}")
                return True
        return True

    def list_categories(self) -> List[str]:
        """返回当前已注册提供者声明的全部分类（去重、按名排序）。

        分类由 provider 注册时自声明（ToolProvider.category）；本方法暴露
        给后端查询（如 Dashboard 工具管理页按分类分组）。
        """
        return sorted({c for c in self._categories.values() if c})

    def get(self, name: str) -> Optional[ToolSpec]:
        """按名查 spec。"""
        pair = self._tools.get(name)
        return pair[0] if pair is not None else None

    def has(self, name: str) -> bool:
        """是否存在指定工具。"""
        return name in self._tools

    def category_of(self, name: str) -> str:
        """返回工具所属提供者声明的分类（未知工具 / 未声明返回空串）。"""
        spec = self.get(name)
        if spec is None:
            return ""
        return self._categories.get(spec.provider, "")

    def visible_to_of(self, full_name: str) -> List[str]:
        """返回工具的可见名单（未声明 = 默认名单，返回 ``DEFAULT_VISIBLE_TO`` 快照）。

        供运营面（Dashboard 等）标注"这个工具谁能看见"。名单只约束
        可见性，``invoke()`` 不校验（编名直调是已知边界）。
        """
        entries = self._visible_to.get(full_name)
        return list(entries) if entries is not None else list(DEFAULT_VISIBLE_TO)

    # -------------------- 停用 --------------------

    def apply_disabled(self, names: Iterable[str]) -> int:
        """整体设置停用集合（组合根装配完成后调用）。

        未匹配任何已注册工具的条目进入**待生效集**（``_disabled_pending``）：
        连接型 Provider 降级登记（连接失败先注册 0 工具、连接成功后补注册）
        时，指向其工具的停用条目在声明期尚未注册——进待生效集，待工具注册
        时自动转正为停用，配置声明不因注册时序而失灵。长期不注册仍可能是
        工具改名/拼错，记 warning 提示排查。

        Returns:
            已注册且立即生效的停用工具数（待生效集不计入）。
        """
        name_set = set(names)
        self._disabled = {n for n in name_set if n in self._tools}
        self._disabled_pending = name_set - self._disabled
        unmatched = sorted(self._disabled_pending)
        if unmatched:
            logger.warning(
                f"停用列表中有 {len(unmatched)} 个未注册工具（可能已改名或拼错；"
                f"连接型 Provider 降级登记时属预期，注册后自动生效）: {unmatched}"
            )
        if self._disabled:
            logger.info(f"ToolRegistry 已停用 {len(self._disabled)} 个工具: {sorted(self._disabled)}")
        return len(self._disabled)

    def is_disabled(self, name: str) -> bool:
        """工具是否处于停用状态。"""
        return name in self._disabled

    @property
    def disabled_tools(self) -> List[str]:
        """当前停用的工具名（排序后快照）。"""
        return sorted(self._disabled)

    # -------------------- 调用 --------------------

    async def invoke(self, invocation: ToolInvocation) -> ToolExecutionResult:
        """调用工具。永远不抛异常（未知/失败 → 失败 result）。

        注意：实施方返回的已经是 ToolExecutionResult；此处只做包一层 +
        未找到时兜底。挂载了 EventBus 时，找到工具并执行完成（无论成败）
        都会 emit ``tool.result.<name>``；emit 失败不影响调用结果。

        五条返回路径（未知/停用/熔断短路/执行成功或失败/执行异常）每条恰好
        产出一条观测记录：构造时注入了 ``call_recorder`` 回调时，把
        ``ToolCallObservation`` 交给它做场次归属与落库；记录是观测旁路，
        回调失败只记 warning，不影响返回值与事件行为。

        熔断器联动：
        - 未知/停用短路返回 **不** 触达健康状态（与旧契约一致）
        - 熔断短路返回 **不** emit ``tool.result.<name>``（与未知/停用短路一致）
        - 实施方成功或明确业务拒绝 → 重置 ``consecutive_failures`` 为 0
        - 执行故障（含抛异常和未分类失败）→ ``consecutive_failures += 1``、记 ``last_error``，
          达到阈值且未跳闸 → 标记 tripped、emit ``tool.health.<name>``（state=open）
        """
        started_ms = int(time.time() * 1000)
        result, outcome, tool_name = await self._invoke_dispatch(invocation)
        await self._record_tool_call(invocation, result, outcome, tool_name, started_ms)
        return result

    async def _invoke_dispatch(self, invocation: ToolInvocation) -> tuple[ToolExecutionResult, str, str]:
        """原 invoke 方法体：按五条路径分发并返回 ``(结果, 结局, 工具名)``。

        结局取值：``unknown_tool`` / ``disabled`` / ``circuit_tripped``（三条
        短路拒回，工具名用请求里的名字）与 ``success`` / ``error``（真实执行，
        工具名用注册全名）。分发行为与记录埋点引入前逐字一致。
        """
        pair = self._tools.get(invocation.tool_name)
        if pair is None:
            logger.warning(
                f"ToolRegistry 未找到工具 '{invocation.tool_name}'（source={invocation.source or 'unknown'}）"
            )
            # 用 0.6 的相似度截止（difflib 默认值，约需过半字符序列重合才命中），
            # 避免过松时把不相关的工具名也当作纠正建议误导模型
            close_matches = difflib.get_close_matches(invocation.tool_name, self._tools.keys(), n=1, cutoff=0.6)
            error_message = f"未知工具: '{invocation.tool_name}'"
            if close_matches:
                error_message += f"，你是不是要 '{close_matches[0]}'？"
            return (
                ToolExecutionResult(
                    tool_name=invocation.tool_name,
                    success=False,
                    error_message=error_message,
                    timestamp_ms=int(time.time() * 1000),
                ),
                TOOL_CALL_OUTCOME_UNKNOWN_TOOL,
                invocation.tool_name,
            )
        if invocation.tool_name in self._disabled:
            logger.warning(f"工具 '{invocation.tool_name}' 已停用，拒绝调用（source={invocation.source or 'unknown'}）")
            return (
                ToolExecutionResult(
                    tool_name=invocation.tool_name,
                    success=False,
                    error_message=f"工具 '{invocation.tool_name}' 已停用（可在 Web UI 工具页重新启用）",
                    timestamp_ms=int(time.time() * 1000),
                ),
                TOOL_CALL_OUTCOME_DISABLED,
                invocation.tool_name,
            )
        if self.is_tripped(invocation.tool_name):
            logger.warning(f"工具 '{invocation.tool_name}' 已熔断，拒绝调用（source={invocation.source or 'unknown'}）")
            return (
                ToolExecutionResult(
                    tool_name=invocation.tool_name,
                    success=False,
                    error_message="工具已熔断，探活恢复中",
                    timestamp_ms=int(time.time() * 1000),
                ),
                TOOL_CALL_OUTCOME_CIRCUIT_TRIPPED,
                invocation.tool_name,
            )
        spec, impl = pair
        try:
            result = await impl(invocation)
        except Exception as exc:  # noqa: BLE001 - 兜底边界
            logger.error(
                f"ToolRegistry 调用工具 '{invocation.tool_name}' 时抛出异常: {exc}",
                exc=True,
            )
            result = ToolExecutionResult(
                tool_name=invocation.tool_name,
                success=False,
                error_message=f"{type(exc).__name__}: {exc}",
                timestamp_ms=int(time.time() * 1000),
            )
        await self._health.record(spec, result)
        await self._emit_tool_result(spec, result, invocation)
        outcome = TOOL_CALL_OUTCOME_SUCCESS if result.success else TOOL_CALL_OUTCOME_ERROR
        return result, outcome, spec.full_name

    async def _record_tool_call(
        self,
        invocation: ToolInvocation,
        result: ToolExecutionResult,
        outcome: str,
        tool_name: str,
        started_ms: int,
    ) -> None:
        """出口埋点：把本次调用交给注入的记录回调；任何失败只记 warning（观测旁路）。"""
        if self._call_recorder is None:
            return
        ended_ms = int(time.time() * 1000)
        observation = ToolCallObservation(
            tool_name=tool_name,
            outcome=outcome,
            caller_source=invocation.source or "",
            invoking_agent=invocation.invoking_agent or "",
            round_id=invocation.round_id or "",
            started_ms=started_ms,
            ended_ms=ended_ms,
            duration_ms=max(0, ended_ms - started_ms),
            error_message=result.error_message or "",
        )
        try:
            await self._call_recorder(observation)
        except Exception as exc:  # noqa: BLE001 - 观测旁路，不反噬调用方
            logger.warning(f"工具调用记录落库失败（工具: {tool_name}）: {exc}")

    async def _emit_tool_result(self, spec: ToolSpec, result: ToolExecutionResult, invocation: ToolInvocation) -> None:
        """广播工具结果事件（``tool.result.<name>``）；任何失败仅记日志。

        调用上下文（round_id / caller_source）从 invocation 透传进 payload，
        供观察器区分工具调用的归属轮次与 Agent。``event_extras`` 仅展示
        附加字段，同样只进 payload，模型可见内容与结果本体不含它。
        """
        if self._event_bus is None:
            return
        try:
            if isinstance(result.structured_content, dict):
                result_data: Dict[str, Any] = result.structured_content
            else:
                result_data = {"content": result.content}
            images = sum(1 for block in result.blocks if block.kind == "image")
            if images:
                # 图片内容块（如 MCP 工具另带的画面）只给模型看：事件与诊断记录里写一句带了几张图，
                # 不抄 base64；结构化结果本身带着的字段照旧（新字典，不改写工具结果）
                result_data = {**result_data, "attached_images": f"带了 {images} 张图（原图不进事件）"}
            if result.event_extras:
                # 仅展示附加字段（如改前快照）只随事件广播：工具自身字段优先，附加字段只补空缺不覆盖同名键
                result_data = {**result.event_extras, **result_data}
            payload = ToolResultPayload(
                tool_name=result.tool_name,
                round_id=invocation.round_id or None,
                caller_source=invocation.source or None,
                status="success" if result.success else "error",
                arguments=dict(invocation.arguments or {}),
                result=result_data,
                error_message=result.error_message,
                timestamp_ms=result.timestamp_ms or int(time.time() * 1000),
            )
            await self._event_bus.emit(spec.resolve_result_event(), payload, source="ToolRegistry")
        except Exception as exc:  # noqa: BLE001 - 观测旁路，不反噬调用方
            logger.warning(f"tool.result 事件广播失败（工具: {spec.full_name}）: {exc}")

    # -------------------- 熔断器（委托 ToolCircuitBreaker） --------------------

    def is_tripped(self, name: str) -> bool:
        """工具是否处于熔断状态（熔断器状态见 ``ToolCircuitBreaker``）。"""
        return self._health.is_tripped(name)

    @property
    def tripped_tools(self) -> List[str]:
        """当前熔断中的工具名（排序快照，供 ToolHealthMonitor 遍历）。"""
        return self._health.tripped_tools

    def health_state_of(self, name: str) -> Optional[ToolHealthState]:
        """取单工具熔断器状态本体（只读；不存在返回 None，不懒初始化）。

        给 ``ToolHealthMonitor`` 等内部消费方一条**类型化**状态通道——探活
        循环据此读 ``tripped_at_ms`` 等字段，不经过 ``tool_health_snapshot``
        的 dashboard dict 形状（那是渲染协议，不是内部协议）。
        """
        return self._health.state_of(name)

    def recover_tool(self, name: str) -> bool:
        """手动/探活通过时复位熔断器；返回是否真做了恢复动作（委托熔断器）。"""
        return self._health.recover(name)

    async def probe_tool(self, tool_name: str) -> bool:
        """对指定工具调用其所属 provider 的 ``health_check``。

        归属解析走 ``_tool_owner``（注册时记录的"全名 → Provider 实例"
        映射），按对象引用直查，不做名字字符串匹配（provider.name 与
        spec.provider 同值同源，见 ``register_provider`` 校验）。

        工具未经 ``register_provider`` 注册（如 ``register()`` 直注册的
        裸函数）时无归属 provider，按基类默认语义返回 True——"无可检查
        之物，让流量决定"：熔断后冷却期满即恢复，再失败再熔断。

        探活过程异常按不健康处理（warning 日志携带类型 + 消息，返回 False）。

        Returns:
            True = 当前可用（或无归属 provider、无检查必要）；
            False = 不可用或探活异常。
        """
        owner = self._tool_owner.get(tool_name)
        if owner is None:
            return True
        try:
            return bool(await owner.health_check())
        except Exception as exc:  # noqa: BLE001 - 探活异常=不健康，不上抛
            logger.warning(
                f"probe_tool: provider '{owner.name}' health_check 异常（{type(exc).__name__}: {exc}），按不健康处理"
            )
            return False

    def _tools_owned_by(self, provider: ToolProvider) -> List[str]:
        """列出归属指定 Provider 的全部已注册工具名（按 ``_tool_owner`` 反查）。

        复用 ``_tool_owner`` 反向索引：O(N) 单次扫描，未额外维护反向表——
        注册表量级（数百）下单次扫描成本可忽略，避免给热路径加状态。
        用于 ``ToolOperations.reconnect_provider`` 在重连成功后遍历归属工具
        做探活 + 熔断复位（同包内部协议，非公开查询接口）。
        """
        return [name for name, owner in self._tool_owner.items() if owner is provider]

    def provider_of_tool(self, full_name: str) -> Optional[ToolProvider]:
        """按工具全名查归属 Provider 实例（``_tool_owner`` 直查；未知返回 None）。

        供任务跟踪循环定位受理工具的执行侧（查询/通知适配器挂在该
        provider 上）；与 ``probe_tool`` 的归属解析同口径。
        """
        return self._tool_owner.get(full_name)

    async def invoke_many(
        self,
        invocations: Iterable[ToolInvocation],
    ) -> List[ToolExecutionResult]:
        """批量调用（gather 并发）。"""
        invs = list(invocations)
        if not invs:
            return []
        return await asyncio.gather(*[self.invoke(inv) for inv in invs])

    # -------------------- 元信息 --------------------

    def __len__(self) -> int:
        return len(self._tools)

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name in self._tools

    def clear(self) -> None:
        """清空所有注册（主要用于测试）。"""
        self._tools.clear()
        self._providers.clear()
        self._categories.clear()
        self._disabled.clear()
        self._disabled_pending.clear()
        self._health.clear()
        self._tool_owner.clear()
        self._visible_to.clear()
        logger.debug("ToolRegistry 已清空")

    # 兼容 inspect / debug
    def __repr__(self) -> str:
        tripped = len(self.tripped_tools)
        return f"<ToolRegistry tools={len(self._tools)} providers={len(self._providers)} tripped={tripped}>"


__all__ = ["ToolRegistry", "default_tool_registry", "set_default_registry"]


# Pylance: 暴露 inspect 工具（避免 unused-import 警告）
_ = inspect
