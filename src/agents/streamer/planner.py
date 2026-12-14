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
   在回复指引里定下她对这件事的态度；措辞风格 ``$style_constraints`` 仍只注入 Replyer。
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
import re
from dataclasses import dataclass, replace
from functools import partial
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from pydantic import Field

from src.modules.config.schemas.base import BaseConfig
from src.agents.streamer import canonical
from src.agents.streamer import paid_viewers
from src.agents.streamer.delegation_workbench import DelegationWorkbench, observation_data
from src.agents.streamer.memory.refs import (
    ARCHIVE as MEMORY_REF_ARCHIVE,
    parse_loose as _parse_memory_ref,
)
from src.agents.streamer.memory.render import (
    render_archive_number,
    render_commitment_number,
    render_spoken_archive,
    render_spoken_memory,
)
from src.agents.streamer.mouth_reconcile import ReconcileVerdict
from src.agents.streamer.persona_rules import boundaries_line
from src.agents.streamer.plan import ReplyRoundAttachment, assistant_speech_lines
from src.agents.streamer.planner_context import PlannerAssembler, age_text
from src.agents.streamer.planner_reference import ReferenceAssembler
from src.agents.streamer.planner_render import (
    Intent,
    assemble_request_messages,
    render_observation,
    reply_last,
    step_extra_messages,
    tool_call_parts,
)
from src.agents.streamer.planner_types import PLANNER_PROFILE, RoundContext, RoundOutcome
from src.agents.streamer.game_now import GameNow
from src.modules.agents.delegation_board import Board
from src.agents.streamer.game_ledger import (
    GameLedger,
    answering_player,
    keep_recent_notes,
    mark_answered,
    sole_chat_player,
    sole_speaker_name,
)
from src.agents.streamer.timeline import GameEventBatch, PlayerNote
from src.modules.context import TransientImages, absorb_result_images, is_visual_caller
from src.modules.llm.capabilities import ProfileVisualCapabilityLookup, validate_llm_capability
from src.modules.agents.control import PROVIDER_NAME as FRAMEWORK_PROVIDER
from src.modules.agents.control import SuggestAttachment
from src.modules.llm.payload import response_to_assistant_message
from src.modules.logging import get_logger
from src.modules.utils.time_utils import now_ms
from src.modules.tools.llm_defs import function_definition
from src.modules.tools.models import ToolCallAttachment, ToolInvocation

from .room_state import RoomState
from .thinking_stream import ThinkingStreamContext
from .trigger_cause import (
    NO_INPUT_PROACTIVE_KINDS,
    TriggerCause,
    TriggerKind,
)

__all__ = ["Planner", "RoundOutcome"]


#: 社交事实工具的全名：注册了才在提示词里点名它（作废条款与主动窗行动选项）
SOCIAL_FACT_TOOL_NAME: str = "streamer_social_fact"
#: 场内记忆更正工具的全名：注册了才在主动窗行动选项里点名它
MEMORY_CORRECT_TOOL_NAME: str = "streamer_memory_correct"
#: 形象动作工具的全名：注册了才在主动窗行动选项与无游戏玩法段里点名它（皮套平台名单为空时不注册）
AVATAR_ACT_TOOL_NAME: str = "avatar_act"
#: 主播直发游戏公屏文字的工具全名：游戏公屏发言只有经它真实发送成功才算在游戏内已回
GAME_CHAT_SEND_TOOL_NAME: str = "minecraft_chat_send"
#: 游戏主控态下向主控游戏转达观众建议的工具全名（调用时随宿主 attachment 透传本回合观众原话）
FRAMEWORK_SUGGEST_TOOL_NAME: str = "framework_suggest"
#: 自备话题匣主动抽卡工具全名（卡池可用卡为 0 时动态从工具表隐藏，避免反复空抽）
TALK_DRAW_CARDS_TOOL_NAME: str = "talk_draw_cards"
#: 流程单控制工具全名（收播道别轮动态隐藏，防止 live.ended 后再推进流程单）
RUNDOWN_CONTROL_TOOL_NAME: str = "rundown_control"
#: 纯弹幕响应轮的轻量思考档位（压低端到端弹幕延迟，避免十余秒长思考）
_DANMAKU_REASONING_EFFORT: str = "low"
#: profile 已显式设为关思考时的取值集合（纯弹幕轮不得将其反升为 low）
_REASONING_DISABLED_EFFORTS: frozenset[str] = frozenset({"none", "off", "disabled"})
#: canonical 观众弹幕行尾的消息 ID 标签（透传给游戏侧原话时剥离内部 ID 噪声，保留昵称、坐标与物品名）
_ID_TAG_TAIL_RE = re.compile(r"\s*\[id:[^\]]+\]\s*$")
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

#: 作废条款里"记一条取代旧行的社交事实"那一步（模板变量 social_fact_step；工具没注册时为空串）
_SOCIAL_FACT_RETRACTION_STEP: str = (
    "若依据是本场游戏公屏里玩家说的话，再用 `streamer_social_fact` 把作废记成一条新事实，取代旧的那一行"
    "（观众弹幕的话不直接写跨场社交事实）。"
)

#: ReAct 循环默认步数上限（配置 planner_max_steps 可覆盖）。
_DEFAULT_MAX_STEPS: int = 8

#: 画面帧龄告警的最小间隔（毫秒）：断流告警限频，避免长冷场时逐窗刷日志
_STALE_WARN_INTERVAL_MS: int = 5 * 60 * 1000


class PlannerConfig(BaseConfig):
    """Planner 配置 Schema（构造期由装配方从 StreamerConfig 派生注入）。

    仅声明 Planner 直接使用的字段；装配方把 StreamerConfig 上的对应值
    （含从 proactive.cold_timeout_ms 折算的冷场阈值）抄录成构造参数，
    Planner 不再感知完整 Agent 配置形状。LLM profile 用途名
    （"planner"/"replyer"/"summary"）由 StreamerAgent 装配期硬编码，
    不作为配置字段透传。
    """

    planner_max_steps: int = Field(default=_DEFAULT_MAX_STEPS, title="决策最大步数")
    planner_recent_intents_max: int = Field(default=60, ge=0, title="回看最近几轮打算")
    planner_recent_relays_max: int = Field(default=4, ge=0, title="回看最近几次补充要求")
    reference_tools: List[str] = Field(default_factory=list, title="每轮自动参考的只读工具")
    # 主播多久没开口算冷场：超过后参考段出现【冷场】行，提示词据此把"找话说"设为默认。
    # 装配期取主动发言的冷场阈值（proactive.cold_timeout_ms），0 = 不提示
    cold_silence_ms: int = Field(default=45_000, ge=0, title="冷场提示阈值（毫秒）")


def _single_memory_ref(raw: Any, *, logger: Any) -> Optional[str]:
    """把 use_memory 收敛成一个编号文本。

    字符串原样返回（空串按没填）；数组只接受一个非空字符串元素——不同服务端
    对 string 参数的回传形态不一致，常见的是一元素数组。多元素、空数组与其他
    类型记日志后按没填处理。
    """
    if isinstance(raw, str):
        text = raw.strip()
        return text or None
    if isinstance(raw, list):
        items = [item for item in raw if isinstance(item, str) and item.strip()]
        if len(items) == 1:
            return str(items[0]).strip()
        if items:
            logger.warning(f"use_memory 传了 {len(items)} 个编号，一次只能点名一条，按没填处理：{raw!r}")
        return None
    if raw is not None:
        logger.warning(f"use_memory 的类型认不出（{type(raw).__name__}），按没填处理：{raw!r}")
    return None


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
    # 记忆摘要（每回合按台账快照重渲；空串 = 还没有可记的事）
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
    # 已启用的游戏工具面（提示行只在这些游戏里取承诺线索；不表示主播正在玩哪一个）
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
    # 出声前与嘴对账（候选台词, 起始时刻 -> 裁决）：本轮开窗后嘴说过话或命中已欢迎名单时做核对
    mouth_reconciler: Optional[Callable[[str, int], Awaitable[ReconcileVerdict]]] = None
    # 对账判定矛盾作废、需要退回 Planner 重想一步时，拉取本回合开窗后的最新事实快照（嘴说的话、新游戏事件、一句话现场）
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


#: 付费事件消息类型（礼物/醒目留言/上舰）：本批含此类事件时直接判回应观众，避免无 message_id 回退错绑游戏同伴
_PAID_MESSAGE_TYPES: frozenset[str] = frozenset({"gift", "super_chat", "guard"})


def _has_paid_event(batch: Optional[Sequence[Any]]) -> bool:
    """判断本轮消息批是否包含付费事件（礼物/醒目留言/上舰）。"""
    return any(str(getattr(msg, "message_type", "") or "").strip() in _PAID_MESSAGE_TYPES for msg in (batch or ()))


def _answers_danmaku(target: Any, danmaku: Sequence[Tuple[str, str]]) -> bool:
    """这句的回应目标对不对得上本回合一条弹幕：编号相等，或那条弹幕原文等于、包含这段目标。

    编号按 Planner 照抄的几种写法归一（``[id:m1]`` / ``id:m1`` / ``m1`` 都算 m1）：提示词让它
    照着 ``[id:…]`` 抄，只比裸编号会把回弹幕的这句误记成在回应玩家。
    对不上的不算在回弹幕：她拿游戏公屏上玩家的原话当回应目标时，这句在回玩家，不能因为本回合恰好也有
    弹幕就丢掉回应玩家，否则对他的承诺就平白落空。对不上时也不兜底到最后一条弹幕。
    """
    if not isinstance(target, str) or not target:
        return False
    message = canonical.normalize_message_id(target)
    return any(message == message_id or (text and target in text) for message_id, text in danmaku)


def _repeated_memory_error(number: str) -> str:
    """本场已提过的旧事被主动点名时退回给 Planner 的理由。"""
    return (
        f"{number} 这件事本场已经提过（记忆摘要里标着（本场已提过）），这句先不说：同一件旧事一场提一次就够，"
        "再提观众听着就是车轱辘话。换个话题再调用 streamer_reply，或者这一轮不说。"
        "观众或玩家问起这件事时照常点名：回观众时 target 指向那条弹幕，回玩家时 to_player 写他。"
        "这一窗只退这一次：再点名这一条会照常说出去。"
    )


def _mouth_contradicted_error(reason: str) -> str:
    """构思期间现场已变且嘴已先回应、原台词与最新情况矛盾时退回给 Planner 重想一步的理由。"""
    return (
        f"刚才构思这句台词期间游戏现场已变化且嘴已经先回应（{reason}），这句原话已过时未播出。"
        "请结合返回字段里的最新现场决定：还有新的话要补充就按新情况重新调用 streamer_reply，"
        "没有要补充的就直接结束本轮不说话。"
    )


def _viewer_message_in(target: Any, history: Sequence[Any]) -> bool:
    """回应目标是不是本场更早的一条观众消息（上一窗问的、这一窗才回）：编号对得上历史里观众发的那一行。

    游戏条目没有消息编号；只认观众发的（role 为 user），她自己的台词不算。
    """
    message_id = canonical.normalize_message_id(target) if isinstance(target, str) else ""
    if not message_id:
        return False
    for turn in history:
        role = getattr(getattr(turn, "role", ""), "value", getattr(turn, "role", ""))
        if role == "user" and str(getattr(turn, "message_id", "") or "") == message_id:
            return True
    return False


def _held_reply_words(args: Dict[str, Any]) -> Dict[str, str]:
    """被压住的那句话的原意（话题与指引），原样退回给 Planner 改。"""
    return {key: str(args.get(key) or "") for key in ("topic_summary", "reply_guidance")}


def _held_reply_error(arrangement: str) -> str:
    """同一步给游戏的安排没送到时，压住的那句话退回给 Planner 的理由。"""
    return (
        f"同一步里给游戏的安排（{arrangement}）没送到，这句先不说：嘴上宣布了、游戏里却没动，观众会看到对不上。"
        "被压住的原话在 held_reply，拒绝理由在 refusal。按理由改好安排再说；不改安排的话，"
        "换一句不提这个决定的说法再调用 streamer_reply。这一窗只压这一次，下一句照常说出去。"
    )


def _missing_game_chat_error(player_name: str) -> str:
    """回应游戏公屏玩家却尚未发游戏聊天时，退回口播的提示。"""
    return (
        f"玩家 {player_name} 是在游戏公屏说话，听不到直播口播，而本轮尚未成功调用 "
        f"{GAME_CHAT_SEND_TOOL_NAME} 在游戏里回字。这句口播先压住（原意在 held_reply）："
        f"若需要向对方回话，请先调用 {GAME_CHAT_SEND_TOOL_NAME} 把游戏内文字发进游戏公屏，再同一步或下一步调用 "
        "streamer_reply 收口直播口播；若判断只是无需回字的纯感叹，再次调用 streamer_reply 将直接放行出声。"
    )


class Planner:
    """主播 Agent 规划器：ReAct 循环（查→想→说）。

    非线程安全；仅在 StreamerAgent 的单一 asyncio 事件循环内使用。
    通过 ``plan()`` 方法驱动，**不订阅 EventBus**——它是 Agent 内部子组件。
    """

    #: Planner 专用系统提示词模板名（零表达人设注入）
    TEMPLATE_NAME: str = "amaidesu_planner_react"
    #: 委派型游戏守则模板名：有能接收委派的 Agent 时追加进【当前游戏的玩法】
    DELEGATE_RULES_TEMPLATE: str = "amaidesu_planner_delegate_rules"
    #: 没有任何游戏工具面时的玩法段基础句：明说舞台杂谈语境，模型不对不存在的游戏工具硬凑动作
    NO_GAME_RULES: str = (
        "当前没有启用任何游戏（舞台杂谈模式）：她在镜头前用虚拟形象和观众面对面聊天，没有游戏工具可用，"
        "不要安排她在游戏里动手，下文涉及游戏内行动、现场速览、背包与建筑的规则本场不适用；"
        "让她专心陪观众聊天。"
    )
    #: 无游戏玩法段的形象动作分句：avatar_act 注册了才追加
    NO_GAME_AVATAR_CLAUSE: str = "可配合情绪与偶尔的 avatar_act 肢体动作。"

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
        # （Agent 内部件，不进工具注册表；本回合工具回执也在此记账）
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

        # 参考装配子模块：provider 束沿用本类同一 env 原样传入；工具注册就绪检查注入本类方法，
        # 与提示词区块共用同一份判断
        self._reference = ReferenceAssembler(
            env=env,
            workbench=self.workbench,
            room_state=room_state,
            tool_registry=tool_registry,
            typed_config=self.typed_config,
            assembler=self._assembler,
            cold_silence_ms=self._cold_silence_ms,
            context_enabled=context_enabled,
            social_fact_tool_ready=self._social_fact_tool_ready,
            memory_correct_tool_ready=self._memory_correct_tool_ready,
            avatar_act_tool_ready=self._avatar_act_tool_ready,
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
            game_batch: 本轮新入账的游戏事件批次（决策回合边界批量追加进时间线的那一批；
                行文进状态事实块与新鲜语料，聊天原话随说话交给回复器，私聊只进本回合参考段）。
            reminders: 运营递话留言（【运营提醒】段注入参考块；消费即送达）。
            resume_replay: 续播重放的玩家游戏发言（【重启前可能还没回的话】段注入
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
        # 本回合轮次上下文装配（本轮新入账批次；回执随 ReAct 循环逐步累积，reply 交接时取全量）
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
            # 玩家扔来东西常在上一窗入账、这一窗才接话：回复器拿的是最近几分钟的，不只本回合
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
        # 记忆摘要每回合按台账快照重渲：接在系统提示词末尾，表没变时逐字节相同，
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
        # 本回合若由游戏待定夺唤醒、新入账突发遭遇/急事上报或有待回的游戏内聊天，按游戏急事通知工作台清空场外余温
        urgent_game = (
            (trigger_cause is not None and trigger_cause.kind is TriggerKind.GAME)
            or resolved_batch.has_urgent
            or GameLedger.has_urgent_events(resolved_batch.events)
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

            # 自然终止：LLM 不再调用任何工具 = 本轮不说话
            if not tool_calls:
                self._settle_round_game_chat(ctx)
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

    def _collect_speech_history(self, history: Optional[List[Any]]) -> Optional[List[str]]:
        """合成本回合回复器可见的已说台词（历史中的台词 + 实时口头流水里尚未入历史的近期台词）。"""
        base = assistant_speech_lines(history)
        if self._recent_speeches_provider is None:
            return base
        try:
            extra = [str(item).strip() for item in (self._recent_speeches_provider() or ()) if str(item).strip()]
        except Exception as exc:  # noqa: BLE001 - 外部流水异常不挡表达
            self.logger.warning(f"读本场已说台词流水失败，退回历史列表: {exc}", exc=True)
            return base
        if not extra:
            return base
        merged = list(base or [])
        for line in extra:
            if line not in merged[-8:]:
                merged.append(line)
        return merged

    async def _load_fresh_context(self, since_ms: int) -> Dict[str, Any]:
        """拉取本回合开窗后新到达的嘴台词、游戏事件与最新现场说明，附在退回观察里供 Planner 重想。"""
        if self._fresh_context_since is None:
            return {}
        try:
            data = await self._fresh_context_since(since_ms)
            return dict(data) if isinstance(data, dict) else {}
        except Exception as exc:  # noqa: BLE001 - 补拉新现场失败时不阻断退回本身
            self.logger.warning(f"拉取对账最新现场失败: {exc}", exc=True)
            return {}

    async def _resolve_use_memory(self, args: Dict[str, Any], ctx: RoundContext) -> Tuple[str, List[str]]:
        """解析 reply 的 use_memory：编号在本回合名单内才认，渲染成回复器档交回复器。

        返回（回复器档文本, 编号写法列表）。编号不在本回合记忆摘要或本批线索里、取不到那一条、
        或没注入对应查询时一律按没填处理并记日志——点名不打回，最多这句没用上旧事。
        """
        raw = args.get("use_memory")
        ref_text = _single_memory_ref(raw, logger=self.logger)
        if ref_text is None:
            return "", []
        parsed = _parse_memory_ref(ref_text)
        if parsed is None:
            self.logger.warning(f"use_memory 的编号认不出（{ref_text!r}）：只认 约#N / #N / N 与 档#N")
            return "", []
        kind, number = parsed
        if kind == MEMORY_REF_ARCHIVE:
            return await self._resolve_archive_ref(number, ctx)
        commitment_id = number
        if commitment_id not in ctx.memory_ids:
            self.logger.info(f"use_memory 的编号 {commitment_id} 不在本回合记忆摘要或本批线索里，忽略")
            return "", []
        if self._commitment_lookup is None:
            self.logger.debug("未注入承诺查询，use_memory 忽略")
            return "", []
        try:
            commitment = await self._commitment_lookup(commitment_id)
        except Exception as exc:  # noqa: BLE001 - 取不到就当没填，台词照常生成
            self.logger.warning(f"取承诺 {commitment_id} 失败，本轮不用旧事: {exc}", exc=True)
            return "", []
        if commitment is None:
            self.logger.info(f"承诺 {commitment_id} 不在了，use_memory 忽略")
            return "", []
        label = self._memory_labels.get(commitment_id) or "大家"
        spoken = render_spoken_memory(target_label=label, commitment=commitment)
        return spoken, [render_commitment_number(commitment_id)]

    def _repeated_archive_id(self, args: Dict[str, Any]) -> Optional[int]:
        """use_memory 点名的是本场已提过的档案行时返回它的编号，否则 None。

        承诺用上即从记忆摘要撤下，不在这里管；读不到已提过的名单时不拦，最多这一句又提一次。
        """
        if self._used_archive_ids_provider is None:
            return None
        ref_text = _single_memory_ref(args.get("use_memory"), logger=self.logger)
        parsed = _parse_memory_ref(ref_text) if ref_text is not None else None
        if parsed is None or parsed[0] != MEMORY_REF_ARCHIVE:
            return None
        try:
            used = {int(item) for item in self._used_archive_ids_provider() or ()}
        except Exception as exc:
            self.logger.warning(f"读本场已提过的档案行失败（这一句不拦复提）: {exc}", exc=True)
            return None
        return parsed[1] if parsed[1] in used else None

    def _reply_player_name(self, args: Dict[str, Any], ctx: RoundContext) -> str:
        """这句在回应游戏里的哪位玩家（口径见 :func:`answering_player`）；点名对不上时记一笔日志。"""
        written = str(args.get("to_player") or "").strip()
        # 本回合新到的加最近几分钟留着的都认：送礼常在上一窗入账、这一窗才谢
        name = answering_player(
            written, str(args.get("topic_summary") or ""), ctx.player_notes, self._recent_player_notes
        )
        if written and not name:
            self.logger.info(f"to_player 写的「{written}」不在最近找她的玩家里，不填回应对象")
        return name

    def _reply_player_identity(self, to_player: str, answering_player: str, ctx: RoundContext) -> Tuple[str, str]:
        """这句落库时记成在回应哪位玩家，(游戏, UUID)；记不下时两个空串。

        Planner 在 ``to_player`` 点了名、对得上最近找过她的玩家：按他的条目记（她谢送礼的乙，同窗甲在游戏公屏
        开口也记成回应乙，否则她接住乙的那句进不了玩家自述候选）；他的条目认不出是谁（没有 UUID）时不记。
        没点名时，回应的正是本回合唯一在游戏公屏开口的那位才记。
        """
        if not answering_player:
            return "", ""
        if to_player.strip():
            # 最近的条目在后：同名的取最新那条
            for note in reversed((*self._recent_player_notes, *ctx.player_notes)):
                if note.who == answering_player and note.uuid:
                    return note.game, note.uuid
            return "", ""
        if answering_player == sole_speaker_name(ctx.player_notes):
            return ctx.reply_player
        return "", ""

    def _answers_someone(self, line_id: int, answers_viewer: bool, answering_player: str, ctx: RoundContext) -> bool:
        """提过的旧事这一句再接算不算在回人：三种情形任一成立就不退回。

        回的是本场的一条观众弹幕（本回合的，或观众上一窗问、这一窗才回的）；这句在回应游戏里的一位玩家
        （``to_player`` 点名、对得上最近找过她的人，或没点名时话题摘要提到本回合唯一开口的那位——玩家在游戏公屏
        问起旧事、Planner 只在摘要里写了他，退回去她就换话题不答了）；这一条是本回合观众弹幕或玩家开口推上来
        的记忆线索。只是本回合有弹幕、有玩家开口不算：热闹时段几乎每回合都有，按这个放行，冷场时主动复提就拦不住了。
        """
        return answers_viewer or bool(answering_player) or line_id in ctx.asked_archive_ids

    async def _resolve_archive_ref(self, line_id: int, ctx: RoundContext) -> Tuple[str, List[str]]:
        """点名一行档案：在本回合名单里、取得到这一行，台词拿到它的标题（不带编号与原话）。"""
        if line_id not in ctx.archive_ids:
            self.logger.info(f"use_memory 的档案行编号 {line_id} 不在本回合记忆摘要或本批线索里，忽略")
            return "", []
        if self._archive_lookup is None:
            self.logger.debug("未注入档案行查询，use_memory 忽略")
            return "", []
        try:
            line = await self._archive_lookup(line_id)
        except Exception as exc:  # noqa: BLE001 - 取不到就当没填，台词照常生成
            self.logger.warning(f"取档案行 {line_id} 失败，本轮不用旧事: {exc}", exc=True)
            return "", []
        if line is None:
            self.logger.info(f"档案行 {line_id} 不在了，use_memory 忽略")
            return "", []
        spoken = render_spoken_archive(line)
        return (spoken, [render_archive_number(line_id)]) if spoken else ("", [])

    # ==================== 提示词与上下文 ====================

    def _render_system_prompt(self) -> Tuple[Optional[str], Optional[str]]:
        """渲染 ReAct 系统提示词，返回（提示词文本, 失败原因）。

        成功时失败原因为 None；失败时提示词为 None，失败原因随 outcome.error
        写进决策事件（本回合按 prompt_render_failed 静默收场）。
        """
        behavior_style_render = self._behavior_style or "（未配置行动准则，请依据直播间态势与对话历史自行决策）"
        # 人设是全程不变的稳定段，放系统提示词里吃前缀缓存；没配性格时如实说明，不编一个
        personality_render = self._personality or "（未配置性格描述，按直播间里她说过的话揣摩）"
        try:
            return (
                self._prompt_service.render(
                    self.TEMPLATE_NAME,
                    bot_name=self._bot_name,
                    personality=personality_render,
                    behavior_style=behavior_style_render,
                    boundaries_rule=self._boundaries_rule(),
                    inside_jokes=self._inside_jokes_block(),
                    game_rules=self._render_game_rules(),
                    social_fact_step=_SOCIAL_FACT_RETRACTION_STEP if self._social_fact_tool_ready() else "",
                ),
                None,
            )
        except Exception as e:
            self.logger.exception(f"渲染 Planner 系统提示词失败: {e}")
            return None, f"prompt_render_failed: {e}"

    def _social_fact_tool_ready(self) -> bool:
        """社交事实工具注册了没有：提示词里点名它的两处（作废条款、主动窗行动选项）只在注册时出现。"""
        return self._tool_registry is not None and self._tool_registry.has(SOCIAL_FACT_TOOL_NAME)

    def _memory_correct_tool_ready(self) -> bool:
        """场内记忆更正工具注册了没有：主动窗行动选项里只在注册时列出。"""
        return self._tool_registry is not None and self._tool_registry.has(MEMORY_CORRECT_TOOL_NAME)

    def _avatar_act_tool_ready(self) -> bool:
        """形象动作工具注册了没有：主动窗行动选项与无游戏玩法段里只在注册时点名它。"""
        return self._tool_registry is not None and self._tool_registry.has(AVATAR_ACT_TOOL_NAME)

    def _no_game_rules(self) -> str:
        """无游戏玩法段：基础句 + avatar_act 注册了才追加的形象动作分句。"""
        if self._avatar_act_tool_ready():
            return self.NO_GAME_RULES + self.NO_GAME_AVATAR_CLAUSE
        return self.NO_GAME_RULES

    @property
    def last_overview_text(self) -> str:
        """最近一轮决策前读取到的现场速览文本（供场内记忆更正工具核对现场回执）。"""
        return self._last_overview_text

    def _inside_jokes_block(self) -> str:
        """人物设定档案与老梗栏渲染：都放进「她是谁」一节，整场不随表变化，与人设一起吃前缀缓存。"""
        blocks: List[str] = []
        if self._persona_profile:
            blocks.append(
                f"{self._persona_profile}\n\n"
                "（以上设定档案是她自己的真实底子：自我介绍环节、相关话头展开、或观众问起她的来历/外形/身份时"
                "自然拿来聊；平时聊别的事时不硬扯设定词。）"
            )
        text = self._inside_jokes.strip()
        if text:
            blocks.append("## 直播间老梗（运营者写的；观众提起时才接，别自己翻出来，冷场时也别拿来凑话）\n" + text)
        return "\n\n".join(blocks)

    def _boundaries_rule(self) -> str:
        """「她是谁」一节末尾、AI 声明之后的边界栏一行（带前导空行）；人设里没写时为空串。

        观众刷屏哄她许诺（"下次线下见""以后都叫你老公"）时，房管写发言要点也得替她守住：
        人设里列了她不答应的事，就在 AI 声明旁边多一行"不答应的事：…"，并提醒发言要点里
        别替她答应、碰到就让她婉拒。措辞与多行折成一行的规则归 persona_rules，三条说话
        通路同源；没写（空串或只有空白）时整行省略，模板里不留空行。AI 声明写死在模板里，
        不受这里影响。
        """
        line = boundaries_line(self._boundaries)
        return f"\n\n{line}（发言要点里别替她答应这些事，碰到就让她婉拒）" if line else ""

    def _brief_text(self) -> str:
        """系统提示词末尾的记忆摘要（每决策回合按台账快照重渲；表没变时逐字节相同），没有可记的事时为空串。"""
        if self._brief_provider is None:
            return ""
        try:
            return (self._brief_provider() or "").strip()
        except Exception as exc:
            # 记忆摘要读不到只省这一段，不挡决策
            self.logger.warning(f"读取记忆摘要失败，本场系统提示词省略记忆摘要: {exc}", exc=True)
            return ""

    _NON_GAME_GUIDE_PROVIDERS: Tuple[str, ...] = ("avatar", "talk", "streamer", "rundown", "memory", "maigo")

    def _render_game_rules(self) -> str:
        """拼装【当前游戏的玩法】：各工具面的使用说明 + 委派型游戏的守则。

        说明来自注册表里对主播可见的各工具面（每个游戏 Agent 自己说这款游戏是
        委派型还是遥控型、该调哪些工具）；框架的委派工具面只在有能接收委派的
        Agent 时才给说明，这时再追加委派型游戏的完整守则（开始做事、补充要求、
        完成口径）。没有任何游戏说明时明说舞台杂谈模式，仍保留形象等非游戏说明。
        """
        guides = self._visible_guides()
        has_game = any(provider not in self._NON_GAME_GUIDE_PROVIDERS for provider, _text in guides)
        lines: List[str] = []
        if not has_game:
            lines.append(self._no_game_rules())
        lines.extend(f"- {text}" for _provider, text in guides)
        # 游戏自主主控态下 framework guide 已切换为观众建议说明，不再追加委派强杀守则
        if self._active_game_lead_agent() is None and any(provider == FRAMEWORK_PROVIDER for provider, _text in guides):
            lines.append(self._prompt_service.render(self.DELEGATE_RULES_TEMPLATE))
        return "\n".join(lines)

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

        ``mark_paid=True`` 时给付过费的观众行加「（付费观众）」标注——只在
        给规划器的请求里标（回复器与委派上下文不需要这个事实）。
        """
        paid_ids = ctx.paid_identities if ctx is not None else set()
        batch_messages = [
            canonical.batch_item_to_message(msg, paid=mark_paid and paid_viewers.identity_key(msg) in paid_ids)
            for msg in batch
        ]
        if not history:
            return batch_messages
        # 历史已由时间线控制在预算内（超预算的旧段换成了前情提要），这里原样映射
        history_messages = [canonical.turn_to_message(turn) for turn in canonical.trim_batch_echo(history, batch)]
        return history_messages + batch_messages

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
        """执行 reply 工具（经 ToolRegistry 统一调用）；成功时把产出并进 outcome 并返回 (观察, 更新后 outcome, replied=True)。

        统一调用路径：reply 与其他工具一样经 ``registry.invoke``（观测/停用/
        熔断复用既有机制，tool.result 事件照发）。本回合发言要点（thinking 回调/
        弹幕批/游戏聊天/状态事实块/她刚说过的台词）打包进 ``ReplyRoundAttachment``、
        随 ``ToolInvocation.attachment`` 传入——材料生命周期 = 调用生命周期，
        调用即弃，无跨轮残留。
        新颖自检（``is_novel`` 申报）在 reply 工具内部执行：打回以工具错误
        形态回到 ReAct 循环。
        """
        ctx = ctx or RoundContext()
        if self._tool_registry is None:
            return (
                json.dumps({"ok": False, "error": "reply 工具不可用（tool_registry 未注入）"}, ensure_ascii=False),
                replace(outcome, reply_failures=outcome.reply_failures + 1),
                False,
            )
        invoke_started_ms = now_ms()
        # 这句的回应目标对得上本回合一条弹幕（编号或原文）：对象是那位观众。即使本回合只有一位玩家在游戏公屏开口，
        # 也不记成在回应他——否则答应观众的事会被整理记到玩家头上。对不上的（拿游戏公屏原话当目标）照旧在回玩家
        answers_danmaku = _answers_danmaku(args.get("target"), ctx.danmaku)
        # 本批含付费事件（礼物/醒目留言/上舰）时直接判回应观众：付费礼物常无 message_id，
        # 绝不能因未命中弹幕编号而回退匹配游戏同伴名或绑定游戏玩家 UUID
        has_paid_event = ctx.has_paid_event or _has_paid_event(batch)
        # 回的是本场更早一窗的观众弹幕（上一窗问的、这一窗才回）同样是在回观众，不是在回游戏里的玩家
        answers_viewer = answers_danmaku or has_paid_event or _viewer_message_in(args.get("target"), ctx.history)
        answering_player = "" if answers_viewer else self._reply_player_name(args, ctx)
        # 本场已经提过的旧事又被点名、这句又不是在回人：先退回一次，让她换个话题。第 58 场 14 条旧事里
        # 8 条各提了两次，第二次全是冷场时主动点名的。每回合只退一次：退过还点名就照常说出去，免得一窗里
        # 接连被退、整窗哑掉；点名留着，这句照样记成提过、计进唠叨指标
        repeated = self._repeated_archive_id(args)
        if repeated is not None and not self._answers_someone(repeated, answers_viewer, answering_player, ctx):
            number = render_archive_number(repeated)
            if not ctx.memory_bounced:
                ctx.memory_bounced = True
                self.logger.info(f"{number} 本场已提过、没人问起，这句先退回")
                return (
                    json.dumps({"ok": False, "error": _repeated_memory_error(number)}, ensure_ascii=False),
                    replace(outcome, memory_repeat_bounces=outcome.memory_repeat_bounces + 1),
                    False,
                )
            self.logger.info(f"{number} 本回合已退回过一次，这句照常说（点名留着，照样记成提过）")
        # 回应对象是游戏公屏里开口且尚未回字的玩家，而本轮工具表有直发游戏公屏工具却还没成功发过文字时：
        # 在进入回复器渲染前先退回一次，让规划器先调用 minecraft_chat_send 把游戏内文字回出去再收口口播；
        # 同一轮仅拦截一次且要求还有剩余步数，若模型第二次仍直接调用 streamer_reply 则放行出声以免整窗静默。
        if (
            answering_player
            and self._has_unanswered_player_chat(answering_player, ctx)
            and self._has_round_tool(GAME_CHAT_SEND_TOOL_NAME, ctx)
            and not ctx.game_chat_sent
            and not ctx.game_chat_bounced
            and outcome.steps < self.max_steps
        ):
            ctx.game_chat_bounced = True
            held = _held_reply_words(args)
            self.logger.info(f"回应游戏公屏玩家「{answering_player}」前尚未成功发送游戏聊天，先退回一次口播")
            return (
                json.dumps(
                    {
                        "ok": False,
                        "error": _missing_game_chat_error(answering_player),
                        "held_reply": held,
                    },
                    ensure_ascii=False,
                ),
                outcome,
                False,
            )
        try:
            remembered, memory_ids = await self._resolve_use_memory(args, ctx)
            attachment = ReplyRoundAttachment(
                # 思考流回调只在调用单上活一次，不经 LLM、模型不可伪造
                thinking_callback=thinking.callback_for("replyer", 1) if thinking else None,
                # 点名的那条旧事（回复器档写法）：回复器只有它，没有编号与原话
                remembered=remembered,
                # 回复器要看到观众原话才能接上话
                round_batch=list(batch or []),
                # 游戏里有人搭话促发的一轮弹幕批是空的，原话同样交给回复器
                game_chat=list(game_chat or []),
                # 状态跃迁事实块：回复器的客观事实底稿（含本轮观察工具回执要点）
                state_facts=GameLedger.compose_facts(ctx.facts_text, self.workbench.round_receipts),
                # 她本回合开始前说过的台词：回复器据此看见自己刚说过什么（None = 本回合无历史可查）
                speech_history=speech_history,
                # 最近几分钟玩家找她的条目：谁在游戏公屏说了什么、谁冲她扔了什么，台词照这个归到人头上
                game_people=list(self._recent_player_notes),
                # 回应对象：Planner 在 to_player 点名的玩家；没点名时，本回合唯一在游戏公屏开口、话题摘要里又提到的那位
                reply_to=answering_player,
                speech_mode=ctx.speech_mode,
                familiarity_by_message_id=dict(ctx.familiarity_by_msg_id),
            )
            result = await self._tool_registry.invoke(
                ToolInvocation(
                    tool_name="streamer_reply",
                    arguments=args,
                    source="planner-react",
                    round_id=round_id,
                    caller_profile=PLANNER_PROFILE,
                    attachment=attachment,
                    invoking_agent="streamer",
                )
            )
        except Exception as e:
            self.logger.warning(f"reply 工具执行异常: {e}", exc=True)
            return (
                json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False),
                replace(
                    outcome,
                    reply_duration_ms=outcome.reply_duration_ms + now_ms() - invoke_started_ms,
                    reply_failures=outcome.reply_failures + 1,
                ),
                False,
            )
        outcome = replace(outcome, reply_duration_ms=outcome.reply_duration_ms + now_ms() - invoke_started_ms)

        if not result.success:
            return (
                json.dumps({"ok": False, "error": result.error_message or "reply 失败"}, ensure_ascii=False),
                replace(outcome, reply_failures=outcome.reply_failures + 1),
                False,
            )

        payload = dict(result.structured_content) if isinstance(result.structured_content, dict) else {}
        raw_speech = str(payload.get("speech") or "").strip()
        checked_ms = self._clock()
        if raw_speech and self._mouth_reconciler is not None:
            # 出声前第一道关口：对照本轮开窗后嘴说出口的话及本场已欢迎名单，拦住重复欢迎、重复反应与相邻矛盾
            verdict = await self._mouth_reconciler(raw_speech, ctx.started_ms)
            if verdict.action == "duplicate":
                self.logger.info(f"Planner 台词已被嘴覆盖或属重复欢迎，本轮不再出声: {raw_speech!r}")
                return (
                    json.dumps({"ok": True, "speech_delivered": False, "covered_by_mouth": True}, ensure_ascii=False),
                    replace(outcome, replied=False, silent_reason="mouth_covered", mouth_checked_ms=checked_ms),
                    True,
                )
            if verdict.action == "contradicted":
                if not ctx.mouth_bounced and outcome.steps < self.max_steps:
                    ctx.mouth_bounced = True
                    fresh_ctx = await self._load_fresh_context(ctx.started_ms)
                    ctx.started_ms = checked_ms
                    self.logger.info(
                        f"Planner 台词与本回合嘴/新事件矛盾（{verdict.reason}），退回按新现场重想一步: {raw_speech!r}"
                    )
                    return (
                        json.dumps(
                            {
                                "ok": False,
                                "error": _mouth_contradicted_error(verdict.reason),
                                "superseded_speech": raw_speech,
                                **fresh_ctx,
                            },
                            ensure_ascii=False,
                        ),
                        outcome,
                        False,
                    )
                self.logger.info(f"Planner 台词与最新现场矛盾且本回合不再重想，静默作废: {raw_speech!r}")
                return (
                    json.dumps({"ok": False, "error": verdict.reason or "台词已过时"}, ensure_ascii=False),
                    replace(outcome, replied=False, silent_reason="mouth_superseded", mouth_checked_ms=checked_ms),
                    True,
                )
            if verdict.action == "trim":
                payload = {**payload, "speech": verdict.speech}

        emotion = payload.get("emotion") if isinstance(payload.get("emotion"), dict) else {}
        metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
        reply_to = args.get("target")
        raw_card_id = metadata.get("use_card_id", args.get("use_card_id"))
        parsed_card_id: Optional[int] = None
        if raw_card_id is not None and not isinstance(raw_card_id, bool):
            try:
                parsed_card_id = int(raw_card_id)
            except (TypeError, ValueError):
                parsed_card_id = None
        outcome = replace(
            outcome,
            replied=True,
            speech=payload.get("speech"),
            emotion=emotion.get("name"),
            emotion_intensity=emotion.get("intensity", 0.5),
            reply_payload=payload,
            target=metadata.get("target") or args.get("target"),
            topic_summary=str(args.get("topic_summary", "") or ""),
            reply_guidance=str(args.get("reply_guidance", "") or ""),
            topic_tag=str(args.get("topic_tag", "") or ""),
            reply_to=reply_to if isinstance(reply_to, str) and reply_to else None,
            memory_refs=memory_ids,
            # 落库的"回应哪位玩家"和交给回复器的回应对象同一口径：点了名的按他记，没点名时是本回合唯一开口的那位
            reply_player=self._reply_player_identity(str(args.get("to_player") or ""), answering_player, ctx),
            mouth_checked_ms=checked_ms,
            beat_done=bool(metadata.get("beat_done") or args.get("beat_done") is True),
            use_card_id=parsed_card_id,
        )
        # 口播送出且回应对象是游戏里的某位玩家时：仅当本轮已真实成功发送游戏公屏文字，才把他的游戏公屏发言标已接过；
        # 单独口播只消费投掷送礼等肢体动作，绝不把尚未在游戏聊天栏实际回字的游戏公屏话误标为已接过
        if answering_player:
            self._recent_player_notes = mark_answered(
                self._recent_player_notes,
                answering_player,
                include_chat=ctx.game_chat_sent,
                include_actions=True,
            )
            ctx.player_notes = mark_answered(
                ctx.player_notes,
                answering_player,
                include_chat=ctx.game_chat_sent,
                include_actions=True,
            )
            if ctx.game_chat_sent:
                ctx.answered_chat_players.add(answering_player)
        # 话说出口了才记下这轮的打算；表达失败或被净化丢弃的不算，观众没听到
        self.workbench.note_intent(
            Intent(
                at_ms=now_ms(),
                topic_summary=outcome.topic_summary,
                reply_guidance=outcome.reply_guidance,
                topic_tag=outcome.topic_tag,
                speech=str(payload.get("speech") or ""),
            )
        )

        self.logger.info(f"Planner ReAct 收尾：reply 成功 (target={outcome.target!r}, steps={outcome.steps})")
        return json.dumps({"ok": True, "speech_delivered": True}, ensure_ascii=False), outcome, True

    async def _invoke_registry_tool(
        self,
        name: str,
        args: Dict[str, Any],
        round_id: str = "",
        source_dialogue: Optional[List[Dict[str, Any]]] = None,
        relay_without_input: bool = False,
        ctx: Optional[RoundContext] = None,
    ) -> str:
        """经 ToolRegistry 执行工具调用，返回观察 JSON 文本。

        委派型游戏的两个框架工具名（framework_delegate / framework_prompt）整体
        委托给"手头的事"工作台受理——状态迁移规则在其拦截规则表里，不在本循环。
        其余工具走本方法：视觉调用方且工具结果带图时，图经 absorb_result_images
        入库换句柄、登记到易逝图，下一步请求时挂在序列最后让模型看一次；
        观察文本里图位是占位说明。
        """
        if self._tool_registry is None:
            return json.dumps({"ok": False, "error": "tool_registry 未注入"}, ensure_ascii=False)
        if self.workbench.handles(name):
            return await self.workbench.handle(
                name,
                args,
                round_id=round_id,
                caller_profile=PLANNER_PROFILE,
                source_dialogue=source_dialogue,
                relay_without_input=relay_without_input,
                on_result=partial(absorb_result_images, self._transient_images, self._llm_service, PLANNER_PROFILE),
            )
        attachment: Optional[ToolCallAttachment] = None
        if name == FRAMEWORK_SUGGEST_TOOL_NAME and source_dialogue:
            # 游戏主控态下转达观众建议时，经宿主 attachment 附带本回合观众原话，保证精确坐标与物品名逐字送达且不污染工具 Schema
            suggest_lines = self._suggest_source_dialogue(source_dialogue)
            if suggest_lines:
                attachment = SuggestAttachment(source_dialogue=suggest_lines)
        try:
            result = await self._tool_registry.invoke(
                ToolInvocation(
                    tool_name=name,
                    arguments=args,
                    source="planner-react",
                    round_id=round_id,
                    caller_profile=PLANNER_PROFILE,
                    attachment=attachment,
                    invoking_agent="streamer",
                )
            )
        except Exception as e:
            self.logger.warning(f"工具 '{name}' 执行异常: {e}", exc=True)
            return json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False)
        absorb_result_images(self._transient_images, self._llm_service, PLANNER_PROFILE, name, result)
        if result.success:
            data = observation_data(result)
            # 直发游戏公屏工具返回 dict 经外层包装后可能带 success=False，需核对业务载荷确认真实发出去才计入已发
            if name == GAME_CHAT_SEND_TOOL_NAME and self._is_game_chat_send_succeeded(result):
                if ctx is None:
                    ctx = RoundContext()
                ctx.game_chat_sent = True
            # 本轮回执进状态素材：reply 交接时的状态跃迁事实块从这里取观察工具的关键字段
            self.workbench.note_receipt(name, data)
        else:
            data = {"ok": False, "error": result.error_message or "工具执行失败"}
        return render_observation(data)

    @staticmethod
    def _suggest_source_dialogue(source_dialogue: Optional[List[Dict[str, Any]]]) -> List[str]:
        """从本回合来源对话提取透传给 framework_suggest 的原话行（优先保留观众弹幕，剥离尾部消息 ID 噪声）。"""
        if not source_dialogue:
            return []
        viewer_lines: List[str] = []
        fallback_lines: List[str] = []
        for entry in source_dialogue:
            if not isinstance(entry, Mapping):
                continue
            raw = str(entry.get("content") or "").strip()
            if not raw:
                continue
            cleaned = _ID_TAG_TAIL_RE.sub("", raw).strip()
            if not cleaned:
                continue
            if entry.get("role") == "user":
                viewer_lines.append(cleaned)
            else:
                fallback_lines.append(cleaned)
        return viewer_lines if viewer_lines else fallback_lines

    def _has_round_tool(self, tool_name: str, ctx: RoundContext) -> bool:
        """本轮请求的工具表里是否存在指定工具（未走 plan 入口的单测按实时工具表兜底）。"""
        if ctx.tool_names is not None:
            return tool_name in ctx.tool_names
        return any(isinstance(item, Mapping) and item.get("name") == tool_name for item in self._build_tool_list())

    def _has_unanswered_player_chat(self, who: str, ctx: RoundContext) -> bool:
        """指定玩家在最近或本回合互动条目里，是否仍有未在游戏公屏回复过的游戏公屏发言。"""
        if not who:
            return False
        return any(
            note.who == who and note.said and not note.answered
            for note in (*self._recent_player_notes, *ctx.player_notes)
        )

    def _settle_round_game_chat(self, ctx: RoundContext) -> None:
        """本轮已真实成功发出游戏公屏文字但未走口播点名结算时，将该轮待回的游戏公屏发言标为已回。"""
        if not ctx.game_chat_sent or ctx.answered_chat_players:
            return
        targets = {note.who for note in ctx.player_notes if note.said and not note.answered and note.who}
        if not targets:
            targets = {note.who for note in self._recent_player_notes if note.said and not note.answered and note.who}
        for who in targets:
            self._recent_player_notes = mark_answered(
                self._recent_player_notes, who, include_chat=True, include_actions=False
            )
            ctx.player_notes = mark_answered(ctx.player_notes, who, include_chat=True, include_actions=False)
            ctx.answered_chat_players.add(who)

    @staticmethod
    def _is_game_chat_send_succeeded(result: Any) -> bool:
        """核对游戏公屏发送工具是否真实业务成功：外层执行成功且返回载荷显式带 ``success is True``。"""
        if not getattr(result, "success", False):
            return False
        structured = getattr(result, "structured_content", None)
        if isinstance(structured, Mapping):
            return structured.get("success") is True
        content = getattr(result, "content", "")
        if isinstance(content, str) and content.strip():
            try:
                parsed = json.loads(content)
            except ValueError:
                return False
            if isinstance(parsed, Mapping):
                return parsed.get("success") is True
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
