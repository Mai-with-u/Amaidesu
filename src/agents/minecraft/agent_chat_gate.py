"""MinecraftAgent 的本场短期记忆、游戏公屏门控合批与被动线索方法（混入类，由 MinecraftAgent 继承）。

方法由 MinecraftAgent 继承组装；跨簇共享的常量与模块函数
分别落在 config.py 与各簇模块，经模块导入引用。
"""

from __future__ import annotations

import asyncio
import inspect
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from src.agents.minecraft.chat_attribution import format_chat_sender, name_in_text
from src.agents.minecraft.creature_book import creature_from_record, creature_record
from src.agents.minecraft.maicraft import (
    OBSERVE,
    MaicraftReply,
)
from src.agents.minecraft.place_marks import PlaceMark
from src.agents.minecraft.player_interactions import (
    build_player_alias_index,
)
from src.agents.minecraft.public_chat_split import (
    _MAX_SEQUENCE_GOAL_DEPTH,
    _ability_short_name,
    _read_chat_goal_message,
)
from src.agents.minecraft.world_identity import world_ref_of
from src.modules.events.payloads.game_chat import GameChatPayload, GameSelfChattedPayload
from src.modules.types.game_situation import GameSituation
from src.modules.utils.time_utils import now_ms

from .agent_react import _FAULT_FATAL_MODEL
from .config import _GAME

# 纯进退服系统消息键前缀与常见中英文纯进退服文本正则（仅过滤进退服噪声，不拦截权限/领地/插件反馈）
_SYSTEM_JOIN_KEY_PREFIX = "multiplayer.player.joined"
_SYSTEM_LEAVE_KEY_PREFIX = "multiplayer.player.left"
_SYSTEM_JOIN_LEAVE_KEY_PREFIXES = (_SYSTEM_JOIN_KEY_PREFIX, _SYSTEM_LEAVE_KEY_PREFIX)
_SYSTEM_JOIN_LEAVE_TEXT_RE = re.compile(
    r"^(?:[\[\(]?[+-][\]\)]?\s*\S+|\S+(?:\s*\([^)]+\))?\s*(?:joined the game|left the game|加入了游戏|退出了游戏|离开了游戏)\s*[.。!！]?)$",
    re.IGNORECASE,
)

# 进退服播报的玩家名提取正则：与噪声判据同构，另捕获玩家名与进出措辞（键缺方向时按文本判）
_SYSTEM_JOIN_LEAVE_PLAYER_TEXT_RE = re.compile(
    r"^(?:"
    r"[\[\(]?(?P<sign>[+-])[\]\)]?\s*(?P<name_prefixed>\S+)"
    r"|(?P<name_sentenced>\S+)(?:\s*\([^)]+\))?\s*(?P<verb>joined the game|left the game|加入了游戏|退出了游戏|离开了游戏)\s*[.。!！]?"
    r")$",
    re.IGNORECASE,
)

# 实时游戏公屏发言人别名索引缓存有效期（秒）：减少高频公屏查库，兼顾运营在记忆页调整称呼后的时效
_PLAYER_ALIAS_CACHE_TTL_S = 60.0


def _is_system_join_leave_noise(content: str, message_key: str) -> bool:
    """判断一条系统消息是否为纯玩家进退服提示噪声。"""
    if message_key and message_key.startswith(_SYSTEM_JOIN_LEAVE_KEY_PREFIXES):
        return True
    cleaned = " ".join((content or "").split())
    if not cleaned:
        return True
    return bool(_SYSTEM_JOIN_LEAVE_TEXT_RE.match(cleaned))


def _extract_join_leave_player(content: str, message_key: str) -> Optional[Tuple[str, bool]]:
    """从纯进退服系统播报提取 ``(玩家名, 是否进服)``；非纯进退服文本返回 None。

    玩家名取自播报文本（含 ``[+] 名字`` 与 ``名字 加入了游戏`` 两种常见形态，与噪声判据同构）；
    进出方向优先按翻译键前缀判定，无键时按措辞与符号判断。带空格的玩家名不在提取范围内
    （这类播报本就被键判据整条过滤，维持现状）。
    """
    cleaned = " ".join((content or "").split())
    match = _SYSTEM_JOIN_LEAVE_PLAYER_TEXT_RE.match(cleaned)
    if match is None:
        return None
    name = " ".join((match.group("name_prefixed") or match.group("name_sentenced") or "").split())
    if not name:
        return None
    if message_key.startswith(_SYSTEM_JOIN_KEY_PREFIX):
        joined = True
    elif message_key.startswith(_SYSTEM_LEAVE_KEY_PREFIX):
        joined = False
    elif match.group("sign") is not None:
        joined = match.group("sign") == "+"
    else:
        verb = (match.group("verb") or "").casefold()
        joined = verb.startswith("joined") or "加入" in verb
    return name, joined


def _is_ascii_name_char(ch: str) -> bool:
    """该字符是否属于 ASCII 名字字符（字母/数字/下划线），用于全名匹配的边界判定。"""
    return ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9") or ch == "_"


def _folded_covering_names(aliases_by_name: Mapping[str, Tuple[str, ...]]) -> Tuple[str, ...]:
    """把玩家称呼索引里的全部名字（账号名与称呼）折叠为 casefold 去重元组，供全名匹配的前缀覆盖判。"""
    folded: List[str] = []
    seen: set[str] = set()
    for account, aliases in aliases_by_name.items():
        for raw in (account, *aliases):
            name = " ".join(str(raw).split()).casefold()
            if name and name not in seen:
                folded.append(name)
                seen.add(name)
    return tuple(folded)


def _covered_by_longer_name(
    folded_text: str,
    idx: int,
    end: int,
    folded_name: str,
    folded_coverings: Sequence[str],
) -> bool:
    """判断 [idx, end) 处的名字出现是否被某条更长的已登记名字在同位置整段覆盖。"""
    for other in folded_coverings:
        if len(other) <= len(folded_name):
            continue
        pos = folded_text.find(other, max(0, idx - (len(other) - len(folded_name))))
        while pos != -1 and pos <= idx:
            if pos + len(other) >= end:
                return True
            pos = folded_text.find(other, pos + 1)
    return False


def _name_occurs_in_text(name: str, text: str, folded_coverings: Sequence[str] = ()) -> bool:
    """全名匹配：name 在 text 中整段出现；该出现被更长的已登记名字覆盖时不算命中。

    覆盖判防称呼前缀误中（别名"羊"不得凭"羊羊"的出现命中——"羊羊"若已登记，此处属它）。
    ASCII 名字另要求出现处前后不接字母/数字/下划线（账号名不得是更长账号的前缀截断）；
    中文等无词边界文字不做前后界判定（"给晴猫的道歉"里"晴猫"贴着汉字是常态）。
    """
    folded_text = text.casefold()
    folded_name = name.casefold()
    if not folded_name or not folded_text:
        return False
    require_ascii_boundary = _is_ascii_name_char(folded_name[0])
    start = 0
    while True:
        idx = folded_text.find(folded_name, start)
        if idx < 0:
            return False
        end = idx + len(folded_name)
        if not _covered_by_longer_name(folded_text, idx, end, folded_name, folded_coverings):
            if not require_ascii_boundary:
                return True
            before_ok = idx == 0 or not _is_ascii_name_char(folded_text[idx - 1])
            after_ok = end >= len(folded_text) or not _is_ascii_name_char(folded_text[end])
            if before_ok and after_ok:
                return True
        start = idx + 1


# MaiCraft ChatTask 仅在非命令普通公屏消息实际提交成功后才写入 attempts 的固定标识
_CHAT_SUBMITTED_ATTEMPT_TRIED = "提交聊天"


def _extract_public_chat_messages_from_goal(goal: Any, *, _depth: int = 0) -> List[str]:
    """从 ``maicraft_execute`` 的 goal 参数提取待发普通游戏公屏正文（支持直接 chat 与 sequence 内嵌 chat）。

    同时兼容 ``parameters.message`` 与顶层快捷字段 ``goal.message``；
    排除对指定实体说话（携带非空 ``target``）、空白文本以及以 ``/`` 开头的游戏命令或私聊命令，
    只覆盖普通游戏公屏消息。
    """
    if _depth > _MAX_SEQUENCE_GOAL_DEPTH or not isinstance(goal, Mapping):
        return []
    short = _ability_short_name(str(goal.get("ability") or ""))
    if short == "chat":
        # 给了 target（如对女仆说话）不进游戏公屏
        if goal.get("target"):
            return []
        raw_message = _read_chat_goal_message(goal)
        if raw_message is None:
            return []
        message = raw_message.strip()
        if not message or message.startswith("/"):
            return []
        return [message]
    if short == "sequence":
        steps = goal.get("steps")
        if not isinstance(steps, list):
            return []
        found: List[str] = []
        for step in steps:
            found.extend(_extract_public_chat_messages_from_goal(step, _depth=_depth + 1))
        return found
    return []


class ChatGateMixin:
    """MinecraftAgent 的本场短期记忆、游戏公屏门控合批与被动线索方法。"""

    # 本场短期记忆、游戏公屏门控合批与被动 [脑中闪过] 线索
    # ==================================================================

    def _sync_short_term_work_docs(self) -> None:
        """把工作笔记、长期规矩与本场临时规矩同步到纯内存本场短期记忆（无变动时指纹短路零开销）。"""
        self._short_term_memory.sync_work_docs(
            self._mc_state.notebook,
            self._mc_state.pinned_rules,
            self._mc_state.session_rules,
            timestamp_ms=self._clock_ms(),
        )

    def _cancel_chat_flush_task_nowait(self) -> None:
        """同步取消挂起的游戏公屏合批刷出定时器（幂等）。"""
        task = self._chat_flush_task
        self._chat_flush_task = None
        if task is not None and not task.done():
            task.cancel()

    async def _cancel_chat_flush_task(self, *, await_done: bool = False) -> None:
        """取消挂起的游戏公屏合批刷出定时器，可选等待协程退出。"""
        task = self._chat_flush_task
        self._chat_flush_task = None
        if task is None or task.done():
            return
        task.cancel()
        if await_done and task is not asyncio.current_task():
            try:
                await task
            except asyncio.CancelledError:
                pass

    def _reset_session_chat_and_memory(self) -> None:
        """开播/下播/停机统一清空游戏公屏门控、待刷元数据与纯内存本场短期记忆，取消合批定时器。"""
        self._cancel_chat_flush_task_nowait()
        self._chat_gate.clear()
        self._short_term_memory.clear_session()
        self._pending_chat_texts.clear()
        self._pending_chat_players.clear()
        self._pending_chat_senders.clear()
        self._last_chat_reply_candidates.clear()
        # 本场攒下待发的自发游戏公屏（含折叠 /attempts 待读回的目标）不能串到下一场
        self._pending_self_chats.clear()
        self._pending_folded_self_chat_runs.clear()
        self._pending_place_flash = None
        self._pending_intent_texts.clear()
        self._nearby_player_uuids = ()
        self._recent_player_uuids.clear()
        self._commitment_ledger_cache.clear()
        self._commitment_ledger_dirty = False
        self._inventory_readings_cache.clear()
        self._clear_known_places_state()
        # 场次边界上未交付的旧任务不能延续到下一场：任务推进标志与任务指令清单一起回到空闲，
        # 新场首条委派才会按新任务开批，而不是被当成上一场任务的补充要求。
        self._task_run_state.finished = True
        self._task_run_state.suspended = False
        self._task_run_state.reported = False
        self._task_run_state.delivery_reminded = False
        self._task_instructions.clear()
        self._last_task_instruction_task_id = None

    def _note_chat_partners_for_messages(self, messages: Sequence[str]) -> None:
        """发出普通游戏公屏消息时，按正文中明确点名的候选人/常用称呼记入近 2 分钟互动同伴窗；未点名具体对象时沿用全部近期候选人。"""
        combined = " ".join(str(msg or "") for msg in messages).casefold()
        matched: List[str] = []
        matched_keys: set[str] = set()
        if combined.strip():
            # 1) 优先匹配合批或旁听带来的近期回复候选人（支持原账号名及已登记常用称呼）
            for sender in self._last_chat_reply_candidates:
                sender_key = sender.casefold()
                aliases = self._player_aliases_by_name.get(sender_key, ())
                if name_in_text(sender, combined) or any(
                    name_in_text(str(alias).strip(), combined) for alias in aliases
                ):
                    if sender_key and sender_key not in matched_keys:
                        matched.append(sender)
                        matched_keys.add(sender_key)
            # 2) 对照近期未过期的玩家公屏发言人（含主控切换期间保留的 10 分钟近期对话窗）
            for sender in self._chat_gate.recent_player_senders():
                sender_key = sender.casefold()
                if not sender_key or sender_key in matched_keys:
                    continue
                aliases = self._player_aliases_by_name.get(sender_key, ())
                if name_in_text(sender, combined) or any(
                    name_in_text(str(alias).strip(), combined) for alias in aliases
                ):
                    matched.append(sender)
                    matched_keys.add(sender_key)
            # 3) 再对照已加载的玩家常用称呼表，兜底认出直呼其名或常用称呼的其他联机玩家
            for player_key, aliases in self._player_aliases_by_name.items():
                if not player_key or player_key in matched_keys:
                    continue
                if name_in_text(player_key, combined) or any(
                    name_in_text(str(alias).strip(), combined) for alias in aliases
                ):
                    matched.append(player_key)
                    matched_keys.add(player_key)
        targets = matched or list(self._last_chat_reply_candidates)
        for sender in targets:
            self._chat_gate.note_partner_interaction(sender)

    def _note_chat_partner_from_execute(self, arguments: Dict[str, Any]) -> None:
        """角色发游戏内 chat 时把目标玩家、提及同伴或刚回应的游戏公屏对话人记入近 2 分钟互动同伴窗。"""
        if arguments.get("reply_player"):
            account = self._chat_gate.current_account(str(arguments["reply_player"]))
            if account:
                self._chat_gate.note_partner_interaction(account)
            return
        goal = arguments.get("goal") if isinstance(arguments.get("goal"), dict) else {}
        target = goal.get("target") if isinstance(goal.get("target"), dict) else {}
        if target.get("kind") == "player":
            target_name = str(target.get("name") or "").strip()
            if target_name:
                self._chat_gate.note_partner_interaction(target_name)
                return
        self._note_chat_partners_for_messages(_extract_public_chat_messages_from_goal(goal))

    def _schedule_chat_flush(self) -> None:
        """挂起可取消异步刷出任务，在 2 秒短合并窗或冷却到点时刷出 ``[游戏公屏合批]``。"""
        if self._chat_flush_task is not None and not self._chat_flush_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._chat_flush_task = loop.create_task(self._run_chat_flush_timer(), name="mc-chat-gate-flush")

    async def _run_chat_flush_timer(self) -> None:
        """按游戏公屏门控剩余毫秒异步等待并刷出 ``[游戏公屏合批]``（支持注入等待器避免测试真实 sleep）。"""
        try:
            while self._running and self._live_active and self._in_lead_mode:
                delay_ms = self._chat_gate.next_flush_delay_ms()
                if delay_ms is None:
                    return
                if delay_ms > 0:
                    if self._chat_flush_wait is not None:
                        await self._chat_flush_wait(delay_ms)
                        # 使用测试注入等待器时若假时钟尚未推进到点，直接退出交由测试推进后显式刷出
                        if (self._chat_gate.next_flush_delay_ms() or 0) > 0:
                            return
                    else:
                        await asyncio.sleep(delay_ms / 1000.0)
                    continue
                await self._deliver_due_chat_batch(force=False)
                # 投递过程可能因拉取被动线索让出事件循环，期间新到的游戏公屏会开启新窗口；继续循环复检防漏调度
                continue
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001 - 游戏公屏合批定时器异常不拖垮主循环
            self._logger.warning(f"游戏公屏合批刷出定时器异常（已忽略）: {type(exc).__name__}: {exc}", exc=True)
        finally:
            if self._chat_flush_task is asyncio.current_task():
                self._chat_flush_task = None

    async def flush_pending_chat(self, *, force: bool = False) -> bool:
        """检查并刷出已到点（或强制刷出）的 ``[游戏公屏合批]``，返回本次是否产出了批次。"""
        if not (self._live_active and self._in_lead_mode):
            return False
        return await self._deliver_due_chat_batch(force=force)

    async def _deliver_due_chat_batch(self, *, force: bool = False) -> bool:
        """从游戏公屏门控刷出 ``[游戏公屏合批]``，在主控态顺手附带最多 1–2 条只读 ``[脑中闪过]`` 并按需唤醒循环。"""
        batch = self._chat_gate.flush_due(force=force)
        if batch is None:
            return False
        batch_texts = list(self._pending_chat_texts)
        batch_players = list(self._pending_chat_players)
        batch_senders = list(self._pending_chat_senders)
        self._pending_chat_texts.clear()
        self._pending_chat_players.clear()
        self._pending_chat_senders.clear()
        if batch_senders:
            self._last_chat_reply_candidates = batch_senders[-4:]

        notice = batch.text
        current_save_id = self._world.save_fields()[0]
        flash = await self._build_passive_flash_notice(
            texts=batch_texts,
            players=batch_players,
            situation=self._current_situation(),
            exclude_texts=self._social_rules.view(current_save_id),
            max_items=2,
        )
        # 跨 await 拉取线索期间可能已退出主控或下播，复核运行态防止向已停止主控队列脏投递
        if not (self._in_lead_mode and self._live_active) or current_save_id != self._world.save_fields()[0]:
            return False
        if flash:
            notice = f"{notice}\n\n{flash}"

        # 只有真正送到行动循环的批次才成为近期经历。交权时取消的草稿不进入下一批。
        for sender, content, at_ms in batch.public_lines:
            self._short_term_memory.record_player_chat(sender, content, timestamp_ms=at_ms)
        self._wake_queue.push_notice(notice)
        if batch.should_wake:
            self._lead_idle_state.reset()
            if not self._task_run_state.suspended:
                self._wake_event.set()
        return True

    async def _check_place_arrival_flash(self) -> None:
        """主控态读取自身位置后检测是否刚走近记住地标，命中则准备只读 ``[脑中闪过]`` 供下步附尾。"""
        if not (self._in_lead_mode and self._live_active):
            return
        marks = self._near_places.observe(self._world.save_fields()[0], self._current_situation())
        if not marks:
            return
        for mark in marks:
            self._queue_place_mark(mark)
        await self._flush_place_marks()
        if any(mark.kind == "near" for mark in marks):
            await self._prepare_place_arrival_flash(marks)

    async def _prepare_place_arrival_flash(self, marks: Sequence[PlaceMark]) -> None:
        """刚走近记住地标时快速拉取跨场与本场被动线索，写入待附尾槽位（不改写头部固定层）。"""
        near_places = [mark.place for mark in marks if mark.kind == "near" and mark.place]
        if not near_places:
            return
        current_save_id = self._world.save_fields()[0]
        flash = await self._build_passive_flash_notice(
            texts=near_places,
            players=(),
            situation=self._current_situation(),
            arrived_places=near_places,
            exclude_texts=self._social_rules.view(current_save_id),
            max_items=2,
        )
        if not (self._in_lead_mode and self._live_active):
            return
        if flash:
            self._pending_place_flash = flash

    async def _build_passive_flash_notice(
        self,
        *,
        texts: Sequence[str],
        players: Sequence[Tuple[str, str]] = (),
        situation: Optional[GameSituation] = None,
        arrived_places: Sequence[str] = (),
        exclude_texts: Sequence[str] = (),
        max_items: int = 2,
    ) -> str:
        """游戏主控态快速拉取最多 1–2 条被动线索（跨场 + 本场短期语义），整体带短超时保护且不阻塞慢嵌入。"""
        if not (self._in_lead_mode and self._live_active) or max_items <= 0:
            return ""
        clean_texts = [" ".join(str(t or "").split()) for t in texts if str(t or "").strip()]
        clean_arrived_places = [p for raw in arrived_places if (p := " ".join(str(raw or "").split()))]
        clean_excludes = tuple(
            dict.fromkeys(e for raw in (exclude_texts or ()) if (e := " ".join(str(raw or "").split())))
        )
        if not clean_texts and not players and situation is None and not clean_arrived_places:
            return ""

        self._sync_short_term_work_docs()
        timeout_s = self._passive_cue_timeout_ms / 1000.0

        async def _load_cross_session() -> List[str]:
            if self._lead_coordinator is None:
                return []
            fetcher = self._lead_coordinator.fetch_passive_cues
            kwargs: Dict[str, Any] = {
                "game": _GAME,
                "texts": clean_texts,
                "players": players,
                "situation": situation,
                "arrived_places": clean_arrived_places,
                "limit": max_items,
            }
            if clean_excludes:
                # 兼容尚未扩展 exclude_texts 签名的协调器或测试替身：签名支持时才透传去重列表
                try:
                    params = inspect.signature(fetcher).parameters
                    accepts_exclude = "exclude_texts" in params or any(
                        param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
                    )
                except (TypeError, ValueError):
                    accepts_exclude = False
                if accepts_exclude:
                    kwargs["exclude_texts"] = clean_excludes
            return await asyncio.wait_for(fetcher(**kwargs), timeout=timeout_s)

        async def _load_short_term() -> List[str]:
            query_text = "\n".join(clean_texts).strip()
            if not query_text:
                return []
            # 排除近期尾部已见原话、已展示公共规矩及本批触发文本自身，只闪出早先记住的规矩或更早的游戏公屏；
            # 传 wait_vector_ms=0：命中缓存即时融合余弦，未就绪仅后台预取并毫秒级返回关键词命中，不被慢嵌入取消
            excludes = set(self._chat_gate.recent_human_texts())
            excludes.update(clean_texts)
            excludes.update(clean_excludes)
            hits = await asyncio.wait_for(
                self._short_term_memory.search_entries(
                    query_text,
                    exclude_texts=excludes,
                    limit=max_items,
                    wait_vector_ms=0,
                ),
                timeout=timeout_s,
            )
            now_tick_ms = self._clock_ms()
            return [
                self._short_term_memory.format_hit_for_flash(hit, now_ms=now_tick_ms)
                for hit in hits
                if hit.text and not hit.private
            ]

        cross_res, local_res = await asyncio.gather(_load_cross_session(), _load_short_term(), return_exceptions=True)
        cross_lines: List[str] = []
        if isinstance(cross_res, BaseException):
            if isinstance(cross_res, asyncio.TimeoutError):
                self._logger.debug(f"拉取跨场被动线索超时（{self._passive_cue_timeout_ms}ms），本次跳过")
            else:
                self._logger.warning(f"拉取跨场被动线索异常（本次跳过）: {cross_res}", exc=True)
        else:
            cross_lines = [line.strip() for line in cross_res if str(line or "").strip()]

        local_lines: List[str] = []
        if isinstance(local_res, BaseException):
            if isinstance(local_res, asyncio.TimeoutError):
                self._logger.debug(f"拉取本场短期线索超时（{self._passive_cue_timeout_ms}ms），本次跳过")
            else:
                self._logger.warning(f"拉取本场短期线索异常（本次跳过）: {local_res}", exc=True)
        else:
            local_lines = [line.strip() for line in local_res if str(line or "").strip()]

        # 跨场与本场都命中时优先各留 1 条（总计 ≤ max_items），单路命中时可补满上限，并排除已展示原句与重复项
        picked: List[str] = []
        seen: set[str] = set(clean_excludes)

        def _take(pool: Sequence[str], quota: int) -> None:
            added = 0
            for raw in pool:
                if added >= quota or len(picked) >= max_items:
                    break
                line = " ".join(raw.split())
                if not line or line in seen:
                    continue
                seen.add(line)
                picked.append(line)
                added += 1

        if cross_lines and local_lines and max_items >= 2:
            _take(cross_lines, 1)
            _take(local_lines, 1)
        _take(cross_lines, max_items)
        _take(local_lines, max_items)

        if not picked:
            return ""
        return "\n".join(["[脑中闪过]（只读联想线索，切题时可参考，无需逐条回应）", *(f"- {line}" for line in picked)])

    async def _get_player_alias_index(
        self,
    ) -> Tuple[Dict[str, Tuple[str, ...]], Dict[str, Tuple[str, ...]]]:
        """读取实时游戏公屏用的只读玩家常用称呼索引（短超时 + TTL 缓存，无仓储或异常时平滑退回空表）。"""
        repo = self._game_player_repo
        if repo is None or not hasattr(repo, "list_players"):
            return {}, {}
        now_s = float(self._clock())
        if (
            self._player_alias_cache_at is not None
            and (now_s - self._player_alias_cache_at) < _PLAYER_ALIAS_CACHE_TTL_S
        ):
            return self._player_aliases_by_uuid, self._player_aliases_by_name
        timeout_s = max(0.15, self._passive_cue_timeout_ms / 1000.0)
        try:
            players = await asyncio.wait_for(repo.list_players(game=_GAME, limit=200), timeout=timeout_s)
        except asyncio.TimeoutError:
            self._logger.debug(f"刷新游戏玩家常用称呼缓存超时（{int(timeout_s * 1000)}ms），本次沿用已有缓存")
            return self._player_aliases_by_uuid, self._player_aliases_by_name
        except Exception as exc:  # noqa: BLE001 - 查库异常绝不阻塞实时游戏公屏投递
            self._logger.warning(f"刷新游戏玩家常用称呼缓存失败（回落已有缓存/原名）: {exc}", exc=exc)
            return self._player_aliases_by_uuid, self._player_aliases_by_name
        by_uuid, by_name = build_player_alias_index(players or ())
        self._player_aliases_by_uuid = by_uuid
        self._player_aliases_by_name = by_name
        self._player_alias_cache_at = now_s
        return by_uuid, by_name

    def _find_pending_item_for_player(
        self,
        player_name: str,
        aliases_by_name: Mapping[str, Tuple[str, ...]],
    ) -> Optional[str]:
        """查挂着该玩家的事，返回第一条命中的条目摘要；无命中返回 None。

        查找范围与顺序：先查未完结待办（含副屏便条衍生的 ``#编号`` 条目），再查 open 跨场
        承诺表快照——两份存储各向其属主查询（``MinecraftAgentState.first_unfinished_todo_text``
        与 ``_first_open_commitment``），条目内部结构由属主自认。匹配名集=播报账号名 +
        该账号已登记的常用称呼；全表已登记名字做覆盖参照，防止称呼前缀（如"羊"与"羊羊"
        并存）误中别的玩家；同一套判定先后交给两个属主。
        """
        folded_account = " ".join(player_name.split()).casefold()
        candidates = [player_name]
        candidate_keys = {player_name.casefold()}
        for alias in aliases_by_name.get(folded_account, ()):
            alias_text = " ".join(str(alias).split())
            if alias_text and alias_text.casefold() not in candidate_keys:
                candidates.append(alias_text)
                candidate_keys.add(alias_text.casefold())
        coverings = _folded_covering_names(aliases_by_name)

        def _concerns_player(text: str) -> bool:
            return any(_name_occurs_in_text(name, text, coverings) for name in candidates)

        todo_text = self._mc_state.first_unfinished_todo_text(_concerns_player)
        if todo_text is not None:
            return todo_text
        return self._first_open_commitment(_concerns_player)

    async def _nudge_pending_items_on_join_leave(self, content: str, message_key: str) -> None:
        """挂着事的玩家进退服时投一条轻提醒（进退服对称）；无挂事时不投，维持纯进退服噪声过滤。

        玩家进出时模型侧不再重读在线名单，挂着待办/便条/承诺的玩家退场容易无人察觉——
        播报到达处顺带机械核对一遍挂事来源，命中才经系统提示通道投递（同一玩家短窗内
        重复进出由该通道的节流归并），未命中零打扰。
        """
        extracted = _extract_join_leave_player(content, message_key)
        if extracted is None:
            return
        player_name, joined = extracted
        _aliases_by_uuid, aliases_by_name = await self._get_player_alias_index()
        item = self._find_pending_item_for_player(player_name, aliases_by_name)
        if item is None:
            return
        action = "加入了游戏" if joined else "退出了游戏"
        self._logger.info(f"进退服轻提醒命中挂事条目：{player_name} {action}——{item}")
        self._enqueue_system_chat_notice(
            f"{player_name} {action}——你还挂着：{item}",
            message_key=message_key,
        )

    async def _on_game_chat(self, event_name: str, payload: GameChatPayload, source: str) -> None:
        """``game.chat.received`` 回调：
        1. 玩家游戏公屏：主控态经游戏公屏门控（2 秒短合并窗、防刷屏、24 格/2 分钟分级唤醒、远处旁听滑窗）处理，
           并同步收录本场短期记忆；非主控委派态仅活跃任务期间旁听（严格空闲零消耗）；
        2. 系统死亡播报：认出生物名册里的个体并上报主播（不唤醒模型，保持空闲零消耗）；
        3. 非死亡系统提示：在主控态或活跃委派任务期间放行服务器权限/领地/插件等反馈，过滤空白与
           纯进退服噪声并经 15 秒节流合并计数后以 ``[系统提示]`` 入队，空闲时严格零消耗忽略。
        """
        del event_name, source
        if payload.game != "minecraft":
            return
        # 代发工具在没有委派时也能用，先更新在服事实，再按主控状态决定是否唤醒。
        if payload.kind == "system" and _is_system_join_leave_noise(payload.content, payload.message_key):
            change = _extract_join_leave_player(payload.content, payload.message_key)
            if change is not None:
                self._chat_gate.record_presence(*change)
            else:
                self._chat_gate.clear_roster()
        if payload.kind == "player":
            if payload.sender_online and payload.sender_id and payload.sender:
                self._chat_gate.record_presence(payload.sender, True)
            # 主控态下玩家游戏公屏由游戏 Agent 经游戏公屏门控统一节流、合批并附带被动联想线索
            if self._in_lead_mode:
                if not self._live_active:
                    return
                content = " ".join((payload.content or "").split())
                if not content:
                    return
                # 收到玩家游戏公屏互动属于有效外部引导，重置无引导原地内耗计时
                self._solo_pacing.note_external_interaction()
                sender = (payload.sender or "").strip() or "其他玩家"
                if payload.sender_id and payload.sender_online:
                    # 记下本场游戏公屏交互过的在线玩家 UUID，供尾部权威承诺表精准按人拉取
                    self._note_active_player_uuid(payload.sender_id)
                # 统一使用 Agent 注入的单调时钟域入库，避免 payload 的 wall-clock 毫秒与单调时钟错位导致时间衰减失效
                if payload.private:
                    self._short_term_memory.record_player_chat(
                        sender, content, private=True, timestamp_ms=self._clock_ms()
                    )
                aliases_by_uuid, aliases_by_name = await self._get_player_alias_index()
                ingest_result = self._chat_gate.ingest(
                    payload,
                    nearby_players=frozenset(self._nearby_players),
                    aliases_by_uuid=aliases_by_uuid,
                    aliases_by_name=aliases_by_name,
                )
                if not ingest_result.accepted:
                    return
                if ingest_result.routed_to == "wake_window":
                    # 私聊正文绝不送往跨场被动检索与外部嵌入服务；仅保留发言者身份供玩家往来卡与同伴窗使用
                    if not payload.private:
                        self._pending_chat_texts.append(content)
                        if ingest_result.due_in_ms != 0:
                            # 2 秒合批窗口期间提前后台非阻塞预取查询向量，到期刷出时 wait_vector_ms=0 可即时融合同义余弦
                            await self._short_term_memory.search_entries(content, limit=1, wait_vector_ms=0)
                    if payload.sender_id and payload.sender_online:
                        player_pair = (_GAME, payload.sender_id)
                        if player_pair not in self._pending_chat_players:
                            self._pending_chat_players.append(player_pair)
                    if sender and sender not in self._pending_chat_senders:
                        self._pending_chat_senders.append(sender)
                    if ingest_result.due_in_ms == 0:
                        await self._deliver_due_chat_batch(force=False)
                    elif ingest_result.should_schedule_flush or self._chat_flush_task is None:
                        self._schedule_chat_flush()
                return
            # 空闲零消耗：没有活跃委派任务时不入队、不唤醒 LLM
            if not self._has_active_delegation_task():
                return
            content = (payload.content or "").strip()
            if not content:
                return
            raw_sender = (payload.sender or "").strip()
            sender = raw_sender or "其他玩家"
            # 统一使用 Agent 注入的单调时钟域入库，保证与近期游戏公屏窗及短期记忆衰减同源
            self._short_term_memory.record_player_chat(
                sender,
                content,
                private=bool(payload.private),
                timestamp_ms=self._clock_ms(),
            )
            aliases_by_uuid, aliases_by_name = await self._get_player_alias_index()
            sender_display = (
                format_chat_sender(
                    raw_sender,
                    sender_id=payload.sender_id,
                    aliases_by_uuid=aliases_by_uuid,
                    aliases_by_name=aliases_by_name,
                )
                if raw_sender
                else sender
            )
            prefix = "[游戏公屏·私聊]" if payload.private else "[游戏公屏]"
            notice = f"{prefix} 玩家 {sender_display}：{content}"
            self._enqueue_chat_notice(
                f"player:{sender}",
                notice,
                wake_if_waiting=self._chat_should_wake_waiting_task(payload, content),
            )
            return
        if payload.kind != "system":
            return

        # 先尝试生物名册死讯识别（死亡翻译键或无键系统播报均参与匹配；命中已登记宠物/女仆/村民仍优先走名册里程碑）
        is_death_key = bool(payload.message_key and payload.message_key.startswith("death."))
        if not payload.message_key or is_death_key:
            victim = next(
                (m for m in payload.mentions if m.name and payload.content.strip().startswith(m.name)),
                None,
            )
            try:
                creature = self._creatures.note_death(
                    payload.content,
                    now_ms(),
                    victim_uuid=victim.id if victim is not None else "",
                    victim_name=victim.name if victim is not None else "",
                )
                if creature is not None:
                    self._logger.info(f"生物名册认出死讯：{creature.label()}（原话：{payload.content}）")
                    await self._save_creatures()
                    await self._emit_game_event("milestone", f"{creature.label()}{creature.death_note}")
                    return
            except Exception as exc:  # noqa: BLE001 - 认不出死讯不影响聊天流本身
                self._logger.warning(f"按名册认死讯失败（原话：{payload.content}）", exc=exc)

        # 服务器系统消息与未命中生物名册的死亡播报（如在线玩家死讯）：
        # 仅在开播且处于游戏主控态或活跃委派任务期间放行并走去重节流，空闲态严格零消耗忽略
        if not (self._live_active and (self._in_lead_mode or not self._task_run_state.finished)):
            return
        content = " ".join((payload.content or "").split())
        if not content:
            return
        if _is_system_join_leave_noise(content, payload.message_key):
            # 纯进退服噪声默认过滤；挂着事的玩家进出时先经系统提示通道投一条轻提醒再维持过滤
            await self._nudge_pending_items_on_join_leave(content, payload.message_key)
            return
        detail = " ".join((payload.detail or "").split())
        self._enqueue_system_chat_notice(
            content,
            detail=detail,
            message_key=payload.message_key,
            upstream_suppressed=int(payload.suppressed or 0),
        )

    async def _on_self_chatted(self, event_name: str, payload: GameSelfChattedPayload, source: str) -> None:
        """``game.self.chatted`` 回调：任务中旁听主播替角色发出的游戏公屏话（排除游戏 Agent 自己发的重复）。"""
        del event_name, source
        if payload.game != "minecraft":
            return
        message = (payload.message or "").strip()
        if not message:
            return
        # 排除游戏 Agent 自己经 maicraft:chat 发出的游戏公屏句，避免把刚说过的话重复注回自己上下文
        try:
            self._own_emitted_chats.remove(message)
            try:
                self._recorded_self_chats.remove(message)
            except ValueError:
                pass
            return
        except ValueError:
            pass
        # 若该句已由本 Agent 在 _send_self_chat 阶段记入近期游戏公屏与短期记忆（如主播直发工具 from_streamer=True），
        # 这里消费去重标记后不再重复写入，防止并发玩家聊天穿插时出现两条相同的 [你回过]
        already_recorded = False
        try:
            self._recorded_self_chats.remove(message)
            already_recorded = True
        except ValueError:
            pass
        # 外部通道替角色发出的游戏公屏话：在开播活跃期同步记入双向近期游戏公屏与本场短期记忆（统一使用本 Agent 单调时钟域）
        if not already_recorded and self._live_active and (self._in_lead_mode or not self._task_run_state.finished):
            now_tick_ms = self._clock_ms()
            self._chat_gate.record_self_chat(message, now_ms=now_tick_ms)
            self._short_term_memory.record_self_chat(message, timestamp_ms=now_tick_ms)
        # 空闲零消耗：没有活跃委派任务时不入队、不唤醒 LLM
        if not self._has_active_delegation_task():
            return
        notice = f"[游戏公屏·主播替你说] {message}"
        self._enqueue_chat_notice("streamer_self", notice, wake_if_waiting=True)

    async def _read_creatures(self, body: MaicraftReply) -> MaicraftReply:
        """读一次周围并更新名册，返回这次的场景。

        顺序：按 observe(self) 认出所在的世界（认存档；换了世界先换上那个世界的名册）→ 读 observe(scene) →
        名册记下这次看到的 → 变化写回库。认不出世界时不更新名册：分不清这些生物属于哪个世界。
        """
        if body.ok:
            # 读自己的回复同样带着 world：顺手更新一次眼下的存档；是不是旧版 Mod 只看事件页，
            # 这次回复恰好缺 world 键时不把已认出的存档退回不分存档
            await self._sync_world_fields(body.data, from_observation=True)
        await self._bind_creature_world(body)
        scene = await self._call_maicraft(OBSERVE, {"what": "scene"})
        if scene.ok and self._creatures.world_key is not None:
            self._creatures.observe(scene.data, now_ms())
            await self._save_creatures()
        return scene

    async def _bind_creature_world(self, body: MaicraftReply) -> None:
        """认出角色在哪个世界：刚启动或换了世界，就先把旧世界的名册写回，再读回这个世界的。

        世界编号取 observe(self) 的 ``world.id``（与认存档同一口径）。第一次按这个编号读名册前，
        如果 Mod 说这个世界的数据在旧版本里存在另一个编号名下（``world_key`` 与 ``world.id`` 不同），
        先把那个编号名下的名册搬过来（新编号名下已有名册就不搬）。``world`` 为 null（还没认出）
        时不换：分不清这些生物属于哪个世界。旧版 Mod 不报 ``world``：照旧按 ``world_key`` 分，
        也不报时按空串、各世界共用一份。读不到自己时不换。读库失败从空名册开始（只会少认出
        几只，不会改坏库里的记录）。
        """
        if not body.ok:
            return
        legacy_key = str(body.data.get("world_key") or "")
        if "world" in body.data:
            ref = world_ref_of(body.data.get("world"))
            if ref is None:
                return
            world_key = ref.id
        else:
            world_key = legacy_key
        if world_key == self._creatures.world_key:
            return
        await self._save_creatures()
        if world_key != legacy_key:
            await self._adopt_old_creatures(legacy_key, world_key)
        records: List[Any] = []
        if self._creature_repo is not None:
            try:
                records = await self._creature_repo.list_creatures(game=_GAME, world_key=world_key)
            except Exception as exc:  # noqa: BLE001 - 读不到名册不影响看一眼本身
                self._logger.warning(f"读生物名册失败（世界 {world_key or '未报编号'}），从空名册开始", exc=exc)
        self._creatures.load(world_key, [creature_from_record(record) for record in records])
        self._logger.info(f"生物名册换到世界 {world_key or '未报编号'}：读回 {len(records)} 只")

    async def _adopt_old_creatures(self, legacy_key: str, world_key: str) -> None:
        """旧版本按另一个编号存的这个世界的名册，搬到世界编号名下；搬不动只记日志，从现有记录读。"""
        if self._creature_repo is None or not legacy_key:
            return
        try:
            moved = await self._creature_repo.move_world(game=_GAME, from_key=legacy_key, to_key=world_key)
        except Exception as exc:  # noqa: BLE001 - 搬不动不影响看一眼，旧行留在原处下次再搬
            self._logger.warning(f"生物名册从旧编号搬到世界编号失败（{legacy_key} → {world_key}）", exc=exc)
            return
        if moved:
            self._logger.info(f"生物名册从旧编号搬到世界编号：{moved} 只（{legacy_key} → {world_key}）")

    async def _save_creatures(self) -> None:
        """把名册上次写回之后的变化写进库；没装存储或还没认出世界时只留在内存里。"""
        world_key = self._creatures.world_key
        if self._creature_repo is None or world_key is None:
            return
        changed, removed = self._creatures.take_changes()
        if not changed and not removed:
            return
        try:
            await self._creature_repo.save_creatures(
                game=_GAME,
                world_key=world_key,
                creatures=[creature_record(creature) for creature in changed],
                removed_keys=removed,
            )
        except Exception as exc:  # noqa: BLE001 - 写不进库时名册仍在内存里可用
            self._logger.warning(f"生物名册写回失败（{len(changed)} 只有变化，{len(removed)} 只移出）", exc=exc)

    def _glance_work(self) -> Dict[str, Any]:
        """身体手头的工作，写成主播自己的口吻：读这份结果的就是主播本人。"""
        if self._body_fault:
            state = self._body_fault
        elif self._in_lead_mode:
            state = "自主游玩中"
        elif self._task_run_state.suspended:
            state = "卡住了，正等我拿主意"
        elif not self._task_run_state.finished:
            state = "正在做手上的事"
        else:
            state = "空闲"
        work: Dict[str, Any] = {"state": state, "todo": self._mc_state.todo_doc()["todos"]}
        if self._body_fault == _FAULT_FATAL_MODEL:
            work["fatal_fault"] = True
        goals = [
            {key: note[key] for key in ("ability", "purpose", "state", "doing") if key in note}
            for note in self._goal_records.all_notes_sorted()
        ]
        if goals:
            work["goals"] = goals
        return work

    # ==================================================================
