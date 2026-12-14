"""线索推送各模块共享的数据类型、常量与纯判定助手。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from src.modules.logging import get_logger
from src.modules.storage.models.memory import NewCueLogEntry
from src.modules.storage.privacy import player_forget_kind
from src.modules.types.game_save import GameSave

from .passive import SOURCE_DANMAKU, SOURCE_PLAYER, ItemKey, intent_content_tokens, score_intent_keyword_match
from .render import render_archive_number, render_commitment_number
from .saves import SavePlace, place_of
from .textmatch import normalize

if TYPE_CHECKING:
    from src.modules.storage.models.memory import ArchiveLine, Commitment
    from src.modules.storage.privacy import PrivacyService

logger = get_logger("MemoryCueProvider")

# 一批最多推几条线索、同一条线索每场最多推几次（只由她自己台词触发的必须来自两场以前且每场只推一次）
MAX_CARDS_PER_BATCH = 2
MAX_PUSHES_PER_CARD = 2
MAX_SELF_PUSHES_PER_CARD = 1
# 同一条线索两次推送的最小间隔
PUSH_COOLDOWN_MS = 10 * 60 * 1000
# 老观众在场一行的门槛：本场之前来过至少三场正式场
MIN_SESSIONS_FOR_PRESENCE = 3
# 截断带省略号的排除规矩前缀最小长度与类别前缀长度上限（防止极短前缀误杀无关事实）
_EXCLUDED_TRUNCATED_PREFIX_MIN_CHARS = 12
_EXCLUDED_CATEGORY_PREFIX_MAX_CHARS = 12

# [脑中闪过] 补充中文口语虚词与高频副词表：在意图关键词提取、FTS 检索与规则词过滤前剥离，
# 防止"主要是""直接""根本没"等高频副词或连接虚词跨句拼出伪重合误命中无关归档条目
_INTENT_EXTRA_STOP_PHRASES: Tuple[str, ...] = tuple(
    sorted(
        {
            "主要是",
            "主要",
            "直接",
            "根本没",
            "根本不",
            "根本",
            "压根没",
            "压根不",
            "压根",
            "完全没",
            "完全不",
            "完全",
            "几乎没",
            "从来没",
            "从来不",
            "从来",
            "一直没",
            "一直不",
            "反正",
            "毕竟",
            "基本上",
            "基本",
            "干脆",
            "索性",
            "特意",
            "专门",
            "特地",
            "故意",
            "居然",
            "竟然",
            "简直",
            "显然",
            "明显",
            "肯定",
            "绝对",
            "的确",
            "确实",
            "实在",
            "稍微",
            "略微",
            "有点",
            "有些",
            "尤其",
            "格外",
            "赶紧",
            "赶快",
            "顿时",
            "突然",
            "忽然",
            "慢慢",
            "渐渐",
            "逐步",
            "逐渐",
            "反复",
            "重新",
            "再次",
            "依然",
            "仍然",
            "照样",
            "照旧",
            "反而",
            "不如",
            "宁可",
            "哪怕",
            "即使",
            "就算",
            "既然",
            "除非",
            "只要",
            "只有",
            "无论",
            "尽管",
            "否则",
            "不然",
            "因此",
            "于是",
            "从而",
            "另外",
            "此外",
            "同时",
            "至少",
            "至多",
            "最多",
            "最少",
            "几乎",
            "差点",
            "暂时",
            "暂且",
            "临时",
            "早就",
            "早已",
            "最近",
            "近期",
            "眼下",
            "当下",
            "回头",
            "总算",
            "结果",
            "最后",
            "最终",
            "首先",
            "其次",
            "随后",
            "实际上",
            "事实上",
            "说白了",
            "说实话",
            "老实说",
            "总之",
            "简单来说",
            "感觉",
            "觉得",
            "以为",
            "似乎",
            "看起来",
            "看上去",
            "听起来",
            "显得",
            "罢了",
            "而已",
            "之类的",
            "什么的",
            "之类",
            "这样",
            "那样",
            "这么",
            "那么",
            "如此",
            "这种",
            "那种",
            "各种",
            "各类",
            "各种各样",
            "只是",
            "只不过",
            "不仅",
            "不只是",
            "不仅仅是",
            "算不上",
            "大概是",
            "应该是",
            "可能是",
            "好像是",
            "一般",
            "普通",
            "正常",
            "大约",
            "大致",
            "左右",
        },
        key=len,
        reverse=True,
    )
)
_INTENT_EXTRA_STOP_PHRASES_RE = re.compile("|".join(re.escape(phrase) for phrase in _INTENT_EXTRA_STOP_PHRASES))


@dataclass(frozen=True)
class MemoryCues:
    """一批的线索结果：拼好的参考段文本 + 本批出现的承诺与档案行编号（供点名校验）+ 老观众弹幕熟悉度映射。"""

    text: str = ""
    commitment_ids: Tuple[int, ...] = ()
    card_count: int = 0
    # 线索编号 → 对方称呼（对某位观众的承诺线索才有；回复器档要拿它说"答应过谁"）
    labels: Dict[int, str] = field(default_factory=dict)
    archive_ids: Tuple[int, ...] = ()
    # 本批由观众弹幕或玩家开口推上来的档案行：本场提过的旧事有人提到了，再点名不退回
    asked_archive_ids: Tuple[int, ...] = ()
    # 本批非遗忘观众弹幕 message_id → 熟悉度档位（"close" / "regular"；"none" 不写入）
    familiarity_by_message_id: Mapping[str, str] = field(default_factory=dict)


@dataclass
class _Sender:
    """本批发言人解析出的观众信息（解析不到观众时 viewer_id 为空）。"""

    external_id: str = ""
    id_kind: str = "account"
    user_name: str = ""
    content: str = ""
    message_id: str = ""
    message_type: str = ""
    platform: str = ""
    viewer_id: Optional[int] = None
    primary_viewer_id: Optional[int] = None
    cluster_viewer_ids: Tuple[int, ...] = ()
    forget_requested_at_ms: Optional[int] = None
    # 外部 ID 在不记录名单里：发过"忘了我"（建没建过档都算），或观众行已按要求删掉
    forget_listed: bool = False
    sessions_count: int = 0
    earlier_sessions: Optional[int] = None
    last_session_id: Optional[int] = None
    prev_seen_ms: Optional[int] = None
    familiarity_tier: str = "none"
    former_names: Tuple[str, ...] = ()
    message_ids: List[str] = field(default_factory=list)


def _forgetting(sender: _Sender) -> bool:
    """发过"忘了我"的观众：观众行上有待删标记，或外部 ID 在不记录名单里。"""
    return sender.forget_requested_at_ms is not None or sender.forget_listed


@dataclass
class _Card:
    """这一批推出去的一条线索：正文、条目、类别，以及写进线索推送记录的来源与分数。"""

    key: ItemKey
    text: str
    kind: str
    sources: Tuple[str, ...] = ()
    detail: Dict[str, Any] = field(default_factory=dict)
    self_triggered: bool = False


@dataclass
class _Round:
    """一批线索的判定材料与结果：用过的、记忆摘要里列着的条目，眼下的存档，推了哪些、没推哪些。"""

    used: Set[int]
    used_archive: Set[int]
    brief_commitments: Set[int]
    brief_archive: Set[int]
    saves: Mapping[str, GameSave]
    previous_session_id: Optional[int]
    recent_session_ids: Tuple[int, ...] = ()
    earliest_recent_ms: int = 0
    self_trigger_cutoff_ms: Optional[int] = None
    commitment_progress: Dict[int, str] = field(default_factory=dict)
    closed_commitments: Tuple[Any, ...] = ()
    closed_commitment_ids: Set[int] = field(default_factory=set)
    superseded_archive_ids: Set[int] = field(default_factory=set)
    cards: List[_Card] = field(default_factory=list)
    probes: List[NewCueLogEntry] = field(default_factory=list)
    carded_viewers: Set[int] = field(default_factory=set)
    skipped: List[str] = field(default_factory=list)
    max_cards: int = MAX_CARDS_PER_BATCH

    @property
    def full(self) -> bool:
        return len(self.cards) >= self.max_cards

    def ids(self, kind: str) -> Tuple[int, ...]:
        return tuple(int(card.key[1]) for card in self.cards if card.key[0] == kind)

    def asked_ids(self, kind: str) -> Tuple[int, ...]:
        """本批由观众弹幕或游戏玩家开口推上来的线索指向的条目：有人提到了，本场提过也可以再接。"""
        return tuple(
            int(card.key[1])
            for card in self.cards
            if card.key[0] == kind and {SOURCE_DANMAKU, SOURCE_PLAYER}.intersection(card.sources)
        )

    def commitment_ids(self) -> Tuple[int, ...]:
        """本批能点名的承诺编号：承诺线索的，加玩家线索尾写着的答应过他的事（线索上印着约#N，她点了要认）。"""
        ids = list(self.ids("commitment"))
        for card in self.cards:
            if card.kind == "player":
                ids.extend(int(item) for item in card.detail.get("commitment_ids", ()))
        return tuple(dict.fromkeys(ids))


def _label(key: ItemKey) -> str:
    """日志里认条目用的写法：约#7 / 档#41 / 事实#5 / 老观众#3 / 玩家#2 / 老梗「倒立洗头」。"""
    kind, value = key
    if kind == "commitment":
        return render_commitment_number(int(value))
    if kind == "archive":
        return render_archive_number(int(value))
    if kind == "social_fact":
        return f"事实#{int(value)}"
    if kind == "viewer_familiar":
        # 只记观众编号，不写昵称（日志与记忆线索记录同口径）
        return f"老观众#{int(value)}"
    if kind == "player":
        # 只记玩家编号，不写名字（日志与记忆线索记录同口径）
        return f"玩家#{int(value)}"
    if kind == "cross_channel":
        # 只记统一人物主键，不写跨端昵称与外部账号
        return f"跨端熟人#{int(value)}"
    return f"老梗「{value}」"


def _strip_intent_stop_phrases(text: str) -> str:
    """在意图关键词提取与匹配前剥离高频口语虚词/副词（如「主要是」「直接」「根本没」）。"""
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""
    return " ".join(_INTENT_EXTRA_STOP_PHRASES_RE.sub(" ", cleaned).split())


def _score_intent_match(query: str, document: str) -> Tuple[float, Tuple[str, ...]]:
    """剥离高频虚词/副词后计算意图关键词重合得分，防止纯虚词命中无关归档与社交事实。"""
    cleaned_query = _strip_intent_stop_phrases(query)
    cleaned_doc = _strip_intent_stop_phrases(document)
    if not cleaned_query or not cleaned_doc:
        return 0.0, ()
    return score_intent_keyword_match(cleaned_query, cleaned_doc)


def _archive_linked_to_closed_commitment(line: "ArchiveLine", commitment: "Commitment") -> bool:
    """判断一条档案行是否对应已结案/作废承诺的过时记录，防止借地标名或关键词返祖推送。

    触发条件：线索推送评估档案行候选且存在 ``status != 'open'`` 的已结案承诺时调用；
    执行顺序：核对同游戏同存档 -> 核对同句发言证据编号 -> 核对标题/引文直接包含
    -> 剥离地标名与虚词后核对核心实词高度重合（不因仅共享地标名误伤独立的正常往事记忆）。
    """
    if getattr(commitment, "status", "open") == "open":
        return False
    c_game = (getattr(commitment, "game", None) or "").strip()
    l_game = (getattr(line, "game", None) or "").strip()
    if c_game and l_game and c_game != l_game:
        return False
    c_save = (getattr(commitment, "save_id", "") or "").strip()
    l_save = (getattr(line, "save_id", "") or "").strip()
    if c_save and l_save and c_save != l_save:
        return False
    # 证据 1：来自同一句主播台词（evidence_chat_id 相同）
    c_chat_id = getattr(commitment, "evidence_chat_id", None)
    l_chat_id = getattr(line, "evidence_chat_id", None)
    if c_chat_id is not None and l_chat_id is not None and int(c_chat_id) == int(l_chat_id):
        return True
    # 证据 2：已结案承诺的动作标题或逐字引文直接包含在档案行标题/引文中
    c_what_raw = str(getattr(commitment, "what", "") or "")
    l_text_raw = str(getattr(line, "text", "") or "")
    c_what_norm = normalize(c_what_raw)
    l_text_norm = normalize(l_text_raw)
    if len(c_what_norm) >= 4 and c_what_norm in l_text_norm:
        return True
    c_quote_norm = normalize(str(getattr(commitment, "quote", "") or ""))
    l_quote_norm = normalize(str(getattr(line, "quote", "") or ""))
    if len(c_quote_norm) >= 6 and l_quote_norm and (c_quote_norm in l_quote_norm or l_quote_norm in c_quote_norm):
        return True
    # 证据 3：剥离地标名与虚词后，承诺核心实词几乎全部落在档案行标题中（防仅凭地标名误伤独立往事）
    place = (getattr(line, "place", "") or "").strip()
    shared_place = bool(place and place in c_what_raw)
    c_what_body = c_what_raw.replace(place, " ") if place else c_what_raw
    l_text_body = l_text_raw.replace(place, " ") if place else l_text_raw
    c_tokens = intent_content_tokens(_strip_intent_stop_phrases(c_what_body))
    if not c_tokens:
        return False
    l_tokens = set(intent_content_tokens(_strip_intent_stop_phrases(l_text_body)))
    if not l_tokens:
        return False
    matched = [token for token in c_tokens if token in l_tokens]
    if len(c_tokens) == 1:
        if not shared_place:
            return False
        score, _ = _score_intent_match(c_what_body, l_text_body)
        return score >= 1.0 and len(matched) == 1
    return len(matched) >= 2 and (len(matched) / len(c_tokens)) >= 0.8


def _compact_text(text: str) -> str:
    """去除所有空白字符，供排除列表与候选正文做等值或包含判重。"""
    return "".join(str(text or "").split())


def _strip_exclude_category_prefix(compact_item: str) -> str:
    """剥离排除项首段类别前缀（如「共享惯例：」「记着的事：」），便于对照截断后的长规矩。"""
    for sep in ("：", ":"):
        idx = compact_item.find(sep)
        if 0 < idx <= _EXCLUDED_CATEGORY_PREFIX_MAX_CHARS and idx + 1 < len(compact_item):
            return compact_item[idx + 1 :]
    return compact_item


def _is_excluded_text(text: str, excluded_compact: Sequence[str]) -> bool:
    """候选正文去空白后若与任一排除文本相等、被包含或命中其截断前缀，跳过不重复推送。"""
    compact = _compact_text(text)
    if not compact or not excluded_compact:
        return False
    for item in excluded_compact:
        if compact == item or compact in item:
            return True
        stripped = _strip_exclude_category_prefix(item)
        if compact == stripped or compact in stripped:
            return True
        # 常驻规矩超过长度上限时会被截断并附「…」或「...」，前缀足够长且吻合即视为已常驻
        for ellipsis in ("…", "..."):
            if stripped.endswith(ellipsis):
                prefix = stripped[: -len(ellipsis)]
                if len(prefix) >= _EXCLUDED_TRUNCATED_PREFIX_MIN_CHARS and compact.startswith(prefix):
                    return True
    return False


def _other_save(game: Optional[str], save_id: str, state: _Round) -> Optional[str]:
    """别的存档里的事不催她提起（与挂游戏的线索同口径）。"""
    return "别的存档" if place_of(game, save_id, state.saves) is SavePlace.OTHER else None


def _line_in_previous_session(live_session_id: int, state: _Round) -> bool:
    """档案行写在"上一场"才写"上一场"，其余写"之前"。"""
    return state.previous_session_id is not None and int(live_session_id) == int(state.previous_session_id)


def _archive_superseded_reason(line: "ArchiveLine", state: _Round) -> Optional[str]:
    """档案行本场已被更正作废/完成，或关联已结案承诺且非运营锁定行时返回阻断原因。"""
    if int(line.id) in state.superseded_archive_ids:
        return "场内已更正"
    if not getattr(line, "human_locked", False) and any(
        _archive_linked_to_closed_commitment(line, commitment) for commitment in state.closed_commitments
    ):
        return "关联承诺已结案"
    return None


async def _filter_game_players(
    default_game: str, players: Sequence[Tuple[str, str]], *, privacy: Optional["PrivacyService"]
) -> List[Tuple[str, str]]:
    """归一化游戏玩家 (game, uuid) 列表并排除遗忘名单上的身份标识。"""
    filtered: List[Tuple[str, str]] = []
    seen: Set[Tuple[str, str]] = set()
    for pair in players or ():
        if not isinstance(pair, (tuple, list)) or len(pair) < 2:
            continue
        game_name = str(pair[0] or "").strip() or default_game
        player_uuid = str(pair[1] or "").strip()
        if not player_uuid:
            continue
        key = (game_name, player_uuid)
        if key in seen:
            continue
        if privacy is not None:
            try:
                if await privacy.is_external_id_forgotten(
                    id_kind=player_forget_kind(game_name), external_id=player_uuid
                ):
                    continue
            except Exception as exc:  # noqa: BLE001 - 查不了遗忘表时保守跳过该玩家
                logger.warning(f"核对游戏玩家遗忘名单失败（跳过该玩家线索）: {exc}", exc=exc)
                continue
        seen.add(key)
        filtered.append(key)
    return filtered


def _query_messages(
    batch: Sequence[Any], senders: Sequence[_Sender], privacy: Optional["PrivacyService"]
) -> List[Tuple[str, str]]:
    """本批能拿来想起旧事的弹幕（正文, 弹幕编号）：只看正文，不带昵称与外部 ID。

    模拟消息不算（线索只认真观众）；遗忘与撤回命令本身不算；发过"忘了我"的观众（删除执行没执行、
    建没建过档都算），ta 的弹幕一律不算。
    """
    forgetting = {sender.external_id for sender in senders if _forgetting(sender)}
    messages: List[Tuple[str, str]] = []
    for message in batch:
        content = _query_text(message, privacy)
        if content is None:
            continue
        user = getattr(message, "user", None)
        if str(getattr(user, "id", "") or "").strip() in forgetting:
            continue
        messages.append((content, str(getattr(message, "message_id", "") or "")))
    return messages


def _query_text(message: Any, privacy: Optional["PrivacyService"]) -> Optional[str]:
    """一条消息能拿来想起旧事时返回它的正文：真观众的弹幕、不是遗忘或撤回命令；否则 None。"""
    if bool(getattr(message, "simulated", False)):
        return None
    if str(getattr(message, "message_type", "") or "") != "danmaku":
        return None
    content = str(getattr(message, "content", "") or "").strip()
    if not content:
        return None
    if privacy is not None and (privacy.is_forget_command(content) or privacy.is_retract_command(content)):
        return None
    return content
