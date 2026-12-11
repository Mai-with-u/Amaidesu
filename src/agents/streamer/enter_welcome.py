"""主播 Agent 进房欢迎簇：游戏主控态下的轻量合批秒迎通道（进房名单 → 短合并窗 →
身份事实与熟人别名核查 → 实时现场与危急态判定 → 直通 Replyer 一句点名欢迎）。
纯函数的玩家别名 / 张冠李戴 / 危急态判定 helpers 在模块层，供解说与本簇共用。
"""

from __future__ import annotations

import asyncio
from typing import (
    Any,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from src.modules.tools.models import ToolInvocation
from src.modules.types.emotion_vocab import Emotion
from src.modules.events.payloads.room import RoomMessagePayload
from src.modules.events.payloads.room_state import RoomStateWatchedPayload

from .mouth_reconcile import (
    strip_duplicate_greetings,
)
from .name_mentions import find_name_pos, mentions_name
from .plan import DecisionPlan
from .replyer import TARGET_EXTRA_CHARS, Replyer, is_runaway_speech
from .room_state import ENTER_RENDER_CAP
from .scene_card import brief_of
from .speech_dispatcher import SPEECH_PRIORITY_NORMAL
from .speech_guard import guard
from .game_now import scrub_game_readings

from .round_context import (
    _PROFILE_REPLYER,
)

# 游戏主控态下独立进房欢迎通道的短合并窗口（毫秒）：将数秒内同时进房的新观众合为一句由 Replyer 轻量秒迎
_GAME_LEAD_ENTER_WELCOME_DEBOUNCE_MS = 7_000

# 轻量进房欢迎附带当前游戏活动事实的字符上限：容纳实时现场位置与在跑目标，避免欢迎退化成长篇复述
_ENTER_WELCOME_ACTIVITY_MAX_CHARS = 90
# 进房欢迎回退读取上一条实况解说摘要的保鲜上限（毫秒）：仅在拿不到实时 glance 与在跑步骤时短窗兜底，杜绝播报一分钟前的旧计划
_ENTER_WELCOME_ACTIVITY_FRESH_MS = 45_000
# 进房欢迎危急态抑制窗（毫秒）：近 30 秒内处于受击/战斗/本能急救/刚死亡时切为极简纯打招呼，不展开旧计划
_ENTER_WELCOME_DANGER_WINDOW_MS = 30_000
# 进房欢迎实时读取 glance 参考工具的等待上限（秒）：超时即降级读内存快照，绝不阻塞迎新通路
_ENTER_WELCOME_GLANCE_TIMEOUT_S = 2.0
# 实时 glance 文本降级扫描时的自身危急处境特征词（仅在无结构化 body/entities 字段时对清洗后的自身状态句生效）
_ENTER_WELCOME_DANGER_TERMS: Tuple[str, ...] = (
    "是敌对的",
    "血快没了",
    "残血",
    "掉了一大截血",
    "着火",
    "起火",
    "泡在岩浆",
    "掉进岩浆",
    "正在憋气",
    "正在被",
)
# 实时 glance 纯文本降级扫描时应剔除的非自身即时状态句前缀（告示牌、目标计划、远处条目、设施/友方清单与账号自称）
_ENTER_WELCOME_NON_BODY_BRIEF_PREFIXES: Tuple[str, ...] = (
    "你是",
    "附近告示牌写着：",
    "手上在",
    "手上：",
    "远处",
    "附近有",
    "身边还有",
)
# 实时 glance 结构化敌对实体近身威胁距离门槛（格）：10 格以内或明确锁定角色视为即刻危险，排除 24 格内远端游荡怪
_ENTER_WELCOME_HOSTILE_CLOSE_DISTANCE = 10.0
# 实时 glance 结构化血量危急阈值（常见 20 满血口径下 ≤ 8 即低于四成，视为危险态）
_ENTER_WELCOME_LOW_HEALTH_THRESHOLD = 8.0


def _aliases_for_matched_player(target_name: str, player: Any) -> List[str]:
    """从唯一命中的熟人玩家对象提取可用于替代 ``target_name`` 的已登记称呼列表（保序去重）。"""
    target_key = target_name.strip().lower()
    candidates: List[str] = []
    player_name = str(getattr(player, "name", "") or "").strip()
    if player_name:
        candidates.append(player_name)
    effective_fn = getattr(player, "effective_aliases", None)
    if callable(effective_fn):
        candidates.extend(str(alias or "").strip() for alias in effective_fn())
    result: List[str] = []
    seen: set[str] = {target_key}
    for item in candidates:
        if not item:
            continue
        key = item.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def _extract_commentary_players(
    summary: str,
    about_player: str,
    players_by_key: Mapping[str, Sequence[Any]],
) -> Tuple[str, List[str], Dict[str, List[str]]]:
    """从实况解说摘要与显式同伴名抽取涉及的唯一活跃游戏同伴列表及别名保护表。"""
    clean_about = (about_player or "").strip()
    mentioned_names: List[str] = []
    name_aliases: Dict[str, List[str]] = {}
    seen_names_lower: set[str] = set()
    matched_canonical_lower: set[str] = set()

    def _record(display_name: str, player_obj: Optional[Any]) -> None:
        key = display_name.lower()
        if key not in seen_names_lower:
            seen_names_lower.add(key)
            mentioned_names.append(display_name)
        if player_obj is not None:
            canonical = str(getattr(player_obj, "name", "") or "").strip()
            if canonical:
                matched_canonical_lower.add(canonical.lower())
            aliases = _aliases_for_matched_player(display_name, player_obj)
            if aliases:
                name_aliases[display_name] = aliases

    if clean_about:
        about_hits = players_by_key.get(clean_about.lower(), ())
        _record(clean_about, about_hits[0] if len(about_hits) == 1 else None)

    clean_summary = (summary or "").strip()
    if clean_summary and players_by_key:
        summary_matches: List[Tuple[int, str, Any]] = []
        seen_candidate_canonicals: set[str] = set()
        for key, group in players_by_key.items():
            if len(group) != 1:
                continue
            player_obj = group[0]
            canonical = str(getattr(player_obj, "name", "") or "").strip()
            if not canonical:
                continue
            canonical_key = canonical.lower()
            if canonical_key in matched_canonical_lower or canonical_key in seen_candidate_canonicals:
                continue
            pos = find_name_pos(key, clean_summary)
            if pos < 0:
                continue
            seen_candidate_canonicals.add(canonical_key)
            summary_matches.append((pos, canonical, player_obj))
        summary_matches.sort(key=lambda item: (item[0], item[1].lower()))
        for _pos, canonical, player_obj in summary_matches:
            _record(canonical, player_obj)

    effective_reply_to = clean_about or "、".join(mentioned_names)
    return effective_reply_to, mentioned_names, name_aliases


def _find_misattributed_players(
    speech: str,
    summary: str,
    mentioned_names: Sequence[str],
    name_aliases: Mapping[str, Sequence[str]],
    players_by_key: Mapping[str, Sequence[Any]],
) -> List[str]:
    """检查台词是否遗漏了要点涉及的同伴，反而错叫成未出现在要点里的另一位活跃同伴。"""
    clean_speech = (speech or "").strip()
    if not clean_speech or not mentioned_names or not players_by_key:
        return []
    alias_lookup = {k.strip().lower(): tuple(v) for k, v in name_aliases.items() if k and v}
    omitted_any = False
    for target in mentioned_names:
        target_clean = (target or "").strip()
        if not target_clean:
            continue
        forms = (target_clean, *alias_lookup.get(target_clean.lower(), ()))
        if not any(mentions_name(form, clean_speech) for form in forms):
            omitted_any = True
            break
    if not omitted_any:
        return []

    expected_canonicals: set[str] = set()
    expected_display: set[str] = set()
    for target in mentioned_names:
        t_low = (target or "").strip().lower()
        if not t_low:
            continue
        expected_display.add(t_low)
        for player_obj in players_by_key.get(t_low, ()):
            canon = str(getattr(player_obj, "name", "") or "").strip().lower()
            if canon:
                expected_canonicals.add(canon)
    clean_summary = (summary or "").strip()
    if clean_summary:
        for key, group in players_by_key.items():
            if len(group) == 1 and find_name_pos(key, clean_summary) >= 0:
                canon = str(getattr(group[0], "name", "") or "").strip().lower()
                if canon:
                    expected_canonicals.add(canon)

    misattributed: List[str] = []
    seen_wrong: set[str] = set()
    for key, group in players_by_key.items():
        if len(group) != 1:
            continue
        player_obj = group[0]
        canon = str(getattr(player_obj, "name", "") or "").strip()
        canon_low = canon.lower()
        if not canon or canon_low in expected_canonicals or canon_low in expected_display or key in expected_display:
            continue
        if find_name_pos(key, clean_speech) < 0:
            continue
        if key not in seen_wrong:
            seen_wrong.add(key)
            misattributed.append(key)
    return misattributed


def _clean_glance_brief_for_welcome(brief: str) -> str:
    """清洗参考工具一句话现场供进房欢迎使用：去掉自称账号头与冗长背包清单，只留位置与当前处境。"""
    raw = (brief or "").strip()
    if not raw:
        return ""
    # 去掉末尾全量背包清单（背包明细过长，不适合塞进一句进房欢迎）
    inv_pos = raw.find("背包里有")
    if inv_pos >= 0:
        raw = raw[:inv_pos].strip()
    sentences = [seg.strip() for seg in raw.split("。") if seg.strip()]
    # 去掉首句“你是<账号名>”身份自称，保留位置、状态与手上任务
    if sentences and sentences[0].startswith("你是"):
        sentences = sentences[1:]
    cleaned = scrub_game_readings("。".join(sentences)).strip("。；; ")
    return cleaned


def _strip_non_body_state_from_brief(brief: str) -> str:
    """清洗一句话现场里的非自身实时状态片段（背包、告示牌、目标计划、远处条目与宠物墓碑），供纯文本危急判定降级使用。"""
    raw = (brief or "").strip()
    if not raw:
        return ""
    inv_pos = raw.find("背包里有")
    if inv_pos >= 0:
        raw = raw[:inv_pos].strip()
    kept: List[str] = []
    for seg in raw.split("。"):
        sentence = seg.strip()
        if not sentence:
            continue
        if sentence.startswith(_ENTER_WELCOME_NON_BODY_BRIEF_PREFIXES):
            continue
        # 宠物/同伴的历史死亡或墓碑提示不属于角色此刻自身处于危急态
        if "墓碑" in sentence or "死了" in sentence:
            continue
        kept.append(sentence)
    return "。".join(kept)


def _glance_shows_danger(data: Any, brief: str) -> bool:
    """从参考工具结构化结果或清洗后的一句话现场判断角色此刻是否处于敌对逼近、低血或环境危急态。

    判定优先级：
    1. 存在结构化 ``body`` 或 ``entities`` 时仅以结构化字段为准：
       - ``entities`` 中的敌对生物须明确锁定角色（``targeting_me=True``）、距离 ``<= 10`` 格，或缺失距离字段时保守视作近身威胁，
         避免 24 格内远端不构成威胁的游荡怪误触发危急态；
       - ``body`` 中存在着火/入岩浆/死亡状态或血量不高于危急阈值即判危险；
       - 结构化字段齐全且安全时直接返回 ``False``，不再回落扫描 ``brief`` 文本（防止告示牌、计划目标、背包或宠物墓碑误触发）。
    2. 仅当无结构化 ``body``/``entities`` 时，退化为对清洗后的纯文本 ``brief`` 匹配自身实时危急词。
    """
    has_structured = False
    if isinstance(data, dict):
        entities = data.get("entities")
        if isinstance(entities, list):
            has_structured = True
            for entity in entities:
                if not isinstance(entity, dict) or entity.get("hostile") is not True:
                    continue
                if entity.get("targeting_me") is True:
                    return True
                distance = entity.get("distance")
                if isinstance(distance, (int, float)) and not isinstance(distance, bool):
                    if float(distance) <= _ENTER_WELCOME_HOSTILE_CLOSE_DISTANCE:
                        return True
                else:
                    # 上游未提供距离字段时保守视作近身敌对威胁
                    return True
        body = data.get("body")
        if isinstance(body, dict):
            has_structured = True
            if body.get("on_fire") or body.get("in_lava") or body.get("dead") or body.get("dying"):
                return True
            health = body.get("health")
            if (
                isinstance(health, (int, float))
                and not isinstance(health, bool)
                and float(health) <= _ENTER_WELCOME_LOW_HEALTH_THRESHOLD
            ):
                return True
        if has_structured:
            return False
    cleaned_text = _strip_non_body_state_from_brief(brief)
    return bool(cleaned_text) and any(term in cleaned_text for term in _ENTER_WELCOME_DANGER_TERMS)


class StreamerEnterWelcomeMixin:
    """进房欢迎：合批秒迎通道与身份事实核查。"""

    async def _on_room_state_watched(
        self,
        event_name: str,
        payload: RoomStateWatchedPayload,
        source: str,
    ) -> None:
        """``room.state.watched_count`` 回调：更新 RoomState 累计观看快照。

        仅记账数据源（background 轻循环经 get_snapshot 写 live_sessions），
        与决策链无关。
        """
        del event_name, source
        self._room_state.set_audience_total(payload.audience_total, now_ms=payload.timestamp_ms)

    async def _on_room_enter(
        self,
        event_name: str,
        payload: RoomMessagePayload,
        source: str,
    ) -> None:
        """``room.message.enter`` 回调：记 RoomState 进房名单，游戏主控态下触发独立轻量合批秒迎。

        观众进房名单经【房间活跃度】行进决策上下文，供欢迎话术顺口点名。
        游戏自主主控期间，常规主动发言已降频为 90 秒冷场兜底且易被解说复位计时器，
        因此在此处为新进房且尚未被欢迎的观众启用独立短合并窗（默认 7 秒），直通轻量 Replyer
        合并为一句热情点名欢迎，不唤醒重型 Planner。
        """
        del event_name, source
        # 候场期间彻底隔离：进房消息不入房态名单，开播后也不带候场遗留进房
        if self._is_prelive_active():
            return
        enter_ts = payload.timestamp_ms or self._clock()
        user_id = (payload.user.id or "").strip() if payload.user is not None else ""
        user_name = (payload.user.name or "").strip() if payload.user is not None else ""
        recorded = self._room_state.record_enter(user_id, user_name, now_ms=enter_ts)
        if not recorded or not user_name or not self._should_use_game_lead_enter_welcome():
            return
        # 按用户去重加入待合批队列，首人触发短合并窗口任务，避免连续进房重复排队
        key = user_id or user_name.lower()
        if not any((uid or uname.lower()) == key for uid, uname in self._pending_enter_welcomes):
            self._pending_enter_welcomes.append((user_id, user_name))
        if self._enter_welcome_task is None or self._enter_welcome_task.done():
            self._enter_welcome_task = asyncio.create_task(
                self._run_enter_welcome_loop(),
                name="StreamerAgent.enter_welcome",
            )

    def _should_use_game_lead_enter_welcome(self) -> bool:
        """是否满足游戏主控态独立轻量进房欢迎门禁：运行中 + 开播中 + 非维护非候场 + 非收尾态 + 处于游戏主控。"""
        return (
            self._running
            and self._live_active
            and not self._maintenance_active
            and not self._is_prelive_active()
            and self._closings_in_flight == 0
            and self._is_game_lead_active()
        )

    def _cancel_enter_welcome_sync(self) -> None:
        """同步取消在途进房欢迎任务并清空待迎缓冲（供同步状态切换回调调用）。"""
        self._pending_enter_welcomes.clear()
        task = self._enter_welcome_task
        self._enter_welcome_task = None
        if task is not None and not task.done():
            task.cancel()

    async def _cancel_enter_welcome_task(self) -> None:
        """取消在途进房欢迎任务并等待退出（停机、下播或新开场清场时调用，幂等）。"""
        self._pending_enter_welcomes.clear()
        task = self._enter_welcome_task
        self._enter_welcome_task = None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _run_enter_welcome_loop(self) -> None:
        """游戏主控态进房合批欢迎循环：等待短合并窗后将同批刚进房观众交由 Replyer 合为一句播报。"""
        current_task = asyncio.current_task()
        try:
            while self._pending_enter_welcomes and self._should_use_game_lead_enter_welcome():
                if self._enter_welcome_debounce_ms > 0:
                    if self._enter_welcome_wait is not None:
                        await self._enter_welcome_wait(self._enter_welcome_debounce_ms)
                    else:
                        await asyncio.sleep(self._enter_welcome_debounce_ms / 1000.0)
                if not self._should_use_game_lead_enter_welcome():
                    self._pending_enter_welcomes.clear()
                    return
                # 取出本批尚未被其他路径欢迎的观众，单批最多 ENTER_RENDER_CAP 位防点名过长
                batch_entries: List[Tuple[str, str]] = []
                seen_keys: set[str] = set()
                while self._pending_enter_welcomes and len(batch_entries) < ENTER_RENDER_CAP:
                    uid, uname = self._pending_enter_welcomes.pop(0)
                    if not uname or self._room_state.is_welcomed(user_id=uid, user_name=uname):
                        continue
                    key = uid or uname.lower()
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    batch_entries.append((uid, uname))
                if not batch_entries:
                    continue
                await self._speak_enter_welcome_batch(batch_entries)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 轻量欢迎异常隔离，绝不阻断事件循环
            self._logger.exception(f"游戏主控轻量进房欢迎循环异常: {exc}")
        finally:
            if self._enter_welcome_task is current_task:
                self._enter_welcome_task = None

    async def _load_active_players_by_key(self) -> Dict[str, List[Any]]:
        """预加载当前存档且未申请遗忘的常驻游戏玩家，按账号名与常用称呼（小写）建立查询索引。"""
        players_by_key: Dict[str, List[Any]] = {}
        if self._game_player_repo is None or not hasattr(self._game_player_repo, "list_players"):
            return players_by_key
        try:
            rows = await self._game_player_repo.list_players(limit=200)
        except Exception as exc:  # noqa: BLE001 - 玩家表读不到不影响主链
            self._logger.warning(f"读取游戏玩家列表失败（已省略熟人别名）: {exc}", exc=exc)
            return players_by_key
        for player in rows:
            if getattr(player, "forget_requested_at_ms", None) is not None:
                continue
            player_name = str(getattr(player, "name", "") or "").strip()
            if not player_name:
                continue
            if self._current_saves:
                active_save = self._current_saves.get(getattr(player, "game", ""))
                if active_save is None:
                    continue
                saves = getattr(player, "saves", ()) or ()
                if active_save.known and saves and not any(item.save_id == active_save.id for item in saves):
                    continue
            if self._privacy_service is not None:
                try:
                    if await self._privacy_service.is_player_forgotten(game=player.game, uuid=player.uuid):
                        continue
                except Exception as exc:  # noqa: BLE001 - 隐私核查失败时保守跳过
                    self._logger.warning(f"核对玩家 #{player.id} 遗忘名单失败（已跳过）: {exc}", exc=exc)
                    continue
            keys = {player_name.lower()}
            effective_fn = getattr(player, "effective_aliases", None)
            aliases = list(effective_fn()) if callable(effective_fn) else []
            for alias in aliases:
                cleaned = str(alias or "").strip()
                if cleaned:
                    keys.add(cleaned.lower())
            for key in keys:
                players_by_key.setdefault(key, []).append(player)
        return players_by_key

    async def _lookup_player_aliases(self, names: Sequence[str]) -> Dict[str, List[str]]:
        """为一批观众/同伴名称查询唯一命中的未遗忘熟人别名表，供 Replyer 保名时识别亲切称呼。"""
        cleaned_names = [str(name or "").strip() for name in names if isinstance(name, str) and name.strip()]
        if not cleaned_names:
            return {}
        players_by_key = await self._load_active_players_by_key()
        if not players_by_key:
            return {}
        alias_map: Dict[str, List[str]] = {}
        for name in cleaned_names:
            matched_players = players_by_key.get(name.lower(), [])
            if len(matched_players) != 1:
                continue
            aliases = _aliases_for_matched_player(name, matched_players[0])
            if aliases:
                alias_map[name] = aliases
        return alias_map

    async def _resolve_enter_viewer_facts_and_aliases(
        self,
        entries: Sequence[Tuple[str, str]],
    ) -> Tuple[List[str], Dict[str, List[str]]]:
        """按已注入的观众仓储与游戏常驻玩家表核查刚进房观众的身份事实与熟人别名表；无记录或已遗忘时不附注。"""
        notes: List[str] = []
        name_aliases: Dict[str, List[str]] = {}
        current_session_id = self._current_session_pk()

        # 预加载当前存档未申请遗忘的游戏玩家（用于按账号名/常用称呼精确匹配熟人，绝不读取删除专用对号表）
        players_by_key = await self._load_active_players_by_key()

        for uid, uname in entries:
            cleaned_name = (uname or "").strip()
            if not cleaned_name:
                continue

            # 隐私不记录名单先闸：命中遗忘名单的观众立即跳过全部身份附注，杜绝跨表穿透匹配游戏玩家
            if uid and self._privacy_service is not None and hasattr(self._privacy_service, "is_external_id_forgotten"):
                try:
                    if await self._privacy_service.is_external_id_forgotten(
                        id_kind="account", external_id=uid
                    ) or await self._privacy_service.is_external_id_forgotten(id_kind="open", external_id=uid):
                        continue
                except Exception as exc:  # noqa: BLE001 - 查不了遗忘名单时保守跳过，避免误附注隐私身份
                    self._logger.warning(
                        f"轻量进房欢迎核对观众 {cleaned_name!r} 遗忘名单失败（已跳过附注）: {exc}", exc=exc
                    )
                    continue

            facts: List[str] = []

            # 查真实历史到访记录：已申请遗忘的观众立即跳过全部附注，仅对未遗忘且有真实过往场次的观众附注熟度
            if self._viewer_repo is not None and hasattr(self._viewer_repo, "resolve_presence_stats"):
                try:
                    stats = await self._viewer_repo.resolve_presence_stats(
                        external_id=uid,
                        user_name=cleaned_name,
                        current_session_id=current_session_id,
                    )
                except Exception as exc:  # noqa: BLE001 - 观众历史查询失败不阻断进房欢迎
                    self._logger.warning(
                        f"轻量进房欢迎查询观众 {cleaned_name!r} 到访记录失败（已省略）: {exc}", exc=exc
                    )
                    stats = None
                if stats is not None and stats.forget_requested_at_ms is not None:
                    continue
                if stats is not None:
                    tier = stats.familiarity_tier
                    if tier == "close":
                        facts.append("常来的老熟人")
                    elif tier == "regular":
                        facts.append("来过多次的老观众")
                    elif stats.earlier_sessions >= 1:
                        facts.append("之前来过直播间的熟面孔")

            # 仅在唯一命中某位常驻游戏玩家的账号名或常用称呼时附注熟人身份并登记别名，避免重名误认
            matched_players = players_by_key.get(cleaned_name.lower(), [])
            if len(matched_players) == 1:
                player = matched_players[0]
                effective_fn = getattr(player, "effective_aliases", None)
                aliases = list(effective_fn()) if callable(effective_fn) else []
                if aliases:
                    facts.append(f"游戏里的熟人（账号 {player.name}，常叫：{'、'.join(aliases)}）")
                else:
                    facts.append(f"游戏里的熟人（账号 {player.name}）")
                alt_names = _aliases_for_matched_player(cleaned_name, player)
                if alt_names:
                    name_aliases[cleaned_name] = alt_names

            if facts:
                notes.append(f"{cleaned_name}：{'，'.join(facts)}")
        return notes, name_aliases

    async def _describe_enter_viewer_facts(self, entries: Sequence[Tuple[str, str]]) -> List[str]:
        """按已注入的观众仓储与游戏常驻玩家表核查刚进房观众的真实身份事实；无记录或已申请遗忘时不附注。"""
        notes, _ = await self._resolve_enter_viewer_facts_and_aliases(entries)
        return notes

    async def _read_live_welcome_context(self) -> Tuple[str, bool]:
        """实时拉取进房欢迎所需的现场快照与危急态，返回 ``(实时活动摘要, 是否危急态)``。

        触发与执行顺序：
        1. 先核对近 30 秒身体侧危急事件（高危受击/本能急救/意外阵亡）；已处于危急窗内直接短路返回 ``("", True)``，
           不再发起参考工具调用以避免受击态无谓延迟与 I/O；
        2. 非危急窗内若已装配参考工具（如 ``glance``），限时拉取最新实时现场，同步判定实时近身敌对/低血/环境危险；
        3. 若实时现场显示危急态，直接返回 ``("", True)`` 让迎新切为极简纯打招呼；
        4. 正常态下按“实时 glance + 在跑步骤 -> 45 秒内解说摘要兜底 -> 活跃委派兜底”产出当下活动事实，
           实时 glance 可用时绝不回退读陈旧解说摘要。
        """
        now = self._clock()
        in_danger = (
            self._last_body_danger_ms > 0 and (now - self._last_body_danger_ms) <= _ENTER_WELCOME_DANGER_WINDOW_MS
        )
        # 已处于近 30 秒身体侧危急窗内时直接短路切极简纯打招呼，避免危急态仍调用参考工具增加延迟
        if in_danger:
            return "", True
        live_glance = ""

        if self._tool_registry is not None and self.typed_config.reference_tools:
            for tool_name in self.typed_config.reference_tools:
                try:
                    result = await asyncio.wait_for(
                        self._tool_registry.invoke(
                            ToolInvocation(
                                tool_name=tool_name,
                                arguments={},
                                source="enter_welcome",
                                caller_profile=_PROFILE_REPLYER,
                                invoking_agent="streamer",
                            )
                        ),
                        timeout=_ENTER_WELCOME_GLANCE_TIMEOUT_S,
                    )
                except asyncio.TimeoutError:
                    self._logger.warning(f"轻量进房欢迎读取实时参考工具 '{tool_name}' 超时，降级读本地快照")
                    continue
                except Exception as exc:  # noqa: BLE001 - 实时现场读取失败降级，不阻断进房欢迎
                    self._logger.warning(f"轻量进房欢迎读取实时参考工具 '{tool_name}' 失败: {exc}", exc=True)
                    continue
                if not result.success:
                    continue
                data = result.structured_content
                if isinstance(data, dict) and data.get("unavailable"):
                    continue
                brief = brief_of(data)
                if _glance_shows_danger(data, brief):
                    in_danger = True
                cleaned_brief = _clean_glance_brief_for_welcome(brief)
                if not cleaned_brief and isinstance(data, dict):
                    work = data.get("work")
                    if isinstance(work, dict):
                        goals = work.get("goals")
                        if isinstance(goals, list) and goals and isinstance(goals[0], dict):
                            purpose = str(goals[0].get("purpose") or "").strip()
                            doing = str(goals[0].get("doing") or "").strip()
                            if purpose and doing:
                                cleaned_brief = scrub_game_readings(f"正在{purpose}（{doing}）").strip()
                            elif purpose:
                                cleaned_brief = scrub_game_readings(f"正在{purpose}").strip()
                        elif work.get("state"):
                            cleaned_brief = scrub_game_readings(str(work["state"])).strip()
                if cleaned_brief or in_danger:
                    live_glance = cleaned_brief
                    break

        if in_danger:
            return "", True
        return self._current_activity_fact(live_glance=live_glance), False

    def _current_activity_fact(self, *, live_glance: str = "") -> str:
        """拼装进房欢迎的当前游戏活动精简事实（无有效近期活动返回空串）。

        读取优先级：
        1. 实时 ``glance`` 现场（当前维度/位置/手上目标）结合任务账本在跑步骤（``_latest_game_step``）；
           实时 ``glance`` 可用时绝不回退读历史解说摘要，避免播报过时计划；
        2. 无实时 ``glance`` 时优先读当前主控或活跃游戏在任务账本里正在运行的最新一步目的；
        3. 其次仅在 45 秒保鲜窗内回退读最新游戏实况解说/里程碑摘要（维度切换或死亡会立即清空旧摘要）；
        4. 兜底读手头仍在进行中的委派原话。
        """
        now = self._clock()
        glance_text = " ".join((live_glance or "").split()).strip()
        active_step = ""

        # 读取主控或活跃游戏此刻在跑的步骤目的（纯内存查 TaskLedger）
        active_lead = self._active_game_lead_agent()
        probe_games: List[str] = [active_lead] if active_lead else self._playing_games()
        for game_name in probe_games:
            step, _step_at_ms = self._latest_game_step(game_name)
            cleaned_step = scrub_game_readings(step).strip()
            if cleaned_step:
                active_step = cleaned_step
                break

        candidate = ""
        # 1) 实时 glance 优先：把正在跑的步骤放最前面免被长 glance 截断，绝不再回退读旧解说摘要
        if glance_text:
            if active_step and active_step not in glance_text:
                candidate = f"正在{active_step}；{glance_text}"
            else:
                candidate = glance_text
        # 2) 无实时 glance 时优先用此刻在跑的步骤
        elif active_step:
            candidate = active_step
        # 3) 仅在短保鲜窗内兜底使用近期解说/里程碑摘要；已过期时自然落入第 4 级活跃委派兜底
        elif (
            self._latest_game_activity_summary
            and self._latest_game_activity_ms > 0
            and (now - self._latest_game_activity_ms) <= _ENTER_WELCOME_ACTIVITY_FRESH_MS
        ):
            candidate = self._latest_game_activity_summary
        # 4) 兜底读手头仍在进行中的委派原话
        else:
            workbench = getattr(self._planner, "workbench", None)
            delegations = getattr(workbench, "delegations", None)
            if isinstance(delegations, dict):
                for delegation in delegations.values():
                    if not getattr(delegation, "report_kind", "") and getattr(delegation, "instruction", ""):
                        cleaned_inst = scrub_game_readings(str(delegation.instruction)).strip()
                        if cleaned_inst:
                            candidate = cleaned_inst
                            break

        if not candidate:
            return ""
        flat = " ".join(candidate.split())
        if len(flat) <= _ENTER_WELCOME_ACTIVITY_MAX_CHARS:
            return flat
        return f"{flat[:_ENTER_WELCOME_ACTIVITY_MAX_CHARS]}…"

    async def _speak_enter_welcome_batch(self, entries: Sequence[Tuple[str, str]]) -> None:
        """把一批刚进房的未欢迎观众直通 Replyer 生成一句点名欢迎并播报，播后仅核销确实点到名的观众。"""
        names = [uname for _uid, uname in entries if uname]
        if not names:
            return
        async with self._enter_welcome_lock:
            if not self._should_use_game_lead_enter_welcome():
                return
            joined_names = "、".join(names)
            viewer_notes, name_aliases = await self._resolve_enter_viewer_facts_and_aliases(entries)
            activity_fact, in_danger = await self._read_live_welcome_context()
            if in_danger:
                # 角色处于近 30 秒受击/战斗/刚死亡等危急态：切为极简纯打招呼，不附带旧活动或流程单计划，避免挨打时欢快长段迎客
                fact_lines = [
                    f"刚进直播间待欢迎的观众：{joined_names}",
                    "游戏里此刻正忙于应对受击、战斗或刚阵亡的突发状况，请只用极简短的一句顺口打个招呼点到每位观众昵称，不展开谈论游戏计划或过时活动。",
                    "未附注身份说明的观众只按刚进直播间自然招呼，不凭空猜测对方是不是第一次来。",
                ]
                if viewer_notes:
                    fact_lines.append("已核实的观众身份事实：" + "；".join(viewer_notes))
                reply_guidance = f"手头正忙着应对突发状况，只用极简一句顺口跟刚进房的观众（{joined_names}）打个招呼即可，不展开谈论活动或计划"
                welcome_emotion = Emotion.NEUTRAL
                welcome_intensity = 0.4
                rundown_text: Optional[str] = None
            else:
                fact_lines = [
                    f"刚进直播间待欢迎的观众：{joined_names}",
                    "请用自然热情的口语逐一点名欢迎以上每一位观众，不要漏掉任何人的昵称，不要展开讲游戏操作。",
                    "未附注身份说明的观众只按刚进直播间自然招呼，不凭空猜测对方是不是第一次来。",
                    "只围绕这里给出的事实自然欢迎；若顺口提及当下在做什么，仅限下面给出的当前游戏活动，未给出时只做欢迎不补充活动细节。",
                ]
                if activity_fact:
                    fact_lines.append(f"当前游戏活动：{activity_fact}")
                if viewer_notes:
                    fact_lines.append("已核实的观众身份事实：" + "；".join(viewer_notes))
                reply_guidance = f"顺口逐一点名欢迎刚进直播间的观众（{joined_names}），一两句热情自然的短话就好"
                welcome_emotion = Emotion.HAPPY
                welcome_intensity = 0.5
                rundown_text = self._rundown_coord.build_text_sync()
            state_facts = "\n".join(fact_lines)
            plan = DecisionPlan(
                should_reply=True,
                target=None,
                topic_summary=f"欢迎观众进房：{joined_names}",
                reply_guidance=reply_guidance,
                emotion=welcome_emotion,
                intensity=welcome_intensity,
            )
            recent_speeches = self._spoken_log.recent_texts(limit=8)
            extra_generate_kwargs: Dict[str, Any] = {"name_aliases": name_aliases} if name_aliases else {}
            try:
                # 进房欢迎对象是直播间观众而非游戏同伴：必须置 reply_to=""、通过 keep_names 保留观众昵称，
                # 同时透传已登记熟人别名，避免初稿亲切喊别名时被机械补拼原账号名
                generated = await self._replyer.generate(
                    plan=plan,
                    batch=[],
                    history=[],
                    rundown=rundown_text,
                    state_facts=state_facts,
                    recent_speeches=recent_speeches,
                    reply_to="",
                    keep_names=names,
                    speech_mode="play",
                    **extra_generate_kwargs,
                )
            except Exception as exc:  # noqa: BLE001 - Replyer 异常隔离，保留未欢迎状态待下次进房补迎
                self._logger.exception(f"轻量进房欢迎调用 Replyer 异常（names={joined_names}）: {exc}")
                return

            if not generated or not isinstance(generated, dict):
                return
            raw_speech = str(generated.get("speech") or "").strip()
            if not raw_speech:
                return

            final_speech = self._guard_replyer_speech(
                raw_speech,
                reply_to="",
                required_names=names,
                name_aliases=name_aliases,
                log_label="轻量进房欢迎",
            )
            if final_speech is None:
                return
            if not final_speech or not self._should_use_game_lead_enter_welcome():
                return

            # 并发飞行窗口复核：Replyer 生成期间若并发决策轮已欢迎了本批观众，剥除重复欢迎分句，剥空则跳过不播
            still_unwelcomed = [
                uname
                for uid, uname in entries
                if uname and not self._room_state.is_welcomed(user_id=uid, user_name=uname)
            ]
            final_speech, stripped_dup = strip_duplicate_greetings(
                final_speech,
                self._room_state.welcomed_names,
                unwelcomed_names=still_unwelcomed,
            )
            if stripped_dup and not final_speech:
                self._logger.info("轻量进房欢迎在生成期间已被并发轮次覆盖，跳过重复播报")
                return
            if not final_speech:
                return

            now = self._clock()
            reply_payload: Dict[str, Any] = {
                "speech": final_speech,
                "emotion": {"name": welcome_emotion.value, "intensity": welcome_intensity},
                "llm_request_id": generated.get("llm_request_id"),
            }
            dispatched = await self._speech.dispatch(
                reply_payload,
                round_id=f"enter_welcome_{now}",
                priority=SPEECH_PRIORITY_NORMAL,
                allow_hard_interrupt=False,
                source="enter_welcome",
            )
            if dispatched is None:
                return

            spoken_text = dispatched[0]
            # 按实际说出的文本核销已欢迎表：命中原昵称或该观众的已登记熟人别名均视为已欢迎，避免反复欢迎
            self._room_state.note_spoken(spoken_text)
            for uid, uname in entries:
                cleaned_uname = (uname or "").strip()
                aliases = name_aliases.get(cleaned_uname, ())
                if aliases and any(mentions_name(alias, spoken_text) for alias in aliases):
                    self._room_state.mark_welcomed(user_id=uid, user_name=cleaned_uname)
            self._room_state.record_speech(self._clock())
            self._last_silence_nudge_ms = None
            await self._scope.remember_round([], speech=spoken_text, batch_persisted=True)

    def _guard_replyer_speech(
        self,
        raw_speech: str,
        *,
        reply_to: str,
        required_names: Sequence[str] = (),
        name_aliases: Optional[Mapping[str, Sequence[str]]] = None,
        log_label: str,
    ) -> Optional[str]:
        """对直通 Replyer 的输出做外层极端长文熔断与敏感词兜底；常规短话直接放行、不硬裁。"""
        has_target = bool(reply_to or required_names)
        budget_fn = getattr(self._replyer, "budget_for", None)
        if callable(budget_fn):
            budget = int(budget_fn("play", has_target=has_target))
        else:
            base_budget = int(self.typed_config.speech_max_chars)
            if base_budget <= 0:
                budget = 0
            elif has_target:
                budget = base_budget + TARGET_EXTRA_CHARS
            else:
                budget = base_budget

        # 与 Replyer 内层复用同一极端长文熔断判据：正常一两句不硬裁，仅失控长文或超预算分段时截到 budget 内
        cut_limit = budget if is_runaway_speech(raw_speech, budget) else 0
        verdict = guard(raw_speech, speech_max_chars=cut_limit, word_filter=self._word_filter)
        if verdict.text is None:
            self._logger.info(f"{log_label}台词命中敏感词过滤，整条丢弃")
            return None
        candidate = verdict.text.strip()

        # 真实 Replyer 内层已完成熔断与保名补回：若外层截句把原本保住的称呼（含已登记别名）切丢，
        # 仅保留敏感词净化后的完整保名句，避免多观众欢迎或带同伴解说被二次截断丢名
        alias_lookup = {k.strip().lower(): tuple(v) for k, v in (name_aliases or {}).items() if k and v}

        def _has_name_or_alias(name: str, text: str) -> bool:
            if mentions_name(name, text):
                return True
            return any(mentions_name(alias, text) for alias in alias_lookup.get(name.strip().lower(), ()))

        if (
            isinstance(self._replyer, Replyer)
            and required_names
            and candidate != raw_speech.strip()
            and any(
                _has_name_or_alias(name, raw_speech) and not _has_name_or_alias(name, candidate)
                for name in required_names
            )
        ):
            filtered_only = guard(raw_speech, speech_max_chars=0, word_filter=self._word_filter)
            if filtered_only.text is None:
                self._logger.info(f"{log_label}台词命中敏感词过滤，整条丢弃")
                return None
            return filtered_only.text.strip()
        return candidate
