"""游戏主控态的被动线索：按游戏文本与情境做非阻塞向量联想、意图关键词/FTS 兜底与社交事实防火墙。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from src.modules.logging import get_logger
from src.modules.storage.privacy import mask_names_in_text
from src.modules.types.game_save import GameSave
from src.modules.types.game_situation import GameSituation

from .cue_types import (
    _Card,
    _Round,
    _archive_superseded_reason,
    _is_excluded_text,
    _line_in_previous_session,
    _other_save,
    _score_intent_match,
    _strip_intent_stop_phrases,
)
from .passive import (
    SOURCE_PLAYER,
    SOURCE_SITUATION,
    VECTOR_MAX_QUERIES,
    VECTOR_TOP,
    ItemKey,
    SituationQuery,
    intent_content_tokens,
    query_worthy,
    vector_hits,
)
from .render import render_archive_card, render_social_fact_card
from .saves import place_note

if TYPE_CHECKING:
    from src.modules.storage.models.memory import ArchiveLine
    from src.modules.storage.models.social_facts import SocialFact
    from src.modules.storage.privacy import PrivacyService
    from src.modules.storage.repos import ArchiveRepo, SocialFactRepo
    from src.modules.storage.repos.memory_index import IndexSource

    from .cue_cards import CueCards
    from .cue_gates import CueGates
    from .search import MemorySearch

logger = get_logger("MemoryCueProvider")

# 游戏主控按意图联想允许放行的社交事实类别（仅限对行动有价值的四类，排除 her_role 与 open_question）
_GAME_LEAD_SOCIAL_FACT_KINDS: frozenset[str] = frozenset({"works", "sharing", "setting", "members"})
# 意图关键词兜底查询上限（社交事实池、单次 FTS 召回条数、无 FTS 兜底回扫场次数）
_INTENT_SOCIAL_FACT_LIMIT = 100
_INTENT_FTS_LIMIT = 8
_INTENT_RECENT_ARCHIVE_SESSIONS = 5


def is_social_fact_safe_for_game_lead(
    fact: "SocialFact",
    *,
    game: str,
    current_saves: Mapping[str, GameSave],
) -> bool:
    """判定一条游戏社交事实能否放行进游戏主控按意图联想通道（严格防弹幕投毒与存档隔离）。

    触发条件：游戏主控态拉取跨场被动线索并对社交事实候选做安全校验时调用；
    执行顺序：校验 active 状态 -> 校验同游戏与允许类别 -> 校验严格存档隔离 -> 校验防弹幕投毒依据。
    """
    normalized_game = (game or "").strip()
    if not normalized_game or fact.status != "active":
        return False
    if (fact.game or "").strip() != normalized_game:
        return False
    if fact.kind not in _GAME_LEAD_SOCIAL_FACT_KINDS:
        return False
    # 当前存档未知或未上报时 current_save_id 视为空串，仅放行整游戏通用事实（save_id == ""），
    # 严防任一带有明确 save_id 的他档事实跨档泄露
    now_save = current_saves.get(normalized_game)
    current_save_id = (now_save.id if now_save is not None and now_save.known else "").strip()
    fact_save_id = (fact.save_id or "").strip()
    if fact_save_id and fact_save_id != current_save_id:
        return False
    if not (fact.text or "").strip():
        return False
    # 运营者人工锁定的事实直接放行；未锁定事实必须具备非空引文且纯来自游戏公屏，绝不放行弹幕来源
    if int(fact.human_locked or 0) == 1:
        return True
    return bool((fact.quote or "").strip()) and fact.evidence_game_chat_id is not None and fact.evidence_chat_id is None


class CueGameLead:
    """游戏主控态专用的被动线索：文本清洗、向量联想、社交事实防火墙与意图关键词兜底。"""

    def __init__(
        self,
        *,
        privacy_service: Optional["PrivacyService"] = None,
        search: Optional["MemorySearch"] = None,
        social_fact_repo: Optional["SocialFactRepo"] = None,
        archive_repo: Optional["ArchiveRepo"] = None,
        situation: SituationQuery,
        gates: "CueGates",
        cards: "CueCards",
    ) -> None:
        self._privacy = privacy_service
        self._search = search
        self._social_facts = social_fact_repo
        self._archive = archive_repo
        self._situation = situation
        self._gates = gates
        self._cards = cards

    def _sanitize_game_text(self, text: str) -> str:
        """清洗游戏文本：去空白、跳过遗忘/撤回指令并经隐私遮名，防止遗忘观众名字经线索回流。"""
        cleaned = " ".join(str(text or "").split())
        if not cleaned:
            return ""
        if self._privacy is not None:
            if self._privacy.is_forget_command(cleaned) or self._privacy.is_retract_command(cleaned):
                return ""
            cleaned = self._privacy.mask_speech(cleaned)
        return cleaned

    async def _vector_cards_for_game_lead(
        self,
        *,
        sid: int,
        game: str,
        texts: Sequence[str],
        situation: Optional[GameSituation],
        excluded_compact: Sequence[str],
        known_names: Set[str],
        state: _Round,
    ) -> None:
        """游戏主控态非阻塞向量联想：只消费已就绪的查询向量，未就绪的后台起算、本次不等待。"""
        search = self._search
        if search is None:
            return
        queries: List[Tuple[str, str, str]] = []
        for raw_text in texts[-VECTOR_MAX_QUERIES:]:
            masked = mask_names_in_text(raw_text, known_names, "玩家")
            if query_worthy(masked):
                queries.append((SOURCE_PLAYER, "", masked))
        if situation is not None:
            self._situation.update({game: situation}, state.saves, {}, names=known_names)
            if self._situation.pending:
                queries.append((SOURCE_SITUATION, "", self._situation.pending))

        sources: Tuple["IndexSource", ...] = (
            ("archive", "commitment", "social_fact") if self._social_facts is not None else ("archive", "commitment")
        )
        results = []
        for source, message_id, query_text in queries:
            if not search.vector_ready(query_text, start=True):
                if source == SOURCE_SITUATION:
                    self._situation.missed()
                continue
            try:
                result = await search.search_detailed(query_text, sources=sources, limit=VECTOR_TOP)
            except Exception as exc:  # noqa: BLE001 - 这一条查不了就跳过，不挡其余线索
                logger.warning(f"游戏主控被动线索语义查询失败（跳过）: {exc}", exc=exc)
                continue
            if source == SOURCE_SITUATION:
                self._situation.done()
            results.append((source, message_id, result))

        for hit in vector_hits(results, allowed_sources=sources):
            if state.full:
                return
            if self._gates._skip(hit.key, state, self._gates._passive_blocked(hit.key, state)):
                continue
            if hit.key[0] == "social_fact":
                fact = await self._safe_social_fact_for_game_lead(
                    int(hit.key[1]), game=game, excluded_compact=excluded_compact, state=state
                )
                if fact is None:
                    continue
                text = render_social_fact_card(fact)
                if not text:
                    continue
                detail: Dict[str, Any] = {
                    "social_fact_id": int(fact.id),
                    "fact_kind": fact.kind,
                    "cosine": round(hit.cosine or 0.0, 4),
                    "rank": hit.vector_rank,
                    "fused": round(hit.fused or 0.0, 5),
                }
                self._gates._push(
                    state,
                    _Card(
                        key=hit.key,
                        text=text,
                        kind="social_fact",
                        sources=tuple(sorted(hit.sources)),
                        detail=detail,
                    ),
                )
                continue
            text = await self._cards._vector_card_text(hit, state, excluded_compact=excluded_compact, game=game)
            if not text:
                continue
            detail = {
                "cosine": round(hit.cosine or 0.0, 4),
                "rank": hit.vector_rank,
                "fused": round(hit.fused or 0.0, 5),
            }
            if hit.top3:
                detail["top3"] = list(hit.top3)
            self._gates._push(
                state,
                _Card(key=hit.key, text=text, kind="vector", sources=tuple(sorted(hit.sources)), detail=detail),
            )
        del sid

    async def _safe_social_fact_for_game_lead(
        self,
        fact_id: int,
        *,
        game: str,
        excluded_compact: Sequence[str],
        state: _Round,
    ) -> Optional["SocialFact"]:
        """按主键核实一条社交事实是否通过游戏主控防火墙与排除名单；读不到或不合规返回 None。"""
        if self._social_facts is None:
            return None
        try:
            fact = await self._social_facts.get_fact(fact_id=fact_id)
        except Exception as exc:  # noqa: BLE001 - 读不到就不推，不阻断其余线索
            logger.warning(f"读社交事实 {fact_id} 失败（不推）: {exc}", exc=exc)
            return None
        if fact is None:
            return None
        if not is_social_fact_safe_for_game_lead(fact, game=game, current_saves=state.saves):
            self._gates._skip(("social_fact", fact_id), state, "未过防火墙")
            return None
        if _is_excluded_text(fact.text, excluded_compact):
            self._gates._skip(("social_fact", fact_id), state, "已在常驻规矩")
            return None
        return fact

    async def _intent_keyword_cards_for_game_lead(
        self,
        *,
        sid: int,
        game: str,
        texts: Sequence[str],
        excluded_compact: Sequence[str],
        known_names: Set[str],
        state: _Round,
    ) -> None:
        """轻量非阻塞意图关键词/FTS 兜底：按任务/计划/玩家托付文本精准浮出社交事实与跨场档案。

        触发条件：游戏主控态拉取线索且当前仍未凑满上限时调用；
        执行顺序：提取高纯度意图实词（全泛词立即返回 0 噪声）-> 并行/依次收集社交事实与跨场档案候选
        -> 严格执行防投毒、存档隔离、exclude_texts 去重与实质词重合门槛 -> 按相关性与优先级推满上限。
        """
        intent_queries: List[str] = []
        for raw_text in texts[-VECTOR_MAX_QUERIES:]:
            masked = mask_names_in_text(raw_text, known_names, "玩家")
            # 先剥离"主要是""直接""根本没"等口语副词与虚词再取意图实词，防止纯虚词驱动 FTS 或实词误命中
            cleaned_intent = _strip_intent_stop_phrases(masked)
            if cleaned_intent and intent_content_tokens(cleaned_intent):
                intent_queries.append(cleaned_intent)
        if not intent_queries:
            return

        # 候选元组：(综合分, 类型优先级, 条目新近 ID, 卡片)
        candidates: List[Tuple[float, int, int, _Card]] = []
        if self._social_facts is not None:
            candidates.extend(
                await self._intent_social_fact_candidates(
                    game=game,
                    intent_queries=intent_queries,
                    excluded_compact=excluded_compact,
                    state=state,
                )
            )
        if self._archive is not None:
            candidates.extend(
                await self._intent_archive_candidates(
                    sid=sid,
                    game=game,
                    intent_queries=intent_queries,
                    excluded_compact=excluded_compact,
                    state=state,
                )
            )
        if not candidates:
            return

        candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        for _score, _priority, _item_id, card in candidates:
            if state.full:
                return
            if self._gates._skip(card.key, state, self._gates._passive_blocked(card.key, state)):
                continue
            self._gates._push(state, card)

    async def _intent_social_fact_candidates(
        self,
        *,
        game: str,
        intent_queries: Sequence[str],
        excluded_compact: Sequence[str],
        state: _Round,
    ) -> List[Tuple[float, int, int, _Card]]:
        """召回并评估当前存档下的现行游戏社交事实候选（含 FTS 加权与实时仓储兜底）。"""
        repo = self._social_facts
        if repo is None:
            return []
        save = state.saves.get(game)
        # 仅在明确认出当前存档时按 save.id 筛选；存档未上报或未知时固定传 ""（只取整游戏通用行，不扫他档）
        query_save_id = (save.id if save is not None and save.known else "").strip()
        try:
            facts = await repo.list_active_facts(game=game, save_id=query_save_id, limit=_INTENT_SOCIAL_FACT_LIMIT)
        except Exception as exc:  # noqa: BLE001 - 社交事实读失败不挡档案线索
            logger.warning(f"意图联想读游戏社交事实失败（跳过）: {exc}", exc=exc)
            return []
        if not facts:
            return []

        fts_hit_ids: Set[int] = set()
        if self._search is not None:
            for query_text in intent_queries:
                try:
                    found = await self._search.search_detailed(
                        query_text, sources=("social_fact",), limit=_INTENT_FTS_LIMIT, wait_vector_ms=0
                    )
                    for hit in found.hits:
                        if hit.source == "social_fact":
                            fts_hit_ids.add(int(hit.source_id))
                except Exception as exc:  # noqa: BLE001 - FTS 失败不影响本地实质词匹配兜底
                    logger.debug(f"社交事实 FTS 辅助召回失败（改走仓储实词匹配）: {exc}", exc=exc)

        scored: List[Tuple[float, int, int, _Card]] = []
        for fact in facts:
            key: ItemKey = ("social_fact", int(fact.id))
            if not is_social_fact_safe_for_game_lead(fact, game=game, current_saves=state.saves):
                continue
            if _is_excluded_text(fact.text, excluded_compact):
                self._gates._skip(key, state, "已在常驻规矩")
                continue
            if self._gates._passive_blocked(key, state) is not None:
                continue

            best_score = 0.0
            best_phrases: Tuple[str, ...] = ()
            quote_text = (fact.quote or "").strip()
            for query_text in intent_queries:
                s_text, p_text = _score_intent_match(query_text, fact.text)
                if s_text > best_score:
                    best_score, best_phrases = s_text, p_text
                if quote_text:
                    s_full, p_full = _score_intent_match(query_text, f"{fact.text} {quote_text}")
                    weighted = s_full * 0.85
                    if weighted > best_score:
                        best_score, best_phrases = weighted, p_full
            if best_score <= 0.0:
                continue

            card_text = render_social_fact_card(fact)
            if not card_text:
                continue
            # 同等重合度下优先 works（工程现状最直接防重复施工），已命中 FTS 给微幅加分
            priority = 2 if fact.kind == "works" else 1
            total_score = best_score + (0.2 if int(fact.id) in fts_hit_ids else 0.0)
            card = _Card(
                key=key,
                text=card_text,
                kind="social_fact",
                sources=(SOURCE_PLAYER,),
                detail={
                    "social_fact_id": int(fact.id),
                    "fact_kind": fact.kind,
                    "match_score": round(best_score, 3),
                    "matched_count": len(best_phrases),
                },
            )
            scored.append((total_score, priority, int(fact.id), card))
        return scored

    async def _intent_archive_candidates(
        self,
        *,
        sid: int,
        game: str,
        intent_queries: Sequence[str],
        excluded_compact: Sequence[str],
        state: _Round,
    ) -> List[Tuple[float, int, int, _Card]]:
        """召回并评估跨场档案行候选（优先走 FTS 索引，缺失时轻量兜底近期正式场档案）。"""
        lines, fts_hit_ids = await self._load_intent_archive_pool(sid=sid, intent_queries=intent_queries)
        if not lines:
            return []

        scored: List[Tuple[float, int, int, _Card]] = []
        for line in lines:
            if int(line.live_session_id) == sid:
                continue
            line_game = (line.game or "").strip()
            if line_game and line_game != game:
                continue
            key: ItemKey = ("archive", int(line.id))
            if self._gates._skip(key, state, _other_save(line.game, line.save_id, state)):
                continue
            if self._gates._skip(key, state, _archive_superseded_reason(line, state)):
                continue
            if _is_excluded_text(line.text, excluded_compact):
                self._gates._skip(key, state, "已在常驻规矩")
                continue
            if self._gates._passive_blocked(key, state) is not None:
                continue

            # 观众定下的事所在行的原话先遮掉观众名再匹配，杜绝观众昵称命中或泄露隐私
            safe_quote = (line.quote or "").strip()
            if line.source == "viewer" and line.source_viewer_names and safe_quote:
                safe_quote = mask_names_in_text(safe_quote, line.source_viewer_names, "那位观众")

            best_score = 0.0
            best_phrases: Tuple[str, ...] = ()
            for query_text in intent_queries:
                s_text, p_text = _score_intent_match(query_text, line.text)
                if s_text > best_score:
                    best_score, best_phrases = s_text, p_text
                if safe_quote:
                    s_full, p_full = _score_intent_match(query_text, f"{line.text} {safe_quote}")
                    weighted = s_full * 0.85
                    if weighted > best_score:
                        best_score, best_phrases = weighted, p_full
            if best_score <= 0.0:
                continue

            why_phrase = best_phrases[0] if best_phrases else ""
            why = f"眼下计划提到了「{why_phrase}」" if why_phrase else "眼下计划和这件事有关"
            card_text = render_archive_card(
                line,
                why=why,
                is_previous=_line_in_previous_session(line.live_session_id, state),
                note=place_note(line.game, line.save_id, line.save_name, state.saves),
            )
            if not card_text:
                continue
            total_score = best_score + (0.2 if int(line.id) in fts_hit_ids else 0.0)
            card = _Card(
                key=key,
                text=card_text,
                kind="intent",
                sources=(SOURCE_PLAYER,),
                detail={
                    "match_score": round(best_score, 3),
                    "matched_count": len(best_phrases),
                },
            )
            scored.append((total_score, 0, int(line.id), card))
        return scored

    async def _load_intent_archive_pool(
        self, *, sid: int, intent_queries: Sequence[str]
    ) -> Tuple[List["ArchiveLine"], Set[int]]:
        """加载意图联想待评估的正式场档案行：优先查 FTS 索引，未建索引时轻量回扫最近几场正式场。"""
        archive = self._archive
        if archive is None:
            return [], set()

        fts_hit_ids: Set[int] = set()
        if self._search is not None:
            for query_text in intent_queries:
                try:
                    found = await self._search.search_detailed(
                        query_text, sources=("archive",), limit=_INTENT_FTS_LIMIT, wait_vector_ms=0
                    )
                    for hit in found.hits:
                        if hit.source == "archive":
                            fts_hit_ids.add(int(hit.source_id))
                except Exception as exc:  # noqa: BLE001 - FTS 异常退回近期档案兜底
                    logger.debug(f"档案 FTS 意图召回失败（退回近期档案兜底）: {exc}", exc=exc)

        candidate_ids: List[int] = list(fts_hit_ids)
        # 无 FTS 命中或未配置检索索引时，回扫最近数场已归档场次以兼容未预热索引场景
        if not candidate_ids:
            bounds_fn = getattr(archive, "list_archived_session_bounds", None)
            list_lines_fn = getattr(archive, "list_lines", None)
            if callable(bounds_fn) and callable(list_lines_fn):
                try:
                    bounds = await bounds_fn(limit=_INTENT_RECENT_ARCHIVE_SESSIONS + 1)
                    for session_id, _started_ms in bounds:
                        if int(session_id) == sid:
                            continue
                        session_lines = await list_lines_fn(live_session_id=int(session_id))
                        candidate_ids.extend(int(item.id) for item in session_lines)
                except Exception as exc:  # noqa: BLE001 - 近期档案回扫失败不阻断其余线索
                    logger.warning(f"意图联想读取近期跨场档案失败（跳过）: {exc}", exc=exc)

        if not candidate_ids:
            return [], fts_hit_ids
        try:
            # 经 list_cue_lines 统一核实正式场身份并带上观众定下的事的遮名信息
            verified = await archive.list_cue_lines(line_ids=candidate_ids)
        except Exception as exc:  # noqa: BLE001 - 核实失败不推该批档案
            logger.warning(f"意图联想核对跨场档案行失败（跳过）: {exc}", exc=exc)
            return [], fts_hit_ids
        return verified, fts_hit_ids
