"""解说要点与对外事实的轻量核对：证据强度、计划一致性、已播事实更正。

解说写的是实话，但时点容易被误解：刚放置完就说"接通了"、桶变空就说"机器进水了"、
有电就说"正常生产"、互动成功就说"产物拿到了"；或者本步实际改下的目标是赶路，
解说还沿用上一步想好的"死回重生点"打算。这里把解说提交前的事实核对与已播事实的
矛盾提醒收在一处：

- :func:`review_commentary` 对事实类断言复用统一证据解析，没有对应强度的回执就拒回，
  并把本步实际将下达的目标与死亡/重生类打算比对；疑问、假设、计划、否定和转述他人
  不作为本人已完成宣称送进证据核对；
- :class:`OutspokenClaimLedger` 只在后续回执与已播要点真正矛盾时提示一次自然更正，
  状态变化或无关紧要的口头出入不逐条审计，也不重复提醒。
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass
from typing import Deque, Iterable, List, Optional, Sequence

from src.modules.storage.evidence import (
    EVIDENCE_COMPLETE,
    EVIDENCE_HOLD,
    EVIDENCE_INTERACTION,
    EVIDENCE_OBTAIN,
    EVIDENCE_PRODUCE,
    EvidenceObservation,
    assess_claim,
    declarative_clauses,
    evidence_clauses,
    has_positive_match,
    is_negated_at,
    is_speculative_clause,
    meaningful_tokens,
    parse_evidence,
)

__all__ = [
    "OutspokenClaim",
    "OutspokenClaimLedger",
    "review_commentary",
]

_DEATH_PLAN_RE = re.compile(r"死回|寻死|自杀|回家死|回重生点|重生回")
_DEATH_PAST_RE = re.compile(r"已经(?:死|重生)|刚刚(?:死|重生)|死回来了|已经回到(?:营地|家|床边)|重生完了")
# 只有指向设备供水或明确描述水的注入结果时才核对。动作与地点交界处也可能恰好连成“进水”。
_WATER_CLAIM_RE = re.compile(
    r"(?:机器|设备|分离器|容器|水箱|水槽|管道|锅炉)(?:已经|正在|开始|里有|已)?(?:进水|通水|注水|有水)"
    r"|水(?:已经|已)?(?:灌进|倒入|倒进|注入|加到)|加满水|能接流体"
)
_PRODUCTION_RUN_RE = re.compile(r"正常生产|稳定产出|正常运转|正在产出|开始产出|已经出产|正常出料")
_WATER_RECEIPT_RE = re.compile(r"进水|灌水|灌进|倒入|倒进|注入|注水|通水|水通|加满水|流体进了|流体进入|水流进")
_WATER_RECEIPT_DEFICIT_RE = re.compile(r"只差|缺少|不够|尚未|还没|没有|未能|无法|需要")
_PRODUCTION_SOURCES = frozenset({"craft", "smelt", "press", "manufacture"})
_HOLD_CLAIM_RE = re.compile(r"背包|身上|库存|手里|持有")
_OUTPUT_VERB_RE = re.compile(r"炼出|烧出|压出|做出|合成|制成|产出|拿到|收到|获得|得到|捡到|取到|收获")
_CONNECT_CLAIM_RE = re.compile(r"接通|连通|连上|连接|接上|网络通|贴住|贴着")
_CONNECT_DENIAL_RE = re.compile(
    r"没贴着|未贴着|没贴住|未贴住|没接上|未接上|未接通|没接通|没有接通|没连通|未连通|没连接|未连接"
)
_WATER_DENIAL_RE = re.compile(r"没进水|未进水|没有进水|没灌进|未灌进|没灌水|未灌水|没有水|缺水|差水|只差.{0,8}水")
_PLACE_DENIAL_RE = re.compile(r"没贴着|未贴着|没贴住|未贴住|孤零零|悬空|没装上|未装上|没装到|未装到")
_WEAK_PROBE = (EvidenceObservation(action=EVIDENCE_INTERACTION, raw="probe"),)


def _observation_texts(evidence_texts: Iterable[str]) -> List[EvidenceObservation]:
    observations: List[EvidenceObservation] = []
    for text in evidence_texts:
        observations.extend(parse_evidence(str(text or "")))
    return observations


def _clause_has_assertion(clause: str, *, include_production: bool = True) -> bool:
    """一个分句是否包含正向、可核对的事实断言（不含疑问/否定/计划分句）。"""
    if has_positive_match(_WATER_CLAIM_RE, clause):
        return True
    if include_production and has_positive_match(_PRODUCTION_RUN_RE, clause):
        return True
    return assess_claim(clause, _WEAK_PROBE) is not None


def _assertive_clauses(text: str) -> List[str]:
    clauses: List[str] = []
    for clause in declarative_clauses(text):
        # “正在正常生产/正在进水”是当前状态断言，必须核对；但“正在把漏斗接上”这类
        # 进行中的完成说法不按已完成验证。
        if has_positive_match(_WATER_CLAIM_RE, clause) or has_positive_match(_PRODUCTION_RUN_RE, clause):
            if not is_speculative_clause(clause, include_ongoing=False):
                clauses.append(clause)
            continue
        if is_speculative_clause(clause, include_ongoing=True):
            continue
        if _clause_has_assertion(clause):
            clauses.append(clause)
    return clauses


def _water_receipts(evidence_texts: Iterable[str]) -> List[str]:
    receipts: List[str] = []
    for text in evidence_texts:
        for clause in evidence_clauses(str(text or "")):
            if _WATER_RECEIPT_DEFICIT_RE.search(clause):
                continue
            if has_positive_match(_WATER_RECEIPT_RE, clause):
                receipts.append(clause)
    return receipts


def _production_receipts(observations: Sequence[EvidenceObservation]) -> List[EvidenceObservation]:
    return [
        item
        for item in observations
        if item.action in (EVIDENCE_PRODUCE, EVIDENCE_OBTAIN, EVIDENCE_COMPLETE)
        and (item.action == EVIDENCE_PRODUCE or item.source in _PRODUCTION_SOURCES)
    ]


def _shares_object(claim_text: str, evidence_text: str) -> bool:
    claim_tokens = meaningful_tokens(claim_text)
    evidence_tokens = meaningful_tokens(evidence_text, strip_actions=False)
    if not claim_tokens or not evidence_tokens:
        return True
    shared = claim_tokens & evidence_tokens
    if len(claim_tokens) == 1:
        return bool(shared)
    return len(shared) * 2 > len(claim_tokens)


def _planned_abilities(step_goals: Sequence[str]) -> set[str]:
    return {str(item or "").strip().rsplit(":", 1)[-1].lower() for item in step_goals if str(item or "").strip()}


def review_commentary(
    summary: str,
    *,
    evidence_texts: Sequence[str] = (),
    step_goals: Sequence[str] = (),
    active_goals: Sequence[str] = (),
    recent_death: bool = False,
) -> Optional[str]:
    """提交 ``framework_commentary`` 前核对要点；需要重写时返回给模型的拒回原因。"""
    text = str(summary or "").strip()
    if not text:
        return None
    abilities = _planned_abilities(step_goals)
    death_text = "，".join(
        clause
        for clause in declarative_clauses(text)
        if any(not is_negated_at(clause, match.start()) for match in _DEATH_PLAN_RE.finditer(clause))
    )
    if death_text and _DEATH_PLAN_RE.search(death_text):
        if _DEATH_PAST_RE.search(death_text) and not recent_death and "suicide" not in abilities:
            return (
                "解说不受理：说了已经死回/重生，但最近没有死亡或重生回执。"
                "还没发生就按打算讲，实际结果以回执为准；按这一步真实要做的动作重写。"
            )
        if abilities and "suicide" not in abilities:
            return (
                "解说不受理：要点里说是要死回/寻死/回重生点，但这一步实际要下达的目标不是 suicide；"
                "后续叙述不能沿用已经改掉的旧打算，按这一步实际目标重写解说或先按打算执行。"
            )
        tracked = _planned_abilities(active_goals)
        if not abilities and tracked and "suicide" not in tracked:
            running = "、".join(sorted(tracked))
            return (
                f"解说不受理：要点里说要死回/寻死/回重生点，但当前正在执行的是 {running}，"
                "这一步也没有下达 suicide 目标；不要沿用已经改掉的旧打算，按当前实际动作重写解说。"
            )
    positive_clauses = _assertive_clauses(text)
    if not positive_clauses:
        return None
    positive_text = "，".join(positive_clauses)
    combined_evidence = "\n".join(str(item or "") for item in evidence_texts)
    observations = _observation_texts(evidence_texts)
    water_claims = [clause for clause in positive_clauses if has_positive_match(_WATER_CLAIM_RE, clause)]
    if water_claims:
        water_text = "，".join(water_claims)
        water_receipts = _water_receipts(evidence_texts)
        if not water_receipts or not any(_shares_object(water_text, item) for item in water_receipts):
            return (
                "解说不受理：还没有机器进水/通水的回执（例如只看到桶变空不等于机器已经进水）。"
                "先查机器界面或对应目标结果，按已确认的事实改说。"
            )
    production_claims = [clause for clause in positive_clauses if has_positive_match(_PRODUCTION_RUN_RE, clause)]
    if production_claims:
        production_text = "，".join(production_claims)
        if not _production_receipts(observations) or not _shares_object(production_text, combined_evidence):
            return (
                "解说不受理：还没有正常生产/出料的回执（有电、放着方块或交互成功都不等于正在产出）。"
                "先看产物或机器运行回执再讲。"
            )
    probe = assess_claim(positive_text, _WEAK_PROBE)
    if probe is None:
        return None
    if not observations:
        if combined_evidence.strip():
            return (
                "解说不受理：要点里的完成/产物/连接类说法没有对应强度的回执支持。"
                "请按最近目标结果原样表述，未确认的用打算或进行中说法。"
            )
        return (
            "解说不受理：要点里的完成/产物/连接类说法还没有回执。"
            "打算或正在进行的事按当前阶段说，等对应目标结果回来再讲已做成。"
        )
    assessment = assess_claim(positive_text, observations, raw_text=combined_evidence)
    if assessment is None:
        return None
    if assessment.status == "confirmed":
        return None
    return (
        f"解说不受理：{assessment.reason or '要点与最新回执不一致'}。"
        "只按已经核实的事实说；未确认的改成打算/进行中，等对应回执回来再讲。"
    )


@dataclass
class OutspokenClaim:
    """一条已向观众表达过的重要事实要点。"""

    text: str
    at_ms: int
    notified: bool = False
    corrected: bool = False


class OutspokenClaimLedger:
    """最近已播要点的有限记录：只对后续证据真正矛盾的说法提醒一次自然更正。"""

    def __init__(self, max_claims: int = 24) -> None:
        self._claims: Deque[OutspokenClaim] = deque(maxlen=max(1, int(max_claims)))

    def record_spoken(self, text: str, *, at_ms: int, correction: bool = False) -> None:
        content = str(text or "").strip()
        if not content:
            return
        if correction:
            for claim in self._claims:
                if not claim.corrected:
                    claim.corrected = True
            return
        if not _assertive_clauses(content):
            return
        self._claims.append(OutspokenClaim(text=content, at_ms=int(at_ms)))

    def scan_evidence(self, evidence_texts: Sequence[str], *, now_ms: int) -> List[str]:
        """用新回执核对已播要点；只对明确矛盾的要点各提醒一次。"""
        observations = _observation_texts(evidence_texts)
        combined = "\n".join(str(item or "") for item in evidence_texts)
        notices: List[str] = []
        for claim in self._claims:
            if claim.corrected or claim.notified:
                continue
            denial_reason = self._denial_reason(claim.text, combined)
            if denial_reason:
                claim.notified = True
                notices.append(self._correction_notice(claim.text, denial_reason))
                continue
            if not observations:
                continue
            if (
                _HOLD_CLAIM_RE.search(claim.text)
                and not _OUTPUT_VERB_RE.search(claim.text)
                and any(observation.action == EVIDENCE_HOLD or observation.held for observation in observations)
            ):
                continue
            assessment = assess_claim(claim.text, observations, raw_text=combined)
            if assessment is None or assessment.status != "contradicted":
                continue
            claim.notified = True
            notices.append(self._correction_notice(claim.text, assessment.reason))
        return notices

    @staticmethod
    def _denial_reason(claim_text: str, evidence_text: str) -> str:
        """识别“放上了但根本没贴着”这类直接否定，避免弱证据解析漏掉现场矛盾。"""
        if _CONNECT_CLAIM_RE.search(claim_text) and _CONNECT_DENIAL_RE.search(evidence_text):
            return "后续现场回执明确说没有贴着/接通"
        if _WATER_CLAIM_RE.search(claim_text) and _WATER_DENIAL_RE.search(evidence_text):
            return "后续现场回执显示机器仍缺水或没有进水"
        if re.search(r"装好|装到|装上|放好|摆好|贴住|贴着", claim_text) and _PLACE_DENIAL_RE.search(evidence_text):
            return "后续现场回执明确说没有贴住/悬空"
        return ""

    @staticmethod
    def _correction_notice(claim_text: str, reason: str) -> str:
        return (
            f"[已播事实核对] 你此前向观众讲过「{claim_text[:80]}」，最新回执与它矛盾（{reason}）。"
            "如果这句话当时确实对外表达了错误结果，请结合当前现场用 framework_commentary(correction=True) "
            "自然更正一次；若只是资源/状态随后变化或无关紧要的细节差异，不必逐条纠正。"
        )

    def clear(self) -> None:
        self._claims.clear()
