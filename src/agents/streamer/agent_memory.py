"""主播 Agent 记忆簇：记忆摘要每回合重渲、承诺与档案行点名查询、游戏承诺表组装、
线索推送回调、回忆回调、各游戏当前存档同步、社交事实读取与下播整理调度。
"""

from __future__ import annotations

from typing import (
    Any,
    Dict,
    List,
    Optional,
    Sequence,
    Tuple,
)

from src.agents.streamer.delegation_posture import (
    DelegationPosture,
    posture_of_delegation_record,
    was_queued,
)
from src.modules.agents.delegation_board import (
    BACKLOG_NO_KEY,
    BACKLOG_SEQ_KEY,
    DELIVERED_AT_KEY,
    DELIVERIES_KEY,
    QUEUED_AT_KEY,
    read_board,
)
from src.modules.agents.delegation_text import own_words_of
from src.modules.agents.factory import AGENT_BINDINGS
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.core import CoreErrorPayload
from src.modules.utils.task_utils import spawn_background_task
from src.modules.storage.models.social_facts import is_social_fact_resident, is_works_downgraded
from src.modules.storage.repos.memory_corrections import (
    CORRECTION_VERDICT_LABELS,
    TERMINAL_CORRECTION_VERDICTS,
)
from src.modules.tools.tasks import (
    IN_PROGRESS_TASK_STATES,
    TASK_ACCEPTED,
    TASK_QUEUED,
)
from src.modules.types.game_save import GameSave
from src.modules.types.game_situation import GameSituation
from src.modules.types.session_kind import SESSION_KIND_LIVE, SESSION_KINDS, SessionKind
from src.modules.utils.time_utils import now_ms

from .memory.brief import build_brief
from .memory.commitment_ttl import effective_mentioned_session_id, is_commitment_dormant
from .memory.last_wrapup import OPENING_WRAPUP_MAX_WINDOWS
from .memory.recall import SCOPE_THIS_STREAM, RecallEntry
from .memory.render import render_commitment_number

from .round_context import (
    _CLOSING_SESSION,
)

# 游戏 Agent 名：Agent 登记表里除主播自己以外的都是游戏（下播整理列"她能做的事"用；
# 是否"正在玩"另由事件与委派任务判断，见 _playing_games）
_GAME_AGENT_NAMES: tuple[str, ...] = tuple(name for name in AGENT_BINDINGS if name != "streamer")

# "正在玩这个游戏"的判定窗（毫秒）：这么久没有这个游戏的事件就不算在玩
_GAME_ACTIVE_WINDOW_MS = 5 * 60 * 1000


class StreamerMemoryMixin:
    """记忆：摘要、承诺表、线索推送、存档同步与下播整理调度。"""

    @property
    def memory_brief_text(self) -> str:
        """本场记忆摘要的正文（空串 = 还没有可记的事）。

        每个决策回合按记录表快照重渲：表没变时逐字节相同（系统提示词前缀缓存仍命中），
        直播中运营者纠错、上一场整理刚写完，下一个窗口就反映出来。
        """
        return self._memory_brief_text

    @property
    def memory_brief_commitment_ids(self) -> Tuple[int, ...]:
        """记忆摘要里出现的承诺编号（Planner 点名的合法名单之一，观测与测试用）。"""
        return self._memory_brief_ids

    @property
    def memory_brief_archive_ids(self) -> Tuple[int, ...]:
        """记忆摘要里标着编号的档案行（Planner 点名的合法名单之一，观测与测试用）。"""
        return self._memory_brief_archive_ids

    @property
    def memory_used_archive_ids(self) -> Tuple[int, ...]:
        """本场已点名提过的档案行（Planner 据此拦住没人问起时的复提；观测与测试用）。"""
        return self._memory_used_archive_ids

    def _current_session_pk(self) -> Optional[int]:
        """进行中场次主键；收播道别那一轮取正在结束的那一场（无场次管理器或未开播为 None）。

        道别那一轮里场次管理器已经把进行中场次清空，而回忆工具的"本场"、线索推送的
        场次、记忆摘要的"上一场"都还要按这一场算；这一场只在道别轮自己的调用链里
        看得见（见 ``_CLOSING_SESSION``），并发轮次照常取进行中场次。
        """
        closing = _CLOSING_SESSION.get()
        if closing is not None:
            return closing.live_session_id
        if self._session_manager is None:
            return None
        pk = getattr(self._session_manager, "active_pk", None)
        return int(pk) if isinstance(pk, int) else None

    def _enabled_game_names(self) -> List[str]:
        """启用了的游戏 Agent 名（能力清单：这一场她玩得了哪些游戏）。

        取"注册表里有使用说明的工具清单"与"Agent 登记表里的游戏 Agent"的交集：
        形象这类带说明但不是 Agent 的工具清单不在交集里。与 ``_playing_games`` 的分工——
        这一份是能力（没玩过的游戏也能承诺下次玩），那一份是当下是否正在玩。
        """
        if self._tool_registry is None:
            return []
        registered = {provider for provider, _guide in self._tool_registry.guides(for_agent="streamer")}
        return sorted(registered.intersection(_GAME_AGENT_NAMES))

    def _note_game_activity(self, game: str) -> None:
        """记一笔这个游戏刚有动静：game.* / game.body.* / game.chat.* 事件或委派受理。"""
        name = (game or "").strip()
        if not name:
            return
        self._game_activity_ms[name] = now_ms()
        self._session_games.add(name)

    def _playing_games(self) -> List[str]:
        """正在玩的游戏：有进行中的委派任务，或判定窗内有这个游戏的事件。

        判据按优先级：任务记录表里有 executor 是它、状态未终了的任务 → 算正在玩；
        否则才看游戏事件（game.* / body / chat）的最近时刻是否落在 ``_GAME_ACTIVE_WINDOW_MS`` 内。
        两条都不满足 → 不算在玩。只看事件与任务，不看工具清单是否可见，所以形象等
        非游戏工具清单不会混进游戏承诺线索。
        """
        playing: set[str] = set()
        if self._task_records is not None:
            for task_id in self._task_records.active_task_ids():
                record = self._task_records.get(task_id)
                if record is None or record.status not in IN_PROGRESS_TASK_STATES:
                    continue
                executor = str(record.executor or "").strip()
                if executor:
                    playing.add(executor)
        now = now_ms()
        for game, last_ms in self._game_activity_ms.items():
            if now - last_ms <= _GAME_ACTIVE_WINDOW_MS:
                playing.add(game)
        return sorted(playing)

    def _social_game_scope(self) -> Tuple[str, str, str]:
        """弹幕作证的社交事实挂在哪：眼下在玩的第一个游戏与它的存档（没在玩游戏时游戏为空串）。"""
        games = self._playing_games()
        if not games:
            return "", "", ""
        save = self._current_saves.get(games[0])
        return games[0], save.id if save is not None else "", save.name if save is not None else ""

    async def _recent_two_session_bounds(self, current_session_id: int) -> List[Tuple[int, int]]:
        """取本场之前最近两个已完结且时长达标的正式场边界（判进行中社交事实降级用）。"""
        if self._archive_repo is None:
            return []
        min_ms = max(0, int(self.typed_config.memory_brief_min_session_ms))
        return list(
            await self._archive_repo.recent_ended_session_bounds(
                kind=SESSION_KIND_LIVE,
                min_duration_ms=min_ms,
                exclude_session_id=int(current_session_id),
                limit=2,
            )
        )

    async def _load_social_facts(self) -> List[Any]:
        """参考段用的现行社交事实：按当前游戏与存档读取，过滤无证据归纳行并标记隔两场未再证实的旧进展。

        读失败不挡决策：本批省略该段；首个进程生命周期内只发一条 core.error 正式告警，
        之后每次失败仅记 WARNING 日志。
        """
        if self._social_fact_repo is None:
            return []
        try:
            return await self._read_social_facts()
        except Exception as exc:  # noqa: BLE001 - 读不到只少这一段参考，不挡决策
            self._logger.warning(f"读游戏社交事实失败（本批省略该段）: {exc}", exc=True)
            await self._emit_social_facts_alert(exc)
            return []

    async def _social_facts_session(self) -> Tuple[Optional[int], Tuple[int, ...]]:
        """社交事实的场次定位：本场场次主键与最近两场已完结正式场主键（新→旧），行尾标"隔几场记的"用。

        本场尚未开播时无定位，行尾标注退回纯时长写法。
        """
        sid = self._current_session_pk()
        if sid is None:
            return (None, ())
        bounds = await self._recent_two_session_bounds(sid)
        return (sid, tuple(int(item[0]) for item in bounds[:2]))

    async def _read_social_facts(self) -> List[Any]:
        sid = self._current_session_pk()
        bounds = await self._recent_two_session_bounds(sid) if sid is not None else []
        recent_ids = tuple(int(item[0]) for item in bounds[:2]) if len(bounds) >= 2 else ()
        second_ms = int(bounds[1][1]) if len(bounds) >= 2 else 0
        facts: List[Any] = []
        for game in self._playing_games():
            save = self._current_saves.get(game)
            save_id = save.id if save is not None and save.known else None
            for fact in await self._social_fact_repo.list_active_facts(game=game, save_id=save_id):
                if not is_social_fact_resident(fact):
                    continue
                if is_works_downgraded(
                    fact,
                    current_session_id=sid,
                    recent_two_session_ids=recent_ids,
                    second_recent_started_ms=second_ms,
                ):
                    fact = fact.model_copy(update={"stale_unconfirmed": True})
                facts.append(fact)
        return facts

    async def _emit_social_facts_alert(self, exc: Exception) -> None:
        """社交事实读取失败第一次发 core.error 让 WebUI 告警可见；之后同因失败不再重复弹窗。"""
        if self._social_facts_alert_emitted:
            return
        self._social_facts_alert_emitted = True
        if self._event_bus is None:
            return
        try:
            await self._event_bus.emit(
                CoreEvents.CORE_ERROR,
                CoreErrorPayload(
                    message="游戏社交事实读取持续失败，参考段缺【游戏社交事实】（每次失败都记日志）",
                    data={"source": "streamer", "error": f"{type(exc).__name__}: {exc}"},
                ),
                source="streamer_agent",
            )
        except Exception as emit_exc:  # noqa: BLE001 - 告警是旁路，不阻断决策
            self._logger.warning(f"发布社交事实读取告警失败（已忽略）: {emit_exc}")

    async def _restore_interrupted_delegations_to_task_records(self, live_session_id: int) -> None:
        """续播恢复：上一进程在途的委派重登记进任务记录表（轻量半补）。

        与 ``_restore_interrupted_delegations``（续播认领，记回手头的事）分工：
        认领管规划器的"她手头有事"，本方法管任务记录表（看板与只读观察者展示的委派记录）。
        记录表只在内存里，进程重启后整本清空；库里的委派记录在启动期把上一进程
        没等到终态的受理统一记成"被打断"（StorageRecorder 启动收尾），这些被打断
        的行就是要恢复的集合。重登记标注来源，不伪造终态。失败只记日志，不挡续播。
        """
        if self._task_records is None or self._event_repo is None:
            return
        try:
            records = await self._event_repo.list_session_delegations(live_session_id=int(live_session_id))
        except Exception as exc:  # noqa: BLE001 - 读不到记录就跳过恢复，不挡续播
            self._logger.warning(f"续播恢复：读本场委派记录失败（跳过重登记）: {exc}", exc=True)
            return
        restored_in_hand = 0
        restored_queued = 0
        next_backlog_no: Dict[str, int] = {}
        next_seq = 0
        for task_id in self._task_records.active_task_ids():
            existing_rec = self._task_records.get(task_id)
            if existing_rec is not None:
                seq_val = int(existing_rec.snapshot.get(BACKLOG_SEQ_KEY) or 0)
                if seq_val > next_seq:
                    next_seq = seq_val
        for record in records:
            record_posture = posture_of_delegation_record(record)
            if record_posture not in (DelegationPosture.INTERRUPTED, DelegationPosture.QUEUED):
                continue
            if record_posture is DelegationPosture.QUEUED and record.started_ms >= self._startup_ms:
                continue
            executor = record.game
            if self._task_records.restores_own_tasks(executor):
                continue
            board = read_board(self._task_records, executor)
            # 原本在待办排队（或同执行者名下已有在做单时排在后面的存量记录）保留 queued 排队次序，绝不提前按 accepted 激活
            queued_before_restart = was_queued(record) or board.in_hand is not None
            own = own_words_of(record.instruction)
            if queued_before_restart:
                cur_max = next_backlog_no.get(executor, 0)
                for item in board.backlog:
                    if item.backlog_no > cur_max:
                        cur_max = item.backlog_no
                no = cur_max + 1
                next_backlog_no[executor] = no
                next_seq += 1
                self._task_records.register(
                    task_id=record.task_id,
                    provider="framework",
                    tool="framework_delegate",
                    initiator=record.initiator or "streamer",
                    executor=executor,
                    status=TASK_QUEUED,
                    source="agent",
                    snapshot={
                        "restored": True,
                        "note": "恢复自上一进程（重启中断）",
                        "instruction": record.instruction,
                        "own_words": own,
                        "accepted_ms": record.started_ms,
                        BACKLOG_NO_KEY: no,
                        BACKLOG_SEQ_KEY: next_seq,
                        DELIVERIES_KEY: 0,
                        QUEUED_AT_KEY: record.started_ms,
                    },
                    summary="恢复自上一进程（重启中断，待办排队）",
                )
                restored_queued += 1
            else:
                self._task_records.register(
                    task_id=record.task_id,
                    provider="framework",
                    tool="framework_delegate",
                    initiator=record.initiator or "streamer",
                    executor=executor,
                    status=TASK_ACCEPTED,
                    source="agent",
                    snapshot={
                        "restored": True,
                        "note": "恢复自上一进程（重启中断）",
                        "instruction": record.instruction,
                        "own_words": own,
                        "accepted_ms": record.started_ms,
                        DELIVERIES_KEY: 1,
                        DELIVERED_AT_KEY: record.started_ms,
                    },
                    summary="恢复自上一进程（重启中断）",
                )
                restored_in_hand += 1
        total_restored = restored_in_hand + restored_queued
        if total_restored:
            self._logger.info(
                f"续播恢复：上一进程未了结委派已重登记 {total_restored} 件"
                f"（在做 {restored_in_hand} 件，待办排队 {restored_queued} 件，场次 {live_session_id}）"
            )

    async def _wake_memory_indexer(self) -> None:
        """社交事实写成后叫醒索引任务补一轮（回忆马上查得到）；没装索引时什么都不做。"""
        if self._memory_indexer is not None:
            self._memory_indexer.request_run()

    def _sync_current_saves(self) -> None:
        """从游戏工具侧拉一次各游戏眼下所在的存档（只读，不触发游戏里的任何动作）。

        某个游戏从一个认出的存档换到了另一个（中间回过主菜单也算）：手头在这个游戏里的事是在
        旧世界里交代的，清掉这个游戏的委派与补充要求。换存档这件事本身由游戏自己发的里程碑进
        时间线（MaiCraft 的游戏 Agent 认出换存档时发），这里不再写一遍。拉不到就沿用上一次的。
        """
        if self._tool_registry is None:
            return
        try:
            saves = self._tool_registry.current_saves(for_agent="streamer")
        except Exception as exc:  # noqa: BLE001 - 拉不到存档就沿用上一次的，不挡决策
            self._logger.warning(f"读各游戏眼下的存档失败（沿用上一次的）: {exc}", exc=exc)
            return
        for game, save in saves.items():
            if not save.known:
                continue
            before = self._known_saves.get(game)
            if before is not None and before.id != save.id:
                self._planner.workbench.forget_game(game)
                self._game_side.forget_game(game)
                self._enter_welcome.clear_activity()
                self._commentary_gate.clear_death_time()
                self._enter_welcome.clear_danger()
                if self._task_records is not None:
                    self._task_records.clear_provider_outcomes(initiator=game)
                self._logger.info(f"{game} 从存档「{before.label}」换到「{save.label}」：清掉手头这个游戏的事")
            self._known_saves[game] = save
        self._current_saves = dict(saves)
        if self._maigo_agent_view is not None:
            self._maigo_agent_view.update_save_id(self._primary_save_id())

    def _primary_save_id(self) -> Optional[str]:
        """返回当前已知的第一个游戏存档标识，用于跨端签出、心跳与签入关联同一存档。"""
        for save in self._current_saves.values():
            if save.known and save.id:
                return save.id
        return None

    def _session_game_names(self) -> List[str]:
        """本场出现过事件的游戏（整场口径；下播整理取"本场玩过的游戏"用）。"""
        return sorted(self._session_games)

    def _current_session_kind(self) -> SessionKind:
        """进行中场次的类型；未开播按正式场算（开播前的闲聊读的是正式直播的上一场）。

        收播道别那一轮里进行中场次已清空，按正在结束的那一场取：彩排场道别时回忆
        "上一场"仍只翻彩排场，不会被当成正式场。这一场只在道别那一轮自己的调用链里看得见
        （见 ``_CLOSING_SESSION``）：道别期间并发的常规轮次、刚开的新场次照常取进行中场次的类型。
        """
        closing = _CLOSING_SESSION.get()
        if closing is not None:
            return closing.kind
        kind = getattr(self._session_manager, "active_kind", None) if self._session_manager is not None else None
        return kind if kind in SESSION_KINDS else SESSION_KIND_LIVE

    async def _previous_session_id(self) -> Optional[int]:
        """上一场 = 最近一个已整理、有档案行、时长够的同类型场次（与记忆摘要同口径）。

        承诺线索的时间词按它给：登记在上一场的写"上一场"，其余写"之前"。没有档案仓储
        （记忆表没启用）或读不到时返回 None，承诺线索一律写"之前"。
        """
        if self._archive_repo is None:
            return None
        try:
            return await self._archive_repo.get_last_archived_session_id(
                kind=self._current_session_kind(),
                min_duration_ms=self.typed_config.memory_brief_min_session_ms,
            )
        except Exception as exc:  # noqa: BLE001 - 取不到就按没有上一场处理，不挡线索推送
            self._logger.warning(f"取上一场编号失败（承诺线索时间词写「之前」）: {exc}", exc=exc)
            return None

    async def _bootstrap_recaps(self) -> None:
        """启动善后：补完上次退出时没整理完的场次，再拼好记忆摘要。"""
        await self._settle_sessions()
        self._sync_current_saves()
        await self._refresh_memory_brief(announce=True)

    def _settle_pending_before_brief(self) -> None:
        """开播时把补整理排到后台，不阻塞开播回调。

        下播整理在后台跑：道别那一轮、等队尾台词（最多 30 秒）、三次模型调用，常超过
        一分钟；开播回调不能同步等它，否则上一场没整理完时开播要卡到模型返回。这里先
        按当前表快照拼记忆摘要，整理在后台跑完后的下一个决策回合重渲时自然生效，这期间记忆摘要
        里没有刚结束那一场的档案。同一场若下播后台整理还在跑，SessionSettler 的按场次
        在途表会让两边共享同一个任务，不会重复调模型。
        """
        if self._settler is None:
            return
        spawn_background_task(
            self._settle_sessions(),
            logger=self._logger,
            tasks=self._memory_tasks,
            label="StreamerAgent.settle_catchup",
        )

    async def refresh_memory_brief(
        self,
        *,
        kind: Optional[SessionKind] = None,
        announce: bool = False,
        speaking_mode: Optional[str] = None,
    ) -> None:
        """同步各游戏当前存档并按记录快照重渲记忆摘要（公开接缝，供决策回合与测试驱动重渲）。"""
        self._sync_current_saves()
        await self._refresh_memory_brief(kind=kind, announce=announce, speaking_mode=speaking_mode)

    async def _refresh_memory_brief(
        self,
        *,
        kind: Optional[SessionKind] = None,
        announce: bool = False,
        speaking_mode: Optional[str] = None,
    ) -> None:
        """按记录快照重渲记忆摘要（每决策回合一次，环节切换说话模式时亦触发）；仓储缺失时为空。

        渲染只依赖表快照与当前环节说话模式：表没变、说话模式没换时输出逐字节相同，Planner 系统提示词的
        前缀缓存仍命中；表变了（直播中纠错、上一场整理刚写完）或切进纯杂谈环节，下一窗就反映出来。
        ``announce`` 只在开播与启动善后打开：那条 info 日志带"上一场编号与播出台词数"，供运营者核对注入内容。
        """
        extension = (
            self._maigo_agent_view.render_brief_extension().strip() if self._maigo_agent_view is not None else ""
        )
        if self._commitments_repo is None or self._archive_repo is None:
            self._memory_brief_text = extension
            self._memory_brief_ids = ()
            self._memory_brief_archive_ids = ()
            self._memory_used_archive_ids = ()
            return
        await self._flush_pending_operator_notes()
        resolved_kind = kind if kind is not None else self._current_session_kind()
        resolved_mode = speaking_mode if speaking_mode is not None else self._current_speaking_mode()
        try:
            brief = await build_brief(
                archive_repo=self._archive_repo,
                commitments_repo=self._commitments_repo,
                kind=resolved_kind,
                min_session_ms=self.typed_config.memory_brief_min_session_ms,
                # 本场点名用过的承诺不再列（用上即停）；没在直播时没有"本场"，整份照列
                chat_repo=self._chat_repo,
                live_session_id=self._current_session_pk(),
                # 分存档的游戏：开头写眼下在哪个存档，上一场别的存档里的事折成一行
                event_repo=self._event_repo,
                current_saves=self._current_saves,
                correction_repo=self._memory_correction_repo,
                game_player_repo=self._game_player_repo,
                privacy_service=self._privacy_service,
                speaking_mode=resolved_mode,
            )
        except Exception as exc:  # noqa: BLE001 - 记忆摘要拼不出来只省这一段，不挡开播
            self._logger.warning(f"拼记忆摘要失败（本场省略记忆摘要段）: {exc}", exc=exc)
            self._memory_brief_text = extension
            self._memory_brief_ids = ()
            self._memory_brief_archive_ids = ()
            self._memory_used_archive_ids = ()
            return
        self._memory_brief_speaking_mode = resolved_mode
        base_text = brief.text.strip()
        if extension and base_text:
            self._memory_brief_text = f"{base_text}\n\n{extension}"
        elif extension:
            self._memory_brief_text = extension
        else:
            self._memory_brief_text = brief.text
        self._memory_brief_ids = brief.commitment_ids
        self._memory_brief_archive_ids = brief.archive_ids
        self._memory_used_archive_ids = brief.used_archive_ids
        if announce:
            await self._log_brief_summary(brief)

    async def _flush_pending_operator_notes(self) -> None:
        """把运营在本场递进来的提醒落进 memory_corrections，使它在本场记忆摘要与下播整理中一直可见。"""
        if not self._pending_operator_notes:
            return
        session_id = self._current_session_pk()
        if self._memory_correction_repo is None or session_id is None:
            self._pending_operator_notes.clear()
            return
        while self._pending_operator_notes:
            note = self._pending_operator_notes.popleft()
            try:
                await self._memory_correction_repo.record_operator_note(
                    live_session_id=int(session_id),
                    content=note,
                )
            except Exception as exc:  # noqa: BLE001 - 单条提醒落库异常不阻塞本回合记忆摘要渲染
                self._logger.warning(f"本场运营常驻提醒落库失败: {exc}", exc=exc)

    async def _log_brief_summary(self, brief: Any) -> None:
        """开播时记一条记忆摘要摘要：上一场编号、档案行数、播出台词数与承诺条数。"""
        if brief.previous_session_id is None:
            self._logger.info(
                f"记忆摘要已装入：没有上一场，承诺 {len(brief.commitment_ids)} 条（{len(brief.text)} 字）"
            )
            return
        speech_count = await self._count_delivered_speech(int(brief.previous_session_id))
        self._logger.info(
            f"记忆摘要已装入：上一场 #{brief.previous_session_id}，档案 {brief.archive_line_count} 行，"
            f"播出台词 {speech_count} 句，承诺 {len(brief.commitment_ids)} 条（{len(brief.text)} 字）"
        )

    async def _count_delivered_speech(self, live_session_id: int) -> int:
        """某场真正播出的台词条数（掉落标记为空的行）；取不到按 0 记并告警。"""
        if self._chat_repo is None:
            return 0
        try:
            lines = await self._chat_repo.list_session_speech_for_settle(live_session_id=int(live_session_id))
        except Exception as exc:  # noqa: BLE001 - 日志统计失败不影响开播
            self._logger.warning(f"统计上一场 #{live_session_id} 播出台词数失败（按 0 记）: {exc}", exc=exc)
            return 0
        return sum(1 for line in lines if line.dropped_at_ms is None)

    async def _lookup_commitment(self, commitment_id: int) -> Any:
        """按编号取一条承诺（Planner 点名后渲染回复器档用）；取不到返回 None。"""
        if self._commitments_repo is None:
            return None
        return await self._commitments_repo.get_commitment(commitment_id=int(commitment_id))

    async def _lookup_archive_line(self, line_id: int) -> Any:
        """按编号取一行档案（Planner 点名后渲染回复器档用）；取不到返回 None。"""
        if self._archive_repo is None:
            return None
        lines = await self._archive_repo.list_lines_by_ids(line_ids=[int(line_id)])
        if not lines:
            return None
        line = lines[0]
        session_id = self._current_session_pk()
        if self._memory_correction_repo is not None and session_id is not None:
            try:
                notes = await self._memory_correction_repo.archive_notes(live_session_id=int(session_id))
                if note := notes.get(int(line_id)):
                    return line.model_copy(update={"text": f"{line.text}（{note}）"})
            except Exception as exc:
                self._logger.warning(f"读档案行 {line_id} 更正失败，保留历史原话：{exc}", exc=exc)
        return line

    def _current_saves_snapshot(self) -> Dict[str, GameSave]:
        """返回各游戏当前所在存档快照；在游戏主控期或尚未同步过存档时主动只读拉取一次，避免跨场检索缺存档上下文。"""
        if not self._current_saves or self._is_game_lead_active():
            self._sync_current_saves()
        return self._current_saves

    async def _fetch_passive_cues_for_game_lead(
        self,
        *,
        game: str,
        texts: Sequence[str] = (),
        players: Sequence[Tuple[str, str]] = (),
        situation: Optional[Any] = None,
        arrived_places: Sequence[str] = (),
        exclude_texts: Sequence[str] = (),
        limit: int = 2,
    ) -> List[str]:
        """供主控游戏 Agent 按需拉取跨场被动记忆记忆线索（复用 MemoryCueProvider，绝不泄露观众隐私）。"""
        if self._memory_cues is None:
            return []
        # 游戏主控期间主播 Planner 零唤醒，按需拉线索前只读同步一次当前存档，确保按存档隔离的档案与玩家线索准确命中；
        # 主播的记忆摘要并不注入游戏 Agent 上下文，因此这里不传 brief_*_ids 屏蔽上一场档案，只共享本场已用与 10 分钟限频
        self._sync_current_saves()
        return await self._memory_cues.cues_for_game_lead(
            game=game,
            texts=texts,
            players=players,
            situation=situation if isinstance(situation, GameSituation) else None,
            arrived_places=arrived_places,
            exclude_texts=exclude_texts,
            current_saves=self._current_saves,
            limit=limit,
        )

    async def _build_game_commitment_ledger(
        self,
        *,
        game: str,
        save_id: str = "",
        player_uuids: Sequence[str] = (),
        limit: int = 8,
    ) -> Dict[str, Any]:
        """为自主主控游戏 Agent 组装当前存档与在场玩家的权威承诺表（只读、零观众隐私泄漏）。

        执行顺序：
        1. 解析当前存档 ID（显式入参优先，缺失时从只读存档快照补齐）与最近三场边界（排除搁了很久的旧账）；
        2. 读取本场未撤回的承诺更正，提取最新 ``progress`` 附注与本场刚结案的承诺；
        3. 解析 ``player_uuids``（排除遗忘名单与待删玩家），优先拉取在场玩家未了结承诺，再补本游戏当前存档公开承诺；
        4. 过滤其他存档与过期旧账并截断至 ``limit``，附带至多 5 条本场刚结案承诺；两者皆空返回 ``{}``。
        """
        normalized_game = (game or "").strip()
        effective_limit = int(limit)
        if self._commitments_repo is None or not normalized_game or effective_limit <= 0:
            return {}

        effective_save_id = (save_id or "").strip()
        if not effective_save_id:
            snap_save = self._current_saves_snapshot().get(normalized_game)
            if snap_save is not None and snap_save.known:
                effective_save_id = snap_save.id

        def _matches_save(item_save_id: str) -> bool:
            c_sid = (item_save_id or "").strip()
            if not effective_save_id or not c_sid:
                return True
            return c_sid == effective_save_id

        session_id = self._current_session_pk()
        recent_session_ids: List[int] = []
        earliest_recent_ms = 0
        if self._archive_repo is not None:
            try:
                bounds = await self._archive_repo.recent_ended_session_bounds(
                    kind=self._current_session_kind(),
                    min_duration_ms=self.typed_config.memory_brief_min_session_ms,
                    exclude_session_id=session_id,
                    limit=3,
                )
                recent_session_ids = [int(item[0]) for item in bounds]
                earliest_recent_ms = int(bounds[2][1]) if len(bounds) >= 3 else 0
            except Exception as exc:  # noqa: BLE001 - 查不到场次边界时不挡承诺表返回
                self._logger.warning(f"拉取承诺表场次边界失败（暂不做搁置过滤）: {exc}", exc=exc)

        progress_by_id: Dict[int, str] = {}
        closed_summary_by_id: Dict[int, str] = {}
        if self._memory_correction_repo is not None and session_id is not None:
            try:
                active = await self._memory_correction_repo.list_for_context(live_session_id=int(session_id))
                updates = [item for item in active if item.target_kind == "commitment"]
                for item in updates:
                    if item.commitment_id is None:
                        continue
                    cid = int(item.commitment_id)
                    cleaned = " ".join(str(item.summary or "").split())
                    if item.verdict == "progress":
                        if cleaned:
                            progress_by_id[cid] = (
                                cleaned
                                if item.live_session_id == session_id
                                else f"第{item.live_session_id}场记录，{cleaned}"
                            )
                    elif item.verdict in TERMINAL_CORRECTION_VERDICTS:
                        closed_summary_by_id.pop(cid, None)
                        closed_summary_by_id[cid] = cleaned or CORRECTION_VERDICT_LABELS.get(item.verdict, item.verdict)
            except Exception as exc:  # noqa: BLE001 - 更正读不到不影响基础未了结承诺表
                self._logger.warning(f"读本场承诺更正失败（承诺表暂不附进展与本场结案）: {exc}", exc=exc)

        player_id_to_name: Dict[int, str] = {}
        if self._game_player_repo is not None and player_uuids:
            seen_uuids: set[str] = set()
            for raw_uid in player_uuids:
                uid = str(raw_uid or "").strip().lower()
                if not uid or uid in seen_uuids:
                    continue
                seen_uuids.add(uid)
                if self._privacy_service is not None:
                    try:
                        if await self._privacy_service.is_player_forgotten(game=normalized_game, uuid=uid):
                            continue
                    except Exception as exc:  # noqa: BLE001 - 查不了遗忘名单时保守跳过该玩家
                        self._logger.warning(f"核对承诺表玩家遗忘名单失败（跳过该玩家）: {exc}", exc=exc)
                        continue
                try:
                    player = await self._game_player_repo.find_player(game=normalized_game, uuid=uid)
                except Exception as exc:  # noqa: BLE001 - 单个玩家查库失败跳过
                    self._logger.warning(f"按 UUID 查玩家失败（跳过）: {exc}", exc=exc)
                    continue
                if player is not None and player.forget_requested_at_ms is None:
                    # 承诺表目标名附带常用称呼锚定，防止主控游戏对照公屏或熟人表时把不同玩家串成同一人
                    player_id_to_name[int(player.id)] = player.display_label() or "玩家"

        player_rows: List[Tuple[Any, str]] = []
        seen_open_ids: set[int] = set()
        for pid, pname in player_id_to_name.items():
            try:
                rows = await self._commitments_repo.list_commitments(
                    statuses=["open"],
                    target_player_id=pid,
                    limit=max(effective_limit, 20),
                )
            except Exception as exc:  # noqa: BLE001 - 单个玩家承诺读取失败跳过
                self._logger.warning(f"读玩家 #{pid} 未了结承诺失败（跳过）: {exc}", exc=exc)
                continue
            for row in rows:
                if row.viewer_id is not None:
                    continue
                if row.game and row.game != normalized_game:
                    continue
                if not _matches_save(row.save_id):
                    continue
                if not (row.what or "").strip():
                    continue
                if is_commitment_dormant(
                    row,
                    recent_session_ids=recent_session_ids,
                    earliest_recent_ms=earliest_recent_ms,
                ):
                    continue
                cid = int(row.id)
                if cid in seen_open_ids:
                    continue
                seen_open_ids.add(cid)
                player_rows.append((row, pname))

        public_rows: List[Tuple[Any, str]] = []
        try:
            game_open = await self._commitments_repo.list_commitments(
                statuses=["open"],
                game=normalized_game,
                limit=100,
            )
        except Exception as exc:  # noqa: BLE001 - 公共承诺读取失败降级
            self._logger.warning(f"读游戏 '{normalized_game}' 未了结承诺失败: {exc}", exc=exc)
            game_open = []
        for row in game_open:
            if row.has_target:
                continue
            if not _matches_save(row.save_id):
                continue
            if not (row.what or "").strip():
                continue
            if is_commitment_dormant(
                row,
                recent_session_ids=recent_session_ids,
                earliest_recent_ms=earliest_recent_ms,
            ):
                continue
            cid = int(row.id)
            if cid in seen_open_ids:
                continue
            seen_open_ids.add(cid)
            public_rows.append((row, "公共"))

        player_rows.sort(
            key=lambda pair: (effective_mentioned_session_id(pair[0]) or 0, int(pair[0].id)),
            reverse=True,
        )
        public_rows.sort(
            key=lambda pair: (effective_mentioned_session_id(pair[0]) or 0, int(pair[0].id)),
            reverse=True,
        )

        open_entries: List[Dict[str, str]] = []
        for row, target_label in [*player_rows, *public_rows][:effective_limit]:
            cid = int(row.id)
            entry: Dict[str, str] = {
                "id": render_commitment_number(cid),
                "target": target_label,
                "what": " ".join(str(row.what or "").split()),
            }
            latest_progress = progress_by_id.get(cid, "")
            if latest_progress:
                entry["progress"] = latest_progress
            open_entries.append(entry)

        closed_entries: List[Dict[str, str]] = []
        for cid, summary in closed_summary_by_id.items():
            try:
                comm = await self._commitments_repo.get_commitment(commitment_id=cid)
            except Exception as exc:  # noqa: BLE001 - 单条回查失败跳过
                self._logger.warning(f"回查本场结案承诺 约#{cid} 失败（跳过）: {exc}", exc=exc)
                continue
            if comm is None or comm.status == "open":
                continue
            if comm.viewer_id is not None:
                continue
            if comm.game and comm.game != normalized_game:
                continue
            if not _matches_save(comm.save_id):
                continue
            if comm.target_player_id is not None and self._game_player_repo is not None:
                try:
                    player = await self._game_player_repo.get_player(player_id=int(comm.target_player_id))
                except Exception as exc:  # noqa: BLE001 - 查不到玩家时保守跳过
                    self._logger.warning(f"核对结案承诺玩家 #{comm.target_player_id} 失败（跳过）: {exc}", exc=exc)
                    continue
                if player is not None:
                    if player.forget_requested_at_ms is not None:
                        continue
                    if self._privacy_service is not None:
                        try:
                            if await self._privacy_service.is_player_forgotten(
                                game=(player.game or normalized_game),
                                uuid=player.uuid,
                            ):
                                continue
                        except Exception as exc:  # noqa: BLE001 - 查不了遗忘名单时保守跳过
                            self._logger.warning(f"核对结案承诺玩家遗忘名单失败（跳过）: {exc}", exc=exc)
                            continue
            closed_entries.append(
                {
                    "id": render_commitment_number(cid),
                    "what": " ".join(str(comm.what or "").split()),
                    "summary": summary,
                }
            )
        closed_entries = closed_entries[-5:]

        if not open_entries and not closed_entries:
            return {}
        return {"open": open_entries, "closed_this_session": closed_entries}

    async def _query_active_short_term_recall(
        self,
        query: str,
        scope: str,
        limit: int,
    ) -> List[RecallEntry]:
        """委托动态主从协调器聚合活跃游戏 Agent 的本场短期记忆条目，并转换为回忆条目。

        隐私边界：私聊条目在未开播或全历史（非本场）检索时一律过滤，防止私聊跨场或面向公开外泄。
        """
        coord = self._lead_coordinator
        if coord is None or not hasattr(coord, "query_active_short_term_memory"):
            return []
        raw_items = await coord.query_active_short_term_memory(query, scope=scope, limit=limit)
        current_sid = self._current_session_pk()
        entries: List[RecallEntry] = []
        for item in raw_items or ():
            is_private = bool(item.get("private", False))
            # 私聊仅限本场且明确本场检索口径时安全保留并标注警示，跨场或未开播一律过滤
            if is_private and (current_sid is None or scope != SCOPE_THIS_STREAM):
                continue
            body = str(item.get("text") or "").strip()
            if not body:
                continue
            source_label = str(item.get("source_label") or "本场游戏记忆").strip()
            timestamp_ms = int(item.get("timestamp_ms") or 0)
            if is_private:
                rendered = f"本场 {source_label}（私聊，仅自己知悉、勿在直播念出）：{body}"
            else:
                rendered = f"本场 {source_label}：{body}"
            entries.append(
                RecallEntry(
                    source="short_term",
                    source_id=0,
                    timestamp_ms=timestamp_ms,
                    text=f"- {rendered}",
                )
            )
        return entries

    async def _collect_memory_cues(
        self, batch: List[Any], open_games: Sequence[str], game_players: Sequence[Tuple[str, str]] = ()
    ) -> Any:
        """本批线索：承诺线索、玩家线索、被动想起的往事线索与老梗线索、老观众在场一行、遗忘回执；没启用线索推送时返回 None。

        记忆摘要里列着的条目交过去：同一件事记忆摘要里有了，线索就不再推一遍。``game_players`` 是本回合在游戏里
        开口或冲她做动作的玩家，(游戏, UUID)：有往来的推一张"这位是谁、和你有过什么"。
        """
        if self._memory_cues is None:
            return None
        return await self._memory_cues.collect(
            batch=list(batch),
            open_games=list(open_games or ()),
            current_saves=self._current_saves,
            situations=self._current_situations(),
            brief_archive_ids=self._memory_brief_archive_ids,
            brief_commitment_ids=self._memory_brief_ids,
            game_tasks=self._game_tasks(),
            game_players=list(game_players),
            recent_enters=self._room_state.recent_unwelcomed_enters(),
        )

    def _game_tasks(self) -> Dict[str, str]:
        """各游戏手上还在做的委派（她交代的原话）：游戏情境查询用，换了委派就是情境变了。"""
        self._planner.workbench.sync_from_delegation_records()
        return {
            agent: delegation.instruction
            for agent, delegation in self._planner.workbench.delegations.items()
            if not delegation.report_kind and delegation.instruction
        }

    def _current_situations(self) -> Dict[str, GameSituation]:
        """各游戏角色眼下离哪些记住的地点多远（只读游戏 Agent 的缓存）；读不到就当这一批没有。"""
        if self._tool_registry is None:
            return {}
        try:
            return self._tool_registry.current_situations(for_agent="streamer")
        except Exception as exc:  # noqa: BLE001 - 读不到情境，这一批地点一路不判
            self._logger.warning(f"读各游戏眼下的情境失败（这一批不判地点到达）: {exc}", exc=exc)
            return {}

    async def _settle_sessions(self) -> None:
        """整理待整理的场次，把承诺与场次档案写进记忆表；没启用时直接返回。

        调度器自己挑场次、自己记录（失败原因进整理报告），这里只兜住意外异常：
        下播回调与启动都不该因为记忆整理崩掉。
        """
        if self._settler is None:
            return
        try:
            await self._settler.settle_pending()
        except Exception as exc:  # noqa: BLE001 - 记忆整理失败不能挡住收播与启动
            self._logger.warning(f"下播整理记忆表出错: {exc}", exc=exc)
            return
        # 补整理写下的档案行与承诺同样马上补进索引
        self._request_index_run()

    async def _consume_opening_wrapup(self) -> Optional[Any]:
        """开播头两窗（且本场尚未受理任何委派）返回上一正式场的【上次收尾】；超出窗口或已委派后收闸。"""
        if not self._opening_wrapup_active or self._last_wrapup_reader is None:
            return None
        if self._opening_wrapup_windows >= OPENING_WRAPUP_MAX_WINDOWS:
            self._opening_wrapup_active = False
            return None
        session_pk = self._current_session_pk()
        if self._event_repo is not None and session_pk is not None:
            try:
                current_delegations = await self._event_repo.list_session_delegations(live_session_id=int(session_pk))
            except Exception as exc:  # noqa: BLE001 - 查不到本场委派时照常按窗口计数决定
                self._logger.warning(f"核对本场委派记录失败（按窗口计数继续注入【上次收尾】）: {exc}", exc=exc)
                current_delegations = []
            if current_delegations:
                self._opening_wrapup_active = False
                return None
        self._opening_wrapup_windows += 1
        if self._opening_wrapup_windows >= OPENING_WRAPUP_MAX_WINDOWS:
            self._opening_wrapup_active = False
        return await self._last_wrapup_reader.build(
            kind=self._current_session_kind(),
            min_session_ms=self.typed_config.memory_brief_min_session_ms,
            live_session_id=session_pk,
            current_saves=self._current_saves,
        )
