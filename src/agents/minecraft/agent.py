"""MinecraftAgent —— 用 MaiCraft v1 的五个工具玩 Minecraft 的 AI 玩家（事件驱动 ReAct Agent）

核心意象：一个用 MCP 工具玩 Minecraft 的普通 ReAct Agent。
- 主播 Agent 是它的用户：framework_delegate 委派派活、minecraft_get_work_log 读工作文档、
  minecraft_glance 看一眼游戏、minecraft_report 收上报
- 命令驱动（类 Code Agent）：空闲零消耗；委派指令唤醒任务，任务内持续推进
  ReAct 循环（LLM 推理 → 工具调用串行执行 → 观察返回）
- 系统提示词 + 工具列表 = 全部"编程"，不发明任何特殊协议
- MaiCraft v1 的工具：observe 看、lookup 查、execute 下达目标、task 管目标、events 读事件。
  需要角色动手的目标在后台推进（分钟级），宿主用 events 长轮询盯着本 Agent 下达的目标，
  做完、失败、提问、被暂停时把最新结果送回来唤醒任务；等待期间不调用模型

继承 ``BaseAgent``，构造注入依赖。局部工具（todo/notebook/report/wait/get_work_log/glance，
注册名 minecraft_*）注册进 ToolRegistry；MaiCraft 的工具经 Agent 私有 MCP 动态发现。
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import deque
from collections.abc import Callable
from typing import Any, Awaitable, ClassVar, Deque, Dict, List, Mapping, Optional, Sequence, Tuple

from src.agents.minecraft.attention_material import AttentionMaterialPublisher
from src.agents.minecraft.chat_gate import DEFAULT_BATCH_WINDOW_MS, MinecraftChatGate
from src.agents.minecraft.commentary_guard import CommentaryPremiseGuard
from src.agents.minecraft.context import (
    MinecraftHistoryCompactor,
    is_pinned_message,
)
from src.agents.minecraft.context_fold import (
    RECALL_HINT,
    FoldProposal,
)
from src.agents.minecraft.creature_book import CreatureBook
from src.agents.minecraft.delegation_records import DelegationRecords
from src.agents.minecraft.drawing import DrawingBuilder
from src.agents.minecraft.furnace_wait import FurnaceWaits
from src.agents.minecraft.goal_records import (
    GoalRecords,
)
from src.agents.minecraft.wait_progress import ActiveTimer, Coords, WaitProgress
from src.agents.minecraft.glance import (
    RememberedPlacesCache,
)
from src.agents.minecraft.goals import GoalWatch
from src.agents.minecraft.interaction_throttle import InteractionThrottle
from src.agents.minecraft.social_gifts import GiftLedger
from src.agents.minecraft.repeat_failures import RepeatFailureGuard
from src.agents.minecraft.statement_guard import OutspokenClaimLedger
from src.agents.minecraft.lead_mode import (
    SpokenEchoBuffer,
)
from src.agents.minecraft.maicraft import (
    GoalRun,
)
from src.agents.minecraft.mod_facts import WorldMiningFacts
from src.agents.minecraft.notice_router import (
    PROMPT_SOURCE_LABELS,
)
from src.agents.minecraft.others_food import FoodTakenLog
from src.agents.minecraft.others_things import OthersThingsLog
from src.agents.minecraft.picture import (
    PictureBudget,
    StepPictureBudget,
)
from src.agents.minecraft.place_marks import NearPlaceTracker
from src.agents.minecraft.problem_feedback import (
    RECENT_RECEIPTS_MAX,
    ProblemFeedbackEvidenceCollector,
    ProblemFeedbackService,
)
from src.agents.minecraft.player_interactions import (
    SelfChatLog,
    SparOpponents,
)
from src.agents.minecraft.short_term_memory import SessionShortTermMemory
from src.agents.minecraft.skill_support import SkillSupport
from src.agents.minecraft.social_rules import WorldSocialRulesCache
from src.agents.minecraft.solo_pacing import SoloPacingTracker
from src.agents.minecraft.state import MinecraftAgentState
from src.agents.minecraft.tools import MinecraftToolProvider
from src.agents.minecraft.wake_queue import WakeQueue
from src.agents.minecraft.world_identity import WorldIdentity
from src.modules.agents.base import AgentState, BaseAgent
from src.modules.agents.lead import LeadCoordinator, LeadHandoverContext
from src.modules.agents.photo_sink import PhotoSink
from src.modules.code_version import current_code_version
from src.modules.context import (
    BackgroundCheckpoint,
    ContextFolds,
    FoldPacer,
    PrefixGuard,
    TokenCounter,
    TransientImages,
)
from src.modules.llm.capabilities import ProfileVisualCapabilityLookup, validate_llm_capability
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.game_place import GamePlacePayload
from src.modules.logging import get_logger
from src.modules.skills import SkillLibrary
from src.modules.storage.repos.learned_skills import LearnedSkillRepo
from src.modules.tools.registry import ToolRegistry
from src.modules.tts.delivery_status import UtteranceDeliveryTracker
from src.modules.utils.time_utils import now_ms
from src.modules.vision.vlm_reader import LlmVisionTextReader

from .config import MinecraftConfig
from .config import MINECRAFT_PROFILE, _GAME

from .agent_chat_gate import ChatGateMixin, _extract_public_chat_messages_from_goal
from .agent_goals import GoalTrackMixin
from .agent_lifecycle import LifecycleMixin
from .agent_lead import LeadMixin
from .agent_reporting import ReportingMixin, _extract_sequence_self_chats
from .agent_react import (
    DELIVERY_REMINDER,
    DELIVERY_REMINDER_WHILE_WAITING,
    SUPPLEMENT_DELIVERY_REMINDER,
    UNDELIVERED_REPORT_MESSAGE,
    ReActMixin,
)
from .agent_tools import ToolAbsorbMixin, _append_observation_note, _public_chat_length_note
from .agent_waiting import WaitingMixin, _message_plain_text
from src.agents.minecraft.public_chat_split import PUBLIC_CHAT_SOFT_LENGTH_LIMIT

__all__ = [
    "MinecraftAgent",
    "MINECRAFT_PROFILE",
    "PUBLIC_CHAT_SOFT_LENGTH_LIMIT",
    "DELIVERY_REMINDER",
    "DELIVERY_REMINDER_WHILE_WAITING",
    "SUPPLEMENT_DELIVERY_REMINDER",
    "UNDELIVERED_REPORT_MESSAGE",
    "_extract_preserved_human_lines",
    "_extract_public_chat_messages_from_goal",
    "_public_chat_length_note",
    "_append_observation_note",
    "_extract_sequence_self_chats",
]


# 折叠块保留人类原话的体积上限：单条 120 字、单块最多 6 条、总长不超过 500 字
_PRESERVED_LINE_MAX_CHARS = 120
_PRESERVED_MAX_LINES = 6
_PRESERVED_MAX_TOTAL_CHARS = 500
_MSG_REF_PREFIX_RE = re.compile(r"^\[m\d+\]\s*")
# 游戏主控态拉取被动 [脑中闪过] 线索的单次短超时保护（毫秒），绝不阻塞慢嵌入拖慢行动步
_DEFAULT_PASSIVE_CUE_TIMEOUT_MS = 250


def _trim_preserved_line(text: str) -> str:
    """压空白并把单条保留人类原话截断到 120 字以内。"""
    cleaned = " ".join((text or "").split())
    if not cleaned:
        return ""
    if len(cleaned) > _PRESERVED_LINE_MAX_CHARS:
        return f"{cleaned[: _PRESERVED_LINE_MAX_CHARS - 1]}…"
    return cleaned


def _extract_preserved_human_lines(originals: Sequence[Mapping[str, Any]]) -> List[str]:
    """按严格白名单从被折叠区间机械抽取人类原话（游戏公屏、直播间建议与主播/运营递话）。

    仅放行 ``[游戏公屏``（不含 ``[游戏公屏旁听]``）、``[直播间建议]`` 及 ``PROMPT_SOURCE_LABELS`` 开头的人类输入行，
    杜绝 ``[装备]`` 等宿主系统通知被误收进保留区。剥离 ``[mNNNN]`` 编号与附尾只读段，
    单条限 120 字、单块最多保留 6 条且总字符不超过 500 字（超限时优先保住较新的原话）。
    """
    prompt_labels = tuple(PROMPT_SOURCE_LABELS.values())
    raw_candidates: List[str] = []
    for message in originals:
        if message.get("role") != "user":
            continue
        raw = _message_plain_text(message.get("content")).strip()
        if not raw:
            continue
        text = _MSG_REF_PREFIX_RE.sub("", raw, count=1).strip()
        if not text:
            continue
        # 裁掉附在尾部消息下方的只读回执/线索段，避免把回声或闪过误当成人类原话保留
        for marker in ("\n\n[脑中闪过]", "\n\n[直播间刚说过]", "\n\n[游戏公屏旁听]"):
            if marker in text:
                text = text.split(marker, 1)[0].strip()
        if not text:
            continue

        # 远处背景旁听明确排除，不挤占人类原话保留名额
        if text.startswith("[游戏公屏旁听]"):
            continue

        if text.startswith("[游戏公屏合批]"):
            for line in text.splitlines()[1:]:
                stripped = line.strip()
                if stripped.startswith("- "):
                    item = _trim_preserved_line(stripped[2:])
                    if item:
                        raw_candidates.append(item)
            continue

        if text.startswith("[游戏公屏"):
            # 附尾只读段已剥净，此处保留整条多行玩家游戏公屏原话（压缩空白后统一限 120 字）
            item = _trim_preserved_line(text)
            if item:
                raw_candidates.append(item)
            continue

        if text.startswith("[直播间建议]"):
            suggestion_body = ""
            dialogue_items: List[str] = []
            for line in text.splitlines()[1:]:
                stripped = line.strip()
                if stripped.startswith("建议内容："):
                    suggestion_body = stripped.removeprefix("建议内容：").strip()
                elif stripped.startswith("- "):
                    dialogue_items.append(stripped[2:].strip())
            if suggestion_body:
                item = _trim_preserved_line(f"[直播间建议] {suggestion_body}")
                if item:
                    raw_candidates.append(item)
            for dlg in dialogue_items[:2]:
                item = _trim_preserved_line(f"[直播间建议原话] {dlg}")
                if item:
                    raw_candidates.append(item)
            continue

        # 严格白名单：只收录明确标注为主播/运营递话的人类消息，其余宿主通知（含 [装备] 等）一律忽略
        if prompt_labels and text.startswith(prompt_labels):
            cleaned = text.split("\n[交付提醒]", 1)[0].strip()
            item = _trim_preserved_line(cleaned)
            if item:
                raw_candidates.append(item)

    # 去重后优先保住最近 6 条，且总长严格控制在 500 字以内
    deduped: List[str] = []
    seen: set[str] = set()
    for line in raw_candidates:
        if line in seen:
            continue
        seen.add(line)
        deduped.append(line)

    selected_rev: List[str] = []
    total_chars = 0
    for line in reversed(deduped[-_PRESERVED_MAX_LINES:]):
        if total_chars + len(line) > _PRESERVED_MAX_TOTAL_CHARS:
            if not selected_rev:
                selected_rev.append(line[:_PRESERVED_MAX_TOTAL_CHARS])
            break
        selected_rev.append(line)
        total_chars += len(line)
    selected_rev.reverse()
    return selected_rev


# 直连取消单个在跑游戏目标的单目标等待上限，避免单个目标卡死连带拖住其余目标与主控交接
_CANCEL_GOAL_TIMEOUT_S = 5.0

# 自主领航（游戏主控态）防空转与运行态保护默认值
_LEAD_LLM_FAILURE_THRESHOLD = 3
_LEAD_LLM_COOLDOWN_S = 60.0
_LEAD_LLM_RETRY_DELAY_S = 0.5
# 主控态全模型连不上（unreachable）时的判死前重试默认值：连接类故障多为几十秒内自愈的网络抖动，
# 间隔拉到抖动典型时长之上、轮数有界；余额/鉴权类故障重试无意义，不走此路径
_LEAD_LLM_UNREACHABLE_RETRY_INTERVAL_S = 45.0
_LEAD_LLM_UNREACHABLE_MAX_RETRIES = 3
_LEAD_IDLE_WAKEUP_S = 30.0
_LEAD_MAX_EMPTY_TURNS = 2


class MinecraftAgent(
    LifecycleMixin,
    LeadMixin,
    ReActMixin,
    ToolAbsorbMixin,
    GoalTrackMixin,
    WaitingMixin,
    ChatGateMixin,
    ReportingMixin,
    BaseAgent,
):
    """Minecraft 游戏 Agent（AI 玩家，普通 ReAct Agent）

    实现方式：
    - 方法按分节簇分布在 agent_lifecycle / agent_lead / agent_react / agent_tools /
      agent_goals / agent_waiting / agent_chat_gate / agent_reporting 八个混入类模块里，
      本类经继承组装并保留构造、装配与对外状态查询
    - 构造注入：所有依赖经 ``__init__`` 参数传入（可 mock / 可替换）
    - list_tools：声明 Agent 专属工具（provider="minecraft"），经 registry 注册
    - 局部工具（todo/notebook）由 LLM 直接驱动；MaiCraft 工具（maicraft_*）经
      registry 动态发现并透传
    """

    # ----- 元数据 -----
    name = "minecraft"
    description = "Minecraft 游戏 Agent（AI 玩家，ReAct）"

    # ----- 动态主从协议声明：支持游玩期接管游戏自主领航 -----
    supports_autonomous_lead: ClassVar[bool] = True

    # ----- 拒收提示覆写：指向本 Agent 的具体工具（基类默认文案不含游戏工具名）-----
    SETTLEMENT_REFUSAL_HINT: ClassVar[str] = "让执行方用它自己的目标工具（如 maicraft_goal 的 cancel）收场"
    WRAPUP_NOTE_HINT: ClassVar[str] = "收尾安排请用 minecraft_notebook 记录"

    # ----- 事件族声明 -----
    emits_events = (
        CoreEvents.GAME_MILESTONE,
        CoreEvents.GAME_REPORT,
        CoreEvents.GAME_ATTENTION_REQUIRED,
        CoreEvents.GAME_ERROR,
    )

    def __init__(
        self,
        config: MinecraftConfig,
        *,
        llm_manager: Optional[Any] = None,
        prompt_manager: Optional[Any] = None,
        event_bus: Optional[EventBus] = None,
        tool_registry: Optional[ToolRegistry] = None,
        thinking_sink: Optional[Any] = None,
        task_tracker: Optional[Any] = None,
        skill_library: Optional[SkillLibrary] = None,
        creature_repo: Optional[Any] = None,
        work_docs_repo: Optional[Any] = None,
        social_fact_repo: Optional[Any] = None,
        game_player_repo: Optional[Any] = None,
        learned_skill_repo: Optional[Any] = None,
        problem_feedback_repo: Optional[Any] = None,
        embedding_setup: Optional[Any] = None,
        lead_coordinator: Optional[LeadCoordinator] = None,
        photo_buffer: Optional[PhotoSink] = None,
        lead_idle_wakeup_s: float = _LEAD_IDLE_WAKEUP_S,
        lead_max_empty_turns: int = _LEAD_MAX_EMPTY_TURNS,
        lead_llm_failure_threshold: int = _LEAD_LLM_FAILURE_THRESHOLD,
        lead_llm_retry_delay_s: float = _LEAD_LLM_RETRY_DELAY_S,
        lead_llm_cooldown_s: float = _LEAD_LLM_COOLDOWN_S,
        lead_llm_unreachable_retry_interval_s: float = _LEAD_LLM_UNREACHABLE_RETRY_INTERVAL_S,
        lead_llm_unreachable_max_retries: int = _LEAD_LLM_UNREACHABLE_MAX_RETRIES,
        chat_batch_window_ms: Optional[int] = None,
        chat_flush_wait: Optional[Callable[[int], Awaitable[None]]] = None,
        passive_cue_timeout_ms: int = _DEFAULT_PASSIVE_CUE_TIMEOUT_MS,
        cancel_goal_timeout_s: float = _CANCEL_GOAL_TIMEOUT_S,
        clock: Optional[Callable[[], float]] = None,
        wall_clock_ms: Optional[Callable[[], int]] = None,
        live_active: Optional[bool] = None,
        mcp_client: Optional[Any] = None,
        mcp_provider: Optional[Any] = None,
        mcp_client_factory: Optional[Callable[..., Any]] = None,
        mcp_provider_factory: Optional[Callable[..., Any]] = None,
    ) -> None:
        """初始化 Minecraft Agent。

        Args:
            config: MinecraftConfig 实例
            llm_manager: 可选 LLMManager（ReAct 循环用；无则任务失败 fast-fail）
            prompt_manager: 可选 PromptManager（渲染系统提示词）
            event_bus: 可选 EventBus（emit game.* 事件）
            tool_registry: 可选 ToolRegistry（注册 Agent 专属工具 + 动态发现 MCP 工具）
            thinking_sink: 可选思考流旁路出口（鸭子类型：任何带
                ``on_thinking_delta(round_id, phase, step, seq, text_delta)`` 方法的对象）。
            task_tracker: 通用任务基建。委派任务的记录由本 Agent 写；后台目标同时记进记录，
                主播的任务查询与长时间无进展告警复用它。
            skill_library: 技能库。注入时系统提示词附技能目录，并提供
                ``minecraft_skill`` 按名读正文；本地是直播策略，玩法技能从 MaiCraft 的
                ``resources/list`` 合并进来，正文按 ``skill://`` 地址读。
            creature_repo: 生物名册仓储（``list_creatures`` / ``save_creatures``）。注入时名册按世界
                落库、跨场次记得主播起的名字与谁死了；None 时名册只在内存里，Agent 重建即丢。
            work_docs_repo: 游戏工作文档仓储（``get_work_docs`` / ``save_work_docs``）。注入时工作笔记与待办
                按（游戏，存档）落库、跨重启保留；None 时退化为纯内存文档。
            social_fact_repo: 游戏社交事实只读仓储（``list_active_facts``）。注入且认出具体存档后，
                按存档筛选已核实的公共规矩缓存进任务上下文；None 时不注入公共规矩。
            game_player_repo: 游戏玩家档案只读仓储（``list_players``）。注入时用于为实时游戏公屏发言人
                锚定常用称呼（``Name（常叫：Alias）``）；None 时平滑退回原名。
            problem_feedback_repo: 游戏问题反馈仓储（``create_feedback``）。注入且配置开着时提供
                ``minecraft_problem_feedback`` 工具（她把工具/能力层面的问题记下来给开发者看）；
                None 时工具不出现。
            clock: 保留给测试注入假时钟的构造参数（统一构造签名）。
            live_active: 直播闸初始态。None = 生产默认（构造期按直播中，启动钩子落收工态，
                等 live.started 恢复）；显式给值（测试用）则启动钩子不再改写。
            mcp_client / mcp_provider: 预装配好的 Agent 私有 MCP 客户端与 provider 实例。
                注入了任一实例即视为私有 MCP 已装配，启动钩子跳过真实连接（测试替身自管注册）。
            mcp_client_factory / mcp_provider_factory: 私有 MCP 客户端 / provider 的构造工厂，
                形态分别与 ``McpClient(name, config)`` 和 ``MaicraftMcpProvider(client=…,
                server_name=…, provider=…, goal_lookup=…)`` 一致；缺省 None 走本类的默认构造。
        """
        super().__init__(event_bus=event_bus)
        # 时间流逝统一经此时钟：缺省用系统单调时钟，测试注入假时钟冻结或推进时间
        self._clock = clock or time.monotonic
        # 毫秒单调时钟视图：供游戏公屏门控与本场短期记忆共享单一内部时间轴（绝不混入外部 epoch 时间戳）
        self._clock_ms: Callable[[], int] = lambda: int(round(self._clock() * 1000))
        # Unix epoch 毫秒墙钟：供持久化数据库落库时间戳使用（符合全库 *_ms 契约，不随进程重启倒退）
        self._wall_clock_ms: Callable[[], int] = wall_clock_ms if wall_clock_ms is not None else now_ms
        self._skills = skill_library
        self.typed_config = config
        # llm_manager 另需 async generate（ReAct 推理用）；视觉查询契约在装配期校验，
        # 注入了缺方法的对象时启动即报错，而不是运行期静默按非视觉处理
        validate_llm_capability(llm_manager, ProfileVisualCapabilityLookup, parameter="llm_manager")
        self._llm = llm_manager
        self._prompt = prompt_manager
        self._event_bus = event_bus
        self._tool_registry = tool_registry
        self._thinking_sink = thinking_sink
        self._logger = get_logger("MinecraftAgent")

        # Agent 内部状态（内存，不持久化）：工作文档按存档分开，换存档经 switch_world 一处切换
        self._mc_state: MinecraftAgentState = MinecraftAgentState()
        # 角色眼下在哪个存档里：GoalWatch 每读一页、每次读自己时喂入（认存档的唯一记录）；
        # 用异步锁串行化认档/换档与工作文档/自建技能读库，避免事件页与开局代读并发抢跑
        self._world = WorldIdentity()
        self._world_change_lock = asyncio.Lock()
        # 自建技能仓储：优先使用显式注入，否则自动复用 work_docs_repo 的共享连接管理器派生（零侵入工厂装配）
        resolved_learned_skill_repo = learned_skill_repo
        if resolved_learned_skill_repo is None and work_docs_repo is not None:
            conn_mgr = getattr(work_docs_repo, "connection_manager", None)
            if conn_mgr is not None:
                resolved_learned_skill_repo = LearnedSkillRepo(conn_mgr)
        self._learned_skill_repo = resolved_learned_skill_repo
        # 技能世界支撑件：目录合并、正文按需读、自建技能读写修订、短窗防重读、按连接缓存与开局代读。
        # 构造早于工具 Provider——minecraft_skill 的执行后端从这里取
        self._skill_support = SkillSupport(
            skills=skill_library,
            agent_name=self.name,
            state=self._mc_state,
            logger=self._logger,
            maicraft_ready=self._maicraft_ready,
            mcp_client=self._current_mcp_client,
            execute_tool=self._execute_tool,
            absorb_reply=self._absorb_reply,
            learned_skill_repo=self._learned_skill_repo,
            game_name=_GAME,
            save_id_reader=lambda: self._world.save_fields()[0],
            clock_ms=self._wall_clock_ms,
        )
        # 生物名册：自己的生物与主播起过名的生物是谁、在不在身边、死没死（速览与死讯共用这一份）
        self._creatures = CreatureBook()
        self._creature_repo = creature_repo
        self._work_docs_repo = work_docs_repo
        # 游戏问题反馈仓储：minecraft_problem_feedback 工具落库用（未注入时工具不装配）
        self._problem_feedback_repo = problem_feedback_repo
        self._social_fact_repo = social_fact_repo
        self._game_player_repo = game_player_repo
        # 实时游戏公屏发言人别名只读索引缓存（UUID 与唯一账号名双表），按单调时钟 TTL 刷新
        self._player_aliases_by_uuid: Dict[str, Tuple[str, ...]] = {}
        self._player_aliases_by_name: Dict[str, Tuple[str, ...]] = {}
        self._player_alias_cache_at: Optional[float] = None
        # 当前存档已核实的公共社交规矩缓存：认出存档与新开委派任务时异步刷新，推理步内零查库
        self._social_rules = WorldSocialRulesCache()
        self._current_session_id: Optional[int] = None
        # 饿急了从别人家箱子拿过的吃的：按世界记最近几笔放进任务事实，主人回头来问时按名字、区域或位置对上号
        self._food_taken = FoodTakenLog()
        # 从别人放的容器里取放或拆改了别人放的方块：按世界记最近几笔放进任务事实，交付或被问起时如实认账
        self._others_things = OthersThingsLog()
        # 当前世界已接入的模组能力、最近一次连锁挖矿批次统计与取材留坑回填情况：按世界隔离，缺省时不占空间
        self._mining_facts = WorldMiningFacts()
        # 速览里记住的地点：最多 5 分钟真读一次世界记忆；记地点成功、换存档、连接变化时提前作废
        self._remembered_places = RememberedPlacesCache(self._clock)
        # 按名字点了对手的切磋：下令时记下名字，收手时连同输赢发一条玩家互动给存储登记（不改怎么打）
        self._spar_opponents = SparOpponents()
        # 她在游戏公屏打出去的话：交出去了就发一条给存储记进游戏公屏（认她在回应哪位玩家），不改怎么说
        self._self_chats = SelfChatLog()
        # 已完成自发公屏提取的 sequence 目标编号去重表（防止 execute/goal/events 多路重复登记）
        self._seen_sequence_chat_goals: Dict[int, None] = {}
        # 最近一次速览看自己读到的（维度, x, z）与读到的时刻：主播要游戏情境时拿它和地点清单现算距离，不另读游戏
        self._last_position: Optional[Tuple[Tuple[str, float, float], float]] = None
        # 最近一次 observe(self) 读到的三维坐标：站桩开始时作位移基线；目标结束或换存档时清掉，不拿旧坐标充新进展
        self._last_self_coords: Optional[Coords] = None
        # 最近一次看周围时真实在身边的玩家名（仅场景 entities 内近身玩家）：供游戏公屏门控降级判定 [游戏公屏·身边]
        self._nearby_players: Tuple[str, ...] = ()
        # 最近一次看周围时的全服在线玩家名（含视野外在线名单）：随游戏情境交给主播，发给外部服务前统一脱敏
        self._online_players: Tuple[str, ...] = ()
        # 当前视野及近期游戏公屏/交互过的在线玩家 UUID：供游戏主控态向权威承诺表按人筛选关联承诺
        self._nearby_player_uuids: Tuple[str, ...] = ()
        self._recent_player_uuids: Deque[str] = deque(maxlen=16)
        # 权威承诺表的尾部状态缓存：绝不写入 msg[0] 系统提示词前缀，只在尾部 [当前任务状态]/[继续原游戏任务] 动态挂出
        self._commitment_ledger_cache: Dict[str, Any] = {}
        self._shown_commitment_ledger: Dict[str, Any] = {}
        self._commitment_ledger_dirty: bool = False
        # 世界设施短目录（known_places）的尾部状态缓存：绝不写入 msg[0] 系统提示词前缀，
        # 仅在尾部 [当前任务状态]/[继续原游戏任务] 非空且变化时动态挂出，稳态 0 额外消息
        self._known_places_cache: Dict[str, Any] = {}
        self._shown_known_places: Dict[str, Any] = {}
        self._known_places_dirty: bool = False
        # 背包读数（物品→数量）的尾部状态缓存：绝不写入 msg[0] 系统提示词前缀，只在尾部
        # [当前任务状态] 读数较已展示变化时动态挂出；开局资料里已带全量背包，平时不占消息
        self._inventory_readings_cache: Dict[str, Any] = {}
        self._shown_inventory_readings: Dict[str, Any] = {}
        self._inventory_readings_dirty: bool = False
        # 异步在跑且完成后会改写世界设施档案的目标号集合（如带 save_archive 的 design / machine_inspect）
        self._known_places_mutating_goals: set[int] = set()
        # 最近一次 observe(self) 观测到的维度（用于识别跨维度切换并按新维度重排目录）
        self._last_dimension: str = ""
        # 地点动静（记住、忘掉、走近、离开一个记住的地点）：只发给存储给下播整理认地点，不改怎么做事。
        # 记地点成功是在同步的回执处理里认出来的，先连同当时的存档与时刻排进待发队列，回到异步处再发
        self._near_places = NearPlaceTracker(self._clock)
        self._pending_place_marks: List[GamePlacePayload] = []
        # 当场就结束的游戏公屏说话排在这里，回复登记之后发出（登记是同步的，发事件要等）
        self._pending_self_chats: List[str] = []
        # 同步回复里发现 /attempts 被折叠进 result.folded 的已结束 sequence，留待异步 flush 阶段按路径读回后登记
        self._pending_folded_self_chat_runs: List[GoalRun] = []
        # obtain 装好炉先走时自动挂的回炉计时：没响之前模型结束一轮算在等炉子，不催、不上报、不代发停了没交付
        self._furnace_waits = FurnaceWaits(self._clock)
        # 局部工具执行器：LLM 循环直接调（不依赖 registry；有 registry 时同一实例注册）
        self._drawing_builder = DrawingBuilder(
            llm=self._llm,
            maicraft_call=self._maicraft_raw,
            notify=self._notify_drawing,
            release_epoch_reader=lambda: self._release_epoch,
            max_validation_retries=config.drawing_builder.max_validation_retries,
            clock=self._clock,
        )
        has_skill_tool = skill_library is not None or self._learned_skill_repo is not None
        # 最近几次工具执行的回执缓冲（问题反馈证据采集用）：每个工具执行完记一条，超出挤掉最旧的
        self._recent_tool_receipts: Deque[Dict[str, Any]] = deque(maxlen=RECENT_RECEIPTS_MAX)
        # 问题反馈（minecraft_problem_feedback 工具）：仓库注入且配置开着才装配，工具随记录入口在册出现
        self._problem_feedback_service: Optional[ProblemFeedbackService] = None
        self._problem_feedback_collector: Optional[ProblemFeedbackEvidenceCollector] = None
        if config.problem_feedback.enabled and problem_feedback_repo is not None and self._event_bus is not None:
            self._problem_feedback_service = ProblemFeedbackService(
                repo=problem_feedback_repo,
                event_bus=self._event_bus,
                clock_ms=self._wall_clock_ms,
            )
            self._problem_feedback_collector = ProblemFeedbackEvidenceCollector(
                recent_receipts=lambda: tuple(self._recent_tool_receipts),
                current_task=self._problem_feedback_task_context,
                observe_self=self._observe_self_state,
                code_version=current_code_version,
                mod_version=self._mod_version,
                clock_ms=self._wall_clock_ms,
            )
        self._tool_provider: MinecraftToolProvider = MinecraftToolProvider(
            state=self._mc_state,
            clock_ms=self._wall_clock_ms,
            report_callback=self._handle_report,
            glance_reader=self._glance,
            chat_sender=self._send_streamer_chat,
            skill_reader=self._skill_support.read_skill if skill_library is not None else None,
            skill_handler=self._handle_skill_tool if has_skill_tool else None,
            save_reader=self._world.game_save,
            situation_reader=self._current_situation,
            snapshot_reader=self._state_snapshot,
            context_recall=self._recall_context if config.context.active_fold else None,
            on_work_docs_changed=self._save_work_docs,
            on_todos_written=self._on_todos_written,
            operator_todo_merger=self._merge_operator_todos,
            on_rules_changed=self._on_rules_changed,
            drawing_starter=self._drawing_builder.start if config.drawing_builder.enabled else None,
            problem_feedback_recorder=self._record_problem_feedback if self._problem_feedback_service else None,
            is_in_lead_mode=lambda: self._in_lead_mode,
        )

        # 动态主从（自主领航）运行态状态：交权进入后由游戏侧自主循环推进，收权或异常时干净复位
        self._lead_coordinator: Optional[LeadCoordinator] = lead_coordinator
        self._in_lead_mode: bool = False
        self._lead_handover_context: Optional[LeadHandoverContext] = None
        self._spoken_echo_buffer: SpokenEchoBuffer = SpokenEchoBuffer()
        self._lead_empty_turns: int = 0
        self._lead_idle_waiting: bool = False
        self._lead_idle_wakeup_at: Optional[float] = None
        self._lead_idle_wakeup_s: float = float(lead_idle_wakeup_s)
        self._lead_max_empty_turns: int = max(1, int(lead_max_empty_turns))
        self._lead_llm_consecutive_failures: int = 0
        self._lead_llm_failure_threshold: int = max(1, int(lead_llm_failure_threshold))
        self._lead_llm_retry_delay_s: float = max(0.0, float(lead_llm_retry_delay_s))
        self._lead_llm_cooldown_s: float = max(0.0, float(lead_llm_cooldown_s))
        self._lead_llm_unreachable_retry_interval_s: float = max(0.0, float(lead_llm_unreachable_retry_interval_s))
        self._lead_llm_unreachable_max_retries: int = max(0, int(lead_llm_unreachable_max_retries))
        self._lead_llm_unreachable_retries: int = 0
        self._lead_llm_unavailable_until: float = 0.0
        self._lead_unavailable_notified: bool = False
        self._lead_unavailable_tasks: set[asyncio.Task[None]] = set()

        # 命令驱动运行骨架：worker 等命令信号，收到命令后持续推进当前游戏任务。
        self._worker_task: Optional[asyncio.Task[None]] = None
        self._wake_event: asyncio.Event = asyncio.Event()
        # 消息队列：队列项协议（谁能开批、谁能被替换、谁能被撤）收在 WakeQueue 一处；
        # 本 Agent 只做投递、消费与"能否开批"的判断
        self._wake_queue = WakeQueue()
        # 原始指令跟随逻辑任务，不能因一次后台通知重新开批就丢失。
        self._task_instructions: List[str] = []
        # 最近一条任务指令所带的委派任务号；没有（自主领航、非委派指令）则为 None
        self._last_task_instruction_task_id: Optional[str] = None
        self._task_steps = 0
        self._task_run_state.finished = True
        self._task_run_state.suspended = False
        # 这一批是不是闲着时只因别的玩家冲角色做了动作被叫醒：是的话只回应互动，不开任务、不续任务、
        # 回完安静收尾（不代发停了没交付、不催促、不许上报），已交付或等定夺的状态原样留着
        self._interaction_only = False
        # 互动叫醒按人节流：同一个玩家叫醒过一次，20 秒内他再来的肢体动作先攒着，到点合成一条再叫醒，
        # 免得有人连着蹲就一分钟叫醒她十来次（每次都要调一次模型）
        self._interaction_throttle = InteractionThrottle(self._clock)
        # 明确送礼的回应义务：普通肢体动作走按人节流，明确赠礼必须留下语义回应，未回应时在安全时机重提
        self._social_gifts = GiftLedger(clock=self._wall_clock_ms)
        # 送礼口播等到 TTS 真正完播才结清：跟踪近期语音结局与尚未确认的口播感谢
        self._tts_utterance_results: Dict[str, str] = {}
        self._pending_gift_ack_by_utterance: Dict[str, str] = {}
        self._tts_delivery = UtteranceDeliveryTracker(
            event_bus=self._event_bus, on_status=self._note_tts_utterance_status
        )
        # 战斗/濒死窗口：危险期间不抢着提醒送礼，等脱离危险后的安全时机再提
        self._danger_until_ms: int = 0
        self._repeat_failures = RepeatFailureGuard()
        # 已向观众表达过的重要事实与近期可核对回执：只用于后续真正矛盾时提醒一次自然更正
        self._outspoken_claims = OutspokenClaimLedger()
        self._recent_evidence: Deque[str] = deque(maxlen=24)
        self._last_death_at_ms: int = 0
        # Agent 侧耗时拆分：LLM 等待与工具执行等待分开累计，供慢调用排查与 observation 观测
        self._latency_totals: Dict[str, int] = {"llm_ms": 0, "tools_ms": 0, "steps": 0}
        # 身体因模型调用失败而停下时的说法（主播看一眼时读到）；空串 = 没出故障。
        # 和"卡住了等主播拿主意"分开：出故障时重新派活不一定有用，主播不该以为身体在等她
        self._body_fault = ""
        # 同一逻辑任务跨后台等待沿用历史，只有新任务或集中整理才重建前缀。
        self._messages: List[Dict[str, Any]] = []
        self._context_compactor = MinecraftHistoryCompactor(llm_manager, config.context)
        # 最近一次完整进入历史的任务状态；唤醒续做只补交它之后的变化。
        self._shown_context: Dict[str, Any] = {}
        self._idle_prep: BackgroundCheckpoint[None] = BackgroundCheckpoint("minecraft 等待期间历史整理")
        # 本场短期动态记忆（纯内存级，开播/下播/停机清空，缺失嵌入服务时自动降级关键词检索）
        embedding_client = getattr(embedding_setup, "client", None) if embedding_setup is not None else None
        self._short_term_memory = SessionShortTermMemory(
            embedding_client=embedding_client,
            clock=self._clock_ms,
        )
        # 游戏公屏门控：主控态 2 秒短合并窗、防刷屏、24 格/2 分钟分级唤醒、远处旁听滑窗与近期人类原话滚动窗
        self._chat_gate = MinecraftChatGate(
            clock=self._clock_ms,
            batch_window_ms=(
                DEFAULT_BATCH_WINDOW_MS if chat_batch_window_ms is None else max(0, int(chat_batch_window_ms))
            ),
        )
        self._chat_flush_wait: Optional[Callable[[int], Awaitable[None]]] = chat_flush_wait
        self._chat_flush_task: Optional[asyncio.Task[None]] = None
        self._passive_cue_timeout_ms: int = max(10, int(passive_cue_timeout_ms))
        self._cancel_goal_timeout_s: float = max(0.05, float(cancel_goal_timeout_s))
        # 当前待刷出唤醒合并窗的附加元数据（供刷出时拉取跨场玩家/语义线索与登记互动同伴）
        self._pending_chat_texts: List[str] = []
        self._pending_chat_players: List[Tuple[str, str]] = []
        self._pending_chat_senders: List[str] = []
        self._last_chat_reply_candidates: List[str] = []
        # 主控态刚走近记住地标时暂存的只读 [脑中闪过] 线索（下步附尾，绝不改写头部固定层）
        self._pending_place_flash: Optional[str] = None
        # 主控态流程单切段产生的新意图待联想文本（下步附尾拉取 [脑中闪过]，不命中 0 字节）
        self._pending_intent_texts: List[str] = []

        # 后台折叠：历史过了折叠线，另发一次与行动步同前缀的请求，请模型把用完的区间折成摘要，
        # 原文进块库可取回；身体照常行动，写好的折叠在下一步开始前换上。开关关掉时不编号、不折叠
        self._fold_enabled = config.context.active_fold
        self._folds = ContextFolds(
            TokenCounter(),
            is_pinned=is_pinned_message,
            recall_hint=RECALL_HINT,
            extract_preserved_lines=_extract_preserved_human_lines,
            doc_exempt_max_tokens=config.context.doc_exempt_max_tokens,
        )
        self._fold_pacer = FoldPacer()
        self._fold_job: BackgroundCheckpoint[FoldProposal] = BackgroundCheckpoint("minecraft 后台折叠")
        # 开新任务、重开对话时加一：在这之前发起的折叠提议对应的是已丢掉的历史，算完也不再套用
        self._fold_epoch = 0
        # 上次过了折叠线却没有够大的可折区间时的历史体积：只用来限日志频率，涨够一截才再记一次
        self._fold_no_range_logged = 0
        # 工具刚返回的截图：历史里只留文字回执，真图挂在下一次推理请求的尾部，用完即弃
        self._transient_images = TransientImages()
        # 看画面的额度（每个任务几次、两次隔多久）与模型不能看图时转文字用的视觉模型
        self._picture_budget = PictureBudget(
            self._clock,
            max_per_task=config.picture.max_per_task,
            min_interval_ms=config.picture.min_interval_ms,
        )
        # 行动步画面开关（每个行动步请求前自动拍一张当前视角；不占看画面额度）
        self._step_picture_enabled = config.step_picture.enabled
        # 发给模型的画面最宽像素：超过就在发送前等比缩小（读图 token 随像素数走）
        self._picture_max_width = config.picture.max_width
        self._step_picture_budget = StepPictureBudget(
            self._clock,
            max_consecutive_failures=config.step_picture.max_consecutive_failures,
            min_interval_ms=config.step_picture.min_interval_ms,
            busy_backoff_ms=config.step_picture.busy_backoff_ms,
        )
        self._step_picture_max_stale_age_ms = max(0, int(config.step_picture.max_stale_frame_age_ms))
        # 宿主拍图通道共用并发锁：主动看画面与自动行动步画面不同时撞 Mod 的"同时一张"限制
        self._picture_capture_lock = asyncio.Lock()
        # 最近一次拍成的行动步画面（data URL 与尾注文字，不存句柄）：拍不成时重挂这张，
        # 注明可能过时；跨任务保留，不随任务边界重置（跨任务视觉连续）
        self._last_step_frame: Optional[Tuple[str, str, float]] = None
        # 最近一次已发布自身读数证据的签名与时刻：开局读数与紧随的模型自读可能给出同一份背包，
        # 短窗内合并成一行，避免同一读数重复写证据；状态变化或过了窗口再记新行。
        self._last_self_observation: Optional[Tuple[Tuple[Tuple[str, int], ...], str]] = None
        self._last_self_observation_at_ms: int = 0
        self._picture_reader = LlmVisionTextReader(llm_manager=llm_manager)
        # 与 MaiGO 跨端工具共享的近期干净截图缓存池（可选；未启用 [maigo_sync] 时为 None）
        self._photo_buffer: Optional[PhotoSink] = photo_buffer
        # 已完成拍后预览吸收的 photograph 落盘路径，防止 execute/goal/events 多路重复挂图或重复调视觉模型
        self._seen_photograph_paths: Deque[str] = deque(maxlen=16)
        # 相邻两次推理请求的历史只该在尾部追加；集中整理与开新任务之外的改写记告警
        self._prefix_guard = PrefixGuard("MinecraftAgent")
        # 委派记录：批内追踪（两份任务号清单）与记录写入的单一管辖；批任务号
        # 只读视图供目标记录联动结算。批生命周期由本 Agent 驱动，记录只管登记
        self._delegations = DelegationRecords(task_tracker=task_tracker, agent_name=self.name)

        # 后台目标记录：在跟踪的目标此刻的样子、最近结束的目标、被暂停的目标，
        # 以及目标 ↔ 任务记录/委派记录的写入联动（通知路由留在 Agent）。
        # 批任务号供给在此一次注入：联动结算的写方法内部自取，不会出现漏传
        self._goal_records = GoalRecords(
            task_tracker=task_tracker, agent_name=self.name, finished_ids=lambda: self._delegations.finished_ids
        )
        # 最近一条身体急事收尾的那句话与收到的时刻：紧接着到的暂停通知带上它，说清主任务为什么停在半路。
        self._urgent_before_pause: Optional[tuple[str, float]] = None
        # 委派收手纪元（每次 release_delegation 自增）与已由收手取消的目标号：
        # 正在跑的 ReAct 批在模型返回或工具返回后核对纪元，若已被收手则立刻停步并不把旧回复混进新任务；
        # 由收手直连取消的目标在事件流发回 finished 时直接静默清理，不再唤醒新任务。
        self._release_epoch: int = 0
        self._released_goal_ids: set[int] = set()
        # 任务被 replace 替换收手时生成的紧凑交接摘要：供紧接其后的 _start_new_task 带入新任务开头，
        # 避免换活清历史后忘记几秒前刚建的设施或刚丢出的物品；正常交付后为空，新任务照常干净开局。
        self._pending_handover_summary: str = ""
        # 游戏 Agent 自己通过 maicraft:chat 发出的游戏公屏句缓存：收到 game.self.chatted 时据此排除己方重复注入，
        # 只把主播替角色发出的游戏公屏话注入活跃任务上下文。
        self._own_emitted_chats: Deque[str] = deque(maxlen=16)
        # 已在 _send_self_chat 中写入 chat_gate 与短期记忆的游戏公屏句去重队列：防止主播直发游戏公屏
        # （from_streamer=True）触发异步 game.self.chatted 回调时，在玩家游戏公屏插队间隙双写两条 [你回过]。
        self._recorded_self_chats: Deque[str] = deque(maxlen=16)
        # 近期已注入上下文的游戏公屏通知去重表：(来源键, 正文) → 注入时的单调时钟秒值（5 秒短窗 + 新任务清空）
        self._recent_chat_notices: Dict[Tuple[str, str], float] = {}
        # 非死亡服务器系统提示的 15 秒节流合并表：归并键 → [窗口起始单调秒, 窗口内已合并次数, 最新原文]
        self._system_chat_throttle: Dict[str, List[Any]] = {}

        # Agent 私有 MCP（_on_start 装配；构造注入实例或工厂时按注入装配）
        self._mcp_client: Optional[Any] = mcp_client
        self._mcp_provider: Optional[Any] = mcp_provider
        self._mcp_client_factory = mcp_client_factory
        self._mcp_provider_factory = mcp_provider_factory
        self._goals = GoalWatch(
            call=self._call_maicraft,
            connected=self._maicraft_ready,
            on_goal_changed=self._on_goal_changed,
            on_goal_gone=self._on_goal_gone,
            on_body_event=self._on_body_event,
            on_decision_asked=self._on_decision_asked,
            on_page=self._on_events_page,
            wait_ms=config.events_wait_ms,
            clock_ms=self._clock_ms,
        )
        # 解说前提守卫：framework_commentary 提交解说时校验受守卫目标是否落稳（条件①刚下达未终态、
        # 条件②本步推理开始后在受守卫名单里变为终态），命中即立即拒回并发布可观测事件，不阻塞同批后续调用
        self._commentary_guard = CommentaryPremiseGuard(
            window_ms=config.commentary_guard_window_ms,
            clock_ms=self._clock_ms,
        )
        # 刚收到 [直播间静默提醒] 待消化的标记：出队投递给模型时置位，首次成功受理 framework_commentary
        # 或本批结束/切换主控/下播时清零；有效期间豁免条件①（不让暖场被 2 秒窗打回），仍保留条件②
        self._pending_silence_nudge_commentary: bool = False
        # 长施工挂起/主控期自上次实际开口以来的连续静默提醒次数与首次提醒单调时刻（秒）：
        # 达到久静阈值时升级提醒文案并附当前进行中任务摘要，实际开口或切换主控/下播时清零
        self._consecutive_silence_nudges: int = 0
        self._silence_nudge_first_at: Optional[float] = None

        # 本批 ReAct 是否正在跑；本批期间的身体事件（上报时随 payload 带上任务上下文）
        self._batch_active: bool = False
        self._batch_body_events: List[Dict[str, Any]] = []
        self._body_notified: set = set()
        # 主播素材发布器：身体事件原文 → game.attention_required（长文先概述，后台发布）
        self._attention_material = AttentionMaterialPublisher(
            llm_getter=lambda: self._llm,
            emit=lambda message, scene=None: self._emit_game_event("attention_required", message, scene=scene or ""),
        )
        # 挂在消息队列里、还没被模型读到的那条天色通知由 WakeQueue 记录：新的天色来了就把它换掉，
        # 队列里只留最新一条。
        self._task_run_state.reported = False
        # 这一批给过"还没交付"的提醒没有：自然停下先提醒一次，第二次还不交付才记停了没交付
        self._task_run_state.delivery_reminded = False
        # 卡住时问主播的问题（等定夺的理由）；她的回答（递话或新委派）读到之前一直留着，空串 = 没有在等的问题。
        # 计时到点、Mod 决策、连接恢复叫醒接着做的那一批没交付就停时，凭它重新挂回等定夺，不记成停了没交付
        self._open_question = ""
        # 这个问题没人答、接着做又挂回等定夺了几次（换问题或有人答了清零）
        self._open_question_reholds = 0
        # 挂起站桩的无进展监视：话轮结束仍有目标在跑时开始计时，超限叫醒重新评估
        self._wait_progress = WaitProgress(self._clock)
        self._stall_alerted = False
        # 无外部引导期的自驱节奏监控（原地内耗逃逸阀）与在跑长搜寻目标耗时记录
        self._solo_pacing = SoloPacingTracker(self._clock)

        # 平台暂停支持（AgentControl pause/resume 经 _on_pause/_on_resume 进入）
        self._paused = asyncio.Event()
        self._paused.set()
        # 直播生命周期闸：启动期按"无活跃场次"落收工态，live.started 才恢复接受委派；
        # 构造时显式注入 live_active 的（测试装配）以注入值为准，启动钩子不改写
        self._live_active = True if live_active is None else live_active
        self._live_active_injected = live_active is not None
        self._running = False

        self._logger.info(f"MinecraftAgent 已构造 (llm={'已注入' if llm_manager else '无'}@{MINECRAFT_PROFILE})")

    @property
    def _message_queue(self) -> Deque[Any]:
        """消息队列本体的只读别名（测试与通知去重直接读；写入走 ``self._wake_queue`` 的投递方法）。"""
        return self._wake_queue.items

    # 状态查询（测试/外部）
    # ==================================================================

    def get_state_snapshot(self) -> Dict[str, Any]:
        """导出状态快照（minecraft_get_work_log 同构；测试可断言）。"""
        return self._mc_state.to_dict()

    @property
    def tracked_goal_ids(self) -> List[int]:
        """在跟踪的后台目标编号（只读只读观察者：仪表盘与测试读，不提供写入口）。"""
        return self._goals.tracked_ids()

    @property
    def queued_messages(self) -> List[Tuple[str, Any]]:
        """还没被模型读到的消息队列快照（只读只读观察者）。"""
        return list(self._message_queue)

    @property
    def active_timers(self) -> List[ActiveTimer]:
        """当前尚未到点的活跃 ``maicraft:timer`` 列表（只读观察者）。"""
        return self._wait_progress.active_timers()

    @property
    def batch_active(self) -> bool:
        """本批 ReAct 是否正在跑（只读只读观察者）。"""
        return self._batch_active

    def observation(self) -> Dict[str, Any]:
        """任务推进状态快照（只读只读观察者）：批状态、任务状态、站桩计时、活跃计时器数、身体故障说法、本批身体事件与攒着的互动通知数。"""
        return {
            "batch_active": self._batch_active,
            "in_lead_mode": self._in_lead_mode,
            "lead_empty_turns": self._lead_empty_turns,
            "lead_idle_waiting": self._lead_idle_waiting,
            "active_timer_count": len(self._wait_progress.active_timers()),
            "spoken_echo_count": len(self._spoken_echo_buffer),
            "task_finished": self._task_run_state.finished,
            "task_suspended": self._task_run_state.suspended,
            "task_instructions": list(self._task_instructions),
            "body_fault": self._body_fault,
            "batch_body_events": [dict(record) for record in self._batch_body_events],
            # 节流攒着、还没交给模型的互动通知条数
            "held_interactions": self._interaction_throttle.held_count(),
            "pending_gifts": len(self._social_gifts.pending()),
            "step_picture": self._step_picture_budget.snapshot(),
            "latency": dict(self._latency_totals),
            "standing": self._wait_progress.standing,
            "stalled_seconds": self._wait_progress.stalled_seconds(),
            "stall_limit_seconds": self._wait_progress.current_limit_s,
        }

    @property
    def paused(self) -> bool:
        return self._state == AgentState.PAUSED
