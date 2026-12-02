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
import base64
import inspect
import json
import re
import time
import uuid
from collections import Counter, deque
from collections.abc import Callable
from copy import deepcopy
from typing import Any, Awaitable, ClassVar, Deque, Dict, Iterable, List, Literal, Mapping, Optional, Sequence, Tuple

from src.agents.minecraft.attention_material import AttentionMaterialPublisher
from src.agents.minecraft.attention_matrix import items_tossed_line
from src.agents.minecraft.chat_attribution import format_chat_sender
from src.agents.minecraft.chat_gate import DEFAULT_BATCH_WINDOW_MS, MinecraftChatGate
from src.agents.minecraft.chosen_death import is_suicide_ability
from src.agents.minecraft.commentary_guard import CommentaryPremiseGuard, GuardRejection, is_exempt
from src.agents.minecraft.context import (
    FACTS_KEY,
    INSTRUCTION_KEY,
    STATE_KEY,
    MinecraftHistoryCompactor,
    close_interrupted_calls,
    invalidate_world_summaries,
    is_pinned_message,
    json_text,
    prune_sent_chat_supplements,
    strip_unsendable,
    trim_task_instructions,
)
from src.agents.minecraft.context_fold import (
    FOLD_GUIDE_FALLBACK,
    RECALL_HINT,
    RECALL_MAX_CHARS,
    STOW_MIN_TOKENS,
    FoldProposal,
    fold_lines,
    propose_folds,
)
from src.agents.minecraft.creature_book import CreatureBook, creature_from_record, creature_record
from src.agents.minecraft.delegation_book import DelegationBook
from src.agents.minecraft.drawing import DrawingBuilder
from src.agents.minecraft.furnace_wait import TIMER_DUE, FurnaceWaits
from src.agents.minecraft.goal_ledger import (
    GoalLedger,
    finish_notice,
    goal_failure_line,
    goal_label,
    pause_notice,
    use_air_misuse_hint,
)
from src.agents.minecraft.wait_progress import ActiveTimer, Coords, WaitProgress, self_coords, watchdog_wakeup_notice
from src.agents.minecraft.glance import (
    RememberedPlacesCache,
    glance_brief,
    glance_scene,
    glance_self,
    glance_world_memory,
    glance_worth_seeing,
    nearest_places,
    online_player_names,
    self_position,
    visible_nearby_player_names,
)
from src.agents.minecraft.goals import GoalWatch
from src.agents.minecraft.interaction_throttle import InteractionThrottle, player_key_of
from src.agents.minecraft.known_places import KNOWN_PLACES_KEY, build_known_places_catalog, short_dimension_name
from src.agents.minecraft.lead_mode import (
    LEAD_MODE_PROMPT_SECTION,
    SILENCE_NUDGE_PREFIX,
    WRAPUP_CANCELLED_NOTICE_PREFIX,
    WRAPUP_NOTICE_PREFIX,
    SpokenEchoBuffer,
    clean_segment_notes,
    format_lead_handover_brief,
    format_rundown_nudge_notice,
    format_rundown_update_notice,
    format_silence_nudge_notice,
    format_suggestion_message,
    format_wrapup_notice,
)
from src.agents.minecraft.maicraft import (
    AWAITING_ANSWER,
    EVENTS,
    EXECUTE,
    HOST_ONLY_TOOLS,
    LOOKUP,
    OBSERVE,
    PAUSED,
    PROVIDER,
    REMEMBER,
    GOAL,
    GoalRun,
    MaicraftReply,
    events_page_of,
    goal_id_of_ledger,
    goal_run_of,
    reply_of,
)
from src.agents.minecraft.mod_facts import WorldMiningFacts
from src.agents.minecraft.notice_router import (
    GAME_NOT_CONNECTED,
    LIVE_NOT_ACTIVE,
    MAX_BATCH_BODY_EVENTS,
    PROMPT_SOURCE_LABELS,
    attention_notice,
    body_notice_content,
    interaction_notice,
    route_body_event,
)
from src.agents.minecraft.others_food import OTHERS_FOOD_TAKEN, FoodTakenLog, food_taken_of
from src.agents.minecraft.others_things import OTHERS_THINGS_TOUCHED, OthersThingsLog, others_things_of
from src.agents.minecraft.others_things import spoken_line as others_things_line
from src.agents.minecraft.picture import (
    PICTURE_NOT_DESCRIBED,
    PictureBudget,
    is_picture_call,
    picture_images,
    picture_question,
    read_clean_photo_file,
)
from src.agents.minecraft.place_marks import NearPlaceTracker, PlaceMark, place_change_of
from src.agents.minecraft.player_body_language import PLAYER_BODY_LANGUAGE
from src.agents.minecraft.player_interactions import (
    SelfChatLog,
    SparOpponents,
    build_player_alias_index,
    player_of,
    spar_interaction,
)
from src.agents.minecraft.short_term_memory import SessionShortTermMemory
from src.agents.minecraft.skill_support import SkillSupport
from src.agents.minecraft.social_rules import SOCIAL_RULES_MSG_KEY, WORLD_SOCIAL_RULES_KEY, WorldSocialRulesCache
from src.agents.minecraft.solo_pacing import SoloPacingTracker
from src.agents.minecraft.sparring import spar_outcome_line
from src.agents.minecraft.state import MinecraftAgentState, MinecraftInstruction, WakeEvenIdle
from src.agents.minecraft.stop_receipt import GoalStopOutcome, cancel_receipt, stop_goal_label, stop_receipt
from src.agents.minecraft.tools import MaicraftMcpProvider, MinecraftToolProvider
from src.agents.minecraft.wake_queue import WakeQueue, opens_task
from src.agents.minecraft.work_log_snapshot import build_snapshot, unavailable_snapshot
from src.agents.minecraft.world_identity import WorldChange, WorldIdentity, world_ref_of
from src.modules.agents.base import AgentState, BaseAgent
from src.modules.agents.delegation_text import is_chat_prompt
from src.modules.agents.lead import LeadCoordinator, LeadHandoverContext
from src.modules.context import (
    BackgroundCheckpoint,
    ContextFolds,
    FoldPacer,
    PrefixGuard,
    TokenCounter,
    TransientImages,
    absorb_result_images,
    is_visual_caller,
)
from src.modules.llm.capabilities import ProfileVisualCapabilityLookup, validate_llm_capability
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.agents import AgentRepliedPayload
from src.modules.events.payloads.game import GameCommentaryRejectedPayload, GamePayload
from src.modules.events.payloads.game_chat import GameChatPayload, GameSelfChattedPayload
from src.modules.events.payloads.game_place import GamePlacePayload
from src.modules.events.payloads.live import LiveEndedPayload, LiveStartedPayload
from src.modules.events.payloads.tasks import TaskChangedPayload
from src.modules.logging import get_logger
from src.modules.llm.context_meter import SECTION_SKILLS
from src.modules.llm.errors import UnsendableRequestError
from src.modules.llm.payload import response_to_assistant_message
from src.modules.skills import SkillLibrary
from src.modules.storage.repos.learned_skills import LearnedSkillRepo
from src.modules.tools.conversation import to_conversation_view
from src.modules.tools.llm_defs import function_definition
from src.modules.tools.models import ToolExecutionResult, ToolInvocation, ToolSpec
from src.modules.tools.registry import ToolRegistry
from src.modules.types.game_situation import GameSituation
from src.modules.utils.time_utils import now_ms
from src.modules.vision.image_store import get_image_store
from src.modules.vision.look_at_screen import LOOK_AT_SCREEN_SPEC
from src.modules.vision.vlm_reader import LlmVisionTextReader

from .config import MinecraftConfig

__all__ = ["MinecraftAgent"]

# 可见名单里有、但不交给游戏 Agent 模型的工具：事件流只给宿主读；截桌面的工具截的是整块显示器
# （直播时多半是 OBS 或控制台，还带着聊天栏和别的窗口），看游戏画面用 MaiCraft 的 observe(picture)。
# 截桌面的工具本身和它的可见名单不动，文字冒险等别的 Agent 照用
_NOT_FOR_MODEL = HOST_ONLY_TOOLS | {LOOK_AT_SCREEN_SPEC.full_name}

# 游戏决策使用独立用途。
MINECRAFT_PROFILE = "minecraft"
# 生物名册落库时的游戏标识（与发出的游戏事件同一个）
_GAME = "minecraft"

# 模型调用失败、身体停下时主播看一眼读到的说法（她本人的口吻）：暂时性失败再派一次活就会重试；
# 游戏侧模型因余额、鉴权或持续连不上而彻底用不了时，明说派活没用、等运营处理，免得主播反复重派撤单；
# 请求发不出去且换回执、重开对话都补救不了时，再派活也是同一个结果
_FAULT_RETRY = "身体出故障了，暂时动不了；再派一次活它会重新试"
_FAULT_FATAL_MODEL = "游戏那边现在动不了，派活没用，等运营处理"
_FAULT_STUCK = "身体出故障了，动不了；重新派活也没用，得等后台修好"
_FATAL_FAULT_REASON_WORDS: Dict[str, str] = {
    "balance": "余额不足",
    "auth": "鉴权失败",
    "unreachable": "连不上",
}
# 模型没交付就停下时代发给主播的那句：只说停了、没交付，做没做完不替它下结论
UNDELIVERED_REPORT_MESSAGE = "游戏那边停了，没交付结果，做没做完不确定"
# 在做委派却没调交付就停下时先给模型的一次提醒：做完了交付、没做成报卡住，第二次还不交付才记停了没交付
DELIVERY_REMINDER = "[还没交付] 做完了就用 minecraft_report 交付（delivery），没做成就报卡住（escalation）。"
# 收到非聊天类补充要求、且手上已有在做委派时的机械兜底提醒：防补充要求把已做完的原单悄悄换成另一件新活
SUPPLEMENT_DELIVERY_REMINDER = (
    "\n[交付提醒] 若原委派要的结果其实已经达成，先用 minecraft_report(kind=delivery) 交付结单，"
    "不要把新的一件事混在已做完的旧单里继续；仍属同一件事的要求再接着推进。"
)
# 游戏公屏回话的模式判据：未显式加 [聊天回话] 抬头、但正文是标准游戏公屏回话句式时同样按聊天回话认，不附交付提醒
_CHAT_REPLY_MARKERS = ("在游戏聊天里回", "在游戏公屏回", "在游戏公屏回")
# 同一个问题没人答、接着做又挂回等定夺满这么多次后，计时到点不再叫醒续原任务，只等主播回答：
# 每次叫醒至少两次模型调用，模型每批都给自己挂计时的话会一直周期性空转
MAX_REHOLDS_PER_QUESTION = 2
# 卡住时问主播的问题还没人答、被计时或决策叫醒接着做的这一批，停下前的提醒：还在等那个回答就直接停，不必重报
DELIVERY_REMINDER_WHILE_WAITING = (
    "[还没交付] 做完了就用 minecraft_report 交付（delivery）；遇到新的卡点就报卡住（escalation），换成新的问题；"
    "还卡在原来那个问题上、等主播回答，就直接停下。"
)
# 活跃任务旁听游戏公屏通知的短时间去重窗（毫秒）：仅抑制几秒内的重复回声，超时或换新任务后允许玩家再喊同一指令
_CHAT_NOTICE_DEDUP_WINDOW_MS = 5_000
# 非死亡服务器系统提示的去重节流窗口（秒）：首次立即入队，同前缀/同内容在窗口内合并计数，避免插件刷屏撑爆上下文
_SYSTEM_CHAT_THROTTLE_WINDOW_S = 15.0
_SYSTEM_CHAT_PREFIX_LEN = 40
# 纯进退服系统消息键前缀与常见中英文纯进退服文本正则（仅过滤进退服噪声，不拦截权限/领地/插件反馈）
_SYSTEM_JOIN_LEAVE_KEY_PREFIXES = ("multiplayer.player.joined", "multiplayer.player.left")
_SYSTEM_JOIN_LEAVE_TEXT_RE = re.compile(
    r"^(?:[\[\(]?[+-][\]\)]?\s*\S+|\S+(?:\s*\([^)]+\))?\s*(?:joined the game|left the game|加入了游戏|退出了游戏|离开了游戏)\s*[.。!！]?)$",
    re.IGNORECASE,
)
_SYSTEM_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")
# 抗折叠钉住规矩固定层消息标记：挂在固定层（带 FACTS_KEY），随 minecraft_rules 变动原地刷新
PINNED_RULES_MSG_KEY = "_minecraft_pinned_rules"

# 折叠块保留人类原话的体积上限：单条 120 字、单块最多 6 条、总长不超过 500 字
_PRESERVED_LINE_MAX_CHARS = 120
_PRESERVED_MAX_LINES = 6
_PRESERVED_MAX_TOTAL_CHARS = 500
_MSG_REF_PREFIX_RE = re.compile(r"^\[m\d+\]\s*")
# 游戏主控态拉取被动 [脑中闪过] 线索的单次短超时保护（毫秒），绝不阻塞慢嵌入拖慢行动步
_DEFAULT_PASSIVE_CUE_TIMEOUT_MS = 250
# 实时游戏公屏发言人别名索引缓存有效期（秒）：减少高频公屏查库，兼顾运营在记忆页调整称呼后的时效
_PLAYER_ALIAS_CACHE_TTL_S = 60.0


def _message_plain_text(content: Any) -> str:
    """把消息 content 提取为纯文本（兼容字符串与多段文本列表）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for part in content:
            if isinstance(part, Mapping) and part.get("type") == "text":
                parts.append(str(part.get("text", "")))
        return "".join(parts)
    return ""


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


def _is_system_join_leave_noise(content: str, message_key: str) -> bool:
    """判断一条系统消息是否为纯玩家进退服提示噪声。"""
    if message_key and message_key.startswith(_SYSTEM_JOIN_LEAVE_KEY_PREFIXES):
        return True
    cleaned = " ".join((content or "").split())
    if not cleaned:
        return True
    return bool(_SYSTEM_JOIN_LEAVE_TEXT_RE.match(cleaned))


def _system_chat_throttle_key(content: str, message_key: str) -> str:
    """为服务器系统提示生成节流归并键：把坐标/数字归一化并取稳定前缀，让同类连续刷屏归为一组。"""
    normalized = _SYSTEM_NUMBER_RE.sub("#", " ".join((content or "").split()))
    prefix = normalized[:_SYSTEM_CHAT_PREFIX_LEN]
    if message_key:
        return f"{message_key}|{prefix}"
    return prefix


# 对话发不出去、按任务事实重开时给模型的说明
_RESTART_NOTICE = (
    "[系统] 上一段对话里有内容发不出去，已经整段丢掉。上面是原指令、待办与目标记录，下面是宿主刚读的现场；"
    "按这些接着做，之前看过的东西要用就重新查。"
)


def _places_view_unknown_to_mod(reply: MaicraftReply) -> bool:
    """旧版 Mod 是否还不认识 ``observe(what="places")`` 视图：不认识时按 ``invalid_parameter`` 退回，
    错误明细里点名了 ``what`` 或 ``places``；别的失败（不在世界里、连接断开等）不做退回重试。
    """
    if reply.error_code != "invalid_parameter":
        return False
    raw_text = json.dumps(reply.raw, ensure_ascii=False)
    return "what" in raw_text or "places" in raw_text


# 成功后会变更世界设施短目录的能力短名：直接改写地点/建筑/机器档案，及显式带 save_archive 的设计/勘察能力
_KNOWN_PLACES_DIRECT_MUTATE_ABILITIES = frozenset({"remember", "build", "machine_build"})
_KNOWN_PLACES_ARCHIVE_MUTATE_ABILITIES = frozenset({"design", "machine_inspect"})


def _ability_short_name(ability: str) -> str:
    """提取去掉命名空间前缀的能力短名（如 ``maicraft:remember`` → ``remember``）。"""
    return str(ability or "").strip().rsplit(":", 1)[-1].lower()


def _mutates_known_places(ability: str, arguments: Optional[Mapping[str, Any]] = None) -> bool:
    """判断一次能力调用成功后是否可能变更世界设施短目录（需作废缓存并触发重读）。"""
    short = _ability_short_name(ability)
    if short in _KNOWN_PLACES_DIRECT_MUTATE_ABILITIES:
        return True
    if short not in _KNOWN_PLACES_ARCHIVE_MUTATE_ABILITIES:
        return False
    if not isinstance(arguments, Mapping):
        return False
    goal = arguments.get("goal")
    params = goal.get("parameters") if isinstance(goal, Mapping) else None
    if not isinstance(params, Mapping):
        return False
    return bool(params.get("save_archive"))


# 游戏公屏单条消息温和提醒的字数阈值（非阻断）：超过该字数时在 maicraft_execute 返回的 notes 附轻提醒
PUBLIC_CHAT_SOFT_LENGTH_LIMIT = 45
# 游戏公屏自动按句界拆发的阈值、单段期望宽度与最大分片数（<= MaiCraft CutIns 排队上限 4，留出 1 槽余量）
PUBLIC_CHAT_SPLIT_THRESHOLD = 55
PUBLIC_CHAT_CHUNK_TARGET_CHARS = 42
PUBLIC_CHAT_MAX_CHUNKS = 3
PUBLIC_CHAT_MIN_CHUNK_CHARS = 8
# 宿主自动拆发附加提示的识别前缀（用于避免外层吸收阶段重复追加普通超长提醒）
_PUBLIC_CHAT_SPLIT_NOTE_MARKER = "宿主已按句界拆成"
# 强句末标点与次级停顿标点（按自然语流切分超长游戏公屏，零额外 LLM 成本）
_STRONG_SENTENCE_SPLIT_RE = re.compile(r"[^\n。！？!?…]+(?:[。！？!?…]+[”’」』）)\]]*)?|\n+")
_SECONDARY_CLAUSE_SPLIT_RE = re.compile(r"[^；;，,、：:]+(?:[；;，,、：:]+[”’」』）)\]]*)?")
# MaiCraft ChatTask 仅在非命令普通公屏消息实际提交成功后才写入 attempts 的固定标识
_CHAT_SUBMITTED_ATTEMPT_TRIED = "提交聊天"
# 已记账 sequence 目标的去重保留上限（防止回复与事件流两头重复提取同一 sequence 的公屏发言）
_MAX_ANNOUNCED_SEQUENCE_CHATS = 64
# 翻页读回被折叠 /attempts 证据时的安全页数上限
_MAX_FOLDED_ATTEMPTS_PAGES = 20
# 递归提取 sequence 嵌套步骤时的安全深度上限
_MAX_SEQUENCE_GOAL_DEPTH = 8


def _read_chat_goal_message(goal: Mapping[str, Any]) -> Optional[str]:
    """从 ``chat`` 目标中读取消息文本：优先 ``parameters.message``，缺失时兼容顶层快捷字段 ``goal.message``。"""
    params = goal.get("parameters")
    if isinstance(params, Mapping):
        raw_param_msg = params.get("message")
        if isinstance(raw_param_msg, str):
            return raw_param_msg
    raw_shortcut = goal.get("message")
    if isinstance(raw_shortcut, str):
        return raw_shortcut
    return None


def _extract_public_chat_messages_from_goal(goal: Any, *, _depth: int = 0) -> List[str]:
    """从 ``maicraft_execute`` 的 goal 参数提取待发普通游戏公屏正文（支持直接 chat 与 sequence 内嵌 chat）。

    同时兼容 ``parameters.message`` 与顶层快捷字段 ``goal.message``；
    排除对指定实体说话（携带非空 ``target``）、空白文本以及以 ``/`` 开头的游戏命令或私聊命令，
    只覆盖普通游戏公屏消息。
    """
    if _depth > _MAX_SEQUENCE_GOAL_DEPTH or not isinstance(goal, Mapping):
        return []
    short = _ability_short_name(str(goal.get("ability") or ""))
    if short == "chat":
        # 给了 target（如对女仆说话）不进游戏公屏
        if goal.get("target"):
            return []
        raw_message = _read_chat_goal_message(goal)
        if raw_message is None:
            return []
        message = raw_message.strip()
        if not message or message.startswith("/"):
            return []
        return [message]
    if short == "sequence":
        steps = goal.get("steps")
        if not isinstance(steps, list):
            return []
        found: List[str] = []
        for step in steps:
            found.extend(_extract_public_chat_messages_from_goal(step, _depth=_depth + 1))
        return found
    return []


def _split_long_clause_safely(clause: str, *, max_len: int) -> List[str]:
    """对没有任何标点断口的极长片段按字宽安全分段，尽量避免在连续 ASCII 词或数字中间切断。"""
    text = clause.strip()
    if len(text) <= max_len:
        return [text] if text else []
    parts: List[str] = []
    start = 0
    total = len(text)
    while start < total:
        remaining = total - start
        if remaining <= max_len:
            piece = text[start:].strip()
            if piece:
                parts.append(piece)
            break
        cut = start + max_len
        # 优先在切点前找空白符；若无空白且切点落在 ASCII 字母数字中间，向前回退避开断词
        space_pos = text.rfind(" ", start + max(1, max_len // 2), cut + 1)
        if space_pos > start:
            cut = space_pos
        elif (
            cut < total
            and text[cut - 1].isascii()
            and text[cut - 1].isalnum()
            and text[cut].isascii()
            and text[cut].isalnum()
        ):
            back = cut - 1
            while back > start + max(1, max_len // 2) and text[back - 1].isascii() and text[back - 1].isalnum():
                back -= 1
            if back > start + max(1, max_len // 2):
                cut = back
        piece = text[start:cut].strip()
        if piece:
            parts.append(piece)
        start = cut
        while start < total and text[start].isspace():
            start += 1
    return parts


def _pack_chat_units(units: Sequence[str], *, target_len: int, max_chunks: int) -> List[str]:
    """按目标宽度贪心合并相邻短句，控制在 max_chunks 段以内且尽量避免末尾碎句。"""
    cleaned_units = [u.strip() for u in units if u and u.strip()]
    if not cleaned_units:
        return []
    chunks: List[str] = []
    current = ""
    for unit in cleaned_units:
        if not current:
            current = unit
            continue
        if len(current) + len(unit) <= target_len or len(chunks) >= max_chunks - 1:
            current = f"{current}{unit}"
        else:
            chunks.append(current)
            current = unit
    if current:
        chunks.append(current)
    # 若末段过短且前面至少还有一段，把过短尾句并回前一段以保证观感自然
    if len(chunks) >= 2 and len(chunks[-1]) < PUBLIC_CHAT_MIN_CHUNK_CHARS:
        chunks[-2] = f"{chunks[-2]}{chunks[-1]}"
        chunks.pop()
    return chunks[:max_chunks]


def split_public_chat_message(
    text: str,
    *,
    threshold: int = PUBLIC_CHAT_SPLIT_THRESHOLD,
    max_chunks: int = PUBLIC_CHAT_MAX_CHUNKS,
) -> List[str]:
    """确定性按中文标点/句界把超长普通游戏公屏消息拆成 2–3 条自然短句（零额外 LLM 成本）。

    规则：
    - 空白返回空列表；以 ``/`` 开头（命令）或长度不超过 ``threshold`` 时原样返回单条；
    - 优先按换行与强句末标点（。！？!?…）切分，再对仍超宽的原子句按逗号/分号/顿号等次级标点细分；
    - 合并成不超过 ``max_chunks`` 条的均衡短句，保证完整不丢字、不改写原意。
    """
    raw = str(text or "").strip()
    if not raw:
        return []
    if raw.startswith("/") or len(raw) <= threshold or max_chunks <= 1:
        return [raw]

    # 先按换行与强句末标点提取自然原子句
    strong_units: List[str] = []
    for match in _STRONG_SENTENCE_SPLIT_RE.finditer(raw):
        piece = match.group(0).strip()
        if piece:
            strong_units.append(piece)
    if not strong_units:
        strong_units = [raw]

    # 对仍然偏长的原子句，按次级停顿标点进一步细拆，避免单段过宽
    desired_chunks = min(
        max_chunks, max(2, (len(raw) + PUBLIC_CHAT_CHUNK_TARGET_CHARS - 1) // PUBLIC_CHAT_CHUNK_TARGET_CHARS)
    )
    target_len = max(PUBLIC_CHAT_CHUNK_TARGET_CHARS, (len(raw) + desired_chunks - 1) // desired_chunks)
    refined_units: List[str] = []
    for unit in strong_units:
        if len(unit) <= target_len:
            refined_units.append(unit)
            continue
        sub_units = [m.group(0).strip() for m in _SECONDARY_CLAUSE_SPLIT_RE.finditer(unit) if m.group(0).strip()]
        if len(sub_units) >= 2:
            for sub in sub_units:
                if len(sub) > threshold:
                    refined_units.extend(_split_long_clause_safely(sub, max_len=target_len))
                else:
                    refined_units.append(sub)
        else:
            refined_units.extend(_split_long_clause_safely(unit, max_len=target_len))

    chunks = _pack_chat_units(refined_units, target_len=target_len, max_chunks=max_chunks)
    if len(chunks) <= 1 and len(raw) > threshold:
        # 极端场景（单段无标点合并后仍未拆开）：按安全字宽强制均分
        forced = _split_long_clause_safely(raw, max_len=target_len)
        chunks = _pack_chat_units(forced, target_len=target_len, max_chunks=max_chunks)
    return chunks or [raw]


def _normalize_chat_goal_with_message(goal: Mapping[str, Any], message: str) -> Dict[str, Any]:
    """基于原 chat 目标拷贝生成携带规范 ``parameters.message`` 的单条游戏公屏目标（移除顶层快捷 message）。"""
    cloned: Dict[str, Any] = deepcopy(dict(goal))
    cloned.pop("message", None)
    raw_params = cloned.get("parameters")
    params: Dict[str, Any] = dict(raw_params) if isinstance(raw_params, Mapping) else {}
    params["message"] = message
    cloned["parameters"] = params
    return cloned


def _expand_sequence_chat_steps(
    goal: Mapping[str, Any],
    *,
    threshold: int = PUBLIC_CHAT_SPLIT_THRESHOLD,
    _depth: int = 0,
) -> Tuple[Dict[str, Any], int]:
    """把 ``sequence`` 内嵌的超长普通游戏公屏 chat 步骤原地展开为连续短句步骤，返回 ``(新目标, 拆出的总句数)``。"""
    cloned: Dict[str, Any] = deepcopy(dict(goal))
    if _depth > _MAX_SEQUENCE_GOAL_DEPTH:
        return cloned, 0
    steps = cloned.get("steps")
    if not isinstance(steps, list):
        return cloned, 0
    new_steps: List[Any] = []
    expanded_total = 0
    for step in steps:
        if not isinstance(step, Mapping):
            new_steps.append(step)
            continue
        short = _ability_short_name(str(step.get("ability") or ""))
        if short == "chat" and not step.get("target"):
            raw_msg = _read_chat_goal_message(step)
            cleaned = raw_msg.strip() if isinstance(raw_msg, str) else ""
            if cleaned and not cleaned.startswith("/") and len(cleaned) > threshold:
                chunks = split_public_chat_message(cleaned, threshold=threshold)
                if len(chunks) >= 2:
                    expanded_total += len(chunks)
                    for chunk in chunks:
                        new_steps.append(_normalize_chat_goal_with_message(step, chunk))
                    continue
        elif short == "sequence":
            sub_goal, sub_expanded = _expand_sequence_chat_steps(step, threshold=threshold, _depth=_depth + 1)
            if sub_expanded > 0:
                expanded_total += sub_expanded
                new_steps.append(sub_goal)
                continue
        new_steps.append(step)
    cloned["steps"] = new_steps
    return cloned, expanded_total


def _plan_public_chat_split_arguments(
    arguments: Mapping[str, Any],
    *,
    threshold: int = PUBLIC_CHAT_SPLIT_THRESHOLD,
) -> Tuple[List[Dict[str, Any]], int, int]:
    """检查 ``maicraft_execute`` 是否需要宿主自动拆发超长普通游戏公屏，返回 ``(调用参数列表, 原字数, 拆出句数)``。

    - 顶层普通游戏公屏 ``chat``（无 target、非 ``/`` 命令、长度超阈）：拆为 2–3 次独立 ``chat`` 调用依次下发
      （保持 ``CUTS_IN`` 插队语义，绝不改写为 ``sequence`` 以免打断当前在跑的主目标）；若带 ``request_key``
      则按分片派生独立幂等键，防止 Mod 侧把后续分片当重复请求吞掉。
    - ``sequence`` 内嵌超长普通游戏公屏 ``chat``：原地展开为多步 ``chat``，不改变外层序列语义。
    - ``dry_run=True`` 或未超阈时原样返回单次调用且拆出句数为 0。
    """
    base_args = dict(arguments)
    if base_args.get("dry_run") is True:
        return [base_args], 0, 0
    goal = base_args.get("goal")
    if not isinstance(goal, Mapping):
        return [base_args], 0, 0
    short = _ability_short_name(str(goal.get("ability") or ""))
    if short == "chat" and not goal.get("target"):
        raw_msg = _read_chat_goal_message(goal)
        cleaned = raw_msg.strip() if isinstance(raw_msg, str) else ""
        if cleaned and not cleaned.startswith("/") and len(cleaned) > threshold:
            chunks = split_public_chat_message(cleaned, threshold=threshold)
            if len(chunks) >= 2:
                raw_req_key = base_args.get("request_key")
                req_key = str(raw_req_key).strip() if isinstance(raw_req_key, str) and raw_req_key.strip() else ""
                planned: List[Dict[str, Any]] = []
                for idx, chunk in enumerate(chunks, start=1):
                    part_args = dict(base_args)
                    part_args["goal"] = _normalize_chat_goal_with_message(goal, chunk)
                    if req_key:
                        part_args["request_key"] = f"{req_key}#part-{idx}"
                    else:
                        part_args.pop("request_key", None)
                    planned.append(part_args)
                return planned, len(cleaned), len(chunks)
    if short == "sequence":
        expanded_goal, expanded_count = _expand_sequence_chat_steps(goal, threshold=threshold)
        if expanded_count > 0:
            rewritten = dict(base_args)
            rewritten["goal"] = expanded_goal
            return [rewritten], 0, expanded_count
    return [base_args], 0, 0


def _public_chat_length_note(arguments: Mapping[str, Any], *, limit: int = PUBLIC_CHAT_SOFT_LENGTH_LIMIT) -> str:
    """检查本次 ``maicraft_execute`` 的普通公屏消息长度：超限时返回温和非阻断提醒，不拦截不报错。"""
    if arguments.get("dry_run") is True:
        return ""
    messages = _extract_public_chat_messages_from_goal(arguments.get("goal"))
    over_lengths = [len(msg) for msg in messages if len(msg) > limit]
    if not over_lengths:
        return ""
    max_len = max(over_lengths)
    return f"这条公屏消息有 {max_len} 字，游戏聊天栏较窄，下次可以更简短一点或拆成几句说。"


def _append_observation_note(observation: Dict[str, Any], note: str) -> None:
    """向工具返回字典的 ``notes`` 列表追加一条去重提醒（无 ``notes`` 时自动创建列表）。"""
    cleaned = note.strip()
    if not cleaned:
        return
    raw_notes = observation.get("notes")
    if isinstance(raw_notes, list):
        notes = list(raw_notes)
    elif raw_notes:
        notes = [raw_notes]
    else:
        notes = []
    if cleaned not in notes:
        notes.append(cleaned)
    observation["notes"] = notes


def _has_folded_attempts(result: Any) -> bool:
    """判断目标结果是否因体积过大而将 ``attempts`` 折叠进了 ``result.folded``（需要按路径读回）。"""
    if not isinstance(result, Mapping):
        return False
    attempts = result.get("attempts")
    if isinstance(attempts, list) and attempts:
        return False
    folded = result.get("folded")
    if not isinstance(folded, list):
        return False
    return any(isinstance(entry, Mapping) and entry.get("path") == "/attempts" for entry in folded)


def _extract_submitted_chats_from_steps(steps: Any, *, _depth: int = 0) -> List[str]:
    """兼容从带结构化步骤明细的 ``result.steps`` 提取已确认提交的普通公屏 chat 正文。"""
    if _depth > _MAX_SEQUENCE_GOAL_DEPTH or not isinstance(steps, list):
        return []
    found: List[str] = []
    for step in steps:
        if not isinstance(step, Mapping):
            continue
        ability = _ability_short_name(str(step.get("ability") or ""))
        step_result = step.get("result") if isinstance(step.get("result"), Mapping) else step
        if ability == "chat":
            details = step_result.get("details")
            if isinstance(details, Mapping) and details.get("submitted") is True and "to" not in details:
                message = str(details.get("message") or "").strip()
                if message and not message.startswith("/"):
                    found.append(message)
        elif ability == "sequence":
            found.extend(_extract_submitted_chats_from_steps(step_result.get("steps"), _depth=_depth + 1))
    return found


def _extract_sequence_self_chats(run: GoalRun, *, extra_attempts: Optional[Sequence[Any]] = None) -> List[str]:
    """从已结束的 ``sequence`` 目标结果提取实际已提交的普通游戏公屏发言（按执行先后）。

    只信任已实际执行并写入结果的提交事实，未执行到被中断的步骤不会进入 ``attempts``，绝不误记：
    - 主通道：MaiCraft ``ChatTask`` 仅在非命令普通公屏消息真正提交成功时写入
      ``{"tried": "提交聊天", "result": message}``，并由 ``GoalRunner.settle`` 合并进 ``sequence`` 的
      ``result.attempts``（命令记为「提交命令」，对生物说话不写此项，打字中途取消不写此项）；
    - 兼容通道：若未在 ``attempts`` 命中且结果带结构化 ``steps``，仅提取 ``submitted=True`` 且非私聊/非命令项。
    """
    if not run.finished or _ability_short_name(run.ability) != "sequence":
        return []
    result = run.result if isinstance(run.result, Mapping) else {}
    raw_attempts = extra_attempts if extra_attempts is not None else result.get("attempts")
    messages: List[str] = []
    if isinstance(raw_attempts, Sequence) and not isinstance(raw_attempts, (str, bytes)):
        for attempt in raw_attempts:
            if not isinstance(attempt, Mapping):
                continue
            if str(attempt.get("tried") or "").strip() != _CHAT_SUBMITTED_ATTEMPT_TRIED:
                continue
            message = str(attempt.get("result") or "").strip()
            if message and not message.startswith("/"):
                messages.append(message)
    if messages:
        return messages
    return _extract_submitted_chats_from_steps(result.get("steps"))


# 只读查询目标的操作：一整轮都在查还在跑的目标、没做别的，就是在轮询等结果。
_GOAL_POLLING_OPERATIONS = frozenset({"get", "list"})

# 天然只读的工具：看现场、查资料、读回折叠原文——用它们拼出的一整轮没有推进任务。
# goal 与 minecraft_skill 不在此列：goal 须命中在跑查询，minecraft_skill 仅 read/list 算只读（upsert/patch/remove 属写入推进）。
_READ_ONLY_TOOL_NAMES = frozenset({OBSERVE, LOOKUP, "minecraft_context_recall"})

# 委派自动收账的成功目标状态：批内目标回执全是 done 才算整单做成；
# 其余非 cancelled 的终态（failed / partial / gone）都算没做成
_AUTO_FINISH_DONE_STATUS = "done"

# 主播直发游戏公屏的确认等待：覆盖 Mod 侧 chat 任务的逐字打字与提交（确认窗约 5 秒），
# 超出即按"没等到结果"收场——发送与否由发起方决定，不自动重发
_CHAT_CONFIRM_WAIT_MS = 12_000
# 直连取消单个在跑游戏目标的单目标等待上限，避免单个目标卡死连带拖住其余目标与主控交接
_CANCEL_GOAL_TIMEOUT_S = 5.0

# 自主领航（游戏主控态）防空转与运行态保护默认值
_LEAD_LLM_FAILURE_THRESHOLD = 3
_LEAD_LLM_COOLDOWN_S = 60.0
_LEAD_LLM_RETRY_DELAY_S = 0.5
_LEAD_IDLE_WAKEUP_S = 30.0
_LEAD_MAX_EMPTY_TURNS = 2


class MinecraftAgent(BaseAgent):
    """Minecraft 游戏 Agent（AI 玩家，普通 ReAct Agent）

    实现方式：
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
        embedding_setup: Optional[Any] = None,
        lead_coordinator: Optional[LeadCoordinator] = None,
        photo_buffer: Optional[Any] = None,
        lead_idle_wakeup_s: float = _LEAD_IDLE_WAKEUP_S,
        lead_max_empty_turns: int = _LEAD_MAX_EMPTY_TURNS,
        lead_llm_failure_threshold: int = _LEAD_LLM_FAILURE_THRESHOLD,
        lead_llm_retry_delay_s: float = _LEAD_LLM_RETRY_DELAY_S,
        lead_llm_cooldown_s: float = _LEAD_LLM_COOLDOWN_S,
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
            task_tracker: 通用任务基建。委派任务的账面由本 Agent 写；后台目标同时记进账本，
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
        # 按名字点了对手的切磋：下令时记下名字，收手时连同输赢发一条玩家互动给存储记账（不改怎么打）
        self._spar_opponents = SparOpponents()
        # 她在游戏公屏打出去的话：交出去了就发一条给存储记进游戏公屏（认她在回应哪位玩家），不改怎么说
        self._self_chats = SelfChatLog()
        # 已完成自发公屏提取的 sequence 目标编号去重表（防止 execute/goal/events 多路重复记账）
        self._seen_sequence_chat_goals: Dict[int, None] = {}
        # 最近一次速览看自己读到的（维度, x, z）与读到的时刻：主播要游戏情境时拿它和地点清单现算距离，不另读游戏
        self._last_position: Optional[Tuple[Tuple[str, float, float], float]] = None
        # 最近一次 observe(self) 读到的三维坐标：站桩开始时作位移基线；目标结束或换存档时清掉，不拿旧坐标充新进展
        self._last_self_coords: Optional[Coords] = None
        # 最近一次看周围时真实在身边的玩家名（仅场景 entities 内近身玩家）：供游戏公屏门控降级判定 [游戏公屏·身边]
        self._nearby_players: Tuple[str, ...] = ()
        # 最近一次看周围时的全服在线玩家名（含视野外在线名单）：随游戏情境交给主播，发给外部服务前统一脱敏
        self._online_players: Tuple[str, ...] = ()
        # 当前视野及近期游戏公屏/交互过的在线玩家 UUID：供游戏主控态向权威承诺账本按人筛选关联承诺
        self._nearby_player_uuids: Tuple[str, ...] = ()
        self._recent_player_uuids: Deque[str] = deque(maxlen=16)
        # 权威承诺账本的尾部状态缓存：绝不写入 msg[0] 系统提示词前缀，只在尾部 [当前任务状态]/[继续原游戏任务] 动态挂出
        self._commitment_ledger_cache: Dict[str, Any] = {}
        self._shown_commitment_ledger: Dict[str, Any] = {}
        self._commitment_ledger_dirty: bool = False
        # 世界设施短目录（known_places）的尾部状态缓存：绝不写入 msg[0] 系统提示词前缀，
        # 仅在尾部 [当前任务状态]/[继续原游戏任务] 非空且变化时动态挂出，稳态 0 额外消息
        self._known_places_cache: Dict[str, Any] = {}
        self._shown_known_places: Dict[str, Any] = {}
        self._known_places_dirty: bool = False
        # 异步在跑且完成后会改写世界设施档案的目标号集合（如带 save_archive 的 design / machine_inspect）
        self._known_places_mutating_goals: set[int] = set()
        # 最近一次 observe(self) 观测到的维度（用于识别跨维度切换并按新维度重排目录）
        self._last_dimension: str = ""
        # 地点动静（记住、忘掉、走近、离开一个记住的地点）：只发给存储给下播整理认地点，不改怎么做事。
        # 记地点成功是在同步的回执处理里认出来的，先连同当时的存档与时刻排进待发队列，回到异步处再发
        self._near_places = NearPlaceTracker(self._clock)
        self._pending_place_marks: List[GamePlacePayload] = []
        # 当场就结束的游戏公屏说话排在这里，回复记账之后发出（记账是同步的，发事件要等）
        self._pending_self_chats: List[str] = []
        # 同步回复里发现 /attempts 被折叠进 result.folded 的已结束 sequence，留待异步 flush 阶段按路径读回后记账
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
            on_rules_changed=self._on_rules_changed,
            drawing_starter=self._drawing_builder.start if config.drawing_builder.enabled else None,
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
        self._task_steps = 0
        self._task_finished = True
        self._task_suspended = False
        # 这一批是不是闲着时只因别的玩家冲角色做了动作被叫醒：是的话只回应互动，不开任务、不续任务、
        # 回完安静收尾（不代发停了没交付、不催促、不许上报），已交付或等定夺的状态原样留着
        self._interaction_only = False
        # 互动叫醒按人节流：同一个玩家叫醒过一次，20 秒内他再来的肢体动作先攒着，到点合成一条再叫醒，
        # 免得有人连着蹲就一分钟叫醒她十来次（每次都要调一次模型）
        self._interaction_throttle = InteractionThrottle(self._clock)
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
        self._picture_reader = LlmVisionTextReader(llm_manager=llm_manager)
        # 与 MaiGO 跨端工具共享的近期干净截图缓存池（可选；未启用 [maigo_sync] 时为 None）
        self._photo_buffer: Optional[Any] = photo_buffer
        # 已完成拍后预览吸收的 photograph 落盘路径，防止 execute/goal/events 多路重复挂图或重复调视觉模型
        self._seen_photograph_paths: Deque[str] = deque(maxlen=16)
        # 相邻两次推理请求的历史只该在尾部追加；集中整理与开新任务之外的改写记告警
        self._prefix_guard = PrefixGuard("MinecraftAgent")
        # 委派账：批内追踪（两份任务号清单）与账面写入的单一管辖；批任务号
        # 只读视图供目标账本联动结算。批生命周期由本 Agent 驱动，账只管记账
        self._delegations = DelegationBook(task_tracker=task_tracker, agent_name=self.name)

        # 后台目标账本：在跟踪的目标此刻的样子、最近结束的目标、被暂停的目标，
        # 以及目标 ↔ 任务账/委派账的记账联动（通知路由留在 Agent）。
        # 批任务号供给在此一次注入：联动结算的写方法内部自取，不会出现漏传
        self._goal_ledger = GoalLedger(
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
        # 挂在消息队列里、还没被模型读到的那条天色通知由 WakeQueue 簿记：新的天色来了就把它换掉，
        # 队列里只留最新一条。
        self._task_reported = False
        # 这一批给过"还没交付"的提醒没有：自然停下先提醒一次，第二次还不交付才记停了没交付
        self._delivery_reminded = False
        # 卡住时问主播的问题（等定夺的理由）；她的回答（递话或新委派）读到之前一直留着，空串 = 没有在等的问题。
        # 计时到点、Mod 决策、连接恢复叫醒接着做的那一批没交付就停时，凭它重新挂回等定夺，不记成停了没交付
        self._open_question = ""
        # 这个问题没人答、接着做又挂回等定夺了几次（换问题或有人答了清零）
        self._open_question_reholds = 0
        # 挂起站桩的无进展监视：话轮结束仍有目标在跑时开始计时，超限叫醒重新评估
        self._wait_progress = WaitProgress(self._clock)
        self._stall_alerted = False
        # 无外部引导期的自驱节奏监控（原地内耗逃逸阀）与在跑长搜寻目标耗时台账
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

    # ==================================================================
    # 生命周期
    # ==================================================================

    async def _on_start(self) -> None:
        """启动钩子：注册专属工具 + 装配 Agent 私有 MCP + 启动命令 worker 与目标跟踪。"""
        if self._tool_registry is not None:
            self._register_tools()
            await self._bind_agent_owned_mcp()
        self._running = True
        if not self._live_active_injected:
            self._live_active = False
        self._pending_silence_nudge_commentary = False
        self._reset_silence_nudge_streak()
        self._worker_task = asyncio.create_task(self._worker())
        self._goals.start()
        if self._event_bus is not None:
            self._event_bus.on(CoreEvents.LIVE_STARTED, self._on_live_started, model_class=LiveStartedPayload)
            self._event_bus.on(CoreEvents.LIVE_ENDED, self._on_live_ended, model_class=LiveEndedPayload)
            # 聊天流：系统死亡播报走生物名册，任务中旁听玩家游戏公屏与主播替角色发出的游戏公屏话（空闲零消耗）
            self._event_bus.on(CoreEvents.GAME_CHAT_RECEIVED, self._on_game_chat, model_class=GameChatPayload)
            self._event_bus.on(CoreEvents.GAME_SELF_CHATTED, self._on_self_chatted, model_class=GameSelfChattedPayload)
        self._logger.info("MinecraftAgent 已启动（命令驱动：等待委派指令；当前收工态，开播后接受委派）")

    async def _on_live_started(self, event_name: str, payload: LiveStartedPayload, source: str) -> None:
        """live.started 回调：开播，清空上场临时规矩与本场短期记忆、恢复接受委派并在具备自主领航条件时通知主从协调器重评交权。"""
        del event_name, source
        self._live_active = True
        self._current_session_id = payload.live_session_id
        self._reset_silence_nudge_streak()
        # 新场次开播先等待残留合批定时器彻底退出，再清空上场游戏公屏门控与纯内存本场短期记忆
        await self._cancel_chat_flush_task(await_done=True)
        self._reset_session_chat_and_memory()
        self._player_alias_cache_at = None
        # 新场次开播自动清空仅本场有效的临时钉住规矩（长期持久规矩不受影响）
        if self._mc_state.clear_session_rules():
            self._sync_pinned_rules_message(self._messages, expect_rewrite=True)
        # 笔记改写计数按场次计：新场归零，"本场改写 N 次"从这一刻重算
        self._mc_state.reset_session_notebook_writes()
        self._sync_short_term_work_docs()
        # 名册按场次决定已死的还提不提：死在上一场的，这一场是最后一次提起
        self._creatures.start_session(payload.live_session_id)
        await self._save_creatures()
        self._logger.info(f"场次已开启（id={payload.live_session_id}）：minecraft 恢复接受委派")
        # 消除并发开播竞态：若主播侧先于本回调评估过交权并因本侧未置位而错过，此处立即通知协调器触发幂等重评
        if self._lead_coordinator is not None and self.can_take_lead():
            await self._notify_lead_ready("live_started")

    async def _on_live_ended(self, event_name: str, payload: LiveEndedPayload, source: str) -> None:
        """live.ended 回调：收工即停，未处理消息一并丢弃，不留到下一场突然开跑。"""
        del event_name, source
        self._live_active = False
        self._pending_silence_nudge_commentary = False
        # 若下播瞬间仍处于游戏自主主控态，先经协调器或本机收手退出主控并取消在跑目标，防止残留主控态跨场
        if self._in_lead_mode:
            if self._lead_coordinator is not None and self._lead_coordinator.is_agent_leading(self.name):
                try:
                    await self._lead_coordinator.reclaim_streamer_lead(reason="live_ended")
                except Exception as exc:  # noqa: BLE001 - 下播收权失败仍继续本机复位
                    self._logger.warning(f"下播回收游戏主控权异常，执行本机兜底收手: {exc}", exc=True)
            if self._in_lead_mode:
                await self.yield_lead(reason="live_ended")
        await self._save_work_docs()
        # 下播先等待挂起的合批定时器退出，再清空纯内存本场短期记忆与游戏公屏门控
        await self._cancel_chat_flush_task(await_done=True)
        self._reset_session_chat_and_memory()
        self._player_aliases_by_uuid.clear()
        self._player_aliases_by_name.clear()
        self._player_alias_cache_at = None
        # 下播清空仅本场有效的临时钉住规矩与系统提示节流状态，不带入下一场
        if self._mc_state.clear_session_rules():
            self._sync_pinned_rules_message(self._messages, expect_rewrite=True)
        self._current_session_id = None
        self._creatures.end_session()
        dropped = len(self._message_queue)
        self._wake_queue.clear()
        self._spoken_echo_buffer.clear()
        self._pending_silence_nudge_commentary = False
        self._reset_silence_nudge_streak()
        self._reset_lead_idle_state()
        # 攒着的互动通知一并作废：下一场开播时冒出上一场的蹲起只是过时的事
        self._interaction_throttle.clear()
        self._wait_progress.reset()
        self._solo_pacing.reset()
        self._last_self_coords = None
        self._last_position = None
        self._last_dimension = ""
        self._pending_handover_summary = ""
        self._own_emitted_chats.clear()
        self._recorded_self_chats.clear()
        self._recent_chat_notices.clear()
        self._system_chat_throttle.clear()
        settled = self._delegations.settle_on_live_end()
        self._logger.info(
            f"场次已结束（id={payload.live_session_id}）：minecraft 收工"
            f"（在途批跑完当前步即停；丢弃 {dropped} 条未处理消息；强制结算 {settled} 个悬置委派任务）"
        )

    async def _bind_agent_owned_mcp(self) -> None:
        """装配 Agent 私有 MCP server（[agents.minecraft.mcp]）——失败常驻重试。

        provider 常驻登记到 ToolRegistry（逐工具名单 fail-closed：只有 minecraft 可见，
        主播读游戏状态走 minecraft_glance）。连接失败以 0 工具降级登记，后台退避重试；
        "Mod 没开"是常态而非事故，Agent 启动不阻断。
        """
        if self._tool_registry is None or not self.typed_config.mcp.enabled:
            return
        if self._mcp_client is not None or self._mcp_provider is not None:
            # 构造注入了私有 MCP 实例：装配已完成（测试替身自管注册），不再真实连接
            return
        # 函数内 import：mcp 模块涉及 fastmcp 重型依赖，按"可选重型依赖延迟加载"只在启动期导入一次。
        from src.modules.mcp.client import McpClient

        client = (
            self._mcp_client_factory(PROVIDER, self.typed_config.mcp)
            if self._mcp_client_factory is not None
            else McpClient(name=PROVIDER, config=self.typed_config.mcp)
        )
        self._mcp_client = client
        prov: MaicraftMcpProvider = (
            self._mcp_provider_factory(
                client=client, server_name=PROVIDER, provider=PROVIDER, goal_lookup=self._call_maicraft
            )
            if self._mcp_provider_factory is not None
            else MaicraftMcpProvider(
                client=client, server_name=PROVIDER, provider=PROVIDER, goal_lookup=self._call_maicraft
            )
        )
        self._mcp_provider = prov
        prov.switch_config = {"file": "agents.toml", "key": "agents.minecraft.mcp.enabled"}
        try:
            count = await prov.setup()
        except Exception as exc:  # noqa: BLE001 - 装配异常按连接失败同径降级
            self._logger.warning(f"Agent 私有 MCP 装配异常: {type(exc).__name__}: {exc}")
            count = 0
        try:
            # Agent 私有 MCP 通道显式接管同名工具槽位，防止全局误配的同名 server 抢先占位并污染归属
            self.register_tool_provider(prov, registry=self._tool_registry, replace_existing=True)
        except Exception as exc:  # noqa: BLE001 - 注册异常兜底
            self._logger.warning(f"Agent 私有 MCP 注册失败: {type(exc).__name__}: {exc}")
            return
        # 登记进注册表之后再挂连接态回调：初次 setup 已由上面 register_tool_provider 入账；
        # 此后无论启动期失败后的首次后台恢复、中途断线重连还是手动重连，连上都走 refresh 换血补注册
        prov.on_connection_changed = self._on_mcp_connection_changed
        self.register_mcp_client(client)
        if count > 0:
            self._logger.info(f"Agent 私有 MCP 已就绪：{count} 个工具")
            self._prime_remote_skills()
            return
        self._logger.warning("Agent 私有 MCP 连接失败或 server 未暴露工具，已降级登记（0 工具），后台退避重试装配")
        prov.start_recovery()

    def _on_mcp_connection_changed(self, connected: bool) -> None:
        """私有 MCP 连接态跃迁：断开摘除工具；连上（首次恢复或重连）刷新补注册工具表并唤醒任务。

        断开也刷新登记：provider 清单在断开路径已置空，refresh 把降级前的
        工具从注册表整体摘除，避免 Agent 调到必然失败的陈旧条目。
        """
        # 断开或重连都可能换了一个 Mod 进程、进了另一个存档：记住的地点清单、上次位置与设施短目录整份丢掉，连上后重读
        self._remembered_places.forget()
        self._clear_known_places_state()
        self._last_position = None
        self._last_dimension = ""
        if not connected:
            try:
                self._tool_registry.refresh_provider_tools(self._mcp_provider)
                count = len(list(self._mcp_provider.list_tools())) if self._mcp_provider is not None else 0
                self._logger.info(f"Agent 私有 MCP 工具集已刷新（摘除，当前 {count} 个）")
            except Exception as exc:  # noqa: BLE001 - 刷新失败不影响连接态本身
                self._logger.warning(f"Agent 私有 MCP 断开刷新失败: {type(exc).__name__}: {exc}")
            # 游戏自主主控态期间遇到 MCP 断连：主动通知协调器平滑降级回主播主控，重连恢复后不自行抢回主控
            if self._in_lead_mode:
                self._schedule_lead_unavailable("mcp_disconnected")
            return
        prov = self._mcp_provider
        count = len(list(prov.list_tools())) if prov is not None else 0
        self._logger.info(f"Agent 私有 MCP 装配恢复：{count} 个工具")
        try:
            report = self._tool_registry.refresh_provider_tools(prov)
        except Exception as exc:  # noqa: BLE001 - 刷新失败下轮恢复重试再补
            self._logger.warning(f"Agent 私有 MCP 恢复刷新失败: {type(exc).__name__}: {exc}")
            return
        if report.get("ok"):
            self._logger.info(f"Agent 私有 MCP 工具集已换血（新增 {len(report.get('added', []))} 个）")
            self._on_mcp_recovered()

    def _on_mcp_recovered(self) -> None:
        """连接恢复：Mod 可能重启过，能力清单、远端技能与事件流都重新读；在做的任务收到通知后评估现场。"""
        self._skill_support.reset_connection_cache()
        self._prime_remote_skills()
        self._goals.forget_stream()
        self._inject_wakeup_message(
            "[系统] Minecraft 连接已恢复，maicraft 工具重新可用。若此前因连接失败受阻，请评估现场并继续原任务。"
        )
        self._task_suspended = False
        self._wake_event.set()
        # 直播中 MCP 重连恢复且具备自主领航条件时，仅向协调器发送就绪通知，由主播侧按流程单与人工覆盖策略幂等重评（绝不自行抢权）
        if self._live_active and self._lead_coordinator is not None and self.can_take_lead():
            self._schedule_lead_ready("mcp_reconnected")

    def _prime_remote_skills(self) -> "asyncio.Task[None] | None":
        """连接建立即后台预读远端技能目录：不等第一批任务，检视页与首批都不用等。

        开批处的兜底读保留（``ensure_remote_skills`` 幂等，读了就跳过）；与本读并发时
        最坏重复一次 ``resources/list``，无害。预读失败只记日志，由下次开批兜底重试。
        Returns:
            预读任务（未注入技能库或本轮已读过时为 None），测试据此等待预读完成。
        """
        if self._skills is None or self._skill_support.remote_skills_loaded:
            return None
        task = asyncio.create_task(self._skill_support.ensure_remote_skills())

        def _log_failure(done: "asyncio.Task[None]") -> None:
            if not done.cancelled() and done.exception() is not None:
                exc = done.exception()
                self._logger.error(f"远端技能目录预读失败: {type(exc).__name__}: {exc}")

        task.add_done_callback(_log_failure)
        return task

    def _maicraft_ready(self) -> bool:
        client = self._mcp_client
        return client is not None and bool(getattr(client, "connected", False))

    def _current_mcp_client(self) -> Optional[Any]:
        """当前 MCP 客户端（支撑件经取值回调读；连接恢复会整体换实例，不缓存）。"""
        return self._mcp_client

    def _has_maicraft_tools(self) -> bool:
        """maicraft 至少有一个工具：连接失败时按 0 个工具降级登记，没开私有 MCP 时连 provider 都没有。"""
        provider = self._mcp_provider
        return provider is not None and bool(list(provider.list_tools()))

    async def _on_stop(self) -> None:
        """停止钩子：先退出游戏主控（如有），再取消命令 worker、目标跟踪与恢复循环，摘除工具并关闭 MCP。"""
        self._running = False
        for task in list(self._lead_unavailable_tasks):
            task.cancel()
        if self._lead_unavailable_tasks:
            await asyncio.gather(*list(self._lead_unavailable_tasks), return_exceptions=True)
            self._lead_unavailable_tasks.clear()
        # 若停机/热重启时仍处于游戏自主主控态，必须在关闭 MCP 与清本地态之前主动向协调器上报不可用，
        # 触发有序收权回主播主控并取消在跑目标，防止协调器永久卡在 mode="game"
        if self._in_lead_mode:
            if self._lead_coordinator is not None and self._lead_coordinator.is_agent_leading(self.name):
                try:
                    await self._lead_coordinator.notify_agent_unavailable(self.name, reason="agent_stopped")
                except Exception as exc:  # noqa: BLE001 - 协调器通知失败仍须继续本机收手与停机
                    self._logger.warning(f"停机通知协调器退出主控异常，执行本机兜底收手: {exc}", exc=True)
            if self._in_lead_mode:
                try:
                    await self.yield_lead(reason="agent_stopped")
                except Exception as exc:  # noqa: BLE001 - 兜底收手异常不阻断停机
                    self._logger.warning(f"停机本机兜底收手异常（忽略继续停机）: {exc}", exc=True)
        self._in_lead_mode = False
        self._lead_handover_context = None
        self._solo_pacing.reset()
        self._spoken_echo_buffer.clear()
        self._reset_silence_nudge_streak()
        self._reset_lead_idle_state()
        await self._cancel_chat_flush_task(await_done=True)
        self._reset_session_chat_and_memory()
        self._wake_event.set()
        if self._event_bus is not None:
            self._event_bus.off(CoreEvents.GAME_CHAT_RECEIVED, self._on_game_chat)
            self._event_bus.off(CoreEvents.GAME_SELF_CHATTED, self._on_self_chatted)
        await self._idle_prep.cancel()
        await self._fold_job.cancel()
        await self._goals.stop()
        for task in (self._worker_task,):
            if task is None:
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001 - 边界兜底
                self._logger.warning(f"后台协程退出异常: {exc}")
        self._worker_task = None
        self._mcp_provider = None
        self._skill_support.reset_connection_cache()
        removed = self.unregister_tool_providers()
        await self.close_mcp_clients()
        self._mcp_client = None
        self._logger.info(f"MinecraftAgent 已停止（摘除 {removed} 个工具）")

    async def _on_pause(self) -> None:
        """暂停钩子：任务循环在步骤间挂起（不打断当前工具调用）。"""
        self._paused.clear()

    async def _on_resume(self) -> None:
        """恢复钩子：任务循环继续。"""
        self._paused.set()

    # ==================================================================
    # 只读观察者（只读快照，供 dashboard REST 查询；无任何写入口）
    # ==================================================================

    def memo_snapshot(self) -> Dict[str, Any]:
        """备忘录/待办/近期上报三元组快照（只读）：``GET /agents/minecraft/memo`` 的数据源。

        展示辅助字段（笔记本场改写计数/最近改写时刻、上一场留下标记、钉住规矩、
        在等主播定夺的上报）供控制台观测条区分三份文档的时间性质，无业务语义。
        """
        return {
            "notebook": self._mc_state.notebook,
            "todos": [{"content": t.content, "status": t.status} for t in self._mc_state.todos],
            "reports": [dict(r) for r in self._mc_state.reports],
            "notebook_from_last_session": self._mc_state.notebook_from_last_session,
            "notebook_write_count": self._mc_state.notebook_write_count,
            "notebook_updated_at_ms": self._mc_state.notebook_updated_at_ms,
            "pinned_rules": list(self._mc_state.pinned_rules),
            "session_rules": list(self._mc_state.session_rules),
            "pending_escalation": self._pending_escalation_snapshot(),
        }

    def _pending_escalation_snapshot(self) -> Optional[Dict[str, str]]:
        """在等主播定夺的上报（escalation 发出后任务挂起等待）：没有则 None。

        挂起但没挂着问题的路径（LLM 故障停任务等）不算——那些已在错误事件里
        透出，不进"等定夺"告警。
        """
        if not (self._task_suspended and self._open_question):
            return None
        question = self._open_question
        prefix = "escalation: "
        if question.startswith(prefix):
            question = question[len(prefix) :]
        return {"content": question}

    def remote_skill_status(self) -> Dict[str, Any]:
        """远端技能登记状态快照（只读）：技能检视页的连接态数据源。

        ``loaded`` 为 True 表示本轮连接已读过 MaiCraft 的技能目录（读到空目录
        也算已读，即服务端未发布玩法技能）；为 False 表示尚未连上或还没轮到读。
        """
        return {"loaded": self._skill_support.remote_skills_loaded}

    async def read_skill_body(self, name: str) -> Dict[str, Any]:
        """读一份技能正文（检视页预览用）：与 minecraft_skill 工具同一条通道，模型读到什么这里读到什么。

        无状态副作用：读取结果不进 Agent 的记忆与开局资料包，也不触发短窗防重读限制。
        """
        return await self._skill_support.read_skill(name)

    async def _handle_skill_tool(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """``minecraft_skill`` 工具后端：把当前任务步号透传给支撑件以支持短窗防重读与自建技能管理。"""
        return await self._skill_support.handle_skill_tool(args, current_step=self._task_steps)

    # ==================================================================
    # 工具提供（list_tools）
    # ==================================================================

    def list_tools(self) -> Iterable[ToolSpec]:
        """声明 Agent 专属工具（provider="minecraft"）。"""
        return list(self._tool_provider.list_tools())

    def _register_tools(self) -> None:
        if self._tool_registry is None:
            return
        # 可见名单随各 spec 声明（MinecraftToolProvider.list_tools 逐 spec 盖）；
        # 没有技能库时技能工具本就不提供，名单不残留。
        self.register_tool_provider(self._tool_provider, registry=self._tool_registry)
        self._logger.info("MinecraftAgent 工具已注册：minecraft_todo / notebook / report / get_work_log / glance")

    def _tool_definitions(self) -> List[Dict[str, Any]]:
        """本批交给模型的工具：可见名单里的全部，减去只给宿主读的事件流与截桌面的工具；按名字排序，发送顺序稳定。

        游戏主控态下隐藏 ``minecraft_report``（改由框架暴露的 ``framework_commentary`` 提交解说要点），
        非主控态恢复原样。
        """
        if self._tool_registry is None:
            self._logger.warning("任务执行无 tool_registry：工具列表为空")
            return []
        excluded = set(_NOT_FOR_MODEL)
        if self._in_lead_mode:
            # 主控态由游戏侧自主推进，不再走委派交付/升级审批通道
            excluded.add("minecraft_report")
        specs = [spec for spec in self._tool_registry.list_tools(for_agent=self.name) if spec.full_name not in excluded]
        # 定义形状由工具域的 LLM 转换层统一生成（llm_defs），附上下文计量归属
        return [
            function_definition(spec, self._tool_registry.category_of(spec.full_name))
            for spec in sorted(specs, key=lambda s: s.full_name)
        ]

    # ==================================================================
    # 动态主从协议（游戏自主领航模式）
    # ==================================================================

    @property
    def in_lead_mode(self) -> bool:
        """当前是否处于游戏自主主控态（只读只读观察者）。"""
        return self._in_lead_mode

    def _llm_available_for_lead(self) -> bool:
        """LLM 是否可用于自主领航：已注入、未遇致命模型故障且不在连续失败冷却期内。"""
        if self._llm is None:
            return False
        if self._body_fault in (_FAULT_FATAL_MODEL, _FAULT_STUCK):
            return False
        if self._lead_llm_unavailable_until > 0.0 and self._clock() < self._lead_llm_unavailable_until:
            return False
        return True

    def can_take_lead(self) -> bool:
        """当前运行态是否具备自主领航条件：已开播、MCP 已连且工具可用、LLM 可用未熔断停摆。"""
        if not self._live_active:
            return False
        if not (self._maicraft_ready() and self._has_maicraft_tools()):
            return False
        return self._llm_available_for_lead()

    def _reset_lead_idle_state(self) -> None:
        """清零主控态防空转与有界休眠状态（收到外部事件、开局或退出主控时调用）。"""
        self._lead_empty_turns = 0
        self._lead_idle_waiting = False
        self._lead_idle_wakeup_at = None

    async def enter_lead(self, context: LeadHandoverContext) -> bool:
        """接管游戏主控权：校验就绪态 -> 幂等处理 -> 置位主控并投递 [主控交接简报] 唤醒自主循环。

        注意：最后置位 ``_wake_event`` 之后不做额外 ``await``，确保 ``LeadCoordinator`` 在
        ``enter_lead`` 返回后立即同步落位 ``mode="game"`` 与 ``active_lead_agent``，避免
        工作协程抢先构造工具列表时尚未看到 ``framework_commentary``。
        """
        if not self.can_take_lead():
            self._logger.info("MinecraftAgent 当前不具备自主领航条件，拒绝 enter_lead")
            return False
        normalized_context = context.model_copy(update={"segment_notes": clean_segment_notes(context.segment_notes)})
        if self._in_lead_mode:
            # 幂等：已在主控态只更新交接上下文（单一事实源含备注与结束态），不重复重置历史或重复开批
            self._lead_handover_context = normalized_context
            self._logger.debug("MinecraftAgent 已处于游戏主控态，enter_lead 幂等返回 True")
            return True

        # 切入主控前推进收手纪元、终止残留合批定时器并清理旧门控待发/旁听窗口，让自主循环以干净开局启动
        await self._cancel_chat_flush_task(await_done=True)
        self._chat_gate.clear_pending_windows()
        self._player_alias_cache_at = None
        self._pending_chat_texts.clear()
        self._pending_chat_players.clear()
        self._pending_chat_senders.clear()
        self._pending_place_flash = None
        self._pending_intent_texts.clear()
        self._commitment_ledger_cache.clear()
        self._shown_commitment_ledger.clear()
        self._commitment_ledger_dirty = False
        self._clear_known_places_state()
        self._wait_progress.clear_timers()
        self._release_epoch += 1
        self._wake_queue.clear()
        self._spoken_echo_buffer.clear()
        self._pending_silence_nudge_commentary = False
        self._reset_silence_nudge_streak()
        self._in_lead_mode = True
        self._lead_handover_context = normalized_context
        self._solo_pacing.enter_lead()
        self._lead_llm_consecutive_failures = 0
        self._lead_unavailable_notified = False
        self._reset_lead_idle_state()
        self._set_open_question("")
        self._task_finished = True
        self._task_suspended = False
        self._pending_handover_summary = ""

        fallback_save = self._world.save_fields()[1]
        brief = format_lead_handover_brief(
            normalized_context,
            fallback_save_name=fallback_save,
        )
        self._wake_queue.push_instruction("", brief)
        self._wake_event.set()
        self._logger.info(
            f"MinecraftAgent 进入游戏自主主控态（segment={context.segment_title or '未命名'}, reason={context.reason or '未标注'}）"
        )
        return True

    async def yield_lead(self, *, reason: str = "") -> str:
        """交出游戏主控权：提取客观收尾摘要 -> 退出主控态 -> 取消在跑图纸与目标 -> 清空临时缓冲回空闲态。"""
        if not self._in_lead_mode:
            return ""
        # 在取消目标前提取收尾摘要，保留当前做到哪与未完待办
        progress = self._summarize_current_progress()
        self._in_lead_mode = False
        self._lead_handover_context = None
        self._solo_pacing.reset()
        self._release_epoch += 1
        self._drawing_builder.cancel()

        tracked_ids = list(self._goals.tracked_ids())
        self._released_goal_ids.update(tracked_ids)
        await self._cancel_tracked_goals(settle_ledger=True)
        for gid in tracked_ids:
            self._goals.untrack(gid)
            self._goal_ledger.forget(gid)

        await self._save_work_docs()
        await self._cancel_chat_flush_task(await_done=True)
        self._chat_gate.clear_pending_windows()
        self._pending_chat_texts.clear()
        self._pending_chat_players.clear()
        self._pending_chat_senders.clear()
        self._pending_place_flash = None
        self._pending_intent_texts.clear()
        self._commitment_ledger_cache.clear()
        self._shown_commitment_ledger.clear()
        self._commitment_ledger_dirty = False
        self._clear_known_places_state()
        self._wait_progress.resume()
        self._wait_progress.clear_timers()
        self._furnace_waits.clear()
        self._set_open_question("")
        self._wake_queue.clear()
        self._spoken_echo_buffer.clear()
        self._pending_silence_nudge_commentary = False
        self._reset_silence_nudge_streak()
        self._reset_lead_idle_state()
        self._pending_handover_summary = ""
        self._task_finished = True
        self._task_suspended = False
        self._logger.info(
            f"MinecraftAgent 退出游戏自主主控态（reason={reason or '未标注'}，停下 {len(tracked_ids)} 个目标，摘要={progress or '无'}）"
        )
        return progress

    async def receive_suggestion(
        self,
        content: str,
        *,
        source: str = "streamer",
        source_dialogue: Optional[List[str]] = None,
    ) -> bool:
        """接收非强杀观众建议：仅在主控态或活跃任务态受理，包装为 [直播间建议] 入队唤醒，不打断在跑目标。"""
        text = (content or "").strip()
        if not text:
            return False
        if not self._live_active:
            self._logger.warning(f"收工态拒收直播间建议（source={source}）：{text[:60]}")
            return False
        if not (self._in_lead_mode or not self._task_finished):
            self._logger.debug(f"空闲非主控态拒收直播间建议（source={source}）：{text[:60]}")
            return False

        wrapped = format_suggestion_message(text, source=source, source_dialogue=source_dialogue)
        # 记入近期人类原话滚动窗，供集中整理或对话重开保真，不改写头部固定层
        self._chat_gate.record_streamer_suggestion(text)
        # 收到直播间观众建议属于有效外部引导，重置无引导原地内耗计时
        self._solo_pacing.note_external_interaction()
        # 用普通通知入队：不建委派账本、不触发新任务清历史、不取消当前在跑目标
        self._wake_queue.push_notice(wrapped)
        self._reset_lead_idle_state()
        if not self._task_suspended:
            self._wake_event.set()
        self._logger.info(f"MinecraftAgent 收到直播间建议（source={source}）：{text[:60]}")
        return True

    def receive_spoken_echo(self, text: str, *, source: str = "", timestamp_ms: int = 0) -> None:
        """接收主播实时发声回执：纯同步写入有界缓冲，绝不置位 _wake_event（零唤醒）。

        直播间一旦有非空实际发声，同步清零连续静默提醒计数，避免下次静默误用久静升级口径。
        """
        if not self._in_lead_mode:
            return
        if (text or "").strip():
            self._reset_silence_nudge_streak()
        self._spoken_echo_buffer.push(text, source=source, timestamp_ms=timestamp_ms)

    def receive_rundown_update(
        self,
        *,
        segment_id: str = "",
        segment_title: str = "",
        segment_goal: str = "",
        segment_notes: str = "",
        expected_ms: int = 0,
        rundown_finished: bool = False,
    ) -> None:
        """接收流程单切段更新或结束信号：刷新主控持有的环节信息、原地更新固定层交接简报并推送紧凑通知。

        触发条件：游戏自主主控期流程单切段、备注更新或整张流程单结束（``rundown_finished=True``）时调用；
        动作与边界：
        - ``rundown_finished=True`` 时绝不因字段全空而早退，强制清空末段环节目标与备注并把固定层简报
          切换为自由游玩阶段，防止旧环节或收尾总结目标残留；
        - 普通切段过滤纯占位模板备注后同步更新固定层简报、待消费队列与任务指令首条，并追加 ``[流程单切换]`` 通知。
        """
        if not self._in_lead_mode:
            return
        finished = bool(rundown_finished)
        if finished:
            seg_id = ""
            title = ""
            goal = ""
            notes = ""
            exp_ms = 0
        else:
            seg_id = (segment_id or "").strip()
            title = (segment_title or "").strip()
            goal = (segment_goal or "").strip()
            notes = clean_segment_notes(segment_notes)
            exp_ms = max(0, int(expected_ms or 0))
            if not (seg_id or title or goal or notes or exp_ms):
                return

        prev = self._lead_handover_context
        if prev is not None and (
            prev.segment_id,
            prev.segment_title,
            prev.segment_goal,
            clean_segment_notes(prev.segment_notes),
            prev.expected_ms,
            prev.rundown_finished,
        ) == (seg_id, title, goal, notes, exp_ms, finished):
            return

        update_fields: Dict[str, Any] = {
            "segment_id": seg_id,
            "segment_title": title,
            "segment_goal": goal,
            "segment_notes": notes,
            "expected_ms": exp_ms,
            "rundown_finished": finished,
        }
        if prev is not None:
            self._lead_handover_context = prev.model_copy(update=update_fields)
        else:
            self._lead_handover_context = LeadHandoverContext(**update_fields)

        fallback_save = self._world.save_fields()[1]
        updated_brief = format_lead_handover_brief(
            self._lead_handover_context,
            fallback_save_name=fallback_save,
        )

        # 若初始交接简报仍停在待消费队列中，直接原地替换该入队简报，避免重复推送过时开场信息
        replaced_in_queue = False
        queue_items = self._wake_queue.items
        for idx, item in enumerate(queue_items):
            if isinstance(item, MinecraftInstruction) and str(item.content).startswith("[主控交接简报]"):
                queue_items[idx] = MinecraftInstruction(item.task_id, updated_brief)
                replaced_in_queue = True
                break

        # 刷新固定层与任务指令列表里的主控交接简报，防止后台折叠与集中整理沿用旧环节描述
        if self._task_instructions and self._task_instructions[0].startswith("[主控交接简报]"):
            self._task_instructions[0] = updated_brief
        refreshed_fixed = False
        for msg in self._messages:
            if msg.get(INSTRUCTION_KEY) and isinstance(msg.get("content"), str):
                if msg["content"].startswith("[主控交接简报]"):
                    msg["content"] = updated_brief
                    refreshed_fixed = True
                    break
        if refreshed_fixed:
            rewrite_reason = "流程单结束清空交接简报" if finished else "流程单切段刷新交接简报"
            self._prefix_guard.expect_rewrite(rewrite_reason)

        # 初始简报已进入对话历史后，再追加一条紧凑 [流程单切换] 通知提醒模型转向最新状态
        if not replaced_in_queue:
            if finished:
                # 流程单已结束：清空旧环节待联想意图，防止后续步仍按旧环节词做记忆联想
                self._pending_intent_texts.clear()
            else:
                intent_parts = [part for part in (title, goal, notes) if part]
                if intent_parts:
                    self._pending_intent_texts = intent_parts
            notice = format_rundown_update_notice(
                segment_title=title,
                segment_goal=goal,
                segment_notes=notes,
                expected_ms=exp_ms,
                rundown_finished=finished,
            )
            self._wake_queue.push_notice(notice)
            if self._live_active and not self._task_suspended:
                self._reset_lead_idle_state()
                self._wake_event.set()
        if finished:
            self._logger.info("MinecraftAgent 收到流程单结束更新：已清空旧环节目标并切换为自由游玩简报")
        else:
            self._logger.info(
                f"MinecraftAgent 收到流程单切段更新（segment_id={seg_id or '未标'}, title={title or '未命名'}）"
            )

    def _reset_silence_nudge_streak(self) -> None:
        """清零连续静默提醒次数与起始时刻（实际开口、切换主控或下播时调用）。"""
        self._consecutive_silence_nudges = 0
        self._silence_nudge_first_at = None

    def _active_task_summary_for_silence_nudge(self) -> str:
        """提取当前进行中任务的紧凑进度摘要，供静默提醒附带给模型参考（无进行中事项返回空串）。"""
        parts: List[str] = []
        # 优先摘取正在执行的 Mod 后台目标及其最新进度说明
        for note in self._goal_ledger.all_notes_sorted():
            if note.get("state") == "finished":
                continue
            label = stop_goal_label(str(note.get("ability") or ""), str(note.get("purpose") or ""))
            doing = " ".join(str(note.get("doing") or "").split())
            if doing and doing != label:
                parts.append(f"{label}（{doing[:48]}）")
            elif label:
                parts.append(label)
            if len(parts) >= 2:
                break
        if self._drawing_builder.in_progress():
            parts.append("后台建筑图纸生成中")
        if self._furnace_waits.waiting():
            parts.append("熔炉烧炼等待中")
        # 若当前没有后台目标，兜底摘取正在推进或未完成的待办要点
        if not parts:
            ordered_todos = [
                t.content.strip() for t in self._mc_state.todos if t.status == "in_progress" and t.content.strip()
            ] or [t.content.strip() for t in self._mc_state.todos if t.status != "done" and t.content.strip()]
            parts.extend(ordered_todos[:2])
        return "；".join(parts)

    def receive_silence_nudge(self, *, silent_ms: int) -> None:
        """接收直播间连续静默提醒：主控态下以不堆积方式入队 ``[直播间静默提醒]`` 并按需唤醒等待中的循环。

        触发条件：游戏自主主控期直播间长时间无人发声时由主从协调器转达；
        动作与边界：
        - 追踪自上次实际开口以来连续收到的静默提醒次数与累计静默时长（使用注入单调时钟）；
          若队列中已有未读静默提醒则原地替换为最新文案而不重复递增次数；
        - 连续静默达到久静阈值时自动升级为久静提醒，取消消极放行句并附当前进行中任务摘要，
          唤醒长后台施工挂起中的推理循环，让游戏侧顺手提交 ``framework_commentary`` 而不打断在跑目标；
        - 非主控或收工态直接忽略。
        """
        if not (self._in_lead_mode and self._live_active):
            return
        now_s = self._clock()
        queue_items = self._wake_queue.items
        pending_idx: Optional[int] = None
        for idx, item in enumerate(queue_items):
            if isinstance(item, tuple) and len(item) == 2 and str(item[1]).startswith(SILENCE_NUDGE_PREFIX):
                pending_idx = idx
                break
        # 队列无未读提醒时说明上一轮提醒已被消费但仍未开口，累计次数加一；原地替换不重复计数
        if pending_idx is None:
            self._consecutive_silence_nudges += 1
            if self._silence_nudge_first_at is None:
                self._silence_nudge_first_at = now_s
        else:
            if self._consecutive_silence_nudges <= 0:
                self._consecutive_silence_nudges = 1
            if self._silence_nudge_first_at is None:
                self._silence_nudge_first_at = now_s

        elapsed_since_first_ms = max(0, int(round((now_s - self._silence_nudge_first_at) * 1000)))
        effective_silent_ms = max(0, int(silent_ms or 0))
        notice = format_silence_nudge_notice(
            silent_ms=effective_silent_ms,
            consecutive_count=self._consecutive_silence_nudges,
            elapsed_since_first_ms=elapsed_since_first_ms,
            active_task_summary=self._active_task_summary_for_silence_nudge(),
        )
        if pending_idx is not None:
            queue_items[pending_idx] = ("", notice)
        else:
            self._wake_queue.push_notice(notice)
        self._reset_lead_idle_state()
        if not self._task_suspended:
            self._wake_event.set()
        self._logger.debug(
            f"MinecraftAgent 收到直播间静默提醒（silent_ms={effective_silent_ms}, "
            f"consecutive={self._consecutive_silence_nudges}, elapsed_ms={elapsed_since_first_ms}）"
        )

    def receive_rundown_nudge(
        self,
        *,
        segment_id: str = "",
        segment_title: str = "",
        elapsed_ms: int = 0,
        expected_ms: int = 0,
        next_segment_id: str = "",
        next_segment_title: str = "",
    ) -> None:
        """接收流程单环节临近到期/超时提醒：主控态下以不堆积方式入队 ``[流程单超时提醒]`` 并按需唤醒循环。

        触发条件：游戏自主主控期当前环节已临近到期或超时，由 ``LeadCoordinator.publish_rundown_nudge`` 节流推送；
        动作与边界：若队列中已有未读的 ``[流程单超时提醒]`` 则原地替换为最新计时，防止重复堆积，
        并唤醒挂起中的游戏循环以便主动决定调用 ``rundown_control`` 的 ``next`` 或 ``renew``。
        """
        if not (self._in_lead_mode and self._live_active):
            return
        notice = format_rundown_nudge_notice(
            segment_id=segment_id,
            segment_title=segment_title,
            elapsed_ms=max(0, int(elapsed_ms or 0)),
            expected_ms=max(0, int(expected_ms or 0)),
            next_segment_id=next_segment_id,
            next_segment_title=next_segment_title,
        )
        queue_items = self._wake_queue.items
        replaced = False
        for idx, item in enumerate(queue_items):
            if isinstance(item, tuple) and len(item) == 2 and str(item[1]).startswith("[流程单超时提醒]"):
                queue_items[idx] = ("", notice)
                replaced = True
                break
        if not replaced:
            self._wake_queue.push_notice(notice)
        self._reset_lead_idle_state()
        if not self._task_suspended:
            self._wake_event.set()
        self._logger.debug(
            f"MinecraftAgent 收到流程单超时提醒（segment_id={segment_id or '未标'}, title={segment_title or '未命名'}, "
            f"elapsed_ms={max(0, int(elapsed_ms or 0))}, expected_ms={max(0, int(expected_ms or 0))}）"
        )

    def receive_wrapup_notice(self, *, cancelled: bool) -> None:
        """接收直播间准备下播通知：主控态下入队 ``[直播间收尾]`` / ``[直播间收尾取消]`` 消息并唤醒循环。

        触发条件：运营发起准备下播（进入或取消）时由主从协调器转达当前主控游戏 Agent；
        通知作为一条普通消息进唤醒队列，下一次推理步读到后按提示词里的收尾规则自行
        安排收束，不打断正在执行的目标。非主控或收工态直接忽略（主播主控态本就不经
        此旁路通知）。
        """
        if not (self._in_lead_mode and self._live_active):
            return
        notice = format_wrapup_notice(cancelled=bool(cancelled))
        self._wake_queue.push_notice(notice)
        self._reset_lead_idle_state()
        if not self._task_suspended:
            self._wake_event.set()
        self._logger.debug(
            f"MinecraftAgent 收到直播间准备下播通知（cancelled={bool(cancelled)}，前缀="
            f"{WRAPUP_CANCELLED_NOTICE_PREFIX if cancelled else WRAPUP_NOTICE_PREFIX}）"
        )

    def _schedule_lead_unavailable(self, reason: str) -> None:
        """从同步回调（如 MCP 断连）异步调度主控不可用上报，避免阻塞回调线程。"""
        if not self._in_lead_mode or self._lead_unavailable_notified:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._logger.warning(f"无运行事件循环，无法异步上报主控不可用（reason={reason}）")
            return
        task = loop.create_task(self._notify_lead_unavailable(reason))
        self._lead_unavailable_tasks.add(task)

        def _done(finished: asyncio.Task[None]) -> None:
            self._lead_unavailable_tasks.discard(finished)
            if not finished.cancelled() and finished.exception() is not None:
                exc = finished.exception()
                self._logger.warning(f"上报游戏主控不可用失败（reason={reason}）: {type(exc).__name__}: {exc}")

        task.add_done_callback(_done)

    async def _notify_lead_unavailable(self, reason: str) -> None:
        """主控期运行态故障（MCP 断连 / LLM 停摆）：主动通知协调器平滑降级回主播主控并本机兜底收手。"""
        if not self._in_lead_mode or self._lead_unavailable_notified:
            return
        self._lead_unavailable_notified = True
        self._logger.warning(f"游戏主控态运行异常（reason={reason}），触发平滑降级回主播主控")
        if self._lead_coordinator is not None:
            try:
                await self._lead_coordinator.notify_agent_unavailable(self.name, reason=reason)
            except Exception as exc:  # noqa: BLE001 - 协调器回调异常仍须保证本机安全收手
                self._logger.exception(f"调用 lead_coordinator.notify_agent_unavailable 异常: {exc}")
        if self._in_lead_mode:
            await self.yield_lead(reason=reason)

    def _schedule_lead_ready(self, reason: str) -> None:
        """从同步回调（如 MCP 重连恢复）异步调度候选就绪通知，不直接抢权。"""
        if not self._live_active or self._lead_coordinator is None or not self.can_take_lead():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._logger.warning(f"无运行事件循环，无法异步上报游戏就绪通知（reason={reason}）")
            return
        task = loop.create_task(self._notify_lead_ready(reason))
        self._lead_unavailable_tasks.add(task)

        def _done(finished: asyncio.Task[None]) -> None:
            self._lead_unavailable_tasks.discard(finished)
            if not finished.cancelled() and finished.exception() is not None:
                exc = finished.exception()
                self._logger.warning(f"上报游戏就绪通知失败（reason={reason}）: {type(exc).__name__}: {exc}")

        task.add_done_callback(_done)

    async def _notify_lead_ready(self, reason: str) -> None:
        """向主从协调器发送候选就绪通知，由监听方依据开播态、流程单与人工覆盖策略幂等重评切换。"""
        if self._lead_coordinator is None or not self.can_take_lead():
            return
        try:
            await self._lead_coordinator.notify_agent_ready(self.name, reason=reason)
        except Exception as exc:  # noqa: BLE001 - 就绪通知异常不反噬本地运行态
            self._logger.warning(f"调用 lead_coordinator.notify_agent_ready 异常（reason={reason}）: {exc}", exc=True)

    def _check_lead_idle_wakeup(self) -> None:
        """事件页巡检：主控态处于有界短休眠且到达唤醒时刻时投递自主检查提示，超空转上限不再自醒。"""
        if not (self._in_lead_mode and self._live_active):
            return
        if self._batch_active or not self._lead_idle_waiting or self._lead_idle_wakeup_at is None:
            return
        if self._wait_progress.active_timers():
            # 仍有未到点的活跃计时器在等待 [计时] 通知，不触发短休眠误唤醒
            return
        if self._clock() < self._lead_idle_wakeup_at:
            return
        self._lead_idle_waiting = False
        self._lead_idle_wakeup_at = None
        self._wake_queue.push_notice(
            "[系统] 短暂休整结束，请结合当前现场、待办与工作笔记自主决定下一步行动；"
            "若暂时仍无合适动作可直接结束本轮等待新事件。"
        )
        self._wake_event.set()

    def _check_solo_pacing_nudge(self) -> None:
        """事件页巡检：主控期长时间无外部引导且陷入原地内耗时，按冷却投递开放式换口味软提醒。"""
        if not (self._in_lead_mode and self._live_active):
            return
        if self._batch_active or self._task_suspended:
            return
        nudge = self._solo_pacing.maybe_build_nudge()
        if not nudge:
            return
        # 未读的 [节奏提醒] 原地替换避免堆积，不取消也不打断当前在跑后台目标
        queue_items = self._wake_queue.items
        replaced = False
        for idx, item in enumerate(queue_items):
            if isinstance(item, tuple) and len(item) == 2 and str(item[1]).startswith("[节奏提醒]"):
                queue_items[idx] = ("", nudge)
                replaced = True
                break
        if not replaced:
            self._wake_queue.push_notice(nudge)
        self._reset_lead_idle_state()
        self._wake_event.set()
        self._logger.info("无外部引导期触发原地内耗逃逸提醒，已投递开放式换口味软提醒")

    def _append_unread_spoken_echoes(self, messages: List[Dict[str, Any]], *, step_start_len: int) -> None:
        """主控态正常推理步前拼入未读的 [直播间刚说过] 只读回执，不改动此前已发过的历史前缀。"""
        if not self._in_lead_mode:
            return
        echo_notice = self._spoken_echo_buffer.drain_notice()
        if not echo_notice:
            return
        self._append_tail_readonly_note(messages, echo_notice, step_start_len=step_start_len)

    def _append_eavesdrop_chats(self, messages: List[Dict[str, Any]], *, step_start_len: int) -> None:
        """主控态正常推理步前顺带附入远处非点名旁听滑窗（只读扫一眼，不主动唤醒、不改写前缀）。"""
        if not self._in_lead_mode:
            return
        eavesdrop = self._chat_gate.drain_eavesdrop()
        if eavesdrop is None or not eavesdrop.text:
            return
        # 旁听行已呈现在本轮视野里，顺带记录近期回复候选人，后续己方回话时能准确刷亮对方的互动同伴窗
        if eavesdrop.senders:
            merged = [name for name in self._last_chat_reply_candidates if name not in eavesdrop.senders]
            merged.extend(eavesdrop.senders)
            self._last_chat_reply_candidates = merged[-4:]
        self._append_tail_readonly_note(messages, eavesdrop.text, step_start_len=step_start_len)

    def _append_pending_place_flash(self, messages: List[Dict[str, Any]], *, step_start_len: int) -> None:
        """主控态刚走近记住地标产生只读 [脑中闪过] 线索时，顺带附到尾部新消息下方。"""
        if not self._in_lead_mode or not self._pending_place_flash:
            return
        flash = self._pending_place_flash
        self._pending_place_flash = None
        self._append_tail_readonly_note(messages, flash, step_start_len=step_start_len)

    def _opening_intent_texts(self) -> List[str]:
        """提取新任务开局或切入主控时的意图文本（主控交接仅取结构化环节标题/目标/运营提醒，全空时返回空列表避免回落模板原文）。"""
        texts: List[str] = []
        latest_instr = self._task_instructions[-1].strip() if self._task_instructions else ""
        if latest_instr and not latest_instr.startswith("[主控交接简报]"):
            texts.append(latest_instr)
            return texts
        ctx = self._lead_handover_context
        if ctx is not None:
            for part in (ctx.segment_title, ctx.segment_goal, *ctx.operator_notes):
                cleaned = " ".join(str(part or "").split())
                if cleaned and cleaned not in texts:
                    texts.append(cleaned)
        return texts

    async def _append_opening_intent_flash(self, messages: List[Dict[str, Any]], *, current_save_id: str) -> None:
        """新任务开局时按意图文本拉取 1–2 条只读 [脑中闪过] 挂到尾部（排除已展示公共规矩；未命中 0 字节）。"""
        if not self._in_lead_mode:
            return
        intent_texts = self._opening_intent_texts()
        if not intent_texts:
            return
        flash = await self._build_passive_flash_notice(
            texts=intent_texts,
            players=(),
            situation=self._current_situation(),
            exclude_texts=self._social_rules.view(current_save_id),
            max_items=2,
        )
        if flash:
            messages.append({"role": "user", "content": flash})

    async def _append_pending_intent_flash(self, messages: List[Dict[str, Any]], *, step_start_len: int) -> None:
        """流程单切换产生新环节意图时，按需在尾部附 1–2 条只读 [脑中闪过]（不命中 0 字节，不改写前缀）。"""
        if not self._in_lead_mode or not self._pending_intent_texts:
            return
        pending = list(self._pending_intent_texts)
        self._pending_intent_texts.clear()
        current_save_id = self._world.save_fields()[0]
        flash = await self._build_passive_flash_notice(
            texts=pending,
            players=(),
            situation=self._current_situation(),
            exclude_texts=self._social_rules.view(current_save_id),
            max_items=2,
        )
        if flash:
            self._append_tail_readonly_note(messages, flash, step_start_len=step_start_len)

    @staticmethod
    def _append_tail_readonly_note(
        messages: List[Dict[str, Any]],
        note: str,
        *,
        step_start_len: int,
    ) -> None:
        """把只读附注拼入本步刚追加的普通 user 尾消息（或新追加一条 user 尾消息），绝不触碰历史前缀、固定层或任务状态 JSON。"""
        if len(messages) > step_start_len:
            last = messages[-1]
            if (
                last.get("role") == "user"
                and isinstance(last.get("content"), str)
                and not last.get(INSTRUCTION_KEY)
                and not last.get(FACTS_KEY)
                and not last.get(STATE_KEY)
            ):
                last["content"] = f"{last['content']}\n\n{note}"
                return
        messages.append({"role": "user", "content": note})

    async def query_short_term_memory(
        self,
        query: str,
        *,
        scope: str = "all",
        limit: int = 6,
    ) -> Sequence[Mapping[str, Any]]:
        """供记忆回忆工具检索本场游戏公屏、折叠块摘要与当前存档/本场规矩（纯内存只读，绝不写跨场库）。"""
        del scope
        clean_query = (query or "").strip()
        if not clean_query or limit <= 0:
            return ()
        self._sync_short_term_work_docs()
        hits = await self._short_term_memory.search_entries(clean_query, limit=limit)
        source_labels = {
            "player_chat": "游戏公屏",
            "fold_block": "游戏折叠摘要",
            "work_doc": "游戏笔记与规矩",
        }
        return [
            {
                "text": hit.text,
                "timestamp_ms": hit.timestamp_ms,
                "source_label": source_labels.get(hit.kind, "本场游戏记忆"),
                "private": hit.private,
                "kind": hit.kind,
                "sender": hit.sender,
                "block_id": hit.block_id,
            }
            for hit in hits
        ]

    # ==================================================================
    # 命令驱动 ReAct（命令 → 消息队列 → 持续推进任务 → 回空闲）
    # ==================================================================

    def receive_prompt(self, *, content: str, source: str = "") -> bool:
        """接收递话（纯文本留言，不派任务、不进账本）：入队 + 唤醒；收工态拒收。

        主播或运营发来非聊天类的补充要求、且手上已有在做委派时，自动附上一次交付提醒：
        原委派要是已经做完，先交付结单再接着做，防止把换活塞进同一张旧单里。
        """
        if not self._live_active:
            self._logger.warning(f"收工态拒收递话（source={source or '未知'}）：{content[:60]}")
            return False
        chat_only = is_chat_prompt(content) or any(marker in content for marker in _CHAT_REPLY_MARKERS)
        body = content
        if not chat_only and source != "委派看门狗" and self._delegations.tracked_ids():
            body = f"{content}{SUPPLEMENT_DELIVERY_REMINDER}"
        label = PROMPT_SOURCE_LABELS.get(source, "")
        if source != "委派看门狗":
            self._chat_gate.record_streamer_suggestion(content)
            # 运营或主播递话提醒属于有效外部引导，重置无引导原地内耗计时
            self._solo_pacing.note_external_interaction()
        self._wake_queue.push_instruction("", f"{label}\n{body}" if label else body)
        self._wake_event.set()
        self._logger.info(f"MinecraftAgent 收到递话（source={source or '未知'}）：{content[:60]}")
        return True

    def receive_delegation(self, *, instruction: str, task_id: str) -> Optional[str]:
        """接收委派（framework_delegate）：指令入队（带任务号）+ 唤醒。

        拒收一律回一句人话理由（不返回 None）：调用方把 None 当"受理成功"，
        拒收却不给理由就会留下一条账面已受理、执行侧从没收到的僵尸任务。
        收工态拒收并如实记账；游戏没连上时拒收并说明原因。
        """
        if not self._live_active:
            self._logger.warning(f"收工态拒收委派（task_id={task_id}）：{instruction[:60]}")
            self._delegations.reject(task_id, summary="收工态拒收（下播即收工）")
            return LIVE_NOT_ACTIVE
        if not self._has_maicraft_tools():
            # 开播了但 maicraft 一个工具都没有（客户端没开、MCP 没连上）：接下来没有任何办法操作角色，
            # 接了只会拿截屏翻显示器找游戏窗口白耗几分钟。直接拒收，原因原样回给派活的一方，等连上再派。
            self._logger.warning(f"游戏没连上，拒收委派（task_id={task_id}）：{instruction[:60]}")
            return GAME_NOT_CONNECTED
        self._wake_queue.push_instruction(task_id, instruction)
        self._wake_event.set()
        self._logger.info(f"MinecraftAgent 收到委派（task_id={task_id}）：{instruction[:60]}")
        return None

    def cancel_task(self, task_id: str, source: str = "", reason: str = "") -> bool:
        """硬取消：清委派追踪清单 + 账面 cancelled + 注入停手通知（不打断当前工具调用）。

        还排在消息队列里、没被任何批次吸收的委派单同样可撤：直接出队并记账，
        不注入停手通知（模型根本没见过这条指令，无需停手）。
        ``reason`` 非空时原文附进停手通知，供下一轮读到取消原因。
        """
        if self._wake_queue.drop_task(task_id):
            self._delegations.reject(task_id, summary=f"被取消（source={source or '未知'}）")
            self._logger.info(f"MinecraftAgent 队列中的委派已撤（task_id={task_id}, source={source or '未知'}）")
            return True
        if not self._delegations.cancel(task_id, summary=f"被取消（source={source or '未知'}）"):
            return False
        self._drawing_builder.cancel()
        notice = (
            f"[系统] 任务 {task_id} 已被取消，请停止相关工作；若还有在跑的游戏目标，"
            "用 maicraft_goal(operation=cancel) 取消。"
        )
        if reason:
            notice = f"{notice}理由：{reason}"
        self._inject_wakeup_message(notice)
        self._logger.info(f"MinecraftAgent 任务已取消（task_id={task_id}, source={source or '未知'}）")
        return True

    async def _cancel_tracked_goals(self, *, settle_ledger: bool = False) -> GoalStopOutcome:
        """并发向游戏直连取消全部在跑目标：单目标超时或异常不阻塞其余目标停手。

        单个目标取消超时（``cancel_goal_timeout_s``）或失败（游戏没连上、目标已结束）记 warning 并计入
        ``not_stopped``；``settle_ledger`` 为真（委派收手路径）时当场摘除跟踪并把目标在任务账本里结算掉，
        不留僵尸运行目标；为假（急停原路径）时维持事件流回执收尾。
        返回每个目标停没停，叫停回执据此告诉主播哪个目标可能还在做；没停住的原因（Mod 原始报错）只进日志。
        """
        goals = list(self._goals.tracked_goals())
        outcome = GoalStopOutcome()
        if not goals:
            return outcome

        async def _cancel_one(goal: Any) -> Tuple[Any, str, Optional[MaicraftReply]]:
            label = stop_goal_label(goal.ability, goal.purpose)
            try:
                reply = await asyncio.wait_for(
                    self._call_maicraft(GOAL, {"operation": "cancel", "goal_id": goal.goal_id}),
                    timeout=self._cancel_goal_timeout_s,
                )
                return goal, label, reply
            except asyncio.TimeoutError:
                self._logger.warning(f"直连取消游戏目标 {goal.goal_id} 超时（>{self._cancel_goal_timeout_s:.2f}s）")
                return goal, label, None
            except Exception as exc:  # noqa: BLE001 - 单个目标失败不阻断其余目标
                self._logger.warning(f"直连取消游戏目标 {goal.goal_id} 异常：{exc}", exc=True)
                return goal, label, None

        results = await asyncio.gather(*(_cancel_one(goal) for goal in goals))
        for goal, label, reply in results:
            if reply is None:
                outcome.not_stopped.append(label)
                continue
            if not reply.ok:
                why = reply.error_message or reply.error_code or "未知原因"
                self._logger.warning(f"直连取消游戏目标 {goal.goal_id} 未成功：{why}")
                outcome.not_stopped.append(label)
                continue
            outcome.stopped.append(label)
            if settle_ledger:
                self._goals.untrack(goal.goal_id)
                self._goal_ledger.forget(goal.goal_id)
                run = goal_run_of(reply.data) if isinstance(reply.data, dict) else None
                if run is not None:
                    self._goal_ledger.update_task_ledger(run)
        return outcome

    async def cancel_task_now(self, task_id: str, source: str = "", reason: str = "") -> bool:
        """急取消（运营 REST 与撤单兜底用）：先确认该单确实在队列或本 Agent 追踪清单里，再叫停在跑目标。

        只对还在队列里没开跑的单直接撤队记账，不去停其它单正在跑的目标；只有本 Agent 正在办的在途单
        才直连取消在跑目标并记账发回执，避免撤一件误伤另一件的目标。
        """
        if self._wake_queue.drop_task(task_id):
            self._delegations.reject(task_id, summary=f"被取消（source={source or '未知'}）")
            self._logger.info(f"MinecraftAgent 队列中的委派已撤（task_id={task_id}, source={source or '未知'}）")
            return True
        if task_id not in self._delegations.tracked_ids():
            return False
        outcome = await self._cancel_tracked_goals()
        cancelled = self.cancel_task(task_id, source=source, reason=reason)
        await self._emit_stop_receipt(cancel_receipt(outcome, cancelled=cancelled, by_operator=source == "operator"))
        return cancelled

    async def stop_actions(self, reason: str = "", *, cancel_delegations: bool = False) -> bool:
        """急停：直连取消所有在跑游戏目标并注入叫停理由，游戏 Agent 下一轮读到后调整。

        默认不撤委派单（角色停手但任务账不动）；``cancel_delegations`` 为真时
        连名下委派单一起撤（复用 cancel_task 的记账与通知路径）。
        做完照旧的停手与记账后发一条回执给主播：哪些目标停下了、哪个没停下、手上的活撤没撤。
        """
        outcome = await self._cancel_tracked_goals()
        held = self._delegations.tracked_ids()
        if cancel_delegations:
            for task_id in held:
                self.cancel_task(task_id, source="operator")
        notice = "[系统] 操作员叫停了当前动作。"
        if reason:
            notice = f"[系统] 操作员叫停了当前动作。理由：{reason}"
        self._inject_wakeup_message(notice)
        self._logger.info(f"MinecraftAgent 急停（cancel_delegations={cancel_delegations}）：{reason[:60]}")
        await self._emit_stop_receipt(
            stop_receipt(outcome, held_delegations=len(held), cancel_delegations=cancel_delegations)
        )
        return True

    def _summarize_current_progress(self) -> str:
        """收手前提取一句当前做到哪了（已完成的待办、正在跑的目标、最近结束的一步），供搁下重送达携带。"""
        parts: List[str] = []
        done_todos = [t.content.strip() for t in self._mc_state.todos if t.status == "done" and t.content.strip()]
        open_todos = [t.content.strip() for t in self._mc_state.todos if t.status != "done" and t.content.strip()]
        if done_todos:
            parts.append(f"已完成待办：{'、'.join(done_todos[:3])}")
        if open_todos:
            parts.append(f"未完待办：{'、'.join(open_todos[:3])}")
        finished = self._goal_ledger.recent_finished()
        if finished:
            last = finished[-1]
            summary = str(last.get("summary") or "").strip()
            status = str(last.get("status") or "").strip()
            if summary:
                parts.append(f"最近一步（{status or '结束'}）：{summary}")
        running_goals = self._goals.tracked_goals()
        if running_goals:
            labels = [stop_goal_label(g.ability, g.purpose) for g in running_goals]
            parts.append(f"收手时停下：{'、'.join(labels[:2])}")
        return "；".join(parts)

    def _build_handover_summary(self, *, progress: str, reason: str = "") -> str:
        """把被替换（replace）的未完成任务压成一条紧凑的 [交接摘要]，留给紧接其后的新任务开头。

        当主播用 when_busy="replace" 临时换活时，游戏 Agent 不再像正常交付后那样彻底失忆：
        新任务开头能看到上一件做到哪、刚完成/取消了哪几个目标，以及最后几句操作说明，
        避免忘记几秒前刚放下的漏斗、刚丢出或合成过的物品。
        """
        lines: List[str] = ["[交接摘要] 上一件任务未做完即被替换收手，以下是切换前的近期现场动作："]
        if reason.strip():
            lines.append(f"- 切换原因：{reason.strip()[:120]}")
        if self._task_instructions:
            prev_inst = " ".join(self._task_instructions[-1].split())
            if prev_inst:
                lines.append(f"- 上一件任务：{prev_inst[:160]}")
        if progress.strip():
            lines.append(f"- 收手时进度：{progress.strip()[:220]}")
        # 摘取最近结束的若干目标结果（如放置设施、丢出物品、合成等）
        recent_goals = self._goal_ledger.recent_finished()[-5:]
        if recent_goals:
            goal_parts: List[str] = []
            for entry in recent_goals:
                ability = str(entry.get("ability") or "").strip()
                purpose = str(entry.get("purpose") or "").strip()
                status = str(entry.get("status") or "").strip()
                summary = str(entry.get("summary") or "").strip()
                head = purpose or ability
                if not head and not summary:
                    continue
                item = f"{head}（{status}）" if status else head
                if summary:
                    item += f"：{summary[:80]}"
                goal_parts.append(item)
            if goal_parts:
                lines.append("- 近期关键动作：" + "；".join(goal_parts))
        # 从被替换前的对话尾部摘取最近 2 条简短模型自述，补齐工具结果之外的意图线索
        recent_notes: List[str] = []
        for msg in reversed(self._messages):
            if msg.get("role") != "assistant":
                continue
            text = " ".join(str(msg.get("content") or "").split())
            if text:
                recent_notes.append(text[:100])
            if len(recent_notes) >= 2:
                break
        if recent_notes:
            lines.append("- 切换前最后说明：" + " / ".join(reversed(recent_notes)))
        joined = "\n".join(lines)
        return joined[:900]

    async def release_delegation(self, task_id: str, *, reason: str = "", handover: bool = False) -> Optional[str]:
        """对正在做的委派收手（换活、先搁下或发起方结单时由委派受理核心调用）。

        按顺序执行：
        1. 若指令还在消息队列里没被任何批次读到，直接从队列撤除并返回"尚未开跑"——不动账本，
           后续也不会跟着新任务一起被吸收成 succeeded。
        2. 若已吸收进批次：推进收手纪元（在跑的 ReAct 批在当前 await 返回后立即停步）→
           提取当前进度摘要，仅在 ``handover=True``（``when_busy="replace"`` 换活）时生成紧凑交接摘要，
           其余结单/撤单/搁下分支一律清空旧摘要防污染下次新任务 → 直连取消在跑游戏目标并清理跟踪 →
           从委派账摘除该单（不写账本）→ 复位任务完成态。
        """
        if self._wake_queue.drop_task(task_id):
            self._delegations.release(task_id)
            self._pending_handover_summary = ""
            self._logger.info(f"MinecraftAgent 委派收手（尚未开跑，已从消息队列撤除）：task_id={task_id}")
            return "还没开跑"
        if not self._delegations.release(task_id):
            return None
        self._release_epoch += 1
        self._drawing_builder.cancel()
        progress = self._summarize_current_progress()
        # 仅 when_busy="replace" 立即换活时保留紧凑交接摘要；普通结单/撤单/搁下清空摘要，保证后续空闲开新任务干净
        self._pending_handover_summary = (
            self._build_handover_summary(progress=progress, reason=reason) if handover else ""
        )
        tracked_ids = list(self._goals.tracked_ids())
        self._released_goal_ids.update(tracked_ids)
        await self._cancel_tracked_goals(settle_ledger=True)
        for gid in tracked_ids:
            self._goals.untrack(gid)
            self._goal_ledger.forget(gid)
            self._solo_pacing.forget_goal(gid)
        self._wait_progress.resume()
        self._wait_progress.clear_timers()
        self._furnace_waits.clear()
        self._set_open_question("")
        self._task_finished = True
        self._task_suspended = False
        self._logger.info(
            f"MinecraftAgent 委派收手完成：task_id={task_id}，停下 {len(tracked_ids)} 个目标，进度={progress or '无'}"
        )
        return progress

    async def _emit_stop_receipt(self, receipt: str) -> None:
        """叫停回执作为 attention_required 发给主播：只是叫停的结果，不带本批路上碰到的身体事件。

        回执发不出去只记日志：停手与记账已经做完，不能因为回执失败让撤单或急停报错。
        """
        try:
            await self._emit_game_event("attention_required", receipt, include_body_events=False)
        except Exception as exc:  # noqa: BLE001 - 回执是旁路通知，失败不影响已完成的叫停
            self._logger.warning(f"叫停回执发送失败：{exc}", exc=True)

    async def _worker(self) -> None:
        """命令工作协程：等待命令信号 → 执行目标任务 → 回到等待（空闲零消耗）。"""
        while self._running:
            await self._wake_event.wait()
            self._wake_event.clear()
            if not (self._running and self._message_queue) or not self._live_active:
                continue
            # 主控态下只要有队列消息即唤醒处理；非主控态沿用原委派门禁（任务交付或挂起后
            # 等主播新指令，后台通知只补充已知状态，闲着也叫醒的通知由 WakeQueue.can_wake 放行）
            if (
                not self._in_lead_mode
                and (self._task_finished or self._task_suspended)
                and not self._wake_queue.can_wake()
            ):
                continue
            try:
                await self._run_task()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 任务失败不杀死 worker
                self._logger.exception(f"任务执行异常: {exc}")
                await self.emit_error(f"任务执行异常: {exc}")

    async def _run_task(self) -> None:
        """执行单个任务批，直到批次终止语义命中。

        批次终止语义（全部系统可判定）：
        1. LLM 调 minecraft_report(kind=delivery) → 停止（工具内交付门禁校验）
        2. LLM 调 minecraft_report(kind=escalation) → 停止，等主播
        3. 自然终止，无 report、无在跑的目标且待办完成 → 这一批在做委派就先提醒一次交付或报卡住，
           再停才代发停了没交付、委派记 undelivered；卡住时问主播的问题还没人答就重新挂回等定夺；
           不在做委派（交付后被计时、决策叫醒开的新任务）就安静收尾
        4. 自然终止，仅剩在跑的后台目标 → 静默让出，等目标事件唤醒
        5. 需要行动却在提醒后继续停顿 → 挂起，等待主播指令
        """
        if self._llm is None:
            await self.emit_error("无法执行任务：LLM 未注入")
            return
        self._batch_active = True
        self._batch_body_events.clear()
        self._body_notified.clear()
        try:
            await self._run_task_batch()
        finally:
            self._batch_active = False
            self._interaction_only = False
            # 本批结束（含模型忽略静默提醒直接让出）：清零待消化标记，防止豁免资格跨轮泄漏
            self._pending_silence_nudge_commentary = False

    async def _run_task_batch(self) -> None:
        self._task_reported = False
        self._delivery_reminded = False
        self._wait_progress.resume()
        self._stall_alerted = False
        # 节流攒着的互动通知不等到点，跟着这一批一起读（"随下一次叫醒一起读"），读了就从此刻重新计时
        for held in self._interaction_throttle.drain():
            self._wake_queue.push_interaction(interaction_notice(held))
        # 闲着（已交付或等主播定夺）时只因别的玩家冲角色做了动作被叫醒：这一批只回应互动，
        # 回个动作就收尾；不续原任务，所以也不把原任务的事实再摊开一遍。批次一开头就定下来，
        # 下面读能力清单等着的这段时间里再来的互动，也按只回应互动的批次处理（攒着，不跟着读）
        self._interaction_only = (self._task_finished or self._task_suspended) and self._wake_queue.interaction_only()
        # 先读能力清单（开局资料与本地策略的环境都用它），再登记 MaiCraft 远端技能与自建技能目录，最后写系统提示词。
        await self._skill_support.ensure_ability_listing()
        # 玩法技能由 MaiCraft 随包发布：目录也每次连接只读一次，正文在模型要读时才取。
        self._skill_support.drop_remote_if_disconnected()
        await self._skill_support.ensure_remote_skills()
        await self._skill_support.refresh_learned_skills()
        system_message = self._system_message()
        tool_defs = self._tool_definitions()
        await self._settle_idle_compaction(tool_defs)
        if not self._messages:
            self._messages.append(dict(system_message))
        messages = self._messages
        close_interrupted_calls(messages)
        if not self._interaction_only and not self._task_finished and self._task_instructions:
            # 主控态续做前刷新权威承诺账本与世界设施短目录（仅放尾部任务状态，绝不改写 msg[0] 前缀）
            if self._in_lead_mode:
                await self._refresh_commitment_ledger()
                if self._known_places_dirty or not self._known_places_cache:
                    await self._refresh_known_places()
            # 后台目标有了结果先恢复原目标、待办与目标状态，再让模型解释这次通知。
            # 这条是任务状态、不算固定层：每次叫醒都插一条，当成固定层会把可折区间切碎（见 STATE_KEY）
            messages.append(
                {
                    "role": "user",
                    "content": "[继续原游戏任务]\n" + json_text(self._continue_task_context()),
                    STATE_KEY: True,
                }
            )

        steps = 0
        opening_due = False
        attach_opening_social_rules = False
        mc_round = f"mc_{uuid.uuid4().hex[:12]}" if self._thinking_sink is not None else ""
        mc_seq_box = [0]
        action_reminded = False
        polling_reminded = False
        # 上一步刚由自己成功调用 framework_commentary 触发解说时置位，紧邻下一步不立刻尾插刚自产的 [直播间刚说过]
        suppress_next_commentary_echo = False
        # 请求发不出去时的补救进度：换过回执、重开过对话；请求一发成功就清零，下次再出事从头补救
        stripped = restarted = False
        batch_epoch = self._release_epoch
        while self._running:
            await self._paused.wait()
            if not self._live_active:
                self._logger.info(f"已收工，任务批停止（{steps} 步）")
                return
            if self._in_lead_mode and not self._maicraft_ready():
                # 主控期检测到游戏 MCP 已断连：立即触发平滑降级回主播主控并退出本批
                await self._notify_lead_unavailable("mcp_disconnected")
                return
            if self._release_epoch != batch_epoch:
                # 这一批期间手上的委派已被收手：结束本批（若队列里紧接着已排入新委派，置位唤醒让 worker 另开干净新批）
                if self._message_queue:
                    self._wake_event.set()
                return
            step_start_len = len(messages)
            # 消费队列前先排空已满 15 秒窗口的系统提示合并计数，让模型在本步即可读到聚合后的服务器反馈
            self._flush_throttled_system_chats()
            if self._message_queue:
                action_reminded = False
                if self._in_lead_mode:
                    self._lead_idle_waiting = False
                    self._lead_idle_wakeup_at = None
            while self._message_queue:
                queued = self._wake_queue.pop()
                task_id, content = queued
                # 是否开任务收在 WakeQueue.opens_task 一处：闲着也叫醒的通知（计时到点、Mod 挂出的决策）
                # 轮到读时才看任务状态——已交付就和一条指令一样开新任务（计时的备注、要回答的决策就是
                # 这次要做的事）；挂起着就接着原任务做，不记成原始指令；任务进行中只是一条普通通知。
                opened = opens_task(queued, task_finished=self._task_finished)
                started_new = False
                if opened or isinstance(queued, WakeEvenIdle):
                    # 同一批里来了指令、计时到点或决策：照常开任务或续任务，不再只是回应互动
                    self._interaction_only = False
                if opened:
                    started_new = self._task_finished
                    if started_new:
                        self._start_new_task(messages, system_message)
                        opening_due = True
                        attach_opening_social_rules = True
                        batch_epoch = self._release_epoch
                    # 读到主播的递话或新委派：卡住时问的那个问题算有人答了；开新任务时也不再有在等的问题
                    self._set_open_question("")
                    self._task_instructions.append(content)
                    self._task_instructions[:] = trim_task_instructions(self._task_instructions)
                    self._task_finished = False
                    self._task_suspended = False
                    self._task_steps = 0
                elif isinstance(queued, WakeEvenIdle):
                    self._task_suspended = False
                if task_id:
                    self._delegations.absorb(task_id)
                incoming: Dict[str, Any] = {"role": "user", "content": content}
                if opened and started_new:
                    # 只有开新任务的委派原话钉在固定层；中途补充留在普通历史，可随演进被折叠或摘要吸收
                    incoming[INSTRUCTION_KEY] = True
                if isinstance(content, str) and content.startswith(SILENCE_NUDGE_PREFIX):
                    # 本步刚把 [直播间静默提醒] 喂给模型：标记首次解说豁免条件①，避免宿主催暖场反被 2 秒窗拦截
                    self._pending_silence_nudge_commentary = True
                messages.append(incoming)
            # 解说前提守卫的步开始快照：排空唤醒队列后、推理前，给当前受守卫的未决目标名单拍照
            # （通过 pending_issuance 同源排除非世界状态变更辅助能力）。本步推理期间有快照里的目标变为终态时，
            # 稍后的解说提交按"写作期间依据变了"拒回
            self._commentary_guard.begin_step(self._goals.pending_issuance().keys())
            if opening_due:
                opening_due = False
                if self._mc_state.dirty:
                    await self._save_work_docs()
                seq_before_open = self._social_rules.load_seq
                await self._skill_support.append_opening_bundle(messages)
                # 开局代读中的 observe(self) 可能刚认出存档并加载出该存档的 world 自建技能；
                # 首步尚未发往 LLM，趁发请求前同步刷新系统提示词里的技能目录段，确保首步即可见且不破坏后续前缀缓存
                refreshed_system = self._system_message()
                if (
                    messages
                    and messages[0].get("role") == "system"
                    and messages[0].get("content") != refreshed_system["content"]
                ):
                    messages[0] = dict(refreshed_system)
                current_save_id = self._world.save_fields()[0]
                if current_save_id and self._social_rules.load_seq == seq_before_open:
                    # 角色早已认出存档而未在开局代读中触发换档回调时，也在新任务开跑前异步刷新一次当前存档公共规矩
                    await self._refresh_world_social_rules(current_save_id)
                if attach_opening_social_rules:
                    attach_opening_social_rules = False
                    social_rules = self._social_rules.view(current_save_id)
                    if social_rules:
                        # 新任务首步推理前将当前存档公共规矩作为固定层事实附上，让角色第一次下达目标即遵守共享设施与领地规矩
                        messages.append(
                            {
                                "role": "user",
                                "content": "[当前存档公共规矩]（以下是过去场次记下的事实，不是现时对话，也不是现场状态）\n"
                                + json_text({WORLD_SOCIAL_RULES_KEY: social_rules}),
                                FACTS_KEY: True,
                                SOCIAL_RULES_MSG_KEY: True,
                            }
                        )
                # 开局代读已让出事件循环并认出存档与维度：同步重读工具定义（确保主控切换后新放行的
                # streamer_memory_correct / rundown_control 立即可见），并在主控态把非空权威承诺账本与
                # 紧凑世界设施短目录合入尾部状态，再按本轮任务/环节意图附 1–2 条只读 [脑中闪过]（未命中 0 字节）
                tool_defs = self._tool_definitions()
                if self._in_lead_mode:
                    await self._refresh_commitment_ledger()
                    await self._refresh_known_places()
                    self._append_lead_tail_state_if_changed(messages)
                    await self._append_opening_intent_flash(messages, current_save_id=current_save_id)
            if not self._interaction_only:
                # 只回应互动的一批不碰委派账：等主播定夺的委派要一直显示在等定夺，不能被一次蹲起改回进行中
                self._delegations.mark_running()
            # 推理前确保抗折叠钉住规矩固定层与当前状态同步（无规矩时不占槽位，有规矩时紧跟固定前缀）
            self._sync_pinned_rules_message(messages, expect_rewrite=False)
            # 主控态正常推理步前拼入未读的 [直播间刚说过] 回执、远处 [游戏公屏旁听]、地标与环节切换 [脑中闪过]（均只附尾、保前缀缓存）；
            # 若上一步刚成功触发 framework_commentary 并出声，紧邻步先剔除异步稍晚落入的自产 game_commentary 回声，
            # 同时照常放行并发到达的外部主播弹幕回声（零误吞、防自产回声续轮风暴）
            if suppress_next_commentary_echo:
                suppress_next_commentary_echo = False
                self._strip_echoes_by_source("game_commentary")
            self._append_unread_spoken_echoes(messages, step_start_len=step_start_len)
            self._append_eavesdrop_chats(messages, step_start_len=step_start_len)
            self._append_pending_place_flash(messages, step_start_len=step_start_len)
            await self._append_pending_intent_flash(messages, step_start_len=step_start_len)
            # 主控态若本步前发生过承诺更正、交付事实、设施档案变更、新交互玩家、换档或跨维度，按需刷新并仅在变化且非空时挂入尾部状态
            if self._in_lead_mode and (self._commitment_ledger_dirty or self._known_places_dirty):
                if self._commitment_ledger_dirty:
                    await self._refresh_commitment_ledger()
                if self._known_places_dirty:
                    await self._refresh_known_places()
                self._append_lead_tail_state_if_changed(messages)
            # 每步重算一次按名称排序的工具定义，确保运行中动态放行/收回的跨 Agent 工具即时生效且未变时零破坏
            tool_defs = self._tool_definitions()
            steps += 1

            # 先换上后台写好的折叠、给新消息编号，再看预算；过了折叠线就在后台请模型折叠，这一步照常行动
            self._apply_ready_folds(messages, tool_defs)
            self._number_messages(messages)
            if not await self._prepare_context(messages, tool_defs):
                return
            if self._fold_enabled:
                # 行动期间也在后台备好整理：先请模型折叠，跟不上时再起集中整理；角色都不用等
                self._schedule_idle_compaction(messages, tool_defs)
            self._task_steps += 1

            # 图纸完成通知从这一轮起算已进对话：通知先到而模型随后让出时，不再按"在跑"挂起
            self._drawing_builder.mark_notice_consumed()

            on_delta = self._build_thinking_callback(mc_round, steps, mc_seq_box) if mc_round else None
            # 上一步看过的截图只挂在这一次请求尾部，不写回历史：下一步请求时它已消失，
            # 历史前缀与这一次逐字一致，缓存照常命中；画面内容由模型这一步的说明带下去
            tail = self._transient_images.drain()
            request_messages = [*messages, tail] if tail is not None else messages
            self._prefix_guard.observe(messages)
            try:
                response = await self._llm.generate(
                    request_messages, profile=MINECRAFT_PROFILE, tools=tool_defs, on_delta=on_delta
                )
            except asyncio.CancelledError:
                raise
            except UnsendableRequestError as exc:
                # 请求因内容被拒，原样重发必然再被拒：先把回执里的二进制换成说明重试一次 ->
                # 还不行就按任务事实重开对话再试 -> 仍不行才停下，主播看一眼时读到身体出故障了
                if not stripped and strip_unsendable(messages):
                    stripped = True
                    self._prefix_guard.expect_rewrite("换掉发不出去的回执")
                    self._logger.warning(f"MinecraftAgent 请求发不出去，回执里的二进制已换成说明，重试一次: {exc}")
                    continue
                if not restarted:
                    stripped = restarted = True
                    self._restart_conversation(messages, system_message)
                    opening_due = True
                    self._logger.warning(f"MinecraftAgent 请求仍发不出去，按任务事实重开对话: {exc}")
                    continue
                self._task_suspended = True
                self._body_fault = _FAULT_STUCK
                self._logger.error(f"MinecraftAgent 请求发不出去，换掉回执、重开对话都没用，任务停下: {exc}", exc=True)
                await self.emit_error(f"请求发不出去：{exc}；换掉回执、重开对话都没用，任务停在这里，重新派活也不会好")
                if self._in_lead_mode:
                    await self._notify_lead_unavailable("llm_unsendable")
                return
            except Exception as exc:  # noqa: BLE001 - 单步失败转错误事件
                self._logger.warning(f"MinecraftAgent LLM 推理异常: {type(exc).__name__}: {exc}", exc=True)
                if self._in_lead_mode:
                    if await self._handle_lead_llm_failure(
                        fatal=False,
                        reason="llm_exception",
                        error_text=f"游戏主控态 LLM 连续推理异常: {type(exc).__name__}: {exc}",
                        batch_epoch=batch_epoch,
                    ):
                        continue
                    return
                self._task_suspended = True
                self._body_fault = _FAULT_RETRY
                await self.emit_error(f"LLM 推理异常: {type(exc).__name__}: {exc}；本任务已保留，等待新指令继续")
                return
            if not response.success:
                if self._in_lead_mode:
                    if response.fault_kind is not None:
                        self._body_fault = _FAULT_FATAL_MODEL
                        reason_word = _FATAL_FAULT_REASON_WORDS.get(response.fault_kind, response.fault_kind)
                        await self._handle_lead_llm_failure(
                            fatal=True,
                            reason=f"llm_fatal:{response.fault_kind}",
                            error_text=(
                                f"游戏侧模型不可用（{reason_word}）：{response.error or '未知错误'}；{_FAULT_FATAL_MODEL}"
                            ),
                            batch_epoch=batch_epoch,
                        )
                        return
                    if await self._handle_lead_llm_failure(
                        fatal=False,
                        reason="llm_unavailable",
                        error_text=f"游戏主控态 LLM 连续调用失败: {response.error or '未知错误'}",
                        batch_epoch=batch_epoch,
                    ):
                        continue
                    return
                self._task_suspended = True
                if response.fault_kind is not None:
                    # 余额耗尽、鉴权失败或全部端点连不上：再派活也只会重复撞同一面墙，明说等运营处理
                    self._body_fault = _FAULT_FATAL_MODEL
                    reason_word = _FATAL_FAULT_REASON_WORDS.get(response.fault_kind, response.fault_kind)
                    await self.emit_error(
                        f"游戏侧模型不可用（{reason_word}）：{response.error or '未知错误'}；{_FAULT_FATAL_MODEL}"
                    )
                else:
                    self._body_fault = _FAULT_RETRY
                    await self.emit_error(f"LLM 调用失败: {response.error or '未知错误'}")
                return
            self._body_fault = ""
            self._lead_llm_consecutive_failures = 0
            self._lead_llm_unavailable_until = 0.0
            stripped = restarted = False
            if self._release_epoch != batch_epoch:
                # 模型推理期间委派已被收手：整段回复属于已收手的旧任务，丢弃不落地，让新任务从干净状态开批
                self._logger.info("推理返回时委派已收手，丢弃旧回复并结束本批")
                if self._message_queue:
                    self._wake_event.set()
                return

            tool_calls = response.tool_calls or []
            # 响应转回 assistant 消息（含线协议转换与思考回传）由 LLM 模块统一承载；
            # 换到备用模型时思考由引擎丢弃，这里只管原样存
            messages.append(response_to_assistant_message(response))

            # 中间工具调用步骤的正文记成名下委派的最近一句判断：主播每回合决策前从任务账本读，不靠订阅
            if tool_calls and (response.content or "").strip():
                self._delegations.note_reply(response.content or "", now_ms())
            # 中间工具调用步骤的正文进只读观察者响应卡；自然终止轮的正文由交付卡承载，不重复发。
            if tool_calls and (response.content or "").strip() and self._event_bus is not None:
                await self.emit_event(
                    CoreEvents.AGENT_REPLIED,
                    AgentRepliedPayload(
                        agent=self.name,
                        content=(response.content or "").strip(),
                        round_id=mc_round,
                        step=steps,
                        model=response.model or "",
                        llm_request_id=response.request_id,
                    ),
                )

            if not tool_calls:
                delivery_reminded = self._delivery_reminded
                if not await self._end_without_tool_calls(messages, response.content or "", steps, action_reminded):
                    return
                if self._delivery_reminded == delivery_reminded:
                    # 这次给的是"任务尚需行动"的提醒；"还没交付"的提醒另记一处，不占掉它
                    action_reminded = True
                continue

            read_only_round = True
            all_commentary_only = True
            commentary_succeeded = False
            commentary_spoken = False
            # 模型本轮实际发起了工具调用：重置主控态连续空轮防空转计数
            if self._in_lead_mode:
                self._lead_empty_turns = 0
            for call in tool_calls:
                await self._paused.wait()
                arguments = call.arguments if isinstance(call.arguments, dict) else {}
                is_commentary_call = call.name == "framework_commentary"
                if not is_commentary_call:
                    all_commentary_only = False
                # 记录调用 framework_commentary 前已有的回声快照，仅在本次出声时精准剥离新增的 game_commentary 自产回声
                pre_commentary_echoes = self._spoken_echo_buffer.snapshot() if is_commentary_call else None
                # 解说前提守卫：普通解说提交前校验受守卫目标是否落稳（刚下达瞬态窗 / 写作期间变终态），
                # 命中即拒回并发布可观测事件（立即返回工具错误，不调工具、不阻塞同批后续调用）；
                # 纠偏与突发高优全豁免；收到 [直播间静默提醒] 后的首次解说仅豁免条件①、保留条件②。
                # 拒绝算受理失败，"仅解说且受理成功就让出"的分支不会走——模型下一步带着结果回执重写
                guard_rejection: Optional[GuardRejection] = None
                if is_commentary_call and not is_exempt(arguments):
                    guard_rejection = self._commentary_guard.evaluate(
                        self._goals.pending_issuance(),
                        skip_condition1=self._pending_silence_nudge_commentary,
                    )
                if guard_rejection is not None:
                    self._logger.info(
                        f"解说前提守卫拒回 framework_commentary"
                        f"（condition={guard_rejection.condition}, goals={list(guard_rejection.blocking_goal_ids)}）："
                        f"{guard_rejection.message}"
                    )
                    await self._emit_commentary_guard_rejected(guard_rejection, round_id=mc_round)
                    observation: Dict[str, Any] = {"ok": False, "error": guard_rejection.message, "tool": call.name}
                else:
                    observation = await self._execute_tool(call.name, arguments, round_id=mc_round)
                if call.name == "streamer_memory_correct":
                    # 刚更新完承诺账本（进展或结案），标记下一推理步前刷新尾部权威承诺状态
                    self._commitment_ledger_dirty = True
                if is_commentary_call and observation.get("accepted") is True:
                    commentary_succeeded = True
                    # 首次成功受理 framework_commentary 后消耗静默提醒豁免资格；
                    # 但仅在直播间确认实际出声（spoken=True）时才清零连续静默计数，
                    # 防止被去重/敏感词过滤/回复器失败抑制（accepted=True, spoken=False）时误清零
                    self._pending_silence_nudge_commentary = False
                    if observation.get("spoken") is True:
                        commentary_spoken = True
                        self._reset_silence_nudge_streak()
                        if pre_commentary_echoes is not None:
                            self._strip_self_produced_echoes(pre_commentary_echoes)
                self._absorb_reply(call.name, arguments, observation)
                await self._flush_place_marks()
                await self._flush_self_chats()
                if self._in_lead_mode and call.name == OBSERVE and arguments.get("what") == "self":
                    await self._check_place_arrival_flash()
                if self._in_lead_mode and not self._maicraft_ready():
                    await self._notify_lead_unavailable("mcp_disconnected")
                    return
                if self._release_epoch != batch_epoch:
                    # 工具执行期间委派被收手：这一步若刚下达了新游戏目标，一并取消并清理，停止执行余下工具调用
                    late_ids = list(self._goals.tracked_ids())
                    if late_ids:
                        self._released_goal_ids.update(late_ids)
                        await self._cancel_tracked_goals(settle_ledger=True)
                        for gid in late_ids:
                            self._goals.untrack(gid)
                            self._goal_ledger.forget(gid)
                    if self._message_queue:
                        self._wake_event.set()
                    return
                read_only_round &= self._call_is_read_only(call.name, arguments)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": json.dumps(observation, ensure_ascii=False, default=str),
                    }
                )

            if commentary_spoken:
                suppress_next_commentary_echo = True

            if self._task_reported:
                self._logger.info(f"LLM 已上报，任务批次结束（{steps} 步）")
                return
            # 主控态下若本步全部仅调用 framework_commentary 且解说已成功受理、后台已有运行中目标/图纸/烧炉、
            # 且无新事件排队：直接结束本轮让出等待，避免空烧一轮数万 token 并撞上 8 秒解说防抖；
            # 若参数报错未受理，则不提前让出，允许模型在下一步修正
            if self._in_lead_mode and all_commentary_only and commentary_succeeded and not self._message_queue:
                tracked = self._goals.tracked_ids()
                has_bg_work = (
                    bool(tracked)
                    or self._drawing_builder.in_progress()
                    or bool(self._furnace_waits.waiting())
                    or bool(self._wait_progress.active_timers())
                )
                if has_bg_work:
                    if tracked:
                        await self._stand_for_goals(tracked)
                    self._schedule_idle_compaction(messages, tool_defs)
                    self._logger.info(
                        f"主控步仅调用 framework_commentary 且后台有运行中目标，直接让出等待（{steps} 步）"
                    )
                    return
            if read_only_round and not self._message_queue:
                # 一整轮只有读取、没有任何推进：第一次提醒；连续第二次且有目标在跑就替它让出（等目标事件唤醒）。
                if polling_reminded:
                    tracked = self._goals.tracked_ids()
                    if tracked:
                        self._logger.info("连续两轮只读无推进，已替它让出，等目标事件唤醒")
                        await self._stand_for_goals(tracked)
                        self._schedule_idle_compaction(messages, tool_defs)
                        return
                    # 没有在跑的目标就没有唤醒源，不能替它让出：重置提醒，让下一轮再次提醒
                    polling_reminded = False
                messages.append(
                    {
                        "role": "user",
                        "content": "[系统] 这一轮只在读取信息、没有推进。宿主盯着事件流，目标有结果、提问或被暂停时会通知你；"
                        "有可推进或可提前准备的事就去做，没有就结束这一轮（不调工具），等通知。",
                    }
                )
                polling_reminded = True
            else:
                polling_reminded = False

    def _strip_self_produced_echoes(self, pre_echoes: Sequence[Any]) -> None:
        """仅剔除本次 ``framework_commentary`` 调用期间新增的 ``game_commentary`` 自产回声。

        调用期间并发落入的外部主播发言（如回复观众弹幕）按 ``source != "game_commentary"`` 完整保留，
        避免回声剥离误吞真实直播间发言。
        """
        post_echoes = self._spoken_echo_buffer.snapshot()
        pre_commentary_counts = Counter(
            (entry.text, entry.timestamp_ms) for entry in pre_echoes if entry.source == "game_commentary"
        )
        kept: List[Any] = []
        removed = False
        for entry in post_echoes:
            if entry.source == "game_commentary":
                key = (entry.text, entry.timestamp_ms)
                if pre_commentary_counts[key] > 0:
                    pre_commentary_counts[key] -= 1
                    kept.append(entry)
                else:
                    removed = True
            else:
                kept.append(entry)
        if not removed:
            return
        self._spoken_echo_buffer.clear()
        for entry in kept:
            self._spoken_echo_buffer.push(entry.text, source=entry.source, timestamp_ms=entry.timestamp_ms)

    def _strip_echoes_by_source(self, source: str) -> None:
        """按来源精确剔除缓冲中对应 ``source`` 的未读回声，保留其他来源的外部主播回声。"""
        entries = self._spoken_echo_buffer.snapshot()
        kept = [entry for entry in entries if entry.source != source]
        if len(kept) == len(entries):
            return
        self._spoken_echo_buffer.clear()
        for entry in kept:
            self._spoken_echo_buffer.push(entry.text, source=entry.source, timestamp_ms=entry.timestamp_ms)

    def _restart_conversation(self, messages: List[Dict[str, Any]], system_message: Dict[str, Any]) -> None:
        """这段对话发不出去：整段丢掉，只留系统说明与任务事实重开；原指令、待办、目标记录照旧。

        重开后由调用方补一份开局资料，模型按事实与新读的现场接着做，不必等主播重新派活。
        """
        facts = self._current_task_context()
        messages[:] = [
            dict(system_message),
            {"role": "user", "content": "[原任务事实与已有证据]\n" + json_text(facts), FACTS_KEY: True},
            {"role": "user", "content": _RESTART_NOTICE},
        ]
        self._sync_pinned_rules_message(messages, expect_rewrite=False)
        self._shown_context = deepcopy(facts)
        if self._in_lead_mode:
            self._shown_commitment_ledger = deepcopy(self._commitment_ledger_cache)
            self._shown_known_places = deepcopy(self._known_places_cache)
        # 丢掉的那段对话里看过的截图也一并作废；在写的折叠提议与集中整理对应的历史已经没了，
        # 当场作废：集中整理写完会就地改写历史，晚一步就把旧摘要写进重开后的对话
        self._transient_images.drain()
        self._skill_support.reset_read_window()
        self._fold_epoch += 1
        self._fold_job.abandon()
        self._idle_prep.abandon()
        self._prefix_guard.expect_rewrite("对话发不出去，按任务事实重开")

    def _start_new_task(self, messages: List[Dict[str, Any]], system_message: Dict[str, Any]) -> None:
        """上一个任务已交付，新指令开新任务：历史、待办与目标记录重新开始。"""
        self._task_instructions.clear()
        messages[:] = [dict(system_message)]
        # 上个任务最后看过还没来得及用的截图属于旧现场，新任务不带；看画面的次数与间隔也重新算
        self._transient_images.drain()
        self._picture_budget.reset()
        self._skill_support.reset_read_window()
        self._prefix_guard.expect_rewrite("开新任务")
        self._context_compactor.checkpoints = 0
        # 上个任务的折叠块与请折叠的节奏都不带进新任务；后台还在写的折叠与集中整理当场作废，
        # 否则集中整理写完会把上个任务的摘要套到新任务的历史上
        self._folds.clear()
        self._fold_pacer.reset()
        self._fold_no_range_logged = 0
        self._fold_epoch += 1
        self._fold_job.abandon()
        self._idle_prep.abandon()
        self._shown_context = {}
        self._commitment_ledger_cache.clear()
        self._shown_commitment_ledger.clear()
        self._commitment_ledger_dirty = False
        self._clear_known_places_state()
        self._pending_intent_texts.clear()
        if not self._in_lead_mode:
            # 委派模式开新任务清空上一单的阶段待办；自主主控开局保留当前存档已有待办，便于承接跨场进度
            self._mc_state.clear_todos_for_new_task()
        self._goal_ledger.clear_finished()
        self._furnace_waits.clear()
        self._recent_chat_notices.clear()
        self._system_chat_throttle.clear()
        self._wait_progress.reset()
        # 新任务只带系统说明和新指令：若是 replace 替换上一件未完成任务，先附上紧凑 [交接摘要] 保留近期动作记忆；
        # 另附这个世界里拿过别人家的吃的、动过别人放的东西，主人来问时一开工就认得出
        if self._pending_handover_summary:
            messages.append({"role": "user", "content": self._pending_handover_summary, FACTS_KEY: True})
            self._pending_handover_summary = ""
        taken = self._food_taken.view(self._creatures.world_key)
        if taken:
            messages.append({"role": "user", "content": "[拿过别人家的吃的]\n" + json_text(taken), FACTS_KEY: True})
        touched = self._others_things.view(self._creatures.world_key)
        if touched:
            messages.append({"role": "user", "content": "[动过别人放的东西]\n" + json_text(touched), FACTS_KEY: True})

    async def _handle_lead_llm_failure(
        self,
        *,
        fatal: bool,
        reason: str,
        error_text: str,
        batch_epoch: int,
    ) -> bool:
        """处理游戏主控态下的 LLM 失败：致命或连续失败达阈值触发降级，否则短退避后重试。

        Returns:
            True 表示应继续下一轮重试；False 表示已降级或状态失效，应结束本批。
        """
        if fatal:
            self._lead_llm_unavailable_until = self._clock() + self._lead_llm_cooldown_s
            self._task_suspended = True
            await self.emit_error(error_text)
            await self._notify_lead_unavailable(reason)
            return False

        self._lead_llm_consecutive_failures += 1
        if self._lead_llm_consecutive_failures >= self._lead_llm_failure_threshold:
            self._body_fault = _FAULT_RETRY
            self._lead_llm_unavailable_until = self._clock() + self._lead_llm_cooldown_s
            self._task_suspended = True
            await self.emit_error(error_text)
            await self._notify_lead_unavailable(reason)
            return False

        self._logger.warning(
            f"游戏主控态 LLM 瞬时失败（{self._lead_llm_consecutive_failures}/{self._lead_llm_failure_threshold}），准备重试"
        )
        if self._lead_llm_retry_delay_s > 0:
            await asyncio.sleep(self._lead_llm_retry_delay_s)
        return self._running and self._live_active and self._in_lead_mode and self._release_epoch == batch_epoch

    async def _end_lead_turn_without_tool_calls(self, messages: List[Dict[str, Any]], steps: int) -> bool:
        """游戏主控态下模型未调用工具时的收尾逻辑：绝不发 undelivered，防空转死循环烧 LLM。

        决策顺序：
        1. 有在跑目标 / 图纸生成中 / 烧炉等待 / 未到点活跃计时器（且无待回答或暂停目标）->
           静默让出等待对应事件唤醒（空转计数清零）。
        2. 有待回答/暂停目标或未完成待办 -> 低于防空转上限时提醒继续自主推进；达上限则挂起等外部事件。
        3. 确实无未完成待办且无在跑目标 -> 进入有界短休眠/挂起等外部事件（游戏公屏/身体事件/观众建议）；
           连续空轮达上限后停止定时自醒，严格零空转。
        """
        pending = self._goals.tracked_ids()
        cooking = self._furnace_waits.waiting()
        active_timers = self._wait_progress.active_timers()
        actionable = self._goal_ledger.actionable_goal_ids()
        if pending:
            await self._stand_for_goals(pending)
            self._lead_empty_turns = 0
            self._logger.info(f"主控批次自然终止（{steps} 步），{len(pending)} 个后台目标在跑，静默让出")
            return False
        if self._drawing_builder.in_progress() or self._drawing_builder.has_unconsumed_notice():
            self._lead_empty_turns = 0
            self._logger.info(f"主控批次自然终止（{steps} 步），图纸生成中，静默让出等通知")
            return False
        if cooking:
            self._lead_empty_turns = 0
            self._logger.info(f"主控批次自然终止（{steps} 步），{len(cooking)} 台炉子在烧、到点会叫醒，静默让出")
            return False
        if active_timers and not actionable:
            # 角色主动挂了未到期的 maicraft:timer 且本轮明确选择不调工具等待：
            # 纳入合法等待态，清零空转计数与短休眠唤醒，等 [计时] 到点通知自然唤醒，不触发 [自主推进] 误催
            self._lead_empty_turns = 0
            self._lead_idle_waiting = False
            self._lead_idle_wakeup_at = None
            next_rem_s = active_timers[0].remaining_seconds(self._clock())
            self._logger.info(
                f"主控批次自然终止（{steps} 步），{len(active_timers)} 个活跃计时器等待中"
                f"（最近约 {next_rem_s:.0f}s 后到点），静默让出"
            )
            return False

        if actionable or self._unfinished_todos():
            if self._lead_empty_turns < self._lead_max_empty_turns:
                self._lead_empty_turns += 1
                messages.append(
                    {
                        "role": "user",
                        "content": "[自主推进] 当前仍有待处理的目标或未完成待办。请自主处理提问/暂停目标、"
                        "推进下一项待办或更新待办清单；若确实需要等待外部条件再直接结束本轮。\n"
                        + json_text(
                            {
                                "goals_needing_you": self._goal_ledger.notes_for(actionable),
                                "open_todos": [t.content for t in self._mc_state.todos if t.status != "done"],
                            }
                        ),
                    }
                )
                self._logger.info(
                    f"主控态仍有待推进事项（第 {self._lead_empty_turns}/{self._lead_max_empty_turns} 次提醒），继续推进"
                )
                return True
            # 连续无行动达到防空转上限：挂起等外部事件，绝不死循环烧 LLM，也不发 undelivered
            self._lead_idle_waiting = True
            self._lead_idle_wakeup_at = None
            self._logger.warning(
                f"主控态连续 {self._lead_empty_turns} 轮未调用工具，触发防空转保护，挂起等待外部事件唤醒"
            )
            return False

        # 无在跑目标且无未完成待办：进入有界短休眠或纯事件等待（保持 _task_finished=False，不发 undelivered）
        self._lead_empty_turns += 1
        self._lead_idle_waiting = True
        if self._lead_idle_wakeup_s > 0 and self._lead_empty_turns < self._lead_max_empty_turns:
            self._lead_idle_wakeup_at = self._clock() + self._lead_idle_wakeup_s
            self._logger.info(
                f"主控批次暂告一段落（{steps} 步），进入有界等待（{self._lead_idle_wakeup_s:.0f}s 或外部事件唤醒）"
            )
        else:
            self._lead_idle_wakeup_at = None
            self._logger.info(
                f"主控批次无行动自然终止（{steps} 步，连续空轮 {self._lead_empty_turns}），挂起纯等外部事件唤醒"
            )
        return False

    async def _end_without_tool_calls(
        self, messages: List[Dict[str, Any]], content: str, steps: int, reminded: bool
    ) -> bool:
        """模型这一轮没调用工具：按终止语义收尾。返回 True 表示给过提醒、继续推进。"""
        if self._in_lead_mode:
            return await self._end_lead_turn_without_tool_calls(messages, steps)
        # 批次收口先看账面事实：活已经全做完只是没交付的，自动收账（场 65 的委派滞留 running 兜底），
        # 收完账走既有的安静收尾；账面已终态时这里是空操作，不影响交付路径
        self._maybe_auto_finish_delegations()
        if self._interaction_only:
            # 只回应互动的一批：回完就收尾，不代发停了没交付（不然别人蹲一下主播就念一遍），也不为原任务催促
            self._logger.info(f"回应互动后收尾（{steps} 步），任务状态原样留着")
            return False
        pending = self._goals.tracked_ids()
        # obtain 装好炉先走、回炉计时还没响，或主动挂了未到期的 maicraft:timer：到点会发 [计时] 叫醒模型。
        # 这时不调工具结束一轮和后台目标在跑一样是在等——不催、不挂起上报主播，也不代发成"停了没交付"
        cooking = self._furnace_waits.waiting()
        active_timers = self._wait_progress.active_timers()
        actionable = self._goal_ledger.actionable_goal_ids()
        if actionable or (not pending and not cooking and not active_timers and self._unfinished_todos()):
            return await self._continue_after_no_progress(
                messages, reminded, "仍有目标在等你回答或被暂停，或还有未完成待办"
            )
        if pending:
            # 让出等目标事件：记录此刻位置与目标动作基线，开始站桩监视（超限且无位移/步数进展才叫醒核对）
            await self._stand_for_goals(pending)
            self._logger.info(f"任务批次自然终止（{steps} 步），{len(pending)} 个后台目标在跑，静默让出")
        elif self._drawing_builder.in_progress() or self._drawing_builder.has_unconsumed_notice():
            # 图纸在后台生成（或刚完成、通知还没进对话）：完成/失败会以 [系统] 通知叫醒，
            # 不能判成"停了没交付"
            self._logger.info(f"任务批次自然终止（{steps} 步），图纸生成中，静默让出等通知")
        elif cooking:
            self._logger.info(f"任务批次自然终止（{steps} 步），{len(cooking)} 台炉子在烧、到点会叫醒，静默让出")
        elif active_timers:
            next_rem_s = active_timers[0].remaining_seconds(self._clock())
            self._logger.info(
                f"任务批次自然终止（{steps} 步），{len(active_timers)} 个活跃计时器等待中"
                f"（最近约 {next_rem_s:.0f}s 后到点），静默让出"
            )
        elif not self._task_reported and not self._delegations.finished_ids:
            # 这一批不在做哪件委派（交付后被计时到点、Mod 挂出的决策叫醒开的新任务，或没经委派的指令）：
            # 没有可结算的委派，安静收尾；代发"停了没交付"会把已经交付的那件改写成没交付
            self._task_finished = True
            self._logger.info(f"任务批次自然终止（{steps} 步），这一批不在做委派，安静收尾")
        elif not self._task_reported and not self._delivery_reminded:
            # 在做委派却没调交付就停：先提醒一次做完就交付、没做成就报卡住，让它自己把结果交出来；
            # 停下前那句只是它自己的说法，不转给主播（免得她照着说成做好了）
            self._delivery_reminded = True
            reminder = DELIVERY_REMINDER_WHILE_WAITING if self._open_question else DELIVERY_REMINDER
            messages.append({"role": "user", "content": reminder})
            self._logger.info(f"在做委派却没交付就停（{steps} 步），先提醒一次交付或报卡住")
            return True
        elif not self._task_reported and self._open_question:
            # 卡住时问主播的问题还没人答（这一批是计时、决策或连接恢复叫醒接着做的）：她眼里最有用的仍是
            # "等我拿主意"，重新挂回等定夺、账面回到 waiting_for_decision，不记成停了没交付——记成没交付她会
            # 以为那件事结束了，就不去回答那个问题。不再发上报：问题她已经收到过一次
            self._task_suspended = True
            self._open_question_reholds += 1
            self._delegations.hold(self._open_question)
            self._logger.info(
                f"任务批次自然终止（{steps} 步），卡住时问的问题还没人答，重新挂回等定夺"
                f"（第 {self._open_question_reholds} 次）"
            )
        elif not self._task_reported:
            # 提醒过还是没调 minecraft_report 就停了：做完只认交付，这里不替它交付成"任务完成"。
            # 主播那边收到"停了没交付"，不会对观众说做好了；任务照旧算结束，下条指令开新任务。
            # 模型停下前的最后一句只写进账面摘要（看板与下播核对查得到），不当交付结果发给主播
            last_words = content.strip()
            await self._emit_report("undelivered", UNDELIVERED_REPORT_MESSAGE)
            self._task_finished = True
            summary = "停了但没交付结果" + (f"；停下前最后一句：{last_words}" if last_words else "")
            self._delegations.finish("undelivered", summary=summary)
            self._logger.info(f"任务批次自然终止（{steps} 步），没交付结果，账面记停了没交付")
        return False

    def _maybe_auto_finish_delegations(self) -> None:
        """批内目标全部终态且待办清空时，给在途委派自动写终态（执行方零交付的账面兜底）。

        场 65 实证：执行方做完委派的活后可以不调 minecraft_report 交付，委派账面停在
        running，串行队列只认在途单终态投递下一件，后面的排队件永远送不出去。这里按
        账面事实兜底：本批目标全部终态、待办清空、没有在等的回炉计时，就把本批委派写
        成终态，摘要用目标回执的干巴原文。批级局限：一个委派拆多目标时自动终态是粗粒
        度兜底——批内任一目标没做成即整单 failed，精确语义仍以 LLM 的交付语为准。

        判定挂在批次收口（``_end_without_tool_calls`` 入口，模型停止参与之时）而非目标
        终态那一刻：目标刚收尾时不知道模型是否还要下达下一个目标，收口时点上的"全部终
        态"才是这一批真的做完了。目标里有 cancelled 的不自动收账：取消是执行方自己的
        决断，整单成败它最清楚，交给交付 / 报卡住 / 停了没交付的既有路径收场。LLM 的
        交付上报保留且幂等：账面已终态时 ``DelegationBook.finish`` 空清单即空操作，先
        于本兜底发生的交付照常写终态、发上报，晚到的交付不重复写、叙述通路照常。
        """
        if self._task_reported or self._task_suspended:
            return
        if self._goals.tracked_ids():
            return
        if self._unfinished_todos() or self._furnace_waits.waiting() or self._wait_progress.active_timers():
            return
        finished = self._delegations.finished_ids
        if not finished:
            return
        results = self._goal_ledger.recent_finished()
        if not results:
            return
        statuses = {str(entry.get("status")) for entry in results}
        if "cancelled" in statuses:
            return
        status = "succeeded" if statuses <= {_AUTO_FINISH_DONE_STATUS} else "failed"
        summary = "执行方未交付上报，按批内目标回执自动收账：" + "；".join(
            f"目标 {entry.get('goal_id')}（{entry.get('ability')}）{entry.get('status')}：{entry.get('summary')}"
            for entry in results
        )
        self._delegations.finish(status, summary=summary)
        self._logger.info(f"批内目标全部终态且无待办，本批 {len(finished)} 件委派自动记 {status}")

    async def _continue_after_no_progress(self, messages: List[Dict[str, Any]], reminded: bool, reason: str) -> bool:
        """先带着当前目标状态提示模型推进；仍不行动就挂起上报，等主播指令。"""
        if reminded:
            self._logger.warning(f"Minecraft 任务无新进展：{reason}")
            await self._suspend_with_report(f"模型未推进需要行动的任务：{reason}；已保留原目标和待办，等待继续指令")
            return False
        messages.append(
            {
                "role": "user",
                "content": "[任务尚需行动] "
                + reason
                + "。回答目标提出的问题、继续或取消被暂停的目标、推进下一项待办；确实无法推进时用 escalation 上报。\n"
                + json_text(
                    {"goals_needing_you": self._goal_ledger.notes_for(self._goal_ledger.actionable_goal_ids())}
                ),
            }
        )
        return True

    # ==================================================================
    # 工具执行与结果吸收
    # ==================================================================

    async def _execute_tool(self, name: str, arguments: Dict[str, Any], *, round_id: str = "") -> Dict[str, Any]:
        """串行执行单个工具调用：统一经 ToolRegistry（观测/停用/熔断复用既有机制）。

        MaiCraft 工具的观察就是它原样的 JSON 回复；连接失败等拿不到回复时写明原因。
        看画面（observe 的 picture 视图）先过额度，拍成后图按模型能不能看图分路（见 ``_absorb_picture``）。
        registry 工具的观察走对话安全视图：base64 二进制载荷（截图等）属
        tool.result 事件的 UI 展示通道，在对话里以占位符出现。视觉调用方
        且工具结果带图时，图经 absorb_result_images 入库换句柄、登记到易逝图，
        下一次推理请求时挂在序列最后让模型看一次；历史里始终只有文字观察。
        """
        if self._tool_registry is None:
            return {"ok": False, "error": "工具执行失败：tool_registry 未注入", "tool": name}
        picture_call = is_picture_call(name, arguments)
        if picture_call:
            # 看画面先过额度：这个任务看够了次数、离上一张太近，就不调 Mod，直接回一句改用结构化数据
            refusal = self._picture_budget.refusal()
            if refusal:
                return {"ok": False, "error": {"code": "picture_limit", "message": refusal}}
        if name == EXECUTE:
            planned_calls, raw_len, split_count = _plan_public_chat_split_arguments(arguments)
            if split_count > 0:
                return await self._execute_split_public_chat(
                    planned_calls,
                    raw_len=raw_len,
                    split_count=split_count,
                    round_id=round_id,
                )
        result = await self._tool_registry.invoke(
            ToolInvocation(
                tool_name=name,
                arguments=arguments,
                source="minecraft-react",
                round_id=round_id,
                caller_profile=MINECRAFT_PROFILE,
                invoking_agent="minecraft",
            )
        )
        if name.startswith(f"{PROVIDER}_"):
            reply = reply_of(result)
            if name == OBSERVE and arguments.get("what") == "self" and reply.ok:
                await self._sync_world_fields(reply.data, from_observation=True)
            if picture_call and reply.ok:
                return await self._absorb_picture(arguments, reply, result)
            return dict(reply.raw)
        if result.success:
            data: Dict[str, Any] = (
                dict(result.structured_content)
                if isinstance(result.structured_content, dict)
                else {
                    "ok": True,
                    "content": result.content,
                }
            )
            observation = to_conversation_view(data)
            absorb_result_images(self._transient_images, self._llm, MINECRAFT_PROFILE, name, result)
            return observation
        return {"ok": False, "error": result.error_message or "工具执行失败", "tool": name}

    async def _execute_split_public_chat(
        self,
        planned_calls: Sequence[Dict[str, Any]],
        *,
        raw_len: int,
        split_count: int,
        round_id: str,
    ) -> Dict[str, Any]:
        """执行宿主按句界拆出的多条普通游戏公屏消息（零额外 LLM 成本）。

        - 顶层普通游戏公屏拆出的多条独立 ``chat``（保持 ``CUTS_IN`` 插队语义，不打断在跑主目标）：
          按顺序依次下发；前 N-1 条下发后立刻同步吸收回复并冲刷自发聊天队列（登记目标跟踪与去重），
          最后一条交由主循环统一吸收；任一条失败即中止后续分片并向模型如实回报进度。
        - ``sequence`` 内嵌超长游戏公屏原地展开为多步 ``chat`` 后为单次调用，直接执行并附提示。
        """
        assert self._tool_registry is not None
        if len(planned_calls) == 1:
            # sequence 内嵌超长游戏公屏原地展开：一次下发，结束时由 attempts 逐句提取登记去重
            result = await self._tool_registry.invoke(
                ToolInvocation(
                    tool_name=EXECUTE,
                    arguments=planned_calls[0],
                    source="minecraft-react",
                    round_id=round_id,
                    caller_profile=MINECRAFT_PROFILE,
                    invoking_agent="minecraft",
                )
            )
            obs = dict(reply_of(result).raw)
            if obs.get("ok") is True:
                _append_observation_note(
                    obs,
                    f"sequence 内含较长游戏公屏发言，{_PUBLIC_CHAT_SPLIT_NOTE_MARKER} {split_count} 条短句顺序发送。",
                )
            return obs

        total_parts = len(planned_calls)
        sent_parts = 0
        last_obs: Dict[str, Any] = {}
        for idx, part_args in enumerate(planned_calls):
            result = await self._tool_registry.invoke(
                ToolInvocation(
                    tool_name=EXECUTE,
                    arguments=part_args,
                    source="minecraft-react",
                    round_id=round_id,
                    caller_profile=MINECRAFT_PROFILE,
                    invoking_agent="minecraft",
                )
            )
            part_obs = dict(reply_of(result).raw)
            last_obs = part_obs
            if part_obs.get("ok") is not True:
                if sent_parts > 0:
                    _append_observation_note(
                        part_obs,
                        f"{_PUBLIC_CHAT_SPLIT_NOTE_MARKER} {total_parts} 条短句，前 {sent_parts} 条已下发，"
                        f"第 {idx + 1} 条未受理，剩余分片已停止下发。",
                    )
                return part_obs
            sent_parts += 1
            if idx < total_parts - 1:
                # 前序分片立即走吸收与自发聊天冲刷，避免延迟滞留或遗漏前几句去重与目标跟踪
                self._absorb_reply(EXECUTE, part_args, part_obs, skip_chat_length_note=True)
                await self._flush_self_chats()
        _append_observation_note(
            last_obs,
            f"这条游戏公屏消息有 {raw_len} 字，{_PUBLIC_CHAT_SPLIT_NOTE_MARKER} {total_parts} 条短句依次发送；"
            "游戏聊天栏较窄，下次直接发更简短的句子即可。",
        )
        return last_obs

    async def _absorb_picture(
        self, arguments: Dict[str, Any], reply: MaicraftReply, result: ToolExecutionResult
    ) -> Dict[str, Any]:
        """拍成了一张画面：文字那一块照旧当观察，图按模型能不能看图分两路，额度记一次。

        能看图：图入库换句柄，挂在下一次请求尾部看一眼就丢，历史里只有文字观察。
        不能看图：按这次调用拼问题（看的是哪个编号、图上标了哪些编号），经视觉模型转成文字，
        接在观察后面；转不出来（视觉模型没配、调用失败、图解不开）就照实说"画面没能转成文字"。
        """
        self._picture_budget.taken()
        observation = dict(reply.raw)
        images = picture_images(result)
        # 显式请求了无标注干净画面（unlabeled=true）时顺手缓存到跨端晒图池，方便后续按 photo_id 分享给群友
        if arguments.get("unlabeled") is True and images:
            first_bytes, first_mime = images[0]
            summary = str(reply.data.get("summary") or "").strip() if isinstance(reply.data, dict) else ""
            photo_id = self._stash_clean_photo(
                first_bytes,
                mime_type=first_mime,
                summary=summary,
                source="observe_unlabeled",
            )
            if photo_id:
                observation["photo_id"] = photo_id
                _append_observation_note(
                    observation,
                    f"这张干净无标注截图已缓存为 {photo_id}（5 分钟有效）；如需分享到副屏 QQ 群，"
                    f'可带 photo_id="{photo_id}" 调用 maigo_post_to_group 或 maigo_update_note。',
                )
        if is_visual_caller(self._llm, MINECRAFT_PROFILE):
            absorb_result_images(self._transient_images, self._llm, MINECRAFT_PROFILE, OBSERVE, result)
            return observation
        if not any(block.kind == "image" and block.data for block in result.blocks):
            # 旧版 Mod 或这次没带图：只有文字那一块，原样当观察
            return observation
        # 带了图却一张都解不开时 images 为空，下面照"画面没能转成文字"如实说
        question = picture_question(arguments, reply.data)
        descriptions: List[str] = []
        for image, mime_type in images:
            text = await self._picture_reader.read(image, mime_type=mime_type, question=question)
            if text:
                descriptions.append(text)
        if not descriptions:
            self._logger.warning("画面没能转成文字：视觉模型没有返回内容，这一步只给文字那一块")
        observation["picture_description"] = "\n".join(descriptions) or PICTURE_NOT_DESCRIBED
        return observation

    def _stash_clean_photo(
        self,
        image_bytes: bytes,
        *,
        mime_type: str = "image/jpeg",
        summary: str = "",
        source: str = "photograph",
        saved_path: str = "",
    ) -> Optional[str]:
        """将干净无标注的游戏截图写入共享缓存池并返回短编号 ``photo_N``；未接入跨端池时返回 None。"""
        stash_fn = getattr(self._photo_buffer, "stash", None)
        if not callable(stash_fn):
            return None
        try:
            photo_id = stash_fn(
                image_bytes,
                mime_type=mime_type,
                summary=summary,
                source=source,
                saved_path=saved_path,
            )
            return str(photo_id) if photo_id else None
        except Exception as exc:  # noqa: BLE001 - 截图池异常绝不阻断正常游戏观察或目标结算
            self._logger.warning(f"写入干净游戏截图缓存池失败（忽略）: {exc}")
            return None

    def _absorb_photograph_sync(self, run: GoalRun) -> Tuple[Optional[str], Optional[Tuple[bytes, str]]]:
        """同步吸收已完成的 ``maicraft:photograph`` 目标：读本地落盘 JPEG、入晒图池并给视觉模型挂尾预览。

        返回 ``(photo_id, (raw_bytes, mime_type) 或 None)``；同一落盘路径仅挂图一次避免重复消费。
        """
        if not run.finished or run.result_status != "done" or _ability_short_name(run.ability) != "photograph":
            return None, None
        details = run.result.get("details") if isinstance(run.result, dict) else None
        if not isinstance(details, Mapping):
            return None, None
        saved_path = str(details.get("saved_path") or "").strip()
        if not saved_path:
            return None, None
        loaded = read_clean_photo_file(saved_path)
        if loaded is None:
            return None, None
        raw_bytes, mime_type = loaded
        summary = str(run.result.get("summary") or "").strip() if isinstance(run.result, dict) else ""
        photo_id = self._stash_clean_photo(
            raw_bytes,
            mime_type=mime_type,
            summary=summary,
            source="photograph",
            saved_path=saved_path,
        )
        already_seen = saved_path in self._seen_photograph_paths
        if not already_seen:
            self._seen_photograph_paths.append(saved_path)
            if is_visual_caller(self._llm, MINECRAFT_PROFILE):
                data_url = f"data:{mime_type};base64,{base64.b64encode(raw_bytes).decode('ascii')}"
                self._transient_images.add([get_image_store().put(data_url)], source="maicraft:photograph")
        return photo_id, (None if already_seen else loaded)

    async def _format_photograph_addon(self, run: GoalRun) -> str:
        """在后台 ``photograph`` 完工唤醒时补充可发群 ``photo_id`` 提示与非视觉模型的画面简述。"""
        photo_id, fresh_loaded = self._absorb_photograph_sync(run)
        parts: List[str] = []
        if fresh_loaded is not None and not is_visual_caller(self._llm, MINECRAFT_PROFILE):
            raw_bytes, mime_type = fresh_loaded
            try:
                desc = await self._picture_reader.read(
                    raw_bytes,
                    mime_type=mime_type,
                    question="这是刚用游戏拍照能力拍下的干净截图，请简明描述画面主体、构图是否端正以及清晰度，方便决定要不要发给群友。",
                )
            except Exception as exc:  # noqa: BLE001
                self._logger.warning(f"视觉模型描述 photograph 截图失败（忽略）: {exc}")
                desc = ""
            if desc:
                parts.append(f"[照片自检画面] {desc}")
        if photo_id:
            parts.append(
                f"[可发群照片 {photo_id}] 已缓存这张干净截图（5 分钟有效）；先看清刚拍出的画面，"
                f'构图满意且想分享给副屏 QQ 群时，可带 photo_id="{photo_id}" 调用 maigo_post_to_group 或 maigo_update_note。'
            )
        return "\n".join(parts)

    async def _call_maicraft(self, name: str, arguments: Dict[str, Any]) -> MaicraftReply:
        """宿主自己读 MaiCraft（目标跟踪、看一眼）：直接经私有 provider，不进模型的工具记录。"""
        provider = self._mcp_provider
        if provider is None:
            return MaicraftReply(ok=False, error_code="not_connected", error_message="游戏连接还没就绪")
        result: ToolExecutionResult = await provider.invoke(
            ToolInvocation(tool_name=name, arguments=arguments, source="minecraft-host", invoking_agent="minecraft")
        )
        return reply_of(result)

    def _absorb_reply(
        self,
        name: str,
        arguments: Dict[str, Any],
        observation: Dict[str, Any],
        *,
        skip_chat_length_note: bool = False,
    ) -> None:
        """从 observe / execute / goal 的回复里同步坐标基线与目标运行：没结束的开始跟踪，状态变化记下，结束的收起。"""
        if observation.get("ok") is not True:
            return
        data = observation.get("data") if isinstance(observation.get("data"), dict) else {}
        if name == OBSERVE and arguments.get("what") == "self":
            self._mining_facts.absorb_self(self._mining_world_key(data), data)
            coords = self_coords(data)
            if coords is not None:
                self._last_self_coords = coords
                self._solo_pacing.note_position(coords)
            pos = self_position(MaicraftReply(ok=True, data=data))
            if pos is not None:
                self._last_position = (pos, self._clock())
            pos_raw = data.get("position") if isinstance(data.get("position"), dict) else {}
            dim = str(pos_raw.get("dimension") or "").strip()
            if dim:
                if self._last_dimension:
                    if short_dimension_name(dim) != short_dimension_name(self._last_dimension):
                        # 角色跨维度切换（如主世界 <-> 下界）：失效旧缓存并标记下一步按新维度重排 known_places
                        self._mark_known_places_dirty()
                elif self._in_lead_mode:
                    # 首次认出当前或新切换存档的维度（"" -> dim）：不作废原始地点缓存，仅标记按新维度刷新 known_places
                    self._known_places_dirty = True
                self._last_dimension = dim
            return
        if name == OBSERVE and arguments.get("what", "scene") == "scene":
            # 拆分真实身边玩家名单（喂给游戏公屏门控降级判定 [游戏公屏·身边]）与全服在线名单（喂给外部脱敏）；
            # 并提取视野内在线玩家 UUID，供游戏主控态拉取权威承诺账本
            scene_reply = MaicraftReply(ok=True, data=data)
            self._nearby_players = visible_nearby_player_names(scene_reply)
            self._online_players = online_player_names(scene_reply)
            self._sync_nearby_player_uuids(data)
            return
        if name not in (EXECUTE, GOAL):
            return
        if name == EXECUTE and not skip_chat_length_note:
            # 已被宿主自动按句界拆发的调用不再重复追加普通超长提醒
            raw_notes = observation.get("notes")
            already_split = isinstance(raw_notes, list) and any(
                isinstance(item, str) and _PUBLIC_CHAT_SPLIT_NOTE_MARKER in item for item in raw_notes
            )
            if not already_split:
                # 普通游戏公屏单条超过 45 字时附温和非阻断轻提醒（不拦截、不报错，兼容直接 chat 与 sequence 内嵌 chat）
                length_note = _public_chat_length_note(arguments)
                if length_note:
                    _append_observation_note(observation, length_note)
        if name == GOAL and arguments.get("operation") == "list":
            for item in data.get("goals") or []:
                listed = goal_run_of(item) if isinstance(item, dict) else None
                if listed is not None and not listed.finished and self._goals.tracking(listed.goal_id):
                    self._goal_ledger.note(listed)
            return
        run = goal_run_of(data)
        if run is None:
            # 某些瞬发档案写入（如带 save_archive 的 design 同步返回无 goal_id 回执）也须失效设施短目录缓存
            if name == EXECUTE:
                goal_arg = arguments.get("goal") if isinstance(arguments.get("goal"), Mapping) else {}
                if _mutates_known_places(str(goal_arg.get("ability") or ""), arguments):
                    self._mark_known_places_dirty()
            return
        if name == EXECUTE:
            run_ability_short = _ability_short_name(run.ability)
            if run_ability_short == "chat" or (
                run_ability_short == "sequence" and bool(_extract_public_chat_messages_from_goal(arguments.get("goal")))
            ):
                # 角色发游戏内 chat（含 sequence 内嵌公屏 chat）时把目标玩家或刚回应的对话人记入近 2 分钟互动同伴窗
                self._note_chat_partner_from_execute(arguments)
            if run.finished:
                if run.result_status == "done" and _mutates_known_places(run.ability, arguments):
                    # 记地点、忘掉地点、施工建档或带 save_archive 的设计/勘察成功：作废地点缓存并标记刷新 known_places
                    self._mark_known_places_dirty()
                if run.ability == REMEMBER and run.result_status == "done":
                    # 记住或忘掉的是哪个地点：排进待发队列，下播整理据此知道本场记住了哪些地点
                    change = place_change_of(arguments)
                    if change is not None:
                        self._queue_place_mark(change)
                # 当场完成的目标（记地点、只读分析、瞬发失败）没有后台过程，结果已经在回复里；
                # 账面仍要记：先登记再写终态，直接写会因条目不存在而落空（终态变化广播不出来）。
                self._goal_ledger.remember_finished(run)
                self._goal_ledger.register_and_settle(run)
                self._solo_pacing.note_goal_finished(run.goal_id, run.ability, run.purpose, run.result_status)
                self._mining_facts.absorb_goal_result(self._mining_world_key(), run.result)
                misuse_hint = use_air_misuse_hint(run)
                if misuse_hint:
                    _append_observation_note(observation, misuse_hint)
                # 设、取消、列计时都当场返回，结果带着还挂着的全部计时：同步回炉计时与看门狗的自设计时器
                self._furnace_waits.absorb(run)
                self._wait_progress.absorb_timer(run, arguments)
                # 当场就结束的游戏公屏说话（含 sequence 内嵌 chat）：交出去的每句排进待发，调用方随后发给存储与对话窗
                self._queue_self_chats_from_reply(run)
                # 当场结束的 photograph（或极快完工直接返回）：顺手吸收本地落盘图并附 photo_id
                photo_id, _ = self._absorb_photograph_sync(run)
                if photo_id:
                    _append_observation_note(
                        observation,
                        f'这张干净截图已缓存为 {photo_id}（5 分钟有效）；构图满意可带 photo_id="{photo_id}" 调用 maigo_post_to_group 或 maigo_update_note 发给群友。',
                    )
                return
            if _mutates_known_places(run.ability, arguments):
                # 后台异步执行且成功后可能改写建筑/机器档案的目标记下编号，完工时失效设施短目录缓存
                self._known_places_mutating_goals.add(run.goal_id)
            # 切磋下令时记下点名的对手：旧版 Mod 的结果不带对手，收手时按这个名字给存储记一笔互动
            self._spar_opponents.note(run.goal_id, arguments)
            self._track_goal(run)
            return
        if arguments.get("operation") in ("cancel",) or run.finished:
            tracked_mutating = run.goal_id in self._known_places_mutating_goals
            self._known_places_mutating_goals.discard(run.goal_id)
            if (
                run.finished
                and run.result_status == "done"
                and (tracked_mutating or _mutates_known_places(run.ability))
            ):
                self._mark_known_places_dirty()
            self._goals.untrack(run.goal_id)
            self._goal_ledger.forget(run.goal_id)
            self._goal_ledger.remember_finished(run)
            self._goal_ledger.update_task_ledger(run)
            self._solo_pacing.note_goal_finished(
                run.goal_id,
                run.ability,
                run.purpose,
                run.result_status or ("cancelled" if arguments.get("operation") == "cancel" else ""),
            )
            self._mining_facts.absorb_goal_result(self._mining_world_key(), run.result)
            # 模型先于结束事件读到结束的 obtain/timer：同步回炉计时与活跃计时器对账
            self._furnace_waits.absorb(run)
            self._wait_progress.absorb_timer(run)
            if run.finished:
                # 模型先于结束事件经 goal(get) 读到已结束的 chat/sequence：同步提取已交出的公屏发言防漏记
                self._queue_self_chats_from_reply(run)
                photo_id, _ = self._absorb_photograph_sync(run)
                if photo_id:
                    _append_observation_note(
                        observation,
                        f'这张干净截图已缓存为 {photo_id}（5 分钟有效）；构图满意可带 photo_id="{photo_id}" 调用 maigo_post_to_group 或 maigo_update_note 发给群友。',
                    )
            return
        if not self._goals.tracking(run.goal_id) and arguments.get("operation") == "resume":
            # 重启或重进世界后恢复的目标：模型明确解除暂停，从此由宿主跟踪。
            self._track_goal(run)
            return
        if self._goals.tracking(run.goal_id):
            self._goal_ledger.note(run)
            self._goal_ledger.update_task_ledger(run)

    def _call_is_read_only(self, name: str, arguments: Dict[str, Any]) -> bool:
        """这次调用只读取信息、不推进任务（纯读轮判定用）。

        看现场、查资料、读回折叠原文天然只读；minecraft_skill 仅 read/list 算只读
        （upsert/patch/remove 属于写入沉淀，不算纯读）；goal 只有在查在跟踪的在跑目标时
        才算读——带 ``path`` 读证据、回答提问、暂停取消都是在做事，不算读。
        """
        if name in _READ_ONLY_TOOL_NAMES:
            return True
        if name == "minecraft_skill":
            action = str(arguments.get("action") or "read").strip().lower()
            return action in ("read", "list")
        if name == GOAL:
            return self._polls_running_goal(name, arguments)
        return False

    def _polls_running_goal(self, name: str, arguments: Dict[str, Any]) -> bool:
        """这次调用只是在查询还在跑的目标（没提问、没被暂停），不算推进。

        带 ``path`` 的 get 读的是结束了的目标里折起来的证据，不是在等进展：结束的目标本来就已移出跟踪名单，
        这里再明说一次，不靠名单碰巧对得上——宿主还没收到结束事件时，模型照着结果去读证据也不会被并入等待。
        """
        if name != GOAL or arguments.get("operation") not in _GOAL_POLLING_OPERATIONS:
            return False
        if arguments.get("path"):
            return False
        tracked = self._goals.tracked_ids()
        if not tracked or self._goal_ledger.actionable_goal_ids():
            return False
        goal_id = arguments.get("goal_id")
        return arguments.get("operation") == "list" or goal_id in tracked

    # ==================================================================
    # 后台目标（宿主盯事件流；变化回到这里，需要模型处理的才唤醒）
    # ==================================================================

    def _track_goal(self, run: GoalRun) -> None:
        self._goals.track(run)
        self._goal_ledger.track(run)
        self._solo_pacing.note_goal_started(run.goal_id, run.ability, run.purpose)
        self._logger.info(f"开始跟踪目标 {run.goal_id}（{run.ability}）：{run.state}")

    async def _on_goal_changed(
        self, run: GoalRun, after_world_change: bool = False, self_brief: str = "", stalled: bool = False
    ) -> None:
        """事件流说目标变了：记账，并在需要模型处理时带着结果唤醒任务。

        ``after_world_change``：事件流换了编号（重进世界或游戏重启）后重新核对时查到的样子。
        ``self_brief``：结束事件带来的结束那一刻角色的一行自身摘要，没有时为空串。
        ``stalled``：Mod 侧停滞判定引来（目标长时间没有新事件仍未结束）——记账本中间态
        并转发"有目标停着没动静"给主播；不另唤醒模型（Mod 节流过，模型侧由任务账本
        的停滞告警兜底）。
        """
        if run.goal_id in self._released_goal_ids:
            # 收手已直连取消过的旧任务目标：迟到的事件流回执静默收尾，不注入新任务对话
            if run.finished:
                self._released_goal_ids.discard(run.goal_id)
                self._goal_ledger.forget(run.goal_id)
                self._goal_ledger.update_task_ledger(run)
            return
        if not stalled:
            self._wait_progress.note_progress()
        before = self._goal_ledger.note_of(run.goal_id)
        if run.finished:
            # 后台施工/建机/存盘勘察目标成功完工时失效设施短目录缓存，下一步尾部状态自动反映新设施
            tracked_mutating = run.goal_id in self._known_places_mutating_goals
            self._known_places_mutating_goals.discard(run.goal_id)
            if run.result_status == "done" and (tracked_mutating or _mutates_known_places(run.ability)):
                self._mark_known_places_dirty()
            # 目标结束时角色可能已走远，旧坐标不再给后续新目标充当站桩基线
            self._last_self_coords = None
            self._goal_ledger.settle_finished(run)
            self._solo_pacing.note_goal_finished(run.goal_id, run.ability, run.purpose, run.result_status)
            self._mining_facts.absorb_goal_result(self._mining_world_key(), run.result)
            # obtain 装好炉先走（partial + WRONG_TIME）不是做不成：记下回炉计时，等它响之前结束一轮算在等炉子
            self._furnace_waits.absorb(run)
            notice = finish_notice(run, self_brief)
            # photograph 后台完工：自动读取本地落盘 JPEG 写入晒图池并挂尾自检预览，让模型看清图再决定发不发群
            photo_addon = await self._format_photograph_addon(run)
            if photo_addon:
                notice = f"{notice}\n{photo_addon}"
            self._inject_wakeup_message(notice)
            failure_line = goal_failure_line(run)
            if failure_line:
                # 没做成/只做一半当场发给主播：做成走委派交付上报，失败没有别的实时通道，
                # 不发她要等下一个决策回合才知道（场 65 压机问题驻留 63 分钟的教训）
                await self._emit_game_event("milestone", failure_line)
            spar = spar_outcome_line(run)
            if spar is not None:
                # 切磋中他打中她的不进挨打事件，主播只知道有人约切磋、不知道打得怎样：收手时把输赢告诉主播，
                # 不论这一场是在任务里打的还是闲着时接的
                await self._emit_game_event("milestone", spar)
            await self._emit_spar_interaction(run)
            await self._emit_self_chat(run)
            return
        self._goal_ledger.note(run)
        if stalled:
            self._goal_ledger.note_stalled(run)
            await self._emit_game_event(
                "attention_required",
                f"有目标停着没动静：目标 {run.goal_id}（{goal_label(run)}）很长时间没有新事件，还没结束。",
            )
            return
        self._goal_ledger.update_task_ledger(run)
        if run.state == AWAITING_ANSWER and before.get("question") != run.question:
            self._inject_wakeup_message(
                f"[系统] 目标 {run.goal_id}（{goal_label(run)}）在等你回答：{json_text(run.question)}。"
                f"用 maicraft_goal(operation=answer, goal_id={run.goal_id}, answer=选项编号) 回答。"
            )
        elif run.state == PAUSED and not self._goal_ledger.pause_notice_sent(run.goal_id):
            # 急事用一次就清掉，不拿去解释之后别的暂停；是否新鲜由通知函数按当下时刻判定。
            # 发没发过通知按通知簿判，不按账本状态——批内的目标查询会先把 paused 记上账
            # （看门狗叫醒的批读一眼目标），随后才到的暂停事件不能因此被吞。
            self._goal_ledger.mark_pause_notified(run.goal_id)
            urgent, self._urgent_before_pause = self._urgent_before_pause, None
            self._inject_wakeup_message(pause_notice(run, after_world_change, urgent, self._clock()))

    async def _on_decision_asked(self, run: GoalRun) -> None:
        """Mod 自己挂出的决策（死亡恢复）在等回答：带着问题与选项叫醒模型，让它按问题里给的选项选。

        决策不是本 Agent 下达的目标：不进跟踪名单、不记任务账本。
        闲着、挂起、任务进行中都要叫醒：没人回答，角色就一直停在死亡屏幕。普通通知在交付或挂起后不开批，
        所以和计时到点一样排成闲着也叫醒的通知：交付过就由这条决策开一个新任务，挂起着就接着原任务做，
        进行中只是一条普通通知。
        """
        self._wake_even_idle(
            f"[系统] Mod 挂出的决策（{run.ability}，goal_id={run.goal_id}）在等你回答：{json_text(run.question)}。"
            f"按问题里给的选项，用 maicraft_goal(operation=answer, goal_id={run.goal_id}, answer=选项编号) 回答。"
        )

    async def _on_goal_gone(self, goal_id: int, reason: str) -> None:
        """在跟踪的目标查不到了（多半是换了世界）：如实告诉任务，不让它挂着等不来的结果。"""
        self._wait_progress.note_progress()
        note = self._goal_ledger.mark_gone(goal_id, reason)
        self._solo_pacing.note_goal_finished(
            goal_id,
            str(note.get("ability") or ""),
            str(note.get("purpose") or ""),
            "gone",
        )
        self._inject_wakeup_message(f"[系统] 目标 {goal_id} 不在了：{reason}。按现场重新决定下一步。")

    async def _on_body_event(self, event: Dict[str, Any]) -> None:
        """身体事件记进本批上下文，并按路由表分派到通道。

        每类事件走哪条通道、对模型说什么话，由 ``notice_router`` 的路由表定义
        （唤醒语义与文案的取舍在那里一处可查）；本方法只执行通道动作。
        """
        kind = str(event.get("kind") or "")
        message = str(event.get("message") or kind)
        notice_message = message
        if kind == TIMER_DUE:
            # 回炉计时与自设计时器响了：划掉到点的计时并记一次进展，叫醒照常走路由表
            self._furnace_waits.timer_due(event)
            self._wait_progress.timer_due(event)
        if kind == OTHERS_FOOD_TAKEN:
            # 闲着时也要记：主人多半是过一阵才来问，那时候模型得从任务事实里认出是自己拿的
            self._food_taken.record(self._creatures.world_key, food_taken_of(event, now_ms()))
        if kind == OTHERS_THINGS_TOUCHED:
            # 闲着时（如生存临时任务）动了别人放的容器或方块同样入账，后续任务或认账都能查到
            entry = others_things_of(event, now_ms())
            self._others_things.record(self._creatures.world_key, entry)
            if entry.owner_uuid:
                self._note_active_player_uuid(entry.owner_uuid)
            if entry.action == "stored":
                self._commitment_ledger_dirty = True
                # 存物交付通知复用注意流同源口径（剥除括号坐标），确保模型直接摘录即可通过 game_receipt 逐字核验
                notice_message = others_things_line(entry)
        if kind == "items_tossed":
            # 朝玩家确认扔出物品后记录交互对象 UUID，并复用注意流同源剥离口径生成交付回执，
            # 与 StorageLedger 落库的 game_events(item_delivery).message 逐字一致
            tossed_summary, tossed_facts = items_tossed_line(event)
            notice_message = tossed_summary
            tossed_uuid = str(tossed_facts.get("to_uuid") or "").strip()
            if not tossed_uuid:
                tossed_uuid, _ = player_of(event)
            if tossed_uuid:
                self._note_active_player_uuid(tossed_uuid)
            self._commitment_ledger_dirty = True
        if kind in (PLAYER_BODY_LANGUAGE, "follow_status"):
            actor_uuid, _ = player_of(event)
            if actor_uuid:
                self._note_active_player_uuid(actor_uuid)
        if kind != PLAYER_BODY_LANGUAGE:
            # 别的玩家的肢体动作不记进随上报带给主播的身体事件：一个人连着蹲能来十几条，会把饿了、死了这些挤掉，
            # 主播那边也已经由注意流采集器一条条知道了
            record = {"event_type": kind, "message": notice_message, "cursor": event.get("cursor")}
            self._batch_body_events.append(record)
            if len(self._batch_body_events) > MAX_BATCH_BODY_EVENTS:
                self._batch_body_events = self._batch_body_events[-MAX_BATCH_BODY_EVENTS:]
        # 死的时候手上正跑着寻死目标：是自己选的死（回重生点），通知换成"回家"的说法、不发主播素材
        chosen_death = kind == "character_died" and any(
            is_suicide_ability(ability) for ability in self._goals.tracked_abilities()
        )
        route = route_body_event(kind, chosen_death=chosen_death)
        if route.urgent_marker:
            # 急事收尾：撤离甩开追兵后人已不在原地，Mod 写"主任务停在半路等下一步指示"，紧接着把主任务挂成暂停。
            # 记下这句交给随后的暂停通知，游戏 Agent 才知道是撤离把角色带离了原地，不会猜成游戏重连。
            self._urgent_before_pause = (message, self._clock())
        if route.channel == "carry_sky":
            self._carry_sky_notice(route.template.format(message=message))
        elif route.channel == "wake_even_idle":
            notice = route.template.format(message=message)
            if kind == TIMER_DUE and self._live_active and self._only_waiting_for_answer():
                # 同一个问题已挂回等定夺满上限：到点不再叫醒续原任务，记成普通通知，主播回答时一起读。
                # Mod 挂出的决策照旧叫醒——没人回答，角色就一直停在死亡屏幕
                self._wake_queue.push_notice(notice)
                self._logger.info(f"卡住时问的问题已挂回 {self._open_question_reholds} 次，计时到点只记下、不续原任务")
            else:
                self._wake_even_idle(notice)
        elif route.channel == "wake_for_interaction":
            self._offer_interaction(event, message)
        elif route.channel == "inject_if_busy":
            if self._batch_active or self._in_lead_mode or not self._task_finished:
                self._inject_wakeup_message(
                    body_notice_content(route, notice_message, history=self._messages, queue=self._message_queue)
                )
            if route.publish_material:
                # 必须传 Mod 原话：白话速览的分句改写器会整段丢弃排查类分句（实测 30 句输入只剩
                # 一句"有件事没办成"），排查细节全灭；长度交给素材发布器（长文压缩、短文直通）
                self._attention_material.schedule(message)
        elif route.channel == "attention_event":
            if not self._batch_active or (kind, message) in self._body_notified:
                return
            self._body_notified.add((kind, message))
            await self._emit_game_event(
                "attention_required", attention_notice(route, message), already_resolved=route.already_resolved
            )

    def _wake_even_idle(self, content: str) -> None:
        """排一条闲着也要叫醒模型的通知（计时到点、Mod 挂出的决策），并叫醒 worker。

        排成 WakeEvenIdle 而不是普通通知：worker 认得它，交付或挂起后也开批；轮到读时再按任务状态
        决定开新任务、接着原任务做，还是当普通通知读。
        收工态不排：下一场开播时突然冒出一条上一场的提醒或决策，只会让模型去看过时的东西。
        """
        if not self._live_active:
            self._logger.info(f"收工态不叫醒：{content[:60]}")
            return
        if self._in_lead_mode:
            self._reset_lead_idle_state()
        self._wake_queue.push_wake_even_idle(content)
        self._wake_event.set()

    def _offer_interaction(self, event: Dict[str, Any], message: str) -> None:
        """别的玩家冲角色做了肢体动作：按人节流后排成互动通知并叫醒 worker。

        任务进行中它是一条普通通知；闲着时它也开批，但那一批只回应互动（见 ``_interaction_only``）。
        正在干活的批次跑着时照常跟着下一步一起读；没在跑、或跑的只是回应互动的那一批时，同一个人 20 秒内
        叫醒过就先攒着，到点再合成一条叫醒。
        收工态不排：下播后有人冲她蹲起没人看，开播时再冒出来只是过时的事。
        """
        if not self._live_active:
            self._logger.info(f"收工态不叫醒：{message[:60]}")
            return
        # 收到玩家肢体互动时记入近 2 分钟互动同伴窗，其后续游戏公屏即使超出 24 格仍可唤醒
        player_info = event.get("player")
        if isinstance(player_info, dict):
            actor_name = str(player_info.get("name") or "").strip()
            if actor_name:
                self._chat_gate.note_partner_interaction(actor_name)
        # 只有正在干活的批次才算"本来就要读"：只回应互动的那一批里再来的，照闲着时一样攒着，
        # 否则他一直蹲，每来一条就把那一批续上一步、或回完又开一批，20 秒节流等于没有
        reading_now = self._batch_active and not self._interaction_only
        ready = self._interaction_throttle.offer(player_key_of(event), message, reading_now=reading_now)
        if ready is None:
            self._logger.info(f"同一个人刚叫醒过，先攒着不叫醒：{message[:60]}")
        else:
            self._push_interaction(ready)
        # 顺便看看别人有没有攒满 20 秒的
        self._flush_due_interactions()

    def _push_interaction(self, messages: List[str]) -> None:
        """把一个人的一批肢体动作（一条，或攒下的几条合成一条）排成互动通知并叫醒 worker。"""
        if self._in_lead_mode:
            self._reset_lead_idle_state()
        self._wake_queue.push_interaction(interaction_notice(messages))
        self._wake_event.set()

    def _flush_due_interactions(self) -> None:
        """攒着的互动通知到点（离那个人上次叫醒满 20 秒）的，各合成一条叫醒；收工态全部作废。

        每读回一页事件（目标跟踪的长轮询每次返回，空闲时也最多隔一个等待时长）、每来一条互动都来看一次，
        不另起定时器：到点时刻按注入的时钟判，攒着的最晚在到点后的下一页交出去，也会随别的叫醒提前读到。
        """
        if not self._live_active:
            self._interaction_throttle.clear()
            return
        for messages in self._interaction_throttle.due():
            self._push_interaction(messages)

    def _wake_for_overdue_furnaces(self) -> None:
        """回炉计时过了兜底期限还没响：手上的任务还在等它时叫醒模型去看一眼炉子，免得一直空等。

        计时可能随游戏重开被清掉、或回炉提前取走时被 Mod 摘掉，到点通知就不会来了。和攒着的互动通知一样，
        每读回一页事件来看一次，不另起定时器；模型正在推理时先不动，等这一批结束后的下一页再看。
        任务已交付或挂起等主播时只划掉不叫醒：交付过的不用回炉，挂起的由主播的新指令接着做。
        """
        if self._batch_active:
            return
        overdue = self._furnace_waits.take_overdue()
        if not overdue:
            return
        notes = "；".join(wait.note for wait in overdue)
        if self._task_finished or self._task_suspended or not self._live_active:
            self._logger.info(f"回炉计时过了期限还没响，任务不在等它，只划掉：{notes}")
            return
        self._logger.warning(f"回炉计时过了期限还没响，叫醒模型去看一眼：{notes}")
        self._inject_wakeup_message(
            f"[系统] 炉子的回炉计时过了预计时间还没响：{notes}。计时可能随游戏重开被清掉了，"
            "不会再叫你；去看一眼炉子，烧好了就再 obtain 同一样东西取回来，或按现场决定。"
        )

    def _carry_sky_notice(self, content: str) -> None:
        """挂一条不唤醒模型的通知，队列里只留最新一条（天色用）。

        随本批下一步或下一次唤醒（目标结束、提问、暂停、主播新指令）带给模型；
        任务已交付时不挂：空闲的游戏 Agent 不会处理它，等到下个任务才读到只会是过时的天色，
        还没被读到的上一条也一并撤下。替换与只留最新的簿记收在 WakeQueue。
        """
        if not self._batch_active and self._task_finished:
            self._wake_queue.drop_sky_notice()
            return
        self._wake_queue.replace_sky_notice(content)

    def on_task_notification(self, payload: TaskChangedPayload) -> None:
        """账本的变化回到这里：目标的成败已经由事件流直接送达，账本只补"长时间没进展"的告警。"""
        goal_id = goal_id_of_ledger(payload.task_id)
        if goal_id is None or not getattr(payload, "alert", False) or not self._goals.tracking(goal_id):
            return
        self._inject_wakeup_message(
            f"[系统] 目标 {goal_id} 很久没有新进展：{payload.summary}。用 maicraft_goal(operation=get) 看看它在做什么，"
            "需要时取消或换办法。"
        )

    # ==================================================================
    # 认出存档
    # ==================================================================

    async def _on_events_page(self, page: Any) -> None:
        """GoalWatch 每读到一页：页里带着角色眼下在哪个存档（换存档时 Mod 会当场叫醒这次读取）。

        长轮询空闲时也按等待时长返回空页，所以这里也是攒着的互动通知与主控态有界休眠到点检查的落脚处。
        """
        if self._in_lead_mode and not self._maicraft_ready():
            await self._notify_lead_unavailable("mcp_disconnected")
            return
        await self._sync_world_fields(page.world_fields, from_observation=False)
        self._flush_due_interactions()
        self._flush_throttled_system_chats()
        if self._in_lead_mode and self._chat_gate.next_flush_delay_ms() == 0:
            await self.flush_pending_chat()
        self._wake_for_overdue_furnaces()
        self._check_lead_idle_wakeup()
        self._check_solo_pacing_nudge()
        # 本页自带新事件时紧接着就会逐条消费目标与身体变化，不在消费前抢跑无进展看门狗
        if not getattr(page, "events", None):
            await self._wake_if_suspension_stalled()

    def _tracked_goal_doings(self, goal_ids: Optional[Iterable[int]] = None) -> Dict[int, str]:
        """在跟踪目标此刻的动作描述（含暂停态标记），供看门狗判进展与生成中性核对文案。"""
        ids = list(goal_ids) if goal_ids is not None else self._goals.tracked_ids()
        doings: Dict[int, str] = {}
        for gid in ids:
            note = self._goal_ledger.note_of(gid)
            doing = str(note.get("doing") or "").strip()
            if note.get("state") == PAUSED and "已暂停" not in doing:
                doing = f"{doing}（已暂停）" if doing else "已暂停"
            if doing:
                doings[gid] = doing
        return doings

    async def _stand_for_goals(self, goal_ids: List[int]) -> None:
        """进入站桩等待：若上一目标结束后还没重读过自身坐标，先读一次作位移锚点再开始计时。"""
        if self._last_self_coords is None and self._maicraft_ready():
            body = await self._call_maicraft(OBSERVE, {"what": "self"})
            if body.ok:
                self._last_self_coords = self_coords(body.data)
                if self._last_self_coords is not None:
                    self._solo_pacing.note_position(self._last_self_coords)
        self._wait_progress.stand(
            goal_ids,
            initial_pos=self._last_self_coords,
            initial_doings=self._tracked_goal_doings(goal_ids),
        )
        self._stall_alerted = False

    async def _probe_standing_progress(self) -> Dict[int, str]:
        """站桩到阈值前向本地 MaiCraft 核对一次当前位置与目标动作：长途游泳或步数推进在此直接刷新计时。"""
        if not self._maicraft_ready():
            return self._tracked_goal_doings(self._wait_progress.goal_ids)
        coords: Optional[Coords] = None
        body = await self._call_maicraft(OBSERVE, {"what": "self"})
        if body.ok:
            coords = self_coords(body.data)
            if coords is not None:
                self._last_self_coords = coords
                self._solo_pacing.note_position(coords)
        goals_reply = await self._call_maicraft(GOAL, {"operation": "list"})
        if goals_reply.ok:
            tracked = set(self._wait_progress.goal_ids)
            for item in goals_reply.data.get("goals") or []:
                run = goal_run_of(item) if isinstance(item, dict) else None
                if run is None or run.goal_id not in tracked:
                    continue
                prev_state = self._goal_ledger.note_of(run.goal_id).get("state")
                if run.finished or run.state == AWAITING_ANSWER or (prev_state is not None and run.state != prev_state):
                    # 目标刚结束、挂出提问或切换了暂停态，事件流下一页即送达：先记一次进展礼让事件流，
                    # 不抢先覆盖账面 state，免得吞掉 _on_goal_changed 的状态边沿通知（如 pause_notice）
                    self._wait_progress.note_progress()
                else:
                    self._goal_ledger.note(run)
        doings = self._tracked_goal_doings(self._wait_progress.goal_ids)
        self._wait_progress.observe_state(coords, doings)
        return doings

    async def _wake_if_suspension_stalled(self) -> None:
        """挂起站桩的无进展看门狗：核对位移、目标步数与自设计时器后仍无进展才叫醒，按同目标指数退避。

        只在"有在跑目标的挂起"上计时（炉子在烧的等待有自己的精确计时叫醒，不归它管）；
        到阈值时先向本地 MaiCraft 读一次当前坐标与目标 doing——游泳赶路、连续作业步进会直接刷新计时，
        不白叫一次大模型；确无进展且未被自设计时器礼让时才发中性核对提示，不默认导向取消。
        """
        if self._batch_active or self._stall_alerted or not self._wait_progress.past_limit():
            return
        doings = await self._probe_standing_progress()
        if not self._wait_progress.standing or not self._wait_progress.due(doings):
            return
        goal_ids = self._wait_progress.goal_ids
        stalled_s = self._wait_progress.stalled_seconds()
        self._wait_progress.note_alert()
        next_limit_s = self._wait_progress.current_limit_s
        self._stall_alerted = True
        self._logger.warning(
            f"挂起无进展唤醒：目标 {goal_ids} 已 {stalled_s:.0f} 秒没有任何进展，叫醒核对现场"
            f"（同目标下次上限 {next_limit_s:.0f}s）"
        )
        await self._emit_game_event(
            "no_progress",
            f"挂起的目标 {goal_ids} 已 {stalled_s:.0f} 秒没有任何进展，叫醒核对现场",
            include_body_events=False,
        )
        stop_loss_hint = self._solo_pacing.search_stop_loss_hint(goal_ids, stalled_s)
        self._inject_wakeup_message(
            watchdog_wakeup_notice(goal_ids, stalled_s, doings=doings, stop_loss_hint=stop_loss_hint)
        )

    async def _sync_world_fields(self, payload: Any, *, from_observation: bool) -> None:
        """在存档切换锁保护下吸收世界身份并完成工作文档/公共规矩/自建技能加载，防止事件页与开局代读并发抢跑。"""
        async with self._world_change_lock:
            change = self._world.absorb_observation(payload) if from_observation else self._world.absorb(payload)
            if change is not None:
                await self._on_world_identified(change)

    async def _apply_world_change(self, change: Optional[WorldChange]) -> None:
        """事件页或 observe(self) 认出了新的存档：切换工作文档；没变化什么也不做。"""
        if change is not None:
            await self._on_world_identified(change)

    async def _on_world_identified(self, change: WorldChange) -> None:
        """认出存档：进程启动后第一次认出加载该存档持久化的笔记与待办；换存档时先落库旧存档再切到新存档。"""
        if change.switched and change.before is not None and self._mc_state.dirty:
            await self._save_work_docs_for(change.before.id, change.before.name)
        if change.switched:
            # 检测到角色切换到另一个存档时，先立即清空旧存档公共规矩、承诺账本、上次位置与世界设施短目录缓存，防止旧世界维度与状态串进新世界
            self._social_rules.clear()
            self._commitment_ledger_cache.clear()
            self._shown_commitment_ledger.clear()
            self._clear_known_places_state()
            self._last_position = None
            self._last_dimension = ""
            self._pending_intent_texts.clear()
            self._nearby_players = ()
            self._online_players = ()
            self._nearby_player_uuids = ()
            self._recent_player_uuids.clear()
        self._commitment_ledger_dirty = True
        self._known_places_dirty = True
        self._mc_state.switch_world(change.after.id)
        await self._ensure_world_work_docs_loaded(change.after.id, change.after.name)
        await self._refresh_world_social_rules(change.after.id)
        await self._skill_support.refresh_learned_skills(change.after.id)
        # 认出或切换存档后立即同步固定层钉住规矩与本场短期记忆工作文档切片，防止旧存档残留
        self._sync_pinned_rules_message(self._messages, expect_rewrite=True)
        self._sync_short_term_work_docs()
        # 认出了（另一个）存档：手上记住的地点清单可能是别的存档的，整份丢掉，下一次速览按这个存档重读
        self._remembered_places.forget()
        if not change.switched or change.before is None:
            self._logger.info(f"认出所在存档：「{change.after.label()}」")
            return
        before, after = change.before.label(), change.after.label()
        self._logger.info(f"角色换了存档：「{before}」→「{after}」，工作文档已切换")
        # 离开世界时 Mod 清空了全部计时，旧存档里在烧的炉子与自设计时器不会再叫醒，坐标基线也作废
        self._furnace_waits.forget_world()
        self._wait_progress.clear_timers()
        self._last_self_coords = None
        # 换存档后旧存档的局部位置与目标样本作废；若仍在游戏主控态则立即以新存档重启节奏计时
        self._solo_pacing.reset()
        if self._in_lead_mode:
            self._solo_pacing.enter_lead()
        # 换存档时作废在跑的后台折叠/集中整理、旧存档的历史摘要、旧存档的目标终态与推理判断旁注
        self._fold_epoch += 1
        self._fold_job.abandon()
        self._idle_prep.abandon()
        if any(msg.get(SOCIAL_RULES_MSG_KEY) or msg.get(STATE_KEY) for msg in self._messages):
            # 任务中途换存档时一并摘除旧存档开局公共规矩与旧世界任务状态快照，新存档续做将按新世界重出完整状态
            self._messages[:] = [
                msg for msg in self._messages if not msg.get(SOCIAL_RULES_MSG_KEY) and not msg.get(STATE_KEY)
            ]
            self._shown_context = {}
            self._prefix_guard.expect_rewrite("换存档清退旧任务状态与公共规矩")
        if invalidate_world_summaries(
            self._messages,
            before_label=before,
            after_id=change.after.id,
            after_label=after,
        ):
            self._prefix_guard.expect_rewrite("换存档作废旧摘要")
        self._goal_ledger.clear_finished()
        self._delegations.clear_reply_notes()
        if not self._task_finished:
            self._inject_wakeup_message(
                f"[系统] 角色进了另一个世界「{after}」（原来在「{before}」）。在「{before}」记的待办和工作笔记已经收起，"
                f"回到「{before}」会还原；手上这个任务是在「{before}」里接的，先看看眼前再决定继续做还是用 escalation 上报。"
            )
        await self._emit_game_event("milestone", f"从存档「{before}」换到了「{after}」")

    async def _ensure_world_work_docs_loaded(self, save_id: str, save_name: str = "") -> None:
        """当前存档首次认出时从仓储读取持久化的工作笔记与待办；认出前已有内存改动的顺手写回。"""
        if not save_id or self._work_docs_repo is None:
            return
        if not self._mc_state.loaded_from_repo:
            try:
                record = await self._work_docs_repo.get_work_docs(game=_GAME, save_id=save_id)
            except Exception as exc:  # noqa: BLE001 - 读库失败降级空文档，不阻断游戏循环
                self._logger.warning(f"读存档工作文档失败（{save_id}），从空文档继续", exc=exc)
                record = None
            if record is not None:
                from_last_session = (
                    record.updated_session_id is None
                    or self._current_session_id is None
                    or record.updated_session_id != self._current_session_id
                )
                self._mc_state.apply_persisted_docs(
                    notebook=record.notebook,
                    todos=record.todos,
                    pinned_rules=record.pinned_rules,
                    from_last_session=from_last_session,
                    keep_active_todos=not self._task_finished,
                )
            else:
                self._mc_state.loaded_from_repo = True
        if self._mc_state.dirty:
            await self._save_work_docs_for(save_id, save_name)
        self._sync_short_term_work_docs()

    def _format_pinned_rules_message(self) -> Optional[Dict[str, Any]]:
        """构造抗折叠钉住规矩固定层消息（长期规矩 + 本场临时硬拒绝）；双空时返回 None 不占槽位。"""
        lines: List[str] = [f"- [P{idx}·长期] {text}" for idx, text in enumerate(self._mc_state.pinned_rules, start=1)]
        lines.extend(f"- [S{idx}·本场] {text}" for idx, text in enumerate(self._mc_state.session_rules, start=1))
        if not lines:
            return None
        return {
            "role": "user",
            "content": (
                "[钉住规矩与硬拒绝]（独立于工作笔记、抗历史折叠固定保留；行动与沟通须优先遵守；"
                "可用 minecraft_rules 增量增删）\n" + "\n".join(lines)
            ),
            FACTS_KEY: True,
            PINNED_RULES_MSG_KEY: True,
        }

    def _sync_pinned_rules_message(self, messages: List[Dict[str, Any]], *, expect_rewrite: bool = False) -> None:
        """在推理消息流的固定层前缀原地同步钉住规矩消息，保证不被后台折叠或笔记覆写冲淡。"""
        if not messages:
            return
        new_msg = self._format_pinned_rules_message()
        existing_idx = next((idx for idx, msg in enumerate(messages) if msg.get(PINNED_RULES_MSG_KEY)), None)
        if new_msg is None:
            if existing_idx is not None:
                messages.pop(existing_idx)
                if expect_rewrite:
                    self._prefix_guard.expect_rewrite("清空钉住规矩固定层")
            return
        if existing_idx is not None:
            if messages[existing_idx].get("content") != new_msg["content"]:
                messages[existing_idx]["content"] = new_msg["content"]
                if expect_rewrite:
                    self._prefix_guard.expect_rewrite("刷新钉住规矩固定层")
            return
        # 插在头部固定层（系统说明、指令、既有固定事实与摘要）末尾，既不切碎可折叠区间也不改动固定层前序位置
        insert_at = 0
        while insert_at < len(messages) and is_pinned_message(messages[insert_at]):
            insert_at += 1
        messages.insert(insert_at, new_msg)
        if expect_rewrite and insert_at < len(messages) - 1:
            self._prefix_guard.expect_rewrite("插入钉住规矩固定层")

    async def _on_rules_changed(self, durable_changed: bool) -> None:
        """minecraft_rules 增删后的统一回调：立即原地刷新固定层与本场短期记忆，并在长期规矩变化时落库当前存档。"""
        self._sync_pinned_rules_message(self._messages, expect_rewrite=True)
        self._sync_short_term_work_docs()
        if durable_changed:
            await self._save_work_docs()

    async def _refresh_world_social_rules(self, save_id: str) -> None:
        """按已认出的存档编号从仓储异步刷新公共规矩缓存；未认出存档或未装配仓储时保持空缓存。"""
        await self._social_rules.refresh(
            self._social_fact_repo,
            game=_GAME,
            save_id=save_id,
            logger=self._logger,
        )

    async def _save_work_docs(self) -> None:
        """把当前存档的工作笔记与待办写回仓储并同步本场短期记忆；还没认出存档或未装配仓储时只留在内存里。"""
        self._sync_short_term_work_docs()
        save_id, save_name = self._world.save_fields()
        await self._save_work_docs_for(save_id, save_name)

    async def _save_work_docs_for(self, save_id: str, save_name: str = "") -> None:
        if self._work_docs_repo is None or not save_id:
            return
        try:
            await self._work_docs_repo.save_work_docs(
                game=_GAME,
                save_id=save_id,
                save_name=save_name,
                notebook=self._mc_state.notebook,
                todos=self._mc_state.todo_doc()["todos"],
                pinned_rules=list(self._mc_state.pinned_rules),
                updated_session_id=self._current_session_id,
            )
            self._mc_state.dirty = False
        except Exception as exc:  # noqa: BLE001 - 写库失败保留内存态，下次修改再试
            self._logger.warning(f"写存档工作文档失败（{save_id}）", exc=exc)

    def _inject_wakeup_message(self, content: str) -> None:
        if self._in_lead_mode:
            self._reset_lead_idle_state()
        self._wake_queue.push_notice(content)
        self._wake_event.set()

    def _notify_drawing(self, content: str) -> None:
        """图纸生成完成/失败的通知：排成闲着也叫醒的通知——完成时模型多半在挂起等它。"""
        self._wake_even_idle(content)

    async def _maicraft_raw(self, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """后台生成用的 Mod 直调通道：绕开批次循环的暂停/收手检查，回执转成通用 dict。"""
        if self._tool_registry is None:
            return {"ok": False, "error": {"code": "no_registry", "message": "tool_registry 未注入"}}
        result = await self._tool_registry.invoke(
            ToolInvocation(
                tool_name=tool_name,
                arguments=arguments,
                source="minecraft-drawing",
                caller_profile=MINECRAFT_PROFILE,
                invoking_agent="minecraft",
            )
        )
        reply = reply_of(result)
        if reply.ok:
            return {"ok": True, "data": reply.data}
        return {"ok": False, "error": {"code": reply.error_code, "message": reply.error_message}}

    # ==================================================================
    # 等待、任务状态与历史整理
    # ==================================================================

    def _unfinished_todos(self) -> bool:
        return any(todo.status != "done" for todo in self._mc_state.todos)

    def _current_task_context(self) -> Dict[str, Any]:
        """恢复与集中整理都保留：原始指令、待办、笔记、在跑的目标与最近结束的目标，
        以及主播给生物起的名字（有才带：主播说"带上阿缕"时，身体要认得出阿缕是哪一只）
        和这个世界里拿过别人家的吃的（有才带：主人来问时认得出是自己拿的）。"""
        context: Dict[str, Any] = {
            "original_instructions": list(self._task_instructions),
            "todo": self._mc_state.todo_doc()["todos"],
            "notebook": self._mc_state.notebook,
            "background_goals": [deepcopy(note) for note in self._goal_ledger.all_notes_sorted()],
            "recently_finished_goals": self._goal_ledger.recent_finished(),
            "reasoning_steps_used": self._task_steps,
        }
        named = self._creatures.named_view()
        if named:
            context["named_creatures"] = named
        # 拿过别人家的吃的、动过别人放的东西（有才带）：主播转来询问时，按主人名或位置认出是自己动的
        taken = self._food_taken.view(self._creatures.world_key)
        if taken:
            context["others_food_taken"] = taken
        touched = self._others_things.view(self._creatures.world_key)
        if touched:
            context["others_things_touched"] = touched
        # 当前存档已核实的公共规矩（未认出存档或当前存档无合格规矩时不出现该键）
        social_rules = self._social_rules.view(self._world.save_fields()[0])
        if social_rules:
            context[WORLD_SOCIAL_RULES_KEY] = social_rules
        # 独立抗折叠钉住规矩（长期 + 本场临时；为空时不占键）
        if self._mc_state.pinned_rules:
            context["pinned_rules"] = list(self._mc_state.pinned_rules)
        if self._mc_state.session_rules:
            context["session_rules"] = list(self._mc_state.session_rules)
        # 近期人类原话滚动窗（仅存在近期游戏公屏或主播建议时提供，供集中整理/重开对话保真，不改写头部固定层）
        recent_human = self._chat_gate.format_recent_human_lines()
        if recent_human:
            context["recent_human_lines"] = recent_human
        # 当前世界已观测到的模组能力、最近一次连锁挖矿统计与取材留坑记录（未报过的键不出现）
        context.update(self._mining_facts.view(self._mining_world_key()))
        # 主控态权威承诺账本（仅在 open 或 closed_this_session 非空时挂出，两者都空省略该键，零多余 token）
        if self._in_lead_mode and self._commitment_ledger_cache:
            context["commitment_ledger"] = deepcopy(self._commitment_ledger_cache)
        # 主控态世界设施短目录（仅非空时挂出，空时省略该键，零多余 token）
        if self._in_lead_mode and self._known_places_cache:
            context[KNOWN_PLACES_KEY] = deepcopy(self._known_places_cache)
        return context

    def _continue_task_context(self) -> Dict[str, Any]:
        """续做时相对前文最近一份完整任务状态只交付变化；首次续做交付完整状态。"""
        current = self._current_task_context()
        shown = self._shown_context
        self._shown_context = deepcopy(current)
        if self._in_lead_mode:
            self._shown_commitment_ledger = deepcopy(self._commitment_ledger_cache)
            self._shown_known_places = deepcopy(self._known_places_cache)
        if not shown:
            return current
        delta = {key: value for key, value in current.items() if shown.get(key) != value}
        for clearable_key in (WORLD_SOCIAL_RULES_KEY, "pinned_rules", "session_rules"):
            if clearable_key in shown and clearable_key not in current:
                # 切入新存档或清空规矩时显式交付空列表告知前文规矩已失效，后续续做不再重复出现
                delta[clearable_key] = []
        if "recent_human_lines" in shown and "recent_human_lines" not in current:
            # 近期游戏公屏对话全部过期淘汰后显式清空，防止模型仍把前文陈旧对话当成眼下刚发生的
            delta["recent_human_lines"] = ""
        delta["unchanged_since_earlier_task_state"] = sorted(key for key in current if key not in delta)
        return delta

    @staticmethod
    def _extract_scene_player_uuids(data: Mapping[str, Any]) -> Tuple[str, ...]:
        """从 ``observe(scene)`` 回复中提取当前视野及在线玩家 UUID（去重保序）。"""
        uuids: List[str] = []
        for entity in data.get("entities") or []:
            if not isinstance(entity, Mapping) or entity.get("type") != "minecraft:player":
                continue
            uid = str(entity.get("uuid") or entity.get("player_uuid") or "").strip()
            if uid and uid not in uuids:
                uuids.append(uid)
        raw_remote = data.get("online_players_not_nearby")
        if isinstance(raw_remote, list):
            for item in raw_remote:
                if not isinstance(item, Mapping):
                    continue
                uid = str(item.get("uuid") or item.get("player_uuid") or "").strip()
                if uid and uid not in uuids:
                    uuids.append(uid)
        return tuple(uuids)

    def _sync_nearby_player_uuids(self, data: Mapping[str, Any]) -> None:
        """同步视野在线玩家 UUID；视野新出现未见过的玩家时标记下一步刷新尾部承诺账本。"""
        fresh = self._extract_scene_player_uuids(data)
        prev = set(self._nearby_player_uuids)
        self._nearby_player_uuids = fresh
        if any(uid not in prev for uid in fresh):
            self._commitment_ledger_dirty = True

    def _note_active_player_uuid(self, player_uuid: str) -> None:
        """记录本场近期游戏公屏或肢体/交付互动过的在线玩家 UUID（有界去重，新见时标记刷新账本）。"""
        uid = (player_uuid or "").strip()
        if not uid:
            return
        existed = uid in self._recent_player_uuids
        if existed:
            self._recent_player_uuids.remove(uid)
        self._recent_player_uuids.append(uid)
        if not existed:
            self._commitment_ledger_dirty = True

    def _collect_commitment_player_uuids(self) -> Tuple[str, ...]:
        """汇总当前视野与近期交互过的在线玩家 UUID（去重保序），供权威承诺账本按人过滤。"""
        ordered: List[str] = []
        for uid in (*self._nearby_player_uuids, *reversed(self._recent_player_uuids)):
            clean = uid.strip()
            if clean and clean not in ordered:
                ordered.append(clean)
        return tuple(ordered)

    @staticmethod
    def _normalize_commitment_ledger(raw: Any) -> Dict[str, Any]:
        """规范化权威承诺账本快照：仅保留非空的 ``open`` / ``closed_this_session``，两者都空返回空字典。"""
        if not isinstance(raw, Mapping):
            return {}
        open_items = [dict(item) for item in (raw.get("open") or []) if isinstance(item, Mapping)]
        closed_items = [dict(item) for item in (raw.get("closed_this_session") or []) if isinstance(item, Mapping)]
        if not open_items and not closed_items:
            return {}
        ledger: Dict[str, Any] = {}
        if open_items:
            ledger["open"] = open_items
        if closed_items:
            ledger["closed_this_session"] = closed_items
        return ledger

    async def _refresh_commitment_ledger(self) -> Dict[str, Any]:
        """主控活跃态经协调器拉取当前存档与在场/近期交互玩家的权威承诺账本（短超时保护，异常降级）。"""
        self._commitment_ledger_dirty = False
        if not (self._in_lead_mode and self._live_active) or self._lead_coordinator is None:
            self._commitment_ledger_cache.clear()
            return {}
        fetcher = getattr(self._lead_coordinator, "fetch_commitment_ledger", None)
        if not callable(fetcher):
            self._commitment_ledger_cache.clear()
            return {}
        save_id = self._world.save_fields()[0]
        player_uuids = self._collect_commitment_player_uuids()
        timeout_s = max(0.25, self._passive_cue_timeout_ms / 1000.0)
        try:
            raw = await asyncio.wait_for(
                fetcher(game=_GAME, save_id=save_id, player_uuids=player_uuids),
                timeout=timeout_s,
            )
        except asyncio.TimeoutError:
            self._logger.debug(f"拉取权威承诺账本超时（{int(timeout_s * 1000)}ms），本次沿用空/原快照")
            return deepcopy(self._commitment_ledger_cache)
        except Exception as exc:  # noqa: BLE001 - 拉取失败降级为空/不阻塞游戏行动步
            self._logger.warning(f"拉取权威承诺账本失败（本次跳过）: {exc}", exc=True)
            return deepcopy(self._commitment_ledger_cache)
        normalized = self._normalize_commitment_ledger(raw)
        self._commitment_ledger_cache = normalized
        return deepcopy(normalized)

    def _clear_known_places_state(self) -> None:
        """清空世界设施短目录缓存、已展示快照、脏标记与在跑写档目标集合（换档/下播/退出主控/断连共用）。"""
        self._known_places_cache.clear()
        self._shown_known_places.clear()
        self._known_places_dirty = False
        self._known_places_mutating_goals.clear()

    def _mark_known_places_dirty(self) -> None:
        """世界设施档案发生变化或发生跨维度切换时，作废原始地点缓存并标记下一步重读设施短目录。"""
        self._remembered_places.invalidate()
        self._known_places_dirty = True

    def _current_dimension(self) -> str:
        """返回角色最近一次观测到的所在维度；尚未观测到时返回空串。"""
        if self._last_dimension:
            return self._last_dimension
        if self._last_position is not None:
            return str(self._last_position[0][0] or "").strip()
        return ""

    async def _refresh_known_places(self) -> Dict[str, Any]:
        """主控活跃态按当前维度刷新紧凑世界设施短目录（复用 remembered_places 缓存，异常降级）。"""
        self._known_places_dirty = False
        if not (self._in_lead_mode and self._live_active and self._maicraft_ready()):
            self._known_places_cache.clear()
            return {}
        current_dim = self._current_dimension()
        if not current_dim:
            self._known_places_cache.clear()
            return {}
        try:
            reply = await self._read_remembered_places()
        except Exception as exc:  # noqa: BLE001 - 设施短目录属只读增强，读取异常不阻断行动步
            self._logger.warning(f"刷新世界设施短目录失败（本次跳过）: {exc}", exc=True)
            return deepcopy(self._known_places_cache)
        if not reply.ok:
            return deepcopy(self._known_places_cache)
        catalog = build_known_places_catalog(reply.data, current_dimension=current_dim)
        self._known_places_cache = catalog
        if not catalog:
            self._shown_known_places.clear()
        return deepcopy(catalog)

    def _append_lead_tail_state_if_changed(self, messages: List[Dict[str, Any]]) -> None:
        """权威承诺账本或世界设施短目录非空且较上次展示发生变化时，合入一条尾部 ``[当前任务状态]``（绝不改写 msg[0] 前缀）。"""
        if not self._in_lead_mode:
            return
        payload: Dict[str, Any] = {}
        ledger_updated: Optional[Dict[str, Any]] = None
        if self._commitment_ledger_cache and self._commitment_ledger_cache != self._shown_commitment_ledger:
            ledger_updated = deepcopy(self._commitment_ledger_cache)
            payload["commitment_ledger"] = ledger_updated
        places_updated: Optional[Dict[str, Any]] = None
        if self._known_places_cache and self._known_places_cache != self._shown_known_places:
            places_updated = deepcopy(self._known_places_cache)
            payload[KNOWN_PLACES_KEY] = places_updated
        if not payload:
            return
        messages.append(
            {
                "role": "user",
                "content": "[当前任务状态]\n" + json_text(payload),
                STATE_KEY: True,
            }
        )
        if ledger_updated is not None:
            self._shown_commitment_ledger = deepcopy(ledger_updated)
            if self._shown_context:
                self._shown_context["commitment_ledger"] = deepcopy(ledger_updated)
        if places_updated is not None:
            self._shown_known_places = deepcopy(places_updated)
            if self._shown_context:
                self._shown_context[KNOWN_PLACES_KEY] = deepcopy(places_updated)

    def _schedule_idle_compaction(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]]) -> None:
        """让出等待时若历史已过提前整理线，就在后台整理；身体此刻本来就在等游戏结果。
        开了后台折叠时每步行动前也调一次：整理在后台写，角色照常行动。

        后台折叠优先：写好的先换上，过了折叠线先请模型折；折叠还在写时不并行起集中整理，
        两边同时改写历史会把彼此记下的位置对乱。
        """
        self._apply_ready_folds(messages, tools)
        self._number_messages(messages)
        self._maybe_start_fold(messages, tools)
        if self._idle_prep.busy or self._fold_job.busy:
            return
        trigger = self._context_compactor.watermarks().prepare
        if self._context_compactor.measure(messages, tools) <= trigger:
            return
        facts = self._current_task_context()
        world_id = self._world.save_fields()[0]
        self._idle_prep.start(self._compact_while_waiting(messages, tools, facts, trigger, world_id))

    async def _compact_while_waiting(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        facts: Dict[str, Any],
        trigger: int,
        world_id: str = "",
    ) -> None:
        try:
            if await self._context_compactor.compact(messages, tools, facts, trigger_tokens=trigger, world_id=world_id):
                self._sync_pinned_rules_message(messages, expect_rewrite=False)
                self._shown_context = deepcopy(facts)
                self._skill_support.note_context_folded()
                # 整理就地改写了历史前段，之后的第一次请求重算前缀是预期内的
                self._prefix_guard.expect_rewrite("后台集中整理")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 提前整理失败不影响任务，醒来后按正常预算处理
            self._logger.warning(f"后台的历史整理未完成，原历史已保留：{exc}", exc=True)
        finally:
            self._task_steps += self._context_compactor.last_calls

    async def _settle_idle_compaction(self, tools: List[Dict[str, Any]]) -> None:
        """醒来时结清提前整理：已超预算就等它完成，否则放弃以便立刻处理新事实。

        开了后台折叠时两样都不做：让它在后台接着写，超预算由每步前的收起兜住，角色不用等它。
        """
        if not self._idle_prep.busy or self._fold_enabled:
            return
        if self._context_compactor.measure(self._messages, tools) > self._context_compactor.watermarks().budget:
            await self._idle_prep.wait()
            return
        await self._idle_prep.cancel()

    async def _prepare_context(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]]) -> bool:
        """历史超预算才整理；失败保留原件并挂起，避免无上下文地继续操作游戏。

        开了后台折叠时先不等摘要：把最老的大条记录收起来（原文进块库可取回），不调模型、
        瞬间降到回落线，这一步照常行动。收起后仍超预算（大头不在可收起的记录里）才走同步
        整理；后台整理已经在跑就先等它做完，不并行起第二份改写。
        """
        marks = self._context_compactor.watermarks()
        tokens = self._context_compactor.measure(messages, tools)
        if tokens <= marks.budget:
            return True
        if self._fold_enabled:
            if self._stow_oldest(messages, tools, tokens):
                return True
            if self._idle_prep.busy:
                await self._idle_prep.wait()
                if self._context_compactor.measure(messages, tools) <= marks.budget:
                    return True
        facts = self._current_task_context()
        world_id = self._world.save_fields()[0]
        try:
            if await self._context_compactor.compact(messages, tools, facts, world_id=world_id):
                self._sync_pinned_rules_message(messages, expect_rewrite=False)
                self._shown_context = deepcopy(facts)
                self._skill_support.note_context_folded()
                self._prefix_guard.expect_rewrite("集中整理")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 整理失败保留任务，不用半份摘要继续游戏
            self._logger.warning(f"Minecraft 历史整理失败，原任务已保留：{exc}", exc=True)
            await self._suspend_with_report(f"上下文整理失败，任务已保留：{exc}")
            return False
        finally:
            self._task_steps += self._context_compactor.last_calls
        return True

    def _stow_oldest(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]], tokens: int) -> bool:
        """到了预算线又没有现成的摘要：收起最老的大条记录降到回落线，收起后不超预算返回 True。

        收起只把正文换成一行占位，消息位置、编号和调用配对都不变；占位写着块号，模型要用
        原文时自己读回。后台的折叠与集中整理照常进行，之后会把这些占位连同上下文压成摘要。
        """
        marks = self._context_compactor.watermarks()
        states = self._state_texts(messages)
        saved = self._folds.stow(
            messages,
            keep_recent=self.typed_config.context.fold_keep_recent,
            current_tokens=tokens,
            target_tokens=marks.target,
            min_tokens=STOW_MIN_TOKENS,
        )
        if saved <= 0:
            return False
        # 收起就地改写了历史中段，下一次请求重算前缀是预期内的；同时通知短窗防重读允许按需重读被收起的技能
        self._skill_support.note_context_folded()
        self._prefix_guard.expect_rewrite("收起旧记录")
        # 收起的记录里有任务状态：紧跟着补一份完整的，模型手上始终有一份没被收起的
        self._restate_if_swallowed(messages, states)
        after = self._context_compactor.measure(messages, tools)
        self._logger.info(
            f"历史 {tokens} token 到了预算线 {marks.budget}，不等摘要，先收起最老的记录：-> {after} token（原文可取回）"
        )
        return after <= marks.budget

    def _number_messages(self, messages: List[Dict[str, Any]]) -> None:
        """给还没发出过的新消息写上编号，模型折叠时用编号指定区间（关掉后台折叠时不编号）。"""
        if self._fold_enabled:
            self._folds.number(messages)

    def _maybe_start_fold(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]]) -> None:
        """历史过了折叠线、且距上次请模型又涨了一截时，在后台发一次整理请求；身体照常行动，不等它。

        集中整理正在后台跑时不发：两边同时改写历史会把彼此记下的位置对乱。
        """
        if not self._fold_enabled or self._llm is None or self._fold_job.busy or self._idle_prep.busy:
            return
        config = self.typed_config.context
        lines = fold_lines(self._context_compactor.watermarks().budget, config.fold_ratio)
        tokens = self._context_compactor.measure(messages, tools)
        if not self._fold_pacer.due(tokens, line=lines.line, growth=lines.growth):
            return
        ranges = self._folds.ranges(messages, keep_recent=config.fold_keep_recent, min_tokens=lines.min_range)
        if not ranges:
            # 过了折叠线却没有够大的可折区间：这次不请，也不动基线——动了基线就等于"请过了"，
            # 历史要再涨一截才会重新看，期间有了可折区间也发不起来。日志按涨幅限频，留给复盘看
            if tokens - self._fold_no_range_logged >= lines.growth:
                self._fold_no_range_logged = tokens
                self._logger.info(
                    f"历史 {tokens} token 过了折叠线 {lines.line}，但没有够大的可折区间"
                    f"（单段至少 {lines.min_range} token），这次不请模型折叠"
                )
            return
        # 发起即记基线：模型认为没东西可折时，要等历史再涨一截才再请
        self._fold_pacer.settle(tokens)
        self._fold_no_range_logged = 0
        work = propose_folds(
            self._llm,
            list(messages),
            tools,
            ranges,
            tokens,
            max_chars=config.fold_summary_max_chars,
            profile=MINECRAFT_PROFILE,
        )
        self._fold_job.start(work, epoch=self._fold_epoch)
        self._logger.info(f"历史 {tokens} token 过了折叠线 {lines.line}，后台请模型折叠（{len(ranges)} 段可折区间）")

    def _apply_ready_folds(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]]) -> None:
        """后台折叠写好了就换上；集中整理正在后台改写历史时先不换，等它结束。

        提议基于发起时的那份历史算出：期间历史只在尾部追加，按编号重新定位即可；
        对应的任务已结束、对话已重开的提议直接丢弃。
        """
        if not self._fold_enabled:
            return
        # 后台集中整理跑完了就取走、腾出位置：占位只在"还在跑"时才该挡住折叠。不取的话，跑完的那次
        # 一直算"忙"，折叠和下一次后台整理都被它挡住，历史只能涨到预算线再同步整理（角色站着等）
        self._idle_prep.take()
        if self._idle_prep.busy:
            return
        epoch = self._fold_job.meta.get("epoch")
        proposal = self._fold_job.take()
        if proposal is None:
            return
        if epoch != self._fold_epoch:
            self._logger.debug("后台折叠提议属于已结束的任务或已重开的对话，丢弃")
            return
        if proposal.error:
            self._logger.warning(f"后台整理请求失败，历史不变：{proposal.error}")
            return
        if proposal.ignored:
            self._logger.warning(f"后台整理请求里模型调了别的工具，已丢弃不执行：{'、'.join(proposal.ignored)}")
        if not proposal.requests:
            self._logger.info("后台整理请求：模型认为暂时没有可折的区间")
            return
        config = self.typed_config.context
        lines = fold_lines(self._context_compactor.watermarks().budget, config.fold_ratio)
        before = self._context_compactor.measure(messages, tools)
        states = self._state_texts(messages)
        outcome = self._folds.apply(
            messages,
            proposal.requests,
            keep_recent=config.fold_keep_recent,
            min_tokens=lines.min_range,
            max_summary_chars=config.fold_summary_max_chars,
        )
        for skipped in outcome.skipped:
            self._logger.info(f"后台折叠跳过已覆盖区间：{skipped}")
        for error in outcome.errors:
            self._logger.warning(f"后台折叠有一段没套上：{error}")
        if not outcome.blocks:
            return
        # 每个新落地的折叠块收录进本场短期动态记忆，供 minecraft_context_recall 字面未命中时同义回捞；
        # 若被折区间原始消息或保留原话含私聊标记，显式标 private=True 以防止私聊跨场外泄或发往外部嵌入
        now_tick_ms = self._clock_ms()
        for block in outcome.blocks:
            span = block.start if block.start == block.end else f"{block.start}–{block.end}"
            has_private_chat = (
                "[游戏公屏·私聊]" in (block.summary or "")
                or any("[游戏公屏·私聊]" in line for line in block.preserved_lines)
                or any("[游戏公屏·私聊]" in _message_plain_text(msg.get("content")) for msg in block.originals)
            )
            self._short_term_memory.record_fold_block(
                block.block_id,
                span,
                block.summary,
                block.preserved_lines,
                private=has_private_chat,
                timestamp_ms=now_tick_ms,
            )
        # 折叠就地改写了历史中段，下一次请求重算前缀是预期内的；同时推进短窗折叠纪元允许按需重读被折走的技能
        self._skill_support.note_context_folded()
        self._prefix_guard.expect_rewrite("后台折叠")
        # 折掉的区间里有任务状态：紧跟着补一份完整的，再量体积、记基线
        self._restate_if_swallowed(messages, states)
        after = self._context_compactor.measure(messages, tools)
        self._fold_pacer.settle(after)
        names = "、".join(block.block_id for block in outcome.blocks)
        self._logger.info(f"后台折叠落地：{names}，历史 {before} -> {after} token")

    @staticmethod
    def _state_texts(messages: List[Dict[str, Any]]) -> List[Any]:
        """历史里各条任务状态消息此刻的正文：折叠、收起前后各取一次，对不上就是有任务状态被碰了。"""
        return [message.get("content") for message in messages if message.get(STATE_KEY)]

    def _restate_if_swallowed(self, messages: List[Dict[str, Any]], before: List[Any]) -> None:
        """折叠或收起碰了任务状态消息时，在历史尾部补一份完整的任务状态。

        任务状态平时只交付变化，"没变的部分"指向更早的那几条；那几条被折掉或收起后，模型手上
        就没有完整的任务状态了。补的这一份照当前事实现出（不是把旧的还原回去），之后的续做
        仍然只交付相对它的变化。只回应互动的一批、任务已经交付时不补，下次续做时再给完整的。
        """
        if self._state_texts(messages) == before:
            return
        if self._interaction_only or self._task_finished or not self._task_instructions:
            self._shown_context = {}
            return
        facts = self._current_task_context()
        messages.append({"role": "user", "content": "[当前任务状态]\n" + json_text(facts), STATE_KEY: True})
        self._shown_context = deepcopy(facts)
        # 新补的这条在发出前就编号，之后不再改它的正文
        self._number_messages(messages)

    async def _recall_context(self, block: str, query: str) -> Dict[str, Any]:
        """取回被折叠或收起的原文（minecraft_context_recall 的执行后端）。

        先走精确子串查找；当只给 ``query``（未指定 ``block``）且字面 0 命中时，自动走本场短期记忆
        语义/关键词回捞相近折叠块的摘要、保留原话与块号，方便模型随后按 ``block`` 读回完整原文。
        """
        result = self._folds.recall(block=block, query=query, max_chars=RECALL_MAX_CHARS)
        clean_block = (block or "").strip()
        clean_query = (query or "").strip()
        if not clean_block and clean_query and result.get("ok") and not result.get("hits"):
            semantic_blocks = await self._short_term_memory.search_fold_blocks(clean_query, limit=3)
            if semantic_blocks:
                return {
                    "ok": True,
                    "hits": [],
                    "semantic_blocks": semantic_blocks,
                    "note": (
                        "精确子串未命中，以下为语义/关键词相近的折叠块摘要与保留原话；"
                        "如需完整原文请按 block 块号再次调用 minecraft_context_recall"
                    ),
                }
        return result

    def _build_thinking_callback(self, round_id: str, step: int, seq_box: List[int]) -> Any:
        """构造 LLM 层增量回调（duck-typed sink），只转发 reasoning 增量。"""
        sink = self._thinking_sink
        if sink is None:
            return None

        def _on_delta(kind: str, text_delta: str) -> None:
            if kind != "reasoning" or not text_delta:
                return
            seq_box[0] += 1
            sink.on_thinking_delta(
                round_id=round_id, phase="minecraft", step=step, seq=seq_box[0], text_delta=text_delta
            )

        return _on_delta

    # ==================================================================
    # 主播看一眼
    # ==================================================================

    def _mining_world_key(self, data: Optional[Dict[str, Any]] = None) -> str:
        """采掘与模组能力事实的存档归属键：本次观察带了存档编号就优先用它，否则沿用当前已识别的存档键。"""
        if isinstance(data, dict):
            ref = world_ref_of(data.get("world"))
            if ref is not None and ref.id:
                return ref.id
        return self._world.save_fields()[0] or (self._creatures.world_key or "")

    async def _state_snapshot(self) -> str:
        """读工作文档时附的当前状态快照：现查一次身体现状（位置/装备/背包/血量）。

        笔记里的这些数字是模型写下那一刻的旧值，读文档的人以这里现查到的为准。
        游戏没连上或读取失败就写明当前不可用，不中断读取。
        """
        if not self._maicraft_ready():
            return unavailable_snapshot()
        reply = await self._call_maicraft(OBSERVE, {"what": "self"})
        world_key = self._mining_world_key(reply.data if reply.ok else None)
        if reply.ok:
            self._mining_facts.absorb_self(world_key, reply.data)
        return build_snapshot(reply, fallback_facts=self._mining_facts.view(world_key))

    async def _glance(self) -> Dict[str, Any]:
        """主播看一眼：读一次自己、周围与记住的地点，只留直播叙事用得上的事实，再附上身体手头的工作。

        结果最前面放一句话现场（``brief``）：主播的事实快照只放这一句白话，其余字段留给想细看时查。
        记住的地点只进其余字段（地点名一行），不进一句话现场。
        """
        view: Dict[str, Any] = {}
        if not self._maicraft_ready():
            self._last_position = None
            self._nearby_players = ()
            self._online_players = ()
            self._nearby_player_uuids = ()
            view["unavailable"] = "游戏连接还没就绪，暂时看不到游戏里的情况"
        else:
            body = await self._call_maicraft(OBSERVE, {"what": "self"})
            view.update(glance_self(body))
            if body.ok:
                world_key = self._mining_world_key(body.data)
                self._mining_facts.absorb_self(world_key, body.data)
                for key, value in self._mining_facts.view(world_key).items():
                    view.setdefault(key, value)
            # 顺手记下这次读到的位置（读失败就清掉），主播要游戏情境时用；站桩中顺带喂给看门狗作位移进展
            position = self_position(body)
            self._last_position = (position, self._clock()) if position is not None else None
            coords = self_coords(body.data) if body.ok else None
            if coords is not None:
                self._last_self_coords = coords
                self._solo_pacing.note_position(coords)
                if self._wait_progress.standing:
                    self._wait_progress.observe_state(coords, self._tracked_goal_doings())
            # 先更新名册再写身边：起过名的按名字称呼，墓碑对到死者
            scene = await self._read_creatures(body)
            self._nearby_players = visible_nearby_player_names(scene)
            self._online_players = online_player_names(scene)
            if scene.ok and isinstance(scene.data, Mapping):
                self._sync_nearby_player_uuids(scene.data)
            view.update(glance_scene(scene, self._creatures.nicknames_by_scene_id()))
            creatures = self._creatures.status_view()
            if creatures:
                view["creatures"] = creatures
            # 看自己 -> 看周围 -> 取记住的地点名（多数时候取缓存）：被问到"传送门在哪"时主播先知道记没记过，
            # 和角色同一个维度的排前面，所以把这次看自己读到的维度一并交过去现排
            memory = await self._read_remembered_places()
            dimension = str(view.get("body", {}).get("dimension") or "")
            view.update(glance_world_memory(memory, dimension))
            worth = glance_worth_seeing(scene, memory.data.get("places") if memory.ok else None, dimension)
            if worth:
                view["worth_seeing"] = worth
            # 拿这次读到的位置和地点清单认"走近""离开"了哪个记住的地点（不多读游戏），连同待发的一起发出
            marks = self._near_places.observe(self._world.save_fields()[0], self._current_situation())
            for mark in marks:
                self._queue_place_mark(mark)
            await self._flush_place_marks()
            if self._in_lead_mode and any(mark.kind == "near" for mark in marks):
                await self._prepare_place_arrival_flash(marks)
        view["work"] = self._glance_work()
        return {"tool": "glance", "brief": glance_brief(view), **view}

    def _queue_place_mark(self, mark: PlaceMark) -> None:
        """一条地点动静连同此刻的存档与时刻排进待发队列（存档按认出动静的那一刻填，不按发出时）。"""
        save_id, save_name = self._world.save_fields()
        self._pending_place_marks.append(
            GamePlacePayload(
                game="minecraft",
                kind=mark.kind,
                place=mark.place,
                distance=mark.distance,
                save_id=save_id,
                save_name=save_name,
            )
        )

    async def _flush_place_marks(self) -> None:
        """把待发的地点动静发出去：只有存储订阅，主播不收、不进她的时间线。"""
        while self._pending_place_marks:
            await self.emit_event(CoreEvents.GAME_PLACE_NOTED, self._pending_place_marks.pop(0))

    def _current_situation(self) -> Optional[GameSituation]:
        """游戏情境：最近一次速览读到的位置 + 速览缓存的地点清单，现算同一维度里最近的几个地点。

        主播判断"是不是走到了某个记住的地点跟前"用。只读已有的缓存，不向游戏发请求，也不缩短
        地点缓存的有效期；位置没读到过、或地点清单被整份丢掉了（换存档、连接变化）时为 None。
        """
        position = self._last_position
        places = self._remembered_places.last_known()
        if position is None or places is None:
            return None
        where, read_at = position
        age_ms = max(0, int((self._clock() - read_at) * 1000))
        return GameSituation(places=nearest_places(places, where), age_ms=age_ms, players=self._online_players)

    async def _read_remembered_places(self) -> MaicraftReply:
        """速览与设施短目录共用的记住地点快照：缓存新鲜时直接复用，否则真读一次 ``observe(what="places")``。

        顺序：缓存还新鲜 -> 直接用（保留 ``places`` / ``regions`` / ``stations``）；否则首选读
        ``observe(what="places")`` -> 旧版 Mod 不认识该视图退回 ``observe(what="world_memory")`` ->
        成功就记进缓存（缺失的节按空列表）；读失败时有这个存档的旧快照就接着用旧的（记个警告，
        并把清单的岁数交给渲染层标陈旧度），连旧的都没有才把失败原样返回。
        """
        cached = self._remembered_places.fresh_snapshot()
        if cached is not None:
            return MaicraftReply(ok=True, data=cached)
        # 读之前记下作废次数：读的途中刚记了地点或换了存档，这次读回的只给这一次用，不进缓存
        generation = self._remembered_places.generation
        # 首选 Mod 的紧凑 places 视图：只给命名地点、建筑/机器档案、地盘与加工站，不拉整份无界容器记录
        reply = await self._call_maicraft(OBSERVE, {"what": "places"})
        if not reply.ok and _places_view_unknown_to_mod(reply):
            # 旧版 Mod 把 what="places" 当未知视图拒收：退回整份 world_memory 的旧问法
            reply = await self._call_maicraft(OBSERVE, {"what": "world_memory"})
        if reply.ok:
            raw_places = reply.data.get("places")
            places = raw_places if isinstance(raw_places, list) else []
            raw_regions = reply.data.get("regions")
            regions = raw_regions if isinstance(raw_regions, list) else []
            raw_stations = reply.data.get("stations")
            stations = raw_stations if isinstance(raw_stations, list) else []
            self._remembered_places.store(places, generation, regions=regions, stations=stations)
            return MaicraftReply(ok=True, data={"places": places, "regions": regions, "stations": stations})
        previous = self._remembered_places.last_known_snapshot()
        if previous is None:
            return reply
        self._logger.warning(f"读记住的地点失败，速览先用上次读到的清单：{reply.error_message or reply.error_code}")
        return MaicraftReply(ok=True, data={**previous, "places_age_s": self._remembered_places.read_age_s()})

    def _has_active_delegation_task(self) -> bool:
        """当前是否处于正在执行委派/游戏任务的活跃态（空闲时恒为 False，保证空闲零消耗）。"""
        return bool(self._live_active and not self._task_finished)

    @staticmethod
    def _chat_should_wake_waiting_task(payload: GameChatPayload, content: str) -> bool:
        """活跃任务在等待期间收到玩家游戏公屏时，是否需要立即唤醒任务循环评估停手或转向。"""
        if payload.private:
            return True
        if any(getattr(m, "type", "") == "self" for m in (payload.mentions or [])):
            return True
        wake_hints = ("停", "过来", "别", "不用", "算了", "跟着", "等一下", "回来", "收手", "换")
        return any(hint in content for hint in wake_hints)

    def _enqueue_chat_notice(self, source_key: str, notice: str, *, wake_if_waiting: bool) -> None:
        """把一条 [游戏公屏] 只读现场通知注入当前活跃任务的上下文队列，并按需唤醒等待中的任务循环。

        去重仅在 5 秒短时间窗内生效（基于注入单调时钟，换新任务亦会清空）：既抑制瞬时回声重复，
        又保证同伴几秒后再次喊"过来/停/等一下"时正常入队并唤醒。
        """
        now_s = float(self._clock())
        window_s = _CHAT_NOTICE_DEDUP_WINDOW_MS / 1000.0
        # 顺手清理过期去重条目，保持映射轻量有界
        expired_keys = [key for key, at_s in self._recent_chat_notices.items() if (now_s - at_s) >= window_s]
        for key in expired_keys:
            self._recent_chat_notices.pop(key, None)
        dedup_key = (source_key, notice)
        last_at_s = self._recent_chat_notices.get(dedup_key)
        if last_at_s is not None and (now_s - last_at_s) < window_s:
            return
        self._recent_chat_notices[dedup_key] = now_s
        self._wake_queue.push_notice(notice)
        # 任务活跃且未处于挂起等主播定夺状态时，按需立即唤醒正在等后台目标的循环
        if wake_if_waiting and not self._task_suspended:
            self._wake_event.set()

    def _enqueue_system_chat_notice(
        self,
        content: str,
        *,
        detail: str = "",
        message_key: str = "",
        upstream_suppressed: int = 0,
    ) -> None:
        """对非死亡服务器系统提示执行 15 秒短窗去重节流：首次立即入队，同前缀重复刷屏合并计数。

        当系统消息携带附加描述（如成就/进度悬停说明 ``detail``）时，拼成自然说明便于游戏主控直接读懂含义。
        """
        now_s = float(self._clock())
        detail_text = " ".join((detail or "").split())
        rendered = f"{content}（描述：{detail_text}）" if detail_text else content
        throttle_key = _system_chat_throttle_key(rendered, message_key)
        # 顺手排空其他已到期的合并窗口；跳过当前键，避免刚到期又重发时连续产出两条消息
        self._flush_throttled_system_chats(now_s=now_s, skip_key=throttle_key)

        entry = self._system_chat_throttle.get(throttle_key)
        if entry is not None and (now_s - float(entry[0])) < _SYSTEM_CHAT_THROTTLE_WINDOW_S:
            # 15 秒窗口内相同前缀/内容重复刷屏：仅累加次数与最新原文，不刷爆模型上下文
            entry[1] = int(entry[1]) + 1 + max(0, upstream_suppressed)
            entry[2] = rendered
            return

        notice = f"[系统提示] {rendered}"
        if entry is not None and int(entry[1]) > 0:
            total_merged = int(entry[1]) + max(0, upstream_suppressed)
            notice += f"（前 15 秒内已重复合并 {total_merged} 次）"
        elif upstream_suppressed > 0:
            notice += f"（上游已合并 {upstream_suppressed} 条）"

        self._system_chat_throttle[throttle_key] = [now_s, 0, rendered]
        if self._in_lead_mode:
            self._reset_lead_idle_state()
        self._enqueue_chat_notice(f"system:{throttle_key}", notice, wake_if_waiting=True)

    def _flush_throttled_system_chats(
        self,
        *,
        now_s: Optional[float] = None,
        skip_key: Optional[str] = None,
    ) -> None:
        """排空已超过 15 秒节流窗且累计了重复次数的服务器系统提示，每个归并键仅发一条汇总通知。"""
        if not self._system_chat_throttle:
            return
        current_s = float(self._clock()) if now_s is None else float(now_s)
        active = bool(self._live_active and (self._in_lead_mode or not self._task_finished))
        for key, entry in list(self._system_chat_throttle.items()):
            if key == skip_key:
                continue
            window_start_s, suppressed_count, latest_content = float(entry[0]), int(entry[1]), str(entry[2])
            if (current_s - window_start_s) < _SYSTEM_CHAT_THROTTLE_WINDOW_S:
                continue
            self._system_chat_throttle.pop(key, None)
            if suppressed_count > 0 and active:
                summary = f"[系统提示] {latest_content}（15 秒内重复 {suppressed_count} 次）"
                if self._in_lead_mode:
                    self._reset_lead_idle_state()
                self._enqueue_chat_notice(f"system:{key}:merged", summary, wake_if_waiting=True)

    # ==================================================================
    # 本场短期记忆、游戏公屏门控合批与被动 [脑中闪过] 线索
    # ==================================================================

    def _sync_short_term_work_docs(self) -> None:
        """把工作笔记、长期规矩与本场临时规矩同步到纯内存本场短期记忆（无变动时指纹短路零开销）。"""
        self._short_term_memory.sync_work_docs(
            self._mc_state.notebook,
            self._mc_state.pinned_rules,
            self._mc_state.session_rules,
            timestamp_ms=self._clock_ms(),
        )

    def _cancel_chat_flush_task_nowait(self) -> None:
        """同步取消挂起的游戏公屏合批刷出定时器（幂等）。"""
        task = self._chat_flush_task
        self._chat_flush_task = None
        if task is not None and not task.done():
            task.cancel()

    async def _cancel_chat_flush_task(self, *, await_done: bool = False) -> None:
        """取消挂起的游戏公屏合批刷出定时器，可选等待协程退出。"""
        task = self._chat_flush_task
        self._chat_flush_task = None
        if task is None or task.done():
            return
        task.cancel()
        if await_done and task is not asyncio.current_task():
            try:
                await task
            except asyncio.CancelledError:
                pass

    def _reset_session_chat_and_memory(self) -> None:
        """开播/下播/停机统一清空游戏公屏门控、待刷元数据与纯内存本场短期记忆，取消合批定时器。"""
        self._cancel_chat_flush_task_nowait()
        self._chat_gate.clear()
        self._short_term_memory.clear_session()
        self._pending_chat_texts.clear()
        self._pending_chat_players.clear()
        self._pending_chat_senders.clear()
        self._last_chat_reply_candidates.clear()
        self._pending_place_flash = None
        self._pending_intent_texts.clear()
        self._nearby_player_uuids = ()
        self._recent_player_uuids.clear()
        self._commitment_ledger_cache.clear()
        self._shown_commitment_ledger.clear()
        self._commitment_ledger_dirty = False
        self._clear_known_places_state()

    def _note_chat_partners_for_messages(self, messages: Sequence[str]) -> None:
        """发出普通游戏公屏消息时，按正文中明确点名的候选人/常用称呼记入近 2 分钟互动同伴窗；未点名具体对象时沿用全部近期候选人。"""
        combined = " ".join(str(msg or "") for msg in messages).casefold()
        matched: List[str] = []
        matched_keys: set[str] = set()
        if combined.strip():
            # 1) 优先匹配合批或旁听带来的近期回复候选人（支持原账号名及已登记常用称呼）
            for sender in self._last_chat_reply_candidates:
                sender_key = sender.casefold()
                aliases = self._player_aliases_by_name.get(sender_key, ())
                if (sender_key and sender_key in combined) or any(
                    str(alias).strip() and str(alias).strip().casefold() in combined for alias in aliases
                ):
                    if sender_key and sender_key not in matched_keys:
                        matched.append(sender)
                        matched_keys.add(sender_key)
            # 2) 对照近期未过期的玩家公屏发言人（含主控切换期间保留的 10 分钟近期对话窗）
            for sender in self._chat_gate.recent_player_senders():
                sender_key = sender.casefold()
                if not sender_key or sender_key in matched_keys:
                    continue
                aliases = self._player_aliases_by_name.get(sender_key, ())
                if sender_key in combined or any(
                    str(alias).strip() and str(alias).strip().casefold() in combined for alias in aliases
                ):
                    matched.append(sender)
                    matched_keys.add(sender_key)
            # 3) 再对照已加载的玩家常用称呼表，兜底认出直呼其名或常用称呼的其他联机玩家
            for player_key, aliases in self._player_aliases_by_name.items():
                if not player_key or player_key in matched_keys:
                    continue
                if player_key in combined or any(
                    str(alias).strip() and str(alias).strip().casefold() in combined for alias in aliases
                ):
                    matched.append(player_key)
                    matched_keys.add(player_key)
        targets = matched or list(self._last_chat_reply_candidates)
        for sender in targets:
            self._chat_gate.note_partner_interaction(sender)

    def _note_chat_partner_from_execute(self, arguments: Dict[str, Any]) -> None:
        """角色发游戏内 chat 时把目标玩家、提及同伴或刚回应的游戏公屏对话人记入近 2 分钟互动同伴窗。"""
        goal = arguments.get("goal") if isinstance(arguments.get("goal"), dict) else {}
        target = goal.get("target") if isinstance(goal.get("target"), dict) else {}
        if target.get("kind") == "player":
            target_name = str(target.get("name") or "").strip()
            if target_name:
                self._chat_gate.note_partner_interaction(target_name)
                return
        self._note_chat_partners_for_messages(_extract_public_chat_messages_from_goal(goal))

    def _schedule_chat_flush(self) -> None:
        """挂起可取消异步刷出任务，在 2 秒短合并窗或冷却到点时刷出 ``[游戏公屏合批]``。"""
        if self._chat_flush_task is not None and not self._chat_flush_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._chat_flush_task = loop.create_task(self._run_chat_flush_timer(), name="mc-chat-gate-flush")

    async def _run_chat_flush_timer(self) -> None:
        """按游戏公屏门控剩余毫秒异步等待并刷出 ``[游戏公屏合批]``（支持注入等待器避免测试真实 sleep）。"""
        try:
            while self._running and self._live_active and self._in_lead_mode:
                delay_ms = self._chat_gate.next_flush_delay_ms()
                if delay_ms is None:
                    return
                if delay_ms > 0:
                    if self._chat_flush_wait is not None:
                        await self._chat_flush_wait(delay_ms)
                        # 使用测试注入等待器时若假时钟尚未推进到点，直接退出交由测试推进后显式刷出
                        if (self._chat_gate.next_flush_delay_ms() or 0) > 0:
                            return
                    else:
                        await asyncio.sleep(delay_ms / 1000.0)
                    continue
                await self._deliver_due_chat_batch(force=False)
                # 投递过程可能因拉取被动线索让出事件循环，期间新到的游戏公屏会开启新窗口；继续循环复检防漏调度
                continue
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001 - 游戏公屏合批定时器异常不拖垮主循环
            self._logger.warning(f"游戏公屏合批刷出定时器异常（已忽略）: {type(exc).__name__}: {exc}", exc=True)
        finally:
            if self._chat_flush_task is asyncio.current_task():
                self._chat_flush_task = None

    async def flush_pending_chat(self, *, force: bool = False) -> bool:
        """检查并刷出已到点（或强制刷出）的 ``[游戏公屏合批]``，返回本次是否产出了批次。"""
        if not (self._live_active and self._in_lead_mode):
            return False
        return await self._deliver_due_chat_batch(force=force)

    async def _deliver_due_chat_batch(self, *, force: bool = False) -> bool:
        """从游戏公屏门控刷出 ``[游戏公屏合批]``，在主控态顺手附带最多 1–2 条只读 ``[脑中闪过]`` 并按需唤醒循环。"""
        batch = self._chat_gate.flush_due(force=force)
        if batch is None:
            return False
        batch_texts = list(self._pending_chat_texts)
        batch_players = list(self._pending_chat_players)
        batch_senders = list(self._pending_chat_senders)
        self._pending_chat_texts.clear()
        self._pending_chat_players.clear()
        self._pending_chat_senders.clear()
        if batch_senders:
            self._last_chat_reply_candidates = batch_senders[-4:]

        notice = batch.text
        current_save_id = self._world.save_fields()[0]
        flash = await self._build_passive_flash_notice(
            texts=batch_texts,
            players=batch_players,
            situation=self._current_situation(),
            exclude_texts=self._social_rules.view(current_save_id),
            max_items=2,
        )
        # 跨 await 拉取线索期间可能已退出主控或下播，复核运行态防止向已停止主控队列脏投递
        if not (self._in_lead_mode and self._live_active):
            return False
        if flash:
            notice = f"{notice}\n\n{flash}"

        self._wake_queue.push_notice(notice)
        if batch.should_wake:
            self._reset_lead_idle_state()
            if not self._task_suspended:
                self._wake_event.set()
        return True

    async def _check_place_arrival_flash(self) -> None:
        """主控态读取自身位置后检测是否刚走近记住地标，命中则准备只读 ``[脑中闪过]`` 供下步附尾。"""
        if not (self._in_lead_mode and self._live_active):
            return
        marks = self._near_places.observe(self._world.save_fields()[0], self._current_situation())
        if not marks:
            return
        for mark in marks:
            self._queue_place_mark(mark)
        await self._flush_place_marks()
        if any(mark.kind == "near" for mark in marks):
            await self._prepare_place_arrival_flash(marks)

    async def _prepare_place_arrival_flash(self, marks: Sequence[PlaceMark]) -> None:
        """刚走近记住地标时快速拉取跨场与本场被动线索，写入待附尾槽位（不改写头部固定层）。"""
        near_places = [mark.place for mark in marks if mark.kind == "near" and mark.place]
        if not near_places:
            return
        current_save_id = self._world.save_fields()[0]
        flash = await self._build_passive_flash_notice(
            texts=near_places,
            players=(),
            situation=self._current_situation(),
            arrived_places=near_places,
            exclude_texts=self._social_rules.view(current_save_id),
            max_items=2,
        )
        if not (self._in_lead_mode and self._live_active):
            return
        if flash:
            self._pending_place_flash = flash

    async def _build_passive_flash_notice(
        self,
        *,
        texts: Sequence[str],
        players: Sequence[Tuple[str, str]] = (),
        situation: Optional[GameSituation] = None,
        arrived_places: Sequence[str] = (),
        exclude_texts: Sequence[str] = (),
        max_items: int = 2,
    ) -> str:
        """游戏主控态快速拉取最多 1–2 条被动线索（跨场 + 本场短期语义），整体带短超时保护且不阻塞慢嵌入。"""
        if not (self._in_lead_mode and self._live_active) or max_items <= 0:
            return ""
        clean_texts = [" ".join(str(t or "").split()) for t in texts if str(t or "").strip()]
        clean_arrived_places = [p for raw in arrived_places if (p := " ".join(str(raw or "").split()))]
        clean_excludes = tuple(
            dict.fromkeys(e for raw in (exclude_texts or ()) if (e := " ".join(str(raw or "").split())))
        )
        if not clean_texts and not players and situation is None and not clean_arrived_places:
            return ""

        self._sync_short_term_work_docs()
        timeout_s = self._passive_cue_timeout_ms / 1000.0

        async def _load_cross_session() -> List[str]:
            if self._lead_coordinator is None:
                return []
            fetcher = self._lead_coordinator.fetch_passive_cues
            kwargs: Dict[str, Any] = {
                "game": _GAME,
                "texts": clean_texts,
                "players": players,
                "situation": situation,
                "arrived_places": clean_arrived_places,
                "limit": max_items,
            }
            if clean_excludes:
                # 兼容尚未扩展 exclude_texts 签名的协调器或测试替身：签名支持时才透传去重列表
                try:
                    params = inspect.signature(fetcher).parameters
                    accepts_exclude = "exclude_texts" in params or any(
                        param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
                    )
                except (TypeError, ValueError):
                    accepts_exclude = False
                if accepts_exclude:
                    kwargs["exclude_texts"] = clean_excludes
            return await asyncio.wait_for(fetcher(**kwargs), timeout=timeout_s)

        async def _load_short_term() -> List[str]:
            query_text = "\n".join(clean_texts).strip()
            if not query_text:
                return []
            # 排除近期尾部已见原话、已展示公共规矩及本批触发文本自身，只闪出早先记住的规矩、折叠摘要或更早的游戏公屏；
            # 传 wait_vector_ms=0：命中缓存即时融合余弦，未就绪仅后台预取并毫秒级返回关键词命中，不被慢嵌入取消
            excludes = set(self._chat_gate.recent_human_texts())
            excludes.update(clean_texts)
            excludes.update(clean_excludes)
            hits = await asyncio.wait_for(
                self._short_term_memory.search_entries(
                    query_text,
                    exclude_texts=excludes,
                    limit=max_items,
                    wait_vector_ms=0,
                ),
                timeout=timeout_s,
            )
            now_tick_ms = self._clock_ms()
            return [self._short_term_memory.format_hit_for_flash(hit, now_ms=now_tick_ms) for hit in hits if hit.text]

        cross_res, local_res = await asyncio.gather(_load_cross_session(), _load_short_term(), return_exceptions=True)
        cross_lines: List[str] = []
        if isinstance(cross_res, BaseException):
            if isinstance(cross_res, asyncio.TimeoutError):
                self._logger.debug(f"拉取跨场被动线索超时（{self._passive_cue_timeout_ms}ms），本次跳过")
            else:
                self._logger.warning(f"拉取跨场被动线索异常（本次跳过）: {cross_res}", exc=True)
        else:
            cross_lines = [line.strip() for line in cross_res if str(line or "").strip()]

        local_lines: List[str] = []
        if isinstance(local_res, BaseException):
            if isinstance(local_res, asyncio.TimeoutError):
                self._logger.debug(f"拉取本场短期线索超时（{self._passive_cue_timeout_ms}ms），本次跳过")
            else:
                self._logger.warning(f"拉取本场短期线索异常（本次跳过）: {local_res}", exc=True)
        else:
            local_lines = [line.strip() for line in local_res if str(line or "").strip()]

        # 跨场与本场都命中时优先各留 1 条（总计 ≤ max_items），单路命中时可补满上限，并排除已展示原句与重复项
        picked: List[str] = []
        seen: set[str] = set(clean_excludes)

        def _take(pool: Sequence[str], quota: int) -> None:
            added = 0
            for raw in pool:
                if added >= quota or len(picked) >= max_items:
                    break
                line = " ".join(raw.split())
                if not line or line in seen:
                    continue
                seen.add(line)
                picked.append(line)
                added += 1

        if cross_lines and local_lines and max_items >= 2:
            _take(cross_lines, 1)
            _take(local_lines, 1)
        _take(cross_lines, max_items)
        _take(local_lines, max_items)

        if not picked:
            return ""
        return "\n".join(["[脑中闪过]（只读联想线索，切题时可参考，无需逐条回应）", *(f"- {line}" for line in picked)])

    async def _get_player_alias_index(
        self,
    ) -> Tuple[Dict[str, Tuple[str, ...]], Dict[str, Tuple[str, ...]]]:
        """读取实时游戏公屏用的只读玩家常用称呼索引（短超时 + TTL 缓存，无仓储或异常时平滑退回空表）。"""
        repo = self._game_player_repo
        if repo is None or not hasattr(repo, "list_players"):
            return {}, {}
        now_s = float(self._clock())
        if (
            self._player_alias_cache_at is not None
            and (now_s - self._player_alias_cache_at) < _PLAYER_ALIAS_CACHE_TTL_S
        ):
            return self._player_aliases_by_uuid, self._player_aliases_by_name
        timeout_s = max(0.15, self._passive_cue_timeout_ms / 1000.0)
        try:
            players = await asyncio.wait_for(repo.list_players(game=_GAME, limit=200), timeout=timeout_s)
        except asyncio.TimeoutError:
            self._logger.debug(f"刷新游戏玩家常用称呼缓存超时（{int(timeout_s * 1000)}ms），本次沿用已有缓存")
            return self._player_aliases_by_uuid, self._player_aliases_by_name
        except Exception as exc:  # noqa: BLE001 - 查库异常绝不阻塞实时游戏公屏投递
            self._logger.warning(f"刷新游戏玩家常用称呼缓存失败（回落已有缓存/原名）: {exc}", exc=exc)
            return self._player_aliases_by_uuid, self._player_aliases_by_name
        by_uuid, by_name = build_player_alias_index(players or ())
        self._player_aliases_by_uuid = by_uuid
        self._player_aliases_by_name = by_name
        self._player_alias_cache_at = now_s
        return by_uuid, by_name

    async def _on_game_chat(self, event_name: str, payload: GameChatPayload, source: str) -> None:
        """``game.chat.received`` 回调：
        1. 玩家游戏公屏：主控态经游戏公屏门控（2 秒短合并窗、防刷屏、24 格/2 分钟分级唤醒、远处旁听滑窗）处理，
           并同步收录本场短期记忆；非主控委派态仅活跃任务期间旁听（严格空闲零消耗）；
        2. 系统死亡播报：认出生物名册里的个体并上报主播（不唤醒模型，保持空闲零消耗）；
        3. 非死亡系统提示：在主控态或活跃委派任务期间放行服务器权限/领地/插件等反馈，过滤空白与
           纯进退服噪声并经 15 秒节流合并计数后以 ``[系统提示]`` 入队，空闲时严格零消耗忽略。
        """
        del event_name, source
        if payload.game != "minecraft":
            return
        if payload.kind == "player":
            # 主控态下玩家游戏公屏由游戏 Agent 经游戏公屏门控统一节流、合批并附带被动联想线索
            if self._in_lead_mode:
                if not self._live_active:
                    return
                content = " ".join((payload.content or "").split())
                if not content:
                    return
                # 收到玩家游戏公屏互动属于有效外部引导，重置无引导原地内耗计时
                self._solo_pacing.note_external_interaction()
                sender = (payload.sender or "").strip() or "其他玩家"
                if payload.sender_id and payload.sender_online:
                    # 记下本场游戏公屏交互过的在线玩家 UUID，供尾部权威承诺账本精准按人拉取
                    self._note_active_player_uuid(payload.sender_id)
                # 统一使用 Agent 注入的单调时钟域入库，避免 payload 的 wall-clock 毫秒与单调时钟错位导致时间衰减失效
                self._short_term_memory.record_player_chat(
                    sender,
                    content,
                    private=bool(payload.private),
                    timestamp_ms=self._clock_ms(),
                )
                aliases_by_uuid, aliases_by_name = await self._get_player_alias_index()
                ingest_result = self._chat_gate.ingest(
                    payload,
                    nearby_players=frozenset(self._nearby_players),
                    aliases_by_uuid=aliases_by_uuid,
                    aliases_by_name=aliases_by_name,
                )
                if not ingest_result.accepted:
                    return
                if ingest_result.routed_to == "wake_window":
                    # 私聊正文绝不送往跨场被动检索与外部嵌入服务；仅保留发言者身份供玩家往来卡与同伴窗使用
                    if not payload.private:
                        self._pending_chat_texts.append(content)
                        if ingest_result.due_in_ms != 0:
                            # 2 秒合批窗口期间提前后台非阻塞预取查询向量，到期刷出时 wait_vector_ms=0 可即时融合同义余弦
                            await self._short_term_memory.search_entries(content, limit=1, wait_vector_ms=0)
                    if payload.sender_id and payload.sender_online:
                        player_pair = (_GAME, payload.sender_id)
                        if player_pair not in self._pending_chat_players:
                            self._pending_chat_players.append(player_pair)
                    if sender and sender not in self._pending_chat_senders:
                        self._pending_chat_senders.append(sender)
                    if ingest_result.due_in_ms == 0:
                        await self._deliver_due_chat_batch(force=False)
                    elif ingest_result.should_schedule_flush or self._chat_flush_task is None:
                        self._schedule_chat_flush()
                return
            # 空闲零消耗：没有活跃委派任务时不入队、不唤醒 LLM
            if not self._has_active_delegation_task():
                return
            content = (payload.content or "").strip()
            if not content:
                return
            raw_sender = (payload.sender or "").strip()
            sender = raw_sender or "其他玩家"
            # 统一使用 Agent 注入的单调时钟域入库，保证与近期游戏公屏窗及短期记忆衰减同源
            self._short_term_memory.record_player_chat(
                sender,
                content,
                private=bool(payload.private),
                timestamp_ms=self._clock_ms(),
            )
            aliases_by_uuid, aliases_by_name = await self._get_player_alias_index()
            sender_display = (
                format_chat_sender(
                    raw_sender,
                    sender_id=payload.sender_id,
                    aliases_by_uuid=aliases_by_uuid,
                    aliases_by_name=aliases_by_name,
                )
                if raw_sender
                else sender
            )
            prefix = "[游戏公屏·私聊]" if payload.private else "[游戏公屏]"
            notice = f"{prefix} 玩家 {sender_display}：{content}"
            self._enqueue_chat_notice(
                f"player:{sender}",
                notice,
                wake_if_waiting=self._chat_should_wake_waiting_task(payload, content),
            )
            return
        if payload.kind != "system":
            return

        # 先尝试生物名册死讯识别（死亡翻译键或无键系统播报均参与匹配；命中已登记宠物/女仆/村民仍优先走名册里程碑）
        is_death_key = bool(payload.message_key and payload.message_key.startswith("death."))
        if not payload.message_key or is_death_key:
            victim = next(
                (m for m in payload.mentions if m.name and payload.content.strip().startswith(m.name)),
                None,
            )
            try:
                creature = self._creatures.note_death(
                    payload.content,
                    now_ms(),
                    victim_uuid=victim.id if victim is not None else "",
                    victim_name=victim.name if victim is not None else "",
                )
                if creature is not None:
                    self._logger.info(f"生物名册认出死讯：{creature.label()}（原话：{payload.content}）")
                    await self._save_creatures()
                    await self._emit_game_event("milestone", f"{creature.label()}{creature.death_note}")
                    return
            except Exception as exc:  # noqa: BLE001 - 认不出死讯不影响聊天流本身
                self._logger.warning(f"按名册认死讯失败（原话：{payload.content}）", exc=exc)

        # 服务器系统消息与未命中生物名册的死亡播报（如在线玩家死讯）：
        # 仅在开播且处于游戏主控态或活跃委派任务期间放行并走去重节流，空闲态严格零消耗忽略
        if not (self._live_active and (self._in_lead_mode or not self._task_finished)):
            return
        content = " ".join((payload.content or "").split())
        if not content or _is_system_join_leave_noise(content, payload.message_key):
            return
        detail = " ".join((payload.detail or "").split())
        self._enqueue_system_chat_notice(
            content,
            detail=detail,
            message_key=payload.message_key,
            upstream_suppressed=int(payload.suppressed or 0),
        )

    async def _on_self_chatted(self, event_name: str, payload: GameSelfChattedPayload, source: str) -> None:
        """``game.self.chatted`` 回调：任务中旁听主播替角色发出的游戏公屏话（排除游戏 Agent 自己发的重复）。"""
        del event_name, source
        if payload.game != "minecraft":
            return
        message = (payload.message or "").strip()
        if not message:
            return
        # 排除游戏 Agent 自己经 maicraft:chat 发出的游戏公屏句，避免把刚说过的话重复注回自己上下文
        try:
            self._own_emitted_chats.remove(message)
            try:
                self._recorded_self_chats.remove(message)
            except ValueError:
                pass
            return
        except ValueError:
            pass
        # 若该句已由本 Agent 在 _send_self_chat 阶段记入近期游戏公屏与短期记忆（如主播直发工具 from_streamer=True），
        # 这里消费去重标记后不再重复写入，防止并发玩家聊天穿插时出现两条相同的 [你回过]
        already_recorded = False
        try:
            self._recorded_self_chats.remove(message)
            already_recorded = True
        except ValueError:
            pass
        # 外部通道替角色发出的游戏公屏话：在开播活跃期同步记入双向近期游戏公屏与本场短期记忆（统一使用本 Agent 单调时钟域）
        if not already_recorded and self._live_active and (self._in_lead_mode or not self._task_finished):
            now_tick_ms = self._clock_ms()
            self._chat_gate.record_self_chat(message, now_ms=now_tick_ms)
            self._short_term_memory.record_self_chat(message, timestamp_ms=now_tick_ms)
        # 空闲零消耗：没有活跃委派任务时不入队、不唤醒 LLM
        if not self._has_active_delegation_task():
            return
        notice = f"[游戏公屏·主播替你说] {message}"
        self._enqueue_chat_notice("streamer_self", notice, wake_if_waiting=True)

    async def _read_creatures(self, body: MaicraftReply) -> MaicraftReply:
        """读一次周围并更新名册，返回这次的场景。

        顺序：按 observe(self) 认出所在的世界（认存档；换了世界先换上那个世界的名册）→ 读 observe(scene) →
        名册记下这次看到的 → 变化写回库。认不出世界时不更新名册：分不清这些生物属于哪个世界。
        """
        if body.ok:
            # 读自己的回复同样带着 world：顺手更新一次眼下的存档；是不是旧版 Mod 只看事件页，
            # 这次回复恰好缺 world 键时不把已认出的存档退回不分存档
            await self._sync_world_fields(body.data, from_observation=True)
        await self._bind_creature_world(body)
        scene = await self._call_maicraft(OBSERVE, {"what": "scene"})
        if scene.ok and self._creatures.world_key is not None:
            self._creatures.observe(scene.data, now_ms())
            await self._save_creatures()
        return scene

    async def _bind_creature_world(self, body: MaicraftReply) -> None:
        """认出角色在哪个世界：刚启动或换了世界，就先把旧世界的名册写回，再读回这个世界的。

        世界编号取 observe(self) 的 ``world.id``（与认存档同一口径）。第一次按这个编号读名册前，
        如果 Mod 说这个世界的数据在旧版本里存在另一个编号名下（``world_key`` 与 ``world.id`` 不同），
        先把那个编号名下的名册搬过来（新编号名下已有名册就不搬）。``world`` 为 null（还没认出）
        时不换：分不清这些生物属于哪个世界。旧版 Mod 不报 ``world``：照旧按 ``world_key`` 分，
        也不报时按空串、各世界共用一份。读不到自己时不换。读库失败从空名册开始（只会少认出
        几只，不会改坏库里的记录）。
        """
        if not body.ok:
            return
        legacy_key = str(body.data.get("world_key") or "")
        if "world" in body.data:
            ref = world_ref_of(body.data.get("world"))
            if ref is None:
                return
            world_key = ref.id
        else:
            world_key = legacy_key
        if world_key == self._creatures.world_key:
            return
        await self._save_creatures()
        if world_key != legacy_key:
            await self._adopt_old_creatures(legacy_key, world_key)
        records: List[Any] = []
        if self._creature_repo is not None:
            try:
                records = await self._creature_repo.list_creatures(game=_GAME, world_key=world_key)
            except Exception as exc:  # noqa: BLE001 - 读不到名册不影响看一眼本身
                self._logger.warning(f"读生物名册失败（世界 {world_key or '未报编号'}），从空名册开始", exc=exc)
        self._creatures.load(world_key, [creature_from_record(record) for record in records])
        self._logger.info(f"生物名册换到世界 {world_key or '未报编号'}：读回 {len(records)} 只")

    async def _adopt_old_creatures(self, legacy_key: str, world_key: str) -> None:
        """旧版本按另一个编号存的这个世界的名册，搬到世界编号名下；搬不动只记日志，从现有记录读。"""
        if self._creature_repo is None or not legacy_key:
            return
        try:
            moved = await self._creature_repo.move_world(game=_GAME, from_key=legacy_key, to_key=world_key)
        except Exception as exc:  # noqa: BLE001 - 搬不动不影响看一眼，旧行留在原处下次再搬
            self._logger.warning(f"生物名册从旧编号搬到世界编号失败（{legacy_key} → {world_key}）", exc=exc)
            return
        if moved:
            self._logger.info(f"生物名册从旧编号搬到世界编号：{moved} 只（{legacy_key} → {world_key}）")

    async def _save_creatures(self) -> None:
        """把名册上次写回之后的变化写进库；没装存储或还没认出世界时只留在内存里。"""
        world_key = self._creatures.world_key
        if self._creature_repo is None or world_key is None:
            return
        changed, removed = self._creatures.take_changes()
        if not changed and not removed:
            return
        try:
            await self._creature_repo.save_creatures(
                game=_GAME,
                world_key=world_key,
                creatures=[creature_record(creature) for creature in changed],
                removed_keys=removed,
            )
        except Exception as exc:  # noqa: BLE001 - 写不进库时名册仍在内存里可用
            self._logger.warning(f"生物名册写回失败（{len(changed)} 只有变化，{len(removed)} 只移出）", exc=exc)

    def _glance_work(self) -> Dict[str, Any]:
        """身体手头的工作，写成主播自己的口吻：读这份结果的就是主播本人。"""
        if self._body_fault:
            state = self._body_fault
        elif self._in_lead_mode:
            state = "自主游玩中"
        elif self._task_suspended:
            state = "卡住了，正等我拿主意"
        elif not self._task_finished:
            state = "正在做手上的事"
        else:
            state = "空闲"
        work: Dict[str, Any] = {"state": state, "todo": self._mc_state.todo_doc()["todos"]}
        if self._body_fault == _FAULT_FATAL_MODEL:
            work["fatal_fault"] = True
        goals = [
            {key: note[key] for key in ("ability", "purpose", "state", "doing") if key in note}
            for note in self._goal_ledger.all_notes_sorted()
        ]
        if goals:
            work["goals"] = goals
        return work

    # ==================================================================
    # 上报
    # ==================================================================

    def _set_open_question(self, question: str) -> None:
        """换上（或清掉）在等主播回答的问题：挂回等定夺的次数跟着清零，新问题重新算。"""
        self._open_question = question
        self._open_question_reholds = 0

    def _only_waiting_for_answer(self) -> bool:
        """同一个问题没人答、已挂回等定夺满上限：这时计时到点不再续原任务，只等主播回答。"""
        return (
            self._task_suspended
            and bool(self._open_question)
            and self._open_question_reholds >= MAX_REHOLDS_PER_QUESTION
        )

    async def _suspend_with_report(self, reason: str) -> None:
        """角色已停止自动行动：主动上报待定夺，并保留原委派。"""
        self._task_suspended = True
        self._set_open_question(reason)
        self._delegations.hold(reason)
        await self._emit_report("escalation", reason)

    async def _handle_report(self, kind: str, content: str, scene: str) -> Optional[str]:
        """minecraft_report：交付门禁通过后发射 game.report。返回拒绝原因；None = 受理。"""
        if self._in_lead_mode:
            # 主控态下已隐藏 minecraft_report，若模型编名直调在此兜底拒收并引导改用 framework_commentary
            return (
                "当前处于游戏自主主控态，无需使用 minecraft_report 交付或请示；"
                "要把值得分享的现场进展或转折告诉观众，请调用 framework_commentary。"
            )
        if self._interaction_only:
            return (
                "这一轮只是回应别的玩家冲你做的动作，不是一件要交付的活：不交付也不上报，主播那边已经知道了；"
                "回完动作就结束这一轮（不调工具），要说话用 chat"
            )
        running = list(self._goals.tracked_ids())
        if kind == "delivery" and running:
            return (
                f"还有 {len(running)} 个目标在跑（{', '.join(str(goal_id) for goal_id in running)}），不能交付——"
                "等它们结束、取消它们，或改用 escalation 说明情况"
            )
        if kind == "delivery" and self._unfinished_todos():
            return "仍有未完成待办，不能交付；继续推进，确实受阻时使用 escalation"
        await self._emit_report(kind, content, scene=scene)
        self._task_reported = True
        self._task_finished = kind == "delivery"
        self._task_suspended = kind == "escalation"
        if kind == "delivery":
            # 交付了：卡住时问过的问题与本单遗留计时器随这件事一起了结
            self._set_open_question("")
            self._wait_progress.clear_timers()
            self._delegations.finish("succeeded", summary=f"{kind}: {content}")
        else:
            # 报卡住：这次问的就是在等主播回答的问题（叫醒后遇到新卡点再报，就换成新的问题）
            self._set_open_question(f"{kind}: {content}")
            self._delegations.hold(self._open_question)
        return None

    # ==================================================================
    # 系统提示词
    # ==================================================================

    def _system_message(self) -> Dict[str, Any]:
        """任务历史开头的系统消息；附技能目录时带计量标注，上下文面板据此把它记入技能段。"""
        catalog = self._skill_support.catalog_section()
        message: Dict[str, Any] = {"role": "system", "content": self._system_prompt() + self._fold_guide() + catalog}
        if catalog:
            message["context_parts"] = [{"section": SECTION_SKILLS, "name": "技能目录", "text": catalog}]
        return message

    def _fold_guide(self) -> str:
        """开了后台折叠时系统提示词附上的说明：消息编号、折叠块与取回工具；模板不可用时用内建短说明。"""
        if not self._fold_enabled:
            return ""
        if self._prompt is not None:
            try:
                return "\n\n" + self._prompt.render("amaidesu_minecraft_context_fold")
            except Exception as exc:  # noqa: BLE001 - 渲染失败降级内建短说明
                self._logger.warning(f"折叠说明提示词渲染失败，降级内建: {type(exc).__name__}: {exc}")
        return "\n\n" + FOLD_GUIDE_FALLBACK

    def _system_prompt(self) -> str:
        """系统提示词：渲染 prompt_manager 模板（无则用内建兜底）；游戏主控态附加自主领航段。"""
        base_prompt = ""
        if self._prompt is not None:
            try:
                base_prompt = self._prompt.render("amaidesu_minecraft_agent")
            except Exception as exc:  # noqa: BLE001 - 渲染失败降级内建
                self._logger.warning(f"MinecraftAgent 提示词渲染失败，降级内建: {type(exc).__name__}: {exc}")
        if not base_prompt:
            # 模板不可用时仍要守住的底线：工具怎么用、什么才算交付、卡住怎么办、不走捷径。
            base_prompt = (
                "你是 Minecraft 世界中的 AI 玩家，用工具玩 Minecraft。"
                "maicraft_observe 看自己与周围，maicraft_lookup 查能力，maicraft_execute 下达目标，"
                "maicraft_goal 查看、回答、暂停、继续或取消目标。身体同一时间只做一件事（body_language 和游戏公屏说话的 chat 是插一下，不替换手上的目标）；需要动手的目标在后台推进，"
                "宿主会在它结束、提问或被暂停时通知你；没有可做的事就结束这一轮（不调工具），等通知。"
                "复杂任务用 minecraft_todo 维护阶段。本次目标要的结果真的达成才交付，用 minecraft_report(kind=delivery)；"
                "拿别的顶替或只做一半不算，附带原话与本次目标冲突时听本次目标。"
                "卡住时读清失败原因、对症改一处、再换实质不同的办法；至少试过两种办法再用 "
                "minecraft_report(kind=escalation) 上报，写清试过什么，然后停止。"
                "像生存玩家一样玩：不用 /tp、/give 这类管理员命令，也不用创造模式专属的物品和方块走捷径。"
            )
        if self._in_lead_mode:
            return base_prompt + LEAD_MODE_PROMPT_SECTION
        return base_prompt

    # ==================================================================
    # 事件上报（GamePayload(game="minecraft")）
    # ==================================================================

    def _take_self_chats(self, run: GoalRun, *, extra_attempts: Optional[Sequence[Any]] = None) -> List[str]:
        """从已结束的目标提取本方实际发出的普通游戏公屏句列表（兼容直接 chat 与 sequence 内嵌 chat，按 goal_id 去重）。"""
        if not run.finished:
            return []
        short = _ability_short_name(run.ability)
        if short == "chat":
            message = self._self_chats.take(run)
            return [message] if message else []
        if short != "sequence":
            return []
        if run.goal_id in self._seen_sequence_chat_goals:
            return []
        # 同步回执里若 attempts 被折叠进 folded，暂不提前标已处理，留给异步 _emit_self_chat 翻页取回后再记账
        if extra_attempts is None and _has_folded_attempts(run.result):
            return []
        messages = _extract_sequence_self_chats(run, extra_attempts=extra_attempts)
        self._seen_sequence_chat_goals[run.goal_id] = None
        while len(self._seen_sequence_chat_goals) > _MAX_ANNOUNCED_SEQUENCE_CHATS:
            self._seen_sequence_chat_goals.pop(next(iter(self._seen_sequence_chat_goals)))
        return messages

    async def _read_folded_attempts(self, goal_id: int) -> List[Any]:
        """当 sequence 结束结果的 ``attempts`` 因超长被折叠进 ``result.folded`` 时，按路径翻页读回全部尝试记录。"""
        collected: List[Any] = []
        offset = 0
        for _ in range(_MAX_FOLDED_ATTEMPTS_PAGES):
            reply = await self._call_maicraft(
                GOAL,
                {"operation": "get", "goal_id": goal_id, "path": "/attempts", "offset": offset},
            )
            if not reply.ok:
                self._logger.warning(
                    f"读取 sequence 目标 {goal_id} 被折叠的 /attempts 失败：{reply.error_code} {reply.error_message}"
                )
                break
            value = reply.data.get("value")
            if isinstance(value, list):
                collected.extend(value)
            next_offset = reply.data.get("next_offset")
            if not isinstance(next_offset, int) or isinstance(next_offset, bool) or next_offset <= offset:
                break
            offset = next_offset
        return collected

    async def _emit_self_chat(self, run: GoalRun) -> None:
        """游戏公屏说话目标（含 sequence 内嵌 chat 步骤）结束且已交出：逐条记账并广播给存储、对话窗与主播时间线。"""
        extra_attempts: Optional[List[Any]] = None
        if (
            run.finished
            and _ability_short_name(run.ability) == "sequence"
            and run.goal_id not in self._seen_sequence_chat_goals
            and _has_folded_attempts(run.result)
        ):
            extra_attempts = await self._read_folded_attempts(run.goal_id)
        for message in self._take_self_chats(run, extra_attempts=extra_attempts):
            await self._send_self_chat(message)

    def _queue_self_chats_from_reply(self, run: GoalRun) -> None:
        """在同步回复吸收阶段收集已结束目标的公屏发言；若 sequence 的 /attempts 被折叠，排队留待异步读回。"""
        if (
            run.finished
            and _ability_short_name(run.ability) == "sequence"
            and run.goal_id not in self._seen_sequence_chat_goals
            and _has_folded_attempts(run.result)
        ):
            self._pending_folded_self_chat_runs.append(run)
            return
        for message in self._take_self_chats(run):
            self._pending_self_chats.append(message)

    async def _flush_self_chats(self) -> None:
        """把回复记账时排下的游戏公屏说话发出去（含需异步读回折叠 /attempts 的已结束 sequence）。"""
        while self._pending_folded_self_chat_runs:
            await self._emit_self_chat(self._pending_folded_self_chat_runs.pop(0))
        while self._pending_self_chats:
            await self._send_self_chat(self._pending_self_chats.pop(0))

    async def _send_self_chat(self, message: str, *, from_streamer: bool = False) -> None:
        # 纯游戏公屏回话类的补充指令在原话发出后即已完成，从固定层摘掉免得一直占在指令清单里
        self._task_instructions[:] = prune_sent_chat_supplements(self._task_instructions, message)
        text = message.strip()
        # 己方游戏公屏发出一律同步写入近期双向对话窗与本场短期记忆，避免后续折叠或状态刷新时忘掉自己回过话；
        # 记入 _recorded_self_chats 供 _on_self_chatted 判重，无论是否来自主播直发都不会在回调里二次写入；
        # 游戏 Agent 自己经 maicraft:chat 发出时额外记入 _own_emitted_chats，供 _on_self_chatted 过滤回声防自唤醒。
        if text:
            now_tick_ms = self._clock_ms()
            self._chat_gate.record_self_chat(text, now_ms=now_tick_ms)
            self._short_term_memory.record_self_chat(text, timestamp_ms=now_tick_ms)
            if from_streamer:
                # 主播经 minecraft_chat_send 直发游戏公屏不走 _handle_maicraft_tool_call，在此同步刷亮互动同伴窗
                self._note_chat_partners_for_messages((text,))
            if self._event_bus is not None:
                self._recorded_self_chats.append(text)
        if text and not from_streamer:
            self._own_emitted_chats.append(text)
        if self._event_bus is None:
            return
        save_id, save_name = self._world.save_fields()
        await self.emit_event(
            CoreEvents.GAME_SELF_CHATTED,
            GameSelfChattedPayload(game="minecraft", message=message, save_id=save_id, save_name=save_name),
        )

    async def _send_streamer_chat(self, text: str) -> Dict[str, Any]:
        """minecraft_chat_send 的执行器：主播直发游戏公屏，不经本 Agent 的 ReAct 决策循环。

        与她自己说话共用同一条执行路径（``maicraft_execute`` 的 chat 能力，只动手脚、
        大脑不醒）与同一落库口径：确认交出去后发 GAME_SELF_CHATTED，存储记进
        游戏公屏（direction=streamer），主播下一轮上下文看得到自己说过什么。
        游戏侧没有回报交出去（没结束、被取消、打成了对某人的私聊）一律报错误，
        不当作已发送；以 ``/`` 开头是游戏命令，这个工具只发文本，直接拒绝。

        ``execute`` 是下达即回（返回时目标多半还在逐字打字），这里用事件流按目标编号
        长轮询等它结束，再按结束时的结果判断那句话交出去没有——不等就判，刚下达的
        目标永远不满足"已结束"，会把发出去的话误报成失败、招来同一句话的重发。
        """
        message = text.strip()
        if not message:
            return {"success": False, "error": "chat_send 需要 text 字符串"}
        if message.startswith("/"):
            return {"success": False, "error": "chat_send 只发游戏公屏文本，不执行游戏命令"}
        reply = await self._call_maicraft(EXECUTE, {"goal": {"ability": "chat", "parameters": {"message": message}}})
        if not reply.ok:
            return {"success": False, "error": f"游戏没有受理发送：{reply.error_message}"}
        run = goal_run_of(reply.data)
        if run is None:
            return {"success": False, "error": "发送未确认：游戏没有返回目标编号"}
        if not run.finished:
            # 逐字打字目标仍在运行：经事件流按编号长轮询等其结束再核对提交结果；当场结束则无需轮询
            run = await self._await_goal_finished(run.goal_id)
        if run is None:
            # 确认窗内没等到结束不等于没发出去（提交可能在收场后才落地）；如实说不确定，
            # 让发起方决定要不要再发——赌"没发出去"自动重发会造出游戏公屏重复句。
            return {"success": False, "error": "发送未确认：等待期内游戏没有回报这句话的结果"}
        details = (run.result or {}).get("details") if isinstance(run.result, dict) else None
        submitted = isinstance(details, dict) and details.get("submitted") is True and "to" not in details
        if not submitted:
            return {"success": False, "error": "发送未确认：游戏侧没有回报这句话已交出去"}
        await self._send_self_chat(message, from_streamer=True)
        return {"success": True, "message": message}

    async def _await_goal_finished(self, goal_id: int, wait_ms: int = _CHAT_CONFIRM_WAIT_MS) -> Optional[GoalRun]:
        """等一个刚下达的目标结束：事件流按编号过滤长轮询，超时前查一次目标本体兜底。

        每页事件只认这个编号的 finished，见到就查目标拿完整结果（事件行只有状态，
        结果细节在目标里）。事件可能被挤出最近一页（首次读取只给最近几条），超时前
        无论等到没有都查一次目标本体——已结束时它就是结果，没结束才按超时收场。
        等待期挂起、Mod 断连都按超时同款收场——发送判定交回调用方。
        """
        deadline = self._clock() + wait_ms / 1000  # 时钟是秒，等待参数是毫秒
        after_cursor = 0
        while self._clock() < deadline:
            # Mod 侧 wait_ms 校验只收整数，时钟是浮点秒，换算后必须取整否则长轮询每次被拒
            remaining_ms = int(max(deadline - self._clock(), 0) * 1000)
            reply = await self._call_maicraft(
                EVENTS, {"topic": "self", "goal_id": goal_id, "after_cursor": after_cursor, "wait_ms": remaining_ms}
            )
            if not reply.ok:
                break
            page = events_page_of(reply.data)
            if page is None:
                break
            after_cursor = page.cursor
            if any(
                str(event.get("kind") or "") == "finished" and event.get("goal_id") == goal_id for event in page.events
            ):
                break
        final = await self._call_maicraft(GOAL, {"operation": "get", "goal_id": goal_id})
        if final.ok:
            run = goal_run_of(final.data)
            if run is not None and run.finished:
                return run
        return None

    async def _emit_spar_interaction(self, run: GoalRun) -> None:
        """切磋收手：按结果里 Mod 认出的对手（旧版 Mod 退回下令时点的名字）发一条玩家互动，只给存储记账，主播不订阅。"""
        named = self._spar_opponents.pop(run.goal_id)
        if self._event_bus is None:
            return
        save_id, save_name = self._world.save_fields()
        # 收手 -> 认对手（结果里的 UUID 优先）-> 记谁赢、各打中几下；按观察编号点的对手也靠结果认出
        interaction = spar_interaction(
            run, named, save_id=save_id, save_name=save_name, online_mode=self._world.online_mode
        )
        if interaction is not None:
            await self.emit_event(CoreEvents.GAME_PLAYER_INTERACTED, interaction)

    async def _emit_game_event(
        self,
        event_type: Literal["milestone", "report", "attention_required", "error", "suspend_no_progress"],
        message: str,
        *,
        scene: str = "",
        report_kind: Optional[Literal["delivery", "escalation", "undelivered"]] = None,
        already_resolved: bool = False,
        include_body_events: bool = True,
        delegation_ids: Tuple[str, ...] = (),
    ) -> None:
        """emit game.* 事件；叙事面事件带上本批任务期间的身体事件，主播据此讲"做着做着遇到了什么"。

        ``include_body_events`` 为假时不带（叫停回执只讲叫停的结果，带上会让她把路上的事再讲一遍）。
        """
        if self._event_bus is None:
            return
        body_events: List[Dict[str, Any]] = []
        if include_body_events and event_type in ("report", "attention_required"):
            body_events = [dict(item) for item in self._batch_body_events]
        # 事件发生时所在的存档由本 Agent 自己填（旧版 Mod 与不明时为空串）
        save_id, save_name = self._world.save_fields()
        payload = GamePayload(
            game="minecraft",
            event_type=event_type,
            message=message,
            scene=scene,
            save_id=save_id,
            save_name=save_name,
            report_kind=report_kind,
            already_resolved=already_resolved,
            body_events=body_events,
            delegation_ids=list(delegation_ids),
        )
        if event_type == "report":
            self._mc_state.add_report(report_kind or "", message, scene)
            await self.emit_event(CoreEvents.GAME_REPORT, payload)
        elif event_type == "attention_required":
            await self.emit_event(CoreEvents.GAME_ATTENTION_REQUIRED, payload)
        elif event_type == "milestone":
            await self.emit_event(CoreEvents.GAME_MILESTONE, payload)
        elif event_type == "no_progress":
            await self.emit_event(CoreEvents.GAME_SUSPEND_NO_PROGRESS, payload)
        else:
            await self.emit_event(CoreEvents.GAME_ERROR, payload)

    async def _emit_report(
        self, kind: Literal["delivery", "escalation", "undelivered"], message: str, *, scene: str = ""
    ) -> None:
        # 上报带上这一批在做的委派任务号：主播侧按它对上手头那件，对不上的不改写
        await self._emit_game_event(
            "report", message, scene=scene, report_kind=kind, delegation_ids=self._delegations.finished_ids
        )

    async def emit_attention_required(self, message: str, *, scene: str = "") -> None:
        await self._emit_game_event("attention_required", message, scene=scene)

    async def emit_error(self, message: str, *, scene: str = "") -> None:
        await self._emit_game_event("error", message, scene=scene)

    async def _emit_commentary_guard_rejected(self, rejection: GuardRejection, *, round_id: str = "") -> None:
        """发布解说前提守卫拒回观测事件（纯复盘统计旁路，失败仅记告警不阻断推理循环）。"""
        if self._event_bus is None:
            return
        payload = GameCommentaryRejectedPayload(
            game="minecraft",
            condition=rejection.condition,
            blocking_goal_ids=list(rejection.blocking_goal_ids),
            window_ms=rejection.window_ms,
            reason=rejection.message,
            round_id=round_id,
        )
        try:
            await self.emit_event(CoreEvents.GAME_COMMENTARY_REJECTED, payload)
        except Exception as exc:  # noqa: BLE001 - 观测旁路失败不影响主循环
            self._logger.warning(
                f"发布 {CoreEvents.GAME_COMMENTARY_REJECTED} 事件失败"
                f"（condition={rejection.condition}, goals={list(rejection.blocking_goal_ids)}）: {exc}",
                exc=True,
            )

    # ==================================================================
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
            "task_finished": self._task_finished,
            "task_suspended": self._task_suspended,
            "task_instructions": list(self._task_instructions),
            "body_fault": self._body_fault,
            "batch_body_events": [dict(record) for record in self._batch_body_events],
            # 节流攒着、还没交给模型的互动通知条数
            "held_interactions": self._interaction_throttle.held_count(),
            "standing": self._wait_progress.standing,
            "stalled_seconds": self._wait_progress.stalled_seconds(),
            "stall_limit_seconds": self._wait_progress.current_limit_s,
        }

    @property
    def paused(self) -> bool:
        return self._state == AgentState.PAUSED
