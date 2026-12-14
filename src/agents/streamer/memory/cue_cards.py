"""线索推送的各条线索卡：对象开口、游戏地点、规则、向量各路推什么，老观众在场一行与遗忘回执。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from src.modules.logging import get_logger
from src.modules.storage.models.memory import NewCueLogEntry
from src.modules.types.game_situation import GameSituation

from .cue_types import (
    MAX_PUSHES_PER_CARD,
    MAX_SELF_PUSHES_PER_CARD,
    MIN_SESSIONS_FOR_PRESENCE,
    _Card,
    _Round,
    _Sender,
    _archive_superseded_reason,
    _filter_game_players,
    _forgetting,
    _is_excluded_text,
    _line_in_previous_session,
    _other_save,
    _query_messages,
    _strip_intent_stop_phrases,
)
from .passive import (
    SOURCE_DANMAKU,
    SOURCE_PLACE,
    SOURCE_PLAYER,
    SOURCE_SITUATION,
    VECTOR_MAX_QUERIES,
    VECTOR_TOP,
    ItemKey,
    PassiveHit,
    PlaceArrivals,
    RulePool,
    SituationQuery,
    query_worthy,
    vector_hits,
    vector_top3_summary,
)
from .render import (
    render_archive_card,
    render_familiar_viewer_card,
    render_forget_notice,
    render_joke_card,
    render_player_card,
    render_presence_line,
    render_recalled_commitment_card,
    render_retract_notice,
    render_viewer_card,
)
from .saves import SavePlace, place_note, place_of
from .textmatch import is_stopword_token, normalize

if TYPE_CHECKING:
    from src.modules.storage.models.memory import ArchiveLine, Commitment
    from src.modules.storage.privacy import PrivacyService
    from src.modules.storage.repos import ArchiveRepo, CommitmentRepo, GamePlayerRepo, ViewerRepo

    from .cue_gates import CueGates
    from .cue_senders import CueSenders
    from .search import MemorySearch

logger = get_logger("MemoryCueProvider")

# 观众名下最多取几条未了结承诺（一位观众同时压着更多就不是这场该操心的事）
_MAX_COMMITMENTS_PER_VIEWER = 3
# 挂在一个游戏上的未了结承诺最多看几条：别的存档里答应的不推，要往后多看几条才找得到眼下这个存档的
_MAX_COMMITMENTS_PER_GAME = 20
# 玩家线索尾至多写几条答应过他的事
_MAX_PROMISES_PER_PLAYER = 2
# 玩家线索上至多写几条他说过、人批准过的自述
_MAX_STATEMENTS_PER_PLAYER = 2
# 老观众线索上至多写几条已批准近况、至多写几条共同造梗归属
_MAX_NOTES_PER_FAMILIAR_VIEWER = 2
_MAX_AUTHORED_PER_FAMILIAR_VIEWER = 2


def _is_filler_only_phrase(phrase: str) -> bool:
    """判断单个规则触发词是否全由虚词/副词构成（如「主要是」「直接」「根本没」），避免误触发归档条目。"""
    stripped = _strip_intent_stop_phrases(phrase)
    norm = normalize(stripped)
    if not norm:
        return True
    return is_stopword_token(norm)


class CueCards:
    """各条线索卡的组装与推送：对象开口、地点、规则、向量四路拼线索，外加老观众一行与遗忘回执。"""

    def __init__(
        self,
        *,
        commitments_repo: "CommitmentRepo",
        viewer_repo: Optional["ViewerRepo"] = None,
        privacy_service: Optional["PrivacyService"] = None,
        archive_repo: Optional["ArchiveRepo"] = None,
        game_player_repo: Optional["GamePlayerRepo"] = None,
        cross_channel_person_lookup: Optional[Callable[[str, str], Optional[Tuple[int, str]]]] = None,
        pool: RulePool,
        arrivals: PlaceArrivals,
        situation: SituationQuery,
        search: Optional["MemorySearch"] = None,
        clock: Callable[[], int],
        gates: "CueGates",
        senders: "CueSenders",
    ) -> None:
        self._commitments = commitments_repo
        self._viewers = viewer_repo
        self._privacy = privacy_service
        self._archive = archive_repo
        self._players = game_player_repo
        self._cross_channel_person_lookup = cross_channel_person_lookup
        self._pool = pool
        self._arrivals = arrivals
        self._situation = situation
        self._search = search
        self._clock = clock
        self._gates = gates
        self._senders = senders
        # 本场已经给过"常来的某某进来了"提示的观众（按同人簇主 ID 记，每场每人最多一次）
        self._announced_enter_viewers: Set[int] = set()
        # 本批推送的线索：编号 → 对方称呼（回复器档据此说"答应过谁"）
        self._round_labels: Dict[int, str] = {}

    def reset(self) -> None:
        self._announced_enter_viewers.clear()

    def reset_labels(self) -> None:
        self._round_labels = {}

    def labels(self) -> Dict[int, str]:
        return dict(self._round_labels)

    async def _viewer_cards(self, senders: Sequence[_Sender], state: _Round) -> None:
        """对象开口：本批开口的观众名下有未了结承诺，推一条对 ta 的承诺线索（每人一条）。"""
        for sender in senders:
            if state.full:
                return
            if sender.viewer_id is None or sender.forget_requested_at_ms is not None:
                continue
            for commitment in await self._open_commitments(viewer_id=sender.viewer_id):
                key: ItemKey = ("commitment", int(commitment.id))
                if self._gates._skip(key, state, self._commitment_closed_reason(commitment, state)):
                    continue
                if self._gates._skip(
                    key, state, "搁了很久" if self._gates._dormant_commitment(commitment, state) else None
                ):
                    continue
                if self._gates._blocked(key, state) is not None:
                    continue
                text = render_viewer_card(
                    commitment,
                    viewer_label=sender.user_name or "观众",
                    message_id=sender.message_id,
                    is_previous=self._registered_in_previous_session(commitment, state.previous_session_id),
                    place=place_note(commitment.game, commitment.save_id, commitment.save_name, state.saves),
                    progress_note=state.commitment_progress.get(int(commitment.id), ""),
                )
                self._gates._push(state, _Card(key=key, text=text, kind="viewer", sources=(SOURCE_DANMAKU,)))
                state.carded_viewers.add(int(sender.viewer_id))
                self._round_labels[int(commitment.id)] = sender.user_name or "观众"
                break

    async def _familiar_viewer_cards(self, senders: Sequence[_Sender], replied: Set[int], state: _Round) -> None:
        """老观众开口：本场尚未回应过的老观众若名下有已批准近况或共同造梗归属，推一张老观众线索（记录不带昵称）。"""
        if self._viewers is None:
            return
        notes_fn = getattr(self._viewers, "approved_viewer_notes", None)
        authored_fn = getattr(self._archive, "list_viewer_authored_lines", None) if self._archive is not None else None
        if not callable(notes_fn) and not callable(authored_fn):
            return
        for sender in senders:
            if state.full:
                return
            if sender.viewer_id is None or _forgetting(sender):
                continue
            if sender.familiarity_tier not in ("close", "regular"):
                continue
            cluster_ids = sender.cluster_viewer_ids or (int(sender.viewer_id),)
            primary_id = int(sender.primary_viewer_id or sender.viewer_id)
            key: ItemKey = ("viewer_familiar", primary_id)
            if self._gates._skip(
                key, state, "本场已回应" if replied.intersection(cluster_ids) else self._gates._blocked(key, state)
            ):
                continue
            notes = []
            if callable(notes_fn):
                try:
                    notes = await notes_fn(viewer_ids=cluster_ids, limit=_MAX_NOTES_PER_FAMILIAR_VIEWER)
                except Exception as exc:  # noqa: BLE001 - 读取失败只少这一部分，不挡其余线索
                    logger.warning(f"读老观众近况失败（跳过该部分）: {exc}", exc=exc)
            authored = []
            if callable(authored_fn):
                try:
                    authored = await authored_fn(viewer_ids=cluster_ids, limit=_MAX_AUTHORED_PER_FAMILIAR_VIEWER)
                except Exception as exc:  # noqa: BLE001 - 读取失败只少这一部分，不挡其余线索
                    logger.warning(f"读老观众共同造梗归属失败（跳过该部分）: {exc}", exc=exc)
            if not notes and not authored:
                continue
            text = render_familiar_viewer_card(
                user_name=sender.user_name or "观众",
                tier=sender.familiarity_tier,
                former_names=sender.former_names,
                self_notes=[item.title for item in notes],
                authored_titles=[line.text for line in authored],
            )
            if not text:
                continue
            self._gates._push(
                state,
                _Card(
                    key=key,
                    text=text,
                    kind="viewer_familiar",
                    sources=("viewer_presence",),
                    detail={"viewer_id": primary_id},
                ),
            )
            state.carded_viewers.update(cluster_ids)

    async def _player_cards(self, session_id: int, game_players: Sequence[Tuple[str, str]], state: _Round) -> None:
        """对象开口扩到游戏玩家：本回合在游戏里开口或冲她做动作的玩家，以前有往来的推一张"这位是谁、和你有过什么"。

        线索只推给这一窗找过她的那几位（按 UUID 对上，不会推错人）；同一位每场至多两次、隔十分钟，
        本场她已经回应过他（台词记下了回应对象）就不再推——认出来了，用上即停。新面孔没有往来，不推。
        人批准过的他的自述（至多两条）写成"他跟你说过"；答应过他、还没了结的事（至多两条）写在线索末尾：
        这两样都只在他露面时提，不进记忆摘要。
        """
        if self._players is None or not game_players:
            return
        replied = set(await self._players.replied_player_ids(live_session_id=session_id))
        for game, uuid in game_players:
            if state.full:
                return
            player = await self._players.find_player(game=game, uuid=uuid)
            if player is None or player.forget_requested_at_ms is not None:
                # 他发过"忘了我"、还在宽限期里：不再提起他
                continue
            key: ItemKey = ("player", int(player.id))
            if self._gates._skip(
                key, state, "本场说上话了" if player.id in replied else self._gates._blocked(key, state)
            ):
                continue
            history = await self._players.list_history(player_id=player.id, exclude_session_id=session_id)
            # 答应过他的事：本场已经点名用上、已结案或已搁了很久的不再写，其余至多两条
            promises = [
                item
                for item in await self._open_commitments(player_id=int(player.id), limit=_MAX_PROMISES_PER_PLAYER)
                if int(item.id) not in state.used
                and self._commitment_closed_reason(item, state) is None
                and not self._gates._dormant_commitment(item, state)
            ]
            # 别的存档里答应的照样提，但写明是在哪个存档答应的
            notes = [(item, place_note(item.game, item.save_id, item.save_name, state.saves)) for item in promises]
            # 他自己说过、人批准过的事：同样写明是在哪个存档说的
            statements = await self._players.approved_statements(
                player_id=int(player.id), limit=_MAX_STATEMENTS_PER_PLAYER
            )
            said = [
                (item.title, place_note(item.game, item.save_id, item.save_name, state.saves)) for item in statements
            ]
            text = render_player_card(
                player,
                history,
                previous_session_id=state.previous_session_id,
                promises=notes,
                statements=said,
                commitment_progress=state.commitment_progress,
            )
            if not text:
                continue
            detail: Dict[str, Any] = {"player_id": player.id}
            if statements:
                detail["statement_ids"] = [int(item.id) for item in statements]
            if promises:
                detail["commitment_ids"] = [int(item.id) for item in promises]
                # 线索末尾的约#N 她点了要认：回复器档说"答应过 Alex"，不说成"答应过大家"
                for item in promises:
                    self._round_labels[int(item.id)] = player.name
            card = _Card(key=key, text=text, kind="player", sources=(SOURCE_PLAYER,), detail=detail)
            self._gates._push(state, card)

    async def _cross_channel_person_cards(
        self,
        senders: Sequence[_Sender],
        game_players: Sequence[Tuple[str, str]],
        state: _Round,
    ) -> None:
        """对象开口扩到跨端显式绑定熟人：零网络查本地缓存，命中且未遗忘时补一条脱敏跨端线索。"""
        lookup = self._cross_channel_person_lookup
        if lookup is None or state.full:
            return
        for sender in senders:
            if state.full:
                return
            if _forgetting(sender) or not sender.platform or not sender.external_id:
                continue
            matched = lookup(sender.platform, sender.external_id)
            if matched is None:
                continue
            person_id, hint = matched
            hint_text = (hint or "").strip()
            if person_id <= 0 or not hint_text:
                continue
            key: ItemKey = ("cross_channel", int(person_id))
            if self._gates._skip(key, state, self._gates._blocked(key, state)):
                continue
            self._gates._push(
                state,
                _Card(
                    key=key,
                    text=f"【跨端熟人线索】{hint_text}",
                    kind="cross_channel",
                    sources=(SOURCE_DANMAKU,),
                    detail={"person_id": int(person_id)},
                ),
            )

        if not game_players or state.full:
            return
        for game, uuid in await _filter_game_players("", game_players, privacy=self._privacy):
            if state.full:
                return
            if self._players is not None:
                try:
                    player = await self._players.find_player(game=game, uuid=uuid)
                    if player is not None and player.forget_requested_at_ms is not None:
                        continue
                except Exception as exc:  # noqa: BLE001 - 查不到玩家遗忘标志时谨慎跳过
                    logger.warning(f"跨端线索核对玩家遗忘状态失败（跳过）: {exc}", exc=exc)
                    continue
            matched = lookup(game, uuid)
            if matched is None:
                continue
            person_id, hint = matched
            hint_text = (hint or "").strip()
            if person_id <= 0 or not hint_text:
                continue
            key = ("cross_channel", int(person_id))
            if self._gates._skip(key, state, self._gates._blocked(key, state)):
                continue
            self._gates._push(
                state,
                _Card(
                    key=key,
                    text=f"【跨端熟人线索】{hint_text}",
                    kind="cross_channel",
                    sources=(SOURCE_PLAYER,),
                    detail={"person_id": int(person_id)},
                ),
            )

    async def _place_cards(self, situations: Mapping[str, GameSituation], state: _Round) -> None:
        """游戏地点：刚走到记住的地点跟前，单推挂在那里的档案行与提到该地点的未搁置公开承诺。"""
        arrivals = self._arrivals.update(situations, state.saves)
        if not arrivals:
            return
        await self._emit_place_arrivals(arrivals, state)

    async def _explicit_place_cards(
        self,
        *,
        game: str,
        arrived_places: Sequence[str],
        situation: Optional[GameSituation],
        state: _Round,
    ) -> None:
        """游戏主控侧已本地判定到达记住地标时，按本场每地点一次与同存档口径补推地点一路的线索。"""
        distances: Dict[str, int] = {}
        if situation is not None:
            for nearby in situation.places:
                if nearby.name and nearby.name not in distances:
                    distances[nearby.name] = int(nearby.distance)
        arrivals: List[Tuple[str, str, int]] = []
        for raw in arrived_places:
            place = str(raw or "").strip()
            if not place:
                continue
            if not self._arrivals.claim_arrived(game, place, state.saves):
                continue
            arrivals.append((game, place, distances.get(place, 0)))
        if arrivals:
            await self._emit_place_arrivals(arrivals, state)

    async def _emit_place_arrivals(self, arrivals: Sequence[Tuple[str, str, int]], state: _Round) -> None:
        """把已确认到达的地点元组转成地点往事线索与相关未搁置公开承诺线索（遵守同存档与 10 分钟限频）。"""
        game_commitments: Dict[str, List[Any]] = {}
        for game, place, distance in arrivals:
            for line in self._pool.lines_at(game, place, state.saves):
                key: ItemKey = ("archive", int(line.id))
                if self._gates._skip(key, state, _archive_superseded_reason(line, state)):
                    continue
                if self._gates._skip(key, state, self._gates._passive_blocked(key, state)):
                    continue
                # 地点一路的线索用提示语气，不替她断言眼下在哪：位置可能是几分钟前读到的，存档也只说"记录上"
                same_save = place_of(line.game, line.save_id, state.saves) is SavePlace.SAME
                text = render_archive_card(
                    line,
                    why=f"游戏里的位置显示你可能走到了「{place}」附近",
                    is_previous=_line_in_previous_session(line.live_session_id, state),
                    note="记录上和眼下是同一个存档" if same_save else "",
                )
                # 记忆线索记录不存地点名：复盘时从档案行眼下挂的地点现查，行删了就看不到
                detail = {"distance": distance}
                self._gates._push(
                    state, _Card(key=key, text=text, kind="place", sources=(SOURCE_PLACE,), detail=detail)
                )
            if not place or state.full:
                continue
            if game not in game_commitments:
                game_commitments[game] = await self._open_commitments(game=game, limit=_MAX_COMMITMENTS_PER_GAME)
            for commitment in game_commitments[game]:
                if commitment.has_target:
                    continue
                if place not in f"{commitment.what} {commitment.quote}":
                    continue
                key = ("commitment", int(commitment.id))
                if self._gates._skip(key, state, self._commitment_closed_reason(commitment, state)):
                    continue
                if self._gates._skip(
                    key, state, "搁了很久" if self._gates._dormant_commitment(commitment, state) else None
                ):
                    continue
                if self._gates._skip(key, state, _other_save(game, commitment.save_id, state)):
                    continue
                if self._gates._skip(key, state, self._gates._passive_blocked(key, state)):
                    continue
                save_place = place_of(game, commitment.save_id, state.saves)
                text = render_recalled_commitment_card(
                    commitment,
                    why=f"游戏里的位置显示你可能走到了「{place}」附近",
                    unsure_save=save_place is SavePlace.UNSURE,
                    progress_note=state.commitment_progress.get(int(commitment.id), ""),
                )
                self._gates._push(
                    state,
                    _Card(key=key, text=text, kind="place", sources=(SOURCE_PLACE,), detail={"distance": distance}),
                )

    def _rule_cards(
        self,
        hits: Sequence[PassiveHit],
        *,
        sid: int,
        state: _Round,
        excluded_compact: Sequence[str] = (),
    ) -> None:
        """规则：弹幕或她最近的台词提到了触发词；自触发须不在记忆摘要、来自两场以前，且每条每场只推一次。"""
        for hit in hits:
            limit = MAX_SELF_PUSHES_PER_CARD if hit.self_only else MAX_PUSHES_PER_CARD
            if self._gates._skip(hit.key, state, self._gates._passive_blocked(hit.key, state, limit=limit)):
                continue
            if hit.self_only and hit.key[0] == "archive":
                if self._gates._skip(
                    hit.key, state, self._gates._self_trigger_age_blocked(int(hit.key[1]), sid=sid, state=state)
                ):
                    continue
            text = self._rule_card_text(hit, state, excluded_compact=excluded_compact)
            if not text:
                continue
            kind = "joke" if hit.key[0] == "joke" else "rule"
            # 记忆线索记录不存触发词原词（可能带观众昵称）：只存第几个触发词与匹配方式，复盘时从条目现查
            detail: Dict[str, Any] = {"keyword_index": list(hit.keyword_indexes), "how": list(hit.hows)}
            if hit.key[0] == "joke":
                detail["joke_index"] = self._pool.joke_index(str(hit.key[1]))
            card = _Card(
                key=hit.key,
                text=text,
                kind=kind,
                sources=tuple(sorted(hit.sources)),
                detail=detail,
                self_triggered=hit.self_only,
            )
            self._gates._push(state, card)

    def _rule_card_text(
        self,
        hit: PassiveHit,
        state: _Round,
        *,
        excluded_compact: Sequence[str] = (),
    ) -> str:
        """规则命中的卡面；条目不在了、已在常驻排除名单、或是别的存档里的事时返回空串。"""
        kind, value = hit.key
        if kind == "joke":
            return render_joke_card(str(value), message_id=hit.message_id)
        if hit.keywords and all(_is_filler_only_phrase(kw) for kw in hit.keywords):
            self._gates._skip(hit.key, state, "虚词触发")
            return ""
        # 同时命中虚词与实词时优先展示首个非虚词，避免卡面原因落在无信息量的口语虚词上
        keyword = next(
            (kw for kw in hit.keywords if not _is_filler_only_phrase(kw)),
            hit.keywords[0] if hit.keywords else "",
        )
        if SOURCE_DANMAKU in hit.sources:
            who = f"弹幕 {hit.message_id} " if hit.message_id else "观众"
            why = f"{who}提到「{keyword}」"
        elif SOURCE_PLAYER in hit.sources:
            why = f"游戏里刚提到「{keyword}」"
        else:
            why = f"你刚说到「{keyword}」"
        line = self._pool.archive_line(int(value))
        if line is None or self._gates._skip(hit.key, state, _other_save(line.game, line.save_id, state)):
            return ""
        if self._gates._skip(hit.key, state, _archive_superseded_reason(line, state)):
            return ""
        if excluded_compact and _is_excluded_text(line.text, excluded_compact):
            self._gates._skip(hit.key, state, "已在常驻规矩")
            return ""
        return render_archive_card(
            line,
            why=why,
            is_previous=_line_in_previous_session(line.live_session_id, state),
            note=place_note(line.game, line.save_id, line.save_name, state.saves),
        )

    async def _vector_cards(self, sid: int, batch: Sequence[Any], senders: Sequence[_Sender], state: _Round) -> None:
        """向量：本批弹幕（最新几条）与变了的游戏情境各查一次，前三名分数无论推没推都记入线索记录。"""
        search = self._search
        if search is None:
            return
        queries: List[Tuple[str, str, str]] = [
            (SOURCE_DANMAKU, message_id, content)
            for content, message_id in _query_messages(batch, senders, self._privacy)
            if query_worthy(content)
        ][-VECTOR_MAX_QUERIES:]
        if self._situation.pending:
            queries.append((SOURCE_SITUATION, "", self._situation.pending))
        results = []
        for source, message_id, text in queries:
            # 弹幕的向量在到达时预取过一次，这里只看缓存，没算好就这一批不推、不补发；情境查询没有预取，
            # 这里没算好就开始算，留给下一批
            if not search.vector_ready(text, start=source == SOURCE_SITUATION):
                if source == SOURCE_SITUATION:
                    self._situation.missed()
                continue
            try:
                result = await search.search_detailed(text, sources=("archive", "commitment"), limit=VECTOR_TOP)
            except Exception as exc:  # noqa: BLE001 - 这一条查不了就跳过，不挡这一批别的线索
                logger.warning(f"被动想起的语义查询失败（这一条跳过）: {exc}", exc=exc)
                continue
            if source == SOURCE_SITUATION:
                self._situation.done()
            results.append((source, message_id, result))
        recorded_queries: Set[int] = set()
        for hit in vector_hits(results):
            if self._gates._skip(hit.key, state, self._gates._passive_blocked(hit.key, state)):
                continue
            text = await self._vector_card_text(hit, state)
            if not text:
                continue
            detail: Dict[str, Any] = {
                "cosine": round(hit.cosine or 0.0, 4),
                "rank": hit.vector_rank,
                "fused": round(hit.fused or 0.0, 5),
            }
            if hit.top3:
                detail["top3"] = list(hit.top3)
            if hit.best_query_index is not None:
                recorded_queries.add(hit.best_query_index)
            self._gates._push(
                state, _Card(key=hit.key, text=text, kind="vector", sources=tuple(sorted(hit.sources)), detail=detail)
            )
        # 没推出向量一路线索的语义查询同样把前三名余弦与融合分落库留痕，供阈值校准分析
        now = int(self._clock())
        for query_idx, (source, _message_id, result) in enumerate(results):
            if query_idx in recorded_queries or not result.vector_used:
                continue
            top3 = vector_top3_summary(result)
            first = top3[0] if top3 else None
            state.probes.append(
                NewCueLogEntry(
                    live_session_id=sid,
                    pushed_at_ms=now,
                    card_kind="vector_probe",
                    archive_line_id=int(first["id"]) if first is not None and first["kind"] == "archive" else None,
                    commitment_id=int(first["id"]) if first is not None and first["kind"] == "commitment" else None,
                    sources=[source],
                    detail={
                        "pushed": False,
                        "cosine": first["cosine"] if first is not None else None,
                        "top3": top3,
                    },
                    self_triggered=False,
                )
            )

    async def _vector_card_text(
        self,
        hit: PassiveHit,
        state: _Round,
        *,
        excluded_compact: Sequence[str] = (),
        game: str = "",
    ) -> str:
        """向量命中的卡面；不是正式场的档案行、不能推的承诺、别的存档或排除名单里的事返回空串。"""
        if SOURCE_DANMAKU in hit.sources:
            why = f"弹幕 {hit.message_id} 说的像这件事" if hit.message_id else "观众说的像这件事"
        elif SOURCE_PLAYER in hit.sources:
            why = "游戏里刚说的像这件事"
        else:
            why = "眼下游戏里的情境像这件事"
        kind, value = hit.key
        if kind == "archive":
            line = await self._cue_line(int(value))
            if line is None:
                self._gates._skip(hit.key, state, "不是正式场的行")
                return ""
            if game and line.game and (line.game or "").strip() != game:
                self._gates._skip(hit.key, state, "别的游戏")
                return ""
            if self._gates._skip(hit.key, state, _other_save(line.game, line.save_id, state)):
                return ""
            if self._gates._skip(hit.key, state, _archive_superseded_reason(line, state)):
                return ""
            if excluded_compact and _is_excluded_text(line.text, excluded_compact):
                self._gates._skip(hit.key, state, "已在常驻规矩")
                return ""
            return render_archive_card(
                line,
                why=why,
                is_previous=_line_in_previous_session(line.live_session_id, state),
                note=place_note(line.game, line.save_id, line.save_name, state.saves),
            )
        commitment = await self._recallable_commitment(int(value))
        if commitment is None:
            self._gates._skip(hit.key, state, "不是未了结的公开承诺")
            return ""
        if self._gates._skip(hit.key, state, self._commitment_closed_reason(commitment, state)):
            return ""
        if game and commitment.game and (commitment.game or "").strip() != game:
            self._gates._skip(hit.key, state, "别的游戏")
            return ""
        if self._gates._skip(
            hit.key, state, "搁了很久" if self._gates._dormant_commitment(commitment, state) else None
        ):
            return ""
        if self._gates._skip(hit.key, state, _other_save(commitment.game, commitment.save_id, state)):
            return ""
        place = place_of(commitment.game, commitment.save_id, state.saves)
        return render_recalled_commitment_card(
            commitment,
            why=why,
            unsure_save=place is SavePlace.UNSURE,
            progress_note=state.commitment_progress.get(int(commitment.id), ""),
        )

    async def _cue_line(self, line_id: int) -> Optional["ArchiveLine"]:
        """向量命中的档案行再核一次：只推正式场的；读不到当没有。"""
        if self._archive is None:
            return None
        try:
            lines = await self._archive.list_cue_lines(line_ids=[line_id])
        except Exception as exc:  # noqa: BLE001 - 核不了就不推这一行
            logger.warning(f"核对档案行 {line_id} 失败（不推）: {exc}", exc=exc)
            return None
        return lines[0] if lines else None

    async def _recallable_commitment(self, commitment_id: int) -> Optional["Commitment"]:
        """向量命中的承诺：只推未了结、不针对具体的人的（别人说的像，推对某人的会把 ta 的事翻给全场）。"""
        try:
            commitment = await self._commitments.get_commitment(commitment_id=commitment_id)
        except Exception as exc:  # noqa: BLE001 - 读不到就不推
            logger.warning(f"读承诺 {commitment_id} 失败（不推）: {exc}", exc=exc)
            return None
        if commitment is None or commitment.status != "open" or commitment.has_target:
            return None
        return commitment

    @staticmethod
    def _commitment_closed_reason(commitment: Any, state: _Round) -> Optional[str]:
        """承诺状态已非 open 或本场已被场内更正结案时返回阻断原因，防止已结案承诺返祖推送。"""
        if getattr(commitment, "status", "open") != "open":
            return "承诺已结案"
        if int(commitment.id) in state.closed_commitment_ids:
            return "承诺已结案"
        return None

    @staticmethod
    def _registered_in_previous_session(commitment: Any, previous_session_id: Optional[int]) -> bool:
        """承诺是不是登记在"上一场"：只有这一种写"上一场"，本场与更早的都写"之前"。"""
        session_id = getattr(commitment, "created_session_id", None)
        if session_id is None or previous_session_id is None:
            return False
        return int(session_id) == int(previous_session_id)

    async def _open_commitments(
        self,
        *,
        viewer_id: Optional[int] = None,
        game: Optional[str] = None,
        player_id: Optional[int] = None,
        limit: int = _MAX_COMMITMENTS_PER_VIEWER,
    ) -> List[Any]:
        """名下（某位观众、某位游戏玩家或某个游戏）的未了结承诺（新的在前）；查不到就当没有。"""
        try:
            rows = await self._commitments.list_commitments(
                statuses=["open"],
                viewer_id=viewer_id,
                game=game,
                target_player_id=player_id,
                limit=limit,
            )
            return [row for row in (rows or ()) if getattr(row, "status", "open") == "open"]
        except Exception as exc:  # noqa: BLE001 - 查不到这条线索，不挡本批其余线索
            logger.warning(f"读未了结承诺失败（本批少一条线索）: {exc}", exc=exc)
            return []

    async def _presence_line(
        self,
        session_id: int,
        senders: Sequence[_Sender],
        carded_viewers: Set[int],
        *,
        replied: Optional[Set[int]] = None,
        recent_enters: Sequence[Tuple[str, str]] = (),
    ) -> str:
        """老观众在场一行：覆盖本批开口的老观众，以及只进房尚未开口的老观众（每场每人最多提示一次）。"""
        replied_ids = replied if replied is not None else await self._senders._replied_viewer_ids(session_id)
        entries: List[Tuple[str, Optional[int], str, Sequence[str]]] = []
        active_cluster_ids: Set[int] = set()
        active_names_lower: Set[str] = set()
        for sender in senders:
            if sender.viewer_id is None:
                continue
            cluster_ids = sender.cluster_viewer_ids or (sender.viewer_id,)
            active_cluster_ids.update(cluster_ids)
            if sender.user_name:
                active_names_lower.add(sender.user_name.strip().lower())
            # 只跳过这一批拿了对 ta 本人承诺线索或老观众线索的观众；别人拿线索不压 ta 这一行
            if carded_viewers.intersection(cluster_ids):
                continue
            if sender.earlier_sessions is not None:
                earlier_sessions = sender.earlier_sessions
            else:
                earlier_sessions = sender.sessions_count
                if sender.last_session_id is not None and sender.last_session_id == session_id:
                    earlier_sessions -= 1
            if earlier_sessions < MIN_SESSIONS_FOR_PRESENCE and sender.familiarity_tier not in ("close", "regular"):
                continue
            if _forgetting(sender):
                continue
            if replied_ids.intersection(cluster_ids):
                continue
            entries.append(
                (sender.user_name or "观众", sender.prev_seen_ms, sender.familiarity_tier, sender.former_names)
            )

        entered_veterans = await self._resolve_entered_veterans(
            session_id=session_id,
            recent_enters=recent_enters,
            replied=replied_ids,
            active_cluster_ids=active_cluster_ids,
            active_names_lower=active_names_lower,
        )
        return render_presence_line(entries, now_ms=int(self._clock()), entered_names=entered_veterans)

    async def _resolve_entered_veterans(
        self,
        *,
        session_id: int,
        recent_enters: Sequence[Tuple[str, str]],
        replied: Set[int],
        active_cluster_ids: Set[int],
        active_names_lower: Set[str],
    ) -> List[str]:
        """从近 10 分钟未欢迎进房名单里认出来过 ≥3 场的老观众，每场每人最多提示一次。"""
        if not recent_enters or self._viewers is None:
            return []
        resolver = getattr(self._viewers, "resolve_presence_stats", None)
        if not callable(resolver):
            return []
        entered_names: List[str] = []
        for raw_uid, raw_name in recent_enters:
            uid = (raw_uid or "").strip()
            uname = (raw_name or "").strip()
            if not uid and not uname:
                continue
            if uname and uname.lower() in active_names_lower:
                continue
            if uid and self._privacy is not None:
                try:
                    if await self._privacy.is_external_id_forgotten(
                        id_kind="account", external_id=uid
                    ) or await self._privacy.is_external_id_forgotten(id_kind="open", external_id=uid):
                        continue
                except Exception as exc:  # noqa: BLE001 - 查不了遗忘表时不报该进房人
                    logger.debug(f"核对进房观众遗忘名单失败（跳过提示）: {exc}", exc=exc)
                    continue
            try:
                stats = await resolver(
                    external_id=uid,
                    user_name=uname,
                    current_session_id=session_id,
                )
            except Exception as exc:  # noqa: BLE001 - 进房认人失败不挡线索
                logger.debug(f"核对进房观众场次数失败: {exc}", exc=exc)
                continue
            if stats is None:
                continue
            if stats.primary_viewer_id in self._announced_enter_viewers:
                continue
            if active_cluster_ids.intersection(stats.cluster_viewer_ids):
                continue
            if replied.intersection(stats.cluster_viewer_ids):
                continue
            if stats.forget_requested_at_ms is not None:
                continue
            if stats.earlier_sessions < MIN_SESSIONS_FOR_PRESENCE:
                continue
            shown = uname or stats.user_name
            if not shown:
                continue
            self._announced_enter_viewers.add(stats.primary_viewer_id)
            entered_names.append(shown)
        return entered_names

    def _command_notices(self, batch: Sequence[Any]) -> List[str]:
        """本批的遗忘回执：逐条看非模拟弹幕，不按发言人去重。

        同一批里老观众先发"哈哈"再发"忘了我"时，按人去重只剩第一条，回执就丢了——
        各条线索与老观众一行才需要按人去重。只认记账侧真正处理过的命令：记账侧只处理
        弹幕里的遗忘命令（超级留言、礼物、上舰里的文本不进遗忘流程），所以非弹幕消息
        一律不回执；撤回短语还要记账侧确认撤回已生效才回执。
        """
        if self._privacy is None:
            return []
        notices: List[str] = []
        for message in batch:
            if bool(getattr(message, "simulated", False)):
                continue
            user = getattr(message, "user", None)
            external_id = str(getattr(user, "id", "") or "").strip()
            if user is None or not external_id:
                continue
            message_id = str(getattr(message, "message_id", "") or "")
            content = str(getattr(message, "content", "") or "")
            if not message_id or not content:
                continue
            if str(getattr(message, "message_type", "") or "") != "danmaku":
                continue
            if self._privacy.is_forget_command(content):
                notices.append(render_forget_notice(message_id=message_id))
                continue
            if not self._privacy.is_retract_command(content):
                continue
            if self._privacy.was_retracted_in_session(
                message_id=message_id,
                platform=str(getattr(message, "platform", "") or ""),
                external_id=external_id,
            ):
                notices.append(render_retract_notice(message_id=message_id))
        return notices
