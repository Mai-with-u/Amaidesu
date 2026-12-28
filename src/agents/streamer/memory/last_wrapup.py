"""开播【上次收尾】（D2-2）：用确定性记录数据拼出上一正式场收工时的实况，不依赖下播整理。

只在开播头两窗（或到本场第一件委派受理为止）注入参考段，不改动系统提示词前缀缓存：
- 上一场最后在哪个存档（对比眼下所在存档）；
- 下播时还在做、待办或搁下的委派及状态；
- 下播前最后播出的几句台词；
- 上一场已整理完成时，再附上那一场新登记的承诺；还没整理完则明确注明"上一场的事还没整理，下面只有记录"。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Dict, List, Mapping, Optional, Sequence, Tuple

from src.agents.minecraft.delegation_records import (
    LIVE_END_NOT_STARTED_TEXT,
    LIVE_END_SHELVED_PROGRESS_MARK,
)
from src.agents.streamer.delegation_posture import (
    DelegationPosture,
    posture_of_delegation_record,
    posture_of_task_status,
    was_queued,
)
from src.modules.logging import get_logger
from src.modules.storage.models.events import DelegationRecord, GameSaveSpan
from src.modules.storage.models.memory import Commitment
from src.modules.types.game_save import GameSave
from src.modules.types.session_kind import SESSION_KIND_LIVE, SessionKind

from .render import render_commitment_number
from .saves import SavePlace, place_of

if TYPE_CHECKING:
    from src.modules.storage.repos import ChatRepo, CommitmentRepo, EventRepo, SessionRepo

__all__ = [
    "LAST_SPEECH_MAX_LINES",
    "LAST_WRAPUP_MAX_COMMITMENTS",
    "LAST_WRAPUP_MAX_DELEGATIONS",
    "OPENING_WRAPUP_MAX_WINDOWS",
    "UNSETTLED_PREVIOUS_NOTE",
    "LastWrapupReader",
    "LastWrapupResult",
    "build_last_wrapup",
    "classify_ending_delegation",
]

logger = get_logger("LastWrapup")

# 开播至多在前几个决策回合注入【上次收尾】（本场受理第一件委派后立即提前停注）
OPENING_WRAPUP_MAX_WINDOWS = 2
# 上一场收尾最后几句台词上限与单句字符上限
LAST_SPEECH_MAX_LINES = 3
_SPEECH_CLIP_CHARS = 80
# 下播时未完委派上限与指令字符上限
LAST_WRAPUP_MAX_DELEGATIONS = 6
_DELEGATION_CLIP_CHARS = 60
# 上一场新登记承诺展示上限
LAST_WRAPUP_MAX_COMMITMENTS = 5

_WRAPUP_HEADER = "【上次收尾】（上一场结束时的记录实况，开场接话参考；做不做看眼前）"
UNSETTLED_PREVIOUS_NOTE = "上一场的事还没整理，下面只有记录。"
_AUTO_CLOSE_PREFIX = "下播自动收尾"
_PLANNER_INITIATOR = "planner-react"


@dataclass(frozen=True)
class LastWrapupResult:
    """开播【上次收尾】成品：参考段文本与其中标了编号的承诺主键（供 Planner 放行点名）。"""

    text: str = ""
    commitment_ids: Tuple[int, ...] = ()
    previous_session_id: Optional[int] = None
    settled: bool = False


def _clip(text: str, limit: int) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else f"{flat[:limit]}…"


def classify_ending_delegation(record: DelegationRecord) -> Optional[str]:
    """判定一条委派在上一场结束时是否处于"在做 / 待办 / 搁下"，返回给人看的状态词；已结单返回 None。

    覆盖三类记录落法：
    1. 下播结算写成 ``cancelled``：在做/待办的归类看 ``prior_status`` 字段（受理行记下的下播前状态），
       搁下做到哪一句只在中文摘要里有，按 Minecraft 包下播收尾摘要的措辞读回；
    2. 进程异常中断收尾写成 ``interrupted``；
    3. 记录仍停在非终态（``accepted`` / ``running`` / ``waiting_for_decision`` / ``queued``）。
    """
    status = (record.status or "").strip()
    summary = " ".join((record.summary or "").split())
    posture = posture_of_delegation_record(record)
    if posture is DelegationPosture.QUEUED:
        return "待办"
    if posture in (DelegationPosture.IN_HAND, DelegationPosture.AWAITING_DECISION):
        return "当时在做"
    if posture is DelegationPosture.INTERRUPTED and not summary.startswith(_AUTO_CLOSE_PREFIX):
        if was_queued(record):
            return "待办"
        return "当时在做，被重启打断"
    if status in ("cancelled", "interrupted"):
        if not summary.startswith(_AUTO_CLOSE_PREFIX):
            return None
        inner = _auto_close_inner(summary)
        if posture_of_task_status(record.prior_status) is DelegationPosture.QUEUED:
            # 待办族（还没开工/搁下）按受理行的 prior_status 字段判定，不以摘要措辞为准
            if inner.startswith(LIVE_END_SHELVED_PROGRESS_MARK):
                progress = inner[len(LIVE_END_SHELVED_PROGRESS_MARK) :].strip()
                return _clip(f"待办，搁下了，做到：{progress}", _DELEGATION_CLIP_CHARS)
            if inner == LIVE_END_NOT_STARTED_TEXT:
                return LIVE_END_NOT_STARTED_TEXT
        elif inner:
            # 在做/待定夺，以及无受理行的旧行（prior_status 判不出）：沿用摘要里写好的状态词
            return _clip(inner, _DELEGATION_CLIP_CHARS)
        return "下播时未做完"
    return None


def _auto_close_inner(summary: str) -> str:
    """取下播自动收尾摘要括号里的状态词；旧版无括号格式返回空串。"""
    tail = summary[len(_AUTO_CLOSE_PREFIX) :].strip()
    if (tail.startswith("（") and tail.endswith("）")) or (tail.startswith("(") and tail.endswith(")")):
        return tail[1:-1].strip()
    return ""


def _render_last_saves(spans: Sequence[GameSaveSpan], current_saves: Mapping[str, GameSave]) -> List[str]:
    """每个游戏取上一场最后待过的那一段存档，说明和眼下所在存档是不是同一个世界。"""
    last_by_game: Dict[str, GameSaveSpan] = {}
    for span in spans:
        if span.game and span.save_id:
            last_by_game[span.game] = span
    lines: List[str] = []
    for game, span in last_by_game.items():
        label = GameSave(id=span.save_id, name=span.save_name).label
        place = place_of(game, span.save_id, current_saves)
        now = current_saves.get(game)
        if place is SavePlace.SAME:
            live_label = now.label if now is not None and now.name else label
            lines.append(f"- 上次最后在 {game}「{live_label}」（就是眼下这个存档）")
        elif place is SavePlace.OTHER:
            if now is not None and not now.known:
                lines.append(f"- 上次最后在 {game}「{label}」（{game} 眼下还没进存档）")
            elif now is not None:
                lines.append(f"- 上次最后在 {game}「{label}」（现在开着「{now.label}」，不是同一个世界）")
            else:
                lines.append(f"- 上次最后在 {game}「{label}」（不是眼下这个存档）")
        else:
            lines.append(f"- 上次最后在 {game}「{label}」")
    return lines


def _render_ending_delegations(records: Sequence[DelegationRecord]) -> List[str]:
    """筛选主播自己派的、下播时还在做或待办的委派，按受理先后列出。"""
    picked: List[Tuple[str, str, str]] = []
    for record in records:
        if record.initiator != _PLANNER_INITIATOR:
            continue
        instruction = _clip(record.instruction, _DELEGATION_CLIP_CHARS)
        if not instruction:
            continue
        state_text = classify_ending_delegation(record)
        if state_text is None:
            continue
        picked.append((record.game, state_text, instruction))
    return [
        f"- 下播时未完的游戏活（{game}·{state}）：{instruction}"
        for game, state, instruction in picked[:LAST_WRAPUP_MAX_DELEGATIONS]
    ]


def _render_new_commitments(
    rows: Sequence[Commitment],
    *,
    previous_session_id: int,
    current_saves: Mapping[str, GameSave],
) -> Tuple[List[str], List[int]]:
    """上一场已整理时，列出那一场新登记、不针对具体个人且非别的存档的未了结承诺。"""
    matched = [
        row
        for row in rows
        if row.created_session_id is not None
        and int(row.created_session_id) == int(previous_session_id)
        and not row.has_target
        and place_of(row.game, row.save_id, current_saves) is not SavePlace.OTHER
    ]
    matched.reverse()
    lines: List[str] = []
    ids: List[int] = []
    for item in matched[:LAST_WRAPUP_MAX_COMMITMENTS]:
        quote = (item.quote or "").strip()
        what = (item.what or "").strip()
        if not quote and not what:
            continue
        ref = render_commitment_number(item.id)
        text = f"「{_clip(quote, _SPEECH_CLIP_CHARS)}」" if quote else what
        lines.append(f"- 上一场答应过：[{ref}] {text}")
        ids.append(int(item.id))
    return lines, ids


class LastWrapupReader:
    """【上次收尾】读取器：构造时注入四份仓储，开播时按业务参数拼上一场的收尾实况。

    某份仓储缺省时只省掉对应的收尾项（没注入聊天仓储就没有台词行）；各项读取失败
    只跳过该项不挡整体。仓储在而方法缺会直接抛错，不做静默降级。
    """

    def __init__(
        self,
        *,
        sessions_repo: "SessionRepo",
        chat_repo: Optional["ChatRepo"] = None,
        event_repo: Optional["EventRepo"] = None,
        commitments_repo: Optional["CommitmentRepo"] = None,
    ) -> None:
        self._sessions_repo = sessions_repo
        self._chat_repo = chat_repo
        self._event_repo = event_repo
        self._commitments_repo = commitments_repo

    async def build(
        self,
        *,
        kind: SessionKind = SESSION_KIND_LIVE,
        min_session_ms: int = 0,
        live_session_id: Optional[int] = None,
        current_saves: Optional[Mapping[str, GameSave]] = None,
    ) -> LastWrapupResult:
        """用确定性记录数据拼出上一场的【上次收尾】；没有上一场或无内容时返回空结果。"""
        try:
            prev = await self._sessions_repo.latest_ended_session(
                kind=kind,
                min_duration_ms=min_session_ms,
                exclude_session_id=live_session_id,
            )
        except Exception as exc:  # noqa: BLE001 - 查不到上一场只省掉开场收尾块，不挡决策
            logger.warning(f"查上一正式场失败（省略【上次收尾】）: {exc}", exc=exc)
            return LastWrapupResult()
        if prev is None:
            return LastWrapupResult()

        prev_id = int(prev.id)
        settled = prev.settled_at_ms is not None
        saves = dict(current_saves or {})
        body: List[str] = []
        if not settled:
            body.append(UNSETTLED_PREVIOUS_NOTE)

        if self._event_repo is not None:
            try:
                spans = await self._event_repo.list_session_save_spans(live_session_id=prev_id)
                body.extend(_render_last_saves(spans, saves))
            except Exception as exc:  # noqa: BLE001 - 单项读取失败不拖垮其余收尾项
                logger.warning(f"读上一场 #{prev_id} 存档段失败（跳过存档行）: {exc}", exc=exc)
            try:
                delegations = await self._event_repo.list_session_delegations(live_session_id=prev_id)
                body.extend(_render_ending_delegations(delegations))
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"读上一场 #{prev_id} 委派记录失败（跳过委派行）: {exc}", exc=exc)

        if self._chat_repo is not None:
            try:
                speech = await self._chat_repo.list_session_speech_for_settle(live_session_id=prev_id)
                delivered = [
                    _clip(line.content, _SPEECH_CLIP_CHARS)
                    for line in speech
                    if line.dropped_at_ms is None and (line.content or "").strip()
                ]
                tail = delivered[-LAST_SPEECH_MAX_LINES:]
                if tail:
                    joined = " / ".join(f"「{item}」" for item in tail)
                    body.append(f"- 上次收尾最后说的几句：{joined}")
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"读上一场 #{prev_id} 最后几句台词失败（跳过台词行）: {exc}", exc=exc)

        commitment_ids: List[int] = []
        if settled and self._commitments_repo is not None:
            try:
                open_rows = await self._commitments_repo.list_commitments(statuses=["open"], limit=100)
                promise_lines, commitment_ids = _render_new_commitments(
                    open_rows, previous_session_id=prev_id, current_saves=saves
                )
                body.extend(promise_lines)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"读上一场 #{prev_id} 新承诺失败（跳过承诺行）: {exc}", exc=exc)

        # 若上一场已整理且四项确定性记录全空（如空场），整段省略不刷空抬头
        if settled and not body:
            return LastWrapupResult(previous_session_id=prev_id, settled=True)

        return LastWrapupResult(
            text="\n".join([_WRAPUP_HEADER, *body]),
            commitment_ids=tuple(commitment_ids),
            previous_session_id=prev_id,
            settled=settled,
        )


async def build_last_wrapup(
    *,
    sessions_repo: "SessionRepo",
    chat_repo: Optional["ChatRepo"] = None,
    event_repo: Optional["EventRepo"] = None,
    commitments_repo: Optional["CommitmentRepo"] = None,
    kind: SessionKind = SESSION_KIND_LIVE,
    min_session_ms: int = 0,
    live_session_id: Optional[int] = None,
    current_saves: Optional[Mapping[str, GameSave]] = None,
) -> LastWrapupResult:
    """用确定性记录数据拼出上一场的【上次收尾】；没有上一场或无内容时返回空结果。"""
    reader = LastWrapupReader(
        sessions_repo=sessions_repo,
        chat_repo=chat_repo,
        event_repo=event_repo,
        commitments_repo=commitments_repo,
    )
    return await reader.build(
        kind=kind,
        min_session_ms=min_session_ms,
        live_session_id=live_session_id,
        current_saves=current_saves,
    )
