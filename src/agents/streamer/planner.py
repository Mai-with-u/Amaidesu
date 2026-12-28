"""Planner - 主播 Agent 规划器（ReAct 循环）

职责（Agent 内部件，**不是工具**）：
- 决策主体：每个决策回合内跑一次有界 ReAct 循环——查信息（registry 工具）
  → 决定说不说 → 调 reply 工具收尾
- 全部工具调用统一经 ToolRegistry（``registry.invoke``），工具列表统一
  来自 ``list_tools(for_agent="streamer")``——单一路径，无局部直连分支
- 自然终止（LLM 无工具调用）= 本轮不说话

核心契约：
1. **人设行为准则注入**：系统提示词注入 ``$behavior_style``（行动准则：
   何时参与聊天、如何观察局面、何时保持安静）——来自 [persona].behavior_style。
2. **人设分工**：Planner 注入 ``$bot_name`` / ``$personality``——知道她是谁，才能替她挑话题、
   在回复指引里定下她对这件事的态度；措辞风格 ``$style_constraints`` 仍只注入 Replier。
   身份仍是房管：发言要点的事实部分保持客观可核对，态度与语气只写在回复指引里。
3. **高质量模型**：Planner profile 默认 ``planner``（StreamerAgent 装配期硬编码
   传入 `_PROFILE_PLANNER`）——ReAct 规划器做工具编排与表达意图构思，
   质量敏感（乱调工具/意图偏差的代价高于延迟）。
4. **工具列表**：全局 ToolRegistry 动态拉取 + reply 局部工具 function 定义；
   过滤 provider=="streamer" 的 spec（Agent 内部协议防重入）。
5. **观察作为观察返回**：工具结果以 OpenAI ``tool`` role + ``tool_call_id`` 关联重新写入。
6. **有界循环**：``planner_max_steps``（默认 8）防失控；直播节奏要求快进快出。
7. **降级安全**：LLM 异常 / 超步 / reply 不可用均产出 silent outcome（不抛异常）。

数据流：
    batch + room_state.snapshot + history + forced/proactive + behavior_style + 人设（bot_name/personality）
        ──▶ render('amaidesu_planner_react')（系统提示词）
        ──▶ 消息序列 = [system] + 历史消息（user=观众 / assistant=主播，
            canonical 映射）+ 本批消息（user）+ 参考段（user，固定序列尾）
        ──▶ llm_service.generate(messages, tools=工具列表, profile=PLANNER_PROFILE)
        ──▶ 循环：assistant/tool 消息 append-only 追加在参考段之后
        ──▶ RoundOutcome（replied / speech / silent_reason / steps / tool_trace）
"""

from __future__ import annotations

import inspect
import json
from dataclasses import dataclass, replace
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from pydantic import Field

from src.modules.config.schemas.base import BaseConfig
from src.agents.streamer import canonical
from src.agents.streamer import paid_viewers
from src.agents.streamer.delegation_workbench import DelegationWorkbench
from src.agents.streamer.mouth_reconcile import ReconcileVerdict
from src.agents.streamer.planner_context import PlannerAssembler, age_text
from src.agents.streamer.planner_invoke import ReplyInvoker, _has_paid_event, _held_reply_words
from src.agents.streamer.planner_prompt_blocks import PromptBlocks
from src.agents.streamer.planner_reference import ReferenceAssembler
from src.agents.streamer.planner_resolve import ReplyResolver
from src.agents.streamer.planner_render import (
    assemble_request_messages,
    reply_last,
    step_extra_messages,
    tool_call_parts,
)
from src.agents.streamer.planner_types import PLANNER_PROFILE, RoundContext, RoundOutcome
from src.agents.streamer.game_now import GameNow
from src.modules.agents.delegation_board import Board
from src.agents.streamer.game_timeline import (
    GameTimeline,
    keep_recent_notes,
    sole_chat_player,
)
from src.agents.streamer.timeline import GameEventBatch, PlayerNote
from src.modules.context import TransientImages, is_visual_caller
from src.modules.llm.capabilities import ProfileVisualCapabilityLookup, validate_llm_capability
from src.modules.llm.payload import response_to_assistant_message
from src.modules.logging import get_logger
from src.modules.utils.time_utils import now_ms
from src.modules.tools.llm_defs import function_definition

from .room_state import RoomState
from .thinking_stream import ThinkingStreamContext
from .trigger_cause import (
    NO_INPUT_PROACTIVE_KINDS,
    TriggerCause,
    TriggerKind,
)

__all__ = ["Planner", "RoundOutcome"]


#: 自备话题匣主动抽卡工具全名（卡池可用卡为 0 时动态从工具表隐藏，避免反复空抽）
TALK_DRAW_CARDS_TOOL_NAME: str = "talk_draw_cards"
#: 流程单控制工具全名（收播道别轮动态隐藏，防止 live.ended 后再推进流程单）
RUNDOWN_CONTROL_TOOL_NAME: str = "rundown_control"
#: 纯弹幕响应轮的轻量思考档位（压低端到端弹幕延迟，避免十余秒长思考）
_DANMAKU_REASONING_EFFORT: str = "low"
#: profile 已显式设为关思考时的取值集合（纯弹幕轮不得将其反升为 low）
_REASONING_DISABLED_EFFORTS: frozenset[str] = frozenset({"none", "off", "disabled"})
#: 游戏主控态下对主播侧隐藏的委派与强干预工具（轻从轮保留 framework_suggest 与只读查询）
_GAME_LEAD_HIDDEN_TOOLS: frozenset[str] = frozenset(
    {
        "framework_delegate",
        "framework_task_settle",
        "framework_prompt",
    }
)
#: 游戏主控冷场兜底轮额外隐藏的建议与任务查询工具（冷场暖场对游戏零控制权）
_GAME_LEAD_IDLE_EXTRA_HIDDEN_TOOLS: frozenset[str] = frozenset(
    {
        "framework_suggest",
        "framework_task_status",
    }
)

#: ReAct 循环默认步数上限（配置 planner_max_steps 可覆盖）。
_DEFAULT_MAX_STEPS: int = 8

#: 画面帧龄告警的最小间隔（毫秒）：断流告警限频，避免长冷场时逐窗刷日志
_STALE_WARN_INTERVAL_MS: int = 5 * 60 * 1000

#: 模型把应答写成纯文本却没调用工具时给它的唯一一次协议纠正提示。
#: 只回给模型本身，不送 TTS、不写进任何对外口播；纠错后仍不调用工具就按协议异常收场。
_PLAIN_TEXT_PROTOCOL_NOTICE: str = (
    "[系统提示] 上一轮只输出了自然语言，没有调用任何工具；这段话没有出口，直播间和游戏里都不会收到。"
    "需要说话时请调用 streamer_reply 并用它要求的参数提交；需要查资料或做事时调用对应工具；"
    "如果决定这一轮保持沉默，就不要输出文字、也不要调用任何工具，直接结束这一轮。"
)


class PlannerConfig(BaseConfig):
    """Planner 配置 Schema（构造期由装配方从 StreamerConfig 派生注入）。

    仅声明 Planner 直接使用的字段；装配方把 StreamerConfig 上的对应值
    （含从 proactive.cold_timeout_ms 折算的冷场阈值）抄录成构造参数，
    Planner 不再感知完整 Agent 配置形状。LLM profile 用途名
    （"planner"/"replier"/"summary"）由 StreamerAgent 装配期硬编码，
    不作为配置字段透传。
    """

    planner_max_steps: int = Field(default=_DEFAULT_MAX_STEPS, title="决策最大步数")
    planner_recent_intents_max: int = Field(default=60, ge=0, title="回看最近几轮打算")
    planner_recent_relays_max: int = Field(default=4, ge=0, title="回看最近几次补充要求")
    reference_tools: List[str] = Field(default_factory=list, title="每轮自动参考的只读工具")
    # 主播多久没开口算冷场：超过后参考段出现【冷场】行，提示词据此把"找话说"设为默认。
    # 装配期取主动发言的冷场阈值（proactive.cold_timeout_ms），0 = 不提示
    cold_silence_ms: int = Field(default=45_000, ge=0, title="冷场提示阈值（毫秒）")


def _as_id_str(value: Any) -> str:
    """消息 ID 字段收敛：仅接受 str，其余（None/Mock 等）按空处理。"""
    return value if isinstance(value, str) else ""


@dataclass(frozen=True)
class PlannerEnv:
    """Planner 运行环境：构造期一次性注入的迟绑定依赖集合。

    Provider 类字段全部可选，``None`` 即对应能力降级（参考段缺段等降级
    语义等同于逐项注入时该依赖缺席）。``reply_provider_factory`` 持工厂
    而非实例——ReplyToolProvider 依赖 Agent start 期才构造的实例，工厂
    化解生命周期错位，Planner 在首次取用时才解析。
    """

    reply_provider_factory: Optional[Callable[[], Any]] = None
    elapsed_live_provider: Optional[Callable[[], Optional[int]]] = None
    frame_provider: Optional[Callable[[], Optional[Any]]] = None
    frame_stale_warn_ms: int = 0
    # 记忆摘要（每回合按记录快照重渲；空串 = 还没有可记的事）
    brief_provider: Optional[Callable[[], str]] = None
    # 记忆摘要里出现的承诺编号（点名校验的合法名单之一）
    brief_ids_provider: Optional[Callable[[], Sequence[int]]] = None
    # 记忆摘要里标着编号的档案行（点名校验的合法名单之一）
    brief_archive_ids_provider: Optional[Callable[[], Sequence[int]]] = None
    # 本场已点名提过的档案行：没在回观众弹幕时再点名，这句先退回
    used_archive_ids_provider: Optional[Callable[[], Sequence[int]]] = None
    # 按编号取承诺（点名之后渲染回复器档用；异步）
    commitment_lookup: Optional[Callable[[int], Any]] = None
    # 按编号取档案行（点名之后渲染回复器档用；异步）
    archive_lookup: Optional[Callable[[int], Any]] = None
    # 线索推送：按本批弹幕与当前开着的游戏算这一批想起来的事（异步）
    memory_cues_provider: Optional[Callable[[List[Any], Sequence[str], Sequence[Tuple[str, str]]], Any]] = None
    # 已启用的游戏工具清单（提示行只在这些游戏里取承诺线索；不表示主播正在玩哪一个）
    open_games_provider: Optional[Callable[[], Sequence[str]]] = None
    action_recorder: Optional[Callable[[str, str], None]] = None
    delegation_status_provider: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None
    delegation_boards_provider: Optional[Callable[[], Mapping[str, Board]]] = None
    # 游戏那边此刻的读数（此刻那一步、游戏那边的判断、她近几分钟的游戏公屏话），按手上的事所在的 Agent 查
    game_now_provider: Optional[Callable[[Sequence[str]], GameNow]] = None
    # 本批付过费的观众身份键（异步；查付费三表）。None = 不标（查不到付费记录的能力缺席）
    paid_identities_provider: Optional[Callable[[List[Any]], Awaitable[Set[str]]]] = None
    # 现行游戏社交事实（异步，每批从库现读）。None = 能力缺席，参考段缺【游戏社交事实】
    social_facts_provider: Optional[Callable[[], Awaitable[List[Any]]]] = None
    # 社交事实的场次定位（异步，与上一提供者同批取）。None = 场次信息缺席，行尾退回纯时长标注
    social_facts_session_provider: Optional[Callable[[], Awaitable[Tuple[Optional[int], Tuple[int, ...]]]]] = None
    # 开播【上次收尾】（异步，开播头两窗或第一件委派受理前返回确定性交接块；其余窗返回 None）
    opening_wrapup_provider: Optional[Callable[[], Awaitable[Optional[Any]]]] = None
    # 本场最近已说台词（含嘴与决策，旧→新）：补齐尚未落库或无库路径下的嘴台词，让回复器立即可见
    recent_speeches_provider: Optional[Callable[[], Sequence[str]]] = None
    # 出声前与嘴核对（候选台词, 起始时刻 -> 裁决）：本轮开窗后嘴说过话或命中已欢迎名单时做核对
    mouth_reconciler: Optional[Callable[[str, int], Awaitable[ReconcileVerdict]]] = None
    # 核对判定矛盾作废、需要退回 Planner 重想一步时，拉取本回合开窗后的最新事实快照（嘴说的话、新游戏事件、一句话现场）
    fresh_context_since: Optional[Callable[[int], Awaitable[Dict[str, Any]]]] = None
    # 可注入时钟（缺省为真实毫秒时钟）
    clock: Callable[[], int] = now_ms
    # 本轮说话档位查询（"play" 边玩边说 / "talk" 杂谈唠嗑；缺省 "play"）
    speech_mode_provider: Optional[Callable[[], str]] = None
    # 话头工作台本回合渲染（入参 has_viewer_batch 与可选关键字 urgent_game；返回提纲或余温段）
    talk_workbench_provider: Optional[Callable[..., str]] = None
    # 自备话题匣本回合刷新并渲染（入参 has_viewer_batch；异步返回【可抽的话题卡 / 提问箱】或空串）
    talk_cards_provider: Optional[Callable[[bool], Awaitable[str]]] = None
    # 自备话题匣余量探测（异步返回是否还有可用卡；None 时按预摆文本或绑定宿主公开的 topic_deck 判定）
    talk_cards_available_provider: Optional[Callable[[], Awaitable[bool]]] = None
    # 上一轮主动决策回合是否以沉默收场（play 档游戏平静时解开 45 秒冷场死锁）
    proactive_silent_provider: Optional[Callable[[], bool]] = None
    # 单槽跨轮工作便签渲染来源（未过期且非空时渲染在参考段尾部紧邻【游戏那边此刻】）
    working_note_provider: Optional[Callable[[], str]] = None
    # 动态主从：查询当前处于自主主控态的游戏 Agent 注册名（主播主控态返回 None）
    game_lead_agent_provider: Optional[Callable[[], Optional[str]]] = None
    # 准备下播持续状态（当前是否正处于准备下播中，事实源在场次管理器，宿主透传）。
    # 触发轮的相位（进入/取消）不经这里——Planner 直接读 ROUND_TRIGGER_CAUSE 的
    # wrapup_phase 字段；None = 能力缺席，常规轮的持续提示不注入
    wrapup_active_provider: Optional[Callable[[], bool]] = None


def _supports_kwarg(fn: Any, kwarg_name: str) -> bool:
    """检查可调用对象签名是否接受指定关键字参数（含 **kwargs，并解包 AsyncMock.side_effect 兼容轻量替身）。"""
    # unittest.mock.AsyncMock 自身签名恒为 (*args, **kwargs)；若绑了可调用 side_effect，应以真实回调函数签名为准
    target = fn
    side_effect = getattr(fn, "side_effect", None)
    if callable(side_effect):
        target = side_effect
    try:
        params = inspect.signature(target).parameters
    except (TypeError, ValueError):
        return False
    return kwarg_name in params or any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values())


def _observation_error(observation: str) -> Optional[str]:
    """工具观察文本是一次失败（``{"ok": false, ...}``）时返回拒绝理由，否则 None。

    读不懂的按没失败算，不因格式问题压住说话。
    """
    try:
        data = json.loads(observation)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("ok") is not False:
        return None
    return str(data.get("error") or "（回执没写理由）")


def _held_reply_error(arrangement: str) -> str:
    """同一步里给游戏的安排没送到时，压住的那句话退回给 Planner 的理由。"""
    return (
        f"同一步里给游戏的安排（{arrangement}）没送到，这句先不说：嘴上宣布了、游戏里却没动，观众会看到对不上。"
        "被压住的原话在 held_reply，拒绝理由在 refusal。按理由改好安排再说；不改安排的话，"
        "换一句不提这个决定的说法再调用 streamer_reply。这一窗只压这一次，下一句照常说出去。"
    )


class Planner:
    """主播 Agent 规划器：ReAct 循环（查→想→说）。

    非线程安全；仅在 StreamerAgent 的单一 asyncio 事件循环内使用。
    通过 ``plan()`` 方法驱动，**不订阅 EventBus**——它是 Agent 内部子组件。
    """

    def __init__(
        self,
        config: Optional[PlannerConfig],
        llm_service: Any,
        prompt_service: Any,
        room_state: RoomState,
        tool_registry: Any = None,
        viewer_repo: Any = None,
        context_enabled: bool = True,
        behavior_style: str = "",
        bot_name: str = "麦麦",
        personality: str = "",
        boundaries: str = "",
        inside_jokes: str = "",
        persona_profile: str = "",
        env: Optional[PlannerEnv] = None,
    ) -> None:
        """初始化 Planner。

        Args:
            config: Planner 配置（``PlannerConfig``；None 即全默认）。
            llm_service: LLM 管理器，需提供
                ``async generate(messages, *, tools=..., profile=...) -> payload.Response``
                与 ``is_profile_visual(profile) -> bool``。
            prompt_service: 提示词管理器，需提供 ``render(name, **vars) -> str``。
            room_state: 直播间态势规则层实例。
            tool_registry: 全局 ToolRegistry——ReAct 工具列表来源（信息收集/动作类工具）。
            viewer_repo: ``ViewerRepo``（观众仓储）——当前决策链不直接读它
                （观众画像注入已随旧记忆退役），保留注入点供调用方按需使用；None 合法。
            context_enabled: 组装器路径开关；False 时以直播流窗口文本为 context_block。
            behavior_style: 人设行为准则（规划器）。
            bot_name: 主播名字（她是谁）。
            personality: 主播性格描述——替她挑话题、定态度的依据。
            boundaries: 边界栏——她不答应的事（人设字段，运营者可改；空串 = 不带）。
            inside_jokes: 老梗栏——运营者手写的直播间老梗（空串 = 不带）。
            env: 运行环境（迟绑定依赖集合，见 :class:`PlannerEnv`）；缺省
                ``PlannerEnv()`` 即全部可选依赖降级缺席。
        """
        # 配置为 typed 子配置对象单轨注入；缺省即全默认（"未配置降级"由字段默认值表达）
        self.typed_config = config if config is not None else PlannerConfig()

        # LLM profile 绑定为代码显式常量（PLANNER_PROFILE），不读配置、无兜底；
        # 本字段保留供内部工具列表与日志输出使用。
        self.profile: str = PLANNER_PROFILE
        self.max_steps: int = self.typed_config.planner_max_steps

        self._llm_service = llm_service
        # llm_service 另需 async generate（决策推理用）；视觉查询契约在装配期校验，
        # 注入了缺方法的对象时启动即报错，而不是运行期静默按非视觉处理
        validate_llm_capability(llm_service, ProfileVisualCapabilityLookup, parameter="llm_service")
        self._prompt_service = prompt_service
        self._room_state = room_state
        self._cold_silence_ms: int = self.typed_config.cold_silence_ms
        self._tool_registry = tool_registry
        self._viewer_repo = viewer_repo
        self._context_enabled = context_enabled
        self._behavior_style: str = behavior_style or ""
        self._bot_name: str = bot_name or "麦麦"
        self._personality: str = personality or ""
        # 边界栏原文：替她挑话题、写发言要点时同样不答应线下见面、改称呼这类事（渲染见 _boundaries_rule）
        self._boundaries: str = boundaries or ""
        # 老梗栏：只进 Planner 系统提示词，观众提起时才接（渲染见 _inside_jokes_block）
        self._inside_jokes: str = inside_jokes or ""
        # 结构化人物设定档案（已渲染文本）：整场静态，拼在「她是谁」里吃前缀缓存
        self._persona_profile: str = (persona_profile or "").strip()
        self._reply_provider: Any = None
        self._reply_provider_factory: Optional[Callable[[], Any]] = env.reply_provider_factory if env else None
        self._elapsed_live_provider = env.elapsed_live_provider if env else None
        # 直播画面：返回最新一帧画面快照或 None（经环境注入，live_frame 关闭时缺席）。
        # 每个决策回合的第一次请求必挂最新帧（查询式取自暂存 latest 槽位），
        # 同窗后续 ReAct 步不重复挂——frame_tail 每回合只算一次、只拼进第一步请求
        self._frame_provider = env.frame_provider if env else None
        self._frame_stale_warn_ms = env.frame_stale_warn_ms if env else 0
        self._last_stale_warn_ms = 0
        # "手头的事"工作台：委派受理、递话回执、最近打算的状态与拦截规则都在这里
        # （Agent 内部件，不进工具注册表；本回合工具回执也在此记录）
        self.workbench = DelegationWorkbench(
            tool_registry,
            intents_max=self.typed_config.planner_recent_intents_max,
            relays_max=self.typed_config.planner_recent_relays_max,
            action_recorder=env.action_recorder if env else None,
            delegation_status_provider=env.delegation_status_provider if env else None,
            delegation_boards_provider=env.delegation_boards_provider if env else None,
        )
        # 玩家找她的条目里最近几分钟的部分（旧→新）：交给回复器，说清谁说的、谁做的
        self._recent_player_notes: Tuple[PlayerNote, ...] = ()
        # 本场备忘录全文查询（经环境注入；空串 = 还没写过，段整段省略）
        self._brief_provider = env.brief_provider if env else None
        self._social_facts_provider = env.social_facts_provider if env else None
        self._social_facts_session_provider = env.social_facts_session_provider if env else None
        self._opening_wrapup_provider = env.opening_wrapup_provider if env else None
        self._recent_speeches_provider = env.recent_speeches_provider if env else None
        self._mouth_reconciler = env.mouth_reconciler if env else None
        self._fresh_context_since = env.fresh_context_since if env else None
        self._clock: Callable[[], int] = env.clock if env else now_ms
        self._brief_ids_provider = env.brief_ids_provider if env else None
        self._commitment_lookup = env.commitment_lookup if env else None
        self._brief_archive_ids_provider = env.brief_archive_ids_provider if env else None
        self._used_archive_ids_provider = env.used_archive_ids_provider if env else None
        self._archive_lookup = env.archive_lookup if env else None
        self._memory_cues_provider = env.memory_cues_provider if env else None
        self._open_games_provider = env.open_games_provider if env else None
        self._game_now_provider = env.game_now_provider if env else None
        self._paid_identities_provider = env.paid_identities_provider if env else None
        self._speech_mode_provider = env.speech_mode_provider if env else None
        self._talk_workbench_provider = env.talk_workbench_provider if env else None
        self._talk_cards_provider = env.talk_cards_provider if env else None
        self._talk_cards_available_provider = env.talk_cards_available_provider if env else None
        self._proactive_silent_provider = env.proactive_silent_provider if env else None
        self._working_note_provider = env.working_note_provider if env else None
        self._game_lead_agent_provider = env.game_lead_agent_provider if env else None
        self._wrapup_active_provider = env.wrapup_active_provider if env else None

        # 本回合线索称呼（每回合在 plan() 入口重算）
        self._memory_labels: Dict[int, str] = {}
        # 最近一轮决策前读取到的现场速览文本，供场内更正工具逐字核对游戏现场回执
        self._last_overview_text: str = ""

        self._assembler = PlannerAssembler()
        # 工具刚返回的截图：观察里只留文字，真图挂在下一步请求的尾部让模型看一次
        self._transient_images = TransientImages()

        self.logger = get_logger("Planner")

        # 拆分子模块装配：provider 束沿用本类同一 env 原样传入，依赖经构造器显式注入
        self._reference = ReferenceAssembler(
            env=env,
            workbench=self.workbench,
            room_state=room_state,
            tool_registry=tool_registry,
            typed_config=self.typed_config,
            assembler=self._assembler,
            cold_silence_ms=self._cold_silence_ms,
            context_enabled=context_enabled,
            # 工具注册就绪检查在提示词区块模块；先建参考装配、后建提示词区块，
            # 就绪检查经接线延后解析，两簇共用同一份判断
            social_fact_tool_ready=lambda: self._prompt_blocks._social_fact_tool_ready(),
            memory_correct_tool_ready=lambda: self._prompt_blocks._memory_correct_tool_ready(),
            avatar_act_tool_ready=lambda: self._prompt_blocks._avatar_act_tool_ready(),
        )
        self._prompt_blocks = PromptBlocks(
            prompt_service=prompt_service,
            tool_registry=tool_registry,
            behavior_style=behavior_style,
            personality=personality,
            bot_name=bot_name,
            boundaries=boundaries,
            inside_jokes=inside_jokes,
            persona_profile=persona_profile,
            brief_provider=self._brief_provider,
            visible_guides=self._reference._visible_guides,
            active_game_lead_agent=self._reference._active_game_lead_agent,
            non_game_guide_providers=self._reference._NON_GAME_GUIDE_PROVIDERS,
        )
        self._resolver = ReplyResolver(
            env=env,
            recent_notes_getter=lambda: self._recent_player_notes,
            memory_labels_getter=lambda: self._memory_labels,
        )
        self._invoker = ReplyInvoker(
            llm_service=llm_service,
            tool_registry=tool_registry,
            workbench=self.workbench,
            transient_images=self._transient_images,
            max_steps=self.max_steps,
            env=env,
            build_tool_list=self._build_tool_list,
            # 玩家条目存储在本类（plan 开窗与执行器都读写），经读写访问器注入
            recent_notes_getter=lambda: self._recent_player_notes,
            recent_notes_setter=lambda notes: setattr(self, "_recent_player_notes", notes),
            resolve_use_memory=self._resolver._resolve_use_memory,
            repeated_archive_id=self._resolver._repeated_archive_id,
            reply_player_name=self._resolver._reply_player_name,
            reply_player_identity=self._resolver._reply_player_identity,
            answers_someone=self._resolver._answers_someone,
            load_fresh_context=self._resolver._load_fresh_context,
        )

    @property
    def recent_player_notes(self) -> Tuple[PlayerNote, ...]:
        """最近几分钟游戏里玩家找她的条目（旧→新，只读）：交给回复器的就是这一份。"""
        return self._recent_player_notes

    def reset_player_notes(self) -> None:
        """场次复位：清空玩家找她的条目，开播与下播各调一次。

        条目按发生时刻留几分钟，同一进程里下播后紧接着开下一场时，上一场末尾的条目还没过期，
        不清的话新一场开头她会接上一场的玩家的话、谢上一场送的礼。
        """
        self._recent_player_notes = ()

    @property
    def reply_provider(self) -> Any:
        """reply 局部工具 Provider（经工厂迟解析并缓存；工厂未配置为 None）。

        ReplyToolProvider 依赖 Agent start 期才构造的实例，PlannerEnv 持工厂
        化解生命周期错位；本属性只作引用/诊断，reply 调用本体走 ToolRegistry。
        """
        if self._reply_provider is None and self._reply_provider_factory is not None:
            self._reply_provider = self._reply_provider_factory()
        return self._reply_provider

    def _live_frame_message(self) -> Optional[Dict[str, Any]]:
        """本决策回合第一次请求尾部挂最新直播画面（每回合必看，静止画面重复看是设计内行为）。

        画面从暂存的最新帧槽位查询式取得；帧龄超过告警阈值时限频记一条警告
        ——OBS 画面断流（采样一直失败、槽位停在旧帧）由此从静默变可见。
        返回 user 消息（说明 + 图片句柄），不写进消息序列；画面带来的印象
        由模型这一步的思考与决定带下去。
        """
        if self._frame_provider is None or not is_visual_caller(self._llm_service, PLANNER_PROFILE):
            return None
        try:
            frame = self._frame_provider()
        except Exception as exc:  # noqa: BLE001 - 取不到画面就不看，决策照常
            self.logger.warning(f"读取直播画面失败，本回合不看画面：{exc}", exc=True)
            return None
        ref = getattr(frame, "ref", "") if frame is not None else ""
        if not ref:
            return None
        current_ms = now_ms()
        age_ms = current_ms - int(getattr(frame, "timestamp_ms", 0) or 0)
        if age_ms > self._frame_stale_warn_ms and current_ms - self._last_stale_warn_ms >= _STALE_WARN_INTERVAL_MS:
            self._last_stale_warn_ms = current_ms
            self.logger.warning(f"直播画面已 {age_text(age_ms)}未更新（超过告警阈值），请检查画面来源是否断流")
        # 画面里的聊天栏不当证据：实测截图上"我"正在输入框里打的问候（开头是对方的名字）被读成
        # 对方说了"这是我的"，凭空多出一句"认领"，一路递进游戏里成了质问对方"先认领又否认"
        note = (
            f"【直播画面】观众此刻看到的画面（{age_text(age_ms)}截取）。描述观感、氛围时可以参考；"
            "游戏里的数值和进展以游戏记录和查询结果为准，画面里看不清的不要猜。"
            "画面里的建筑与方块可能是本来就有的；画面不能告诉你东西是谁放的、什么时候放的——"
            "不能因为画面里有墙，就当成'你刚安排的活干出来了'；刚安排的事做没做成，只认游戏记录和查询结果。"
            "画面里聊天栏的字不算谁说过的话：截图小、字容易认错，输入框里还可能是我自己正在打的字；"
            "谁说了什么以对话记录里的游戏聊天条目为准。"
        )
        return {"role": "user", "content": [{"type": "text", "text": note}, {"type": "image_ref", "ref": ref}]}

    # ==================== 主入口 ====================

    async def plan(
        self,
        batch: List[Any],
        *,
        forced: bool = False,
        proactive: bool = False,
        history: Optional[List[Any]] = None,
        rundown_text: Optional[str] = None,
        game_batch: Optional[GameEventBatch] = None,
        reminders: str = "",
        resume_replay: str = "",
        resume_gift_replay: str = "",
        thinking: Optional[ThinkingStreamContext] = None,
        round_id: str = "",
        trigger_cause: Optional[TriggerCause] = None,
    ) -> RoundOutcome:
        """对一个决策回合跑 ReAct 循环，产出本轮收场（RoundOutcome）。

        Args:
            batch: 本批弹幕列表（可为空——proactive 触发时基于房间状态独立判断）。
            forced: 是否为强制回应批次（SC / 礼物 / 上舰）。
            proactive: 是否为主动发言触发（冷场/定时/环节/游戏动静；batch 可能为空）。
            history: 最近对话历史（可选；反重复用）。游戏事件不在此重放——它们在
                决策回合边界批量追加进了历史的 game 条目，更早的细节查历史与游戏状态工具。
            rundown_text: 当前流程单渲染文本（可选）。
            game_batch: 本轮新写入的游戏事件批次（决策回合边界批量追加进时间线的那一批；
                行文进状态事实块与新鲜语料，聊天原话随说话交给回复器，私聊只进本回合参考段）。
            reminders: 运营递话留言（【运营提醒】段注入参考块；消费即送达）。
            resume_replay: 续播重放的玩家游戏发言（【重启前可能还没回的话】段注入
                参考块；读取即清空，注入一次制）。
            resume_gift_replay: 续播重放的礼物（【重启前刚收到、还没谢过的礼物】段注入
                参考块；读取即清空，注入一次制）。
            thinking: 思考流上下文（可选；提供时每次 LLM 调用的 reasoning
                增量经旁路通道外发）。
            round_id: 决策轮次 ID（工具调用经 ToolInvocation.round_id 透传到
                tool.result 事件，供观察器归属；空串表示无轮次关联）。
            trigger_cause: 本回合触发原因（类型化值对象）；用于判断这一窗
                有没有新的外部输入，没有时不给手上的游戏活补充要求。
                缺省（None）按未知批次触发处理——不做任何豁免。


        Returns:
            RoundOutcome：replied / speech / emotion / target / reply_to /
            topic_summary / reply_guidance / silent_reason / steps / tool_trace /
            error / raw_content / llm_request_id / reply_payload /
            reply_duration_ms / reply_failures——字段语义见类型注释。
        """
        # 上一窗没来得及看的截图属于旧画面，新的决策回合不带
        self._transient_images.drain()
        # 本回合轮次上下文装配（本轮新写入批次；回执随 ReAct 循环逐步累积，reply 交接时取全量）
        resolved_batch = game_batch or GameEventBatch()
        lead_agent = self._active_game_lead_agent() or ""
        in_game_lead = bool(lead_agent)
        game_lead_idle_fallback = (
            trigger_cause is not None and trigger_cause.kind is TriggerKind.GAME_LEAD_IDLE_FALLBACK
        )
        signoff_window = trigger_cause is not None and trigger_cause.kind is TriggerKind.SIGNOFF
        ctx = RoundContext(
            facts_text=resolved_batch.facts_text,
            game_events=list(resolved_batch.events),
            reply_player=sole_chat_player(resolved_batch.chat_speakers),
            danmaku=tuple(
                (str(getattr(msg, "message_id", "") or ""), str(getattr(msg, "content", "") or "")) for msg in batch
            ),
            has_paid_event=_has_paid_event(batch),
            history=list(history or []),
            # 本批付过费的观众：查一次（三表只读查询），标注挂在给规划器的消息行上
            paid_identities=await self._collect_paid_identities(batch),
            # 本批的现行社交事实从库现读（场内登记下一轮可见；读失败只少一段参考，不挡决策）
            social_facts=await self._load_social_facts(),
            social_facts_session=await self._load_social_facts_session(),
            started_ms=self._clock(),
            game_players=resolved_batch.addressed_players,
            # 玩家扔来东西常在上一窗写入、这一窗才接话：回复器拿的是最近几分钟的，不只本回合
            player_notes=resolved_batch.player_notes,
            in_game_lead=in_game_lead,
            lead_agent=lead_agent,
            game_lead_idle_fallback=game_lead_idle_fallback,
            signoff_window=signoff_window,
        )
        self._recent_player_notes = keep_recent_notes(
            self._recent_player_notes, resolved_batch.player_notes, self._clock()
        )
        self.workbench.begin_round()
        # 游戏聊天原话（非私聊）随本轮说话交给回复器；私聊行只进本回合参考段
        fresh_game_chat = list(resolved_batch.fresh_chat)
        private_game_chat = list(resolved_batch.private_chat)

        outcome = RoundOutcome()

        system_prompt, prompt_failure = self._render_system_prompt()
        if system_prompt is None:
            return replace(outcome, error=prompt_failure, silent_reason="prompt_render_failed")
        # 记忆摘要每回合按记录快照重渲：接在系统提示词末尾，表没变时逐字节相同，
        # 仍和人设一起吃前缀缓存（参考段在不断增长的对话历史之后，放那里每个决策回合都要重新计费）
        brief_text = self._brief_text()
        if brief_text:
            system_prompt = f"{system_prompt}\n\n{brief_text}"
        # 线索推送每批评一次：各条线索与提示行进参考段，编号进本回合合法点名名单
        memory_cues = await self._collect_memory_cues(batch, ctx)
        opening_wrapup = await self._load_opening_wrapup()
        opening_wrapup_text = (getattr(opening_wrapup, "text", "") or "").strip() if opening_wrapup is not None else ""
        opening_wrapup_ids = getattr(opening_wrapup, "commitment_ids", ()) if opening_wrapup is not None else ()
        ctx.memory_ids = self._round_commitment_ids(memory_cues) | {int(item) for item in opening_wrapup_ids}
        ctx.archive_ids = self._round_archive_line_ids(memory_cues)
        ctx.asked_archive_ids = {
            int(item) for item in (getattr(memory_cues, "asked_archive_ids", ()) if memory_cues is not None else ())
        }
        self._memory_labels = dict(getattr(memory_cues, "labels", {}) or {})
        ctx.familiarity_by_msg_id = dict(getattr(memory_cues, "familiarity_by_message_id", {}) or {})

        # 决策前自动读一次配置的只读参考工具（如游戏现场速览）：结果直接进参考段，
        # 不必先花一步请求去查再决定说什么。
        ctx.speech_mode = self._resolve_speech_mode()
        # 本回合若由游戏待定夺唤醒、新写入突发遭遇/急事上报或有待回的游戏内聊天，按游戏急事通知工作台清空场外余温
        urgent_game = (
            (trigger_cause is not None and trigger_cause.kind is TriggerKind.GAME)
            or resolved_batch.has_urgent
            or GameTimeline.has_urgent_events(resolved_batch.events)
            or bool(private_game_chat)
            or any(note.said and not note.answered for note in resolved_batch.player_notes)
        )
        talk_workbench_text = self._read_talk_workbench(bool(batch), urgent_game=urgent_game)
        talk_cards_text = await self._read_talk_cards(bool(batch))
        # 先核对话题匣当前是否还有可用卡，空池时在构造工具列表阶段隐藏 talk_draw_cards，避免反复空抽
        ctx.has_talk_cards = await self._has_available_talk_cards(talk_cards_text)
        # 游戏主控态下进入轻从模式：不再每轮前自动拉取沉重速览（仅保留只读查询工具按需查，避免上下文滚雪球）
        overview = "" if ctx.in_game_lead else await self._read_reference_tools(round_id)
        self._last_overview_text = overview
        reference_text, reference_failure = await self._assemble_reference(
            batch,
            history,
            rundown_text,
            forced,
            proactive,
            reminders,
            resume_replay=resume_replay,
            resume_gift_replay=resume_gift_replay,
            opening_wrapup=opening_wrapup_text,
            game_events=ctx.game_events,
            fresh_game_chat=fresh_game_chat,
            private_game_chat=private_game_chat,
            overview=overview,
            trigger_cause=trigger_cause,
            memory_cues=memory_cues,
            talk_workbench_text=talk_workbench_text,
            talk_cards_text=talk_cards_text,
            ctx=ctx,
        )
        if reference_text is None:
            return replace(outcome, error=reference_failure, silent_reason="assembler_failed")

        tool_list = self._build_tool_list(ctx)
        ctx.tool_names = {
            str(item.get("name") or "") for item in tool_list if isinstance(item, Mapping) and item.get("name")
        }
        # 消息序列：[system] + 历史（user/assistant 原生消息）+ 本批（user）+ 参考段（user，序列尾）；
        # ReAct 循环的 assistant/tool 消息 append-only 追加在参考段之后，绝不插中间。
        messages = assemble_request_messages(
            system_prompt, self._build_dialogue_messages(batch, history, mark_paid=True, ctx=ctx), reference_text
        )
        # 游戏委派与补充要求同时保留本回合观众原话与近期游戏公屏原话（路点、坐标、物品名逐字送达，不只剩口头概括）
        source_dialogue = self._build_source_dialogue(batch, fresh_game_chat)
        # 流程单推进、冷场、定时这类主动窗没有观众、运营或游戏聊天的新输入：此时再给手上的游戏活
        # 补充要求，只会把游戏侧自己汇报过的进展或我的猜测转述回去，变成过时或互相矛盾的指令。
        # 游戏聊天只认本批新到的：更早的聊天已在历史里，拿历史判断会让几分钟前的
        # 一句话一直算作"有新输入"，冷场窗照样往游戏里递话
        relay_without_input = (
            proactive
            and trigger_cause is not None
            and trigger_cause.kind in NO_INPUT_PROACTIVE_KINDS
            and not (reminders or "").strip()
            and not fresh_game_chat
        )
        # 她本回合说过的台词：本回合历史里的已说台词并上实时口头流水（尚未落库的嘴反应立即可见）
        speech_history = self._collect_speech_history(history)

        # 纯弹幕响应轮（非主动轮、含观众消息、无运营指令/续播重放，且处于游戏主控轻从态或无突发游戏急事）
        # 使用轻思考档位压低端到端弹幕延迟；若 profile 已显式设为关思考（none/off/disabled）则不反升覆写
        round_reasoning_effort: Optional[str] = None
        if (
            not proactive
            and bool(batch)
            and not (reminders or "").strip()
            and not (resume_replay or "").strip()
            and (ctx.in_game_lead or not urgent_game)
        ):
            round_reasoning_effort = self._resolve_danmaku_reasoning_effort()

        # 直播画面只挂在本回合第一次请求的尾部：后续 ReAct 步骤靠模型第一步的判断继续
        frame_tail = self._live_frame_message()
        # 本窗口有真实交流输入（观众弹幕、私聊、玩家对她说的话）时，模型把完整回复写成纯文本却没调工具
        # 属于协议异常，允许多花一次受控重试把它纠正为合法工具调用；纯主动窗不纠正，避免打断自主沉默。
        interaction_window = (
            bool(batch)
            or forced
            or bool(private_game_chat)
            or any(note.said and not note.answered for note in resolved_batch.player_notes)
        )
        plain_text_retry_used = False
        # 本回合压住过的那句话（给游戏的安排被拒时）：每回合最多压一次，免得一窗里接连被拒、整窗哑掉；
        # 压过之后这一窗没再开口，静默原因记成 reply_held，复盘看得出是被压住的
        held_once = False
        steps = 0
        while steps < self.max_steps:
            steps += 1
            outcome = replace(outcome, steps=steps)

            # 上一步工具返回的截图只挂在这一次请求尾部、不写回消息序列：下一步请求时它已消失，
            # 前缀与这一次逐字一致；画面内容由模型这一步的思考与决定带下去
            tail = self._transient_images.drain()
            extra = step_extra_messages(frame_tail, tail, steps)
            try:
                generate_kwargs: Dict[str, Any] = {
                    "tools": tool_list,
                    "profile": PLANNER_PROFILE,
                    "on_delta": thinking.callback_for("planner", steps) if thinking else None,
                }
                if round_reasoning_effort is not None and _supports_kwarg(
                    self._llm_service.generate, "reasoning_effort"
                ):
                    generate_kwargs["reasoning_effort"] = round_reasoning_effort
                response = await self._llm_service.generate(
                    [*messages, *extra] if extra else messages,
                    **generate_kwargs,
                )
            except Exception as e:
                self.logger.warning(f"Planner LLM 调用异常: {e}")
                self._settle_round_game_chat(ctx)
                return replace(outcome, error=f"llm_error: {e}", silent_reason="llm_error")

            if not response.ok:
                error = response.error or "unknown"
                self._settle_round_game_chat(ctx)
                return replace(outcome, error=f"llm_failed: {error}", silent_reason="llm_failed")

            outcome = replace(
                outcome,
                raw_content=response.content or "",
                llm_request_id=response.request_id or None,
            )

            # engine 返回的中立 ToolCall（扁平对象）收敛为内部扁平 dict，供本模块消费
            tool_calls = [
                {"id": tc.id, "name": tc.name, "arguments": dict(tc.arguments)} for tc in (response.tool_calls or [])
            ]
            # 响应转回 assistant 消息（含线协议转换与思考回传）由 LLM 模块统一承载；
            # 下一轮从聊天记录重建历史，思考不跨轮保留
            messages.append(response_to_assistant_message(response))

            # 空回复是自主沉默。非空正文没有发言渠道，仍由模型决定是否发言。
            if not tool_calls:
                plain_text = str(response.content or "").strip()
                if interaction_window and plain_text and not plain_text_retry_used and steps < self.max_steps:
                    plain_text_retry_used = True
                    self.logger.warning(
                        f"Planner 协议纠正：有交流输入却只回了纯文本（{len(plain_text)} 字）且未调工具，"
                        f"重试一次要求改用合法工具（request_id={response.request_id or '无'}）"
                    )
                    messages.append({"role": "user", "content": _PLAIN_TEXT_PROTOCOL_NOTICE})
                    continue
                self._settle_round_game_chat(ctx)
                if interaction_window and plain_text:
                    # 到达步数上限或仍只回正文时单独记因。
                    self.logger.warning(
                        f"Planner 交流轮结束时未调用工具，纯文本回复被丢弃"
                        f"（request_id={response.request_id or '无'}，仍有 {len(plain_text)} 字未出口）"
                    )
                    return replace(outcome, silent_reason="plain_text_dropped")
                return replace(outcome, silent_reason=self._silent_reason(ctx, held_once, "natural"))

            stop_round = False
            # 同一步里给游戏的安排（开始做事 / 补充要求）没送到时，记下是哪个调用和它的拒绝回执：这一步的话先不说
            arrangement_failed = ""
            arrangement_refusal = ""
            # 同一步里并列的委派/环节切换先执行、说话最后收尾：reply 一成功本轮即结束，
            # 排在它后面的调用若不先做就会被丢掉（例如说完话却没切到下一个环节）
            for call in reply_last(tool_calls):
                if not isinstance(call, dict):
                    continue
                name, args = tool_call_parts(call)
                if not name:
                    continue
                outcome = replace(outcome, tool_trace=[*outcome.tool_trace, name])

                if name == "streamer_reply" and arrangement_failed and not held_once:
                    # 安排被拒 -> 这句不出口 -> 原话连同拒绝理由退回给我 -> 改好安排或换个说法，下一步再说。
                    # 实测委派被拒后照样说出"那我自己招一只……来"，观众听到了决定，游戏那边什么也没收到
                    held_once = True
                    held = _held_reply_words(args)
                    self.logger.info(f"同一步给游戏的安排（{arrangement_failed}）被拒，压住这句：{held}")
                    observation = json.dumps(
                        {
                            "ok": False,
                            "error": _held_reply_error(arrangement_failed),
                            "held_reply": held,
                            "refusal": arrangement_refusal,
                        },
                        ensure_ascii=False,
                    )
                elif name == "streamer_reply":
                    observation, outcome, stop_round = await self._invoke_reply(
                        args,
                        outcome,
                        batch=batch,
                        thinking=thinking,
                        round_id=round_id,
                        game_chat=fresh_game_chat,
                        speech_history=speech_history,
                        ctx=ctx,
                    )
                else:
                    observation = await self._invoke_registry_tool(
                        name,
                        args,
                        round_id=round_id,
                        source_dialogue=source_dialogue,
                        relay_without_input=relay_without_input,
                        ctx=ctx,
                    )
                    refusal = _observation_error(observation) if self.workbench.handles(name) else None
                    if refusal is not None:
                        arrangement_failed, arrangement_refusal = name, refusal
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(call.get("id", "") or ""),
                        "content": observation,
                    }
                )
                if stop_round:
                    self._settle_round_game_chat(ctx)
                    return outcome

        # 超步：未完成说话即收场（压住过一句又没再开口时记成 reply_held）
        self._settle_round_game_chat(ctx)
        return replace(outcome, silent_reason=self._silent_reason(ctx, held_once, "max_steps"))

    def _silent_reason(self, ctx: RoundContext, held_once: bool, default: str) -> str:
        """这一窗没开口的原因：被压住过一句、被嘴的新事实推翻作废过、因提过的旧事被退回过，都单独记。"""
        if held_once:
            return "reply_held"
        if ctx.mouth_bounced:
            return "mouth_superseded"
        return "memory_repeat_held" if ctx.memory_bounced else default

    def _resolve_danmaku_reasoning_effort(self) -> Optional[str]:
        """解析纯弹幕轮的思考档位：profile 已显式关闭思考时返回 None 避免反升为 low，其余返回 low。"""
        getter = getattr(self._llm_service, "get_profile_reasoning_effort", None)
        if callable(getter):
            try:
                configured = getter(PLANNER_PROFILE)
            except Exception as exc:  # noqa: BLE001 - 查询档位失败时按未关思考处理
                self.logger.debug(f"读取 planner 思考档位失败（按默认降档 low 处理）: {exc}", exc=True)
            else:
                if isinstance(configured, str) and configured.strip().lower() in _REASONING_DISABLED_EFFORTS:
                    return None
        return _DANMAKU_REASONING_EFFORT

    @property
    def last_overview_text(self) -> str:
        """最近一轮决策前读取到的现场速览文本（供场内记忆更正工具核对现场回执）。"""
        return self._last_overview_text

    def _build_source_dialogue(self, batch: List[Any], fresh_game_chat: Sequence[str]) -> List[Dict[str, Any]]:
        """拼随委派与补充要求附带的来源原话：本回合观众弹幕 + 近期与本回合游戏公屏原话（路点、坐标、物品名原样保留）。"""
        entries = [message for message in self._build_dialogue_messages(batch, []) if message.get("role") == "user"]
        seen_bodies: Set[str] = set()
        for note in self._recent_player_notes:
            if not (note.said and note.line):
                continue
            body = note.line.split("] ", 1)[-1].strip()
            if body and body not in seen_bodies:
                seen_bodies.add(body)
                entries.append({"role": "game_chat", "content": note.line})
        for raw_line in fresh_game_chat:
            line = str(raw_line or "").strip()
            if not line:
                continue
            body = line.split("] ", 1)[-1].strip()
            if body and body not in seen_bodies:
                seen_bodies.add(body)
                entries.append({"role": "game_chat", "content": line})
        return entries

    def _build_dialogue_messages(
        self,
        batch: List[Any],
        history: Optional[List[Any]],
        *,
        mark_paid: bool = False,
        ctx: Optional[RoundContext] = None,
    ) -> List[Dict[str, Any]]:
        """历史 + 本批 → 原生消息序列（user=观众 / assistant=主播）。

        均经 canonical 单一映射（批与历史同形）；历史尾部与本批同源的消息
        剔除——弹幕先落库再进入决策，窗口尾部会与本批重复（按消息 ID 精确
        匹配、原始文本兜底；仅剔尾部连续命中段，更早的同文历史保留为有效
        上下文）。去重在 canonical 化之前做：昵称渲染差异不影响判定。

        ``mark_paid=True`` 时给付过费的观众行加「（付费观众）」标注，给本场已
        欢迎过的观众的弹幕行与进房行加「[本场已欢迎过]」标注（批与历史同标）
        ——两类事实只在给规划器的请求里标（回复器与委派上下文不需要）。
        """
        paid_ids = ctx.paid_identities if ctx is not None else set()
        batch_messages = [
            canonical.batch_item_to_message(
                msg,
                paid=mark_paid and paid_viewers.identity_key(msg) in paid_ids,
                welcomed=mark_paid and self._sender_welcomed(msg),
            )
            for msg in batch
        ]
        if not history:
            return batch_messages
        # 历史已由时间线控制在预算内（超预算的旧段换成了前情提要），这里原样映射；
        # 历史进房行的发送者按昵称查本场已欢迎名单（历史 turn 不带观众 ID）
        history_turns = canonical.trim_batch_echo(history, batch)
        history_messages = [
            canonical.turn_to_message(turn, welcomed=mark_paid and self._enter_turn_sender_welcomed(turn))
            for turn in history_turns
        ]
        return history_messages + batch_messages

    def _sender_welcomed(self, msg: Any) -> bool:
        """弹幕或进房行发送者本场是否已被欢迎过（只查普通弹幕行与进房行）。

        进房行本身就是欢迎素材：已欢迎观众的进房行带「[本场已欢迎过]」标注，
        规划器不再把他当首次进房的迎新对象（进房欢迎出口自己的注入通道——
        活跃度行进房段——已把已欢迎者滤掉，进房行不标就成了漏标素材）。
        礼物、上舰、醒目留言走致谢链路，不标；判定经 ``room_state.is_welcomed``
        （本场已欢迎名单的公有只读查询），与进房欢迎出口用的是同一份名单。
        """
        message_type = str(getattr(msg, "message_type", "") or "") or "danmaku"
        if message_type not in ("danmaku", "enter"):
            return False
        user = getattr(msg, "user", None)
        user_id = str(getattr(user, "id", "") or "") if user is not None else ""
        user_name = str(getattr(user, "name", "") or "") if user is not None else ""
        return self._room_state.is_welcomed(user_id=user_id, user_name=user_name)

    def _enter_turn_sender_welcomed(self, turn: Any) -> bool:
        """历史进房行的发送者本场是否已被欢迎过（历史 turn 不带观众 ID，按昵称查名单）。"""
        message_type = str(getattr(turn, "message_type", "") or "") or "danmaku"
        if message_type != "enter":
            return False
        sender_name = str(getattr(turn, "sender_name", "") or "").strip()
        if not sender_name:
            return False
        return self._room_state.is_welcomed(user_name=sender_name)

    async def _load_social_facts(self) -> List[Any]:
        """现行游戏社交事实（每批从库现读）；没接仓储或读失败时为空列表。"""
        if self._social_facts_provider is None:
            return []
        try:
            return list(await self._social_facts_provider())
        except Exception as exc:  # noqa: BLE001 - 读不到只少这一段参考，不挡决策
            self.logger.warning(f"读游戏社交事实失败（本批省略该段）: {exc}", exc=True)
            return []

    async def _load_social_facts_session(self) -> Tuple[Optional[int], Tuple[int, ...]]:
        """社交事实的场次定位：本场场次主键与最近两场已完结正式场主键（新→旧），行尾标"隔几场记的"用。

        没接提供者或读失败时退回无场次定位，行尾标注退回纯时长写法（不挡决策）。
        """
        if self._social_facts_session_provider is None:
            return (None, ())
        try:
            current_sid, recent_ids = await self._social_facts_session_provider()
            return (current_sid, tuple(int(sid) for sid in recent_ids))
        except Exception as exc:  # noqa: BLE001 - 场次定位缺席只降级行尾标注，不挡决策
            self.logger.warning(f"读社交事实场次定位失败（行尾退回纯时长标注）: {exc}", exc=True)
            return (None, ())

    async def _collect_paid_identities(self, batch: List[Any]) -> Set[str]:
        """查本批付过费的观众身份键集合（查不到或没装依赖时为空集）。"""
        if not batch or self._paid_identities_provider is None:
            return set()
        try:
            return set(await self._paid_identities_provider(batch))
        except Exception:
            self.logger.warning("查本批观众付费记录失败，本批不加付费标注", exc=True)
            return set()

    # ==================== 工具列表与执行 ====================

    def _build_tool_list(self, ctx: Optional[RoundContext] = None) -> List[Dict[str, Any]]:
        """LLM 工具列表 = 注册表按可见名单计算（for_agent="streamer"），并按动态主从运行态过滤。

        - 主播主控态：保持注册表原样返回；
        - 游戏主控轻从态（观众弹幕/提醒轮）：隐藏 ``framework_delegate`` / ``framework_task_settle`` /
          ``framework_prompt`` 与当前主控游戏的游戏公屏发送工具，保留 ``streamer_reply`` / ``framework_suggest`` /
          记忆与流程单工具及只读查询工具；
        - 游戏主控冷场兜底轮：零游戏控制权，再额外隐藏 ``framework_suggest`` / ``framework_task_status``
          与全部游戏公屏发送工具。
        """
        if self._tool_registry is None:
            return []
        try:
            specs = self._tool_registry.list_tools(for_agent="streamer")
        except Exception as e:
            self.logger.warning(f"Planner 拉取工具列表失败（本轮无工具）: {e}")
            return []
        lead_agent = ctx.lead_agent if ctx is not None else (self._active_game_lead_agent() or "")
        in_game_lead = ctx.in_game_lead if ctx is not None else bool(lead_agent)
        idle_fallback = ctx.game_lead_idle_fallback if ctx is not None else False
        if in_game_lead or idle_fallback:
            specs = [
                spec
                for spec in specs
                if not self._is_tool_hidden_in_game_lead(spec, lead_agent=lead_agent, idle_fallback=idle_fallback)
            ]
        # 话题匣无可用卡时动态过滤掉 talk_draw_cards，避免模型在空池下反复空抽
        if ctx is not None and not ctx.has_talk_cards:
            specs = [spec for spec in specs if str(getattr(spec, "full_name", "") or "") != TALK_DRAW_CARDS_TOOL_NAME]
        # 收播道别轮动态隐藏 rundown_control，与执行层只读闸门形成双保险，杜绝 live.ended 后再推进流程单
        if ctx is not None and ctx.signoff_window:
            specs = [spec for spec in specs if str(getattr(spec, "full_name", "") or "") != RUNDOWN_CONTROL_TOOL_NAME]
        # 定义附上下文计量归属（MCP / 内置工具），上下文面板据此分段；
        # 定义形状由工具域的 LLM 转换层统一生成（llm_defs）
        return [function_definition(spec, self._tool_registry.category_of(spec.full_name)) for spec in specs]

    @staticmethod
    def _is_tool_hidden_in_game_lead(spec: Any, *, lead_agent: str, idle_fallback: bool) -> bool:
        """判定游戏主控态或冷场兜底轮下是否应对主播隐藏某工具（不硬编码任何具体游戏名）。"""
        full_name = str(getattr(spec, "full_name", "") or "")
        tool_name = str(getattr(spec, "name", "") or "")
        provider = str(getattr(spec, "provider", "") or "")
        if full_name in _GAME_LEAD_HIDDEN_TOOLS:
            return True
        if idle_fallback:
            if full_name in _GAME_LEAD_IDLE_EXTRA_HIDDEN_TOOLS:
                return True
            if tool_name == "chat_send" or full_name.endswith("_chat_send"):
                return True
        if lead_agent and (
            full_name == f"{lead_agent}_chat_send" or (provider == lead_agent and tool_name == "chat_send")
        ):
            return True
        return False

    # ==================== 子模块委托 ====================

    # 参考装配方法已整体搬至 ReferenceAssembler（planner_reference.py）；Planner 保留同名
    # 薄委托入口，plan() 主循环与既有测试的调用方式不变。

    async def _collect_memory_cues(self, batch: List[Any], ctx: RoundContext) -> Any:
        return await self._reference._collect_memory_cues(batch, ctx)

    async def _load_opening_wrapup(self) -> Optional[Any]:
        return await self._reference._load_opening_wrapup()

    def _round_commitment_ids(self, cues: Any) -> Set[int]:
        return self._reference._round_commitment_ids(cues)

    def _round_archive_line_ids(self, cues: Any) -> Set[int]:
        return self._reference._round_archive_line_ids(cues)

    def _visible_guides(self) -> List[tuple[str, str]]:
        return self._reference._visible_guides()

    def _active_game_lead_agent(self) -> Optional[str]:
        return self._reference._active_game_lead_agent()

    def _resolve_speech_mode(self) -> str:
        return self._reference._resolve_speech_mode()

    def _read_talk_workbench(self, has_viewer_batch: bool, *, urgent_game: bool = False) -> str:
        return self._reference._read_talk_workbench(has_viewer_batch, urgent_game=urgent_game)

    async def _read_talk_cards(self, has_viewer_batch: bool) -> str:
        return await self._reference._read_talk_cards(has_viewer_batch)

    async def _has_available_talk_cards(self, talk_cards_text: str) -> bool:
        return await self._reference._has_available_talk_cards(talk_cards_text)

    async def _read_reference_tools(self, round_id: str) -> str:
        return await self._reference._read_reference_tools(round_id)

    async def _assemble_reference(
        self,
        batch: List[Any],
        history: Optional[List[Any]],
        rundown_text: Optional[str],
        forced: bool,
        proactive: bool,
        reminders: str = "",
        resume_replay: str = "",
        resume_gift_replay: str = "",
        opening_wrapup: str = "",
        game_events: Optional[List[str]] = None,
        fresh_game_chat: Optional[List[str]] = None,
        private_game_chat: Optional[List[str]] = None,
        overview: str = "",
        trigger_cause: Optional[TriggerCause] = None,
        memory_cues: Any = None,
        talk_workbench_text: str = "",
        talk_cards_text: str = "",
        ctx: Optional[RoundContext] = None,
    ) -> Tuple[Optional[str], Optional[str]]:
        return await self._reference._assemble_reference(
            batch,
            history,
            rundown_text,
            forced,
            proactive,
            reminders,
            resume_replay=resume_replay,
            resume_gift_replay=resume_gift_replay,
            opening_wrapup=opening_wrapup,
            game_events=game_events,
            fresh_game_chat=fresh_game_chat,
            private_game_chat=private_game_chat,
            overview=overview,
            trigger_cause=trigger_cause,
            memory_cues=memory_cues,
            talk_workbench_text=talk_workbench_text,
            talk_cards_text=talk_cards_text,
            ctx=ctx,
        )

    # 提示词区块方法搬至 PromptBlocks（planner_prompt_blocks.py），回复目标解析方法搬至
    # ReplyResolver（planner_resolve.py）；同样保留同名薄委托入口。

    def _render_system_prompt(self) -> Tuple[Optional[str], Optional[str]]:
        return self._prompt_blocks._render_system_prompt()

    def _render_game_rules(self) -> str:
        return self._prompt_blocks._render_game_rules()

    def _brief_text(self) -> str:
        return self._prompt_blocks._brief_text()

    def _collect_speech_history(self, history: Optional[List[Any]]) -> Optional[List[str]]:
        return self._resolver._collect_speech_history(history)

    # 回复调用方法搬至 ReplyInvoker（planner_invoke.py）；同样保留同名薄委托入口。

    async def _invoke_reply(
        self,
        args: Dict[str, Any],
        outcome: RoundOutcome,
        *,
        batch: Optional[List[Any]] = None,
        thinking: Optional[ThinkingStreamContext] = None,
        round_id: str = "",
        game_chat: Optional[List[str]] = None,
        speech_history: Optional[List[str]] = None,
        ctx: Optional[RoundContext] = None,
    ) -> tuple[str, RoundOutcome, bool]:
        return await self._invoker._invoke_reply(
            args,
            outcome,
            batch=batch,
            thinking=thinking,
            round_id=round_id,
            game_chat=game_chat,
            speech_history=speech_history,
            ctx=ctx,
        )

    async def _invoke_registry_tool(
        self,
        name: str,
        args: Dict[str, Any],
        round_id: str = "",
        source_dialogue: Optional[List[Dict[str, Any]]] = None,
        relay_without_input: bool = False,
        ctx: Optional[RoundContext] = None,
    ) -> str:
        return await self._invoker._invoke_registry_tool(
            name,
            args,
            round_id=round_id,
            source_dialogue=source_dialogue,
            relay_without_input=relay_without_input,
            ctx=ctx,
        )

    def _settle_round_game_chat(self, ctx: RoundContext) -> None:
        return self._invoker._settle_round_game_chat(ctx)
