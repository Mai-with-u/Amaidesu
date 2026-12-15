"""
Dashboard 服务器主类

负责启动 FastAPI 服务器，协调各子模块。
"""

import asyncio
import errno
import mimetypes
import os
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional, TYPE_CHECKING

from fastapi import WebSocket
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from src.modules.agents.control import AgentControl
from src.modules.dashboard.api.router import create_app, setup_cors
from src.modules.dashboard.dependencies import set_dashboard_server
from src.modules.dashboard.instance_lock import RESTART_HANDOFF_ENV
from src.modules.dashboard.shutdown import ShutdownGuard, ShutdownJournal
from src.modules.config.core_schemas import DEFAULT_VITE_DEV_PORT, DashboardConfig
from src.modules.dashboard.vite_dev import ViteDevServer
from src.modules.dashboard.widget import CountdownWidgetService, DanmakuWidgetService, Game2048WidgetService
from src.modules.dashboard.widget.models import DanmakuWidgetConfig, SubtitleWidgetConfig
from src.modules.dashboard.widget.routes import WidgetGateway, create_widget_router
from src.modules.llm.quota import ProviderQuotaService
from src.modules.llm.request_history_manager import RequestHistoryManager
from src.modules.logging import get_logger
from src.modules.logging.log_streamer import LogStreamer

try:
    import uvicorn

    # 显式指定 sansio 实现避免触发 websockets.legacy 弃用警告。
    # 当前 uvicorn 尚未将 websockets-sansio 暴露为字符串选项，
    # 且 uvicorn 依赖的 websockets 版本引入了 sansio 实现，因此在此处直接导入类传入 ws=。
    # 后续若 uvicorn 支持字符串选项，可改为 ws="websockets-sansio" 并删除此处导入。
    from uvicorn.protocols.websockets.websockets_sansio_impl import WebSocketsSansIOProtocol

    UVICORN_AVAILABLE = True
except ImportError:
    UVICORN_AVAILABLE = False

if TYPE_CHECKING:
    from fastapi import FastAPI

    from src.modules.config.service import ConfigService
    from src.modules.diagnostics.writer import DiagnosticsWriter
    from src.modules.events.event_bus import EventBus
    from src.modules.events.event_history import EventHistoryService
    from src.modules.simulator.service import SimulatorService

    # 运行期装配模拟器的异步工厂：组合根提供的闭包，调用一次返回装配
    # （构造 + setup）完成的 SimulatorService
    SimulatorFactory = Callable[[], Awaitable["SimulatorService"]]

from src.modules.dashboard.websocket.broadcaster import EventBroadcaster
from src.modules.dashboard.websocket.handler import WebSocketHandler

#: 拉起新进程前给旧进程留的收尾时间（秒）：新进程冷启动要十几秒，
#: 这一点只是让"新进程已创建"与旧进程开始清理之间有个交接间隔
RESTART_SPAWN_DELAY_S = 0.5

#: 收到关闭请求后开始停机清理前的等待（秒）：让出事件循环把 HTTP 响应送达前端
SHUTDOWN_RESPONSE_DELAY_S = 0.5

#: 热重启交接时向新进程透传当前进行中场次主键的环境变量名，
#: 让新进程在流程单加载与采集器启动之前完成场次续播挂接
RESTART_RESUME_SESSION_ENV = "AMAIDESU_RESTART_RESUME_SESSION_ID"

#: uvicorn 优雅停机等待活跃连接关闭的上限（秒）：避免残留 keep-alive/WS 连接把停机拖满 5s 强取消
_UVICORN_GRACEFUL_SHUTDOWN_TIMEOUT_S = 2

#: 停机时主动关闭单个 WebSocket 连接的宽限（秒）
_WS_CLOSE_TIMEOUT_S = 1.0

#: Windows 端口已被占用错误码（WSAEADDRINUSE）
_WINERROR_ADDRINUSE = 10048


class DashboardPortInUseError(RuntimeError):
    """Dashboard 端口全部被占用导致绑定失败：继承 RuntimeError 兼容既有调用方，同时供启动入口识别并中止双开进程。"""

    def __init__(self, message: str, *, host: str = "", port: int = 0, dev_mode: bool = False) -> None:
        super().__init__(message)
        self.host = host
        self.port = port
        self.dev_mode = dev_mode


def is_port_in_use_error(exc: Optional[BaseException]) -> bool:
    """判断异常或其因果链是否表示端口已被占用（兼容 POSIX EADDRINUSE 与 Windows WinError 10048）。"""
    seen: set[int] = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, DashboardPortInUseError):
            return True
        if isinstance(current, OSError):
            if current.errno == errno.EADDRINUSE or getattr(current, "winerror", None) == _WINERROR_ADDRINUSE:
                return True
        current = current.__cause__ or current.__context__
    return False


class DashboardServer:
    """Dashboard 服务器主类"""

    # 配置端口被占用时的回退候选数（含配置端口本身，即依次试 port..port+9）
    _PORT_FALLBACK_CANDIDATES = 10

    def __init__(
        self,
        event_bus: "EventBus",
        config_service: "ConfigService",
        dashboard_config: DashboardConfig,
        collector_manager: Optional[Any] = None,
        agent_manager: Optional[Any] = None,
        tool_registry: Optional[Any] = None,
        tool_operations: Optional[Any] = None,
        llm_manager: Optional[Any] = None,
        prompt_manager: Optional[Any] = None,
        log_streamer: Optional[LogStreamer] = None,
        event_history: Optional["EventHistoryService"] = None,
        simulator_service: Optional["SimulatorService"] = None,
        simulator_factory: Optional["SimulatorFactory"] = None,
        session_manager: Optional[Any] = None,
        prelive_manager: Optional[Any] = None,
        session_repo: Optional[Any] = None,
        viewer_repo: Optional[Any] = None,
        chat_repo: Optional[Any] = None,
        topic_repo: Optional[Any] = None,
        llm_repo: Optional[Any] = None,
        rundown_repo: Optional[Any] = None,
        viewer_identity_repo: Optional[Any] = None,
        privacy_service: Optional[Any] = None,
        event_repo: Optional[Any] = None,
        commitments_repo: Optional[Any] = None,
        archive_repo: Optional[Any] = None,
        memory_cue_log_repo: Optional[Any] = None,
        memory_review_repo: Optional[Any] = None,
        viewer_candidate_repo: Optional[Any] = None,
        game_player_repo: Optional[Any] = None,
        embedding_setup: Optional[Any] = None,
        rundown_transition_repo: Optional[Any] = None,
        rundown_instance_repo: Optional[Any] = None,
        talk_card_repo: Optional[Any] = None,
        problem_feedback_repo: Optional[Any] = None,
        problem_feedback_delivery_repo: Optional[Any] = None,
        problem_feedback_push_service: Optional[Any] = None,
        storage_db_path: Optional[Path] = None,
        task_tracker: Optional[Any] = None,
        delegation_core: Optional[Any] = None,
        lead_coordinator: Optional[Any] = None,
        subtitle_service: Optional[Any] = None,
        tts_engine: Optional[Any] = None,
        diagnostics_writer: Optional["DiagnosticsWriter"] = None,
        request_history_manager: Optional[RequestHistoryManager] = None,
        avatar_tracking: Optional[Any] = None,
        clipping_service: Optional[Any] = None,
        clipping_factory: Optional[Any] = None,
        maigo_bridge: Optional[Any] = None,
        maigo_content: Optional[Any] = None,
        shutdown_timeout_s: float = 30.0,
        exit_func: Optional[Callable[[int], None]] = None,
        shutdown_journal: Optional[ShutdownJournal] = None,
        instance_lock: Optional[Any] = None,
        shutdown_callback: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> None:
        self.event_bus = event_bus
        self.collector_manager = collector_manager
        self.agent_manager = agent_manager
        # 任务跟踪器：任务卡快照（GET /api/v1/tasks）读任务记录表，运营委派经
        # AgentControl 登记任务；未注入（极简启动/测试）时相关端点返回 503。
        self.task_tracker = task_tracker
        # 动态主从协调器：/api/v1/agents/lead 读写端点的数据源；未注入时返回 503。
        self.lead_coordinator = lead_coordinator
        # AgentControl 是 /api/v1/agents 控制端点（pause/resume/shutdown/state）的
        # 直接调用接口；agent_manager 未注入（极简启动/测试）时保持 None，
        # 相关端点返回 503。
        self.agent_control: Optional[AgentControl] = (
            AgentControl(
                agent_manager,
                task_tracker.task_records if task_tracker is not None else None,
                event_bus=event_bus,
                delegation_core=delegation_core,
                lead_coordinator=lead_coordinator,
            )
            if agent_manager is not None
            else None
        )
        self.tool_registry = tool_registry
        # 工具运营面（提供者目录视图 / 健康快照 / Dashboard 标注投影 / 手动
        # 重连编排）：组合根随 tool_registry 一并注入（ToolOperations 实例）；
        # 未注入（极简启动/测试）时工具运营端点返回 503。
        self.tool_operations = tool_operations
        self.llm_manager = llm_manager
        # 平台额度查询（上下文面板 Usage 区）按模型反查 provider 配置，依附 LLMManager；
        # 未注入（极简启动/测试）时 /llm/quota 恒返回 null
        self.provider_quota: Optional[ProviderQuotaService] = (
            ProviderQuotaService(llm_manager) if llm_manager is not None else None
        )
        self.prompt_manager = prompt_manager
        self.config_service = config_service
        # 注入 SimulatorService 让 `/api/v1/simulator/*` 控制端点可用。
        # 未注入（如默认生产配置 enabled=false）时相关端点仍可调用（返回 is_available=false）。
        self.simulator_service = simulator_service
        # 运行期装配工厂：`/simulator/enable` 经此在免重启前提下构造 + setup
        # SimulatorService（组合根闭包，依赖与启动期装配同源）；未注入时
        # enable 端点返回失败指引。
        self.simulator_factory = simulator_factory
        # 注入 LiveSessionManager 让 `/api/v1/sessions/*` 控制端点可用（场次开启/结束/删除）。
        # 未注入时相关端点返回 is_available=false，不影响其余 API。
        self.session_manager = session_manager
        # 候场倒计时与临时维护协调器（未装配为 None：相关端点 503）
        self.prelive_manager = prelive_manager
        # 注入 SessionRepo 让回看面（单场时间线 / 流程单执行 / 复盘）直查
        # live_sessions 行；与场次管理器的写面分离，未注入（极简启动/测试）
        # 时相关端点返回 503
        self.session_repo = session_repo
        self.viewer_repo = viewer_repo
        # 注入 ChatRepo 让 `/api/v1/viewers/*` 的观众明细聚合（对话交织 /
        # 贡献 / 参与场次）直查 live_chat 三表；未注入时相关端点返回 503
        self.chat_repo = chat_repo
        # 注入 TopicRepo 让 `/api/v1/streamer/audience-topic-summary` 读 timeline_summary
        # 最新一条摘要（直播控制台话题行首屏回填）；未注入（极简启动/测试）时该端点返回 503
        self.topic_repo = topic_repo
        # 注入 LLMRepo 让 `/api/v1/llm/usage*` 从 SQLite 聚合用量；未注入时相关端点返回空数据
        self.llm_repo = llm_repo
        # 请求历史管理器（与 LLMManager 写入侧同源，组合根传同一实例）；
        # 未注入（极简启动/测试）时自建仅内存缓存的实例，历史查询返回空数据
        self.request_history_manager: RequestHistoryManager = (
            request_history_manager if request_history_manager is not None else RequestHistoryManager()
        )
        # 注入 RundownRepo 让 `/api/v1/rundowns*` 承载流程单库 CRUD；
        # 未注入（极简启动/测试）时相关端点降级 success=false
        self.rundown_repo = rundown_repo
        # 注入 ViewerIdentityRepo 让 `/api/v1/viewers/pending|merge|keep|unlink` 承载观众身份的
        # 人工处理（待确认、合并、取消关联）；未注入（极简启动/测试）时相关端点返回 503
        self.viewer_identity_repo = viewer_identity_repo
        self.privacy_service = privacy_service
        # 注入 EventRepo 让 /api/v1/review 的游戏事件计数直查 game_events；
        # storage_db_path 供 /api/v1/review/export 打包 db 一致性快照副本；
        # 未注入时相应分节/打包项按缺数据降级
        self.event_repo = event_repo
        self.storage_db_path = storage_db_path
        # 注入承诺表与场次档案仓储让 /api/v1/memory/commitments|archive 查看与纠错；
        # 未注入（极简启动/测试）时这些端点返回 503
        self.commitments_repo = commitments_repo
        self.archive_repo = archive_repo
        # 注入记忆线索记录仓储让 /api/v1/review/cues 列出本场推过的记忆线索；未注入时该端点返回 503
        self.memory_cue_log_repo = memory_cue_log_repo
        # 记忆页人工审核：改标题、标稳定、放回、新增、标已审（未注入时这些端点返回 503）
        self.memory_review_repo = memory_review_repo
        # 记忆页观众候选审核区：待审列表、批准、驳回（未注入时这些端点返回 503）
        self.viewer_candidate_repo = viewer_candidate_repo
        # 记忆页"游戏里的人"：玩家列表、观众对号确认（删玩家走隐私服务；未注入时这些端点返回 503）
        self.game_player_repo = game_player_repo
        # 注入嵌入服务的装配结果让 /api/v1/llm/embedding 报语义检索实际开没开；未注入时报"没有装配"
        self.embedding_setup = embedding_setup
        # 注入 RundownTransitionRepo 让 /live-sessions/{id}/rundown-execution
        # 读流程单变更事实行；未注入（极简启动/测试）时该端点返回 503
        self.rundown_transition_repo = rundown_transition_repo
        # 注入 RundownInstanceRepo 让 /live-sessions/{id}/rundown-execution 补上
        # "还没走到"的计划环节（实例快照 = 该场当时的环节全量）；未注入时该部分为空
        self.rundown_instance_repo = rundown_instance_repo
        # 注入 TalkCardRepo 让 `/api/v1/talk-cards*` 承载编排页提问箱；未注入时相关端点降级 success=false
        self.talk_card_repo = talk_card_repo
        # 注入 GameProblemFeedbackRepo 让 /api/v1/problem-feedback* 列出与查看
        # 游戏 Agent 记下的问题反馈；未注入（极简启动/测试）时相关端点返回 503
        self.problem_feedback_repo = problem_feedback_repo
        # 注入 ProblemFeedbackPushService 让问题反馈推送接口（重发等）与自动推送
        # 共用同一实例；未注入（极简启动/测试）时相关端点返回 503
        # 注入 GameProblemFeedbackDeliveryRepo 让 /problem-feedback/{id}/deliveries
        # 列出一条记录的推送结果行；未注入（极简启动/测试）时相关端点返回 503
        self.problem_feedback_delivery_repo = problem_feedback_delivery_repo
        self.problem_feedback_push_service = problem_feedback_push_service
        # 注入字幕服务与 TTS 引擎让 `/api/v1/debug/subtitle|tts` 直测端点
        # 可用；未注入（极简启动/测试）时相关端点返回 503
        self.subtitle_service = subtitle_service
        self.tts_engine = tts_engine
        # 注入面捕合成器让形象调校页（/api/v1/avatar/tuning）实时调表情配方、
        # 眼神目标与平台校准；未装配（[tracking] 关着、极简启动/测试）时该组端点返回 503
        self.avatar_tracking = avatar_tracking
        # 直播切片编排（[clipping] 未启用时 None，切片 API 端点 503）
        self.clipping_service = clipping_service
        # 运行期装配工厂：切片页保存配置后免重启重建 ClippingService（依赖与启动期同源）
        self.clipping_factory = clipping_factory
        # MaiGO 跨端记忆同步桥（[maigo_sync] 未启用时 None，「Maigo 同步」页端点按未启用降级）
        self.maigo_bridge = maigo_bridge
        # 同步内容读取服务（推发/签入/接收留档；未装配时 None，内容页签端点按 available=false 降级）
        self.maigo_content = maigo_content
        # 注入诊断落盘器让场次回看事件侧能读到 logs/events 诊断流；
        # 未注入（极简启动/测试）时回看事件侧只有内存环形缓冲
        self.diagnostics_writer = diagnostics_writer

        self.port = dashboard_config.port
        self.host = dashboard_config.host
        self.cors_origins = dashboard_config.cors_origins
        self.max_history_messages = dashboard_config.max_history_messages
        self.websocket_heartbeat = dashboard_config.websocket_heartbeat
        self.dashboard_config = dashboard_config
        self.logger = get_logger("DashboardServer")

        self._is_running = False

        self.app: Optional["FastAPI"] = None
        self._server_task: Optional[asyncio.Task] = None
        self._server: Optional["uvicorn.Server"] = None

        self.ws_handler: Optional[WebSocketHandler] = None
        self.event_broadcaster: Optional[EventBroadcaster] = None
        self.event_history = event_history
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._external_log_streamer = log_streamer
        self.log_streamer: Optional[LogStreamer] = None

        self.widget_gateway = WidgetGateway()

        self.dev_mode: bool = dashboard_config.dev_mode
        self.vite_dev_port: int = dashboard_config.vite_dev_port
        self._vite_dev: Optional[ViteDevServer] = None

        # 停机清理的时限（秒）：超过就留证并强制退出，保证重启不会留下旧进程
        self.shutdown_timeout_s = shutdown_timeout_s
        # 进程退出动作可注入：默认直接终止进程，注入替身时便于验证退出时机
        self._exit_func = exit_func if exit_func is not None else os._exit
        # 停机现场日志可注入：默认写 logs/shutdown/，注入替身时避免落进真实目录
        self._shutdown_journal = shutdown_journal
        # 单实例进程锁：热重启清理完毕后显式释放，便于交接中的新进程无缝接管
        self._instance_lock = instance_lock
        # 完整热重启停机回调（由组合根注入：按依赖反向停采集器/Agent/Dashboard/EventBus/LLM 落库收敛/SQLite/锁）
        self._shutdown_callback: Optional[Callable[[], Awaitable[None]]] = shutdown_callback
        # 当前存活的 /ws 连接句柄集合：停机时主动发送关闭帧唤醒 receive_text，避免阻断 uvicorn 优雅退出
        self._active_ws_sockets: set[WebSocket] = set()

    def set_shutdown_callback(self, callback: Optional[Callable[[], Awaitable[None]]]) -> None:
        """注入热重启完整停机回调（供组合根在全量组件就绪后回填）。"""
        self._shutdown_callback = callback

    async def start(self) -> None:
        """启动 Dashboard 服务器"""
        if not UVICORN_AVAILABLE:
            self.logger.warning("uvicorn 未安装，Dashboard 无法启动")
            self.logger.warning("请运行: uv add fastapi 'uvicorn[standard]'")
            return

        self.logger.info(f"Dashboard 服务器启动中: http://{self.host}:{self.port}")

        # 预绑定端口：在任何副作用（widget/app/broadcaster/log_streamer/vite/心跳）之前完成，
        # 端口被占用时在此立即失败，避免残留事件总线订阅或先打印“已启动”再退出的假象。
        bound_socket = self._bind_socket()
        try:
            self.app = create_app()
            setup_cors(self.app, self.cors_origins)

            # widget 路由必须先于下方 serve_spa catch-all 挂载（路由按注册顺序匹配，
            # 反了则 /api/widget/* 全部被 catch-all 的 api/ 守卫截成 Not Found）
            await self._setup_widget_service()

            DASHBOARD_DIST = Path(__file__).parent.parent.parent.parent / "dashboard" / "dist"

            if DASHBOARD_DIST.exists() and DASHBOARD_DIST.is_dir():
                assets_dir = DASHBOARD_DIST / "assets"
                if assets_dir.exists():
                    # Windows 注册表可能将 .js 标记为 text/plain，模块脚本需要正确的 MIME 类型。
                    mimetypes.add_type("text/javascript", ".js")
                    mimetypes.add_type("text/javascript", ".mjs")
                    self.app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

                # FileResponse|dict 混合返回无法生成 Pydantic 响应模型，须显式关闭
                @self.app.get("/{full_path:path}", response_model=None)
                async def serve_spa(full_path: str) -> FileResponse | Dict[str, str]:
                    if full_path.startswith("api/") or full_path == "ws":
                        return {"detail": "Not Found"}
                    # dist 根下的真实文件（public/ 拷贝物如 icon.png）优先于 SPA 回退：
                    # 只挂 /assets 时这类路径会拿到 index.html，浏览器把 HTML 当图片
                    candidate = DASHBOARD_DIST / full_path
                    if (
                        full_path
                        and candidate.is_file()
                        and candidate.resolve().is_relative_to(DASHBOARD_DIST.resolve())
                    ):
                        # 与 index.html 同理 no-cache：icon.png 等未带内容 hash，重验避免换图后失效
                        return FileResponse(str(candidate), headers={"Cache-Control": "no-cache"})
                    # no-cache 强制每次重验（未变时 304）：后端重建后标签页必须拿到新 index，
                    # 否则启发式缓存会让旧入口引用已被清掉的 chunk hash，懒加载路由卡死
                    return FileResponse(str(DASHBOARD_DIST / "index.html"), headers={"Cache-Control": "no-cache"})

                self.logger.info(f"前端静态文件已挂载: {DASHBOARD_DIST}")
            else:

                @self.app.get("/")
                async def root() -> Dict[str, str]:
                    return {
                        "name": "Amaidesu Dashboard API",
                        "version": "1.0.0",
                        "docs": "/docs",
                        "message": (
                            "前端未构建（dashboard/dist/ 不存在），开发模式请先执行 'cd dashboard && pnpm run dev' "
                            f"并访问 http://localhost:{DEFAULT_VITE_DEV_PORT}"
                        ),
                    }

                self.logger.info("前端未构建，仅 API 模式运行")

            config = uvicorn.Config(
                app=self.app,
                host=self.host,
                port=self.port,
                log_level="warning",
                ws=WebSocketsSansIOProtocol,
                timeout_graceful_shutdown=_UVICORN_GRACEFUL_SHUTDOWN_TIMEOUT_S,
            )
            server = uvicorn.Server(config)
            self._server = server

            set_dashboard_server(self)

            self.ws_handler = WebSocketHandler(heartbeat_interval=self.websocket_heartbeat)

            # 事件广播仅走 WS 推送，不负责记录（记录所有权在 EventHistoryService）
            self.event_broadcaster = EventBroadcaster(
                event_bus=self.event_bus,
                ws_handler=self.ws_handler,
                event_history=self.event_history,
                history_push_limit=self.dashboard_config.max_history_messages,
            )
            await self.event_broadcaster.start()

            if self._external_log_streamer:
                self._external_log_streamer.ws_handler = self.ws_handler
                self.log_streamer = self._external_log_streamer
                if not hasattr(self.log_streamer, "_is_running") or not self.log_streamer._is_running:
                    await self.log_streamer.start()
            else:
                self.log_streamer = LogStreamer(ws_handler=self.ws_handler, min_level="DEBUG")
                await self.log_streamer.start()

            @self.app.websocket("/ws")
            async def websocket_endpoint(websocket: WebSocket) -> None:
                ws_handler = self.ws_handler
                # 防御: dashboard.cleanup() 可能已把 ws_handler 置 None（孤儿 WS task 场景），
                # 直接调用会抛 AttributeError -> starlette traceback
                if ws_handler is None:
                    await websocket.close()
                    return

                # 连接建立后、接收循环开始前推送历史（日志 + 事件）
                async def push_history(client_id: str) -> None:
                    if self.log_streamer:
                        await self.log_streamer.broadcast_history(client_id)
                    if self.event_broadcaster:
                        await self.event_broadcaster.push_history_to_client(client_id)

                self._active_ws_sockets.add(websocket)
                try:
                    await ws_handler.run_client_handler(websocket, on_connected=push_history)
                finally:
                    self._active_ws_sockets.discard(websocket)

            self._heartbeat_task = asyncio.create_task(self._run_heartbeat())

            if self.dev_mode:
                dashboard_dir = Path(__file__).parent.parent.parent.parent / "dashboard"
                self._vite_dev = ViteDevServer(
                    dashboard_dir=dashboard_dir,
                    port=self.vite_dev_port,
                    backend_host=self.host,
                    backend_port=self.port,
                )
                await self._vite_dev.start()

            # socket 已预绑定并开始监听，serve 直接复用，不会再绑定端口
            self._server_task = asyncio.create_task(server.serve(sockets=[bound_socket]))
        except Exception:
            bound_socket.close()
            raise

        self._is_running = True
        self.logger.info(f"Dashboard 已启动: {self.get_url()}")

    def _bind_socket(self) -> socket.socket:
        """预绑定并开始监听 Dashboard 端口；配置端口被占用时依次回退尝试后续端口

        回退成功即更新 ``self.port`` 并告警（访问地址随之变化，OBS 浏览器源 /
        书签等旧地址引用需手动更新）；开发模式不回退——vite 代理目标硬编码
        配置端口，换口后前端代理断链，保持立即报错。

        注意：不设置 SO_REUSEADDR——Windows 上该选项允许绑定已被监听的端口，
        会使端口占用检测失效；与 asyncio.create_server（uvicorn）行为保持一致。
        """
        family = socket.AF_INET6 if ":" in self.host else socket.AF_INET
        candidates = (
            (self.port,)
            if self.dev_mode
            else tuple(self.port + offset for offset in range(self._PORT_FALLBACK_CANDIDATES))
        )
        last_error: Optional[OSError] = None
        for candidate in candidates:
            sock = socket.socket(family, socket.SOCK_STREAM)
            try:
                sock.bind((self.host, candidate))
                # 绑定成功就开始监听：start() 把提供服务交给后台任务后立即返回，调用方
                # （自动打开的浏览器、健康探测）紧接着就会来连。只绑定不监听的话，后台
                # 任务跑到开始服务之前，这个端口会拒绝连接。asyncio 接管时会按自己的
                # 排队长度再 listen 一次，重复调用不冲突
                sock.listen(socket.SOMAXCONN)
            except OSError as e:
                sock.close()
                last_error = e
                continue
            if candidate != self.port:
                self.logger.warning(
                    f"Dashboard 端口 {self.host}:{self.port} 被占用，已回退到 {self.host}:{candidate}，"
                    f"访问地址变为 http://{self.host}:{candidate}（旧端口的地址引用需手动更新）"
                )
                self.port = candidate
            return sock
        if self.dev_mode:
            detail = f"{self.host}:{self.port} 被占用（开发模式不回退换口，vite 代理硬编码该端口）"
        else:
            detail = f"{self.host}:{self.port} 起连续 {self._PORT_FALLBACK_CANDIDATES} 个候选端口均被占用"
        message = f"Dashboard 端口绑定失败（{detail}）: {last_error}"
        if is_port_in_use_error(last_error):
            raise DashboardPortInUseError(
                message,
                host=self.host,
                port=self.port,
                dev_mode=self.dev_mode,
            ) from last_error
        raise RuntimeError(message) from last_error

    async def stop(self) -> None:
        """停止 Dashboard 服务器"""
        self.logger.info("Dashboard 服务器停止中...")
        self._is_running = False

        # 停止弹幕小部件服务并关闭 widget 客户端
        await self.widget_gateway.stop()

        # 停止日志流广播器
        if self.log_streamer:
            await self.log_streamer.stop()
            self.log_streamer = None

        # 停止事件广播器
        if self.event_broadcaster:
            await self.event_broadcaster.stop()
            self.event_broadcaster = None

        # 释放事件历史服务引用（所有权在 main.py，缓冲清理由 owner 负责）
        self.event_history = None

        # 停止心跳任务
        if self._heartbeat_task:
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                pass
            self._heartbeat_task = None

        # 先排干全部 WS 客户端 writer task，再主动关闭活跃 /ws 连接唤醒 receive_text，
        # 最后触发 uvicorn 优雅退出：避免浏览器长连把 shutdown 拖满 5s 强取消
        if self.ws_handler is not None:
            await self.ws_handler.shutdown()

        await self._close_active_ws_sockets()

        if self._server:
            # 优雅关闭：should_exit 让 main_loop 正常退出并触发 uvicorn shutdown，
            # 释放监听 socket（直接 cancel 会跳过 shutdown，端口残留占用）
            self._server.should_exit = True
            server_task = self._server_task
            if server_task is not None:
                try:
                    await asyncio.wait_for(server_task, timeout=5.0)
                except asyncio.TimeoutError:
                    self.logger.warning("Dashboard 服务器未在 5s 内优雅退出，强制退出并取消任务")
                    self._server.force_exit = True
                    server_task.cancel()
                    try:
                        await server_task
                    except asyncio.CancelledError:
                        pass
            self._server = None
            self._server_task = None

        if self._vite_dev:
            await self._vite_dev.stop()

    async def _close_active_ws_sockets(self) -> None:
        """停机前主动关闭所有存活的 /ws 连接，避免 uvicorn 等待长连断开而超时。"""
        sockets = list(self._active_ws_sockets)
        self._active_ws_sockets.clear()
        if not sockets:
            return

        async def _close_one(ws: WebSocket) -> None:
            close_fn = getattr(ws, "close", None)
            if not callable(close_fn):
                return
            try:
                await asyncio.wait_for(close_fn(code=1001), timeout=_WS_CLOSE_TIMEOUT_S)
            except Exception as exc:  # noqa: BLE001 - 已断开或半开连接忽略
                self.logger.debug(f"关闭 /ws 客户端连接失败（已忽略）: {exc}")

        await asyncio.gather(*(_close_one(ws) for ws in sockets), return_exceptions=True)

    async def cleanup(self) -> None:
        """清理资源"""
        self.logger.info("Dashboard 清理资源中...")
        self.app = None
        self.event_broadcaster = None
        self.event_history = None
        self.ws_handler = None
        # 必须先 stop 注销 loguru sink 再丢引用：只置 None 会让 sink 永久残留，
        # 后续新实例再注册时同一日志被写出多份
        if self.log_streamer:
            await self.log_streamer.stop()
        self.log_streamer = None
        self.widget_gateway.reset()

    def get_url(self) -> str:
        """获取访问 URL"""
        return f"http://{self.host}:{self.port}"

    async def graceful_restart(self) -> None:
        """重启整个服务进程：拉起新实例 → 限时清理当前进程 → os._exit 收口。

        先拉起新进程再清理旧进程：旧进程的 stop/清理序列只需几百毫秒即可完成，
        而新进程的 Python 解释器冷启动加应用装配需要数秒，新进程绑定端口时旧
        进程监听 socket 早已释放，不会冲突。

        清理序列有时限（``ShutdownGuard``）：其中任一 await 卡住都会让旧进程永远
        活着——它既占着弹幕采集的游戏会话（新进程连不上，弹幕收不到），又继续往
        虚拟形象注入捕捉参数（形象高频闪烁）。到点留证并强制退出。

        终态必须用 ``os._exit``：运行在 ``asyncio.run`` 内，``sys.exit`` 会转为
        异常沿事件循环传播走非干净路径；os._exit 跳过的清理由前面的优雅清理
        序列补齐（WS/广播/日志 sink/vite 子进程/SQLite 连接落盘）。
        """
        self.logger.info("准备重启服务进程...")
        await asyncio.sleep(RESTART_SPAWN_DELAY_S)
        try:
            # 透传热重启交接信号，让新进程等待旧进程完成停机清理并释放单实例锁后再接管；
            # 若旧进程正处于直播场次中，同步透传场次主键以便新进程在流程单加载与采集器启动前前置挂接续播
            child_env = {**os.environ, RESTART_HANDOFF_ENV: "1"}
            active_session_pk = (
                getattr(self.session_manager, "active_pk", None) if self.session_manager is not None else None
            )
            if isinstance(active_session_pk, int) and active_session_pk > 0:
                child_env[RESTART_RESUME_SESSION_ENV] = str(active_session_pk)
            else:
                child_env.pop(RESTART_RESUME_SESSION_ENV, None)
            subprocess.Popen(
                [sys.executable] + sys.argv,
                cwd=os.getcwd(),
                env=child_env,
                close_fds=True,
            )
        except Exception:
            self.logger.exception("拉起新进程失败，放弃重启（当前进程保持运行）")
            return
        await self._exit_after_guarded_cleanup(reason="热重启")

    async def graceful_shutdown(self) -> None:
        """关闭整个服务进程：限时清理当前进程 → 释放单实例锁 → os._exit 收口。

        与 ``graceful_restart`` 共用清理序列与守卫（``_exit_after_guarded_cleanup``），
        区别只在是否拉起新进程：关闭后没有新实例接管，服务保持停止直到再次手动启动。
        """
        self.logger.info("准备关闭服务进程...")
        # 停机由后台任务执行，先让出事件循环把 HTTP 响应送回前端，再开始清理
        await asyncio.sleep(SHUTDOWN_RESPONSE_DELAY_S)
        await self._exit_after_guarded_cleanup(reason="服务关闭")

    async def _exit_after_guarded_cleanup(self, *, reason: str) -> None:
        """限时执行停机清理序列，收口后释放单实例锁并退出进程。

        无论正常收口、超时强退还是清理链路抛异常，都先留证再退出，严禁进程滞留。
        """

        def _release_lock_safely() -> None:
            if self._instance_lock is None:
                return
            try:
                self._instance_lock.release()
            except Exception as exc:  # noqa: BLE001 - 退出前释锁失败不得阻断进程退出
                self.logger.warning(f"兜底释放单实例锁失败（继续退出）: {exc}", exc=True)

        def _exit_after_lock_release(code: int) -> None:
            _release_lock_safely()
            self._exit_func(code)

        journal = self._shutdown_journal if self._shutdown_journal is not None else ShutdownJournal()
        guard = ShutdownGuard(
            timeout_s=self.shutdown_timeout_s,
            journal=journal,
            exit_func=_exit_after_lock_release,
        )
        try:
            cleaned = await guard.run(self._shutdown_sequence)
        except BaseException as exc:
            # 即便清理链路抛出 CancelledError 或异常，也必须留证、释放单实例锁并退出，
            # 严禁旧进程滞留成僵尸或后续误把续播场次结算
            detail = f"{reason}清理中断（{type(exc).__name__}: {exc}）"
            self.logger.warning(f"{detail}，兜底释放锁并强制退出进程", exc=True)
            journal.record(detail)
            journal.dump_stacks(detail)
            _exit_after_lock_release(0)
            return
        if not cleaned:
            # 真实运行时进程已被守卫强制退出，走到这里只可能是退出动作被替换
            self.logger.warning("停机清理未在时限内完成，已留证并请求强制退出")
            return
        self.logger.info(f"{reason}清理完成，进程即将退出")
        _exit_after_lock_release(0)

    async def _shutdown_sequence(self) -> None:
        """停机清理序列：优先走组合根完整停机链，缺席时按“停运行组件 → 停控制台 → 等 LLM 落库 → 关 SQLite → 释锁”兜底。"""
        if self._shutdown_callback is not None:
            await self._shutdown_callback()
            return
        await self._stop_runtime_components_before_storage()
        try:
            await self.stop()
            await self.cleanup()
        except Exception as exc:  # noqa: BLE001 - 控制台停止失败不得阻断后续 LLM 收敛与落盘关库
            self.logger.warning(f"Dashboard 停机异常（继续完成 LLM 收敛与数据库关闭）: {exc}", exc=True)
        await self._settle_llm_before_storage_close()
        await self._close_shared_storage()
        if self._instance_lock is not None:
            self._instance_lock.release()

    async def _stop_runtime_components_before_storage(self) -> None:
        """无完整停机回调时的兜底清理：先停采集器、模拟器与 Agent，避免停库后仍有在途任务写库。"""
        steps: list[tuple[str, Any, tuple[str, ...]]] = [
            ("CollectorManager", self.collector_manager, ("stop_all", "cleanup_all")),
            ("SimulatorService", self.simulator_service, ("stop", "cleanup")),
            ("AgentManager", self.agent_manager, ("stop_supervisor", "stop_all", "cleanup_all")),
        ]
        for label, component, method_names in steps:
            if component is None:
                continue
            for method_name in method_names:
                fn = getattr(component, method_name, None)
                if not callable(fn):
                    continue
                try:
                    result = fn()
                    if asyncio.iscoroutine(result):
                        await result
                except Exception as exc:  # noqa: BLE001 - 单组件清理失败不阻断其余收尾
                    self.logger.warning(f"{label}.{method_name} 失败（继续其余收尾）: {exc}", exc=True)

    async def _settle_llm_before_storage_close(self) -> None:
        """关闭共享 SQLite 前等待在途 LLM 调用与写入落库收敛，并清理 LLM 客户端。"""
        if self.llm_manager is None:
            return
        wait_fn = getattr(self.llm_manager, "wait_in_flight_settled", None)
        if callable(wait_fn):
            try:
                await wait_fn(timeout_s=5.0)
            except Exception as exc:  # noqa: BLE001
                self.logger.warning(f"等待在途 LLM 写入落库收敛失败（继续关闭存储）: {exc}", exc=True)
        cleanup_fn = getattr(self.llm_manager, "cleanup", None)
        if callable(cleanup_fn):
            try:
                await cleanup_fn()
            except Exception as exc:  # noqa: BLE001
                self.logger.warning(f"LLMManager.cleanup 失败（继续关闭存储）: {exc}", exc=True)

    async def _close_shared_storage(self) -> None:
        """关闭注入仓储的 SQLite 连接，确保 WAL/事务落盘。

        各仓储构造时注入同一连接管理器，``close_all`` 幂等，逐个关闭安全；
        不依赖"共享同一管理器"这个前提——哪个仓储持有独立连接都能被关掉。
        """
        repos = (self.viewer_repo, self.chat_repo, self.llm_repo, self.rundown_repo)
        closed = 0
        for repo in repos:
            if repo is None:
                continue
            try:
                await repo.close()
                closed += 1
            except Exception as exc:
                self.logger.warning(f"仓储连接关闭失败（继续其余）: {type(exc).__name__}: {exc}", exc=True)
        if closed == 0:
            self.logger.debug("无注入仓储，跳过 SQLite 连接关闭")

    @property
    def widget_service(self) -> Optional[DanmakuWidgetService]:
        """弹幕小部件服务；danmaku_widget 未启用或未启动时为 None"""
        return self.widget_gateway.widget_service

    async def _run_heartbeat(self) -> None:
        """心跳任务"""
        while self._is_running:
            await asyncio.sleep(self.websocket_heartbeat)
            if self.ws_handler:
                await self.ws_handler.send_heartbeat()

    async def _setup_widget_service(self) -> None:
        """初始化 widget 族服务并挂载 widget 族路由（各 widget 独立开关，任一启用即挂路由）"""
        danmaku_widget_config = self.dashboard_config.danmaku_widget
        subtitle_widget_config = self.dashboard_config.subtitle_widget
        game2048_widget_config = self.dashboard_config.game2048_widget

        subtitle_config = SubtitleWidgetConfig(
            enabled=subtitle_widget_config.enabled,
            max_messages=subtitle_widget_config.max_messages,
            auto_hide_after_ms=subtitle_widget_config.auto_hide_after_ms,
            font_size=subtitle_widget_config.font_size,
            font_color=subtitle_widget_config.font_color,
            background_color=subtitle_widget_config.background_color,
            border_color=subtitle_widget_config.border_color,
            position=subtitle_widget_config.position,
        )

        danmaku_enabled = bool(danmaku_widget_config and danmaku_widget_config.enabled)
        if danmaku_enabled:
            widget_config = DanmakuWidgetConfig(
                enabled=danmaku_widget_config.enabled,
                font_size=danmaku_widget_config.font_size,
                max_messages=danmaku_widget_config.max_messages,
                show_danmaku=danmaku_widget_config.show_danmaku,
                show_gift=danmaku_widget_config.show_gift,
                show_super_chat=danmaku_widget_config.show_super_chat,
                show_guard=danmaku_widget_config.show_guard,
                show_enter=danmaku_widget_config.show_enter,
                show_reply=danmaku_widget_config.show_reply,
                min_importance=danmaku_widget_config.min_importance,
            )

            widget_service = DanmakuWidgetService(
                event_bus=self.event_bus,
                config=widget_config,
                subtitle_config=subtitle_config,
            )
            self.widget_gateway.widget_service = widget_service
            widget_service.set_danmaku_callback(self.widget_gateway.broadcast_danmaku)
            widget_service.set_subtitle_callback(self.widget_gateway.broadcast_subtitle)

            await widget_service.start()
            self.logger.info(f"弹幕小部件服务已启动 (max_messages={widget_config.max_messages})")
        else:
            self.logger.info("弹幕小部件服务已禁用")

        game2048_enabled = bool(game2048_widget_config and game2048_widget_config.enabled)
        if game2048_enabled:
            game_service = Game2048WidgetService(event_bus=self.event_bus)
            self.widget_gateway.game2048_service = game_service
            game_service.set_state_callback(self.widget_gateway.broadcast_game2048)

            await game_service.start()
            self.logger.info("2048 棋盘小部件服务已启动")

        # 倒计时小部件：依赖候场协调器（极简启动未装配时跳过），状态变化才推送
        countdown_widget_config = self.dashboard_config.countdown_widget
        countdown_enabled = bool(countdown_widget_config and countdown_widget_config.enabled)
        if countdown_enabled and self.prelive_manager is not None:
            countdown_service = CountdownWidgetService(
                event_bus=self.event_bus,
                config=countdown_widget_config,
                state_provider=self.prelive_manager.status,
            )
            self.widget_gateway.countdown_service = countdown_service
            countdown_service.set_state_callback(self.widget_gateway.broadcast_countdown)
            await countdown_service.start()
            self.logger.info("开播倒计时小部件服务已启动")
        elif countdown_enabled:
            self.logger.info("倒计时小部件已启用但候场协调器未装配，跳过启动")

        if danmaku_enabled or game2048_enabled or self.widget_gateway.countdown_service is not None:
            self.app.include_router(create_widget_router(self.widget_gateway))
            self.logger.info(
                "widget 族路由已注册: /ws/widget/danmaku, /ws/widget/subtitle, "
                "/ws/widget/game2048, /ws/widget/countdown"
            )
