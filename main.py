"""Amaidesu 应用程序主入口。

架构组合根：
- LLMManager：统一 LLM 客户端池
- EventBus：事件分发；启动时挂载事件拦截器
- CollectorManager：管理 src/modules/collectors/ 下所有 Input Domain 组件
- AgentManager：管理 src/agents/ 下所有 Agent（包括主播 StreamerAgent）
- ToolRegistry：管理 src/modules/tools/ 下所有 Output Domain 组件
- DashboardServer：WebUI（仅作为 observer，不参与决策/执行数据流）
- LogStreamer + EventHistoryRecorder：日志 + 事件历史

关闭顺序：CollectorManager.stop_all → SimulatorService.stop → AgentManager.stop_all → EventRecorder.stop → StorageRecorder.stop → EventBus.cleanup → LLMManager.cleanup
"""

from __future__ import annotations

import webbrowser
import argparse
import asyncio
import contextlib
import inspect
import os
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from loguru import logger as loguru_logger

from src.agents.minecraft.problem_feedback_push import ProblemFeedbackPushService
from src.modules.agents.companions import companion_names, register_companions
from src.modules.agents.deps import AgentDeps
from src.modules.agents.factory import AGENT_BINDINGS, instantiate_agent
from src.modules.agents.lead import LeadCoordinator
from src.modules.agents.manager import AgentManager
from src.modules.audio.sink import FanOutAudioSink
from src.modules.avatar.act_tool import register_avatar_act_tools
from src.modules.avatar.tracking import TrackingConfig, TrackingRuntime
from src.modules.collectors.factory import instantiate_collector
from src.modules.collectors.manager import CollectorManager
from src.modules.config.core_schemas import (
    AgentSupervisorConfig,
    DashboardConfig,
    DiagnosticsConfig,
    EventHistoryConfig,
)
from src.modules.config.model_schemas import EmbeddingConfig, LLMProviderConfig
from src.modules.config.infra_schemas import PreliveConfigSchema
from src.modules.config.service import ConfigService
from src.modules.config.storage_schemas import ViewerIdentityConfig
from src.modules.dashboard.instance_lock import (
    RESTART_HANDOFF_ENV,
    RESTART_HANDOFF_WAIT_S,
    InstanceAlreadyRunningError,
    SingleInstanceLock,
    resolve_instance_lock_path,
)
from src.modules.dashboard.server import (
    RESTART_RESUME_SESSION_ENV,
    DashboardPortInUseError,
    DashboardServer,
    is_port_in_use_error,
)
from src.modules.dashboard.stream_preview import StreamPreviewHub
from src.modules.diagnostics import DEFAULT_BASE_DIR, DiagnosticsWriter, TtsDiagnosticsReader, TtsDiagnosticsRecorder
from src.modules.events import (
    EventBus,
    ensure_registry_consistency,
    list_registered_events,
    register_core_events,
)
from src.modules.events.event_history import EventHistoryService
from src.modules.events.event_recorder import EventHistoryRecorder
from src.modules.events.interceptors import (
    RateLimitInterceptor,
    SessionStampInterceptor,
    SimilarFilterInterceptor,
)
from src.modules.clipping import ClippingConfigSchema, ClippingService
from src.modules.events.names import CoreEvents
from src.modules.events.payloads import CoreShutdownPayload, CoreStartupPayload
from src.modules.llm.embedding import EmbeddingSetup, build_embedding_client
from src.modules.llm.engine import LLMManager
from src.modules.llm.request_history_manager import RequestHistoryManager
from src.modules.logging import configure_from_config, get_logger
from src.modules.logging.log_streamer import LogStreamer
from src.modules.maibot_sync import (
    HttpStatusSender,
    LiveStatusReporter,
    MaiBotSyncConfigSchema,
    StorageTranscriptSource,
)
from src.modules.maigo_sync import (
    CheckinSentLog,
    HttpMaiGOClient,
    MaiGOBridge,
    MaiGOSyncConfigSchema,
    MaigoSyncContentService,
    ReceivedItemLog,
    SyncedContentReader,
)
from src.modules.storage.bootstrap import build_database, build_privacy_and_retention
from src.modules.prompts import get_prompt_manager
from src.modules.session import LiveSessionManager
from src.modules.session.prelive import PreliveCoordinator
from src.modules.simulator import SimulatorService
from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.privacy import PrivacyService
from src.modules.storage.retention import RetentionService
from src.modules.subtitle import build_subtitle_infrastructure
from src.modules.subtitle.backends import DashboardBackend
from src.modules.tts import TTSProvider, TtsEngineMissingAlert, build_tts_infrastructure
from src.modules.storage.storage_recorder import StorageRecorder
from src.modules.tools import TaskRecords, TaskTracker, ToolHealthMonitor, ToolOperations, ToolRegistry
from src.modules.tools.tasks import resolve_tasks_config
from src.modules.tools.bootstrap import bind_core_tools
from src.modules.vision.look_at_screen import LookAtScreenProvider
from src.modules.vision.vlm_reader import LlmVisionTextReader
from src.modules.vision.mss_capture import MssScreenCapture
from src.modules.utils.windows_dpi import setup_process_dpi_awareness

logger = get_logger("Main")
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))


# ---------------------------------------------------------------------------
# 命令行与日志
# ---------------------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    """解析命令行参数。"""
    parser = argparse.ArgumentParser(description="Amaidesu 应用程序")
    parser.add_argument("--debug", action="store_true", help="启用 DEBUG 级别日志输出")
    parser.add_argument(
        "--filter",
        nargs="+",
        metavar="MODULE_NAME",
        help="仅显示指定模块的 INFO/DEBUG 级别日志 (WARNING 及以上级别总是显示)",
    )
    parser.add_argument(
        "--dev-webui",
        action="store_true",
        help="启用 WebUI 开发模式：自动启动 Vite 开发服务器（HMR 热更新），浏览器将打开 http://localhost:60315",
    )
    parser.add_argument(
        "--dry",
        action="store_true",
        help="dry-run 模式：仅验证配置加载与组件构造（不订阅事件、不启动 LLM 调用）",
    )
    return parser.parse_args()


def setup_logging_early(args: argparse.Namespace) -> None:
    """早期日志配置，在导入阶段参与者之前调用。

    使用默认的INFO级别，避免DEBUG日志过早输出。
    完整的日志配置会在load_config后再次调用。
    """
    default_config = {"level": "INFO", "console_level": "INFO"}

    if args.debug:
        default_config["level"] = "DEBUG"
        default_config["console_level"] = "DEBUG"

    configure_from_config(default_config)


def setup_logging(args: argparse.Namespace, logging_config: Optional[Dict[str, Any]] = None) -> None:
    """根据命令行参数和配置文件配置日志。

    Args:
        args: 命令行参数
        logging_config: 日志配置字典（从 ConfigService.get_section("logging") 获取）
    """
    final_config = {}

    if logging_config:
        final_config.update(logging_config)

    if args.debug:
        final_config["level"] = "DEBUG"
        final_config["console_level"] = "DEBUG"

    if args.filter:
        filtered_modules = set(args.filter)

        def filter_logic(record: Dict[str, Any]) -> bool:
            if record["level"].no >= loguru_logger.level("WARNING").no:
                return True
            module_name = record["extra"].get("module")
            return bool(module_name and module_name in filtered_modules)

        final_config["filter"] = filter_logic

    configure_from_config(final_config)

    if args.debug:
        logger.info(f"已启用 DEBUG 日志级别{f'，并激活模块过滤器: {list(args.filter)}' if args.filter else '。'}")
    elif args.filter:
        logger.info(f"日志过滤器已激活: {list(args.filter)} (INFO 级别)")

    logger.info("启动 Amaidesu 应用程序...")


# ---------------------------------------------------------------------------
# 配置加载
# ---------------------------------------------------------------------------


def load_config() -> Tuple[ConfigService, Dict[str, Any], bool]:
    """加载配置，失败时直接退出进程。返回 (config_service, config, was_created)。"""
    config_service = ConfigService(base_dir=_BASE_DIR)
    try:
        config, was_created = config_service.initialize()
        # 装配清单日志：7 文件树（按 disk 存在性 + 各文件 [meta].version）
        # ——不仅核对 config dict，也核对磁盘 7 文件齐整性，便于 QA 断言
        assembly_files = ("agents", "collectors", "tools", "avatar", "model", "storage", "infra")
        config_dir = os.path.join(_BASE_DIR, "config")
        disk_present = [name for name in assembly_files if os.path.exists(os.path.join(config_dir, f"{name}.toml"))]
        logger.info(f"配置装配清单（v2 7-file tree）：磁盘文件 {len(disk_present)}/7 个 → {disk_present}")
        return config_service, config, was_created
    except Exception as e:
        logger.exception(f"配置文件初始化失败: {e}")
        logger.error("请检查 config/ 目录下的配置文件格式，或删除 config/ 目录重新生成。")
        sys.exit(1)


def validate_config(config: Dict[str, Any]) -> None:
    """验证配置完整性，缺失必要配置时给出明确错误提示。

    配置按 7 文件树划分：
    agents / collectors / tools / avatar / model / storage / infra。
    本函数只做"存在性 + 顶层类型"轻量检查；详细字段验证由各 ConfigSchema
    在组件构造阶段自动完成（fail-fast 由 Pydantic 保证）。
    """
    if not isinstance(config, dict):
        logger.error("配置根对象不是 dict（schema 漂移？）")
        return

    # infra.toml 段（tts / subtitle / events / interceptors / dashboard / logging / simulator）
    # 不做硬性存在校验：infra.toml 缺失时各模块自然降级。

    # model.toml 段（顶层无聚合键，llm_providers/llm_models/llm_profiles 散落，不强制）
    # 不强制报错：model.toml 缺失时 LLM 调用会自然降级为 warning。

    # agents.toml 段
    agents_cfg = config.get("agents")
    if not agents_cfg:
        logger.warning("未检测到 [agents] 配置，Agent 功能将被禁用")
    elif not isinstance(agents_cfg, dict):
        logger.warning("[agents] 配置类型异常（期望 dict），Agent 功能将被禁用")

    # tools.toml 段
    tools_cfg = config.get("tools")
    if not tools_cfg:
        logger.warning("未检测到 [tools] 配置，Tool 功能将被禁用")
    elif not isinstance(tools_cfg, dict):
        logger.warning("[tools] 配置类型异常（期望 dict），Tool 功能将被禁用")

    # collectors.toml 段（独立顶层 [collectors] 段）
    collectors_cfg = config.get("collectors")
    if not collectors_cfg:
        logger.debug("未检测到 [collectors] 配置，采集器功能关闭")
    elif not isinstance(collectors_cfg, dict):
        logger.warning("[collectors] 配置类型异常（期望 dict）")

    # storage.toml 段（顶层 [sqlite]）
    sqlite_cfg = config.get("sqlite")
    if not sqlite_cfg:
        logger.debug("未检测到 [sqlite] 配置，使用默认 db_path")

    # background 段已归位到 [agents.streamer.background]；此处不再单独校验

    logger.info("配置验证通过（v2 6-file tree 存在性 + 类型检查）")


def exit_if_config_created(was_created: bool) -> None:
    """若配置文件为新创建，提示用户并退出。"""
    if was_created:
        box = "!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!"
        logger.warning(box)
        logger.warning("!! 配置文件已在 config/ 目录下自动生成。                    !!")
        logger.warning("!! 请编辑 config/ 目录下的 .toml 文件，填写必要配置。       !!")
        logger.warning("!! 修改完成后，请重新运行程序。                           !!")
        logger.warning(box)
        sys.exit(0)

    logger.info("所有必要的配置文件已存在。继续正常启动...")


# ---------------------------------------------------------------------------
# 事件拦截器注册
# ---------------------------------------------------------------------------


def register_event_interceptors(event_bus: EventBus, config: Dict[str, Any], session_manager: Any = None) -> None:
    """注册输入域事件拦截器。

    - session_stamp：场次归属盖章（业务事件统一注入当前场次主键；框架级必挂）
    - rate_limit：防刷屏/防突发
    - similar_filter：相似文本合并
    - 拦截器返回 ``None`` 即丢弃该事件
    - 执行顺序由各拦截器的 ``priority`` 决定（净化类 100 先于盖章 200），
      与此处注册顺序无关
    """
    if session_manager is not None:
        event_bus.add_interceptor(SessionStampInterceptor(session_manager))
        logger.info("SessionStampInterceptor 已注册（场次归属单点注入）")

    interceptors_config = config.get("interceptors", {}) if isinstance(config, dict) else {}
    rate_limit_cfg = interceptors_config.get("rate_limit", {}) if isinstance(interceptors_config, dict) else {}
    if rate_limit_cfg.get("enabled", True):
        event_bus.add_interceptor(
            RateLimitInterceptor(
                global_rate_limit=rate_limit_cfg.get("global_rate_limit", 100),
                user_rate_limit=rate_limit_cfg.get("user_rate_limit", 10),
                window_size=rate_limit_cfg.get("window_size", 60),
            )
        )
        logger.info("RateLimitInterceptor 已注册（[interceptors.rate_limit]）")

    similar_cfg = interceptors_config.get("similar_filter", {}) if isinstance(interceptors_config, dict) else {}
    if similar_cfg.get("enabled", True):
        event_bus.add_interceptor(
            SimilarFilterInterceptor(
                similarity_threshold=similar_cfg.get("similarity_threshold", 0.85),
                time_window=similar_cfg.get("time_window", 5.0),
                min_text_length=similar_cfg.get("min_text_length", 3),
                cross_user_filter=similar_cfg.get("cross_user_filter", True),
            )
        )
        logger.info("SimilarFilterInterceptor 已注册（[interceptors.similar_filter]）")


# ---------------------------------------------------------------------------
# 核心组件构造（组合根）
# ---------------------------------------------------------------------------


@dataclass
class AppComponents:
    """组合根装配产物：``create_app_components`` 构造并连接的全部核心组件。

    字段类型中的字符串前向引用与原返回元组保持一致——``DashboardServer`` /
    ``SQLiteDatabase`` 等类型在本文件 import 期即可解析，字符串形式仅是延续
    既有写法；``from __future__ import annotations`` 下注解按需求值，无运行期影响。
    """

    event_bus: EventBus
    llm_service: LLMManager
    dashboard_server: Optional["DashboardServer"]
    event_recorder: Optional["EventHistoryRecorder"]
    collector_manager: Optional["CollectorManager"]
    agent_manager: Optional["AgentManager"]
    simulator_service: Optional["SimulatorService"]
    database: "SQLiteDatabase"
    storage_recorder: Optional["StorageRecorder"]
    session_manager: "LiveSessionManager"
    tool_registry: Optional[ToolRegistry]
    health_monitor: Optional[ToolHealthMonitor]
    task_tracker: Optional[TaskTracker]
    tts_diagnostics_recorder: Optional[TtsDiagnosticsRecorder]
    maibot_sync_reporter: Optional[LiveStatusReporter]
    maigo_bridge: Optional[MaiGOBridge] = None
    prelive_manager: Optional["PreliveCoordinator"] = None
    clipping_service: Optional["ClippingService"] = None
    # 与 MaiBot 共享的长期笔记（开了 [maibot_sync] 共享笔记才有；关停时停后台补发、关连接）
    # 面捕合成器（形象逐帧驱动；关停时在工具 Provider 收尾之后、事件总线清理之前停）
    avatar_tracking: Optional[TrackingRuntime] = None
    privacy_service: Optional[PrivacyService] = None
    retention_service: Optional[RetentionService] = None
    lead_coordinator: Optional[LeadCoordinator] = None
    instance_lock: Optional[SingleInstanceLock] = None


@dataclass
class AssemblyBinding:
    """组合根装配条目：``build`` 是构造该组件的闭包（同步或异步均可），产物按 ``name`` 记入装配产物表。

    条目只承载"构造"，不承载"停机"：完整停机顺序（跨组件先后、诊断冲刷与数据库收尾位置）
    由 ``run_shutdown`` 统一承载——构造序不是停机序的严格逆序（如 Agent 在 Collector 之后停），
    逐条目携带 close 会让停机顺序知识出现第二份拷贝。装配期异常时从装配产物表
    派生部分装配产物交给 ``run_shutdown`` 反向收口。
    """

    name: str
    build: Callable[[], Any]


def _components_from_built(built: Dict[str, Any], *, instance_lock: Optional[SingleInstanceLock]) -> AppComponents:
    """从装配产物表派生 AppComponents：正常收尾与装配期异常收口共用同一字段来源。"""
    return AppComponents(
        event_bus=built.get("event_bus"),  # type: ignore[arg-type]
        llm_service=built.get("llm_service"),  # type: ignore[arg-type]
        dashboard_server=built.get("dashboard_server"),
        event_recorder=built.get("event_recorder"),
        collector_manager=built.get("collector_manager"),
        agent_manager=built.get("agent_manager"),
        simulator_service=built.get("simulator_service"),
        database=built.get("database"),  # type: ignore[arg-type]
        storage_recorder=built.get("storage_recorder"),
        session_manager=built.get("session_manager"),  # type: ignore[arg-type]
        tool_registry=built.get("tool_registry"),
        health_monitor=built.get("health_monitor"),
        task_tracker=built.get("task_tracker"),
        tts_diagnostics_recorder=built.get("tts_diagnostics_recorder"),
        maibot_sync_reporter=built.get("maibot_sync_reporter"),
        maigo_bridge=built.get("maigo_bridge"),
        prelive_manager=built.get("prelive_manager"),
        clipping_service=built.get("clipping_service"),
        avatar_tracking=built.get("avatar_tracking"),
        privacy_service=built.get("privacy_service"),
        retention_service=built.get("retention_service"),
        lead_coordinator=built.get("lead_coordinator"),
        instance_lock=instance_lock,
    )


def _parse_positive_session_id(raw: Optional[str]) -> Optional[int]:
    """解析热重启交接透传的正整数场次主键；缺失或非法格式返回 None。"""
    if not raw:
        return None
    text = raw.strip()
    if not text.isdigit():
        return None
    value = int(text)
    return value if value > 0 else None


async def create_app_components(
    config: Dict[str, Any],
    config_service: ConfigService,
    dev_webui: bool = False,
    *,
    storage_recorder_auto_start: bool = True,
    session_manager_auto_start: bool = True,
    providers_auto_start: bool = True,
    log_streamer_persist: bool = True,
    log_streamer_persist_dir: Optional[str] = None,
    startup_effects: bool = True,
    acquire_instance_lock: bool = True,
    resume_session_id: Optional[int] = None,
) -> AppComponents:
    """组合根：构造并连接所有核心组件。

    装配分两段（契约）：
    - 第 ① 段 构造 + 接线：LLM 为基座，再装存储与记忆、EventBus 与拦截器与
      场次管理、EventHistoryRecorder + StorageRecorder（溯源链收口）、Collector、
      ToolRegistry L2/L1 接线与审计——所有 ``event_bus.on`` 在此段就位；
      本段不触发业务运行态（不得发 live.started 之类的边界事件）。
    - 第 ② 段 启动/触发：``agent_manager.start_all()``（Agent 订阅生效）先行，
      之后才装配 SimulatorService（setup 只装配不启动，生成循环由用户在
      WebUI 显式发起），最后挂 DashboardServer 作为 WebUI observer。

    Args:
        config: 完整配置字典
        config_service: 配置服务实例
        dev_webui: 是否启用 WebUI 开发模式
        storage_recorder_auto_start: 是否启动 StorageRecorder 订阅。
            ``--dry`` 模式传 False，避免组合根冒烟时事件被处理（写入数据库）。
            关闭链（``run_shutdown``）无论如何都会 ``stop()`` 一次，幂等安全。
        session_manager_auto_start: 是否启动 LiveSessionManager（残留场次收口）。
            ``--dry`` 模式传 False，避免冒烟写库。
        log_streamer_persist: LogStreamer 是否落盘 JSONL（logs/webui/）。
            ``--dry`` 与测试装配传 False，避免向真实 ``logs/webui/`` 写入运行数据。
        log_streamer_persist_dir: LogStreamer 落盘目录（None 用默认）。
            集成测试需要验证持久化时指向临时目录，实现与真实数据隔离。
        startup_effects: 是否执行启动期真实副作用（生成不记录名单密钥文件、跑保留期清理）。
            ``--dry`` 传 False：只做装配冒烟，不写密钥文件、不删任何数据。

    Returns:
        AppComponents：字段依次为 event_bus / llm_service / dashboard_server /
        event_recorder / collector_manager / agent_manager / simulator_service /
        database / storage_recorder / session_manager / tool_registry /
        health_monitor / task_tracker / tts_diagnostics_recorder /
        maibot_sync_reporter
    """
    # --- 单实例进程锁（先于数据库初始化与采集器建连，任何模式下双开立即拦截，零外部副作用）---
    # 立即消费热重启交接信号与待续播场次号避免泄漏给子进程：仅 WebUI 热重启拉起的新进程等待旧进程释锁，普通双开 0ms 立即拒绝
    restart_handoff = bool(os.environ.pop(RESTART_HANDOFF_ENV, ""))
    env_resume_session_id = _parse_positive_session_id(os.environ.pop(RESTART_RESUME_SESSION_ENV, ""))
    effective_resume_session_id = resume_session_id if resume_session_id is not None else env_resume_session_id
    instance_lock: Optional[SingleInstanceLock] = None
    if acquire_instance_lock:
        lock_path = resolve_instance_lock_path(config, base_dir=Path(_BASE_DIR))
        instance_lock = SingleInstanceLock(lock_path)
        wait_timeout_s = RESTART_HANDOFF_WAIT_S if restart_handoff else 0.0
        if restart_handoff:
            logger.info(f"检测到热重启交接信号，等待旧进程释放单实例锁（最多 {wait_timeout_s:.1f}s）: {lock_path}")
        try:
            instance_lock.acquire(wait_timeout_s=wait_timeout_s)
        except InstanceAlreadyRunningError as exc:
            logger.error(f"检测到同机已有 Amaidesu 实例正在运行，为避免双开抢占直播间连接已中止启动: {exc}")
            raise
        logger.info(f"单实例进程锁已获取: {lock_path}")

    # 装配产物表：条目名 → 构造产物（含不进 AppComponents 的装配中间件）。
    # 若装配中途（如 Dashboard 端口冲突）抛出致命异常，由下方 except 分支从该表
    # 派生部分装配产物，统一经 run_shutdown 收口清理已启动的采集器、Agent、MCP 子进程与数据库连接
    built: Dict[str, Any] = {}

    try:
        return await _assemble_app_components(
            config=config,
            config_service=config_service,
            dev_webui=dev_webui,
            storage_recorder_auto_start=storage_recorder_auto_start,
            session_manager_auto_start=session_manager_auto_start,
            providers_auto_start=providers_auto_start,
            log_streamer_persist=log_streamer_persist,
            log_streamer_persist_dir=log_streamer_persist_dir,
            startup_effects=startup_effects,
            instance_lock=instance_lock,
            resume_session_id=effective_resume_session_id,
            built=built,
        )
    except BaseException:
        # 装配期异常收口：反向关闭已启动组件并释放单实例锁，避免残留采集器/子进程或死锁
        pending_log_streamer = built.get("log_streamer")
        if pending_log_streamer is not None and built.get("dashboard_server") is None:
            with contextlib.suppress(Exception):
                await pending_log_streamer.stop()
        partial = _components_from_built(built, instance_lock=instance_lock)
        await run_shutdown(partial, diagnostics_writer=built.get("diagnostics_writer"))
        raise


async def _assemble_app_components(
    *,
    config: Dict[str, Any],
    config_service: ConfigService,
    dev_webui: bool,
    storage_recorder_auto_start: bool,
    session_manager_auto_start: bool,
    providers_auto_start: bool,
    log_streamer_persist: bool,
    log_streamer_persist_dir: Optional[str],
    startup_effects: bool,
    instance_lock: Optional[SingleInstanceLock],
    resume_session_id: Optional[int],
    built: Dict[str, Any],
) -> AppComponents:
    """组合根实际装配体：按执行顺序登记装配条目，再逐条构造。

    每个条目的 ``build`` 闭包内聚该组件的构造与接线语句（含条件装配分支），前序产物经
    ``built`` 按条目名取用；产物除 AppComponents 字段外，还包括 Dashboard 与多个条目
    共享的装配中间件（字幕服务、请求历史管理器、思考流 hub 等）。构造顺序即登记顺序，
    装配期异常时 ``create_app_components`` 从 ``built`` 派生部分装配产物统一收口。
    """
    entries: List[AssemblyBinding] = []

    def _entry(name: str, build: Callable[[], Any]) -> None:
        """按执行顺序登记一条装配条目；构造在下方循环中统一执行。"""
        entries.append(AssemblyBinding(name=name, build=build))

    # --- 存储（SQLiteDatabase：建表 + 迁移 + 自检）---
    # 必须先于 LLMManager 构造：LLMManager 需要注入 store 做 llm_usage 落库
    async def _binding_database() -> "SQLiteDatabase":
        logger.info("初始化存储（SQLiteDatabase）...")
        # 问题反馈截图是诊断产物，放诊断落盘根目录下的 problem_feedback/（随诊断保留期清理）；
        # 截图存取不随 [diagnostics].enabled 开关——落盘根目录本身是固定常量
        return await build_database(config, snapshot_root=DEFAULT_BASE_DIR / "problem_feedback")

    _entry("database", _binding_database)

    async def _binding_privacy_service() -> PrivacyService:
        privacy_service, retention_service = await build_privacy_and_retention(
            config, built["database"], startup_effects=startup_effects
        )
        built["retention_service"] = retention_service
        logger.info(f"存储已就绪（db={built['database'].db_path}）")
        return privacy_service

    _entry("privacy_service", _binding_privacy_service)

    # --- EventBus（先于 LLMManager：水位事件经构造器注入引擎）---
    async def _binding_event_bus() -> EventBus:
        logger.info("初始化事件总线...")
        return EventBus()

    _entry("event_bus", _binding_event_bus)

    # --- 场次管理（先于 LLMManager：llm_usage 场次归属经构造器注入解析器）---

    async def _binding_session_manager() -> "LiveSessionManager":
        # LiveSessionManager：场次唯一事实源（开启/结束/删除/归属解析）。
        # 启动不自动开新场次；无显式场次期间 ``resolve_pk()`` 返回 None，
        # 下游 StorageRecorder 据此跳过落库。platform 是装配期常量（本项目生产
        # 平台为 B 站），主播发言行落库与 open_session 未显式指定时经此取值。
        # 候场归属阻断谓词晚接：PreliveCoordinator 在下方候场装配条目才创建，
        # manager 经此只读查询（未装配时视为不阻断）
        session_manager = LiveSessionManager(
            built["database"].sessions,
            built["database"].chat,
            built["event_bus"],
            platform="bilibili",
            attribution_blocked_provider=lambda: bool(
                getattr(built.get("prelive_manager"), "attribution_blocked", False)
            ),
        )
        if session_manager_auto_start:
            await session_manager.start()
            # 热重启续播前置挂接：在拦截器注册、流程单加载与采集器/Agent 启动之前先行认领活跃场次，
            # 确保启动期产生的首个事件（rundown.changed、早到游戏事件、首批 LLM 用量）即归属恢复场次，
            # 边界事件 live.started(resumed=True) 留待下方全部订阅方就位后统一广播
            if resume_session_id is not None:
                attached = await session_manager.resume_session(resume_session_id, emit_event=False)
                if not attached:
                    logger.warning(f"热重启透传的待续播场次 #{resume_session_id} 不在待决残留列表中，跳过自动挂接")
        return session_manager

    _entry("session_manager", _binding_session_manager)

    # --- 本地诊断记录落盘（LLM 正文/事件流/TTS 记录 → logs/ 平铺子目录）---
    async def _binding_diagnostics_writer() -> Optional[DiagnosticsWriter]:
        diagnostics_cfg_raw = config.get("diagnostics", {}) if isinstance(config, dict) else {}
        diagnostics_config = (
            DiagnosticsConfig(**diagnostics_cfg_raw) if isinstance(diagnostics_cfg_raw, dict) else DiagnosticsConfig()
        )
        if diagnostics_config.enabled:
            diagnostics_writer = DiagnosticsWriter(retention_days=diagnostics_config.retention_days)
            diagnostics_writer.start()
            return diagnostics_writer
        logger.info("[diagnostics].enabled=false，诊断正文不落盘（统计落库不受影响）")
        return None

    _entry("diagnostics_writer", _binding_diagnostics_writer)

    # --- LLM 服务 ---
    async def _binding_llm_service() -> LLMManager:
        logger.info("初始化 LLM 服务...")
        # 场次归属解析器：落库时取当前显式场次主键（无场次 → NULL = 场间消耗）
        # 请求历史管理器：一份带 llm_repo 的共享实例传给 Dashboard（读）；引擎出账
        # 走 observation 单入口，不再经它写库
        request_history_manager = RequestHistoryManager(llm_repo=built["database"].llm)
        built["request_history_manager"] = request_history_manager
        llm_service = LLMManager(
            llm_repo=built["database"].llm,
            live_session_resolver=lambda: built["session_manager"].active_pk,
            diagnostics_writer=built.get("diagnostics_writer"),
        )
        await llm_service.setup(config)
        logger.info("已创建 LLM 服务实例")
        return llm_service

    _entry("llm_service", _binding_llm_service)

    # --- 嵌入服务（主播记忆的语义检索）：配置了才开，没配时只走关键词与规则并写进日志 ---
    def _binding_embedding_setup() -> EmbeddingSetup:
        embedding_setup = build_embedding_client(
            EmbeddingConfig.model_validate(config.get("embedding") or {}),
            [LLMProviderConfig.model_validate(item) for item in config.get("llm_providers") or []],
        )
        if embedding_setup.client is None:
            logger.info(embedding_setup.note)
        return embedding_setup

    _entry("embedding_setup", _binding_embedding_setup)

    # --- 上下文组装器配置归位至 [agents.streamer.context]；下游组装路径直接读 cfg.context ---
    # CoreService 构造走内置默认。

    # --- 启动期不进行任何上下文重新写入（每次启动 = 干净测试环境）---
    # 跨场次记忆由主播 Agent 的场次档案 / 观众画像承载，不在组合根做 live_chat 重新写入。
    # 无显式场次期间消息仅在内存流转，落库路径依据 0 值跳过。

    def _binding_event_interceptors() -> None:
        register_event_interceptors(built["event_bus"], config, session_manager=built["session_manager"])
        logger.info("事件总线已初始化，事件拦截器已挂载")

    _entry("event_interceptors", _binding_event_interceptors)

    # --- 事件历史（系统级）+ TTS 合成诊断记录 ---
    async def _binding_event_recorder() -> Optional["EventHistoryRecorder"]:
        event_recorder = await _start_event_recorder(
            built["event_bus"], config, diagnostics_writer=built.get("diagnostics_writer")
        )
        logger.info("事件历史记录器已启动")
        return event_recorder

    _entry("event_recorder", _binding_event_recorder)

    async def _binding_tts_diagnostics_recorder() -> Optional[TtsDiagnosticsRecorder]:
        if built.get("diagnostics_writer") is None:
            return None
        tts_diagnostics_recorder = TtsDiagnosticsRecorder(
            event_bus=built["event_bus"], writer=built["diagnostics_writer"]
        )
        await tts_diagnostics_recorder.start()
        logger.info("TTS 合成诊断记录已启动")
        return tts_diagnostics_recorder

    _entry("tts_diagnostics_recorder", _binding_tts_diagnostics_recorder)

    # --- StorageRecorder（订阅 room.message.# 落业务表）---
    # storage.toml [viewers]：新出现的观众 ID 按昵称自动关联老观众的时限
    async def _binding_storage_recorder() -> Optional["StorageRecorder"]:
        viewer_identity_config = ViewerIdentityConfig.from_dict(config.get("viewers") or {})
        return await _start_storage_recorder(
            built["event_bus"],
            built["database"],
            auto_start=storage_recorder_auto_start,
            session_manager=built["session_manager"],
            name_match_window_ms=viewer_identity_config.name_match_window_days * 86_400_000,
            privacy=built.get("privacy_service"),
            retention=built.get("retention_service"),
        )

    _entry("storage_recorder", _binding_storage_recorder)

    # --- 直播近况与整场记录同步给 MaiBot（[maibot_sync]）---
    # 第 ① 段只接线订阅：心跳随 live.started 才起，第 ② 段 Agent 启动补写回顾发出的
    # streamer.recap.written 也能接住（整场记录随回顾一起补推）
    _entry(
        "maibot_sync_reporter",
        lambda: _build_maibot_sync_reporter(built["event_bus"], config, database=built["database"]),
    )

    # --- 跨端记忆与生活流交换（[maigo_sync]）---
    def _binding_maigo_bridge() -> MaiGOBridge:
        maigo_checkin_sent_log, maigo_received_log = _build_maigo_sync_logs(database=built["database"])
        maigo_bridge = _build_maigo_bridge(
            built["event_bus"],
            config,
            database=built["database"],
            checkin_sent_log=maigo_checkin_sent_log,
            received_log=maigo_received_log,
        )
        # 同步内容读取服务（「Maigo 同步」页内容页签）：出账按回填断点枚举、签入/接收按
        # 旁路留档读取；与桥是否装配无关——关掉同步后仍可浏览留档上线期间的内容
        built["maigo_content"] = _build_maigo_content(
            database=built["database"],
            checkin_sent_log=maigo_checkin_sent_log,
            received_log=maigo_received_log,
        )
        return maigo_bridge

    _entry("maigo_bridge", _binding_maigo_bridge)

    # --- 直播切片（[clipping]）：AI 选段 + ffmpeg 切割（enabled 且配了录播目录才订阅下播事件）---
    _entry(
        "clipping_service",
        lambda: _build_clipping_service(
            event_bus=built["event_bus"],
            config=config,
            database=built["database"],
            llm_service=built["llm_service"],
            diagnostics_writer=built.get("diagnostics_writer"),
        ),
    )

    # --- CollectorManager ---
    # 采集器配置位于 collectors.toml：根键 = enabled 名单 + 各采集器同名子段
    # （该文件没有 [collectors] 包裹表，拍平视图里取不到"这一个文件的这一段"，
    #  故按文件名取原始命名空间——用 get_section("collectors") 会拿到空 dict，
    #  采集器一个都不会装配）
    async def _binding_collector_manager() -> Optional["CollectorManager"]:
        collectors_config = config_service.get_file_section("collectors")
        agents_for_companions = config.get("agents", {}) if isinstance(config, dict) else {}
        if not collectors_config and not _enabled_agents_with_companions(agents_for_companions):
            return None
        logger.info("初始化 CollectorManager（src/modules/collectors/）...")
        collector_manager = CollectorManager()
        await _register_collectors_from_config(
            collector_manager,
            collectors_config or {},
            config_service,
            built["event_bus"],
            llm_service=built["llm_service"],
        )
        # 启用的 Agent 带的附属采集器（例如 Minecraft 的身体事件流、聊天流）随 Agent 一同装上，
        # 具体启动放在第 ② 段（Agent 订阅与前置续播挂接就位后）统一执行，避免早到事件无订阅方接住
        _register_companion_collectors(collector_manager, agents_for_companions, built["event_bus"])
        return collector_manager

    _entry("collector_manager", _binding_collector_manager)

    # --- SimulatorService（开发基础设施；第 ① 段只构造，setup 在第 ② 段）---
    # 默认 enabled=false 生产零装配；构造需存储仓储（人设/礼物/世界窗口）
    # + LLMManager（generate 模式）+ EventBus + 场次管理。
    # setup/启动推迟到第 ② 段（Agent 订阅之后）：replay 模式 start() 经
    # open_session 发 live.started，属业务运行态触发，第 ① 段不得做。
    async def _binding_simulator_service() -> Optional["SimulatorService"]:
        simulator_cfg = config.get("simulator", {}) if isinstance(config, dict) else {}
        if not (isinstance(simulator_cfg, dict) and simulator_cfg.get("enabled", False)):
            logger.debug("[simulator].enabled=false，零装配 SimulatorService")
            return None
        logger.info("构造 SimulatorService（src/modules/simulator/，启动在第 ② 段）...")
        return SimulatorService(
            event_bus=built["event_bus"],
            sim_repo=built["database"].sim,
            chat_repo=built["database"].chat,
            services_by_type={type(built["llm_service"]): built["llm_service"]},
            session_manager=built["session_manager"],
        )

    _entry("simulator_service", _binding_simulator_service)

    # --- 核心配置预读：TTS 基础设施段 [tts] ---
    #  AgentManager 注册 StreamerAgent 时需要 speech_config（max_queue /
    #  render_timeout_ms / enabled），TTS 引擎装配由 build_tts_infrastructure
    #  按 [tts].provider 选择；两处都消费同一段，提前预读避免重复取值。
    def _binding_tts_infra_config() -> None:
        tts_section = config.get("tts", {}) if isinstance(config, dict) else {}
        if not isinstance(tts_section, dict):
            tts_section = {}
        tts_enabled = bool(tts_section.get("enabled", False))
        tts_provider = str(tts_section.get("provider", "edge_tts") or "edge_tts")
        # TTS 引擎缺席告警器：配置说开启、引擎却没造出来时发 core.error 进运营
        # 告警通道（同来源同类 5 分钟窗内一条，节流状态随实例跨调用保留）
        tts_engine_missing_alert = TtsEngineMissingAlert(event_bus=built["event_bus"])
        if tts_enabled:
            logger.info(f"[tts] 基础设施启用：provider='{tts_provider}'（引擎将直接注入 StreamerAgent）")
        else:
            logger.info("[tts] 基础设施关闭：TTS 引擎不构造")
        built["tts_section"] = tts_section
        built["tts_enabled"] = tts_enabled
        built["tts_provider"] = tts_provider
        built["tts_engine_missing_alert"] = tts_engine_missing_alert

    _entry("tts_infra_config", _binding_tts_infra_config)

    # --- 核心配置预读：字幕基础设施段 [subtitle] ---
    #  AgentManager 注册 StreamerAgent 时需要 subtitle_service（注入后
    #  编排层驱动字幕显示）；配置源为 infra.toml [subtitle]。
    def _binding_subtitle_service() -> Any:
        subtitle_section = config.get("subtitle", {}) if isinstance(config, dict) else {}
        if not isinstance(subtitle_section, dict):
            subtitle_section = {}
        logger.info(
            f"[subtitle] 基础设施段预读完毕（keys={list(subtitle_section.keys()) if subtitle_section else '<空，使用默认>'}）"
        )
        # 字幕基础设施实例——提到 agents_config 分支之外构建，Dashboard
        # 也消费同一引用（widget 字幕由 DashboardBackend 桥接），保证
        # 两处指向同一可变对象。
        built["subtitle_section"] = subtitle_section
        return build_subtitle_infrastructure(subtitle_section)

    _entry("subtitle_service", _binding_subtitle_service)

    # --- AgentManager + StreamerAgent ---
    # 以下条目按 [agents] 段是否配置整体门控：无 [agents] 段时全部返回 None，
    # 但条目与产物键仍然就位，后续 provider 启动段与 Dashboard 装配段按 None 安全引用。
    def _agents_enabled() -> Dict[str, Any]:
        return config.get("agents", {}) if isinstance(config, dict) else {}

    async def _binding_tool_registry() -> Optional[ToolRegistry]:
        if not _agents_enabled():
            return None
        logger.info("初始化 AgentManager（src/agents/）...")
        # 挂载 EventBus：工具调用完成后广播 tool.result.<name>（Dashboard 溯源消费）；
        # 熔断器连续失败阈值由 [tools.health].failure_threshold 控制（<=0 关闭熔断）
        tools_health_cfg = (config.get("tools") or {}).get("health", {}) if isinstance(config, dict) else {}
        if not isinstance(tools_health_cfg, dict):
            tools_health_cfg = {}
        # 注意不可用 `or 3` 兜底：会把用户显式配置的 0（关闭熔断）吞成 3
        failure_threshold = int(tools_health_cfg.get("failure_threshold", 3))
        tool_registry = ToolRegistry(event_bus=built["event_bus"], failure_threshold=failure_threshold)
        # 工具运营面（提供者目录视图 / 健康快照 / 重连编排）：只读伴生对象，随 registry 一并交给 Dashboard
        built["tools_health_cfg"] = tools_health_cfg
        built["tools_failure_threshold"] = failure_threshold
        built["tool_operations"] = ToolOperations(tool_registry)
        return tool_registry

    _entry("tool_registry", _binding_tool_registry)

    async def _binding_agent_manager() -> Optional["AgentManager"]:
        if not _agents_enabled():
            return None
        # Agent 守护（心跳巡检 + 自动重建）：配置来自 [agent_supervisor] 段（infra.toml）
        supervisor_section = config.get("agent_supervisor", {}) if isinstance(config, dict) else {}
        if not isinstance(supervisor_section, dict):
            supervisor_section = {}
        supervisor_config = AgentSupervisorConfig.from_dict(supervisor_section)
        # 仓储门面随构造注入成员：Dashboard 动态启用 Agent 时 enable_agent
        # 回退到这个成员（与 tool_registry 同一回退模式），
        # 保证动态启用的 StreamerAgent 与启动装配拿到同一批仓储
        return AgentManager(
            tool_registry=built["tool_registry"],
            database=built["database"],
            embedding_setup=built["embedding_setup"],
            # 删除/遮名服务：回忆工具与线索推送按它遮名、核对遗忘命令
            privacy_service=built["privacy_service"],
            # 存储账本：下播收尾由主播 Agent 编排（等道别与整理落库后再做清理）
            storage_recorder=built["storage_recorder"],
            lead_coordinator=None,
            maigo_bridge=built["maigo_bridge"],
            supervisor_config=supervisor_config,
        )

    _entry("agent_manager", _binding_agent_manager)

    async def _binding_tts_engine() -> Optional["TTSProvider"]:
        if not _agents_enabled():
            return None
        # 口型分析器（avatar 共享件，调参 [avatar.lipsync]；拍平后顶层键 lipsync）：
        # 在 TTS 装配前构造，
        # 作为音频分接经构造链注入播放器；enabled=False / 配置非法时为 None（不分接）。
        lipsync_analyzer = None
        lipsync_cfg = config.get("lipsync", {}) if isinstance(config, dict) else {}
        if isinstance(lipsync_cfg, dict) and lipsync_cfg.get("enabled", True):
            try:
                from src.modules.avatar.lipsync import LipSyncAnalyzer

                lipsync_analyzer = LipSyncAnalyzer(config=dict(lipsync_cfg))
                logger.info("口型分析器已构造（[avatar.lipsync]）")
            except Exception as exc:
                logger.warning(f"口型分析器构造失败（口型不分接）: {type(exc).__name__}: {exc}")

        # 句间隙检测分接（字幕拆句的信号源，src/modules/tts 自治件）：
        # 与口型分析器并列扇出到播放器分接；构造失败只降级不阻断装配。
        sentence_boundary_sink = None
        try:
            from src.modules.tts.silence_watch import SentenceBoundarySink

            sentence_boundary_sink = SentenceBoundarySink(built["event_bus"])
            logger.info("句间隙检测分接已构造（字幕拆句信号源）")
        except Exception as exc:
            logger.warning(f"句间隙检测分接构造失败（字幕不拆句）: {type(exc).__name__}: {exc}")

        # 播放器只挂一个分接，多个消费者（口型分析、句间隙检测）经扇出合并；
        # 都没装配时为 None（不分接）。
        audio_sinks = [sink for sink in (lipsync_analyzer, sentence_boundary_sink) if sink is not None]
        audio_sink = FanOutAudioSink(audio_sinks) if audio_sinks else None

        # TTS 引擎实例（基础设施，不经 ToolRegistry）：按 [tts] 段装配；
        # 失败 / 关闭时返回 None，StreamerAgent 走 TTS 关闭路径。分接消费者经
        # 构造链注入播放器（播放器对所有 sink 调用 fail-soft）；
        # LLMManager 经签名透传（仅 omni_tts 引擎消费）。
        tts_engine = build_tts_infrastructure(
            built["tts_section"], event_bus=built["event_bus"], audio_sink=audio_sink, llm_service=built["llm_service"]
        )
        # 播放子进程随装配预热，不等第一句：冷启动（解释器与音频库加载数秒）
        # 会让首句 open 握手撞 5 秒应答超时，整句静音且账面记正常完成
        # （2026-12-07 场 90 实证）。预热失败只告警，首句播放时按原路径重试。
        if tts_engine is not None:
            warmup_playback = getattr(tts_engine, "warmup_playback", None)
            if callable(warmup_playback):
                try:
                    warmup_playback()
                except Exception as exc:
                    logger.warning(f"TTS 播放预热失败（首句播放时将重试）: {exc}")
        # 配置说开启语音、引擎却没造出来 = 配置与实际不一致：这场直播全程只
        # 有字幕没有声音，而字幕照常出字，运营者从直播画面上看不出来。发
        # core.error 进运营告警通道（WebUI 通知与告警收件箱）。有意关闭
        # （配置 enabled=false）不是矛盾态，不报。
        await built["tts_engine_missing_alert"].report_missing_engine(
            config_enabled=built["tts_enabled"],
            engine=tts_engine,
            provider=built["tts_provider"],
        )
        built["lipsync_analyzer"] = lipsync_analyzer
        return tts_engine

    _entry("tts_engine", _binding_tts_engine)

    async def _binding_avatar_tracking() -> Optional[TrackingRuntime]:
        if not _agents_enabled():
            return None
        # 面捕合成器（avatar 共享件，调参 [avatar.tracking]；拍平后顶层键 tracking）：
        # 订阅发言与播放事件、接上口型信号，逐帧算出形象姿态；各平台在 avatar 装配时
        # 把自己的面捕驱动挂上来。是否装配了 TTS 决定表情等"开始播放"还是发言即上脸。
        tracking_cfg = config.get("tracking", {}) if isinstance(config, dict) else {}
        tracking_cfg = tracking_cfg if isinstance(tracking_cfg, dict) else {}
        if not tracking_cfg.get("enabled", True):
            return None
        try:
            avatar_tracking = TrackingRuntime(
                TrackingConfig.from_dict(dict(tracking_cfg)),
                event_bus=built["event_bus"],
                lipsync_analyzer=built["lipsync_analyzer"],
                tts_enabled=built["tts_engine"] is not None,
            )
            await avatar_tracking.start()
            return avatar_tracking
        except Exception as exc:
            logger.warning(f"面捕合成器构造失败（形象不被逐帧驱动）: {type(exc).__name__}: {exc}")
            return None

    _entry("avatar_tracking", _binding_avatar_tracking)

    def _binding_thinking_hub() -> Optional["StreamPreviewHub"]:
        if not _agents_enabled():
            return None
        # 思考流旁路 hub（只读观察者专用：只读通道，把 Agent 思考流增量推给 dashboard
        # 展示，不参与决策回路）：Agent 装配先于 dashboard 启动，
        # ws 通道延迟绑定（dashboard 就绪后 attach_ws）；未绑定期间 delta 丢弃。
        # 配置从 [agents.streamer.thinking_stream] 子段读取（嵌套结构）。
        agents_config = _agents_enabled()
        _streamer_sub = agents_config.get("streamer", {}) if isinstance(agents_config, dict) else {}
        _thinking_sub = _streamer_sub.get("thinking_stream", {}) if isinstance(_streamer_sub, dict) else {}
        return StreamPreviewHub(
            flush_interval_ms=int(_thinking_sub.get("flush_interval_ms", 100) or 100),
            buffer_max=int(_thinking_sub.get("buffer_max", 400) or 400),
        )

    _entry("thinking_hub", _binding_thinking_hub)

    async def _binding_task_tracker() -> Optional["TaskTracker"]:
        if not _agents_enabled():
            return None
        # --- 通用任务基建（[tools.tasks] 段读取，缺省用默认节拍；支撑跨轮委托的异步任务跟踪）---
        # 记录表挂事件总线（task.changed 广播）；跟踪循环与 Agent 生命周期同步启停。
        _tools_cfg_tmp = (config.get("tools") or {}) if isinstance(config, dict) else {}
        task_records = TaskRecords(event_bus=built["event_bus"])
        tasks_poll_ms, tasks_wait_ms, stall_auto_cancel_alerts = resolve_tasks_config(
            _tools_cfg_tmp if isinstance(_tools_cfg_tmp, dict) else None,
        )
        task_tracker = TaskTracker(
            built["tool_registry"],
            task_records,
            poll_interval_ms=tasks_poll_ms,
            wait_timeout_ms=tasks_wait_ms,
        )
        task_tracker.start()
        built["task_records"] = task_records
        built["stall_auto_cancel_alerts"] = stall_auto_cancel_alerts
        logger.info(f"任务跟踪循环已启动（poll_interval_ms={tasks_poll_ms}, wait_timeout_ms={tasks_wait_ms}）")
        return task_tracker

    _entry("task_tracker", _binding_task_tracker)

    async def _binding_lead_coordinator() -> Optional["LeadCoordinator"]:
        if not _agents_enabled():
            return None
        # speech_config 推导（组合根职责）：兜底与 Schema 默认一致
        # （render_timeout_ms 防引擎卡死的上限语义；wait_playback* 发言等
        # 播放的背压语义，0 = 不限时的约定同上）
        _tts = built["tts_section"] if isinstance(built["tts_section"], dict) else {}
        _speech_cfg = {
            "enabled": bool(_tts.get("enabled", False)),
            "max_queue": int(_tts.get("max_queue", 3) or 3),
            "render_timeout_ms": int(_tts.get("render_timeout_ms", 60000) or 0),
            "wait_playback": bool(_tts.get("wait_playback", True)),
            "wait_playback_timeout_ms": int(_tts.get("wait_playback_timeout_ms", 60000) or 0),
            "max_pending": int(_tts.get("max_pending", 1)),
        }
        built["speech_config"] = _speech_cfg
        # 动态主从协调器（组合根唯一单例）：先于 Agent 注册构造并回填到 AgentManager，
        # 确保启动装配与后续动态启用/热重启均注入同一协调器实例
        lead_coordinator = LeadCoordinator(built["agent_manager"], event_bus=built["event_bus"])
        built["agent_manager"].set_lead_coordinator(lead_coordinator)
        return lead_coordinator

    _entry("lead_coordinator", _binding_lead_coordinator)

    async def _binding_agent_registration() -> None:
        if not _agents_enabled():
            return None
        await _register_agents_from_config(
            built["agent_manager"],
            _agents_enabled(),
            config_service,
            deps=AgentDeps(
                llm_manager=built["llm_service"],
                prompt_manager=get_prompt_manager(),
                event_bus=built["event_bus"],
                tool_registry=built["tool_registry"],
                thinking_sink=built["thinking_hub"],
                speech_config=built["speech_config"],
                stall_auto_cancel_alerts=built["stall_auto_cancel_alerts"],
                tts_engine=built["tts_engine"],
                # 字幕服务永远传入；跟随播放 vs 直出由 SpeechDispatcher 构造期择流
                subtitle_service=built["subtitle_service"],
                session_manager=built["session_manager"],
                # 按域仓储门面（对话历史/流程单/场次/话题/承诺/档案/记忆/
                # 游戏名册等统一从这里拆）；database 缺失 = StreamerAgent
                # 历史读取等仓储能力整体短路
                database=built["database"],
                embedding_setup=built["embedding_setup"],
                # 删除/遮名服务：回忆工具与线索推送按它遮名、核对遗忘命令
                privacy_service=built["privacy_service"],
                # 存储账本：主播 Agent 据此编排下播收尾
                storage_recorder=built["storage_recorder"],
                # 组合根无独立 context 组装配置来源：显式 None（Planner 走内置默认）
                context_assembler_config=None,
                task_tracker=built["task_tracker"],
                task_records=built["task_records"],
                lead_coordinator=built["lead_coordinator"],
                maigo_bridge=built["maigo_bridge"],
            ),
        )

    _entry("agent_registration", _binding_agent_registration)

    async def _binding_core_tools() -> None:
        if not _agents_enabled():
            return None
        # --- 核心域工具（avatar 平台名单 / studio 域开关，L2 Provider）---
        # 在 agent_manager.start_all() 之前完成 → StreamerAgent._on_start()
        # 调用 _register_tools() 时 registry 已就绪，可与 L2 工具同台。
        # 配置：bind_core_tools 读取 [tools] 段的域开关（studio.obs 等）与
        # avatar.toml 的平台启用名单（[avatar.platform].enabled），名单/开关
        # 命中才装配该提供者。TTS/字幕装配由核心 [tts]/[subtitle] 段驱动
        # （见各自 build 入口），不在本条目。
        tools_cfg = (config.get("tools") or {}) if isinstance(config, dict) else {}
        tools_section = tools_cfg if isinstance(tools_cfg, dict) else {}
        avatar_platform = (config.get("platform") or {}) if isinstance(config, dict) else {}

        core_report = bind_core_tools(
            built["tool_registry"],
            tools_section,
            event_bus=built["event_bus"],
            lipsync_analyzer=built["lipsync_analyzer"],
            avatar_platform=avatar_platform,
            # 平台自带的字幕显示面（VRChat 头顶聊天框）登记为同一个字幕服务的后端，跟随已选定的字幕源
            subtitle_service=built["subtitle_service"],
            avatar_tracking=built["avatar_tracking"],
        )
        from src.modules.tools.bootstrap import CORE_MEMBER_COUNT, FAILED

        # 装配成功不看工具数：连接型提供者装配期 0 工具、VTS 按设计不暴露工具，都算成功
        core_succeeded = sum(1 for c in core_report.values() if c != FAILED)
        core_failed = [name for name, count in core_report.items() if count == FAILED]
        core_skipped = CORE_MEMBER_COUNT - len(core_report)
        skipped_note = f"，跳过（未配置）{core_skipped} 个" if core_skipped else ""
        failed_note = f"，失败包: {core_failed}" if core_failed else ""
        logger.info(
            f"核心工具包已绑定: 成功 {core_succeeded}/{len(core_report)}（尝试装配数）"
            f"{skipped_note}，合计新增 {sum(max(c, 0) for c in core_report.values())} 个工具" + failed_note
        )

    _entry("core_tools", _binding_core_tools)

    async def _binding_prelive_manager() -> Optional["PreliveCoordinator"]:
        if not _agents_enabled():
            return None

        # --- 候场倒计时与临时维护协调器 ---
        # 候场不建正式场次（不落库、主播静默），只预热组件、预同步 MaiGO 并切 OBS
        # 倒计时场景；到点再走 LiveSessionManager.open_session 正式开播。
        def _prelive_config_snapshot() -> PreliveConfigSchema:
            if config_service is not None:
                latest_raw = config_service.get_section("prelive", None)
                if isinstance(latest_raw, dict):
                    return PreliveConfigSchema(**latest_raw)
            raw = config.get("prelive", {}) if isinstance(config, dict) else {}
            return PreliveConfigSchema(**raw) if isinstance(raw, dict) else PreliveConfigSchema()

        prelive_config = _prelive_config_snapshot()

        def _prelive_obs_provider() -> Optional[Any]:
            if built["tool_registry"] is None:
                return None
            return next((p for p in built["tool_registry"].providers() if getattr(p, "name", None) == "obs"), None)

        async def _prelive_switch_scene(scene_name: str) -> bool:
            provider = _prelive_obs_provider()
            if provider is None:
                return False
            return bool(await provider.switch_scene(scene_name))

        def _prelive_scene_names() -> Dict[str, str]:
            provider = _prelive_obs_provider()
            typed = getattr(provider, "typed_config", None)
            return {
                "countdown": str(getattr(typed, "countdown_scene", "") or ""),
                "live": str(getattr(typed, "live_scene", "") or ""),
                "maintenance": str(getattr(typed, "maintenance_scene", "") or ""),
            }

        prelive_manager = PreliveCoordinator(
            event_bus=built["event_bus"],
            session_manager=built["session_manager"],
            config=prelive_config,
            obs_switch_scene=_prelive_switch_scene,
            obs_scene_names=_prelive_scene_names,
            maigo_bridge=built["maigo_bridge"],
            config_provider=_prelive_config_snapshot,
        )
        prelive_manager.bind_events()
        logger.info(
            f"候场倒计时协调器已装配（启用={prelive_config.enabled}，"
            f"默认时长={prelive_config.default_duration_ms // 1000}秒）"
        )
        return prelive_manager

    _entry("prelive_manager", _binding_prelive_manager)

    def _binding_avatar_act_tools() -> None:
        if not _agents_enabled():
            return None
        # --- 形象动作工具（avatar_act：主播有意发起身体动作的唯一入口，委托面捕合成器）---
        # 组合根直接注册（无外部连接）；跟随 [avatar.platform].enabled 名单语义——
        # 名单为空即皮套整体未启用，工具也从列表消失，避免动作写入无人承接的
        # 合成器时间线却回 success
        avatar_platform = (config.get("platform") or {}) if isinstance(config, dict) else {}
        avatar_platform_enabled = avatar_platform.get("enabled", []) if isinstance(avatar_platform, dict) else []
        avatar_platform_enabled = avatar_platform_enabled if isinstance(avatar_platform_enabled, list) else []
        if built["avatar_tracking"] is not None and avatar_platform_enabled:
            register_avatar_act_tools(built["tool_registry"], built["avatar_tracking"])
        elif built["avatar_tracking"] is not None:
            logger.info("皮套平台未启用，avatar_act 工具不注册")

    _entry("avatar_act_tools", _binding_avatar_act_tools)

    def _binding_vision_tools() -> None:
        if not _agents_enabled():
            return None
        # --- 视觉基础模块工具 look_at_screen（L2 DI：组合根注入 mss 截屏后端）---
        # bootstrap 明文不接管 DI 工具（见 bootstrap.py 注释），由组合根按 [tools.vision] 开关装配
        tools_cfg = (config.get("tools") or {}) if isinstance(config, dict) else {}
        tools_section = tools_cfg if isinstance(tools_cfg, dict) else {}
        vision_cfg = tools_section.get("vision", {}) if isinstance(tools_section, dict) else {}
        if not (isinstance(vision_cfg, dict) and vision_cfg.get("enabled", False)):
            return None
        vision_config = vision_cfg.get("config", {}) if isinstance(vision_cfg.get("config"), dict) else {}
        # 读屏是公共工具（text_adv 的观察循环经 RegistryVisionReader 调用），
        # 可见名单 ["*"] 由 ToolSpec 自行声明（见 look_at_screen 模块），
        # 不吃"默认仅主播"的 fail-closed 名单
        built["tool_registry"].register_provider(
            LookAtScreenProvider(
                config=vision_config,
                screen_capture=MssScreenCapture(),
                text_reader=LlmVisionTextReader(
                    llm_manager=built["llm_service"],
                    prompt_manager=get_prompt_manager(),
                ),
                llm_manager=built["llm_service"],
            ),
        )
        logger.info("look_at_screen 已注册（mss 截屏后端 + VLM reader，视觉调用方按需跳过 VLM）")

    _entry("vision_tools", _binding_vision_tools)

    async def _binding_mcp_tools() -> None:
        if not _agents_enabled():
            return None
        agents_section = (config.get("agents") or {}) if isinstance(config, dict) else {}
        agents_enabled = (agents_section.get("enabled") or []) if isinstance(agents_section, dict) else []
        reserved_mcp_servers: set[str] = set()
        if "minecraft" in agents_enabled:
            mc_section = agents_section.get("minecraft") if isinstance(agents_section, dict) else None
            mc_mcp = mc_section.get("mcp") if isinstance(mc_section, dict) else None
            mc_mcp_enabled = bool(mc_mcp.get("enabled", True)) if isinstance(mc_mcp, dict) else True
            if mc_mcp_enabled:
                # 启用中的 Agent 私有管理同名 MCP 服务时，全局装配跳过以避免抢先注册占位并争抢会话
                reserved_mcp_servers.add("maicraft")

        # --- 通用 MCP 外部工具源（[tools.mcp] 段驱动；可选能力，失败不阻断启动）---
        # 必须在 start_all() 之前装配：任何启动阶段查询工具清单的消费方
        # 需看到已注册的 MCP 工具。配置示例：
        #   [tools.mcp]  enabled = true
        #   [tools.mcp.config.servers.my_server]  url = "http://127.0.0.1:8766/mcp"
        tools_cfg = (config.get("tools") or {}) if isinstance(config, dict) else {}
        tools_section = tools_cfg if isinstance(tools_cfg, dict) else {}
        mcp_pack = tools_section.get("mcp", {}) if isinstance(tools_section, dict) else {}
        if isinstance(mcp_pack, dict) and mcp_pack.get("enabled", False):
            mcp_cfg = mcp_pack.get("config", {}) if isinstance(mcp_pack.get("config"), dict) else {}
            try:
                # 延迟 import：fastmcp 为可选重型依赖（避免启动强制加载）
                from src.modules.mcp import bind_mcp_tools

                mcp_report = await bind_mcp_tools(
                    built["tool_registry"],
                    mcp_cfg,
                    reserved_server_names=reserved_mcp_servers,
                )
                ok_count = sum(1 for s in mcp_report.values() if s["ok"])
                server_count = len(mcp_report)
                logger.info(f"MCP 外部工具源装配完成: 成功 {ok_count}/{server_count} 个 server")
                for sname, sinfo in mcp_report.items():
                    if not sinfo["ok"]:
                        logger.warning(f"MCP server '{sname}' 装配失败: {sinfo['error']}")
            except Exception as exc:  # noqa: BLE001 - MCP 装配失败不阻断启动
                logger.warning(f"MCP 外部工具源装配异常（跳过）: {type(exc).__name__}: {exc}")
        elif isinstance(mcp_pack, dict) and "servers" in (mcp_pack.get("config") or {}):
            logger.warning("[tools.mcp].enabled=false 但配置了 servers —— MCP 工具未装配")

    _entry("mcp_tools", _binding_mcp_tools)

    def _binding_tools_finalize() -> None:
        if not _agents_enabled():
            return None
        tools_cfg = (config.get("tools") or {}) if isinstance(config, dict) else {}
        tools_section = tools_cfg if isinstance(tools_cfg, dict) else {}
        if "text_adv" in ((config.get("agents") or {}).get("enabled") or []):
            # 感知能力装配检查：读屏依赖 vision_look_at_screen 注册，帧采集依赖 mss 可用；
            # 缺任一环则观察循环与工具的感知都走空快照降级路径
            if "vision_look_at_screen" not in built["tool_registry"]:
                logger.warning(
                    "文字冒险 Agent 已启用但感知读屏未装配"
                    "（vision_look_at_screen 未注册，[tools.vision].enabled=false？）"
                    "——读屏将走空快照降级路径"
                )
            if not MssScreenCapture().list_monitors():
                logger.warning("文字冒险 Agent 已启用但帧采集未装配（mss 不可用）——帧采集将走空快照降级路径")

        # --- 工具级停用（[tools].disabled_tools 列表；在全部装配完成后应用）---
        # 停用的工具保留在注册表中（工具页可见全集），但对 LLM 不可见且调用被拒绝
        disabled_raw = tools_section.get("disabled_tools") if isinstance(tools_section, dict) else []
        disabled_names = [n for n in disabled_raw if isinstance(n, str)] if isinstance(disabled_raw, list) else []
        if disabled_names:
            applied = built["tool_registry"].apply_disabled(disabled_names)
            logger.info(f"已按 [tools].disabled_tools 停用 {applied} 个工具（重启前配置为唯一事实源）")

    _entry("tools_finalize", _binding_tools_finalize)

    async def _binding_health_monitor() -> Optional["ToolHealthMonitor"]:
        if not _agents_enabled():
            return None
        # --- 工具熔断器探活（[tools.health]；装配期启动 monitor，shutdown 关闭）---
        # monitor 必须先于 agents 启动：agents 已经在跑的情况下熔断工具的恢复不能
        # 滞后；started=True 后在 [agents] 任何使用 registry 的调用都能看到探活结果。
        tools_health_cfg = built["tools_health_cfg"]
        if not bool(tools_health_cfg.get("enabled", True)):
            logger.info("[tools.health].enabled=false：仅保留 ToolRegistry 熔断判定，跳过探活循环")
            return None
        probe_interval_ms = int(tools_health_cfg.get("probe_interval_ms", 30000) or 30000)
        health_monitor = ToolHealthMonitor(
            built["tool_registry"],
            built["event_bus"],
            probe_interval_ms=probe_interval_ms,
        )
        health_monitor.start()
        logger.info(
            f"ToolHealthMonitor 已启动（probe_interval_ms={probe_interval_ms}, "
            f"failure_threshold={built['tools_failure_threshold']}）"
        )
        return health_monitor

    _entry("health_monitor", _binding_health_monitor)

    async def _binding_delegation_core() -> Optional[Any]:
        if not _agents_enabled():
            return None
        # --- 框架 Agent 控制与委派原语（provider=framework；组合根单例 DelegationCore 供工具面与控制接口共享）---
        from src.modules.agents.control import DelegationCore, build_agent_control_provider

        delegation_core = DelegationCore(built["agent_manager"], built["task_records"], event_bus=built["event_bus"])

        def _wrapup_active() -> bool:
            # 解说收尾守卫的状态事实源：场次管理器的 wrapup_active_pk（非空整数 = 正在准备下播）；
            # 场次管理器缺席（极简装配）时视为不在收尾
            return isinstance(getattr(built["session_manager"], "wrapup_active_pk", None), int)

        if built["tool_registry"] is not None:
            framework_provider = build_agent_control_provider(
                built["agent_manager"],
                built["task_records"],
                event_bus=built["event_bus"],
                delegation_core=delegation_core,
                lead_coordinator=built["lead_coordinator"],
                wrapup_active_provider=_wrapup_active,
            )
            framework_count = built["tool_registry"].register_provider(framework_provider)
            logger.info(f"framework 工具已注册（控制+委派，新增 {framework_count} 个）")
        return delegation_core

    _entry("delegation_core", _binding_delegation_core)

    async def _binding_agent_startup() -> None:
        agent_manager = built.get("agent_manager")
        if agent_manager is None:
            return None
        await agent_manager.start_all()
        # 守护循环在所有 Agent 启动后开启（巡检只看活跃 Agent）
        agent_manager.start_supervisor()
        logger.info(f"AgentManager 已启动（{len(agent_manager)} 个 Agent）")

    _entry("agent_startup", _binding_agent_startup)

    # --- 装配第 ② 段：启动/触发（进入本段前所有 event_bus.on 与热重启续播场次挂接已就位）---
    # 契约：第 ① 段只构造与接线，不改变业务运行态；触发类组件在此段启动，
    # 保证边界事件（live.started 等）与采集器早到事件发出时订阅方和场次归属均已就位。
    async def _binding_resume_emit() -> None:
        if session_manager_auto_start:
            await built["session_manager"].emit_deferred_resume()

    _entry("resume_emit", _binding_resume_emit)

    async def _binding_collector_start() -> None:
        if built["collector_manager"] is not None:
            await built["collector_manager"].start_all()
            logger.info(f"CollectorManager 已启动（{len(built['collector_manager'])} 个 Collector）")

    _entry("collector_start", _binding_collector_start)

    async def _binding_simulator_setup() -> None:
        # SimulatorService 只装配不启动（启用与生成分离，生成循环由
        # 用户在 WebUI 显式发起，重启后不自动恢复）。
        if built["simulator_service"] is not None:
            await built["simulator_service"].setup(config_service)
            logger.info("SimulatorService 已装配待命（[simulator].enabled=true；生成循环由 WebUI 显式启动）")

    _entry("simulator_setup", _binding_simulator_setup)

    def _binding_tool_audit() -> None:
        # --- ToolRegistry 工具审计：所有 Agent 声明的工具是否都已注册实现 ---
        agent_manager = built["agent_manager"]
        if agent_manager is not None and agent_manager.tool_registry is not None:
            registry = agent_manager.tool_registry
            logger.info(f"ToolRegistry 就绪（{len(registry)} 个工具已注册）")
            missing = agent_manager.audit_tools(registry)
            if missing:
                logger.warning(f"审计发现 {len(missing)} 个已声明但缺失实现的工具: {missing}")
            else:
                logger.info("工具审计通过：所有 Agent 声明的工具均已在 ToolRegistry 中找到实现")

    _entry("tool_audit", _binding_tool_audit)

    async def _binding_providers_start() -> None:
        # --- Provider 生命周期启动（连接型 Provider 建立外部连接）---
        # 逐个调用 setup（VTS 建连 + 断线重连循环 + idle 动画等）；MCP 等自管理
        # 生命周期者由 registry 内部跳过。dry 模式仅构造不启动（与其余
        # auto_start 参数语义一致）。单 Provider 失败已隔离，不阻断启动。
        if built["tool_registry"] is not None and providers_auto_start:
            await built["tool_registry"].start_providers()

    _entry("providers_start", _binding_providers_start)

    # --- DashboardServer ---
    # LogStreamer 仅在有消费者（Dashboard 日志页）时装配：dashboard 关闭时
    # 它只剩落盘副作用（无 WS 广播出口），照建不误正是测试污染 logs/webui 的
    # 入口之一。persist 开关与落盘目录由调用方决定（--dry/测试装配传 False）。
    def _binding_problem_feedback_push() -> ProblemFeedbackPushService:
        # 问题反馈推送服务（开发群渠道）：记录落库事件到达即往开发群推一条；
        # 频道别名取自 [agents.minecraft.problem_feedback.push]；
        # 没启用 MaiGO 同步时服务照常构造（poster 为 None），配了别名会记一行没推成
        agents_config = _agents_enabled()
        minecraft_section = agents_config.get("minecraft") if isinstance(agents_config, dict) else None
        push_section = (
            minecraft_section.get("problem_feedback", {}).get("push", {}) if isinstance(minecraft_section, dict) else {}
        )
        maigo_group_channel = str(push_section.get("maigo_group", "") or "")
        return ProblemFeedbackPushService(
            event_bus=built["event_bus"],
            delivery_repo=built["database"].game_problem_feedback_delivery,
            feedback_repo=built["database"].game_problem_feedback,
            poster=built["maigo_bridge"],
            maigo_group_channel=maigo_group_channel,
        )

    _entry("problem_feedback_push_service", _binding_problem_feedback_push)

    async def _binding_dashboard_server() -> Optional["DashboardServer"]:
        dashboard_config = config.get("dashboard", {}) if isinstance(config, dict) else {}
        if not dashboard_config.get("enabled", True):
            return None
        log_streamer = await _start_log_streamer(
            persist=log_streamer_persist,
            persist_dir=log_streamer_persist_dir,
        )
        built["log_streamer"] = log_streamer
        return await _start_dashboard(
            dashboard_config,
            dev_webui,
            built["event_bus"],
            config_service,
            built["collector_manager"],
            built["agent_manager"],
            built.get("tool_operations"),
            built["llm_service"],
            log_streamer,
            built["simulator_service"],
            built["event_recorder"],
            built["session_manager"],
            session_repo=built["database"].sessions,
            # 候场协调器仅在配置含 agents 段时装配（登记进 built），此处按 built 安全读取，
            # 极简配置（无 agents 段）下为 None，dashboard 以无候场能力形态正常启动
            prelive_manager=built.get("prelive_manager"),
            llm_repo=built["database"].llm,
            rundown_repo=built["database"].rundowns,
            # 场次复盘聚合/导出的数据源：game_events 计数与 db 快照副本路径
            event_repo=built["database"].events,
            storage_db_path=built["database"].db_path,
            # 直播切片编排（WebUI 切片页业务面）
            clipping_service=built["clipping_service"],
            # 复盘总结面板读 session_recaps；流程单执行面板读变更事实行
            # 承诺表：承诺与场次档案（下播整理写入；WebUI 查看与纠错）
            commitments_repo=built["database"].commitments,
            archive_repo=built["database"].archive,
            # 复盘页「本场记忆线索」：被动想起推了什么、用上没有
            memory_cue_log_repo=built["database"].memory_cue_log,
            # 记忆页人工审核：改标题、标稳定、放回快照、新增一行、标已审
            memory_review_repo=built["database"].memory_review,
            # 记忆页观众候选审核区：批准才进记忆
            viewer_candidate_repo=built["database"].viewer_candidates,
            # 记忆页"游戏里的人"：玩家列表、观众对号确认
            game_player_repo=built["database"].game_players,
            # 模型页语义检索区：嵌入客户端建没建起来、是不是在退避
            embedding_setup=built["embedding_setup"],
            # 主播记忆页查看与编辑长期记忆文件（MEMORY.md）
            rundown_transition_repo=built["database"].rundown_transitions,
            # 流程单执行视图补"还没走到"的计划环节（该场实例快照）
            rundown_instance_repo=built["database"].rundown_instances,
            # 编排页提问箱：运营塞的话题卡，主播杂谈冷场时抽来开话头
            talk_card_repo=built["database"].talk_cards,
            # 游戏问题反馈（WebUI 查看、推送重发与 issue 落账）
            problem_feedback_repo=built["database"].game_problem_feedback,
            problem_feedback_delivery_repo=built["database"].game_problem_feedback_delivery,
            # 观众域查询接口：列表 / 档案 / 对话 / 贡献聚合直查存储层
            viewer_repo=built["database"].viewers,
            chat_repo=built["database"].chat,
            # 话题快照仓储：控制台话题行首屏回填端点直查 timeline_summary
            topic_repo=built["database"].topics,
            # 模拟域仓储：模拟器页"启用"按钮运行期装配 SimulatorService 的数据源
            sim_repo=built["database"].sim,
            # 切片运行期装配工厂需要完整库门面（多仓储同源）
            database=built["database"],
            # MaiGO 跨端记忆同步桥：控制台同步页与健康墙的数据源
            maigo_bridge=built["maigo_bridge"],
            # 问题反馈推送服务（开发群渠道）：自动推送与接口重发共用同一个实例
            problem_feedback_push_service=built["problem_feedback_push_service"],
            # 同步内容读取服务：「Maigo 同步」页内容页签的出账/签入/接收留档数据源
            maigo_content=built.get("maigo_content"),
            # 观众画像仓储：/api/v1/memory/* 管理接口与主播 Agent 共用同一张表
            # 观众身份人工处理：待确认页、合并与取消关联
            viewer_identity_repo=built["database"].viewer_identity,
            privacy_service=built["privacy_service"],
            # 任务卡快照与运营委派的数据源（通用任务基建 + 组合根单例委派受理核心 + 动态主从协调器）
            task_tracker=built["task_tracker"],
            delegation_core=built.get("delegation_core"),
            lead_coordinator=built["lead_coordinator"],
            # 请求历史管理器：与引擎写入侧同源的共享实例
            request_history_manager=built["request_history_manager"],
            # 基础设施直测面：/api/v1/debug/subtitle|tts 端点的数据源
            subtitle_service=built["subtitle_service"],
            tts_engine=built.get("tts_engine"),
            avatar_tracking=built.get("avatar_tracking"),
            instance_lock=instance_lock,
        )

    _entry("dashboard_server", _binding_dashboard_server)

    def _binding_subtitle_backend() -> None:
        # Dashboard 字幕后端注册：StreamerAgent 与 Dashboard 共享同一
        # subtitle_service 引用，新 Backend 注册后 show/clear 自动广播到 widget。
        # 仅当 [subtitle].backends 显式包含 "dashboard" 时注册——纯 tk_gui
        # 配置不应拉起 Dashboard 广播链路。
        dashboard_server = built.get("dashboard_server")
        if dashboard_server is None or dashboard_server.widget_service is None:
            return None
        subtitle_section = built["subtitle_section"]
        subtitle_backends = (
            subtitle_section.get("backends", ["tk_gui"]) if isinstance(subtitle_section, dict) else ["tk_gui"]
        )
        if not isinstance(subtitle_backends, list):
            subtitle_backends = ["tk_gui"]
        if "dashboard" in subtitle_backends:
            built["subtitle_service"].register_backend(DashboardBackend(dashboard_server.widget_service))
            logger.info("DashboardBackend 已注册到 subtitle_service")

    _entry("subtitle_backend", _binding_subtitle_backend)

    def _binding_thinking_attach() -> None:
        # 思考流旁路 hub 绑定 WS 通道（Agent 装配先于 dashboard 启动，见构造处）
        dashboard_server = built.get("dashboard_server")
        if (
            built["thinking_hub"] is not None
            and dashboard_server is not None
            and dashboard_server.ws_handler is not None
        ):
            built["thinking_hub"].attach_ws(dashboard_server.ws_handler)
            logger.info("StreamPreviewHub 已绑定 dashboard WS 通道")

    _entry("thinking_attach", _binding_thinking_attach)

    # --- 逐条构造：按登记顺序执行，产物按条目名记入 built（同步闭包直接取返回值）---
    for entry in entries:
        product = entry.build()
        if inspect.isawaitable(product):
            product = await product
        built[entry.name] = product

    # --- 组件装配完成 ---
    components = _components_from_built(built, instance_lock=instance_lock)
    # 绑定热重启完整停机回调：走与正常退出相同的反向清理链（停采集器/Agent → 停控制台 →
    # 等 StorageRecorder/EventBus/在途 LLM 出账收敛 → 关 SQLite → 释放单实例锁），
    # 仅跳过 close_session 以保留进行中场次供新进程前置续播
    dashboard_server = built["dashboard_server"]
    if dashboard_server is not None:
        set_shutdown_cb = getattr(dashboard_server, "set_shutdown_callback", None)
        if callable(set_shutdown_cb):
            set_shutdown_cb(
                lambda: run_shutdown(
                    components,
                    diagnostics_writer=built.get("diagnostics_writer"),
                    settle_active_session=False,
                    reraise_cancelled=False,
                )
            )
    return components


# ---------------------------------------------------------------------------
# 子启动器（保持 create_app_components 函数短小）
# ---------------------------------------------------------------------------


async def _start_event_recorder(
    event_bus: EventBus, config: Dict[str, Any], *, diagnostics_writer: Optional[DiagnosticsWriter] = None
):
    """启动事件历史记录器（系统级，与 Dashboard 解耦）。"""
    events_config = config.get("events", {}) if isinstance(config, dict) else {}
    typed_events_config = EventHistoryConfig(**events_config)
    try:
        service = EventHistoryService(max_events=typed_events_config.history_size)
        recorder = EventHistoryRecorder(
            event_bus=event_bus, event_history=service, diagnostics_writer=diagnostics_writer
        )
        await recorder.start()
        logger.info(f"事件历史记录器已启动（size={typed_events_config.history_size}）")
        return recorder
    except Exception as e:
        logger.warning(f"事件历史记录器启动失败: {e}")
        return None


async def _start_storage_recorder(
    event_bus: EventBus,
    database: SQLiteDatabase,
    *,
    auto_start: bool = True,
    session_manager: Optional["LiveSessionManager"] = None,
    name_match_window_ms: Optional[int] = None,
    privacy: Optional[PrivacyService] = None,
    retention: Optional[RetentionService] = None,
) -> Optional[StorageRecorder]:
    """构造 StorageRecorder 并按 ``auto_start`` 决定是否订阅。

    ``--dry`` 模式传 ``auto_start=False`` 仅构造不订阅，避免组合根冒烟
    时落无关测试数据；``run_shutdown`` 仍然 stop 一次（leader 幂等）。

    ``session_manager`` 注入后，主播发言（``streamer.speech``）与观众明细
    按其解析的当前场次归属落 ``live_chat`` 等业务表；不注入则按无场次降级
    跳过（与既有降级风格一致）。``name_match_window_ms`` 是新出现的观众 ID
    按昵称自动关联老观众的时限，不传取默认值。
    """
    try:
        recorder = StorageRecorder(
            event_bus=event_bus,
            chat_repo=database.chat,
            viewer_repo=database.viewers,
            event_repo=database.events,
            session_manager=session_manager,
            name_match_window_ms=name_match_window_ms,
            privacy=privacy,
            retention=retention,
            # 游戏里的人：游戏公屏、她在游戏公屏说的话、玩家互动随本落库器一起落库
            game_player_repo=database.game_players,
        )
        if auto_start:
            await recorder.start()
        logger.info(
            f"StorageRecorder 已构造（auto_start={auto_start}；场次归属经 LiveSessionManager 解析；"
            "订阅 room.message.# → 业务表 + streamer.speech → live_chat.assistant）"
        )
        return recorder
    except Exception as exc:
        logger.warning(f"StorageRecorder 构造/启动失败: {exc}")
        return None


# 整场记录"已处理"标记文件名（放在库文件旁）
_MAIBOT_TRANSCRIPT_PUSH_LOG = "maibot_transcript_pushed.jsonl"


def _build_maibot_sync_reporter(
    event_bus: EventBus,
    config: Dict[str, Any],
    *,
    database: Optional[SQLiteDatabase] = None,
) -> Optional[LiveStatusReporter]:
    """按 ``[maibot_sync]`` 装配直播近况上报器；未启用或缺地址/令牌时不装配。

    收播近况照常推。``send_transcript`` 开启且有数据库时，收播近况送出后从库里读出整场记录一并推送，
    并在库文件旁记"已处理"标记：下播后很快关程序没推成的场次，下次启动补推。
    """
    raw = config.get("maibot_sync", {}) if isinstance(config, dict) else {}
    sync_config = MaiBotSyncConfigSchema(**raw) if isinstance(raw, dict) else MaiBotSyncConfigSchema()
    if not sync_config.enabled:
        logger.debug("[maibot_sync].enabled=false，不向 MaiBot 同步直播近况")
        return None
    if not sync_config.url or not sync_config.token:
        logger.warning("[maibot_sync] 已启用但 url 或 token 未设置，不向 MaiBot 同步直播近况")
        return None
    transcript_source: Optional[StorageTranscriptSource] = None
    push_log_path: Optional[Path] = None
    if sync_config.send_transcript and database is not None:
        transcript_source = StorageTranscriptSource(sessions=database.sessions, chat=database.chat)
        # 标记跟着库文件走：换库（含恢复备份）时标记与库放在同一处，便于一起处理
        push_log_path = Path(database.db_path).with_name(_MAIBOT_TRANSCRIPT_PUSH_LOG)
    reporter = LiveStatusReporter(
        event_bus=event_bus,
        sender=HttpStatusSender(
            url=sync_config.url,
            token=sync_config.token,
            timeout_ms=sync_config.request_timeout_ms,
        ),
        heartbeat_interval_ms=sync_config.heartbeat_interval_ms,
        transcript_source=transcript_source,
        push_log_path=push_log_path,
    )
    reporter.setup()
    # 日志里列出实际会推的内容：整场记录看是否有记录来源
    pushed = "开播 / 换环节 / 收播"
    if transcript_source is not None:
        pushed += " / 整场记录"
    logger.info(f"直播近况同步已接线：{pushed} → {sync_config.url}")
    return reporter


# 下播签入失败待补推队列、签入成功留档、接收内容留档与回填断点文件名（放在库文件旁）
_MAIGO_PENDING_CHECKIN_LOG = "maigo_checkin_pending.jsonl"
_MAIGO_CHECKIN_SENT_LOG = "maigo_checkin_sent.jsonl"
_MAIGO_RECEIVED_LOG = "maigo_received.jsonl"
_MAIGO_BACKFILL_STATE_FILE = "maigo_backfill_state.json"


def _build_maigo_sync_logs(
    *,
    database: Optional[SQLiteDatabase] = None,
) -> tuple[CheckinSentLog, ReceivedItemLog]:
    """创建签入留档与接收留档（与库文件同目录）；库缺席时给未启用实例（零 I/O）。"""
    db_file = Path(database.db_path) if database is not None else None
    checkin_sent_log = CheckinSentLog(db_file.with_name(_MAIGO_CHECKIN_SENT_LOG) if db_file is not None else None)
    received_log = ReceivedItemLog(db_file.with_name(_MAIGO_RECEIVED_LOG) if db_file is not None else None)
    return checkin_sent_log, received_log


def _build_maigo_bridge(
    event_bus: EventBus,
    config: Dict[str, Any],
    *,
    database: Optional[SQLiteDatabase] = None,
    checkin_sent_log: Optional[CheckinSentLog] = None,
    received_log: Optional[ReceivedItemLog] = None,
) -> Optional[MaiGOBridge]:
    """按 ``[maigo_sync]`` 装配跨端记忆同步桥；未启用或未配服务端地址时不装配。"""
    raw = config.get("maigo_sync", {}) if isinstance(config, dict) else {}
    sync_config = MaiGOSyncConfigSchema(**raw) if isinstance(raw, dict) else MaiGOSyncConfigSchema()
    if not sync_config.enabled:
        logger.debug("[maigo_sync].enabled=false，不连接 MaiGO 跨端记忆交换服务")
        return None
    if not sync_config.url:
        logger.warning("[maigo_sync] 已启用但 url 未设置，跳过装配 MaiGO 同步桥")
        return None
    db_file = Path(database.db_path) if database is not None else None
    pending_path = db_file.with_name(_MAIGO_PENDING_CHECKIN_LOG) if db_file is not None else None
    backfill_state_path = db_file.with_name(_MAIGO_BACKFILL_STATE_FILE) if db_file is not None else None
    bridge = MaiGOBridge(
        event_bus=event_bus,
        client=HttpMaiGOClient(
            base_url=sync_config.url,
            token=sync_config.token,
            timeout_ms=sync_config.request_timeout_ms,
        ),
        branch_id=sync_config.branch_id,
        heartbeat_interval_ms=sync_config.heartbeat_interval_ms,
        sse_enabled=sync_config.sse_enabled,
        expose_tools=sync_config.expose_tools,
        inject_topic_cards=sync_config.inject_topic_cards,
        inject_person_cues=sync_config.inject_person_cues,
        pending_log_path=pending_path,
        checkin_sent_log=checkin_sent_log,
        received_log=received_log,
        backfill_db_path=db_file,
        backfill_state_path=backfill_state_path,
        backfill_on_startup=sync_config.backfill_on_startup,
        backfill_days=sync_config.backfill_days,
        group_channels=sync_config.channels,
    )
    bridge.setup()
    logger.info(f"MaiGO 跨端记忆同步桥已接线: branch={sync_config.branch_id} -> {sync_config.url}")
    return bridge


def _build_maigo_content(
    *,
    database: Optional[SQLiteDatabase] = None,
    checkin_sent_log: Optional[CheckinSentLog] = None,
    received_log: Optional[ReceivedItemLog] = None,
) -> Optional[MaigoSyncContentService]:
    """装配同步内容读取服务；缺库时 None（端点按 available=false 降级）。"""
    if database is None:
        return None
    db_file = Path(database.db_path)
    return MaigoSyncContentService(
        reader=SyncedContentReader(
            db_path=db_file,
            state_path=db_file.with_name(_MAIGO_BACKFILL_STATE_FILE),
        ),
        checkin_sent_log=checkin_sent_log or CheckinSentLog(None),
        received_log=received_log or ReceivedItemLog(None),
    )


def _build_clipping_service(
    *,
    event_bus: EventBus,
    config: Dict[str, Any],
    database: SQLiteDatabase,
    llm_service: Optional[LLMManager],
    diagnostics_writer: Optional[DiagnosticsWriter] = None,
) -> Optional["ClippingService"]:
    """按 ``[clipping]`` 装配直播切片编排；未启用时不装配，启用但缺录播目录时装配降级（只在日志说明）。

    ``diagnostics_writer`` 只用来定位 TTS 诊断记录：选段定起止时读每句台词的真实播放时段。
    """
    raw = config.get("clipping", {}) if isinstance(config, dict) else {}
    clipping_config = ClippingConfigSchema(**raw) if isinstance(raw, dict) else ClippingConfigSchema()
    if not clipping_config.enabled:
        logger.debug("[clipping].enabled=false，零装配切片功能")
        return None
    service = ClippingService(
        event_bus=event_bus,
        database=database,
        llm_manager=llm_service,
        config=clipping_config,
        voice_log=_voice_log_of(diagnostics_writer),
    )
    service.start()  # 未配置录播目录时只在日志说明，不订阅
    return service


def _voice_log_of(diagnostics_writer: Optional[DiagnosticsWriter]) -> Optional[TtsDiagnosticsReader]:
    """TTS 诊断记录读取口；诊断落盘没启用时为空（选段退回按估算定起止）。"""
    return TtsDiagnosticsReader(diagnostics_writer) if diagnostics_writer is not None else None


def _streamer_name(config: Dict[str, Any]) -> str:
    """主播人设里的名字（共享笔记连上时与 MaiBot 的昵称核对）；没配时为空串。"""
    agents = config.get("agents", {}) if isinstance(config, dict) else {}
    streamer = agents.get("streamer", {}) if isinstance(agents, dict) else {}
    persona = streamer.get("persona", {}) if isinstance(streamer, dict) else {}
    return str(persona.get("bot_name", "") or "") if isinstance(persona, dict) else ""


async def _start_log_streamer(
    persist: bool = True,
    persist_dir: Optional[str] = None,
) -> LogStreamer:
    """启动 LogStreamer（用于 Dashboard 抓取实时日志）。

    persist=False 不落盘（``--dry``/测试装配传 False，避免向真实 logs/webui/
    写入运行数据）；persist_dir 透传落盘目录（None 用默认 logs/webui），
    测试可指向临时目录实现隔离。
    """
    streamer = LogStreamer(
        min_level="DEBUG",
        persist=persist,
        persist_dir=persist_dir or LogStreamer.DEFAULT_PERSIST_DIR,
    )
    await streamer.start()
    return streamer


async def _register_collectors_from_config(
    manager,
    config_section,
    config_service,
    event_bus=None,
    llm_service=None,
):
    """根据 [collectors] 段注册 Collector 实例到 CollectorManager。

    段结构（collectors.toml）：
        enabled = ["bili_danmaku", "console_input", ...]
        bili_danmaku = { ... }
        console_input = { ... }

    未在 SUPPORTED_COLLECTORS 中的名称：跳过注册并输出 warning，不抛异常
    —— 用于支持配置残留段平滑过渡（例如已退役的采集器名留 enabled）。
    """
    enabled_list = config_section.get("enabled", []) or []
    for collector_name in enabled_list:
        sub_cfg = config_section.get(collector_name, {})
        if not isinstance(sub_cfg, dict):
            sub_cfg = {}
        instance = instantiate_collector(
            collector_name,
            sub_cfg,
            event_bus=event_bus,
            llm_manager=llm_service,
        )
        if instance is None:
            logger.warning(
                f"Collector '{collector_name}' 未在 SUPPORTED_COLLECTORS 中注册，已从 enabled 列表跳过。"
                f"如该采集器已退役，可从 config/collectors.toml 的 enabled 列表移除该名称。"
            )
            continue
        manager.register(instance, description=sub_cfg.get("description", ""))


def _enabled_agents_with_companions(agents_config: Dict[str, Any]) -> List[str]:
    """启用的 Agent 里带附属采集器的那些（按启用名单顺序）。"""
    enabled = agents_config.get("enabled") if isinstance(agents_config, dict) else None
    return [name for name in (enabled or []) if isinstance(name, str) and companion_names(name)]


def _streamer_bot_name(agents_config: Dict[str, Any]) -> str:
    """主播的人设名（config/agents.toml [agents.streamer.persona].bot_name；缺段或没配为空串）。

    附属采集器透传用：游戏聊天采集器判"玩家聊天提到她"需要这个名字。
    """
    streamer = agents_config.get("streamer")
    persona = streamer.get("persona") if isinstance(streamer, dict) else None
    bot_name = persona.get("bot_name") if isinstance(persona, dict) else None
    return bot_name if isinstance(bot_name, str) else ""


def _register_companion_collectors(manager, agents_config: Dict[str, Any], event_bus=None) -> None:
    """把每个启用的 Agent 的附属采集器登记进 CollectorManager（启动由调用方的 start_all 统一做）。

    附属采集器只对所属 Agent 有意义：Agent 没启用就不装，免得对着连不上的游戏空转重试；
    配置由 Agent 自己的配置段换算（见 ``src.modules.agents.companions``）。跨 Agent 的参考事实
    （主播人设名）由组合根在这里取好透传。
    """
    context = {"streamer_bot_name": _streamer_bot_name(agents_config)}
    for agent_name in _enabled_agents_with_companions(agents_config):
        agent_section = agents_config.get(agent_name)
        register_companions(
            manager,
            agent_name,
            agent_section if isinstance(agent_section, dict) else {},
            event_bus=event_bus,
            context=context,
        )


async def _register_agents_from_config(
    manager,
    config_section,
    config_service,
    deps: "AgentDeps",
):
    """根据 [agents] 段注册 Agent 实例到 AgentManager。

    构造本身委托 ``factory.instantiate_agent``（与 Dashboard 动态启用
    enable_agent 同一构造路径），本函数只负责遍历 enabled 列表并落注册
    元数据；基础设施依赖经 ``deps``（``AgentDeps`` 值对象）整体透传给
    工厂——调用方（组合根）负责按启动语义填齐，本函数不改写、不回退。

    [agents] 段结构（扁平：每个 Agent 一份顶级子配置）：
        enabled = ["streamer", "minecraft", "text_adv"]
        [agents.streamer]  = { 完整子树（persona / context / background / ...） }
        [agents.minecraft] = { max_steps = 50, mcp = {...} }
        [agents.text_adv]  = { monitor_index, region, keys, stability_*, no_change_limit, auto_button_xy, game_window_title_keyword }
    """
    enabled_list = config_section.get("enabled", []) or []
    for agent_name in enabled_list:
        sub_cfg = config_section.get(agent_name, {})
        if not isinstance(sub_cfg, dict):
            sub_cfg = {}
        if agent_name not in AGENT_BINDINGS:
            logger.warning(f"未知的 Agent 类型: {agent_name}（升级 hook 应已过滤 maibot 等）")
            continue
        agent = instantiate_agent(agent_name, sub_cfg, deps=deps)
        if agent is None:
            logger.warning(f"Agent '{agent_name}' 实例化失败（工厂未返回实例）")
            continue
        # spec_provider 取值域是封闭枚举："framework" / Agent 名 / "mcp" 预留；
        # Agent 注册场景恒等于注册名
        manager.register(
            agent,
            spec_provider=agent_name,
            description=AGENT_BINDINGS[agent_name],
        )


async def _start_dashboard(
    dashboard_config: Dict[str, Any],
    dev_webui: bool,
    event_bus: EventBus,
    config_service: ConfigService,
    collector_manager: Optional["CollectorManager"] = None,
    agent_manager: Optional["AgentManager"] = None,
    tool_operations: Optional["ToolOperations"] = None,
    llm_service=None,
    log_streamer=None,
    simulator_service: Optional["SimulatorService"] = None,
    event_recorder: Optional["EventHistoryRecorder"] = None,
    session_manager: Optional["LiveSessionManager"] = None,
    prelive_manager: Optional["PreliveCoordinator"] = None,
    session_repo=None,
    llm_repo=None,
    rundown_repo=None,
    viewer_repo=None,
    chat_repo=None,
    topic_repo=None,
    viewer_identity_repo=None,
    privacy_service=None,
    event_repo=None,
    commitments_repo=None,
    archive_repo=None,
    memory_cue_log_repo=None,
    memory_review_repo=None,
    viewer_candidate_repo=None,
    game_player_repo=None,
    embedding_setup=None,
    rundown_transition_repo=None,
    rundown_instance_repo=None,
    talk_card_repo=None,
    problem_feedback_repo=None,
    problem_feedback_delivery_repo=None,
    problem_feedback_push_service: Optional[ProblemFeedbackPushService] = None,
    storage_db_path=None,
    task_tracker=None,
    delegation_core=None,
    lead_coordinator=None,
    subtitle_service=None,
    tts_engine=None,
    request_history_manager=None,
    avatar_tracking: Optional[TrackingRuntime] = None,
    sim_repo=None,
    clipping_service=None,
    maigo_bridge: Optional[MaiGOBridge] = None,
    maigo_content: Optional[MaigoSyncContentService] = None,
    database=None,
    instance_lock: Optional[SingleInstanceLock] = None,
):
    """启动 DashboardServer（仅作为 WebUI observer，不参与决策数据流）。"""
    try:
        dashboard_config = dict(dashboard_config)
        dashboard_config["dev_mode"] = dev_webui
        typed_dashboard_config = DashboardConfig(**dashboard_config)

        # 运行期装配工厂：模拟器页"启用"按钮在 enabled=false 零装配时经此
        # 免重启构造 + setup SimulatorService（依赖与启动期装配同源，见第①段）；
        # 只装配不启动——启动由 /simulator/enable 按配置 mode 显式发起并
        # 上报拒绝原因。
        async def _assemble_simulator() -> "SimulatorService":
            service = SimulatorService(
                event_bus=event_bus,
                sim_repo=sim_repo,
                chat_repo=chat_repo,
                services_by_type={type(llm_service): llm_service} if llm_service is not None else {},
                session_manager=session_manager,
            )
            await service.setup(config_service, auto_start=False)
            return service

        # 运行期装配工厂：切片页保存配置后免重启重建 ClippingService（依赖与
        # 启动期装配同源；按 config_service 里的最新 [clipping] 构造并启动订阅）
        async def _assemble_clipping() -> "ClippingService":
            raw = config_service.get_section("clipping", {}) or {}
            fresh_config = ClippingConfigSchema(**raw) if isinstance(raw, dict) else ClippingConfigSchema()
            if database is None:
                raise RuntimeError("切片运行期装配缺数据库门面（_start_dashboard 未注入 database）")
            rebuilt = ClippingService(
                event_bus=event_bus,
                database=database,
                llm_manager=llm_service,
                config=fresh_config,
                voice_log=_voice_log_of(event_recorder.diagnostics_writer if event_recorder else None),
            )
            rebuilt.start()
            return rebuilt

        dashboard_server = DashboardServer(
            event_bus=event_bus,
            config_service=config_service,
            dashboard_config=typed_dashboard_config,
            collector_manager=collector_manager,
            agent_manager=agent_manager,
            tool_registry=(agent_manager.tool_registry if agent_manager else None),
            tool_operations=tool_operations,
            llm_manager=llm_service,
            request_history_manager=request_history_manager,
            # 直播切片编排（WebUI 切片页的业务面；未启用为 None，端点 503）
            clipping_service=clipping_service,
            clipping_factory=_assemble_clipping,
            # MaiGO 跨端记忆同步桥（「Maigo 同步」页与健康墙 maigo 域的数据源；未启用为 None）
            maigo_bridge=maigo_bridge,
            # 同步内容读取服务（「Maigo 同步」页内容页签的数据源；未装配为 None）
            maigo_content=maigo_content,
            prompt_manager=get_prompt_manager(),
            log_streamer=log_streamer,
            simulator_service=simulator_service,
            simulator_factory=_assemble_simulator,
            session_manager=session_manager,
            # 候场倒计时与临时维护协调器（未装配为 None，相关端点 503）
            prelive_manager=prelive_manager,
            # 场次行读面：回看端点直查 live_sessions（与场次管理器写面分离）
            session_repo=session_repo,
            llm_repo=llm_repo,
            # 流程单库仓库：Dashboard 编排页 CRUD 与主播 Agent 共用同一 SQLite 表
            rundown_repo=rundown_repo,
            # 观众域仓储：统计表（viewers）与明细三表（live_chat 族）
            viewer_repo=viewer_repo,
            chat_repo=chat_repo,
            # 话题快照仓储：控制台话题行首屏回填端点直查 timeline_summary
            topic_repo=topic_repo,
            # 观众身份人工处理：待确认页、合并与取消关联（/api/v1/viewers/pending|merge|keep|unlink）
            viewer_identity_repo=viewer_identity_repo,
            privacy_service=privacy_service,
            # 场次复盘面：game_events 计数仓储与 db 快照路径（/api/v1/review*）
            event_repo=event_repo,
            # 承诺表：承诺与场次档案的查看、纠错与整理状态
            commitments_repo=commitments_repo,
            archive_repo=archive_repo,
            memory_cue_log_repo=memory_cue_log_repo,
            memory_review_repo=memory_review_repo,
            viewer_candidate_repo=viewer_candidate_repo,
            game_player_repo=game_player_repo,
            embedding_setup=embedding_setup,
            # 流程单执行面板读变更事实行
            rundown_transition_repo=rundown_transition_repo,
            rundown_instance_repo=rundown_instance_repo,
            talk_card_repo=talk_card_repo,
            problem_feedback_repo=problem_feedback_repo,
            problem_feedback_delivery_repo=problem_feedback_delivery_repo,
            problem_feedback_push_service=problem_feedback_push_service,
            storage_db_path=storage_db_path,
            # 任务跟踪器：任务卡快照（GET /api/v1/tasks）与运营委派的数据源（共享同一个 DelegationCore 与 LeadCoordinator）
            task_tracker=task_tracker,
            delegation_core=delegation_core,
            lead_coordinator=lead_coordinator,
            # 字幕服务与 TTS 引擎：/api/v1/debug 直测端点经此驱动真实基础设施
            subtitle_service=subtitle_service,
            tts_engine=tts_engine,
            # 形象调校页的数据源：实时调面捕合成器并写回 avatar.toml
            avatar_tracking=avatar_tracking,
            # 诊断落盘器：场次回看事件侧读 logs/events 诊断流的目录来源
            # （所有权在 EventHistoryRecorder，这里共享引用）
            diagnostics_writer=(event_recorder.diagnostics_writer if event_recorder else None),
            # 事件历史服务所有权在 EventHistoryRecorder，这里共享引用供
            # REST（/events、/traces）与 WS（events.history 推送）读取
            event_history=(event_recorder.event_history if event_recorder else None),
            instance_lock=instance_lock,
        )
        await dashboard_server.start()
        # 端口回退后配置值会偏离实际绑定端口，地址一律取服务器实况
        logger.info(f"Dashboard 已启动: {dashboard_server.get_url()}")
        if typed_dashboard_config.auto_open_browser:
            if typed_dashboard_config.dev_mode:
                dashboard_url = f"http://localhost:{typed_dashboard_config.vite_dev_port}"
            else:
                dashboard_url = dashboard_server.get_url()
            webbrowser.open(dashboard_url)
            logger.info(f"已自动打开浏览器: {dashboard_url}")
        return dashboard_server
    except ImportError as e:
        logger.warning(f"Dashboard 模块导入失败（可能缺少依赖）: {e}")
        logger.warning("Dashboard 功能将被禁用。请运行: uv add fastapi 'uvicorn[standard]'")
        return None
    except Exception as e:
        if isinstance(e, DashboardPortInUseError) or is_port_in_use_error(e):
            # 端口占用通常意味着同机已有另一 Amaidesu 实例正在运行：
            # 绝不吞异常降级带病启动，否则孤儿进程会滞留后台继续抢占弹幕与直播间连接
            if log_streamer is not None:
                with contextlib.suppress(Exception):
                    await log_streamer.stop()
            logger.error(f"Dashboard 端口冲突（疑似同机已有实例正在运行），为避免双开抢占直播间连接已中止启动: {e}")
            raise
        logger.error(f"Dashboard 启动失败: {e}")
        logger.warning("Dashboard 功能将被禁用")
        return None


# ---------------------------------------------------------------------------
# 信号与关闭
# ---------------------------------------------------------------------------


def setup_signal_handlers(stop_event: asyncio.Event) -> Tuple[Optional[Any], Optional[Any]]:
    """注册退出信号处理，返回原始处理器以便恢复。"""
    shutdown_initiated = False

    def handler(signum=None, frame=None):
        nonlocal shutdown_initiated
        if shutdown_initiated:
            logger.warning("已经在关闭中，忽略重复信号")
            return
        shutdown_initiated = True
        logger.info("收到退出信号，开始关闭...")
        stop_event.set()

    original_sigint = signal.signal(signal.SIGINT, handler)
    try:
        original_sigterm = signal.signal(signal.SIGTERM, handler)
    except (ValueError, OSError):
        original_sigterm = None
    # Windows 任务管理器/taskkill 与新进程组投递的是 CTRL_BREAK（SIGBREAK），
    # 与 SIGINT 同样走优雅关闭，避免外部终止绕过收尾链（不参与恢复——恢复仅测试用）
    if hasattr(signal, "SIGBREAK"):
        with contextlib.suppress(ValueError, OSError):
            signal.signal(signal.SIGBREAK, handler)

    with contextlib.suppress(Exception):
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, ValueError):
                loop.add_signal_handler(sig, handler)
    return original_sigint, original_sigterm


def restore_signal_handlers(original_sigint: Optional[Any], original_sigterm: Optional[Any]) -> None:
    """恢复原始信号处理器。"""
    try:
        signal.signal(signal.SIGINT, original_sigint)
        if original_sigterm is not None:
            signal.signal(signal.SIGTERM, original_sigterm)
        logger.debug("信号处理器已恢复")
    except Exception as e:
        logger.debug(f"恢复信号处理器时出错: {e}")


async def fallback_close_active_session(session_manager: Optional["LiveSessionManager"]) -> None:
    """进程退出兜底收工：有进行中场次则复用正常收尾路径补账，无则静默通过。

    ``run_shutdown`` 内的常规结账位于关闭链中段，二次 Ctrl+C 或某个关闭
    步骤抛异常会把链路打断在结账之前——本兜底挂在 main() 的 finally 位，
    对同一幂等入口 ``close_session`` 再调一次：正常退出时场次已结账，
    返回 False 静默通过；异常中断时在此补写 ended_at_ms 并广播 live.ended。
    自身任何异常只记日志，不得阻断退出。
    """
    if session_manager is None:
        return
    try:
        closed = await session_manager.close_session(reason="进程退出兜底收工")
    except Exception:
        logger.exception("进程退出兜底收工失败，场次账目待下次启动收口")
        return
    if closed:
        logger.warning("进程退出兜底收工：已补写进行中场次结束时刻并广播 live.ended")


async def run_shutdown(
    components: AppComponents,
    *,
    diagnostics_writer: Optional[DiagnosticsWriter] = None,
    settle_active_session: bool = True,
    reraise_cancelled: bool = True,
) -> None:
    """按依赖关系反向关闭：先停数据生产者 CollectorManager，再停 SimulatorService 与 AgentManager，然后 Dashboard；场次结账（热重启时跳过以保留续播场次）在事件历史/总线拆除之前（live.ended 要被记录）；随后事件历史/StorageRecorder（先等在途写入落库再解绑），再依次停 ToolHealthMonitor、关闭 MCP stdio 子进程、清理 EventBus，等待在途 LLM 调用与出账落库收敛后清理 LLMManager、冲刷诊断落盘线程，最后关闭 SQLiteDatabase 并释放单实例锁。"""
    event_bus = components.event_bus
    llm_service = components.llm_service
    dashboard_server = components.dashboard_server
    event_recorder = components.event_recorder
    collector_manager = components.collector_manager
    agent_manager = components.agent_manager
    simulator_service = components.simulator_service
    database: Optional["SQLiteDatabase"] = components.database
    storage_recorder: Optional["StorageRecorder"] = components.storage_recorder
    session_manager: Optional["LiveSessionManager"] = components.session_manager
    tool_registry: Optional[ToolRegistry] = components.tool_registry
    health_monitor: Optional[ToolHealthMonitor] = components.health_monitor
    task_tracker: Optional[TaskTracker] = components.task_tracker
    tts_diagnostics_recorder: Optional[TtsDiagnosticsRecorder] = components.tts_diagnostics_recorder
    maibot_sync_reporter: Optional[LiveStatusReporter] = components.maibot_sync_reporter
    maigo_bridge: Optional[MaiGOBridge] = components.maigo_bridge
    prelive_manager: Optional["PreliveCoordinator"] = components.prelive_manager
    clipping_service: Optional["ClippingService"] = components.clipping_service

    _saw_cancelled = False

    def _is_external_cancel() -> bool:
        """判断当前停机任务是否正被外部取消（如 ShutdownGuard 超时强退），外部取消不得被内部吞掉拖延收敛。"""
        task = asyncio.current_task()
        return task is not None and task.cancelling() > 0

    async def safe_log(coro, name: str):
        nonlocal _saw_cancelled
        try:
            return await coro
        except asyncio.CancelledError as e:
            if _is_external_cancel():
                # 外部超时或强制取消：立刻向外传播，不继续跑后续带超时的清理步骤
                logger.warning(f"{name} 收到外部取消信号，中止剩余停机步骤")
                raise
            _saw_cancelled = True
            logger.error(f"{name} 失败: {type(e).__name__}: {e}", exc=True)
        except Exception as e:
            # 异常消息可能为空，带上类型名与堆栈才有排查上下文
            logger.error(f"{name} 失败: {type(e).__name__}: {e}", exc=True)

    # 关闭起点广播：趁 EventHistoryRecorder 还在订阅，先落 core.shutdown；
    # 发出失败只记日志，不得阻断关闭链
    if event_bus is not None:
        try:
            await event_bus.emit(
                CoreEvents.CORE_SHUTDOWN,
                CoreShutdownPayload(event=CoreEvents.CORE_SHUTDOWN, message="Amaidesu 正在关闭"),
                source="Main",
            )
        except Exception:
            logger.warning("core.shutdown 事件发出失败（关闭流程继续）", exc=True)

    if collector_manager is not None:
        logger.info("正在停止 CollectorManager...")
        await safe_log(collector_manager.stop_all(), "CollectorManager.stop_all")
        await safe_log(collector_manager.cleanup_all(), "CollectorManager.cleanup_all")
        logger.info("CollectorManager 已停止")

    if simulator_service is not None:
        logger.info("正在停止 SimulatorService...")
        await safe_log(simulator_service.stop(), "SimulatorService.stop")
        await safe_log(simulator_service.cleanup(), "SimulatorService.cleanup")
        logger.info("SimulatorService 已停止")

    if agent_manager is not None:
        logger.info("正在停止 AgentManager...")
        await safe_log(agent_manager.stop_supervisor(), "AgentManager.stop_supervisor")
        await safe_log(agent_manager.stop_all(), "AgentManager.stop_all")
        await safe_log(agent_manager.cleanup_all(), "AgentManager.cleanup_all")
        logger.info("AgentManager 已停止")

    if dashboard_server is not None:
        logger.info("正在停止 Dashboard...")
        try:
            await dashboard_server.stop()
            await dashboard_server.cleanup()
        except asyncio.CancelledError as e:
            if _is_external_cancel():
                logger.warning("Dashboard 停机收到外部取消信号，中止剩余停机步骤")
                raise
            _saw_cancelled = True
            logger.error(f"Dashboard 停止失败: {type(e).__name__}: {e}", exc=True)
        except Exception as e:
            # 异常消息可能为空，带上类型名与堆栈才有排查上下文
            logger.error(f"Dashboard 停止失败: {type(e).__name__}: {e}", exc=True)
        logger.info("Dashboard 已停止")

    # 场次结账先于事件历史/总线拆除：close_session 发出的 live.ended 必须
    # 在事件历史记录器与 EventBus 还活着时广播，否则回看时间线缺下播标记；
    # 热重启路径传 settle_active_session=False，保留进行中场次行供新进程无缝续播。
    # 候场/维护协调器先于场次结账停止：候场未收口时作废预签出并解除归属阻断
    if prelive_manager is not None:
        await safe_log(prelive_manager.stop(), "PreliveCoordinator.stop")

    if session_manager is not None:
        if settle_active_session:
            await safe_log(
                session_manager.close_session(reason="进程退出"),
                "live_sessions 场次结账",
            )
        await safe_log(session_manager.stop(), "LiveSessionManager.stop")

    if event_recorder is not None:
        logger.info("正在停止事件历史记录器...")
        await safe_log(event_recorder.stop(), "EventHistoryRecorder")
        if event_recorder.event_history is not None:
            try:
                event_recorder.event_history.cleanup()
            except Exception as e:
                logger.debug(f"event_history cleanup: {e}")
        logger.info("事件历史记录器已停止")

    # TTS 合成诊断记录摘除订阅；诊断落盘线程留待在途 LLM 调用出账完成后再统一冲刷收尾
    if tts_diagnostics_recorder is not None:
        await safe_log(tts_diagnostics_recorder.stop(), "TtsDiagnosticsRecorder")
    if diagnostics_writer is None and event_recorder is not None:
        diagnostics_writer = event_recorder.diagnostics_writer

    if storage_recorder is not None:
        logger.info("正在停止 StorageRecorder...")
        wait_writes_fn = getattr(storage_recorder, "wait_writes_idle", None)
        if callable(wait_writes_fn):
            await safe_log(wait_writes_fn(timeout_ms=5_000), "StorageRecorder.wait_writes_idle")
        await safe_log(storage_recorder.stop(), "StorageRecorder")
        logger.info("StorageRecorder 已停止")

    # 工具熔断器探活：先停 monitor 循环（不再触发新的 recover_tool），
    # 再关闭 MCP stdio 子进程（停机收尾：``close_mcp_providers`` 负责关闭
    # MCP server 子进程，跳过它会随 Python 进程一起被强杀）。
    if task_tracker is not None:
        await safe_log(task_tracker.stop(), "TaskTracker.stop")

    if health_monitor is not None:
        logger.info("正在停止 ToolHealthMonitor...")
        await safe_log(health_monitor.stop(), "ToolHealthMonitor.stop")
        logger.info("ToolHealthMonitor 已停止")

    if tool_registry is not None:
        # 先收尾连接型 Provider 生命周期（VTS 等断开外部连接、停后台循环），
        # 再关闭 MCP stdio 子进程（MCP 自管理生命周期，由下方专责关闭）。
        logger.info("正在停止工具 Provider 生命周期...")
        await safe_log(tool_registry.stop_providers(), "ToolRegistry.stop_providers")
        logger.info("正在关闭 MCP Provider（修停机泄漏）...")
        # 函数体内 import：fastmcp 为可选重型依赖（避免停机路径强制加载）
        from src.modules.mcp import close_mcp_providers

        await safe_log(close_mcp_providers(tool_registry), "close_mcp_providers")

    # 面捕合成器放在工具 Provider 收尾之后停：平台驱动已在各自 cleanup 里发过静止
    # 姿态并摘下；这里退订发言与播放事件（必须早于 EventBus.cleanup）
    if components.avatar_tracking is not None:
        await safe_log(components.avatar_tracking.stop(), "TrackingRuntime.stop")

    logger.info("等待待处理事件完成并清理 EventBus...")
    if event_bus is not None:
        await safe_log(event_bus.cleanup(), "EventBus.cleanup")
        logger.info("EventBus 已清理")

    # 直播近况上报器与跨端交换桥放在总线清理之后收尾：进程退出结账发出的
    # live.ended 由总线等到处理完，再退订、停心跳、关连接
    if maibot_sync_reporter is not None:
        await safe_log(maibot_sync_reporter.stop(), "LiveStatusReporter.stop")
    if maigo_bridge is not None:
        await safe_log(maigo_bridge.stop(), "MaiGOBridge.stop")
    # 切片编排：摘除下播事件订阅（EventBus.off 幂等；在途切割任务随进程收口终止）
    if clipping_service is not None:
        await safe_log(clipping_service.stop_async(), "ClippingService.stop")
    logger.info("等待在途 LLM 调用出账收敛并清理 LLMManager...")
    if llm_service is not None:
        wait_settled_fn = getattr(llm_service, "wait_in_flight_settled", None)
        if callable(wait_settled_fn):
            await safe_log(wait_settled_fn(timeout_s=5.0), "LLMManager.wait_in_flight_settled")
        await safe_log(llm_service.cleanup(), "LLMManager.cleanup")
    logger.info("核心服务已关闭")

    # 在途 LLM 调用与事件历史全部收敛后，冲刷诊断落盘线程确保最后几条请求正文落盘
    if diagnostics_writer is not None:
        diagnostics_writer.stop()
        logger.info("诊断记录落盘线程已收工")

    if components.privacy_service is not None:
        await safe_log(components.privacy_service.close(), "PrivacyService.close")

    # 最后才关闭 SQLite 连接管理器，确保全部 Agent、事件、StorageRecorder 与在途 LLM 出账均已落库
    if database is not None:
        logger.info("正在关闭 SQLiteDatabase...")
        await safe_log(database.close(), "SQLiteDatabase.close")

    if components.instance_lock is not None:
        components.instance_lock.release()
        logger.info("单实例进程锁已释放")

    logger.info("Amaidesu 应用程序已关闭。")

    if _saw_cancelled and reraise_cancelled:
        raise asyncio.CancelledError()


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------


async def main() -> None:
    """应用程序主入口。"""
    args = parse_args()
    setup_logging_early(args)
    # 须在任何窗口创建前声明 DPI 感知：Tk 只在第一个窗口创建时设置一次，
    # 之前若已被别的组件定成别的口径，多显示器坐标就会与系统枚举分叉
    setup_process_dpi_awareness()

    config_service, config, was_created = load_config()
    logging_config = config_service.get_section("logging", default={})
    setup_logging(args, logging_config)
    validate_config(config)
    exit_if_config_created(was_created)

    # 注册所有 @register_event 装饰器触发的 Payload 模块（必须在 EventBus 构造前）
    register_core_events()
    # 启动硬检查：注册集合必须与 CoreEvents 定义一致，契约漂移直接拒启
    ensure_registry_consistency()
    logger.info(f"核心事件注册完成，共 {len(list_registered_events())} 个事件")

    try:
        components = await create_app_components(
            config,
            config_service,
            dev_webui=args.dev_webui,
            storage_recorder_auto_start=not args.dry,
            session_manager_auto_start=not args.dry,
            providers_auto_start=not args.dry,
            log_streamer_persist=not args.dry,
            startup_effects=not args.dry,
            acquire_instance_lock=not args.dry,
        )
    except (InstanceAlreadyRunningError, DashboardPortInUseError) as exc:
        logger.error(f"启动中止（防双开/端口冲突）: {exc}")
        sys.exit(1)
    event_bus = components.event_bus
    session_manager = components.session_manager

    # 兜底位：以下任一路径异常退出（含关闭链中途被 KeyboardInterrupt 打断）
    # 都要在 finally 里补一次场次结账；正常退出时 run_shutdown 已结账，兜底幂等静默通过
    try:
        # 启动完成广播：此时 EventHistoryRecorder 已就绪，core.startup 会进事件历史
        await event_bus.emit(
            CoreEvents.CORE_STARTUP,
            CoreStartupPayload(event=CoreEvents.CORE_STARTUP, message="Amaidesu 组件装配完成"),
            source="Main",
        )

        if args.dry:
            logger.info("--dry 模式：仅验证组合根构造，组件已构造但不进入主循环")
            logger.info("（此模式用于快速检查 wiring 是否完整，关闭后退出）")
            await run_shutdown(components)
            return

        stop_event = asyncio.Event()
        orig_sigint, orig_sigterm = setup_signal_handlers(stop_event)

        # 事件循环心跳探测：sleep(1) 的唤醒间隔异常拉长，说明循环被同步
        # 调用冻结（如阻塞式 HTTP/控制台写入），输入丢行类问题由此定位
        async def event_loop_heartbeat() -> None:
            last = time.perf_counter()
            while True:
                await asyncio.sleep(1)
                now = time.perf_counter()
                gap = now - last
                last = now
                if gap > 2.5:
                    logger.warning(f"事件循环心跳间隔 {gap:.1f}s（存在同步阻塞调用冻结循环）")

        heartbeat_task = asyncio.create_task(event_loop_heartbeat(), name="event-loop-heartbeat")

        logger.info("应用程序正在运行。按 Ctrl+C 退出。")

        try:
            await stop_event.wait()
            logger.info("收到关闭信号，开始执行清理...")
        except KeyboardInterrupt:
            logger.info("检测到 KeyboardInterrupt，开始清理...")
        finally:
            heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat_task

        restore_signal_handlers(orig_sigint, orig_sigterm)
        await run_shutdown(components)
    finally:
        await fallback_close_active_session(session_manager)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("检测到 KeyboardInterrupt，强制退出。")
