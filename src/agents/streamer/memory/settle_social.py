"""下播整理第四次调用的原料与校验：更新游戏社交事实，顺带记下有原话作证的"一起做的事"与"帮过忙"。

原料是紧凑集，不含她的台词全量与观察回包：

- 本场玩家在游戏公屏说的、存了原话的那些句子（编号"游戏公屏#N"，只在这一次调用里有意义）；
- 本场记下的互动（打招呼、送东西、切磋）；
- 本场游戏记录（交付了的委派、做成了的里程碑与上报，与档案那次同一份）；
- 本场记住的地点；
- 本场玩过的游戏里现有的现行社交事实（编号"事实#N"即行号，运营者锁定的标出来）。

校验全部是代码，与场内工具同一套口径：

- kind 是六类之一，text 非空且不超长；
- 非归纳类必须引一句游戏公屏（chat），quote 是那句原文一字不差的片段（压掉连续空白的写法也认）；
  归纳类（她的角色、待弄清）可以不引，引了就照样核对；
- 取代目标须是给模型看过的现行行、同类、没被运营者锁定；取代只表达现实中既有事实确实变更或失效，
  不再因展示名额逼迫模型或代码自动将仍有效的旧事实标成 ``superseded``；
- 互动只收 together / helped，必须引那位玩家自己说的一句游戏公屏。

没通过的写进整理报告的未登记清单。事实挂的游戏与存档：引了游戏公屏的取那句游戏公屏的游戏与存档，没引的
取本场最后一句玩家游戏公屏所在的游戏与存档（都没有时取本场玩过的第一个游戏、按开播时刻认存档）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any, Callable, Dict, List, Literal, Mapping, Optional, Sequence, Tuple

from src.modules.logging import get_logger
from src.modules.storage.evidence import asserted_claim_clauses, meaningful_tokens
from src.modules.storage.models.game_players import (
    GAME_CHAT_PLAYER,
    GAME_CHAT_STREAMER,
    INTERACTION_HELPED,
    INTERACTION_TOGETHER,
    GameChatLine,
    PendingPlayerInteraction,
    PlayerInteraction,
)
from src.modules.storage.models.memory import UnregisteredItem
from src.modules.storage.models.social_facts import (
    DISPLAY_FACTS_PER_KIND,
    MAX_ACTIVE_FACTS_PER_KIND,
    QUOTE_OPTIONAL_KINDS,
    SOCIAL_FACT_KINDS,
    NewSocialFact,
    SocialFact,
    can_supersede_social_fact_kind,
    is_works_downgraded,
    select_social_facts_for_display,
)

from ..identity import build_player_name_index, resolve_player_ref
from .saves import SaveTimeline
from .settle_proof import GameRecord, shares_subject
from .textmatch import verbatim_quote

__all__ = [
    "MAX_FACTS_PER_KIND",
    "MAX_SETTLE_FACTS_PER_KIND",
    "MAX_SETTLE_FACTS_TOTAL",
    "SocialCheck",
    "SocialMaterial",
    "build_social_material",
    "validate_social_output",
]

logger = get_logger("SettleSocial")

# 兼容导出别名：读取侧单类常驻展示配额（不作数据库 active 存储硬上限）
MAX_FACTS_PER_KIND = MAX_ACTIVE_FACTS_PER_KIND
# 下播结算提示词输入预算：给模型核对用的单类与总条数上限（按人工锁定与最新更新优先切片，库内全量保真）
MAX_SETTLE_FACTS_PER_KIND = max(DISPLAY_FACTS_PER_KIND * 2, 8)
MAX_SETTLE_FACTS_TOTAL = 48
# 一场至多给模型看多少句玩家游戏公屏（刷屏的场次只留最后这些）
_MAX_PLAYER_LINES = 120
# 游戏公屏对话双侧行的总量上限：她的行进对话流后行数随场次增长，截到最近的这些行
_MAX_DIALOG_LINES = 160
_TEXT_MAX_CHARS = 60
_QUOTE_MAX_CHARS = 80
_WHAT_MAX_CHARS = 30
_CHAT_PREFIX = "游戏公屏#"
_RECORD_PREFIX = "记录#"
_FACT_PREFIX = "事实#"
_PLAYER_PREFIX = "玩家"
# 单趟整词匹配玩家代号（"玩家1"不命中"玩家10"的前缀）
_PLAYER_CODE_RE = re.compile(rf"{_PLAYER_PREFIX}(\d+)(?!\d)")
_KIND_ORDER: Tuple[str, ...] = ("setting", "members", "sharing", "works", "her_role", "open_question")
# 仅允许在无玩家游戏公屏时凭已证实游戏记录（记录#N）取代的社交事实类别
_RECORD_SUPERSEDE_KINDS: Tuple[str, ...] = ("works", "setting")

_KIND_LABELS: Dict[str, str] = {
    "setting": "环境形态",
    "members": "成员关系",
    "sharing": "共享惯例",
    "works": "记着的事",
    "her_role": "她的角色",
    "open_question": "待弄清",
}
_SOCIAL_KIND_BY_LABEL: Dict[str, str] = {label: code for code, label in _KIND_LABELS.items()}
_INTERACTION_LABELS: Dict[str, str] = {"greet": "打招呼", "gift": "送东西", "spar": "切磋"}
_INTERACTION_KIND_BY_LABEL: Dict[str, str] = {
    "一起做的事": INTERACTION_TOGETHER,
    "帮过忙": INTERACTION_HELPED,
}


def _normalize_social_fact_kind(raw: Any) -> str:
    """将模型输出的社交事实类别规范化为标准英文六类（兼容大小写与中文标签名）。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    lowered = text.lower()
    if lowered in SOCIAL_FACT_KINDS:
        return lowered
    return _SOCIAL_KIND_BY_LABEL.get(text, lowered)


def _normalize_interaction_kind(raw: Any) -> str:
    """将模型输出的互动类别规范化为 together / helped（兼容大小写与中文标签名）。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    lowered = text.lower()
    if lowered in (INTERACTION_TOGETHER, INTERACTION_HELPED):
        return lowered
    return _INTERACTION_KIND_BY_LABEL.get(text, lowered)


def _auto_answers_old_question(old_text: str, new_text: str, verified: str) -> bool:
    """自动结案只认新事实是陈述句且覆盖旧问题的全部实质词，不因共享主题词顺带关闭旧问题。"""
    if not asserted_claim_clauses(str(new_text or "")):
        return False
    old_tokens = meaningful_tokens(str(old_text or ""))
    if not old_tokens:
        return False
    new_tokens = meaningful_tokens(f"{str(new_text or '')} {str(verified or '')}")
    return old_tokens <= new_tokens


@dataclass(frozen=True)
class SocialMaterial:
    """第四次调用的原料：给模型看的一整段，与核对时要用的编号表。"""

    text: str = ""
    # 游戏公屏编号 → 那一句玩家游戏公屏
    chat_by_number: Dict[int, GameChatLine] = field(default_factory=dict)
    # 玩家主键 → 本次调用里的代号
    player_codes: Dict[int, str] = field(default_factory=dict)
    # 玩家主键 → 现在的名字（代号还原回真名用；读不到的玩家不在表里）
    player_names: Dict[int, str] = field(default_factory=dict)
    # 给模型看过的现行事实（行号 → 行）
    facts: Dict[int, SocialFact] = field(default_factory=dict)
    # 给模型看过的本场游戏记录（记录编号 → 游戏记录；仅用于取代既有 works/setting 事实时的无游戏公屏作证核验）
    records_by_number: Dict[int, GameRecord] = field(default_factory=dict)
    # 没引游戏公屏的归纳行挂在哪：(游戏, 存档编号, 存档名)
    default_scope: Tuple[str, str, str] = ("", "", "")
    # 本场之前最近两场已完结正式场的编号与第二近场开播时刻（判 works 是否隔两场未再证实）
    recent_two_session_ids: Tuple[int, ...] = ()
    second_recent_started_ms: int = 0

    @property
    def empty(self) -> bool:
        """没有任何能据以更新的原料（没有玩家游戏公屏、没有互动、没有现有事实）时为真，第四次调用不必跑。"""
        return not self.text

    def restore_names(self, text: str) -> str:
        """把模型写的玩家代号按整词还原回真名：单趟正则匹配避免"玩家1"吃掉"玩家10"前缀，也不会二次替换玩家真名。"""
        if not text or not self.player_codes:
            return text
        code_to_name = {
            code: self.player_names[player_id]
            for player_id, code in self.player_codes.items()
            if self.player_names.get(player_id)
        }
        if not code_to_name:
            return text
        return _PLAYER_CODE_RE.sub(lambda match: code_to_name.get(match.group(0), match.group(0)), text)


@dataclass
class SocialCheck:
    """校验结果：要写进社交事实表的行、要写进互动表的行、没通过的条目。"""

    facts: List[NewSocialFact] = field(default_factory=list)
    interactions: List[PendingPlayerInteraction] = field(default_factory=list)
    missed: List[UnregisteredItem] = field(default_factory=list)


def _clip(text: str) -> str:
    return " ".join((text or "").split())


def build_social_material(
    *,
    chat_lines: Sequence[GameChatLine],
    interactions: Sequence[PlayerInteraction],
    facts: Sequence[SocialFact],
    player_names: Mapping[int, str],
    records_text: str,
    places_text: str,
    games: Sequence[str],
    saves: SaveTimeline,
    started_at_ms: int,
    clock_text: Callable[[int], str],
    current_session_id: Optional[int] = None,
    recent_two_session_ids: Sequence[int] = (),
    second_recent_started_ms: int = 0,
    game_records: Sequence[GameRecord] = (),
) -> SocialMaterial:
    """拼第四次调用的原料。``player_names`` 是玩家主键 → 现在的名字（读不到的玩家不给代号）。

    游戏公屏按时间序双侧行编排：玩家的行带编号（作证据），她的行标"她"不带编号（引不了，
    证据必须是别人的话）——只给玩家的行，一句回答看不出是在回答什么（她问小百合去哪了、
    玩家答"在菜地旁边"，模型会把这句回答嫁接到别的话题上编出缝合事实）。
    """
    spoken = [
        line
        for line in chat_lines
        if line.direction == GAME_CHAT_PLAYER and line.player_id is not None and (line.content or "").strip()
    ][-_MAX_PLAYER_LINES:]
    active = [fact for fact in facts if fact.status == "active"]
    if not spoken and not interactions and not active:
        return SocialMaterial()

    codes: Dict[int, str] = {}

    def code_of(player_id: int) -> str:
        return codes.setdefault(int(player_id), f"{_PLAYER_PREFIX}{len(codes) + 1}")

    chat_by_number: Dict[int, GameChatLine] = {}
    chat_rows: List[str] = []
    if spoken:
        window_start, window_end = int(spoken[0].at_ms), int(spoken[-1].at_ms)
        dialog = [
            line
            for line in chat_lines
            if (line.content or "").strip()
            and line.direction in (GAME_CHAT_PLAYER, GAME_CHAT_STREAMER)
            and window_start <= int(line.at_ms) <= window_end
        ][-_MAX_DIALOG_LINES:]
        for line in dialog:
            clock = clock_text(int(line.at_ms))
            content = _clip(line.content)
            if line.direction == GAME_CHAT_PLAYER and line.player_id is not None:
                number = len(chat_by_number) + 1
                chat_by_number[number] = line
                chat_rows.append(f"{_CHAT_PREFIX}{number} {clock} {code_of(int(line.player_id or 0))}：{content}")
            else:
                chat_rows.append(f"{clock} 她：{content}")
    interaction_rows = [
        f"- {clock_text(int(item.at_ms))} {code_of(item.player_id)}：{_INTERACTION_LABELS.get(item.kind, item.kind)}"
        for item in interactions
    ]
    # 下播结算输入侧按人工锁定优先、未降级优先、更新时间倒序做有界 Top-K 切片：
    # 数据库保留完整 active 真值，结算提示词保持体积可控且不再施压模型“满槽强迫取代”。
    shown_active = select_social_facts_for_display(
        active,
        per_kind_limit=MAX_SETTLE_FACTS_PER_KIND,
        total_limit=MAX_SETTLE_FACTS_TOTAL,
        kind_order=_KIND_ORDER,
        downgraded_fn=lambda item: is_works_downgraded(
            item,
            current_session_id=current_session_id,
            recent_two_session_ids=recent_two_session_ids,
            second_recent_started_ms=second_recent_started_ms,
        ),
    )
    fact_rows: List[str] = []
    for fact in shown_active:
        tags = [_KIND_LABELS.get(fact.kind, fact.kind)]
        if fact.human_locked:
            tags.append("运营者定的")
        elif is_works_downgraded(
            fact,
            current_session_id=current_session_id,
            recent_two_session_ids=recent_two_session_ids,
            second_recent_started_ms=second_recent_started_ms,
        ):
            # 距上次确认的时间只影响展示顺序，不能作为事实失效的证据。
            tags.append("已隔多场未再证实")
        fact_rows.append(f"{_FACT_PREFIX}{fact.id}（{'，'.join(tags)}）{fact.text}")
    roster = "；".join(f"{code} = {player_names.get(player_id, '（名字未知）')}" for player_id, code in codes.items())
    parts = [
        "【现有的社交事实】\n" + ("\n".join(fact_rows) if fact_rows else "没有"),
        "【游戏里的玩家】\n" + (roster or "没有"),
        "【本场游戏公屏对话】（她的行没有编号，引证据只引玩家行）\n" + ("\n".join(chat_rows) if chat_rows else "没有"),
        "【本场记下的互动】\n" + ("\n".join(interaction_rows) if interaction_rows else "没有"),
    ]
    if records_text:
        parts.append(records_text)
    parts.append(places_text)

    if spoken:
        last = spoken[-1]
        distinct_saves = {line.save_id for line in spoken if line.game == last.game and line.save_id}
        # 一场里跨过多个存档时，无引文的归纳行挂整游戏级，避免误绑到最后一句游戏公屏所在的存档
        scope = (last.game, "", "") if len(distinct_saves) > 1 else (last.game, last.save_id, last.save_name)
    elif games:
        save = saves.save_at(games[0], int(started_at_ms))
        scope = (games[0], save.id, save.name)
    elif active:
        scope = (active[0].game, active[0].save_id, active[0].save_name)
    else:
        scope = ("", "", "")
    return SocialMaterial(
        text="\n\n".join(parts),
        chat_by_number=chat_by_number,
        player_codes=codes,
        player_names={int(pid): str(name) for pid, name in player_names.items() if name},
        facts={int(fact.id): fact for fact in shown_active},
        records_by_number={int(rec.number): rec for rec in game_records},
        default_scope=scope,
        recent_two_session_ids=tuple(int(sid) for sid in recent_two_session_ids[:2]),
        second_recent_started_ms=int(second_recent_started_ms),
    )


def _number(raw: Any, prefix: str) -> Optional[int]:
    """模型写的编号（"游戏公屏#3"、"#3"、3）换成数字；认不出返回 None。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    text = str(raw).strip().replace(" ", "")
    for head in (prefix, "#"):
        if text.startswith(head):
            text = text[len(head) :]
            break
    return int(text) if text.isdigit() else None


def _parse_record_digits(raw: Any) -> Optional[int]:
    """把游戏记录编号（"记录#14"、"记录14"、"#14"、14）解析为正整数，无法识别返回 None。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    text = str(raw).strip().replace(" ", "")
    for head in (_RECORD_PREFIX, "记录", "#"):
        if text.startswith(head):
            text = text[len(head) :]
            break
    return int(text) if text.isdigit() else None


def _parse_record_ref(raw_chat: Any, raw_record: Any) -> Tuple[bool, Optional[int]]:
    """判断一条事实是否声明了游戏记录证据（chat 写“记录#N”或显式填 record 字段）。"""
    if isinstance(raw_chat, str) and raw_chat.strip().replace(" ", "").startswith("记录"):
        return True, _parse_record_digits(raw_chat)
    if raw_chat in (None, "") and raw_record not in (None, ""):
        return True, _parse_record_digits(raw_record)
    return False, None


def _miss(
    check: SocialCheck,
    what: str,
    quote: str,
    reason: str,
    *,
    kind: Literal["social_fact", "interaction"] = "social_fact",
) -> None:
    check.missed.append(UnregisteredItem(kind=kind, what=what, quote=quote, reason=reason))


def validate_social_output(data: Mapping[str, Any], material: SocialMaterial, *, live_session_id: int) -> SocialCheck:
    """把模型的输出逐条核成要写的行；没通过的进未登记清单。

    存储真值与展示预算彻底解耦：新增有效事实时直接以 ``status='active'`` 落库，
    不再因固定条数上限拒收或自动把既有仍有效的事实伪造成 ``superseded``；
    只有模型基于现实变更显式填写 ``supersedes`` 时才核对并取代旧条目。
    """
    check = SocialCheck()
    rows = data.get("facts")
    superseded: set[int] = set()
    for raw in rows if isinstance(rows, list) else []:
        if not isinstance(raw, dict):
            continue
        kind = _normalize_social_fact_kind(raw.get("kind"))
        text = str(raw.get("text") or "").strip()
        quote = str(raw.get("quote") or "").strip()
        if kind not in SOCIAL_FACT_KINDS or not text or len(text) > _TEXT_MAX_CHARS:
            _miss(check, text, quote, f"类别不是六类之一，或事实为空、超过 {_TEXT_MAX_CHARS} 字")
            continue
        raw_chat = raw.get("chat")
        raw_record = raw.get("record")
        is_record_ref, record_number = _parse_record_ref(raw_chat, raw_record)
        line: Optional[GameChatLine] = None
        record: Optional[GameRecord] = None
        verified = ""
        supersedes = _number(raw.get("supersedes"), _FACT_PREFIX)
        if is_record_ref:
            # 仅针对 works 或 setting 且正在取代有效现行条目的结案/变更场景，放行经核实的游戏记录作证，
            # 避免自主完工/复活或 /sethome 换家等场景因无玩家游戏公屏复述而永远无法更新旧账
            if kind not in _RECORD_SUPERSEDE_KINDS:
                _miss(check, text, quote, "引的不是给出的玩家游戏公屏")
                continue
            if raw.get("supersedes") not in (None, "") and supersedes is None:
                _miss(check, text, quote, "取代的编号认不出")
                continue
            if supersedes is None:
                _miss(check, text, quote, "新建记着的事须引玩家游戏公屏，只有取代既有事实才可用游戏记录作证")
                continue
            old = material.facts.get(supersedes)
            if old is None or supersedes in superseded:
                _miss(check, text, quote, f"{_FACT_PREFIX}{supersedes} 不是给出的现行事实（或这一场已经取代过）")
                continue
            if old.human_locked:
                _miss(check, text, quote, f"{_FACT_PREFIX}{supersedes} 是运营者定的，不能取代")
                continue
            if not can_supersede_social_fact_kind(old.kind, kind):
                _miss(
                    check, text, quote, f"{_FACT_PREFIX}{supersedes} 不是同一类，取代只在同类之间或由新事实结案待弄清"
                )
                continue
            record = material.records_by_number.get(record_number) if record_number is not None else None
            if record is None:
                _miss(check, text, quote, "引的不是给出的游戏记录")
                continue
            if not record.proves:
                _miss(check, text, quote, "引的游戏记录未做成，不能作证")
                continue
            if old.game and record.game and record.game.lower() != old.game.lower():
                _miss(check, text, quote, "引的游戏记录与被取代事实不是同一个游戏")
                continue
            checked = verbatim_quote(quote, record.result, _QUOTE_MAX_CHARS)
            if checked is None:
                _miss(check, text, quote, f"原话不是{_RECORD_PREFIX}{record_number}那条一字不差的片段")
                continue
            verified = checked
        else:
            chat_number = _number(raw_chat, _CHAT_PREFIX)
            line = material.chat_by_number.get(chat_number) if chat_number is not None else None
            if raw_chat not in (None, "") and line is None:
                _miss(check, text, quote, "引的不是给出的玩家游戏公屏")
                continue
            if line is None and kind not in QUOTE_OPTIONAL_KINDS:
                _miss(check, text, quote, "这一类必须引一句玩家游戏公屏作依据")
                continue
            if kind == "open_question" and line is None:
                _miss(check, text, quote, "待弄清也必须引一句玩家游戏公屏作依据，找不到依据的观察不写入长期记忆")
                continue
            if line is not None:
                checked = verbatim_quote(quote, line.content, _QUOTE_MAX_CHARS)
                if checked is None:
                    _miss(check, text, quote, f"原话不是{_CHAT_PREFIX}{chat_number}那句一字不差的片段")
                    continue
                verified = checked
                if kind == "open_question" and not shares_subject(text, verified):
                    _miss(check, text, quote, "待弄清的说法与原话依据没有共同主题，不能拿无关聊天充作依据")
                    continue
            elif quote:
                _miss(check, text, quote, "写了原话却没引是哪句游戏公屏")
                continue
            if raw.get("supersedes") not in (None, "") and supersedes is None:
                _miss(check, text, quote, "取代的编号认不出")
                continue
        if line is not None:
            scope = (line.game, line.save_id, line.save_name)
        elif supersedes is not None and supersedes in material.facts:
            old_fact = material.facts[supersedes]
            scope = (old_fact.game, old_fact.save_id, old_fact.save_name)
        else:
            scope = material.default_scope
        # 已被本场有效事实证实的旧“待弄清”，即使模型漏填 supersedes 也在同一事务里结清；
        # 只在该新事实有原话/记录作证、是陈述句且覆盖旧问题的全部实质内容时自动结案，
        # 同主题但不同问题（旧问“箱子里有没有铜线”，新说“箱子在门口”）保持 active。
        if supersedes is None and kind != "open_question" and (line is not None or record is not None):
            for old_id, old_fact in material.facts.items():
                if (
                    old_fact.kind != "open_question"
                    or old_fact.status != "active"
                    or old_fact.human_locked
                    or old_id in superseded
                ):
                    continue
                if old_fact.game and old_fact.game.casefold() != (scope[0] or "").casefold():
                    continue
                if old_fact.save_id and scope[1] and old_fact.save_id != scope[1]:
                    continue
                if _auto_answers_old_question(old_fact.text, text, verified):
                    supersedes = old_id
                    break
        if supersedes is not None:
            old = material.facts.get(supersedes)
            if old is None or supersedes in superseded:
                _miss(check, text, quote, f"{_FACT_PREFIX}{supersedes} 不是给出的现行事实（或这一场已经取代过）")
                continue
            if old.human_locked:
                _miss(check, text, quote, f"{_FACT_PREFIX}{supersedes} 是运营者定的，不能取代")
                continue
            if not can_supersede_social_fact_kind(old.kind, kind):
                _miss(
                    check, text, quote, f"{_FACT_PREFIX}{supersedes} 不是同一类，取代只在同类之间或由新事实结案待弄清"
                )
                continue
            source = record or line
            if source and (
                source.game.casefold() != old.game.casefold()
                or (old.save_id and source.save_id and source.save_id != old.save_id)
            ):
                _miss(check, text, quote, "证据与被取代事实不属于同一游戏或存档")
                continue
            # 核对原话所说的具体事项。单步的目的和口播都不能代替结果，
            # 同一玩家的另外一件事也不能顺带了结旧事。
            if source and not (shares_subject(old.text, verified) or shares_subject(old.quote, verified)):
                _miss(check, text, quote, f"引文没有说明{_FACT_PREFIX}{supersedes}所记事项的变化，保留旧行")
                continue
            if record:
                receipt = record.receipt_matches(text)
                if receipt is False or (receipt is None and not shares_subject(text, verified)):
                    _miss(check, text, quote, "游戏回执未证实新说法，保留旧行")
                    continue
            superseded.add(supersedes)
        check.facts.append(
            NewSocialFact(
                kind=kind,
                text=material.restore_names(text),
                quote=verified,
                game=scope[0],
                save_id=scope[1],
                save_name=scope[2],
                evidence_game_chat_id=int(line.id) if line is not None else None,
                supersedes_id=supersedes,
                created_session_id=int(live_session_id),
                updated_session_id=int(live_session_id),
            )
        )

    codes = {code: player_id for player_id, code in material.player_codes.items()}
    names_by_lower = build_player_name_index(material.player_names)
    interactions = data.get("interactions")
    for raw in interactions if isinstance(interactions, list) else []:
        if not isinstance(raw, dict):
            continue
        kind = _normalize_interaction_kind(raw.get("kind"))
        what = str(raw.get("what") or "").strip()[:_WHAT_MAX_CHARS]
        quote = str(raw.get("quote") or "").strip()
        chat_number = _number(raw.get("chat"), _CHAT_PREFIX)
        line = material.chat_by_number.get(chat_number) if chat_number is not None else None
        # 既接受“玩家N”代号，也兼容按真名（忽略前后空格与大小写）反查，避免模型填真名被一律误杀
        player_id = resolve_player_ref(
            raw.get("player"),
            player_code_prefix=_PLAYER_PREFIX,
            codes=codes,
            names_by_lower=names_by_lower,
            line_player_id=line.player_id if line is not None else None,
        )
        if kind not in (INTERACTION_TOGETHER, INTERACTION_HELPED) or not what:
            _miss(
                check,
                what,
                quote,
                "互动只收一起做的事（together）与帮过忙（helped），且要写做了什么",
                kind="interaction",
            )
            continue
        if player_id is None or line is None or line.player_id != player_id:
            _miss(check, what, quote, "互动要引那位玩家自己在游戏公屏说的一句", kind="interaction")
            continue
        verified = verbatim_quote(quote, line.content, _QUOTE_MAX_CHARS)
        if verified is None:
            _miss(check, what, quote, f"原话不是{_CHAT_PREFIX}{chat_number}那句一字不差的片段", kind="interaction")
            continue
        check.interactions.append(
            PendingPlayerInteraction(
                player_id=player_id,
                kind=kind,
                fact={"what": material.restore_names(what), "quote": verified},
                save_id=line.save_id,
                save_name=line.save_name,
                at_ms=int(line.at_ms),
            )
        )
    return check
