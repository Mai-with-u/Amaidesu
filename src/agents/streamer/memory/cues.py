"""线索推送：每批 Planner 调用前，按线索找出这一批该想起来的事。

线索按优先级取，每批至多两条线索：

1. 对象开口：本批发言人按外部 ID 精确解析出观众编号（只读，不建观众；有待执行删除请求
   的不算），名下有未了结承诺 → 推那张对 ta 的承诺线索，只给动作标题；本场未回应过的老观众
   → 推老观众线索；本回合在游戏公屏开口或冲她做动作、以前和她有过往来的玩家 → 推玩家线索。
2. 游戏地点（被动想起）：角色从远处走到某个记住的地点跟前 → 推挂在这个地点上的档案行；
3. 规则（被动想起）：本批观众弹幕或她最近 3 句台词提到了档案行的触发词或老梗 → 推那一条；
4. 向量（被动想起）：本批观众弹幕或游戏情境的意思和某行档案、某条不针对具体观众的承诺相近 → 推那一条。
   弹幕一到就在后台算查询向量（``prefetch``），这一批组装时算好了就用，没算好这一批不用，决策不等它；
   只发弹幕正文，不发昵称和外部 ID，发过"忘了我"的观众的弹幕不发。

游戏承诺不按"游戏开着"轮播，只在对象开口、走到地点或语义情境命中时单推。

地点、规则、向量三路怎么找候选见 ``passive``；被动想起可在配置里整体关掉，向量一路也可单独关掉
（没配嵌入服务时自动不走）。

限频与用上即停：同一条线索每场至多推两次、两次至少隔十分钟（计数在内存里，进程重启从零
算）；本场台词的记忆引用里已经出现这条线索的编号（约#N 或 档#N），就是被用上了，本场不再推
——这一条每批查一次库，进程重启也不丢。被动想起另有两条：记忆摘要里已经列着的条目不推；
只由她自己台词命中的（自触发）每条每场只推一次，免得她提一句、又推一条、她再接着说，
越说越多。每推一条线索记一行线索推送记录（只记条目编号和分数，不记观众身份），检测到她用上时
回填用上的时刻。

线索块里有三种输出：线索条目（承诺线索、老观众线索、玩家线索、往事线索、老梗线索）、老观众在场一行
（本批开口、本场之前来过至少三场正式场、这一批没有承诺线索、她本场还没回应过、没有待删
请求的观众合成一行），以及本批的遗忘回执。遗忘回执只认记录侧真正处理过的命令：弹幕里的
「忘了我」记录侧一定受理；撤回短语要记录侧确认那次撤回已经生效
（``PrivacyService.was_retracted_in_session``）才回执，超级留言/礼物里的文本一律不回执。
三者合成一个线索块交给参考段；没有线索时整块省略。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from src.modules.logging import get_logger
from src.modules.storage.models.memory import NewCueLogEntry
from src.modules.storage.privacy import mask_names_in_text
from src.modules.storage.repos.memory_corrections import TERMINAL_CORRECTION_VERDICTS
from src.modules.types.game_save import GameSave
from src.modules.types.game_situation import GameSituation
from src.modules.types.session_kind import SESSION_KIND_LIVE
from src.modules.utils.time_utils import now_ms

from .brief import load_used_refs
from .cue_cards import CueCards
from .cue_gates import CueGates
from .cue_game_lead import CueGameLead, is_social_fact_safe_for_game_lead
from .cue_senders import CueSenders
from .cue_types import (
    MAX_CARDS_PER_BATCH,
    MAX_PUSHES_PER_CARD,
    MAX_SELF_PUSHES_PER_CARD,
    MIN_SESSIONS_FOR_PRESENCE,
    PUSH_COOLDOWN_MS,
    MemoryCues,
    _Round,
    _Sender,
    _compact_text,
    _filter_game_players,
    _forgetting,
    _label,
    _query_messages,
    _query_text,
)
from .passive import (
    SOURCE_DANMAKU,
    SOURCE_PLAYER,
    SOURCE_SELF,
    CueText,
    PlaceArrivals,
    RulePool,
    SituationQuery,
    query_worthy,
)
from .render import render_cue_block

if TYPE_CHECKING:
    from src.modules.storage.privacy import PrivacyService

    from .search import MemorySearch
    from src.modules.storage.repos import (
        ArchiveRepo,
        ChatRepo,
        CommitmentRepo,
        GamePlayerRepo,
        MemoryCorrectionRepo,
        MemoryCueLogRepo,
        SocialFactRepo,
        ViewerRepo,
    )

__all__ = [
    "MAX_CARDS_PER_BATCH",
    "MAX_PUSHES_PER_CARD",
    "MAX_SELF_PUSHES_PER_CARD",
    "MIN_SESSIONS_FOR_PRESENCE",
    "PUSH_COOLDOWN_MS",
    "MemoryCueProvider",
    "MemoryCues",
    "is_social_fact_safe_for_game_lead",
]

logger = get_logger("MemoryCueProvider")

# 规则一路看她最近几句播出的台词
RECENT_SPEECH_LINES = 3
# 查询已结案/作废承诺用于阻断过时档案条借地标名返祖推送的读取上限
_MAX_CLOSED_COMMITMENTS_CHECK = 100
_CLOSED_COMMITMENT_STATUSES: Tuple[str, ...] = ("closed", "void")


class MemoryCueProvider:
    """按批计算线索；推送计数、到过的地点与回执追踪只活在本场，换场时清空。"""

    def __init__(
        self,
        *,
        commitments_repo: "CommitmentRepo",
        chat_repo: "ChatRepo",
        viewer_repo: Optional["ViewerRepo"] = None,
        privacy_service: Optional["PrivacyService"] = None,
        current_session_provider: Optional[Callable[[], Optional[int]]] = None,
        previous_session_provider: Optional[Callable[[], Awaitable[Optional[int]]]] = None,
        clock: Callable[[], int] = now_ms,
        archive_repo: Optional["ArchiveRepo"] = None,
        cue_log_repo: Optional["MemoryCueLogRepo"] = None,
        inside_jokes: str = "",
        passive_enabled: bool = True,
        search: Optional["MemorySearch"] = None,
        vector_enabled: bool = True,
        game_player_repo: Optional["GamePlayerRepo"] = None,
        correction_repo: Optional["MemoryCorrectionRepo"] = None,
        social_fact_repo: Optional["SocialFactRepo"] = None,
        cross_channel_person_lookup: Optional[Callable[[str, str], Optional[Tuple[int, str]]]] = None,
        min_session_ms: int = 0,
    ) -> None:
        """仓储与时钟注入；隐私服务缺失时不出遗忘回执（看不见遗忘命令）。

        ``previous_session_provider`` 给"上一场"的判定（承诺线索与往事线索的时间词）：缺省时
        一律写"之前"，不冒险把三场前的事说成上一场。``archive_repo`` 缺失时被动想起没有往事线索；
        ``cue_log_repo`` 缺失时只记日志；``passive_enabled`` 为假时被动想起三路都不跑；``search`` 缺失、
        没配嵌入服务或 ``vector_enabled`` 为假时向量一路不跑。``game_player_repo`` 缺失时没有玩家线索；
        ``correction_repo`` 缺失时不附本场进展注记；``social_fact_repo`` 缺失时游戏主控意图联想
        优雅降级，不推社交事实卡。
        """
        self._commitments = commitments_repo
        self._chat = chat_repo
        self._viewers = viewer_repo
        self._privacy = privacy_service
        self._current_session_provider = current_session_provider
        self._previous_session_provider = previous_session_provider
        self._clock = clock
        self._cue_log = cue_log_repo
        self._passive_enabled = passive_enabled
        self._archive = archive_repo
        self._search = search
        self._vector_enabled = vector_enabled
        self._players = game_player_repo
        self._corrections = correction_repo
        self._social_facts = social_fact_repo
        self._cross_channel_person_lookup = cross_channel_person_lookup
        self._min_session_ms = max(0, int(min_session_ms))
        self._pool = RulePool(archive_repo=archive_repo, inside_jokes=inside_jokes, clock=clock)
        self._arrivals = PlaceArrivals()
        self._situation = SituationQuery()
        self._gates = CueGates(clock=clock, pool=self._pool)
        self._senders = CueSenders(
            viewer_repo=viewer_repo,
            privacy_service=privacy_service,
            chat_repo=chat_repo,
            note_name=self.note_name,
        )
        self._cards = CueCards(
            commitments_repo=commitments_repo,
            viewer_repo=viewer_repo,
            privacy_service=privacy_service,
            archive_repo=archive_repo,
            game_player_repo=game_player_repo,
            cross_channel_person_lookup=cross_channel_person_lookup,
            pool=self._pool,
            arrivals=self._arrivals,
            situation=self._situation,
            search=search,
            clock=clock,
            gates=self._gates,
            senders=self._senders,
        )
        self._game_lead = CueGameLead(
            privacy_service=privacy_service,
            search=search,
            social_fact_repo=social_fact_repo,
            archive_repo=archive_repo,
            situation=self._situation,
            gates=self._gates,
            cards=self._cards,
        )
        self._session_id: Optional[int] = None
        # 已知的玩家名（发过弹幕的观众、游戏里说过话的人、身边看到的玩家）：游戏情境查询发出去前遮名用。
        # 不随换场清空：开播后第一批组装前就可能有人在游戏里说过话
        self._known_names: Set[str] = set()

    # ------------------------------------------------------------------
    # 对外
    # ------------------------------------------------------------------

    async def collect(
        self,
        *,
        batch: Sequence[Any],
        open_games: Sequence[str] = (),
        current_saves: Optional[Mapping[str, GameSave]] = None,
        situations: Optional[Mapping[str, GameSituation]] = None,
        brief_archive_ids: Sequence[int] = (),
        brief_commitment_ids: Sequence[int] = (),
        game_tasks: Optional[Mapping[str, str]] = None,
        game_players: Sequence[Tuple[str, str]] = (),
        recent_enters: Sequence[Tuple[str, str]] = (),
    ) -> MemoryCues:
        """算一批的记忆线索：各条线索、老观众在场一行、遗忘回执合成一个块；没有线索返回空串。

        ``current_saves`` 是分存档的游戏眼下所在的存档：挂游戏的线索只推这个存档里答应的。
        ``situations`` 是各游戏角色离记住的地点多远（地点一路判到达用）；``brief_*_ids`` 是
        记忆摘要里列着的条目，被动想起不再推它们；``game_tasks`` 是各游戏手上还在做的委派原话
        （游戏情境查询用）；``game_players`` 是本回合在游戏里开口或冲她做动作的玩家，(游戏, UUID)。
        """
        session_id = self._current_session_provider() if self._current_session_provider is not None else None
        if session_id is None:
            return MemoryCues()
        sid = int(session_id)
        self._reset_if_new_session(sid)
        senders = await self._senders._resolve_senders(batch, current_session_id=sid)
        familiarity_by_message_id = self._senders._build_familiarity_map(senders)
        replied: Optional[Set[int]] = None
        if any(sender.familiarity_tier in ("close", "regular") and not _forgetting(sender) for sender in senders):
            replied = await self._senders._replied_viewer_ids(sid)
        used, used_archive = await load_used_refs(self._chat, sid)
        await self._mark_used(sid, used_archive, used)
        del open_games  # 游戏承诺不再按"游戏开着"轮播，只在对象开口、走到地点或情境命中时单推
        recent_ids, earliest_ms, self_cutoff_ms = await self._recent_session_bounds(sid)
        commitment_progress, closed_correction_ids, superseded_archive_ids = await self._load_session_corrections(sid)
        closed_commitments = await self._closed_commitments()
        closed_commitment_ids = closed_correction_ids | {int(item.id) for item in closed_commitments}
        state = _Round(
            used=used,
            used_archive=used_archive,
            brief_commitments={int(item) for item in brief_commitment_ids},
            brief_archive={int(item) for item in brief_archive_ids},
            saves=dict(current_saves or {}),
            previous_session_id=await self._previous_session_id(),
            recent_session_ids=recent_ids,
            earliest_recent_ms=earliest_ms,
            self_trigger_cutoff_ms=self_cutoff_ms,
            commitment_progress=commitment_progress,
            closed_commitments=tuple(closed_commitments),
            closed_commitment_ids=closed_commitment_ids,
            superseded_archive_ids=superseded_archive_ids,
        )
        self._cards.reset_labels()
        # 对象开口（观众承诺、老观众线索、游戏玩家） -> 游戏地点 -> 规则 -> 向量：每一路只在前面没凑满上限时补
        await self._cards._viewer_cards(senders, state)
        if replied is not None:
            await self._cards._familiar_viewer_cards(senders, replied, state)
        await self._cards._player_cards(sid, game_players, state)
        await self._cards._cross_channel_person_cards(senders, game_players, state)
        if self._passive_enabled:
            await self._pool.refresh_if_stale()
            await self._cards._place_cards(situations or {}, state)
            self._cards._rule_cards(self._pool.match(await self._rule_texts(sid, batch, senders)), sid=sid, state=state)
        if self._vector_on():
            for situation in (situations or {}).values():
                for player in situation.players:
                    self.note_name(player)
            self._situation.update(situations or {}, state.saves, game_tasks or {}, names=self._known_names)
            await self._cards._vector_cards(sid, batch, senders, state)
        # 老观众一行不再因为"本批有别人的线索"整行消失；只跳过这一批拿了自己线索的观众，并顺带认出只进房没说话的老观众
        presence = await self._cards._presence_line(
            sid, senders, state.carded_viewers, replied=replied, recent_enters=recent_enters
        )
        notices = self._cards._command_notices(batch)
        text = render_cue_block(cards=[card.text for card in state.cards], presence=presence, notices=notices)
        await self._record_round(sid, state)
        return MemoryCues(
            text=text,
            commitment_ids=state.commitment_ids(),
            card_count=len(state.cards),
            labels=self._cards.labels(),
            archive_ids=state.ids("archive"),
            asked_archive_ids=state.asked_ids("archive"),
            familiarity_by_message_id=familiarity_by_message_id,
        )

    def reset(self) -> None:
        """下播时清空本场状态（推送计数、进房提示去重、统计缓存、到过的地点与回执追踪都只在本场内有效）。"""
        self._session_id = None
        self._gates.reset()
        self._cards.reset()
        self._senders.reset()
        self._arrivals.reset()
        self._pool.reset()
        self._situation.reset()

    async def prefetch(self, message: Any) -> None:
        """一条弹幕到达就在后台算它的查询向量：攒批窗口几秒，组装线索时多半已经算好，决策不等它。

        只发弹幕正文。不在直播、向量一路没开、模拟消息、遗忘与撤回命令、太短的弹幕、发过"忘了我"
        的观众（删除执行没执行、建没建过档都算），一律不发。
        """
        user = getattr(message, "user", None)
        self.note_name(str(getattr(user, "name", "") or ""))
        if not self._vector_on() or self._search is None:
            return
        if self._current_session_provider is None or self._current_session_provider() is None:
            return
        content = _query_text(message, self._privacy)
        if content is None or not query_worthy(content):
            return
        external_id = str(getattr(user, "id", "") or "").strip()
        if external_id:
            probe = _Sender(external_id=external_id, id_kind=str(getattr(user, "id_kind", "") or "account"))
            # 先查不记录名单（删掉了的、没建过档的也在里面），再看观众行上的待删标记
            probe.forget_listed = await self._senders._on_forget_list(probe)
            if not probe.forget_listed and self._viewers is not None:
                await self._senders._fill_viewer(probe, platform=str(getattr(message, "platform", "") or ""))
            if _forgetting(probe):
                return
        self._search.prefetch(content)

    def note_name(self, name: str) -> None:
        """记下一个玩家名（游戏里说过话的人）：之后的游戏情境查询里出现它就换成"玩家"。"""
        cleaned = (name or "").strip()
        if cleaned:
            self._known_names.add(cleaned)

    def prefetch_game_text(self, text: str) -> None:
        """游戏主控态收到公开玩家游戏公屏时在后台非阻塞预取查询向量（遮名且过滤遗忘命令，绝不阻塞等待）。"""
        if not self._vector_on() or self._search is None:
            return
        if self._current_session_provider is None or self._current_session_provider() is None:
            return
        cleaned = self._game_lead._sanitize_game_text(text)
        if not cleaned or not query_worthy(cleaned):
            return
        masked = mask_names_in_text(cleaned, self._known_names, "玩家")
        if query_worthy(masked):
            self._search.prefetch(masked)

    async def cues_for_game_lead(
        self,
        *,
        game: str,
        texts: Sequence[str] = (),
        players: Sequence[Tuple[str, str]] = (),
        situation: Optional[Any] = None,
        arrived_places: Sequence[str] = (),
        exclude_texts: Sequence[str] = (),
        current_saves: Optional[Mapping[str, GameSave]] = None,
        brief_archive_ids: Sequence[int] = (),
        brief_commitment_ids: Sequence[int] = (),
        limit: int = MAX_CARDS_PER_BATCH,
    ) -> List[str]:
        """供自主主控游戏 Agent 按需拉取跨场被动记忆记忆线索（纯只读、绝不泄露直播间观众隐私）。

        复用路径：游戏玩家往来卡（``_player_cards``）-> 到达记住地点卡（``_place_cards`` 与显式
        ``arrived_places``）-> 档案触发词规则卡（``_rule_cards``，不含观众老梗）-> 非阻塞向量联想
        （不阻塞等慢嵌入）-> 轻量意图关键词/FTS 兜底（浮出被前 6 条上限截断的现行游戏社交事实与
        相关跨场档案）。严格共享本场每地点只推一次、10 分钟限频、已用编号去重、遗忘名单过滤、
        ``exclude_texts`` 去重与最多 1–2 条上限。
        """
        normalized_game = (game or "").strip()
        effective_limit = min(MAX_CARDS_PER_BATCH, max(0, int(limit)))
        if not normalized_game or effective_limit <= 0:
            return []
        session_id = self._current_session_provider() if self._current_session_provider is not None else None
        if session_id is None:
            return []
        sid = int(session_id)
        self._reset_if_new_session(sid)

        used, used_archive = await load_used_refs(self._chat, sid)
        await self._mark_used(sid, used_archive, used)
        recent_ids, earliest_ms, self_cutoff_ms = await self._recent_session_bounds(sid)
        commitment_progress, closed_correction_ids, superseded_archive_ids = await self._load_session_corrections(sid)
        closed_commitments = await self._closed_commitments(game=normalized_game)
        closed_commitment_ids = closed_correction_ids | {int(item.id) for item in closed_commitments}
        state = _Round(
            used=used,
            used_archive=used_archive,
            brief_commitments={int(item) for item in brief_commitment_ids},
            brief_archive={int(item) for item in brief_archive_ids},
            saves=dict(current_saves or {}),
            previous_session_id=await self._previous_session_id(),
            recent_session_ids=recent_ids,
            earliest_recent_ms=earliest_ms,
            self_trigger_cutoff_ms=self_cutoff_ms,
            commitment_progress=commitment_progress,
            closed_commitments=tuple(closed_commitments),
            closed_commitment_ids=closed_commitment_ids,
            superseded_archive_ids=superseded_archive_ids,
            max_cards=effective_limit,
        )
        self._cards.reset_labels()
        excluded_compact = tuple(c for raw in (exclude_texts or ()) if (c := _compact_text(raw)))

        # 游戏内往来玩家线索：过滤遗忘名单上的玩家，绝不触碰直播间观众表
        valid_players = await _filter_game_players(normalized_game, players, privacy=self._privacy)
        if valid_players:
            await self._cards._player_cards(sid, valid_players, state)

        clean_texts = [cleaned for raw in texts if (cleaned := self._game_lead._sanitize_game_text(raw))]
        game_situation = situation if isinstance(situation, GameSituation) else None
        if game_situation is not None:
            for player_name in game_situation.players:
                self.note_name(player_name)

        # 地点到达与档案触发词的规则一路线索（用 SOURCE_PLAYER 来源，天然跳过直播间老梗）
        if self._passive_enabled and not state.full:
            await self._pool.refresh_if_stale()
            if game_situation is not None:
                await self._cards._place_cards({normalized_game: game_situation}, state)
            if arrived_places and not state.full:
                await self._cards._explicit_place_cards(
                    game=normalized_game,
                    arrived_places=arrived_places,
                    situation=game_situation,
                    state=state,
                )
            if clean_texts and not state.full:
                cue_texts = [CueText(source=SOURCE_PLAYER, text=item) for item in clean_texts]
                self._cards._rule_cards(
                    self._pool.match(cue_texts),
                    sid=sid,
                    state=state,
                    excluded_compact=excluded_compact,
                )

        # 非阻塞向量联想：已算好的查询向量立即参与匹配，未算好的仅后台起算不等待
        if self._vector_on() and not state.full:
            await self._game_lead._vector_cards_for_game_lead(
                sid=sid,
                game=normalized_game,
                texts=clean_texts,
                situation=game_situation,
                excluded_compact=excluded_compact,
                known_names=self._known_names,
                state=state,
            )

        # 轻量非阻塞意图关键词/FTS 兜底：不依赖慢嵌入，按实质实词精准浮出社交事实（尤其 works）与跨场档案
        if self._passive_enabled and clean_texts and not state.full:
            await self._game_lead._intent_keyword_cards_for_game_lead(
                sid=sid,
                game=normalized_game,
                texts=clean_texts,
                excluded_compact=excluded_compact,
                known_names=self._known_names,
                state=state,
            )

        await self._record_round(sid, state)
        return [card.text for card in state.cards[:effective_limit]]

    def _vector_on(self) -> bool:
        return (
            self._passive_enabled and self._vector_enabled and self._search is not None and self._search.semantic_ready
        )

    # ------------------------------------------------------------------
    # 取数
    # ------------------------------------------------------------------

    def _reset_if_new_session(self, session_id: int) -> None:
        """换场才清状态：同场里推送计数与回执追踪要跨批累积。"""
        if self._session_id == session_id:
            return
        self.reset()
        self._session_id = session_id

    async def _rule_texts(self, session_id: int, batch: Sequence[Any], senders: Sequence[_Sender]) -> List[CueText]:
        """规则一路看的文本：本批能进查询的观众弹幕，加她最近几句播出的台词。"""
        texts = [
            CueText(source=SOURCE_DANMAKU, text=content, message_id=message_id)
            for content, message_id in _query_messages(batch, senders, self._privacy)
        ]
        texts.extend(CueText(source=SOURCE_SELF, text=line) for line in await self._recent_lines(session_id))
        return texts

    async def _recent_lines(self, session_id: int) -> List[str]:
        """她本场最近几句播出了的台词（确知没送达的不算）；读不到就当没有。"""
        try:
            rows = await self._chat.list_recent_live_chat(
                live_session_id=session_id, limit=RECENT_SPEECH_LINES, sender_role="assistant"
            )
        except Exception as exc:  # noqa: BLE001 - 读不到她的台词，这一批规则只看弹幕
            logger.warning(f"读她最近的台词失败（这一批规则只看弹幕）: {exc}", exc=exc)
            return []
        return [row.content for row in rows if row.dropped_at_ms is None and (row.content or "").strip()]

    async def _mark_used(self, session_id: int, used_archive: Set[int], used: Set[int]) -> None:
        """本场已被点名用上的条目：回填记忆线索记录里用上的时刻（只回填还没回填的）。"""
        if self._cue_log is None or not (used_archive or used):
            return
        try:
            await self._cue_log.mark_used(
                live_session_id=session_id,
                archive_line_ids=used_archive,
                commitment_ids=used,
                used_at_ms=int(self._clock()),
            )
        except Exception as exc:  # noqa: BLE001 - 记录回填失败不挡推送，下一批再回填
            logger.warning(f"回填记忆线索用上时刻失败（下一批再试）: {exc}", exc=exc)

    async def _record_round(self, session_id: int, state: _Round) -> None:
        """这一批推了什么、没推什么记一行日志；推出去的线索写进线索推送记录。"""
        if state.cards:
            pushed = "、".join(
                f"{_label(card.key)}（{card.kind}，来源 {'+'.join(card.sources) or '无'}）" for card in state.cards
            )
            skipped = f"；没推 {'、'.join(state.skipped)}" if state.skipped else ""
            logger.info(f"线索推送：推了 {pushed}{skipped}")
        elif state.skipped:
            logger.debug(f"线索推送：没推 {'、'.join(state.skipped)}")
        if self._cue_log is None or (not state.cards and not state.probes):
            return
        now = int(self._clock())
        entries = [
            NewCueLogEntry(
                live_session_id=session_id,
                pushed_at_ms=now,
                card_kind=card.kind,
                archive_line_id=int(card.key[1]) if card.key[0] == "archive" else None,
                commitment_id=int(card.key[1]) if card.key[0] == "commitment" else None,
                sources=list(card.sources),
                detail=dict(card.detail),
                self_triggered=card.self_triggered,
            )
            for card in state.cards
        ]
        entries.extend(state.probes)
        try:
            await self._cue_log.insert_entries(entries=entries)
        except Exception as exc:  # noqa: BLE001 - 记录写不进去不挡推送，日志里仍看得到这一批
            logger.warning(f"写记忆线索记录失败（这一批只留日志）: {exc}", exc=exc)

    async def _recent_session_bounds(self, session_id: int) -> Tuple[Tuple[int, ...], int, Optional[int]]:
        """本场之前最近至多三个已完结正式场的场次号、三场最早开播时刻与两场前自触发门槛时刻。"""
        if self._archive is None:
            return (), 0, None
        try:
            bounds = await self._archive.recent_ended_session_bounds(
                kind=SESSION_KIND_LIVE,
                min_duration_ms=self._min_session_ms,
                exclude_session_id=session_id,
                limit=3,
            )
        except Exception as exc:  # noqa: BLE001 - 查不到边界时不误拦承诺线索
            logger.warning(f"线索推送查最近完结场次边界失败（本批不做场次过期拦截）: {exc}", exc=exc)
            return (), 0, None
        if not bounds:
            return (), 0, 0
        recent_ids = tuple(int(item[0]) for item in bounds)
        earliest_ms = int(bounds[2][1]) if len(bounds) >= 3 else 0
        self_cutoff_ms = int(bounds[1][1]) if len(bounds) >= 2 else 0
        return recent_ids, earliest_ms, self_cutoff_ms

    async def _previous_session_id(self) -> Optional[int]:
        """上一场 = 最近一个已整理、有档案行的同类型场次（与记忆摘要同口径）。

        没注入回调或取不到时返回 None：承诺线索一律写"之前"，不把三场前的事说成上一场。
        """
        if self._previous_session_provider is None:
            return None
        try:
            value = await self._previous_session_provider()
        except Exception as exc:  # noqa: BLE001 - 取不到就按没有上一场处理，不挡线索推送
            logger.warning(f"线索推送取上一场失败（承诺线索时间词写「之前」）: {exc}", exc=exc)
            return None
        return int(value) if value is not None else None

    async def _load_session_corrections(self, session_id: int) -> Tuple[Dict[int, str], Set[int], Set[int]]:
        """读取本场生效中的记忆更正，返回（未了结承诺进展摘要, 本场已结案承诺号, 本场已作废/完成档案行号）。"""
        if self._corrections is None:
            return {}, set(), set()
        try:
            items = await self._corrections.list_for_context(live_session_id=int(session_id))
        except Exception as exc:  # noqa: BLE001 - 本场更正读不到不挡其余线索推送
            logger.warning(f"读本场记忆更正失败（线索暂不附进展与结案过滤）: {exc}", exc=exc)
            return {}, set(), set()
        progress: Dict[int, str] = {}
        closed_commitments: Set[int] = set()
        superseded_archives: Set[int] = set()
        for item in items:
            target_kind = getattr(item, "target_kind", "")
            verdict = getattr(item, "verdict", "")
            if target_kind == "commitment" and item.commitment_id is not None:
                cid = int(item.commitment_id)
                if verdict == "progress":
                    cleaned = " ".join(str(item.summary or "").split())
                    if cleaned:
                        progress[cid] = (
                            cleaned
                            if item.live_session_id == session_id
                            else f"第{item.live_session_id}场记录，{cleaned}"
                        )
                elif verdict in TERMINAL_CORRECTION_VERDICTS:
                    closed_commitments.add(cid)
                    progress.pop(cid, None)
            elif target_kind == "archive" and item.archive_line_id is not None:
                if verdict in TERMINAL_CORRECTION_VERDICTS:
                    superseded_archives.add(int(item.archive_line_id))
        return progress, closed_commitments, superseded_archives

    async def _closed_commitments(self, *, game: Optional[str] = None) -> List[Any]:
        """读取已结案/作废承诺（status != 'open'），供归档与地标联想路径过滤对应过时条。"""
        list_fn = getattr(self._commitments, "list_commitments", None)
        if not callable(list_fn):
            return []
        try:
            rows = await list_fn(
                statuses=list(_CLOSED_COMMITMENT_STATUSES),
                game=game,
                limit=_MAX_CLOSED_COMMITMENTS_CHECK,
            )
        except Exception as exc:  # noqa: BLE001 - 查不到已结案承诺时不阻断其余线索
            logger.debug(f"读已结案承诺失败（跳过过时档案对照）: {exc}", exc=exc)
            return []
        return [row for row in (rows or ()) if getattr(row, "status", "open") != "open"]
