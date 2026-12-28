"""游戏行为证据的统一解析与核对。

结算、承诺更新和场内更正都拿同一批游戏回执判断“做成了”这件事。回执里
“交互成功”“放下方块”“背包里有两根铜线”“经 smelt 拿到四块钢锭”说的是
不同强度的事实，不能都当成任意结论的证明。本模块只做两件与存储无关的纯
计算：把一条回执解析成带动作、来源、物品、数量的观察；再把一句对外声明
和观察逐项比对，给出已证实 / 部分证实 / 证据不足 / 与证据冲突的结论。

解析不认识的回执返回空观察，调用方按原有的文字核对规则处理；一旦认出了
具体动作，弱动作就不能再给更强的声明作证。自然语言里的疑问、假设、计划、
否定和转述不当作已完成回执；同一句中的多个物品、多个状态按分句逐项核对，
不能用其中一个对象的弱回执替另一个对象作证。
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Iterable, List, Optional, Sequence, Tuple

__all__ = [
    "EVIDENCE_COMPLETE",
    "EVIDENCE_CONNECT",
    "EVIDENCE_DELIVERY",
    "EVIDENCE_HOLD",
    "EVIDENCE_INTERACTION",
    "EVIDENCE_OBTAIN",
    "EVIDENCE_PLACE",
    "EVIDENCE_POWER",
    "EVIDENCE_PRODUCE",
    "EVIDENCE_RUN",
    "EVIDENCE_UNKNOWN",
    "EvidenceAssessment",
    "EvidenceObservation",
    "assess_claim",
    "asserted_claim_clauses",
    "declarative_clauses",
    "evidence_clauses",
    "format_self_observation",
    "has_positive_match",
    "is_negated_at",
    "is_speculative_clause",
    "meaningful_tokens",
    "parse_evidence",
    "split_clauses",
]

from src.modules.storage.evidence_language import (
    EVIDENCE_COMPLETE,
    EVIDENCE_CONNECT,
    EVIDENCE_DELIVERY,
    EVIDENCE_HOLD,
    EVIDENCE_INTERACTION,
    EVIDENCE_OBTAIN,
    EVIDENCE_PLACE,
    EVIDENCE_POWER,
    EVIDENCE_PRODUCE,
    EVIDENCE_RUN,
    EVIDENCE_UNKNOWN,
    EvidenceAssessment,
    EvidenceObservation,
    _CLAIM_COMPLETE_RE,
    _CLAIM_CONNECT_RE,
    _CLAIM_HOLD_RE,
    _CLAIM_INTERACT_RE,
    _CLAIM_OBTAIN_RE,
    _CLAIM_PLACE_RE,
    _CLAIM_POWER_RE,
    _CLAIM_PRODUCE_RE,
    _CLAIM_QUANTITY_RE,
    _CLAIM_SCOPE_RE,
    _COUNT,
    _MULTIPLY_QUANTITY_RE,
    _SELF_PREFIX,
    _SUBJECT_WEAK_CHARS,
    _TRAILING_PARTICLES,
    _UNIT,
    _evidence_clauses,
    _parse_self_observation,
    _positive_match,
    _subject_overlaps,
    _to_int,
    asserted_claim_clauses,
    declarative_clauses,
    evidence_clauses,
    format_self_observation,
    has_positive_match,
    is_negated_at,
    is_speculative_clause,
    meaningful_tokens,
    split_clauses,
)

_LITERAL_SOURCES = frozenset({"craft", "smelt", "mine", "press", "manufacture", "gather", "pickup", "loot"})
_PRODUCTION_SOURCES = frozenset({"craft", "smelt", "press", "manufacture"})

_SOURCE_HINTS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"经\s*smelt|烧成|冶炼|熔炼|炼成|炼出|烧出"), "smelt"),
    (re.compile(r"经\s*craft|合成|制作|做出|制成|打造"), "craft"),
    (re.compile(r"经\s*mine|挖到|采到|开采"), "mine"),
    (re.compile(r"经\s*press|轧制|压出|压成"), "press"),
    (re.compile(r"经\s*manufacture|制造"), "manufacture"),
)
_OBTAIN_VERB_RE = re.compile(
    r"(?:(?:这次)?经\s*(?P<source>[a-z_]+)\s*)?"
    r"(?P<verb>拿到|收到|取得|获得|收获|取出|压出|做出|制成|产出|炼出|烧出|烧成)"
)
_PAIR_RE = re.compile(rf"(?P<count>{_COUNT})\s*{_UNIT}\s*(?P<item>[^\s，。；、,.;!?！？和及与｜]+)")
_PAIR_OPT_RE = re.compile(rf"(?P<count>{_COUNT})\s*(?P<unit>{_UNIT})?\s*(?P<item>[^\s，。；、,.;!?！？和及与｜]*)?")
_HELD_MARKER_RE = re.compile(r"(?:身上现在有|身上有|背包里有|背包里|库存有|库存|手上有|手里有|还剩|持有)\s*")
_INTERACT_RE = re.compile(r"确认生效|交互成功|交互了|生效了|使用成功|操作成功|交互确认|作用成功")
_PLACE_RE = re.compile(
    r"摆放|摆下|放下|放置|安放|装上|安装|埋下|铺上|种下|立起|搭起|搭建|砌好|插好"
    r"|装在工作|装在|放在|放到|摆在|摆到|搭在|建在|铺在|立在|种在|放好|装好|摆好"
)
_POWER_RE = re.compile(r"通电|供电|有电|电量|能量已")
_CONNECT_RE = re.compile(r"连接|接通|连通|连上|接上|已经接着|接好|接入|网络通了|贴住|贴着")
_RUN_RE = re.compile(r"(?:正在)?(?:运行|运转|工作中)|在转|转起来|转速")
_DELIVERY_RE = re.compile(r"(?:朝\s*\S+\s*扔出了|存进|存入|交给了|交付了)")
_PLACEHOLDER_ITEM_RE = re.compile(rf"(?:{_COUNT})\s*{_UNIT}\s*(?P<item>[^\s，。；！？,.;!?]+)")
_CLAIM_PAIR_RE = re.compile(rf"(?P<count>{_COUNT})\s*(?P<unit>{_UNIT})\s*(?P<item>[^\s，。；、,.;!?！？和及与｜]+)?")


def _source_from_text(text: str, explicit: str = "") -> str:
    """回执没写来源时，从动作词判断它属于合成、熔炼、挖掘还是压制。"""
    source = (explicit or "").strip().lower()
    if source in _LITERAL_SOURCES:
        return source
    for pattern, hinted in _SOURCE_HINTS:
        if pattern.search(text):
            return hinted
    return ""


def _dedupe(items: Iterable[Tuple[str, int]]) -> Tuple[Tuple[str, int], ...]:
    """同物品多次出现取最后一次，保持首次出现顺序，避免同一回执重复计数。"""
    merged: dict[str, int] = {}
    order: List[str] = []
    for item, count in items:
        key = item.strip()
        if not key:
            continue
        if key not in merged:
            order.append(key)
        merged[key] = int(count)
    return tuple((key, merged[key]) for key in order)


def _claim_item_names(text: str) -> Tuple[str, ...]:
    """抽取声明里带数量的物品词，用于拦截数量相同但对象明显不符的误证。"""
    names: List[str] = []
    for match in _PLACEHOLDER_ITEM_RE.finditer(str(text or "")):
        item = match.group("item").strip().rstrip(_TRAILING_PARTICLES).strip()
        if item and item not in names:
            names.append(item)
    return tuple(names)


def _normalize_item(text: str) -> str:
    cleaned = re.sub(r"[\s，。；、,.;!?！？]+", "", str(text or "")).strip(_TRAILING_PARTICLES)
    return cleaned.casefold()


_CLAIM_ITEM_SUFFIXES = (
    "到手了",
    "到手",
    "拿到了",
    "拿到",
    "收到了",
    "收到",
    "获得了",
    "获得",
    "得到了",
    "得到",
    "完成了",
    "完成",
    "做好了",
    "做好",
    "到来了",
    "到手",
)


def _clean_claim_item(text: Optional[str]) -> Optional[str]:
    """声明里的物品词可能跟着“到手/拿到/完成”等谓语，抽出纯物品名再比对。"""
    item = (text or "").strip().rstrip(_TRAILING_PARTICLES).strip()
    if not item:
        return None
    changed = True
    while changed:
        changed = False
        for suffix in _CLAIM_ITEM_SUFFIXES:
            if item.endswith(suffix) and len(item) > len(suffix):
                item = item[: -len(suffix)].rstrip(_TRAILING_PARTICLES).strip()
                changed = True
                break
    return item or None


def _overlap_cjk(left: str, right: str) -> bool:
    if not left or not right:
        return False
    if left in right or right in left:
        return True
    return any(left[idx : idx + 2] in right for idx in range(max(0, len(left) - 1)))


def _item_match(claim_item: str, obs_item: str, evidence_text: str = "") -> bool:
    """声明物品与回执物品是否可视为同一对象。

    中文名与纯英文 ID 无法在离线口径下翻译时，只认声明里的中文名确实出现在
    回执原文/目的里，或双方都有中文名且存在足够重合；不把“金锭”当成“铁锭”。
    """
    claim = _normalize_item(claim_item)
    obs = _normalize_item(obs_item)
    if not claim or not obs:
        return not claim or not obs
    if claim == obs or claim in obs or obs in claim:
        return True
    claim_short = claim.removeprefix("minecraft:")
    obs_short = obs.removeprefix("minecraft:")
    if claim_short == obs_short or claim_short in obs_short or obs_short in claim_short:
        return True
    if re.search(r"[\u4e00-\u9fff]", claim) and re.search(r"[\u4e00-\u9fff]", obs):
        return _overlap_cjk(claim, obs)
    if not re.search(r"[a-z]", claim) and re.search(r"[\u4e00-\u9fff]", claim):
        evidence = str(evidence_text or "")
        chars = [ch for ch in claim if ch not in _TRAILING_PARTICLES and ch not in _SUBJECT_WEAK_CHARS]
        return bool(chars) and all(ch in evidence for ch in chars)
    if not re.search(r"[a-z]", obs) and re.search(r"[\u4e00-\u9fff]", obs):
        return bool(claim) and claim in evidence_text
    return False


def parse_evidence(message: str, *, event_type: str = "", purpose: str = "") -> Tuple[EvidenceObservation, ...]:
    """把一条回执/事件正文解析成观察列表；认不出时返回空元组，交回原规则。"""
    text = " ".join(str(message or "").split())
    if not text:
        return ()
    if text.startswith(_SELF_PREFIX):
        return tuple(_parse_self_observation(text))
    clauses = _evidence_clauses(text)
    if not clauses:
        return ()
    combined = f"{text} {purpose}".strip()

    observations: List[EvidenceObservation] = []
    obtained: List[Tuple[str, int]] = []
    last_item = ""
    for clause in clauses:
        for verb_match in _OBTAIN_VERB_RE.finditer(clause):
            if is_negated_at(clause, verb_match.start()):
                continue
            tail = clause[verb_match.end() :]
            source = _source_from_text(combined, verb_match.group("source") or "")
            verb = verb_match.group("verb")
            action = (
                EVIDENCE_PRODUCE
                if verb in ("压出", "做出", "制成", "产出", "炼出", "烧出", "烧成") or source in _PRODUCTION_SOURCES
                else EVIDENCE_OBTAIN
            )
            for pair in _PAIR_RE.finditer(tail):
                count = _to_int(pair.group("count"))
                item = pair.group("item").strip().rstrip(_TRAILING_PARTICLES)
                if count is None or count <= 0 or not item:
                    continue
                obtained.append((item, count))
                last_item = item
                observations.append(EvidenceObservation(action=action, items=((item, count),), source=source, raw=text))

    held_items: List[Tuple[str, int]] = []
    for clause in clauses:
        for marker in _HELD_MARKER_RE.finditer(clause):
            if is_negated_at(clause, marker.start()):
                continue
            tail = clause[marker.end() :]
            if not tail.strip():
                continue
            for pair in _PAIR_OPT_RE.finditer(tail):
                count = _to_int(pair.group("count"))
                item = (pair.group("item") or "").strip().rstrip(_TRAILING_PARTICLES)
                if count is None or count <= 0:
                    continue
                if not item:
                    item = last_item
                if not item:
                    continue
                held_items.append((item, count))
    if held_items:
        observations.append(
            EvidenceObservation(
                action=EVIDENCE_HOLD,
                items=tuple(_dedupe(obtained)),
                held=_dedupe(held_items),
                source="receipt",
                raw=text,
            )
        )
    if observations:
        return tuple(observations)

    if _positive_match(_DELIVERY_RE, clauses) or (event_type == "item_delivery" and clauses):
        return (EvidenceObservation(action=EVIDENCE_DELIVERY, raw=text),)
    if _positive_match(_INTERACT_RE, clauses):
        return (EvidenceObservation(action=EVIDENCE_INTERACTION, raw=text),)
    if _positive_match(_PLACE_RE, clauses):
        return (EvidenceObservation(action=EVIDENCE_PLACE, raw=text),)
    if _positive_match(_POWER_RE, clauses):
        return (EvidenceObservation(action=EVIDENCE_POWER, raw=text),)
    if _positive_match(_CONNECT_RE, clauses):
        return (EvidenceObservation(action=EVIDENCE_CONNECT, raw=text),)
    if _positive_match(_RUN_RE, clauses):
        return (EvidenceObservation(action=EVIDENCE_RUN, raw=text),)
    return ()


@dataclass(frozen=True)
class _ClaimProfile:
    """一次核对从对外声明里认出的动作类别、数量与范围措辞。"""

    produces: bool
    obtains: bool
    holds: bool
    places: bool
    connects: bool
    powers: bool
    interacts: bool
    scoped: bool
    quantities: Tuple[int, ...]
    scope_terms: Tuple[str, ...]


def _positive_any(pattern: re.Pattern[str], clause: str) -> bool:
    return has_positive_match(pattern, clause)


def _claim_quantities(text: str) -> Tuple[int, ...]:
    """抽取声明里的数量，含“两根”“铜线×2”这类写法；单位缺省时也保留数字供数量冲突判断。"""
    numbers: List[int] = []
    for match in _MULTIPLY_QUANTITY_RE.finditer(text):
        count = _to_int(match.group("count"))
        if count is not None and count > 0:
            numbers.append(count)
    for match in _CLAIM_QUANTITY_RE.finditer(text):
        before = text[max(0, match.start() - 2) : match.start()]
        after = text[match.end() : match.end() + 2]
        if "第" in before or after.startswith(("分钟", "秒", "小时", "格", "天")):
            continue
        count = _to_int(match.group("count"))
        if count is not None and count > 0:
            numbers.append(count)
    return tuple(dict.fromkeys(numbers))


def _classify_claim(text: str) -> _ClaimProfile:
    raw = str(text or "")
    scope_terms = tuple(dict.fromkeys(match.group(0) for match in _CLAIM_SCOPE_RE.finditer(raw)))
    return _ClaimProfile(
        produces=_positive_any(_CLAIM_PRODUCE_RE, raw),
        obtains=_positive_any(_CLAIM_OBTAIN_RE, raw),
        holds=_positive_any(_CLAIM_HOLD_RE, raw),
        places=_positive_any(_CLAIM_PLACE_RE, raw),
        connects=_positive_any(_CLAIM_CONNECT_RE, raw),
        powers=_positive_any(_CLAIM_POWER_RE, raw),
        interacts=_positive_any(_CLAIM_INTERACT_RE, raw),
        scoped=bool(scope_terms),
        quantities=_claim_quantities(raw),
        scope_terms=scope_terms,
    )


def _check_scope(claim: _ClaimProfile, raw_text: str) -> Optional[EvidenceAssessment]:
    """范围性声明需要记录本身也给出同等范围，单条局部动作不能撑住“基本都…”的说法。"""
    if not claim.scoped:
        return None
    if any(term in raw_text for term in claim.scope_terms):
        return None
    return EvidenceAssessment("partial", f"声明含范围词（{'、'.join(claim.scope_terms)}），记录只证明局部")


def _claim_pairs(clause: str, *, default_action: str) -> List[Tuple[str, Optional[int], Optional[str]]]:
    """从分句里抽 (动作, 数量, 物品)；数量后的动作按离它最近的动作词归类，多个物品继承前一项动作。"""
    pairs: List[Tuple[str, Optional[int], Optional[str]]] = []
    previous_end = 0
    current_action = default_action
    for match in _CLAIM_PAIR_RE.finditer(clause):
        count = _to_int(match.group("count"))
        item = _clean_claim_item(match.group("item"))
        if count is None or count <= 0:
            previous_end = match.end()
            continue
        before = clause[match.start() - 2 : match.start()]
        after = clause[match.end() : match.end() + 2]
        if "第" in before or after.startswith(("分钟", "秒", "小时", "格", "天")):
            previous_end = match.end()
            continue
        segment = clause[previous_end : match.start()]
        action = ""
        for candidate, pattern in (
            ("hold", _CLAIM_HOLD_RE),
            ("produce", _CLAIM_PRODUCE_RE),
            ("obtain", _CLAIM_OBTAIN_RE),
            ("place", _CLAIM_PLACE_RE),
            ("connect", _CLAIM_CONNECT_RE),
            ("power", _CLAIM_POWER_RE),
            ("interact", _CLAIM_INTERACT_RE),
        ):
            if has_positive_match(pattern, segment):
                action = candidate
                break
        if not action:
            action = current_action
        current_action = action
        pairs.append((action, count, item))
        previous_end = match.end()
    return pairs


def _obs_pairs(observation: EvidenceObservation, *, want_held: bool) -> Tuple[Tuple[str, int], ...]:
    if want_held and observation.held:
        return observation.held
    if observation.items:
        return observation.items
    return observation.held


def _item_conflict(claim_item: Optional[str], obs_items: Sequence[str], evidence_text: str) -> bool:
    """判定声明物品与回执物品是否构成词面可判的硬冲突。

    中文别名（如“栏柱”对“橡木栅栏”）与真捏造在词面无法区分，一律走软指引；
    出口闸门在每次解说提交都过检，捏造物换不出回执名仍无法出口。
    英文注册 ID 声明对不上回执时词面即可判定，按硬冲突拒回。
    """
    if not claim_item or not obs_items:
        return False
    if any(_item_match(claim_item, item, evidence_text) for item in obs_items):
        return False
    # 中文对中文对不上不判硬冲突：别名与捏造在词面无法区分，交软指引让模型按回执名重写
    if re.search(r"[\u4e00-\u9fff]", claim_item) and any(re.search(r"[\u4e00-\u9fff]", item) for item in obs_items):
        return False
    # 英文物品 ID 与中文名无法离线翻译时只是无法核对，不直接判冲突；双方都是英文 ID 才直接比较
    if re.search(r"[A-Za-z]", claim_item) or ":" in claim_item:
        return True
    return False


def _match_pairs(
    claim_pairs: Sequence[Tuple[Optional[int], Optional[str]]],
    record_pairs: Sequence[Tuple[str, int]],
    evidence_text: str,
    *,
    missing_message: str,
    mismatch_message: str,
) -> Optional[EvidenceAssessment]:
    if not record_pairs:
        return EvidenceAssessment("insufficient", missing_message)
    all_items = [item for item, _ in record_pairs]
    for count, item in claim_pairs:
        item_hits = (
            [
                (obs_item, obs_count)
                for obs_item, obs_count in record_pairs
                if _item_match(item, obs_item, evidence_text)
            ]
            if item
            else list(record_pairs)
        )
        if not item_hits:
            if _item_conflict(item, all_items, evidence_text):
                return EvidenceAssessment("contradicted", "回执里的物品与声明不一致")
            shown = "、".join(dict.fromkeys(all_items[:3]))
            if len(all_items) > 3:
                shown += " 等"
            return EvidenceAssessment(
                "partial",
                f"回执里记的物品名是 {shown}，声明里写的是「{item}」，两种叫法对不上、没法自动核对；"
                "换回执里的物品名或换一句引文再试",
            )
        if count is not None:
            if any(obs_count == count for _, obs_count in item_hits):
                continue
            return EvidenceAssessment("contradicted", mismatch_message)
    return None


def _assess_pair_claim(
    clause: str,
    profile: _ClaimProfile,
    pairs: Sequence[Tuple[str, Optional[int], Optional[str]]],
    observations: Sequence[EvidenceObservation],
    *,
    evidence_text: str,
    raw_text: str,
    default_action: str,
) -> Optional[EvidenceAssessment]:
    actions = {observation.action for observation in observations}
    weak_only = actions <= {EVIDENCE_INTERACTION, EVIDENCE_PLACE, EVIDENCE_POWER, EVIDENCE_CONNECT, EVIDENCE_RUN}
    groups: dict[str, List[Tuple[Optional[int], Optional[str]]]] = {}
    for action, count, item in pairs:
        groups.setdefault(action, []).append((count, item))
    if not groups:
        action = default_action if default_action in ("produce", "obtain", "hold") else ""
        if action:
            groups[action] = [(None, None)]
    for action, group in groups.items():
        if action in ("produce", "obtain"):
            wants_produce = action == "produce"
            strong_pool = [
                item
                for item in observations
                if item.action in (EVIDENCE_PRODUCE, EVIDENCE_COMPLETE)
                or (item.action == EVIDENCE_OBTAIN and item.source in _PRODUCTION_SOURCES)
            ]
            if not wants_produce:
                strong_pool = [
                    item
                    for item in observations
                    if item.action in (EVIDENCE_PRODUCE, EVIDENCE_OBTAIN, EVIDENCE_COMPLETE)
                ]
            if not strong_pool:
                if weak_only:
                    return EvidenceAssessment("insufficient", "只有交互/放置/供电类回执，不能证明获得了产物")
                return EvidenceAssessment("insufficient", "回执没有包含获得或生产产物的动作")
            source_ok_records: List[EvidenceObservation] = []
            for observation in strong_pool:
                source_ok = True
                if wants_produce:
                    if "炼" in clause or "烧" in clause:
                        source_ok = observation.source in ("smelt", "", "craft")
                    elif "压" in clause:
                        source_ok = observation.source in ("press", "", "craft")
                    elif "合成" in clause:
                        source_ok = observation.source in ("craft", "", "manufacture")
                    elif observation.source == "mine":
                        source_ok = False
                if source_ok:
                    source_ok_records.append(observation)
            if not source_ok_records:
                return EvidenceAssessment("partial", "回执来源与声明的加工方式不一致")
            record_pairs = [
                pair for observation in source_ok_records for pair in _obs_pairs(observation, want_held=False)
            ]
            assessment = _match_pairs(
                group,
                record_pairs,
                evidence_text,
                missing_message="回执没有包含获得或生产产物的动作",
                mismatch_message="回执数量与声明不一致",
            )
            if assessment is not None:
                return assessment
        elif action == "hold":
            hold_pool = [
                observation for observation in observations if observation.action == EVIDENCE_HOLD or observation.held
            ]
            if not hold_pool:
                if weak_only:
                    return EvidenceAssessment("insufficient", "没有背包/持有读数，不能证明当前持有")
                return EvidenceAssessment("insufficient", "回执没有当前持有读数")
            record_pairs = [pair for observation in hold_pool for pair in _obs_pairs(observation, want_held=True)]
            assessment = _match_pairs(
                group,
                record_pairs,
                evidence_text,
                missing_message="回执没有当前持有读数",
                mismatch_message="持有数量与声明不一致",
            )
            if assessment is not None:
                return assessment
    return None


def _evidence_subject_text(raw_text: str, purpose: str, observations: Sequence[EvidenceObservation]) -> str:
    extras = [str(observation.raw or "") for observation in observations if observation.raw]
    return " ".join([str(raw_text or ""), str(purpose or ""), *extras]).strip()


def _assess_clause(
    clause: str,
    profile: _ClaimProfile,
    observations: Sequence[EvidenceObservation],
    *,
    raw_text: str,
    purpose: str,
    evidence_text: str,
) -> Optional[EvidenceAssessment]:
    wants_produce = profile.produces
    wants_obtain = profile.obtains
    wants_hold = profile.holds
    wants_place = profile.places
    wants_connect = profile.connects
    wants_power = profile.powers
    wants_interact = profile.interacts
    generic_completion = bool(_CLAIM_COMPLETE_RE.search(clause))
    if not any(
        (wants_produce, wants_obtain, wants_hold, wants_place, wants_connect, wants_power, wants_interact)
    ) and not (profile.scoped and generic_completion):
        return None
    scope = _check_scope(profile, evidence_text)
    if scope is not None:
        return scope
    if not any((wants_produce, wants_obtain, wants_hold, wants_place, wants_connect, wants_power, wants_interact)):
        return None
    actions = {item.action for item in observations}
    if EVIDENCE_COMPLETE in actions or EVIDENCE_DELIVERY in actions:
        return None
    default_action = (
        "produce"
        if wants_produce
        else "obtain"
        if wants_obtain
        else "hold"
        if wants_hold
        else "place"
        if wants_place
        else "connect"
        if wants_connect
        else "power"
        if wants_power
        else "interact"
    )
    pairs = _claim_pairs(clause, default_action=default_action)
    if pairs:
        assessment = _assess_pair_claim(
            clause,
            profile,
            pairs,
            observations,
            evidence_text=evidence_text,
            raw_text=raw_text,
            default_action=default_action,
        )
        if assessment is not None:
            return assessment
    else:
        counts = profile.quantities
        strong_pool = [
            item for item in observations if item.action in (EVIDENCE_PRODUCE, EVIDENCE_OBTAIN, EVIDENCE_COMPLETE)
        ]
        if wants_produce:
            strong_pool = [
                item
                for item in strong_pool
                if item.action in (EVIDENCE_PRODUCE, EVIDENCE_COMPLETE)
                or (item.action == EVIDENCE_OBTAIN and item.source in _PRODUCTION_SOURCES)
            ]
        if wants_produce or wants_obtain:
            if not strong_pool:
                weak_only = actions <= {
                    EVIDENCE_INTERACTION,
                    EVIDENCE_PLACE,
                    EVIDENCE_POWER,
                    EVIDENCE_CONNECT,
                    EVIDENCE_RUN,
                }
                if weak_only:
                    return EvidenceAssessment("insufficient", "只有交互/放置/供电类回执，不能证明获得了产物")
                return EvidenceAssessment("insufficient", "回执没有包含获得或生产产物的动作")
            if counts:
                available = {
                    count for observation in strong_pool for _, count in _obs_pairs(observation, want_held=False)
                }
                if not available:
                    return EvidenceAssessment("partial", "回执未给出声明所需的数量")
                if not all(number in available for number in counts):
                    return EvidenceAssessment("contradicted", "回执数量与声明不一致")
        if wants_hold:
            hold_pool = [item for item in observations if item.action == EVIDENCE_HOLD or item.held]
            if not hold_pool:
                weak_only = actions <= {
                    EVIDENCE_INTERACTION,
                    EVIDENCE_PLACE,
                    EVIDENCE_POWER,
                    EVIDENCE_CONNECT,
                    EVIDENCE_RUN,
                }
                if weak_only:
                    return EvidenceAssessment("insufficient", "没有背包/持有读数，不能证明当前持有")
                return EvidenceAssessment("insufficient", "回执没有当前持有读数")
            if counts:
                held_counts = {
                    count for observation in hold_pool for _, count in _obs_pairs(observation, want_held=True)
                }
                if not any(number in held_counts for number in counts):
                    return EvidenceAssessment("contradicted", "持有数量与声明不一致")
    subject_clause = clause
    for _, _, item in pairs:
        if item:
            subject_clause = subject_clause.replace(item, " ")
    if (
        wants_place or wants_connect or wants_power or wants_interact or wants_produce or wants_obtain or wants_hold
    ) and not _subject_overlaps(subject_clause, evidence_text):
        return EvidenceAssessment("partial", "回执没有证明声明里的同一个对象")
    if wants_produce or wants_obtain or wants_hold:
        return EvidenceAssessment("confirmed")
    expected_action: Optional[str] = None
    if wants_place:
        expected_action = EVIDENCE_PLACE
    elif wants_connect:
        expected_action = EVIDENCE_CONNECT
    elif wants_power:
        expected_action = EVIDENCE_POWER
    elif wants_interact:
        expected_action = EVIDENCE_INTERACTION
    if expected_action is not None:
        if profile.quantities:
            evidence_numbers = _claim_quantities(evidence_text)
            if not evidence_numbers or not all(number in evidence_numbers for number in profile.quantities):
                return EvidenceAssessment("partial", "回执未给出声明所需的数量或范围")
        if expected_action in actions:
            return EvidenceAssessment("confirmed")
        weak_only = actions <= {
            EVIDENCE_INTERACTION,
            EVIDENCE_PLACE,
            EVIDENCE_POWER,
            EVIDENCE_CONNECT,
            EVIDENCE_RUN,
        }
        if weak_only:
            return EvidenceAssessment("contradicted", "回执动作与声明不一致")
        return EvidenceAssessment("insufficient", "回执没有对应的动作")
    return None


def assess_claim(
    claim_text: str,
    observations: Sequence[EvidenceObservation],
    *,
    raw_text: str = "",
    purpose: str = "",
) -> Optional[EvidenceAssessment]:
    """核对声明与结构化观察；没有任何可核对动作时返回 None，交回文字规则。

    疑问、假设、计划、进行中与转述他人的分句不当作本人已完成的宣称；同一句
    有多个状态时逐分句核对，全部可核对分句都证实才返回 confirmed。
    """
    if not observations:
        return None
    claim_clauses = asserted_claim_clauses(claim_text)
    if not claim_clauses:
        return None
    evidence_text = _evidence_subject_text(raw_text, purpose, observations)
    any_claim = False
    for clause in claim_clauses:
        profile = _classify_claim(clause)
        assessment = _assess_clause(
            clause,
            profile,
            observations,
            raw_text=raw_text,
            purpose=purpose,
            evidence_text=evidence_text,
        )
        if assessment is None:
            continue
        any_claim = True
        if assessment.status != "confirmed":
            return assessment
    if not any_claim:
        return None
    return EvidenceAssessment("confirmed")
