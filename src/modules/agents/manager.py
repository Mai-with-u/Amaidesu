"""
AgentManager —— 框架 Agent 统一管理

- 注册 Agent（按名；重复 → 跳过后注册）
- 统一启动 / 停止 / cleanup
- 心跳 + 监控 + 可重建性（崩溃重启前提）

工具聚合责任边界：
- Agent 子类在 ``_on_start`` / ``_register_tools`` 内部构造 ToolProvider 并调用
  ``registry.register_provider(...)``（所有权内聚到 Agent 包内）。
- AgentManager 仅提供 ``audit_tools(registry)`` 纯只读审计：列出 Agent 已声明
  但 registry 未注册的工具名，便于组合根在启动后日志告警。
- 不提供 ``register_all_tools`` / ``collect_tool_specs`` —— 框架侧合成占位
  实现桥接会污染真实注册路径，违反 Agent 主体性。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from typing import Any, Dict, List, Optional

from src.modules.agents.base import AgentState, BaseAgent
from src.modules.agents.deps import AgentDeps
from src.modules.config.core_schemas import AgentSupervisorConfig
from src.modules.logging import get_logger
from src.modules.utils.time_utils import now_ms
from src.modules.tools.registry import ToolRegistry

logger = get_logger("AgentManager")


@dataclass(slots=True)
class AgentRegistration:
    """Agent 注册项（name → agent 实例 + 元数据）"""

    name: str
    agent: BaseAgent
    description: str = ""
    registered_at_ms: int = 0
    spec_provider: str = "framework"  # 工具来源溯源标记


class AgentManager:
    """统一管理：注册 / 启动 / 监控 / 重启所有 Agent。

    Attributes:
        tool_registry: 构造时注入的默认 ``ToolRegistry``；传给
            ``enable_agent`` 时如未显式覆盖则用此成员（Dashboard 动态启停
            场景可能不传 tool_registry，回退到成员避免 Agent 拿 None）。
        rundown_repo / chat_repo / sessions_repo / topic_repo / viewer_repo /
        commitments_repo / archive_repo / memory_index_repo / event_repo: 构造时注入的默认仓储
        （直播对话历史的单一事实源在 live_chat 表，StreamerAgent 的历史
        读取 / 后台维护 / 收播整理依赖它们。回退语义同 tool_registry
        ——Dashboard 动态启用不传时回退成员，避免 Agent 拿 None 降级）。
        embedding_setup: 嵌入服务装配结果（主播的记忆索引任务用；动态启用时同样回退到它）
        memory_cue_log_repo: 记忆线索记录仓储（主播的被动想起写；动态启用时同样回退到它）
        game_player_repo: 游戏里的人仓储（主播的玩家线索读；动态启用时同样回退到它）
        social_fact_repo: 游戏社交事实仓储（主播的社交事实工具、参考段与回忆；动态启用时同样回退到它）
        creature_repo: 构造时注入的默认生物名册仓储（Minecraft Agent 跨场次记得同伴）
        work_docs_repo: 构造时注入的默认游戏工作文档仓储（Minecraft Agent 跨重启按存档保留笔记与待办）
        problem_feedback_repo: 构造时注入的默认游戏问题反馈仓储（Minecraft Agent 的问题反馈工具读写；动态启用时同样回退到它）
        privacy_service: 删除/遮蔽服务（回忆工具与线索推送按它遮名、核对遗忘命令）
    """

    def __init__(
        self,
        *,
        tool_registry: Optional[ToolRegistry] = None,
        rundown_repo: Optional[Any] = None,
        rundown_instance_repo: Optional[Any] = None,
        rundown_transition_repo: Optional[Any] = None,
        chat_repo: Optional[Any] = None,
        sessions_repo: Optional[Any] = None,
        topic_repo: Optional[Any] = None,
        viewer_repo: Optional[Any] = None,
        commitments_repo: Optional[Any] = None,
        archive_repo: Optional[Any] = None,
        memory_index_repo: Optional[Any] = None,
        embedding_setup: Optional[Any] = None,
        memory_cue_log_repo: Optional[Any] = None,
        game_player_repo: Optional[Any] = None,
        social_fact_repo: Optional[Any] = None,
        talk_card_repo: Optional[Any] = None,
        event_repo: Optional[Any] = None,
        creature_repo: Optional[Any] = None,
        work_docs_repo: Optional[Any] = None,
        problem_feedback_repo: Optional[Any] = None,
        privacy_service: Optional[Any] = None,
        storage_recorder: Optional[Any] = None,
        lead_coordinator: Optional[Any] = None,
        maigo_bridge: Optional[Any] = None,
        supervisor_config: Optional[AgentSupervisorConfig] = None,
    ) -> None:
        self._agents: Dict[str, AgentRegistration] = {}
        # enable 时记住的构造入参（name → kwargs 字典，含 config 与基建透传）；
        # rebuild 按它经同一构造路径重建实例
        self._enable_args: Dict[str, Dict[str, Any]] = {}
        self._tool_registry = tool_registry
        self._rundown_repo = rundown_repo
        self._rundown_instance_repo = rundown_instance_repo
        self._rundown_transition_repo = rundown_transition_repo
        self._chat_repo = chat_repo
        self._sessions_repo = sessions_repo
        self._topic_repo = topic_repo
        self._viewer_repo = viewer_repo
        self._commitments_repo = commitments_repo
        self._archive_repo = archive_repo
        self._memory_index_repo = memory_index_repo
        self._embedding_setup = embedding_setup
        self._memory_cue_log_repo = memory_cue_log_repo
        self._game_player_repo = game_player_repo
        self._social_fact_repo = social_fact_repo
        self._talk_card_repo = talk_card_repo
        self._event_repo = event_repo
        self._creature_repo = creature_repo
        self._work_docs_repo = work_docs_repo
        self._problem_feedback_repo = problem_feedback_repo
        self._privacy_service = privacy_service
        self._storage_recorder = storage_recorder
        self._lead_coordinator = lead_coordinator
        self._maigo_bridge = maigo_bridge
        self._lock = asyncio.Lock()
        # ----- 守护（心跳巡检 + 自动重建 + 风暴保护）-----
        self._supervisor_config = supervisor_config if supervisor_config is not None else AgentSupervisorConfig()
        self._supervisor_task: Optional["asyncio.Task[None]"] = None
        # name → 时间窗内重建失败时刻列表（毫秒时间戳；风暴保护计数）
        self._rebuild_failures: Dict[str, List[int]] = {}
        # 达到失败上限后停止自动重建的 Agent 名（人工介入前不再重试）
        self._supervisor_quarantined: set[str] = set()

    # -------------------- 注册 --------------------

    def register(
        self,
        agent: BaseAgent,
        *,
        description: Optional[str] = None,
        spec_provider: str = "framework",
    ) -> bool:
        """注册一个 Agent。

        Args:
            agent: BaseAgent 实例
            description: 显示描述（默认用 agent.description）
            spec_provider: 工具来源溯源（"framework" / Agent 名；"mcp" 预留枚举值，暂无实现）
        """
        if not agent.name:
            logger.warning(
                f"Agent 缺少 name（class={type(agent).__name__}），由 AgentManager 注册时显式拒绝；"
                f"请在子类显式声明 name = 'xxx'"
            )
            return False
        if agent.name in self._agents:
            logger.debug(f"Agent '{agent.name}' 已注册，跳过")
            return False

        self._agents[agent.name] = AgentRegistration(
            name=agent.name,
            agent=agent,
            description=description or agent.description,
            registered_at_ms=now_ms(),
            spec_provider=spec_provider,
        )
        logger.info(f"Agent '{agent.name}' 已注册 (spec_provider={spec_provider})")
        # 名册新增成员后刷新依赖名册的工具提供者（如 framework 工具的可见名单与候选枚举）
        self._refresh_roster_dependent_providers()
        return True

    def unregister(self, name: str) -> bool:
        """从管理器移除（仅当已停止时）。"""
        reg = self._agents.get(name)
        if reg is None:
            return False
        if reg.agent.state not in (AgentState.STOPPED, AgentState.CREATED, AgentState.ERRORED):
            logger.warning(f"Agent '{name}' 未停止，不能 unregister（state={reg.agent.state}）")
            return False
        self._agents.pop(name, None)
        logger.info(f"Agent '{name}' 已从管理器移除")
        # 名册移除成员后同步刷新依赖名册的工具提供者，摘除失效动态工具
        self._refresh_roster_dependent_providers()
        return True

    def _refresh_roster_dependent_providers(self) -> None:
        """名册变化后刷新声明 ``syncs_with_agent_roster=True`` 的已注册 Provider 工具集。"""
        registry = self._tool_registry
        if registry is None:
            return
        providers_fn = getattr(registry, "providers", None)
        refresh_fn = getattr(registry, "refresh_provider_tools", None)
        if not (callable(providers_fn) and callable(refresh_fn)):
            return
        for provider in providers_fn():
            if not getattr(provider, "syncs_with_agent_roster", False):
                continue
            try:
                refresh_fn(provider)
            except Exception as exc:  # noqa: BLE001 - 单提供者刷新失败不阻断名册变更
                logger.warning(
                    f"Agent 名册变更后刷新 Provider '{getattr(provider, 'name', '?')}' 工具集失败: {exc}",
                    exc=True,
                )

    # -------------------- 查询 --------------------

    def list_agents(self) -> List[str]:
        return list(self._agents.keys())

    def list_running(self) -> List[str]:
        return [name for name, reg in self._agents.items() if reg.agent.state == AgentState.RUNNING]

    @property
    def descriptions(self) -> Dict[str, str]:
        """注册名 → 描述字典（dashboard 组件清单等展示面消费）。"""
        return {name: reg.description for name, reg in self._agents.items()}

    # -------------------- 动态启停（Dashboard 组件管理调用） --------------------

    def get_agent_by_name(self, name: str) -> Optional[BaseAgent]:
        """按注册名查找已加载的 Agent 实例（段名=注册名）。

        本类唯一的查名 API（外部统一走此入口）。
        """
        reg = self._agents.get(name)
        return reg.agent if reg is not None else None

    @property
    def tool_registry(self) -> Optional[ToolRegistry]:
        """默认工具注册中心（构造时注入；可能为 None）。"""
        return self._tool_registry

    @property
    def lead_coordinator(self) -> Optional[Any]:
        """默认动态主从协调器（组合根单例；动态启用/重建时回退补齐）。"""
        return self._lead_coordinator

    def set_lead_coordinator(self, lead_coordinator: Optional[Any]) -> None:
        """绑定默认动态主从协调器（供组合根在构造协调器后回填，确保动态启停/重建拿到同一单例）。"""
        self._lead_coordinator = lead_coordinator

    async def start_agent(self, name: str) -> bool:
        """启动（或重启）单个已注册 Agent。"""
        reg = self._agents.get(name)
        if reg is None:
            return False
        if reg.agent.state == AgentState.RUNNING:
            return True
        try:
            await reg.agent.start()
        except Exception as exc:  # noqa: BLE001 - 边界
            logger.exception(f"Agent '{name}' 单实例启动失败: {exc}")
            return False
        return reg.agent.state == AgentState.RUNNING

    async def stop_agent(self, name: str) -> bool:
        """停止单个 Agent：调用 stop()（不 unregister）。"""
        reg = self._agents.get(name)
        if reg is None:
            return False
        try:
            await reg.agent.stop()
        except Exception as exc:  # noqa: BLE001 - 边界
            logger.exception(f"Agent '{name}' 单实例停止失败: {exc}")
            return False
        return True

    def _resolve_deps(self, deps: Optional[AgentDeps]) -> AgentDeps:
        """把 enable 调用方的 deps 与本管理器构造时注入的成员默认合成有效值。

        仓储与注册表类字段：显式传入的项覆盖成员默认，未传入（None）回落
        成员——Dashboard 动态启停只传少数几项时，回退保证 Agent 不拿 None。
        其余服务对象字段无成员默认，原样透传。产出交给工厂；``_enable_args``
        存档仍存调用方原始 deps（重建时重走一次同样的回退）。
        """
        d = deps if deps is not None else AgentDeps()
        return replace(
            d,
            tool_registry=d.tool_registry if d.tool_registry is not None else self._tool_registry,
            rundown_repo=d.rundown_repo if d.rundown_repo is not None else self._rundown_repo,
            rundown_instance_repo=(
                d.rundown_instance_repo if d.rundown_instance_repo is not None else self._rundown_instance_repo
            ),
            rundown_transition_repo=(
                d.rundown_transition_repo if d.rundown_transition_repo is not None else self._rundown_transition_repo
            ),
            chat_repo=d.chat_repo if d.chat_repo is not None else self._chat_repo,
            sessions_repo=d.sessions_repo if d.sessions_repo is not None else self._sessions_repo,
            topic_repo=d.topic_repo if d.topic_repo is not None else self._topic_repo,
            viewer_repo=d.viewer_repo if d.viewer_repo is not None else self._viewer_repo,
            commitments_repo=(d.commitments_repo if d.commitments_repo is not None else self._commitments_repo),
            archive_repo=d.archive_repo if d.archive_repo is not None else self._archive_repo,
            memory_index_repo=(d.memory_index_repo if d.memory_index_repo is not None else self._memory_index_repo),
            embedding_setup=d.embedding_setup if d.embedding_setup is not None else self._embedding_setup,
            memory_cue_log_repo=(
                d.memory_cue_log_repo if d.memory_cue_log_repo is not None else self._memory_cue_log_repo
            ),
            game_player_repo=d.game_player_repo if d.game_player_repo is not None else self._game_player_repo,
            social_fact_repo=d.social_fact_repo if d.social_fact_repo is not None else self._social_fact_repo,
            talk_card_repo=d.talk_card_repo if d.talk_card_repo is not None else self._talk_card_repo,
            event_repo=d.event_repo if d.event_repo is not None else self._event_repo,
            creature_repo=d.creature_repo if d.creature_repo is not None else self._creature_repo,
            work_docs_repo=d.work_docs_repo if d.work_docs_repo is not None else self._work_docs_repo,
            problem_feedback_repo=(
                d.problem_feedback_repo if d.problem_feedback_repo is not None else self._problem_feedback_repo
            ),
            privacy_service=d.privacy_service if d.privacy_service is not None else self._privacy_service,
            storage_recorder=d.storage_recorder if d.storage_recorder is not None else self._storage_recorder,
            lead_coordinator=d.lead_coordinator if d.lead_coordinator is not None else self._lead_coordinator,
            maigo_bridge=d.maigo_bridge if d.maigo_bridge is not None else self._maigo_bridge,
        )

    async def enable_agent(
        self,
        name: str,
        config: Optional[dict] = None,
        *,
        deps: Optional[AgentDeps] = None,
    ) -> bool:
        """动态启用 Agent：实例化（配置段名）→ 注册 → 启动。

        段名 = 注册名：实例 name 与段名不一致时对齐为段名（生产子类均
        显式声明 name，不会触发；见下方对齐处注释），保证
        list_agents()/get_agent_by_name() 与配置 enabled 列表一致。

        构造经 ``factory.instantiate_agent`` 单一构造路径；基础设施依赖
        集中在 ``deps``（``AgentDeps`` 值对象），Dashboard 场景无对应基建
        时保持 None（Agent 各自降级）。

        ``deps`` 中未指定的项（None）回退到 ``__init__`` 成员（见
        ``_resolve_deps``）；Dashboard 动态启停场景一般只传少数几项，
        回退保证 Agent 不再拿到 None。
        """
        # 函数内 import：factory 顶层拉起 skills 等依赖链，仅在动态启停真正实例化 Agent 时加载
        from src.modules.agents.factory import instantiate_agent

        instance = instantiate_agent(name, config or {}, deps=self._resolve_deps(deps))
        if instance is None:
            logger.warning(f"未实现的 Agent: {name}")
            return False
        # 触发条件：工厂产出实例的 name 与段名不一致。生产三子类均显式
        # 声明 name 类属性（与段名一致）不会触发；测试替身/未来子类漂移
        # 时兜底对齐，保证 list_agents()/get_agent_by_name() 与 enabled
        # 配置列表一致。
        if instance.name != name:
            instance.name = name
        if not self.register(instance):
            return False
        # 人工重新启用达限隔离的 Agent 时清除风暴保护记录（重新给出重建
        # 机会）；rebuild 的内部重试路径 name 不在隔离集，失败计数不被误清
        if name in self._supervisor_quarantined:
            self._supervisor_quarantined.discard(name)
            self._rebuild_failures.pop(name, None)
        # 记住构造入参（重建入口 rebuild 依赖；deps 内回退成员后的有效值
        # 不回填——重建时 enable_agent 会再走一次同样的回退逻辑）
        self._enable_args[name] = {"config": config, "deps": deps}
        return await self.start_agent(name)

    async def disable_agent(self, name: str) -> bool:
        """动态停用 Agent：停止 → 摘 provider → 关 MCP → unregister。

        provider 摘除与 MCP 客户端关闭主要由 Agent 自身 ``stop()`` 路径完成；
        此处兜底再调一次（均幂等），覆盖未接入清理契约的旧 Agent 子类。
        """
        if not await self.stop_agent(name):
            return False
        reg = self._agents.get(name)
        if reg is not None:
            try:
                reg.agent.unregister_tool_providers()
                await reg.agent.close_mcp_clients()
            except Exception as exc:  # noqa: BLE001 - 清理兜底边界
                logger.warning(f"Agent '{name}' 停用清理异常: {type(exc).__name__}: {exc}")
        self.unregister(name)
        self._enable_args.pop(name, None)
        logger.info(f"Agent '{name}' 已动态停用")
        return True

    async def rebuild(self, name: str) -> bool:
        """重建 Agent（控制接口 restart / 心跳自愈复用）：完整清理 → 同路径重建 → 启动。

        前置：该 Agent 此前经 ``enable_agent`` 启用（构造入参已记住）。流程：
        ``disable_agent``（stop + 摘 provider + 关 MCP + unregister）→ 按
        记住的入参再次 ``enable_agent``（与首次启用同走 factory 单一构造
        路径）→ start。未记住入参（非 enable 途径注册）时拒绝重建。
        """
        args = self._enable_args.get(name)
        if args is None:
            logger.warning(f"Agent '{name}' 无 enable 记录，无法重建（仅支持经 enable_agent 启用的 Agent）")
            return False
        # 重启计数跨实例继承：重建产出全新实例（计数归零），先把累计值读出
        old_reg = self._agents.get(name)
        carried_restart_count = old_reg.agent.restart_count if old_reg is not None else 0
        if not await self.disable_agent(name):
            logger.warning(f"Agent '{name}' 重建前清理失败，放弃重建")
            return False
        logger.info(f"Agent '{name}' 开始重建（stop → 重新构造 → start）")
        if not await self.enable_agent(name, args["config"], deps=args["deps"]):
            return False
        new_agent = self.get_agent_by_name(name)
        if new_agent is not None:
            # 累计次数 + 1 写到新实例（只读观察者跨重建连续）
            new_agent.carry_restart_count(carried_restart_count + 1)
        return True

    # -------------------- 守护（心跳巡检 + 自动重建） --------------------

    def is_agent_alive(self, name: str) -> Optional[bool]:
        """按守护配置的判死阈值查询 Agent 存活状态；未注册名返回 None。"""
        reg = self._agents.get(name)
        if reg is None:
            return None
        return reg.agent.is_alive(dead_threshold_ms=self._supervisor_config.dead_threshold_ms)

    def start_supervisor(self) -> None:
        """启动低频巡检后台任务（组合根在 start_all 之后调用；幂等）。"""
        if self._supervisor_config.check_interval_ms <= 0:
            logger.info("[agent_supervisor].check_interval_ms<=0：巡检关闭，不启动守护循环")
            return
        if self._supervisor_task is not None and not self._supervisor_task.done():
            return
        self._supervisor_task = asyncio.create_task(self._supervisor_loop(), name="agent-supervisor")
        cfg = self._supervisor_config
        logger.info(
            f"Agent 守护循环已启动（check_interval_ms={cfg.check_interval_ms}, "
            f"dead_threshold_ms={cfg.dead_threshold_ms}, max_rebuild_failures={cfg.max_rebuild_failures}"
            f"@{cfg.rebuild_failure_window_ms}ms）"
        )

    async def stop_supervisor(self) -> None:
        """停止巡检后台任务（停机路径调用；幂等）。"""
        task = self._supervisor_task
        self._supervisor_task = None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass  # 预期取消路径
        logger.info("Agent 守护循环已停止")

    async def _supervisor_loop(self) -> None:
        """巡检主循环：周期性对活跃 Agent 做存活检查并自动重建死者。"""
        interval_s = self._supervisor_config.check_interval_ms / 1000
        while True:
            await asyncio.sleep(interval_s)
            try:
                await self._supervise_once()
            except Exception as exc:  # noqa: BLE001 - 单轮巡检失败不终止守护
                logger.warning(f"Agent 巡检单轮异常（忽略，下轮继续）: {type(exc).__name__}: {exc}", exc=True)

    async def _supervise_once(self) -> None:
        """单轮巡检：对 STARTING/RUNNING/PAUSED 的 Agent 判死，超时则自动重建。"""
        cfg = self._supervisor_config
        for name in self.list_agents():
            if name in self._supervisor_quarantined:
                continue  # 风暴保护：已达失败上限，停止重试
            reg = self._agents.get(name)
            if reg is None:
                continue
            # 巡检范围：应存活的 Agent（STARTING/RUNNING/PAUSED），加上
            # 重建失败遗留的 ERRORED（有 enable 记录 = 可重建，窗口内重试）；
            # 其余终态（STOPPED 等）不误判、不重建
            if reg.agent.state not in (AgentState.STARTING, AgentState.RUNNING, AgentState.PAUSED, AgentState.ERRORED):
                continue
            if reg.agent.state == AgentState.ERRORED and name not in self._enable_args:
                continue  # 非 enable 途径注册的 ERRORED 实例不可重建，交给人工
            if reg.agent.is_alive(dead_threshold_ms=cfg.dead_threshold_ms):
                continue  # 空闲但心跳正常 → 不干预
            logger.warning(
                f"Agent '{name}' 心跳超时（>{cfg.dead_threshold_ms}ms，"
                f"last_heartbeat_ms={reg.agent.heartbeat.last_heartbeat_ms}），尝试自动重建"
            )
            if await self.rebuild(name):
                self._rebuild_failures.pop(name, None)
                logger.info(f"Agent '{name}' 心跳超时后自动重建成功")
            else:
                self._record_rebuild_failure(name)

    def _record_rebuild_failure(self, name: str) -> None:
        """记录一次重建失败；时间窗内达上限 → 置 ERRORED + 停止自动重试。"""
        cfg = self._supervisor_config
        now = now_ms()
        window = cfg.rebuild_failure_window_ms
        failures = [t for t in self._rebuild_failures.setdefault(name, []) if now - t < window]
        failures.append(now)
        self._rebuild_failures[name] = failures
        logger.error(f"Agent '{name}' 自动重建失败（窗口内第 {len(failures)}/{cfg.max_rebuild_failures} 次）")
        if len(failures) < cfg.max_rebuild_failures:
            return
        self._supervisor_quarantined.add(name)
        logger.error(
            f"Agent '{name}' 在 {window}ms 窗口内重建失败 {len(failures)} 次，达到上限，"
            f"停止自动重建（防重启风暴）；需人工介入后重新 enable 恢复"
        )
        # 状态置 ERRORED：重建路径大概率已把实例停在 ERRORED/STOPPED；
        # 若实例仍在名册且状态非终态，强制标死以如实反映"不可自动恢复"。
        reg = self._agents.get(name)
        if reg is not None and reg.agent.state not in (AgentState.ERRORED, AgentState.STOPPED):
            reg.agent._state = AgentState.ERRORED  # noqa: SLF001 - manager 对自身名册的标死特权

    def __len__(self) -> int:
        return len(self._agents)

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name in self._agents

    # -------------------- 生命周期 --------------------

    async def start_all(self) -> None:
        """按注册顺序启动所有 Agent。"""
        for name, reg in self._agents.items():
            try:
                await reg.agent.start()
            except Exception as exc:  # noqa: BLE001 - 边界
                logger.exception(f"Agent '{name}' 启动失败: {exc}")

    async def stop_all(self) -> None:
        """按注册**逆序**停止所有 Agent（LIFO 风格）。"""
        for name in reversed(list(self._agents.keys())):
            reg = self._agents.get(name)
            if reg is None:
                continue
            try:
                await reg.agent.stop()
            except Exception as exc:  # noqa: BLE001 - 边界
                logger.exception(f"Agent '{name}' 停止失败: {exc}")

    async def cleanup_all(self) -> None:
        """清理所有 Agent 资源。"""
        for name, reg in self._agents.items():
            try:
                await reg.agent.cleanup()
            except Exception as exc:  # noqa: BLE001 - 边界
                logger.exception(f"Agent '{name}' cleanup 失败: {exc}")

    # -------------------- 工具审计 --------------------

    def audit_tools(self, registry: ToolRegistry) -> List[str]:
        """审计：列出 Agent 已声明但 registry 未注册的工具（纯只读）。

        遍历所有已注册 Agent 的 ``list_tools()`` 声明；对每个 spec 的
        **派生全名**（``spec.full_name``）：
        - 若 ``registry.has(full_name)`` 为 False，加入缺失列表。
        - 若同全名被 2+ 个 Agent 声明，记 warning，**不**在缺失列表中重复
          （重复声明对"是否已注册"无影响）。

        Args:
            registry: 工具注册中心（实际项目里的 ``ToolRegistry`` 实例）。

        Returns:
            排序后的缺失工具全名列表（每个全名至多出现一次）。

        防御：
        - 若 ``agent.list_tools()`` 抛异常 → log warning + skip 该 Agent（不污染审计）。
        - 若 ``list_tools()`` 返回 ``None`` → 跳过该 Agent（不计入）。
        """
        missing: List[str] = []
        # 跨 Agent 的同名声明追踪：全名 -> 首次声明的 Agent 注册名
        declared_by: Dict[str, str] = {}

        for agent_name, reg in self._agents.items():
            try:
                spec_iter = reg.agent.list_tools()
            except Exception as exc:  # noqa: BLE001 - 审计边界，失败不中断
                logger.warning(
                    f"Agent '{agent_name}' 的 list_tools() 抛异常，已跳过审计: {exc}",
                    exc=True,
                )
                continue

            if spec_iter is None:
                continue

            for spec in spec_iter:
                full_name = spec.full_name
                first_agent = declared_by.get(full_name)
                if first_agent is not None:
                    logger.warning(
                        f"工具 '{full_name}' 被多个 Agent 声明：'{first_agent}' 与 "
                        f"'{agent_name}'；审计按首次声明记，重复声明不再计入缺失列表"
                    )
                    continue
                declared_by[full_name] = agent_name
                if not registry.has(full_name):
                    missing.append(full_name)

        return sorted(missing)


__all__ = ["AgentDeps", "AgentManager", "AgentRegistration"]
