"""证据文本的语言工具：分句、否定/转述过滤、主体词提取、自身读数格式与数据类型。

从 ``evidence`` 拆出的无业务状态纯函数层，供回执解析与声明核对共用；这样分句语气
和对象词口径只有一份，动作解析和声明核对不在两处各养一套正则。
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import List, Optional, Sequence, Set, Tuple

# 证据动作按强度由弱到强排列；交互、放置、通电都不能单独证明产物已获得。
EVIDENCE_INTERACTION = "interaction"
EVIDENCE_PLACE = "place"
EVIDENCE_POWER = "power"
EVIDENCE_CONNECT = "connect"
EVIDENCE_RUN = "run"
EVIDENCE_HOLD = "hold"
EVIDENCE_OBTAIN = "obtain"
EVIDENCE_PRODUCE = "produce"
EVIDENCE_DELIVERY = "delivery"
EVIDENCE_COMPLETE = "complete"
EVIDENCE_UNKNOWN = "unknown"

_COUNT = r"\d+|[一二三四五六七八九十两]+"
_UNIT = r"[个件块份条把枚张本根颗只面扇座杯组台架套]"
_ITEM = r"[\w.:-]+"
_SELF_PREFIX = "观察自身："
_SELF_MAINHAND_RE = re.compile(r"主手=(?P<name>[^；;]+)")
_SELF_BAG_RE = re.compile(r"背包=(?P<body>[^；;]*)")
_SELF_ITEM_RE = re.compile(
    r"(?P<name>[^、×xX()（）]+?)(?:[（(](?P<id>[a-z0-9_.-]+:[a-z0-9_./-]+)[）)])?[×xX](?P<count>\d+)"
)
_TRAILING_PARTICLES = "了啦呀啊呢吧哦喔嘛"
_CN_DIGITS = str.maketrans("零一二三四五六七八九两", "01234567892")

_CLAIM_PRODUCE_RE = re.compile(
    r"炼出|烧出|压出|做出|合成|制成|产出|制作|打造|出炉|出钢|出粉|种出|烤好|烤出|煮出|炒出|做好"
)
_CLAIM_OBTAIN_RE = re.compile(r"拿到|收到|获得|得到|捡到|取到|收获|到手")
_CLAIM_HOLD_RE = re.compile(r"背包|身上|库存|手里|持有|带着|还剩|手头")
_CLAIM_PLACE_RE = re.compile(
    r"装好|装上|装到|放好|放下|摆好|摆下|摆到|铺好|铺上|种下|种好|搭好|搭起|建好|造好|修好|砌好|封好|插好|挂好|立好"
)
_CLAIM_CONNECT_RE = re.compile(r"接通|连通|连上|连接|接上|网络通|网络通了|贴住|贴着|挂上|架好")
_CLAIM_POWER_RE = re.compile(r"通电|供电|有电|来电")
_CLAIM_INTERACT_RE = re.compile(r"交互|生效|用上|使用了|操作成功")
_CLAIM_SCOPE_RE = re.compile(r"基本|全部|全都|所有|整个|整条|整片|全线|全通|完全|大半|大部分")
_CLAIM_COMPLETE_RE = re.compile(r"完成|做完|搞定|做好")
_CLAIM_QUANTITY_RE = re.compile(rf"(?P<count>{_COUNT})\s*(?P<unit>{_UNIT})(?:\s*(?P<item>{_ITEM}))?")
_MULTIPLY_QUANTITY_RE = re.compile(rf"(?P<item>{_ITEM})\s*[×xX]\s*(?P<count>\d+)")

# 分句：标点、换行和常见转折/并列连词处切开；不在“不但”的“但”上切。
_CLAUSE_BREAK_RE = re.compile(r"[，,。；;！!？?\n｜]+|(?<!不)但是|(?<!不)但|不过|然而|却|而是|而且|并且")
_QUESTION_END_RE = re.compile(r"(?:[?？]|(?:吗|呢|么|没)\s*$)\s*$")
_INTERROGATIVE_RE = re.compile(
    r"是否|有没有|是不是|能不能|会不会|可不可以|哪里|哪儿|哪个|哪种|怎么|怎样|为什么|谁|什么|多少"
)
_HYPOTHETICAL_RE = re.compile(r"如果|要是|假如|假设|若是|万一|一旦|除非|的话|倘若")
_PLAN_RE = re.compile(
    r"打算|准备|计划|想要|将要|快要|即将|等会|等会儿|待会|回头|下次|以后|明天|接下来"
    r"|还要|需要|试着|想去|要去|要做|要接|要装|要拿|要放|先去|先要"
)
_ONGOING_RE = re.compile(r"正在|还在|继续")
_REPORTED_RE = re.compile(
    r"听说|据说|转述|复述"
    r"|(?:[\u4e00-\u9fffA-Za-z0-9_]{1,16})\s*(?:说|说道|问|问道|告诉|提到)(?![完了过着明服得不话])"
)
_OTHER_ACTOR_CLAUSE_RE = re.compile(r"玩家|同伴|群友|其他玩家|对方|村民|Partner")
_QUOTED_RE = re.compile(r"^\s*[“\"「『].*[”\"」』]\s*$")
_NEGATION_RE = re.compile(r"没有|没|未|无|别|非|不|勿")
_CONCESSION_RE = re.compile(r"不但|不仅|不只|不光是|不错|不小心|不料|没想到|不得了")

# 主体/对象核对时剔除的功能字、状态词与动作词；保留物品名、机器名、地点名这类实词。
_SUBJECT_WEAK_CHARS = frozenset(
    "的了着过是在有和与把被给往从对子头儿个块张根条本件次下上前后左右里外"
    "新旧大小好坏多高长快慢进出开关来去打做弄搞装放拿取收找看试成完到用行通走跑停掉死全总"
    "一二三四五六七八九十两几半都又还也已刚先再就真挺很太可要会能想该让别没不无非这那我你他她它"
    "自们地得处边面点区物品堆些已经现准备打算计划将要如果因为所以然后而且但是不过却并或以及于将"
    "什么怎么哪谁多少是否在稳定生产出水进水灌水倒入注流注入通加满确认生效交互成功操作"
    "啦呀啊呢吧哦喔嘛"
)
_CLAIM_STRIP_RE = re.compile(
    "|".join(
        pattern.pattern
        for pattern in (
            _CLAIM_PRODUCE_RE,
            _CLAIM_OBTAIN_RE,
            _CLAIM_HOLD_RE,
            _CLAIM_PLACE_RE,
            _CLAIM_CONNECT_RE,
            _CLAIM_POWER_RE,
            _CLAIM_INTERACT_RE,
            _CLAIM_COMPLETE_RE,
        )
    )
)
_SUBJECT_STRIP_RE = re.compile(
    _CLAIM_STRIP_RE.pattern
    + r"|进水|灌水|灌进|倒入|倒进|注入|注水|通水|水通|加满水|正常生产|稳定产出|正常运转|正在产出|开始产出|已经出产|正常出料"
)


@dataclass(frozen=True)
class EvidenceObservation:
    """从一条游戏回执或自身读数解析出的一个结构化观察。"""

    action: str
    items: Tuple[Tuple[str, int], ...] = ()
    held: Tuple[Tuple[str, int], ...] = ()
    source: str = ""
    raw: str = ""


@dataclass(frozen=True)
class EvidenceAssessment:
    """一句声明与一组观察的核对结论；status 与结算档案里的核实口径对应。"""

    status: str
    reason: str = ""


def _to_int(raw: str) -> Optional[int]:
    """解析阿拉伯数字或十以内的常用中文数字；认不出返回 None。"""
    text = (raw or "").strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    translated = text.translate(_CN_DIGITS)
    if "十" in translated:
        tens, _, units = translated.partition("十")
        try:
            return (int(tens) if tens else 1) * 10 + (int(units) if units else 0)
        except ValueError:
            return None
    if all(ch.isdigit() for ch in translated):
        return int(translated)
    return None


def split_clauses(text: str) -> List[str]:
    """把一段文本按标点与转折/并列连词切成短句，去掉空白项。"""
    return [part.strip() for part in _CLAUSE_BREAK_RE.split(str(text or "")) if part.strip()]


def is_negated_at(text: str, position: int) -> bool:
    """判断某个动作词在分句里是否被否定；“不但/不仅”这类让步衔接不算否定。"""
    prefix = _CONCESSION_RE.sub("", str(text or "")[: max(0, int(position))])
    return bool(_NEGATION_RE.search(prefix))


def has_positive_match(pattern: re.Pattern[str], clause: str) -> bool:
    """分句里是否存在未被否定的正向模式命中。"""
    return any(not is_negated_at(clause, match.start()) for match in pattern.finditer(clause))


def asserted_claim_clauses(text: str) -> List[str]:
    """取出适合做事实核对的陈述分句：跳过疑问、假设、计划、进行中与转述他人。"""
    clauses: List[str] = []
    for clause in split_clauses(text):
        if _QUOTED_RE.match(clause) or _REPORTED_RE.search(clause):
            continue
        if _QUESTION_END_RE.search(clause) or _INTERROGATIVE_RE.search(clause):
            continue
        if _HYPOTHETICAL_RE.search(clause) or _PLAN_RE.search(clause) or _ONGOING_RE.search(clause):
            continue
        if _OTHER_ACTOR_CLAUSE_RE.search(clause):
            continue
        clauses.append(clause)
    return clauses


def is_speculative_clause(clause: str, *, include_ongoing: bool = True) -> bool:
    """分句是否属于计划、假设、进行中或未然表达（供上层按断言类型决定是否跳过）。"""
    if _HYPOTHETICAL_RE.search(clause) or _PLAN_RE.search(clause):
        return True
    return bool(include_ongoing and _ONGOING_RE.search(clause))


def declarative_clauses(text: str) -> List[str]:
    """取出陈述性分句：排除疑问、假设与转述他人，保留计划/进行中分句供计划一致性核对。"""
    clauses: List[str] = []
    for clause in split_clauses(text):
        if _QUOTED_RE.match(clause) or _REPORTED_RE.search(clause):
            continue
        if _QUESTION_END_RE.search(clause) or _INTERROGATIVE_RE.search(clause):
            continue
        if _HYPOTHETICAL_RE.search(clause) or _OTHER_ACTOR_CLAUSE_RE.search(clause):
            continue
        clauses.append(clause)
    return clauses


def _evidence_clauses(text: str) -> List[str]:
    """回执解析用的正向分句：排除疑问、假设、计划与转述，保留进行态回执（如“正在运行”）。"""
    clauses: List[str] = []
    for clause in split_clauses(text):
        if _QUOTED_RE.match(clause) or _REPORTED_RE.search(clause):
            continue
        if _QUESTION_END_RE.search(clause) or _INTERROGATIVE_RE.search(clause):
            continue
        if _HYPOTHETICAL_RE.search(clause) or _PLAN_RE.search(clause):
            continue
        clauses.append(clause)
    return clauses


def evidence_clauses(text: str) -> List[str]:
    """供上层核查证据用的正向分句（与回执解析同一口径）。"""
    return _evidence_clauses(text)


def _positive_match(pattern: re.Pattern[str], clauses: Sequence[str]) -> bool:
    """任一正向分句里出现未被否定的模式即命中。"""
    return any(has_positive_match(pattern, clause) for clause in clauses)


def meaningful_tokens(text: str, *, strip_actions: bool = True) -> Set[str]:
    """抽取用于对象/主题核对的实词字与英文标识，剔除动作词与通用功能字。"""
    source = str(text or "")
    if strip_actions:
        source = _SUBJECT_STRIP_RE.sub(" ", source)
    tokens: Set[str] = set()
    for run in re.findall(r"[\u4e00-\u9fff]+", source):
        for ch in run:
            if ch not in _SUBJECT_WEAK_CHARS:
                tokens.add(ch)
    for word in re.findall(r"[A-Za-z][A-Za-z0-9_.:-]{1,}", source):
        tokens.add(word.casefold())
    return tokens


def _subject_overlaps(claim_clause: str, evidence_text: str) -> bool:
    """声明分句的主体实词是否在证据里出现过；单字物词允许一字命中，多字对象按比例覆盖。"""
    claim_tokens = meaningful_tokens(claim_clause)
    if any(re.search(r"[\u4e00-\u9fff]", token) for token in claim_tokens):
        # 标题常带游戏名（Minecraft 等）与地点前缀；有中文主体时只按中文实词核对，避免被无关英文名摊薄
        claim_tokens = {token for token in claim_tokens if re.search(r"[\u4e00-\u9fff]", token)}
    if not claim_tokens:
        return True
    evidence_tokens = meaningful_tokens(evidence_text)
    if not evidence_tokens:
        return True
    shared = claim_tokens & evidence_tokens
    if len(claim_tokens) == 1:
        return bool(shared)
    return len(shared) * 2 > len(claim_tokens)


def format_self_observation(*, inventory: object, mainhand: str = "") -> str:
    """把 ``observe(self)`` 的背包与主手读数写成一行可解析的紧凑文本。

    物品带得上中文名时并把显示名与物品 ID 一起写入，结算核对声明里的中文
    物品名时才有共同的主题词；拿不到显示名时只写 ID。
    """
    parts: List[str] = []
    held_id = str(mainhand or "").strip()
    if held_id:
        parts.append(f"主手={held_id}")
    bag: List[str] = []
    if isinstance(inventory, list):
        for entry in inventory:
            if not isinstance(entry, dict):
                continue
            item = str(entry.get("item") or entry.get("id") or "").strip()
            count = entry.get("count")
            if not item or isinstance(count, bool) or not isinstance(count, int) or count <= 0:
                continue
            name = str(entry.get("name") or "").strip()
            label = f"{name}({item})" if name and name != item else item
            bag.append(f"{label}×{count}")
    if bag:
        parts.append("背包=" + "、".join(bag))
    return _SELF_PREFIX + ("；".join(parts) if parts else "没有读到背包与主手")


def _parse_self_observation(text: str) -> List[EvidenceObservation]:
    """解析 ``format_self_observation`` 写出的自身读数；主手已在背包里时不重复计数。"""
    raw_held: List[Tuple[str, int]] = []
    bag_ids: Set[str] = set()
    bag_labels: Set[str] = set()
    bag_match = _SELF_BAG_RE.search(text)
    if bag_match is not None:
        for item_match in _SELF_ITEM_RE.finditer(bag_match.group("body")):
            count = _to_int(item_match.group("count"))
            name = item_match.group("name").strip()
            item_id = str(item_match.group("id") or "").strip()
            label = name or item_id
            if count is None or count <= 0 or not label:
                continue
            raw_held.append((label, count))
            bag_labels.add(label.casefold())
            if item_id:
                bag_ids.add(item_id.casefold())
    mainhand_match = _SELF_MAINHAND_RE.search(text)
    if mainhand_match is not None:
        held_label = mainhand_match.group("name").strip()
        if held_label and held_label.casefold() not in bag_ids and held_label.casefold() not in bag_labels:
            raw_held.append((held_label, 1))
    if not raw_held:
        return [EvidenceObservation(action=EVIDENCE_UNKNOWN, raw=text)]
    return [
        EvidenceObservation(
            action=EVIDENCE_HOLD,
            held=tuple(raw_held),
            source="observe_self",
            raw=text,
        )
    ]
