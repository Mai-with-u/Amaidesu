"""StreamerAgent - 主播 Agent（BaseAgent 子类）

主播 Agent = Planner（规划器）+ reply 工具（入口）+ Replyer（回复器），一体。
协议六项（最小契约）：
- 生命周期：start/stop/cleanup + 可重建性
- 工具提供：list_tools() → 暴露 reply（streamer_reply）；rundown_control 由 rundown 注册项声明
- 事件上报：emit（rundown.changed 等；订阅 room.message.danmaku 等）
- 状态读写：RoomState / RundownCoordinator（内含 RundownState）内部组件
- 健康：BaseAgent 心跳协议
- 元数据：name / description

接入方式（继承 + 构造注入）：
```python
agent = StreamerAgent(
    config=streamer_agent_config,
    llm_manager=llm,
    prompt_manager=prompt,
    event_bus=bus,
    tool_registry=registry,
    rundown_repo=store.rundowns,
    chat_repo=store.chat,
    sessions_repo=store.sessions,
    topic_repo=store.topics,
)
await agent.start()
# Agent now: subscribes room.message.danmaku → buffers → planner → reply tool → ...
await agent.cleanup()
```
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections import deque
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Dict,
    List,
    Optional,
    Tuple,
)

from src.modules.agents.base import BaseAgent
from src.modules.agents.delegation_board import (
    read_boards,
)
from src.modules.agents.lead import (
    LeadCoordinator,
    RoundCommentaryAnchor,
)
from src.modules.background import get_registry as get_task_registry
from src.modules.background import setup_registry as setup_task_registry
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.llm.embedding import EmbeddingSetup
from src.modules.logging import get_logger
from src.modules.storage.repos._base import BaseRepo
from src.modules.storage.repos.memory_corrections import (
    MemoryCorrectionRepo,
)
from src.modules.tools.registry import ToolRegistry
from src.modules.types.game_save import GameSave
from src.modules.utils.time_utils import now_ms

from .rundown.rundown_coordinator import RundownCoordinator
from .tools.end_session_tool import EndSessionToolProvider
from .tools.rundown_tool import RundownControlToolProvider
from .background import SUMMARY_PROFILE, BackgroundMaintainer
from .decision_executor import DecisionRoundExecutor
from .session_scope import SessionScope
from .memory.cues import MemoryCueProvider
from .memory.index import MemoryIndexer
from .memory.last_wrapup import LastWrapupReader
from .memory.recall import MemoryRecallService
from .memory.search import MemorySearch
from .memory.settle import SessionSettler
from .session_overview import SessionOverviewWriter
from .message_buffer import MessageBuffer
from .delegation_stall_watch import DelegationStallWatch
from .mouth import (
    Mouth,
)
from .mouth_reconcile import (
    SpokenLog,
)
from .planner import Planner, PlannerConfig, PlannerEnv
from .paid_viewers import PaidViewerLookup
from .proactive_trigger import ProactiveTrigger
from .proactive_signals import ProactiveSignals
from .replyer import Replyer
from .room_state import RoomState
from .speech_dispatcher import SpeechDispatcher
from .speech_guard import WordFilter
from .game_timeline import GameTimeline
from .game_now import GameSideLog
from .stats import StreamerStats
from .talk.deck import TopicDeck
from .talk.profile import PersonaProfile, load_persona_profile
from .talk.workbench import TalkWorkbench
from .timeline import StreamerTimeline
from .tools.memory_correct import MemoryCorrectionToolProvider
from .tools.reply_tool import ReplyToolProvider
from .tools.working_note import WorkingNoteStore
from .command.router import CommandRouter
from .config import StreamerConfig
from .event_log_reader import EventLogFileReader

if TYPE_CHECKING:
    from src.modules.subtitle import SubtitleService
    from src.modules.tts import TTSProvider

from .round_context import (
    _PROFILE_PLANNER,
    _PROFILE_REPLYER,
    _REMINDER_QUEUE_MAX,
)
from .agent_lifecycle import StreamerLifecycleMixin
from .decision_loop import StreamerDecisionLoopMixin
from .enter_welcome import _GAME_LEAD_ENTER_WELCOME_DEBOUNCE_MS, StreamerEnterWelcomeMixin
from .game_events import StreamerGameEventsMixin
from .lead_mode import StreamerLeadModeMixin
from .message_intake import StreamerMessageIntakeMixin
from .public_facade import StreamerPublicFacadeMixin
from .session_events import _STREAM_END_SETTLE_WAIT_MS, StreamerSessionEventsMixin
from .talk_mode import StreamerTalkModeMixin
from .agent_memory import StreamerMemoryMixin
from .tool_registration import StreamerToolRegistrationMixin

__all__ = ["StreamerAgent", "StreamerConfig"]


class StreamerAgent(
    StreamerLifecycleMixin,
    StreamerToolRegistrationMixin,
    StreamerSessionEventsMixin,
    StreamerTalkModeMixin,
    StreamerMemoryMixin,
    StreamerGameEventsMixin,
    StreamerEnterWelcomeMixin,
    StreamerMessageIntakeMixin,
    StreamerDecisionLoopMixin,
    StreamerPublicFacadeMixin,
    StreamerLeadModeMixin,
    BaseAgent,
):
    """主播 Agent：编排 Planner + Replyer + 工具 + 后台任务 + 流程单。

    实现协议六项：
    - 生命周期（start/stop/cleanup）
    - 工具提供：reply（streamer_reply，经 ToolRegistry 注册 + 名单 ["streamer"]）；
      rundown_control 由 rundown 注册项声明（provider="rundown"）。
      should_speak_proactively / parse_command 是代码直连的内部件，不是工具。
    - 事件上报：emit（rundown.changed / planner.decision 等）；订阅 room.message.*
    - 状态读写：内部 RoomState / RundownCoordinator / MessageBuffer
    - 健康：BaseAgent 心跳
    - 元数据：name / description
    """

    # -----元数据（必须覆写）-----
    name = "streamer"
    description = "Streamer Agent - 主播决策 + 表达 + 后台维护"

    # -----事件族声明（可选）-----
    emits_events = (CoreEvents.RUNDOWN_CHANGED,)

    # -----具名协作器接缝（只读访问器，服务测试装配与调用方）-----
    # 三个高集中度内部协作者（流程单协调器 / 发言管线 / 房间状态）经构造参数注入、
    # 经下列只读属性访问；调用方与测试不再直取 agent._rundown_coord / agent._speech /
    # agent._room_state 私有字段。它们仍是 Agent 内部件（不进工具表、无 ToolSpec）。

    @property
    def rundown_coordinator(self) -> RundownCoordinator:
        """流程单协调器（备忘录 + 闹钟的推进粘合层）。"""
        return self._rundown_coord

    @property
    def speech(self) -> SpeechDispatcher:
        """发言管线分发器（台词 → TTS / 字幕）。"""
        return self._speech

    @property
    def room_state(self) -> RoomState:
        """房间态势（纯规则滑动窗口）。"""
        return self._room_state

    def __init__(
        self,
        config: StreamerConfig,
        *,
        llm_manager: Any,
        prompt_manager: Any,
        event_bus: Optional[EventBus] = None,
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
        memory_cue_log_repo: Optional[Any] = None,
        game_player_repo: Optional[Any] = None,
        social_fact_repo: Optional[Any] = None,
        work_docs_repo: Optional[Any] = None,
        talk_card_repo: Optional[Any] = None,
        embedding_setup: Optional[EmbeddingSetup] = None,
        event_repo: Optional[Any] = None,
        privacy_service: Optional[Any] = None,
        context_assembler_config: Optional[Any] = None,
        speech_config: Optional[Dict[str, Any]] = None,
        tts_engine: Optional["TTSProvider"] = None,
        subtitle_service: Optional["SubtitleService"] = None,
        session_manager: Optional[Any] = None,
        thinking_sink: Optional[Any] = None,
        task_records: Optional[Any] = None,
        stall_auto_cancel_alerts: int = 3,
        stream_recorder: Optional[Any] = None,
        planner: Optional[Planner] = None,
        replyer: Optional[Any] = None,
        round_executor: Optional[DecisionRoundExecutor] = None,
        reply_provider: Optional[ReplyToolProvider] = None,
        session_scope: Optional[SessionScope] = None,
        mouth: Optional[Mouth] = None,
        memory_cues: Optional[MemoryCueProvider] = None,
        lead_coordinator: Optional[LeadCoordinator] = None,
        maigo_bridge: Optional[Any] = None,
        events_dir: Optional[Path] = None,
        settle_wait_ms: int = _STREAM_END_SETTLE_WAIT_MS,
        enter_welcome_debounce_ms: int = _GAME_LEAD_ENTER_WELCOME_DEBOUNCE_MS,
        enter_welcome_wait: Optional[Callable[[int], Awaitable[None]]] = None,
        clock: Callable[[], int] = now_ms,
        rundown_coordinator: Optional[RundownCoordinator] = None,
        speech: Optional[SpeechDispatcher] = None,
        room_state: Optional[RoomState] = None,
    ) -> None:
        """初始化主播 Agent。

        Args:
            config: ``StreamerConfig`` 实例
            llm_manager: ``LLMManager`` 实例
            prompt_manager: ``PromptManager`` 实例
            event_bus: 可选 ``EventBus``（Agent 通过它订阅 room.message.* / emit rundown.changed 等）
            tool_registry: 可选 ``ToolRegistry``（Agent 把自己的工具注册进去；
                VTS 表情工具仍走该 registry，TTS 不再走；
                Planner/Replyer 也从它读取 game 工具清单做动作选择）
            rundown_repo: 可选 ``RundownRepo``（流程单库；配置 rundown_id 时启动读取）
            rundown_instance_repo: 可选 ``RundownInstanceRepo``（实例快照仓储）。
                ``None`` 时崩溃恢复与实例直写持久化整体跳过（保持可测试性）
            rundown_transition_repo: 可选 ``RundownTransitionRepo``（变更事实仓储）。
                ``None`` 时变更不落行（保持可测试性）
            chat_repo: 可选 ``ChatRepo``（live_chat 会话历史读取，reply tool 历史源）
            sessions_repo: 可选 ``SessionRepo``（live_sessions 实时状态，转交后台维护器）
            topic_repo: 可选 ``TopicRepo``（摘要/话题快照落地，转交后台维护器）
            viewer_repo: 可选 ``ViewerRepo``（观众统计仓储）——Planner 画像注入
                时经它实时取观众昵称、观众画像按互动量筛候选、工具按昵称反查；
                None 时注入行回退 platform/user_id、画像不更新
            memory_index_repo: 可选 ``MemoryIndexRepo``（记忆检索的派生索引）——注入时后台
                索引任务把档案行、承诺、台词、游戏事件补进全文与向量索引；None 时不补算
            embedding_setup: 可选嵌入服务装配结果；None 或没配嵌入模型时索引只补全文
            game_player_repo: 可选 ``GamePlayerRepo``（游戏里的人）——玩家在游戏里开口或冲她做动作时，
                推一张"这位是谁、和你有过什么"的玩家线索；下播整理按它核对对玩家的承诺。缺失时没有玩家线索，
                对玩家的承诺也认不出。
            social_fact_repo: 可选 ``SocialFactRepo``（游戏社交事实）——注入时注册 ``streamer_social_fact``
                工具、参考段常驻【游戏社交事实】、回忆工具多查这一类；缺失时三处都没有。
            memory_cue_log_repo: 可选 ``MemoryCueLogRepo``（线索推送记录）——被动想起每推一条线索记一行，
                复盘面板读；None 时只记日志
            event_repo: 可选 ``EventRepo``（游戏事件）——场次档案的游戏进展原料；
                None 时回顾少这一类原料
            context_assembler_config: 可选上下文组装器配置（[agents.streamer.context] 子段；
                控制 Planner 组装路径开关；None 时 Planner 走内置默认）
            speech_config: 可选发言管线配置（来自核心 ``[tts]`` 段）。
                形态::

                    {
                        "enabled": bool,  # 是否启用 TTS 下游管线
                        "max_queue": int,  # 队列容量（默认 6）
                        "render_timeout_ms": int,  # 单 utterance 超时（默认 60000）
                        "wait_playback": bool,  # 发言等上一句播完（默认 True）
                        "wait_playback_timeout_ms": int,  # 等播排空上限（默认 60000，0 不限时）
                    }

                ``None`` 或 ``enabled=False`` 时发言管线整体关闭（决策循环
                行为与改造前完全一致）。
            tts_engine: 可选 TTS 引擎 Provider 实例（须满足
                ``src.modules.tts.TTSProvider`` 结构契约，由
                ``src.modules.tts.build_tts_infrastructure`` 在装配期
                构造并通过 ``isinstance`` 校验后注入）。``None`` 或
                ``speech_config.enabled=False`` 时发言管线整体关闭。
                引擎实例直接持有，由编排队列调用其
                ``handle_speech(text, utterance_id)``，不再经 ``ToolRegistry``。
            subtitle_service: 可选字幕服务实例（须满足
                ``src.modules.subtitle.SubtitleService`` 结构契约），
                装配期由字幕基建工厂构造后注入；``None`` 时发言管线
                跳过字幕显示，与 TTS 关闭正交——字幕关闭不影响业务事件
                与 TTS 入队，仅关闭视觉字幕渲染通道。
            session_manager: 可选 ``LiveSessionManager``（场次唯一事实源）。
                后台心跳按其解析的当前场次主键写 live_sessions 实时状态；
                ``None`` 时心跳降级跳过（场次归属由管理器负责，Agent 不自建）。
            thinking_sink: 可选思考流旁路出口（``ThinkingStreamSink`` 结构契约，
                dashboard 侧 hub 实现）。``None`` 或配置关闭时思考流
                整体短路——决策循环行为与无旁路完全一致。
            task_records: 可选任务记录表（``TaskRecords``，异步任务基建）。
                ``None`` 时委派渲染不带机器记录状态（planner 只显示 LLM 交付语）。
            stream_recorder: 可选 ``StorageRecorder``（记录器）。注入时它把下播清理交给本
                Agent 托管：等道别轮落库、队尾台词播完、本场整理跑完，再由本 Agent
                调它执行到期清理与清空遮名。``None`` 时记录器按自己的时机清理，
                行为与注入前一致。
            planner: 可选 ``Planner`` 替身（规划器）。``None`` 时按配置内建；
                注入时决策轮执行器与 Agent 共用同一实例（测试替 LLM/规划器
                写测试的注入面，不必穿透内部组装链）。
            round_executor: 可选 ``DecisionRoundExecutor`` 替身（决策执行半）。
                ``None`` 时按内建依赖装配；注入时整只替换（``execute`` 即
                测试可见的全部契约）。
            reply_provider: 可选 ``ReplyToolProvider`` 替身（reply 工具提供者）。
                ``None`` 时启动期照常构造；注入时启动注册复用同一实例不重建。
            session_scope: 可选 ``SessionScope`` 替身（场次作用域）。``None`` 时
                按内建依赖装配；注入时时间线/记忆表等以替身自带为准。
            mouth: 可选 ``Mouth`` 替身（即时反应）。``None`` 且配置关闭时不构造；
                注入时忽略配置直接使用替身。
            memory_cues: 可选 ``MemoryCueProvider`` 替身（线索推送）。``None`` 时有承诺与对话仓储
                就按内建依赖装配；注入时直接使用替身。
            rundown_coordinator: 可选 ``RundownCoordinator`` 替身（流程单协调器）。``None`` 时
                按内建依赖装配；注入时直接使用替身（须支持协调器的既有接缝，
                含 ``set_remaining_beats_provider``）。经只读属性
                ``rundown_coordinator`` 对外可见。
            speech: 可选 ``SpeechDispatcher`` 替身（发言管线）。``None`` 时按配置内建；
                注入时直接使用替身（须支持 Agent 侧的监听接线接口）。经只读属性
                ``speech`` 对外可见。
            room_state: 可选 ``RoomState`` 替身（房间状态）。``None`` 时内建；注入时
                直接使用替身。经只读属性 ``room_state`` 对外可见。
        """
        super().__init__(event_bus=event_bus)
        self.typed_config = config
        self._clock: Callable[[], int] = clock
        self._settle_wait_ms: int = max(0, int(settle_wait_ms))
        self._llm = llm_manager
        # LLMManager 先于事件总线由组合根构造，挂载点在 Agent 侧：总线到手后
        # 递给它，"全部模型失败"才能旁路发布 core.error 告警（幂等，不覆盖已有总线）
        if llm_manager is not None and event_bus is not None:
            llm_manager.attach_event_bus(event_bus)
        self._prompt = prompt_manager
        self._event_bus = event_bus
        self._tool_registry = tool_registry
        # 动态主从协调器（可选；由组合根注入，未注入时保持传统主播常驻主控行为）
        self._lead_coordinator: Optional[LeadCoordinator] = lead_coordinator
        # MaiGO 跨端记忆交换桥（可选；未注入或关闭时保持原有单机记忆链路）
        self._maigo_bridge: Optional[Any] = maigo_bridge
        self._lead_hooks_bound: bool = False
        self._live_start_in_progress: bool = False
        self._spoken_echo_registered: bool = False
        # 实况解说串行锁与同轮/短间隔防抖锚点（避免短时间内两笔解说同时调 Replyer 撞词）
        self._commentary_lock = asyncio.Lock()
        self._last_commentary_round_id: str = ""
        self._last_commentary_utterance_id: str = ""
        self._last_commentary_summary: str = ""
        self._last_commentary_spoken_ms: Optional[int] = None
        self._last_commentary_anchor: Optional[RoundCommentaryAnchor] = None
        # 同轮去重代际号：每次释放同轮锚点（死亡转折、未送达、切主控、重置）单调递增，
        # 用于阻断在途解说（generate / dispatch / remember_round 挂起期间）事后锁死轮次
        self._commentary_dedup_epoch: int = 0
        # 死亡时间线代际号与最近死亡时刻：收到角色死亡事件时递增并记时刻，
        # 用于拦截生成于死前、尚未完成润色/出口的普通实况解说，杜绝死后时间倒流播报死前险情
        self._death_epoch: int = 0
        self._last_death_ms: int = 0
        # 最近受击/战斗/急救/死亡危急态时刻与来源：供进房欢迎在 30 秒危急窗内自动切为极简纯打招呼
        self._last_body_danger_ms: int = 0
        self._last_body_danger_reason: str = ""
        # 记录近期未实际完播（dropped / failed）的 utterance_id，防止同步或在途抢跑导致刚丢弃的解说仍锁定同轮去重
        self._undelivered_utterance_ids: deque[str] = deque(maxlen=16)
        # 零 I/O 当前游戏活动只读快照（记录最近一条非报错游戏进展或实况解说摘要及时间，供轻量进房欢迎对齐当下活动）
        self._latest_game_activity_summary: str = ""
        self._latest_game_activity_ms: int = 0
        # 游戏主控态独立轻量进房欢迎通道（短合并窗防抖 + 串行生成锁 + 待迎队列 + 在途任务）
        self._enter_welcome_debounce_ms: int = max(0, int(enter_welcome_debounce_ms))
        self._enter_welcome_wait: Optional[Callable[[int], Awaitable[None]]] = enter_welcome_wait
        self._enter_welcome_lock = asyncio.Lock()
        self._enter_welcome_task: Optional[asyncio.Task[None]] = None
        self._pending_enter_welcomes: List[Tuple[str, str]] = []
        # 进入游戏主控态的时刻（未开口前的冷场兜底/静默提醒基线）、静默提醒冷却时刻与周期切权防抖时刻
        self._game_lead_entered_ms: Optional[int] = None
        self._last_silence_nudge_ms: Optional[int] = None
        self._last_lead_sync_attempt_ms: int = 0
        self._last_recorded_handover_summary: str = ""
        # 任务记录表引用：委派渲染的机器状态从这里查询（None 时 planner 降级只看交付语）
        self._task_records = task_records
        # 记录器（可选）：注入时接管下播清理时序（见 _finish_stream_end）
        self._stream_recorder = stream_recorder
        # 本场游戏活动：游戏名 → 最后一次事件时刻，以及本场出现过事件的游戏。
        # 游戏承诺线索只认"正在玩"（见 _playing_games），下播整理取"本场玩过"（见 _session_game_names）
        self._game_activity_ms: Dict[str, int] = {}
        self._session_games: set[str] = set()
        # 分存档的游戏眼下所在的存档（每个决策回合回合开始前从工具侧拉一次），与每个游戏上一次
        # 认出的存档：记忆摘要、记忆线索、回忆按前者分存档；换存档按后者认（中间回过主菜单也认得出）
        self._current_saves: Dict[str, GameSave] = {}
        self._known_saves: Dict[str, GameSave] = {}
        # 仓储注入（组合根按需分发；None 时对应能力降级。流程单三仓储由
        # RundownCoordinator 直接收取，不在 Agent 身上落字段；聊天仓储进
        # SessionScope 作只读事实源）
        self._session_manager = session_manager
        # 思考流旁路出口（可选；只读观察者专用，不进 EventBus 不落库）
        self._thinking_sink = thinking_sink
        # 观众统计仓储（Planner 注入画像时实时取昵称用；None 时回退 platform/user_id）
        self._viewer_repo = viewer_repo
        # 场次表：下播整理按场次主键取台词与状态
        self._sessions_repo = sessions_repo
        # 开播【上次收尾】注入闸门：新开场置位，头两窗或本场第一件委派受理后自动收闸
        self._opening_wrapup_active: bool = False
        self._opening_wrapup_windows: int = 0
        # 聊天仓储：开播日志统计"上一场播出了几句台词"用（None 时日志省略句数）
        self._chat_repo = chat_repo
        # 付费史标注器：查本批观众在付费三表有无记录（观众仓储 + 聊天仓储都在才装）
        self._paid_viewer_lookup = (
            PaidViewerLookup(viewer_repo=viewer_repo, chat_repo=chat_repo)
            if viewer_repo is not None and chat_repo is not None
            else None
        )
        # 记忆两仓储（承诺表 + 场次档案）：下播整理写入，记忆摘要/记忆线索/回忆工具读取
        self._commitments_repo = commitments_repo
        self._archive_repo = archive_repo
        self._game_player_repo = game_player_repo
        # 场内记忆更正仓储：从已有 SQLite 记忆仓储同库派生，供场内更正工具、运营常驻提醒与记忆摘要渲染共用
        _correction_cm = (
            archive_repo.connection_manager
            if isinstance(archive_repo, BaseRepo)
            else commitments_repo.connection_manager
            if isinstance(commitments_repo, BaseRepo)
            else sessions_repo.connection_manager
            if isinstance(sessions_repo, BaseRepo)
            else None
        )
        self._memory_correction_repo: Optional[MemoryCorrectionRepo] = (
            MemoryCorrectionRepo(_correction_cm)
            if _correction_cm is not None and (archive_repo is not None or commitments_repo is not None)
            else None
        )
        # 待落库的本场运营常驻提醒（receive_prompt 同步入口入队，下一窗重渲记忆摘要前异步落进 memory_corrections）
        self._pending_operator_notes: deque[str] = deque()
        # 游戏社交事实：场内工具登记、参考段每批现读、回忆工具查（None 时三处都关）
        self._social_fact_repo = social_fact_repo
        # 社交事实读取失败的正式告警只发一次（每进程一条 core.error），后续失败仅记日志
        self._social_facts_alert_emitted = False
        self._event_repo = event_repo
        self._work_docs_repo = work_docs_repo
        # 隐私服务：线索推送要按配置的短语表判定"忘了我"与撤回（缺失时不出遗忘回执）
        self._privacy_service = privacy_service
        self._logger = get_logger("StreamerAgent")
        # 主播记忆整理的后台任务（启动补写整理、收播整理），强引用防 GC 中途回收。
        # 每个都含好几次 LLM 调用、可能跑几十秒，停止时直接取消不等：没做完的
        # 整理由下次启动的补写补完（流程单落库这类短写入归协调器，停止时等它做完）
        self._memory_tasks: set[asyncio.Task[Any]] = set()

        # ===== 内部子组件 =====
        # 弹幕聚合缓冲 + 强制触发判定
        self._buffer = MessageBuffer(
            batch_window_ms=config.batch.batch_window_ms,
            batch_max_size=config.batch.batch_max_size,
            enable_idle_compensation=config.batch.enable_idle_compensation,
            batch_max_wait_ms=config.batch.batch_max_wait_ms,
            quiet_window_ms=config.batch.danmaku_quiet_window_ms,
        )
        # 强制触发判定就是一次集合归属判定（消息类型 ∈ 强制名单），直接持有
        # 名单内联判定，不再为它单设类
        self._force_message_types = frozenset(config.force.force_message_types)
        # 房间态势（纯规则滑动窗口）与本场口头流水（区分即时反应与决策出口，出声前核对与事实快照共用）
        self._room_state = room_state or RoomState()
        self._spoken_log = SpokenLog()

        # 流程单（Rundown）子系统：备忘录 + 闹钟（推进权归 Agent）。
        # 状态机与仓储/总线/场次解析的粘合收拢在协调器内（依赖全构造注入，
        # 环节变更经回调置位宿主的 proactive pending）
        self._rundown_coord = rundown_coordinator or RundownCoordinator(
            config=config,
            rundown_repo=rundown_repo,
            rundown_instance_repo=rundown_instance_repo,
            rundown_transition_repo=rundown_transition_repo,
            session_manager=session_manager,
            event_bus=event_bus,
            logger=self._logger,
            notify_proactive=self._on_rundown_changed_proactive,
            clock=self._clock,
            can_mutate=self._can_mutate_rundown,
        )

        # 杂谈与自我表达三件内部件（均不进工具表，仅 talk_draw_cards 在启动期注册工具）：
        # 1) 结构化人物设定档案：本地 Markdown/TOML 解析，未配置或缺失时为 None
        self._persona_profile: Optional[PersonaProfile] = load_persona_profile(
            config.persona.profile_file,
            active_outfit=config.persona.active_outfit,
        )
        # 2) 话头工作台：跟踪当前环节提纲要点进度与被打断尾句，并给流程单防早退护栏供数
        self._talk_workbench = TalkWorkbench()
        self._rundown_coord.set_remaining_beats_provider(self._talk_workbench.remaining_beats)
        # 3) 自备话题匣：有本地话题卡仓储或跨端同步注入时按场次挑未用卡片预摆或供主动抽卡
        has_topic_source = talk_card_repo is not None or (
            self._maigo_bridge is not None and bool(getattr(self._maigo_bridge, "inject_topic_cards", False))
        )
        self._topic_deck: Optional[TopicDeck] = (
            TopicDeck(
                talk_card_repo,
                session_id_fn=self._current_session_pk,
                clock=self._clock,
                extra_cards_provider=(self._maigo_bridge.virtual_cards if self._maigo_bridge is not None else None),
                on_extra_card_used=(self._maigo_bridge.mark_card_used if self._maigo_bridge is not None else None),
            )
            if has_topic_source
            else None
        )

        # 主动发言触发器（纯规则组件，Agent 内部件；先于 Planner 构造供冷场死锁判定查询）
        self._proactive_trigger = ProactiveTrigger(
            config.proactive,
            game_lead_idle_fallback_ms=config.game_lead_idle_fallback_ms,
        )
        # 单槽跨轮工作便签（进程内内存态，带自然过期与场次清空；只记等待意图与下一步打算）
        self._working_note = WorkingNoteStore(clock=self._clock)

        # Planner（规划器，Agent 内部件——非工具）；测试可注入替身
        if planner is not None:
            self._planner = planner
        else:
            # Planner 运行环境：迟绑定依赖在构造期一次性注入（reply Provider 依赖
            # start 期才构造，经工厂化解生命周期错位）；live_frame 关闭时画面依赖缺席
            planner_env = PlannerEnv(
                reply_provider_factory=lambda: self._reply_provider,
                wrapup_active_provider=self._is_wrapup_in_progress,
                elapsed_live_provider=self._rundown_coord.get_elapsed_live_ms,
                brief_provider=lambda: self._memory_brief_text,
                brief_ids_provider=lambda: self._memory_brief_ids,
                brief_archive_ids_provider=lambda: self._memory_brief_archive_ids,
                used_archive_ids_provider=lambda: self._memory_used_archive_ids,
                commitment_lookup=self._lookup_commitment,
                archive_lookup=self._lookup_archive_line,
                memory_cues_provider=self._collect_memory_cues,
                open_games_provider=self._playing_games,
                action_recorder=self._record_delegation,
                delegation_status_provider=self._delegation_machine_status if task_records is not None else None,
                delegation_boards_provider=(lambda: read_boards(self._task_records))
                if task_records is not None
                else None,
                game_now_provider=self._game_now,
                # 付费史标注：查本批观众在付费三表有无记录，给规划器的消息行加「（付费观众）」
                paid_identities_provider=self._paid_viewer_lookup.paid_identities
                if self._paid_viewer_lookup is not None
                else None,
                # 游戏社交事实：每批从库现读，参考段常驻【游戏社交事实】
                social_facts_provider=self._load_social_facts if social_fact_repo is not None else None,
                # 同一批的场次定位：行尾标"隔几场记的"，压住把旧场事实当现时对话叙述的虚构
                social_facts_session_provider=self._social_facts_session if social_fact_repo is not None else None,
                # 开播【上次收尾】：头两窗或第一件委派受理前从确定性记录拼装上一场收工实况
                opening_wrapup_provider=self._consume_opening_wrapup if sessions_repo is not None else None,
                # 即时反应与决策双向核对：回复器可见实时口头流水，出声前核对本轮即时反应说的话并在矛盾时补最新现场
                recent_speeches_provider=self._spoken_log.recent_texts,
                mouth_reconciler=self._reconcile_with_mouth,
                fresh_context_since=self._fresh_context_since_open,
                clock=self._clock,
                # 说话档位、话头工作台、自备话题匣与主动沉默状态
                speech_mode_provider=self._current_speech_mode,
                talk_workbench_provider=self._render_talk_workbench_for_window,
                talk_cards_provider=self._refresh_talk_cards_for_window if self._topic_deck is not None else None,
                proactive_silent_provider=lambda: self._proactive_trigger.has_silent_cooldown,
                working_note_provider=self._working_note.render,
                game_lead_agent_provider=self._active_game_lead_agent,
            )
            if config.live_frame.enabled:
                planner_env = dataclasses.replace(
                    planner_env,
                    frame_provider=self._latest_live_frame,
                    frame_stale_warn_ms=config.live_frame.stale_warn_ms,
                )
            # 行为准则（behavior_style）只读包内配置权威 config.persona（规划器通道）
            _behavior_style = config.persona.behavior_style or ""
            # context 组装器路径开关——直接读包内权威
            _context_enabled = config.context.enabled
            self._planner = Planner(
                config=PlannerConfig(
                    planner_max_steps=config.planner_max_steps,
                    planner_recent_intents_max=config.planner_recent_intents_max,
                    planner_recent_relays_max=config.planner_recent_relays_max,
                    reference_tools=list(config.reference_tools),
                    # 冷场提示复用主动发言的冷场阈值：同一个"多久算冷"只配一处
                    cold_silence_ms=config.proactive.cold_timeout_ms,
                ),
                llm_service=llm_manager,
                prompt_service=prompt_manager,
                room_state=self._room_state,
                tool_registry=tool_registry,
                viewer_repo=viewer_repo,
                context_enabled=bool(_context_enabled),
                behavior_style=_behavior_style,
                # 房管也要知道她是谁：挑话题、在回复指引里定她的态度都以人设为准；措辞风格仍只给回复器
                bot_name=config.persona.bot_name,
                personality=config.persona.personality,
                # 边界栏三条通路同源：房管替她拿主意时也不答应线下见面、改称呼这类事
                boundaries=config.persona.boundaries,
                inside_jokes=config.persona.inside_jokes,
                persona_profile=self._persona_profile.render_for_planner() if self._persona_profile is not None else "",
                env=planner_env,
            )

        # 敏感词过滤器（输出净化；None 表示不启用）
        wf = config.word_filter
        self._word_filter = WordFilter(
            words=wf.words if wf.enabled else None,
            replacement=wf.replacement,
            case_sensitive=wf.case_sensitive,
            drop_on_match=wf.drop_on_match,
            enabled=wf.enabled,
        )

        # Replyer（回复器，Agent 内部件——非工具；测试可构造注入替身）
        # 人设三件套从包内配置权威 config.persona 单点构建、构造期注入
        # （behavior_style 不进回复器——只走 Planner 决策通道）
        if replyer is not None:
            self._replyer = replyer
        else:
            self._replyer = Replyer(
                config={
                    "bot_name": config.persona.bot_name,
                    "personality": config.persona.personality,
                    "style_constraints": config.persona.style_constraints,
                    # 人设块的口吻示例与边界栏：系统提示词以人设为主，后半场说话仍像她
                    "voice_examples": config.persona.voice_examples,
                    "boundaries": config.persona.boundaries,
                    "persona_profile": (
                        self._persona_profile.render_for_replyer() if self._persona_profile is not None else ""
                    ),
                    # 表达出口的台词长度预算：边玩边说与杂谈两档，超出先重说仍超按完整句截短
                    "speech_max_chars": config.speech_max_chars,
                    "talk_speech_max_chars": config.talk_speech_max_chars,
                    "has_game": self._has_enabled_game,
                    # 回复器只带最近几条原文（0 = 回退到整份历史）
                    "history_items": config.replyer_history_items,
                },
                llm_service=llm_manager,
                prompt_service=prompt_manager,
                word_filter=self._word_filter,
            )

        # 后台维护器（双任务：轻循环 + 压缩 worker）——读包内权威配置
        self._background = BackgroundMaintainer(
            config.background,
            room_state=self._room_state,
            llm_service=llm_manager,
            sessions_repo=sessions_repo,  # live_sessions 实时状态落库（按 session_manager 解析的当前场次）
            chat_repo=chat_repo,  # 话题摘要读 live_chat 最近观众行
            session_manager=session_manager,  # 场次归属解析（None 时心跳降级跳过）
            event_bus=event_bus,
            topic_repo=topic_repo,  # 摘要落地：timeline_summary + topics 快照
            prompt_manager=self._prompt,  # 摘要/画像系统提示词渲染（复用 Agent 持有的 PromptManager）
        )

        # 后台任务登记处：进程级单例（下播整理与记忆索引补算共用一个面板数据源）。
        # 没装配事件总线就发不出变更事件，登记口保持 None——整理与补算照常跑，
        # 只是底栏任务面板看不见；已装配过则复用既有实例（查询端点读同一个单例）
        if event_bus is not None:
            task_registry = get_task_registry() or setup_task_registry(event_bus)
        else:
            # 总线都没装：注册不发事件也没有面板意义，登记口为 None
            task_registry = get_task_registry()

        # 下播整理：每场正式直播结束后把承诺与场次档案写进记忆表（记忆表唯一写入入口）。
        # 四个仓储或模型任一缺失就整体关闭，记忆表保持为空
        self._settler: Optional[SessionSettler] = None
        if (
            commitments_repo is not None
            and archive_repo is not None
            and sessions_repo is not None
            and chat_repo is not None
        ):
            self._settler = SessionSettler(
                sessions_repo=sessions_repo,
                chat_repo=chat_repo,
                commitments_repo=commitments_repo,
                event_repo=event_repo,
                # 滚动档案快照：整理时对上一份快照逐行挑留、去掉或替换，只引用原行
                archive_repo=archive_repo,
                llm_service=llm_manager,
                prompt_manager=prompt_manager,
                # 「她能做的事」是能力清单：启用的游戏 Agent 名，不含形象等非游戏工具清单
                game_names_provider=self._enabled_game_names,
                # 旧场次现拼基底时数"时长够的场次"，与记忆摘要的"上一场"同一个下限
                min_session_ms=self.typed_config.memory_brief_min_session_ms,
                # 游戏里的人：对玩家的承诺按台词记下的回应对象、游戏公屏点名与紧接着回话核对
                game_player_repo=game_player_repo,
                # 唠叨指标里记忆线索那几项：推了几张、用上几张、只由她自己的台词触发的几张
                cue_log_repo=memory_cue_log_repo,
                # 第四次调用：更新游戏社交事实（没接仓储时不跑）
                social_fact_repo=social_fact_repo,
                viewer_repo=viewer_repo,
                # 后台任务面板：整理全程（取料/第 N 笔模型调用/写库）在这里可见
                task_registry=task_registry,
            )

        # 场次概览：下播后给这一场写一段"发生了什么"（给人看，不进记忆）。
        # 与整理是两回事：概览只写 live_sessions.overview 一列，仓储/模型/提示词
        # 任一缺失就整体关闭，场次行照旧没有概览。
        self._overview_writer: Optional[SessionOverviewWriter] = None
        if (
            sessions_repo is not None
            and topic_repo is not None
            and llm_manager is not None
            and prompt_manager is not None
        ):
            self._overview_writer = SessionOverviewWriter(
                sessions_repo=sessions_repo,
                topic_repo=topic_repo,
                event_repo=event_repo,
                llm_service=llm_manager,
                prompt_manager=prompt_manager,
                task_registry=task_registry,
            )

        # 开播【上次收尾】读取器：场次仓储在才装配；其余仓储缺省只省掉对应收尾项
        self._last_wrapup_reader: Optional[LastWrapupReader] = None
        if sessions_repo is not None:
            self._last_wrapup_reader = LastWrapupReader(
                sessions_repo=sessions_repo,
                chat_repo=chat_repo,
                event_repo=event_repo,
                commitments_repo=commitments_repo,
            )

        # 记忆检索索引：后台补算全文（必开）与向量（配置了嵌入服务才开）；整理写完时叫醒补一轮。
        # 混合检索与它共用同一个仓储和嵌入客户端，回忆工具（以后还有被动想起）都走它
        # 线索推送记录：被动想起推出去的每条线索、用上的时刻（交给线索推送写）
        self._memory_cue_log_repo = memory_cue_log_repo
        self._memory_indexer: Optional[MemoryIndexer] = None
        self._memory_search: Optional[MemorySearch] = None
        if memory_index_repo is not None:
            setup = embedding_setup or EmbeddingSetup(client=None, note="语义检索没开：没有装配嵌入服务")
            self._memory_indexer = MemoryIndexer(
                repo=memory_index_repo,
                embedding=setup.client,
                embedding_note=setup.note,
                # 缺行总数超过门槛的补算（启动补算/换嵌入模型）登记进后台任务面板
                task_registry=task_registry,
            )
            self._memory_search = MemorySearch(repo=memory_index_repo, embedding=setup.client)

        # 记忆摘要：按"上一场的档案 + 不针对人的未了结承诺"渲染，每回合按表快照重渲
        self._memory_brief_text: str = ""
        self._memory_brief_ids: tuple[int, ...] = ()
        # 记忆摘要里标着编号的档案行（点名档案行的合法名单之一）
        self._memory_brief_archive_ids: tuple[int, ...] = ()
        # 本场已点名提过的档案行（随记忆摘要每回合重算）：Planner 拦住没人问起时的复提
        self._memory_used_archive_ids: tuple[int, ...] = ()
        # 最近一次渲染记忆摘要所用的说话模式（gameplay / zatsudan）：流程单切环节改变了模式时立即触发重渲
        self._memory_brief_speaking_mode: str = ""
        # 线索推送：每批按弹幕与开着的游戏算"这一批想起来的事"；状态只活在本场
        self._memory_cues: Optional[MemoryCueProvider] = memory_cues
        if memory_cues is None and commitments_repo is not None and chat_repo is not None:
            cross_lookup = (
                self._maigo_bridge.lookup_person_cue
                if self._maigo_bridge is not None and bool(getattr(self._maigo_bridge, "inject_person_cues", False))
                else None
            )
            self._memory_cues = MemoryCueProvider(
                commitments_repo=commitments_repo,
                chat_repo=chat_repo,
                viewer_repo=viewer_repo,
                privacy_service=privacy_service,
                current_session_provider=self._current_session_pk,
                previous_session_provider=self._previous_session_id,
                archive_repo=archive_repo,
                cue_log_repo=memory_cue_log_repo,
                game_player_repo=game_player_repo,
                correction_repo=self._memory_correction_repo,
                social_fact_repo=social_fact_repo,
                cross_channel_person_lookup=cross_lookup,
                inside_jokes=config.persona.inside_jokes,
                passive_enabled=self.typed_config.memory_passive_recall_enabled,
                search=self._memory_search,
                vector_enabled=self.typed_config.memory_passive_recall_vector_enabled,
                min_session_ms=self.typed_config.memory_brief_min_session_ms,
            )
        # 回忆工具：她说过的话、档案行、不针对具体人的承诺、当前存档工作笔记、本场观众弹幕
        self._memory_recall: Optional[MemoryRecallService] = None
        if commitments_repo is not None and chat_repo is not None and archive_repo is not None:
            self._memory_recall = MemoryRecallService(
                chat_repo=chat_repo,
                commitments_repo=commitments_repo,
                archive_repo=archive_repo,
                privacy_service=privacy_service,
                viewer_repo=viewer_repo,
                current_session_provider=self._current_session_pk,
                event_repo=event_repo,
                saves_provider=self._current_saves_snapshot,
                search=self._memory_search,
                social_fact_repo=social_fact_repo,
                work_docs_repo=work_docs_repo,
                short_term_recall=self._query_active_short_term_recall if self._lead_coordinator is not None else None,
                cross_branch_recall=self._query_cross_branch_recall if self._maigo_bridge is not None else None,
            )
        # 后台 flush 循环（Agent 主循环）
        self._flush_task: Optional[asyncio.Task] = None
        self._flush_lock = asyncio.Lock()
        self._running = False
        # 递话/外部触发到达即唤醒位：receive_prompt 与 trigger_external_proactive
        # 置位，flush 循环的等待立即醒来评估递话——递话不必陪弹幕批次等完整个 tick
        self._flush_kick = asyncio.Event()
        # 放行限速等待期间的新输入中断版本号与唤醒事件：弹幕、玩家游戏公屏或游戏急事到达即递增并置位，
        # 让正在等待放行的自主独白立刻中止等待、撤回过时台词并释放锁。
        self._fresh_input_version: int = 0
        self._pace_wakeup = asyncio.Event()

        # 场次进行位：live.started 置位 / live.ended 复位。主动发言的业务边界
        # = 场次——没开播只回弹幕不主动开题，开场白（rundown opening）等开播
        self._live_active: bool = False
        # 直播中临时维护位：live.maintenance.started/ended 置位与复位。维护期间
        # 暂停决策与即时反应（观众弹幕仍由落库链路留档，但不进待回复缓冲），
        # 维护结束再触发一轮恢复发言。
        self._maintenance_active: bool = False
        # 开播计数：每收到一次 live.started 加一。下播回调要等道别那一轮跑完（等模型好几秒）
        # 才清场，这期间若已开了新场次，新场次的开播回调已经清过一次场、对话与备忘录都归
        # 新场次了；下播回调比对道别前后的计数，变了就不再清，免得把新场次刚记下的东西抹掉
        self._session_epoch: int = 0
        # 正在收尾的下播回调数（进回调加一、道别跑完减一）。开播回调据此判断内存里那份
        # 备忘录是开播前写下的（带进新场次），还是上一场还没来得及清掉的（不带）
        self._closings_in_flight: int = 0
        # 一次性主动触发信号（外部点播/流程单环节/游戏待定夺）：状态与
        # 消费纪律一处声明（game/rundown 确认消费、external 读即消费）
        self._proactive_signals = ProactiveSignals()

        # 委派停滞告警的决断兜底：同一委派告警计数，第 N 次仍无决断判自动撤单
        # （N 来自 [tools.tasks].stall_auto_cancel_alerts，经装配透传）
        self._stall_watch = DelegationStallWatch(auto_cancel_alerts=stall_auto_cancel_alerts)

        # 统计（决策循环各分支增量；对外经 get_statistics 导出）
        self._stats = StreamerStats()

        # 本场对话进 LLM 前的只追加投影：超预算时后台按章压成前情提要，两次换章之间
        # 历史前缀逐字不变。Replyer 只截最近几条原文，不再整份消费时间线，所以预算只按
        # Planner 的模型窗口换算；回退开关（replyer_history_items=0）让 Replyer 重新整份
        # 消费，预算随之改回取两个模型中较小的窗口，免得整份历史撑爆回复器
        timeline_profiles = (
            (_PROFILE_PLANNER,) if config.replyer_history_items > 0 else (_PROFILE_PLANNER, _PROFILE_REPLYER)
        )
        self._timeline = StreamerTimeline(
            budget=config.context,
            llm_service=llm_manager,
            prompt_service=self._prompt,
            profiles=timeline_profiles,
            summary_profile=SUMMARY_PROFILE,
        )
        # 场次作用域：这一场记得什么（游戏事件时间线、私聊行、未落库轮、时间线 notes、
        # 本回合批次、上场回顾快照）与决策回合开窗的单一承载。写入动词经 scope.game_timeline
        # 直打时间线接口；落时间线/清场/读历史/补记走 scope 自己的动词（见 session_scope.py）。
        # 测试可注入替身（替身自带时间线时以替身为准）
        self._scope = session_scope or SessionScope(
            game_timeline=GameTimeline(),
            timeline=self._timeline,
            chat=chat_repo,
            session_manager=session_manager,
            logger=self._logger,
        )
        # 运营递话提醒队列（receive_prompt 入队；下个决策回合以【运营提醒】段
        # 注入参考块，读取即取空——送达一次制）。满时拒收，必达不允许静默挤旧。
        self._reminder_queue: deque[str] = deque(maxlen=_REMINDER_QUEUE_MAX)
        # 进程启动时刻（core.startup 到达即更新）：续播重放以它为界划上一进程窗口。
        # 构造时刻兜底——core.startup 在组件装配完成后才发，构造期先按本进程起步记
        self._startup_ms: int = self._clock()
        # 本进程那条 core.startup 的事件 id：落盘记录与订阅者拿到的是同一个 id，
        # 找"上一次启动"时据此排除本进程自己的记录（订阅者并发执行，记录器可能先落盘）
        self._startup_event_id: str = ""
        # 诊断事件流读取器（续播重放递话/玩家聊天的数据源；默认指向项目根 logs/events）
        self._event_log_reader = EventLogFileReader(events_dir if events_dir is not None else Path("logs") / "events")
        # 续播重放的玩家游戏发言（一次性缓冲：续播时装入重启前她可能还没回的那几句，
        # 下个决策轮注入【重启前可能还没回的话】段后取空，不重复）
        self._resume_chat_replay: list[str] = []
        # 游戏那边的流水：游戏 Agent 每步说的最近一句判断、她自己在游戏公屏说的话（【游戏那边此刻】用，场次边界清空）
        self._game_side = GameSideLog()

        # 观众命令接线（最小接线：玩法待扩展）。enabled + 任一映射表非空才激活；
        # 两张映射表（委派指令 / 工具调用）合起来即白名单，限频窗口/次数 config 化。
        # 命令路由是代码直连的内部件，不进 ToolRegistry。
        cmd_cfg = config.command
        self._command_router: Optional[CommandRouter] = None
        if cmd_cfg.enabled and (cmd_cfg.mappings or cmd_cfg.tool_mappings):
            self._command_router = CommandRouter(cmd_cfg, tool_registry, logger=self._logger)

        # 工具 Provider 实例（用于 invoke）；测试可注入替身，启动注册期复用不重建
        self._reply_provider: Optional[ReplyToolProvider] = reply_provider
        # rundown_control 注册 Provider 槽位：持有实例以便主控切换回调刷新动态可见名单
        self._rundown_tool_provider: Optional[RundownControlToolProvider] = None
        # streamer_end_session 注册 Provider 槽位：准备下播状态变更时刷新可见名单
        self._end_session_tool_provider: Optional[EndSessionToolProvider] = None
        # streamer_memory_correct 注册 Provider 槽位：跟随主控权动态开放给当前主控游戏 Agent
        self._memory_correct_tool_provider: Optional[MemoryCorrectionToolProvider] = None
        self._maigo_tool_provider: Optional[Any] = None

        # ===== 发言管线（speech → TTS / 字幕）=====
        # 队列生命周期由 dispatcher 自持（start/stop）；未启用时决策循环
        # 只读 result.success，不消费 result.content。情绪渲染由虚拟形象适配器
        # 订阅 streamer.speech 反射，不在本管线扇出。
        self._speech = speech or SpeechDispatcher(
            event_bus=event_bus,
            subtitle_service=subtitle_service,
            tts_engine=tts_engine,
            speech_config=speech_config,
            logger=self._logger,
        )
        # 杂谈档连播段落被插话打断时，未播出的尾句交给话头工作台记下，下一轮空闲窗由她决定是否补完
        self._speech.bind_interrupted_tail_listener(self._talk_workbench.note_interrupted_tail)
        # 实况解说语音被硬打断（dropped）或合成失败（failed）未实际完播时，精确释放同轮去重锚点
        self._speech.bind_undelivered_listener(self._on_utterance_undelivered)
        # 决策执行器（两阶段决策的执行半；调度半留 Agent）。测试可注入替身，
        # 契约 = ``execute(batch, *, forced, trigger_cause, proactive, closing_session)``；
        # 注入方经 ``set_reminders_provider`` 接上递话取空动词（内建构造路径
        # 走构造参数收取，两者写同一处状态）
        if round_executor is not None:
            round_executor.set_reminders_provider(self._drain_reminders)
            round_executor.set_resume_replay_provider(self._drain_resume_replay)
        self._rounds = round_executor or DecisionRoundExecutor(
            planner=self._planner,
            speech=self._speech,
            event_bus=event_bus,
            room_state=self._room_state,
            proactive_trigger=self._proactive_trigger,
            stats=self._stats,
            thinking_sink=thinking_sink,
            thinking_enabled=bool(getattr(config.thinking_stream, "enabled", True)),
            window_opener=self._scope.open_window,
            rundown_text_provider=self._rundown_coord.build_text,
            reminders_provider=self._drain_reminders,
            resume_replay_provider=self._drain_resume_replay,
            speech_allowed=self._round_session_still_live,
            mouth_reconciler=self._reconcile_with_mouth,
            on_mouth_superseded=self._on_mouth_superseded,
            on_round_spoken=self._on_round_spoken,
            on_round_silent=self._on_round_silent,
            input_version_provider=lambda: self._fresh_input_version,
            pace_wakeup=self._pace_wakeup,
            on_pace_superseded=self._flush_kick.set,
            clock=self._clock,
            logger=self._logger,
        )

        # 即时反应（Agent 内部件，代码直连）：游戏里出事时不经 Planner 当场出一句短反应。
        # 注入替身优先；开关关闭时不构造，关闭与替身缺席路径行为一致（不说话）
        self._mouth: Optional[Mouth] = None
        if mouth is not None:
            self._mouth = mouth
        elif config.mouth.enabled:
            self._mouth = Mouth(
                config.mouth,
                llm_service=llm_manager,
                prompt_service=prompt_manager,
                speech=self._speech,
                room_state=self._room_state,
                persona={
                    "bot_name": config.persona.bot_name,
                    "personality": config.persona.personality,
                    "style_constraints": config.persona.style_constraints,
                    # 游戏里出急事时脱口而出的一句同样守边界栏
                    "boundaries": config.persona.boundaries,
                },
                speech_max_chars=config.speech_max_chars,
                word_filter=self._word_filter,
                goals_provider=self._planner.workbench.current_goals,
                segment_provider=self._current_segment_title,
                scene_reader=self._read_scene_brief,
                is_live=lambda: self._live_active and not self._maintenance_active,
                profile=_PROFILE_REPLYER,
                recent_speeches_provider=self._spoken_log.recent_texts,
                on_mouth_spoken=self._on_mouth_spoken,
            )
        # 她说过的每句话（Planner 的与即时反应自己的）经发声分发器直连记进本场口头流水、核销已欢迎名单并同步给即时反应
        self._speech.add_spoken_listener(self._on_speech_emitted)

        self._logger.info(
            f"StreamerAgent 已构造 "
            f"(profile_planner={_PROFILE_PLANNER}, profile_replyer={_PROFILE_REPLYER}, "
            f"proactive_enabled={config.proactive.enabled}, "
            f"rundown_id={config.rundown_id!r}, "
            f"tts_enabled={self._speech.tts_enabled}, "
            f"tts_engine={'<已注入>' if tts_engine is not None else '<未注入>'}, "
            f"mouth_enabled={self._mouth is not None})"
        )
