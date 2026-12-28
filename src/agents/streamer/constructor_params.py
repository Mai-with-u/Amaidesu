"""StreamerAgent 构造参数包：按链路收拢的构造字段集合。

``StreamerAgent.__init__`` 的形参按链路收进四个参数包 + 少量散参（散参见
Agent 构造签名）。各包字段名与收窄前的构造形参一一对应，Agent 构造函数体
开头把包字段解包回同名局部变量，装配逻辑不随拆包改动。生产装配（factory）
从 database 门面与各服务构造包后递入；测试直接构造包递替身。

- ``StreamerRepos``       - 按域仓储（用哪几张表逐字段列出，整库门面不进 Agent）
- ``StreamerServices``    - 装配期递入的平台服务（Agent 不自建）
- ``StreamerSpeechChain`` - 出声链路（发言分发器 + TTS 引擎 + 字幕服务 + 发言配置）
- ``StreamerComponents``  - 内部件替换注入面（Agent 本可自建，测试递替身用）
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, Optional

from src.modules.agents.lead import LeadCoordinator
from src.modules.events.event_bus import EventBus
from src.modules.llm.embedding import EmbeddingSetup
from src.modules.storage.repos import (
    ArchiveRepo,
    ChatRepo,
    CommitmentRepo,
    EventRepo,
    GamePlayerRepo,
    GameWorkDocsRepo,
    MemoryCueLogRepo,
    MemoryIndexRepo,
    RundownInstanceRepo,
    RundownRepo,
    RundownTransitionRepo,
    SessionRepo,
    SocialFactRepo,
    TalkCardRepo,
    TopicRepo,
    ViewerRepo,
)
from src.modules.tools.registry import ToolRegistry

from .decision_executor import DecisionRoundExecutor
from .memory.cues import MemoryCueProvider
from .mouth import Mouth
from .planner import Planner
from .room_state import RoomState
from .rundown.rundown_coordinator import RundownCoordinator
from .session_scope import SessionScope
from .speech_dispatcher import SpeechDispatcher
from .tools.reply_tool import ReplyToolProvider

if TYPE_CHECKING:
    from src.modules.subtitle import SubtitleService
    from src.modules.tts import TTSProvider

__all__ = [
    "StreamerComponents",
    "StreamerRepos",
    "StreamerServices",
    "StreamerSpeechChain",
]


@dataclass(slots=True)
class StreamerRepos:
    """主播 Agent 用到的按域仓储：用哪几张表逐字段列出，字段 None 即该表能力降级。"""

    rundown_repo: Optional[RundownRepo] = None
    """流程单库；配置 rundown_id 时启动读取（RundownCoordinator 直接收取）。"""
    rundown_instance_repo: Optional[RundownInstanceRepo] = None
    """流程单实例快照仓储；None 时崩溃恢复与实例直写持久化整体跳过。"""
    rundown_transition_repo: Optional[RundownTransitionRepo] = None
    """流程单变更事实仓储；None 时变更不落行。"""
    chat_repo: Optional[ChatRepo] = None
    """live_chat 会话历史读取（reply 历史源，并作 SessionScope 的只读事实源）。"""
    sessions_repo: Optional[SessionRepo] = None
    """live_sessions 实时状态（转交后台维护器；下播整理按场次主键取台词与状态）。"""
    topic_repo: Optional[TopicRepo] = None
    """摘要/话题快照落地（转交后台维护器）。"""
    viewer_repo: Optional[ViewerRepo] = None
    """观众统计仓储；None 时昵称注入回退 platform/user_id、画像不更新。"""
    commitments_repo: Optional[CommitmentRepo] = None
    """承诺表（下播整理写入；记忆摘要/记忆线索/回忆工具读取）。"""
    archive_repo: Optional[ArchiveRepo] = None
    """场次档案（下播整理写入；记忆摘要与回忆读取）。"""
    memory_index_repo: Optional[MemoryIndexRepo] = None
    """记忆检索的派生索引；None 时后台不补算。"""
    memory_cue_log_repo: Optional[MemoryCueLogRepo] = None
    """记忆线索推送记录；None 时只记日志。"""
    game_player_repo: Optional[GamePlayerRepo] = None
    """游戏玩家档案；缺失时没有玩家线索，对玩家的承诺也认不出。"""
    social_fact_repo: Optional[SocialFactRepo] = None
    """游戏社交事实；缺失时场内工具、参考段与回忆三处都没有这一类。"""
    work_docs_repo: Optional[GameWorkDocsRepo] = None
    """游戏工作文档（场次概览成果段与回忆工具读取）。"""
    talk_card_repo: Optional[TalkCardRepo] = None
    """本地话题卡仓储（自备话题匣的卡片来源）。"""
    event_repo: Optional[EventRepo] = None
    """游戏事件（场次档案的游戏进展原料）。"""


@dataclass(slots=True)
class StreamerServices:
    """装配期递入的平台服务：Agent 不自建，字段 None 按各自降级语义处理。"""

    llm_manager: Optional[Any] = None
    """LLM 管理器（Planner/Replier/后台整理共用的模型调用入口）。"""
    prompt_manager: Optional[Any] = None
    """提示词管理器（各模型的提示词渲染入口）。"""
    event_bus: Optional[EventBus] = None
    """事件总线（订阅 room.message.* / 发 rundown.changed 等）。"""
    tool_registry: Optional[ToolRegistry] = None
    """工具注册表（Agent 注册自己的工具；Planner 也从它读 game 工具清单做动作选择）。"""
    privacy_service: Optional[Any] = None
    """隐私服务；缺失时记忆线索不出遗忘回执与撤回判定。"""
    embedding_setup: Optional[EmbeddingSetup] = None
    """嵌入服务装配结果；None 或没配嵌入模型时记忆索引只补全文。"""
    session_manager: Optional[Any] = None
    """场次唯一事实源（LiveSessionManager）；None 时后台心跳降级跳过。"""
    stream_recorder: Optional[Any] = None
    """流记录器（StorageRecorder）；注入时把下播清理时序交给本 Agent 托管。"""
    thinking_sink: Optional[Any] = None
    """思考流旁路出口；None 或配置关闭时思考流整体短路。"""
    task_records: Optional[Any] = None
    """任务记录表（TaskRecords，异步任务基建）；None 时委派渲染不带机器记录状态。"""
    lead_coordinator: Optional[LeadCoordinator] = None
    """动态主从协调器（组合根单例）；未注入时保持传统主播常驻主控行为。"""
    maigo_lifecycle: Optional[Any] = None
    """MaiGO 生命周期入口（签出/签入、信令回调绑定）；未注入时保持单机记忆链路。"""
    maigo_agent_view: Optional[Any] = None
    """MaiGO 播中视图（冻结简报/虚拟话头卡/熟人映射读取）；未注入时为 None。"""
    context_assembler_config: Optional[Any] = None
    """上下文组装器配置（[agents.streamer.context] 子段）。当前装配体不读它——
    Planner 的组装开关直接读 ``config.context``；此项的去留待单独立项裁定。"""


@dataclass(slots=True)
class StreamerSpeechChain:
    """出声链路构造字段：发言分发器（替身注入面）与其上游的引擎、字幕与配置。"""

    speech: Optional[SpeechDispatcher] = None
    """发言分发器替身；None 时按配置内建，注入时直接使用替身（经只读属性 ``speech`` 可见）。"""
    speech_config: Optional[Dict[str, Any]] = None
    """发言管线配置（核心 [tts] 段）；None 或 ``enabled=False`` 时发言管线整体关闭。"""
    tts_engine: Optional["TTSProvider"] = None
    """TTS 引擎 Provider（装配期构造并经 isinstance 校验后注入）；关闭发言管线时为 None。"""
    subtitle_service: Optional["SubtitleService"] = None
    """字幕服务；None 时跳过字幕显示，与 TTS 关闭正交（不影响业务事件与 TTS 入队）。"""


@dataclass(slots=True)
class StreamerComponents:
    """内部部件替换注入面：Agent 本可自建这些部件，生产装配全缺省 None，测试递替身用。"""

    planner: Optional[Planner] = None
    """规划器替身；None 时按配置内建（决策轮执行器与 Agent 共用同一实例）。"""
    replier: Optional[Any] = None
    """回复器替身；None 时按人设配置内建。"""
    round_executor: Optional[DecisionRoundExecutor] = None
    """决策轮执行器替身；None 时按内建依赖装配（``execute`` 即测试可见的全部契约）。"""
    reply_provider: Optional[ReplyToolProvider] = None
    """reply 工具提供者替身；None 时启动期照常构造，注入时启动注册复用不重建。"""
    session_scope: Optional[SessionScope] = None
    """场次作用域替身；None 时按内建依赖装配（替身自带时间线时以替身为准）。"""
    mouth: Optional[Mouth] = None
    """即时反应替身；None 且配置关闭时不构造，注入时忽略配置直接使用替身。"""
    memory_cues: Optional[MemoryCueProvider] = None
    """记忆线索推送替身；None 时有承诺与对话仓储就按内建依赖装配。"""
    rundown_coordinator: Optional[RundownCoordinator] = None
    """流程单协调器替身；None 时按内建依赖装配（经只读属性 ``rundown_coordinator`` 可见）。"""
    room_state: Optional[RoomState] = None
    """房间状态替身；None 时内建（经只读属性 ``room_state`` 可见）。"""
