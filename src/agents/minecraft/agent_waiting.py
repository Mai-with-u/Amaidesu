"""MinecraftAgent 的等待、任务状态与历史整理方法（混入类，由 MinecraftAgent 继承）。

方法由 MinecraftAgent 继承组装；跨簇共享的常量与模块函数
分别落在 config.py 与各簇模块，经模块导入引用。
"""

from __future__ import annotations

import asyncio
import json
import re
from copy import deepcopy
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from src.agents.minecraft.context import (
    STATE_KEY,
    json_text,
)
from src.agents.minecraft.context_fold import (
    RECALL_MAX_CHARS,
    STOW_MIN_TOKENS,
    fold_lines,
    propose_folds,
)
from src.agents.minecraft.wait_progress import self_coords
from src.agents.minecraft.glance import (
    glance_brief,
    glance_scene,
    glance_self,
    glance_world_memory,
    glance_worth_seeing,
    nearest_places,
    online_player_names,
    self_position,
    visible_nearby_player_names,
)
from src.agents.minecraft.known_places import KNOWN_PLACES_KEY, build_known_places_catalog
from src.agents.minecraft.maicraft import (
    OBSERVE,
    MaicraftReply,
)
from src.agents.minecraft.place_marks import PlaceMark
from src.agents.minecraft.social_rules import WORLD_SOCIAL_RULES_KEY
from src.agents.minecraft.work_log_snapshot import build_snapshot, unavailable_snapshot
from src.agents.minecraft.world_identity import world_ref_of
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.game_chat import GameChatPayload
from src.modules.events.payloads.game_place import GamePlacePayload
from src.modules.types.game_situation import GameSituation

from .config import MINECRAFT_PROFILE, _GAME

# 活跃任务旁听游戏公屏通知的短时间去重窗（毫秒）：仅抑制几秒内的重复回声，超时或换新任务后允许玩家再喊同一指令
_CHAT_NOTICE_DEDUP_WINDOW_MS = 5_000

# 非死亡服务器系统提示的去重节流窗口（秒）：首次立即入队，同前缀/同内容在窗口内合并计数，避免插件刷屏撑爆上下文
_SYSTEM_CHAT_THROTTLE_WINDOW_S = 15.0
_SYSTEM_CHAT_PREFIX_LEN = 40

_SYSTEM_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")


def _message_plain_text(content: Any) -> str:
    """把消息 content 提取为纯文本（兼容字符串与多段文本列表）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for part in content:
            if isinstance(part, Mapping) and part.get("type") == "text":
                parts.append(str(part.get("text", "")))
        return "".join(parts)
    return ""


def _system_chat_throttle_key(content: str, message_key: str) -> str:
    """为服务器系统提示生成节流归并键：把坐标/数字归一化并取稳定前缀，让同类连续刷屏归为一组。"""
    normalized = _SYSTEM_NUMBER_RE.sub("#", " ".join((content or "").split()))
    prefix = normalized[:_SYSTEM_CHAT_PREFIX_LEN]
    if message_key:
        return f"{message_key}|{prefix}"
    return prefix


def _places_view_unknown_to_mod(reply: MaicraftReply) -> bool:
    """旧版 Mod 是否还不认识 ``observe(what="places")`` 视图：不认识时按 ``invalid_parameter`` 退回，
    错误明细里点名了 ``what`` 或 ``places``；别的失败（不在世界里、连接断开等）不做退回重试。
    """
    if reply.error_code != "invalid_parameter":
        return False
    raw_text = json.dumps(reply.raw, ensure_ascii=False)
    return "what" in raw_text or "places" in raw_text


class WaitingMixin:
    """MinecraftAgent 的等待、任务状态与历史整理方法。"""

    # 等待、任务状态与历史整理
    # ==================================================================

    def _unfinished_todos(self) -> bool:
        return any(todo.status != "done" for todo in self._mc_state.todos)

    def _merge_operator_todos(self, model_todos: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """待办渲染合并宿主挂账的运营递话条目（lane 在 chat_gate，合并规则见其 merged_todo_doc）。"""
        return self._chat_gate.merged_todo_doc(model_todos)

    async def _on_todos_written(self, todos: Sequence[Any]) -> None:
        """模型整表写待办后与运营递话挂账对账：被标 done 的递话落终态，从补充原话窗移除。"""
        settled = self._chat_gate.reconcile_operator_todos(todos)
        if settled:
            self._logger.info(f"MinecraftAgent 运营递话待办已办结移除（编号：{','.join(str(n) for n in settled)}）")

    def _current_task_context(self) -> Dict[str, Any]:
        """恢复与集中整理都保留：原始指令、待办、笔记、在跑的目标与最近结束的目标，
        以及主播给生物起的名字（有才带：主播说"带上阿缕"时，身体要认得出阿缕是哪一只）
        和这个世界里拿过别人家的吃的（有才带：主人来问时认得出是自己拿的）。"""
        context: Dict[str, Any] = {
            "original_instructions": list(self._task_instructions),
            "todo": self._merge_operator_todos(self._mc_state.todo_doc()["todos"]),
            "notebook": self._mc_state.notebook,
            "background_goals": [deepcopy(note) for note in self._goal_records.all_notes_sorted()],
            "recently_finished_goals": self._goal_records.recent_finished(),
            "reasoning_steps_used": self._task_steps,
        }
        named = self._creatures.named_view()
        if named:
            context["named_creatures"] = named
        # 拿过别人家的吃的、动过别人放的东西（有才带）：主播转来询问时，按主人名或位置认出是自己动的
        taken = self._food_taken.view(self._creatures.world_key)
        if taken:
            context["others_food_taken"] = taken
        touched = self._others_things.view(self._creatures.world_key)
        if touched:
            context["others_things_touched"] = touched
        # 当前存档已核实的公共规矩（未认出存档或当前存档无合格规矩时不出现该键）
        social_rules = self._social_rules.view(self._world.save_fields()[0])
        if social_rules:
            context[WORLD_SOCIAL_RULES_KEY] = social_rules
        # 独立抗折叠钉住规矩（长期 + 本场临时；为空时不占键）
        if self._mc_state.pinned_rules:
            context["pinned_rules"] = list(self._mc_state.pinned_rules)
        if self._mc_state.session_rules:
            context["session_rules"] = list(self._mc_state.session_rules)
        # 近期人类原话滚动窗（仅存在近期游戏公屏或主播建议时提供，供集中整理/重开对话保真，不改写头部固定层）
        recent_human = self._chat_gate.format_recent_human_lines()
        if recent_human:
            context["recent_human_lines"] = recent_human
        # 当前世界已观测到的模组能力、最近一次连锁挖矿统计与取材留坑记录（未报过的键不出现）
        context.update(self._mining_facts.view(self._mining_world_key()))
        # 主控态权威承诺表（仅在 open 或 closed_this_session 非空时挂出，两者都空省略该键，零多余 token）
        if self._in_lead_mode and self._commitment_ledger_cache:
            context["commitment_ledger"] = deepcopy(self._commitment_ledger_cache)
        # 主控态世界设施短目录（仅非空时挂出，空时省略该键，零多余 token）
        if self._in_lead_mode and self._known_places_cache:
            context[KNOWN_PLACES_KEY] = deepcopy(self._known_places_cache)
        # 主控态最新背包读数（仅非空时挂出，空时省略该键）：折叠/收起补回的任务状态因此自带背包，
        # 不必等模型下次自己观察身体才拿回读数
        if self._in_lead_mode and self._inventory_readings_cache:
            context["inventory"] = deepcopy(self._inventory_readings_cache)
        return context

    def _continue_task_context(self) -> Dict[str, Any]:
        """续做时相对前文最近一份完整任务状态只交付变化；首次续做交付完整状态。"""
        current = self._current_task_context()
        shown = self._shown_context
        self._shown_context = deepcopy(current)
        if self._in_lead_mode:
            self._shown_commitment_ledger = deepcopy(self._commitment_ledger_cache)
            self._shown_known_places = deepcopy(self._known_places_cache)
        if not shown:
            return current
        delta = {key: value for key, value in current.items() if shown.get(key) != value}
        for clearable_key in (WORLD_SOCIAL_RULES_KEY, "pinned_rules", "session_rules"):
            if clearable_key in shown and clearable_key not in current:
                # 切入新存档或清空规矩时显式交付空列表告知前文规矩已失效，后续续做不再重复出现
                delta[clearable_key] = []
        if "recent_human_lines" in shown and "recent_human_lines" not in current:
            # 近期游戏公屏对话全部过期淘汰后显式清空，防止模型仍把前文陈旧对话当成眼下刚发生的
            delta["recent_human_lines"] = ""
        delta["unchanged_since_earlier_task_state"] = sorted(key for key in current if key not in delta)
        return delta

    @staticmethod
    def _extract_scene_player_uuids(data: Mapping[str, Any]) -> Tuple[str, ...]:
        """从 ``observe(scene)`` 回复中提取当前视野及在线玩家 UUID（去重保序）。"""
        uuids: List[str] = []
        for entity in data.get("entities") or []:
            if not isinstance(entity, Mapping) or entity.get("type") != "minecraft:player":
                continue
            uid = str(entity.get("uuid") or entity.get("player_uuid") or "").strip()
            if uid and uid not in uuids:
                uuids.append(uid)
        raw_remote = data.get("online_players_not_nearby")
        if isinstance(raw_remote, list):
            for item in raw_remote:
                if not isinstance(item, Mapping):
                    continue
                uid = str(item.get("uuid") or item.get("player_uuid") or "").strip()
                if uid and uid not in uuids:
                    uuids.append(uid)
        return tuple(uuids)

    def _sync_nearby_player_uuids(self, data: Mapping[str, Any]) -> None:
        """同步视野在线玩家 UUID；视野新出现未见过的玩家时标记下一步刷新尾部承诺表。"""
        fresh = self._extract_scene_player_uuids(data)
        prev = set(self._nearby_player_uuids)
        self._nearby_player_uuids = fresh
        if any(uid not in prev for uid in fresh):
            self._commitment_ledger_dirty = True

    def _note_active_player_uuid(self, player_uuid: str) -> None:
        """记录本场近期游戏公屏或肢体/交付互动过的在线玩家 UUID（有界去重，新见时标记刷新记录）。"""
        uid = (player_uuid or "").strip()
        if not uid:
            return
        existed = uid in self._recent_player_uuids
        if existed:
            self._recent_player_uuids.remove(uid)
        self._recent_player_uuids.append(uid)
        if not existed:
            self._commitment_ledger_dirty = True

    def _collect_commitment_player_uuids(self) -> Tuple[str, ...]:
        """汇总当前视野与近期交互过的在线玩家 UUID（去重保序），供权威承诺表按人过滤。"""
        ordered: List[str] = []
        for uid in (*self._nearby_player_uuids, *reversed(self._recent_player_uuids)):
            clean = uid.strip()
            if clean and clean not in ordered:
                ordered.append(clean)
        return tuple(ordered)

    @staticmethod
    def _normalize_commitment_ledger(raw: Any) -> Dict[str, Any]:
        """规范化权威承诺表快照：仅保留非空的 ``open`` / ``closed_this_session``，两者都空返回空字典。"""
        if not isinstance(raw, Mapping):
            return {}
        open_items = [dict(item) for item in (raw.get("open") or []) if isinstance(item, Mapping)]
        closed_items = [dict(item) for item in (raw.get("closed_this_session") or []) if isinstance(item, Mapping)]
        if not open_items and not closed_items:
            return {}
        commitments: Dict[str, Any] = {}
        if open_items:
            commitments["open"] = open_items
        if closed_items:
            commitments["closed_this_session"] = closed_items
        return commitments

    async def _refresh_commitment_ledger(self) -> Dict[str, Any]:
        """主控活跃态经协调器拉取当前存档与在场/近期交互玩家的权威承诺表（短超时保护，异常降级）。"""
        self._commitment_ledger_dirty = False
        if not (self._in_lead_mode and self._live_active) or self._lead_coordinator is None:
            self._commitment_ledger_cache.clear()
            return {}
        fetcher = getattr(self._lead_coordinator, "fetch_commitments", None)
        if not callable(fetcher):
            self._commitment_ledger_cache.clear()
            return {}
        save_id = self._world.save_fields()[0]
        player_uuids = self._collect_commitment_player_uuids()
        timeout_s = max(0.25, self._passive_cue_timeout_ms / 1000.0)
        try:
            raw = await asyncio.wait_for(
                fetcher(game=_GAME, save_id=save_id, player_uuids=player_uuids),
                timeout=timeout_s,
            )
        except asyncio.TimeoutError:
            self._logger.debug(f"拉取权威承诺表超时（{int(timeout_s * 1000)}ms），本次沿用空/原快照")
            return deepcopy(self._commitment_ledger_cache)
        except Exception as exc:  # noqa: BLE001 - 拉取失败降级为空/不阻塞游戏行动步
            self._logger.warning(f"拉取权威承诺表失败（本次跳过）: {exc}", exc=True)
            return deepcopy(self._commitment_ledger_cache)
        normalized = self._normalize_commitment_ledger(raw)
        self._commitment_ledger_cache = normalized
        return deepcopy(normalized)

    def _clear_known_places_state(self) -> None:
        """清空世界设施短目录缓存、已展示快照、脏标记与在跑写档目标集合（换档/下播/退出主控/断连共用）。"""
        self._known_places_cache.clear()
        self._shown_known_places.clear()
        self._known_places_dirty = False
        self._known_places_mutating_goals.clear()

    def _mark_known_places_dirty(self) -> None:
        """世界设施档案发生变化或发生跨维度切换时，作废原始地点缓存并标记下一步重读设施短目录。"""
        self._remembered_places.invalidate()
        self._known_places_dirty = True

    def _current_dimension(self) -> str:
        """返回角色最近一次观测到的所在维度；尚未观测到时返回空串。"""
        if self._last_dimension:
            return self._last_dimension
        if self._last_position is not None:
            return str(self._last_position[0][0] or "").strip()
        return ""

    async def _refresh_known_places(self) -> Dict[str, Any]:
        """主控活跃态按当前维度刷新紧凑世界设施短目录（复用 remembered_places 缓存，异常降级）。"""
        self._known_places_dirty = False
        if not (self._in_lead_mode and self._live_active and self._maicraft_ready()):
            self._known_places_cache.clear()
            return {}
        current_dim = self._current_dimension()
        if not current_dim:
            self._known_places_cache.clear()
            return {}
        try:
            reply = await self._read_remembered_places()
        except Exception as exc:  # noqa: BLE001 - 设施短目录属只读增强，读取异常不阻断行动步
            self._logger.warning(f"刷新世界设施短目录失败（本次跳过）: {exc}", exc=True)
            return deepcopy(self._known_places_cache)
        if not reply.ok:
            return deepcopy(self._known_places_cache)
        catalog = build_known_places_catalog(reply.data, current_dimension=current_dim)
        self._known_places_cache = catalog
        if not catalog:
            self._shown_known_places.clear()
        return deepcopy(catalog)

    def _note_inventory_readings(self, data: Mapping[str, Any]) -> None:
        """记录最近一次 ``observe(self)`` 读到的背包读数（物品→数量），读数较已展示变化时标记下一步刷新尾部状态。

        只取物品名与数量，不带耐久后缀：耐久随每次使用变动，带进变化检测会让尾部状态刷个不停。
        """
        raw = data.get("inventory")
        if not isinstance(raw, list):
            return
        readings: Dict[str, Any] = {}
        for entry in raw:
            if isinstance(entry, Mapping) and entry.get("item"):
                readings[str(entry["item"])] = entry.get("count", "?")
        self._inventory_readings_cache = readings
        self._inventory_readings_dirty = readings != self._shown_inventory_readings

    def _seed_shown_inventory_readings(self) -> None:
        """开局代读后把读数标记为待追加：开局资料头部那份随时可能被折叠吞掉，不能当作已展示的权威读数。

        置脏而非对齐"已展示"，让第二个推理步起的尾部任务状态就带上权威背包；头部代读值只是
        首个推理步的过渡来源，被折叠丢掉后尾部读数仍在。
        """
        self._inventory_readings_dirty = bool(self._inventory_readings_cache)

    def _append_lead_tail_state_if_changed(self, messages: List[Dict[str, Any]]) -> None:
        """权威承诺表、世界设施短目录或背包读数非空且较上次展示发生变化时，合入一条尾部 ``[当前任务状态]``（绝不改写 msg[0] 前缀）。"""
        if not self._in_lead_mode:
            return
        payload: Dict[str, Any] = {}
        commitments_updated: Optional[Dict[str, Any]] = None
        if self._commitment_ledger_cache and self._commitment_ledger_cache != self._shown_commitment_ledger:
            commitments_updated = deepcopy(self._commitment_ledger_cache)
            payload["commitment_ledger"] = commitments_updated
        places_updated: Optional[Dict[str, Any]] = None
        if self._known_places_cache and self._known_places_cache != self._shown_known_places:
            places_updated = deepcopy(self._known_places_cache)
            payload[KNOWN_PLACES_KEY] = places_updated
        inventory_updated: Optional[Dict[str, Any]] = None
        if (
            self._inventory_readings_dirty
            and self._inventory_readings_cache
            and self._inventory_readings_cache != self._shown_inventory_readings
        ):
            inventory_updated = deepcopy(self._inventory_readings_cache)
            payload["inventory"] = inventory_updated
        if not payload:
            return
        messages.append(
            {
                "role": "user",
                "content": "[当前任务状态]\n" + json_text(payload),
                STATE_KEY: True,
            }
        )
        if commitments_updated is not None:
            self._shown_commitment_ledger = deepcopy(commitments_updated)
            if self._shown_context:
                self._shown_context["commitment_ledger"] = deepcopy(commitments_updated)
        if places_updated is not None:
            self._shown_known_places = deepcopy(places_updated)
            if self._shown_context:
                self._shown_context[KNOWN_PLACES_KEY] = deepcopy(places_updated)
        if inventory_updated is not None:
            self._shown_inventory_readings = deepcopy(inventory_updated)
            self._inventory_readings_dirty = False
            # 与承诺表、设施目录同一机制：尾部通道发过的读数记进已展示任务状态，续做增量不再重复交付
            if self._shown_context:
                self._shown_context["inventory"] = deepcopy(inventory_updated)

    def _schedule_idle_compaction(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]]) -> None:
        """让出等待时若历史已过提前整理线，就在后台整理；身体此刻本来就在等游戏结果。
        开了后台折叠时每步行动前也调一次：整理在后台写，角色照常行动。

        后台折叠优先：写好的先换上，过了折叠线先请模型折；折叠还在写时不并行起集中整理，
        两边同时改写历史会把彼此记下的位置对乱。
        """
        self._apply_ready_folds(messages, tools)
        self._number_messages(messages)
        self._maybe_start_fold(messages, tools)
        if self._idle_prep.busy or self._fold_job.busy:
            return
        trigger = self._context_compactor.watermarks().prepare
        if self._context_compactor.measure(messages, tools) <= trigger:
            return
        facts = self._current_task_context()
        world_id = self._world.save_fields()[0]
        self._idle_prep.start(self._compact_while_waiting(messages, tools, facts, trigger, world_id))

    async def _compact_while_waiting(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        facts: Dict[str, Any],
        trigger: int,
        world_id: str = "",
    ) -> None:
        try:
            if await self._context_compactor.compact(messages, tools, facts, trigger_tokens=trigger, world_id=world_id):
                self._sync_pinned_rules_message(messages, expect_rewrite=False)
                self._shown_context = deepcopy(facts)
                self._skill_support.note_context_folded()
                # 整理就地改写了历史前段，之后的第一次请求重算前缀是预期内的
                self._prefix_guard.expect_rewrite("后台集中整理")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 提前整理失败不影响任务，醒来后按正常预算处理
            self._logger.warning(f"后台的历史整理未完成，原历史已保留：{exc}", exc=True)
        finally:
            self._task_steps += self._context_compactor.last_calls

    async def _settle_idle_compaction(self, tools: List[Dict[str, Any]]) -> None:
        """醒来时结清提前整理：已超预算就等它完成，否则放弃以便立刻处理新事实。

        开了后台折叠时两样都不做：让它在后台接着写，超预算由每步前的收起兜住，角色不用等它。
        """
        if not self._idle_prep.busy or self._fold_enabled:
            return
        if self._context_compactor.measure(self._messages, tools) > self._context_compactor.watermarks().budget:
            await self._idle_prep.wait()
            return
        await self._idle_prep.cancel()

    async def _prepare_context(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]]) -> bool:
        """历史超预算才整理；失败保留原件并挂起，避免无上下文地继续操作游戏。

        开了后台折叠时先不等摘要：把最老的大条记录收起来（原文进块库可取回），不调模型、
        瞬间降到回落线，这一步照常行动。收起后仍超预算（大头不在可收起的记录里）才走同步
        整理；后台整理已经在跑就先等它做完，不并行起第二份改写。
        """
        marks = self._context_compactor.watermarks()
        tokens = self._context_compactor.measure(messages, tools)
        if tokens <= marks.budget:
            return True
        if self._fold_enabled:
            if self._stow_oldest(messages, tools, tokens):
                return True
            if self._idle_prep.busy:
                await self._idle_prep.wait()
                if self._context_compactor.measure(messages, tools) <= marks.budget:
                    return True
        facts = self._current_task_context()
        world_id = self._world.save_fields()[0]
        try:
            if await self._context_compactor.compact(messages, tools, facts, world_id=world_id):
                self._sync_pinned_rules_message(messages, expect_rewrite=False)
                self._shown_context = deepcopy(facts)
                self._skill_support.note_context_folded()
                self._prefix_guard.expect_rewrite("集中整理")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 整理失败保留任务，不用半份摘要继续游戏
            self._logger.warning(f"Minecraft 历史整理失败，原任务已保留：{exc}", exc=True)
            await self._suspend_with_report(f"上下文整理失败，任务已保留：{exc}")
            return False
        finally:
            self._task_steps += self._context_compactor.last_calls
        return True

    def _stow_oldest(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]], tokens: int) -> bool:
        """到了预算线又没有现成的摘要：收起最老的大条记录降到回落线，收起后不超预算返回 True。

        收起只把正文换成一行占位，消息位置、编号和调用配对都不变；占位写着块号，模型要用
        原文时自己读回。后台的折叠与集中整理照常进行，之后会把这些占位连同上下文压成摘要。
        """
        marks = self._context_compactor.watermarks()
        states = self._state_texts(messages)
        saved = self._folds.stow(
            messages,
            keep_recent=self.typed_config.context.fold_keep_recent,
            current_tokens=tokens,
            target_tokens=marks.target,
            min_tokens=STOW_MIN_TOKENS,
        )
        if saved <= 0:
            return False
        # 收起就地改写了历史中段，下一次请求重算前缀是预期内的；同时通知短窗防重读允许按需重读被收起的技能
        self._skill_support.note_context_folded()
        self._prefix_guard.expect_rewrite("收起旧记录")
        # 收起的记录里有任务状态：紧跟着补一份完整的，模型手上始终有一份没被收起的
        self._restate_if_swallowed(messages, states)
        after = self._context_compactor.measure(messages, tools)
        self._logger.info(
            f"历史 {tokens} token 到了预算线 {marks.budget}，不等摘要，先收起最老的记录：-> {after} token（原文可取回）"
        )
        return after <= marks.budget

    def _number_messages(self, messages: List[Dict[str, Any]]) -> None:
        """给还没发出过的新消息写上编号，模型折叠时用编号指定区间（关掉后台折叠时不编号）。"""
        if self._fold_enabled:
            self._folds.number(messages)

    def _maybe_start_fold(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]]) -> None:
        """历史过了折叠线、且距上次请模型又涨了一截时，在后台发一次整理请求；身体照常行动，不等它。

        集中整理正在后台跑时不发：两边同时改写历史会把彼此记下的位置对乱。
        """
        if not self._fold_enabled or self._llm is None or self._fold_job.busy or self._idle_prep.busy:
            return
        config = self.typed_config.context
        lines = fold_lines(self._context_compactor.watermarks().budget, config.fold_ratio)
        tokens = self._context_compactor.measure(messages, tools)
        if not self._fold_pacer.due(tokens, line=lines.line, growth=lines.growth):
            return
        ranges = self._folds.ranges(messages, keep_recent=config.fold_keep_recent, min_tokens=lines.min_range)
        if not ranges:
            # 过了折叠线却没有够大的可折区间：这次不请，也不动基线——动了基线就等于"请过了"，
            # 历史要再涨一截才会重新看，期间有了可折区间也发不起来。日志按涨幅限频，留给复盘看
            if tokens - self._fold_no_range_logged >= lines.growth:
                self._fold_no_range_logged = tokens
                self._logger.info(
                    f"历史 {tokens} token 过了折叠线 {lines.line}，但没有够大的可折区间"
                    f"（单段至少 {lines.min_range} token），这次不请模型折叠"
                )
            return
        # 发起即记基线：模型认为没东西可折时，要等历史再涨一截才再请
        self._fold_pacer.settle(tokens)
        self._fold_no_range_logged = 0
        work = propose_folds(
            self._llm,
            list(messages),
            tools,
            ranges,
            tokens,
            max_chars=config.fold_summary_max_chars,
            profile=MINECRAFT_PROFILE,
        )
        self._fold_job.start(work, epoch=self._fold_epoch)
        self._logger.info(f"历史 {tokens} token 过了折叠线 {lines.line}，后台请模型折叠（{len(ranges)} 段可折区间）")

    def _apply_ready_folds(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]]) -> None:
        """后台折叠写好了就换上；集中整理正在后台改写历史时先不换，等它结束。

        提议基于发起时的那份历史算出：期间历史只在尾部追加，按编号重新定位即可；
        对应的任务已结束、对话已重开的提议直接丢弃。
        """
        if not self._fold_enabled:
            return
        # 后台集中整理跑完了就取走、腾出位置：占位只在"还在跑"时才该挡住折叠。不取的话，跑完的那次
        # 一直算"忙"，折叠和下一次后台整理都被它挡住，历史只能涨到预算线再同步整理（角色站着等）
        self._idle_prep.take()
        if self._idle_prep.busy:
            return
        epoch = self._fold_job.meta.get("epoch")
        proposal = self._fold_job.take()
        if proposal is None:
            return
        if epoch != self._fold_epoch:
            self._logger.debug("后台折叠提议属于已结束的任务或已重开的对话，丢弃")
            return
        if proposal.error:
            self._logger.warning(f"后台整理请求失败，历史不变：{proposal.error}")
            return
        if proposal.ignored:
            self._logger.warning(f"后台整理请求里模型调了别的工具，已丢弃不执行：{'、'.join(proposal.ignored)}")
        if not proposal.requests:
            self._logger.info("后台整理请求：模型认为暂时没有可折的区间")
            return
        config = self.typed_config.context
        lines = fold_lines(self._context_compactor.watermarks().budget, config.fold_ratio)
        before = self._context_compactor.measure(messages, tools)
        states = self._state_texts(messages)
        outcome = self._folds.apply(
            messages,
            proposal.requests,
            keep_recent=config.fold_keep_recent,
            min_tokens=lines.min_range,
            max_summary_chars=config.fold_summary_max_chars,
        )
        for skipped in outcome.skipped:
            self._logger.info(f"后台折叠跳过已覆盖区间：{skipped}")
        for error in outcome.errors:
            self._logger.warning(f"后台折叠有一段没套上：{error}")
        if not outcome.blocks:
            return
        # 每个新落地的折叠块收录进本场短期动态记忆，供 minecraft_context_recall 字面未命中时同义回捞；
        # 若被折区间原始消息或保留原话含私聊标记，显式标 private=True 以防止私聊跨场外泄或发往外部嵌入
        now_tick_ms = self._clock_ms()
        for block in outcome.blocks:
            span = block.start if block.start == block.end else f"{block.start}–{block.end}"
            has_private_chat = (
                "[游戏公屏·私聊]" in (block.summary or "")
                or any("[游戏公屏·私聊]" in line for line in block.preserved_lines)
                or any("[游戏公屏·私聊]" in _message_plain_text(msg.get("content")) for msg in block.originals)
            )
            self._short_term_memory.record_fold_block(
                block.block_id,
                span,
                block.summary,
                block.preserved_lines,
                private=has_private_chat,
                timestamp_ms=now_tick_ms,
            )
        # 折叠就地改写了历史中段，下一次请求重算前缀是预期内的；同时推进短窗折叠纪元允许按需重读被折走的技能
        self._skill_support.note_context_folded()
        self._prefix_guard.expect_rewrite("后台折叠")
        # 折掉的区间里有任务状态：紧跟着补一份完整的，再量体积、记基线
        self._restate_if_swallowed(messages, states)
        after = self._context_compactor.measure(messages, tools)
        self._fold_pacer.settle(after)
        names = "、".join(block.block_id for block in outcome.blocks)
        self._logger.info(f"后台折叠落地：{names}，历史 {before} -> {after} token")

    @staticmethod
    def _state_texts(messages: List[Dict[str, Any]]) -> List[Any]:
        """历史里各条任务状态消息此刻的正文：折叠、收起前后各取一次，对不上就是有任务状态被碰了。"""
        return [message.get("content") for message in messages if message.get(STATE_KEY)]

    def _restate_if_swallowed(self, messages: List[Dict[str, Any]], before: List[Any]) -> None:
        """折叠或收起碰了任务状态消息时，在历史尾部补一份完整的任务状态。

        任务状态平时只交付变化，"没变的部分"指向更早的那几条；那几条被折掉或收起后，模型手上
        就没有完整的任务状态了。补的这一份照当前事实现出（不是把旧的还原回去），之后的续做
        仍然只交付相对它的变化。只回应互动的一批、任务已经交付时不补，下次续做时再给完整的。
        """
        if self._state_texts(messages) == before:
            return
        if self._interaction_only or self._task_run_state.finished or not self._task_instructions:
            self._shown_context = {}
            return
        facts = self._current_task_context()
        messages.append({"role": "user", "content": "[当前任务状态]\n" + json_text(facts), STATE_KEY: True})
        self._shown_context = deepcopy(facts)
        # 补回的任务状态自带背包读数：对齐已展示读数并清脏标记，尾部通道就不会紧接着重复追加同一份
        if self._in_lead_mode and self._inventory_readings_cache:
            self._shown_inventory_readings = deepcopy(self._inventory_readings_cache)
            self._inventory_readings_dirty = False
        # 新补的这条在发出前就编号，之后不再改它的正文
        self._number_messages(messages)

    async def _recall_context(self, block: str, query: str) -> Dict[str, Any]:
        """取回被折叠或收起的原文（minecraft_context_recall 的执行后端）。

        先走精确子串查找；当只给 ``query``（未指定 ``block``）且字面 0 命中时，自动走本场短期记忆
        语义/关键词回捞相近折叠块的摘要、保留原话与块号，方便模型随后按 ``block`` 读回完整原文。
        """
        result = self._folds.recall(block=block, query=query, max_chars=RECALL_MAX_CHARS)
        clean_block = (block or "").strip()
        clean_query = (query or "").strip()
        if not clean_block and clean_query and result.get("ok") and not result.get("hits"):
            semantic_blocks = await self._short_term_memory.search_fold_blocks(clean_query, limit=3)
            if semantic_blocks:
                return {
                    "ok": True,
                    "hits": [],
                    "semantic_blocks": semantic_blocks,
                    "note": (
                        "精确子串未命中，以下为语义/关键词相近的折叠块摘要与保留原话；"
                        "如需完整原文请按 block 块号再次调用 minecraft_context_recall"
                    ),
                }
        return result

    def _build_thinking_callback(self, round_id: str, step: int, seq_box: List[int]) -> Any:
        """构造 LLM 层增量回调（duck-typed sink），转发 reasoning 增量与流结束信号。"""
        sink = self._thinking_sink
        if sink is None:
            return None

        def _on_delta(kind: str, text_delta: str) -> None:
            if kind == "stream_end":
                sink.on_thinking_end(round_id=round_id, phase="minecraft", step=step)
                return
            if kind != "reasoning" or not text_delta:
                return
            seq_box[0] += 1
            sink.on_thinking_delta(
                round_id=round_id, phase="minecraft", step=step, seq=seq_box[0], text_delta=text_delta
            )

        return _on_delta

    # ==================================================================
    # 主播看一眼
    # ==================================================================

    def _mining_world_key(self, data: Optional[Dict[str, Any]] = None) -> str:
        """采掘与模组能力事实的存档归属键：本次观察带了存档编号就优先用它，否则沿用当前已识别的存档键。"""
        if isinstance(data, dict):
            ref = world_ref_of(data.get("world"))
            if ref is not None and ref.id:
                return ref.id
        return self._world.save_fields()[0] or (self._creatures.world_key or "")

    async def _state_snapshot(self) -> str:
        """读工作文档时附的当前状态快照：现查一次身体现状（位置/装备/背包/血量）。

        笔记里的这些数字是模型写下那一刻的旧值，读文档的人以这里现查到的为准。
        游戏没连上或读取失败就写明当前不可用，不中断读取。
        """
        if not self._maicraft_ready():
            return unavailable_snapshot()
        reply = await self._call_maicraft(OBSERVE, {"what": "self"})
        world_key = self._mining_world_key(reply.data if reply.ok else None)
        if reply.ok:
            self._mining_facts.absorb_self(world_key, reply.data)
        return build_snapshot(reply, fallback_facts=self._mining_facts.view(world_key))

    async def _glance(self) -> Dict[str, Any]:
        """主播看一眼：读一次自己、周围与记住的地点，只留直播叙事用得上的事实，再附上身体手头的工作。

        结果最前面放一句话现场（``brief``）：主播的事实快照只放这一句白话，其余字段留给想细看时查。
        记住的地点只进其余字段（地点名一行），不进一句话现场。
        """
        view: Dict[str, Any] = {}
        if not self._maicraft_ready():
            self._last_position = None
            self._nearby_players = ()
            self._online_players = ()
            self._nearby_player_uuids = ()
            view["unavailable"] = "游戏连接还没就绪，暂时看不到游戏里的情况"
        else:
            body = await self._call_maicraft(OBSERVE, {"what": "self"})
            view.update(glance_self(body))
            if body.ok:
                world_key = self._mining_world_key(body.data)
                self._mining_facts.absorb_self(world_key, body.data)
                for key, value in self._mining_facts.view(world_key).items():
                    view.setdefault(key, value)
            # 顺手记下这次读到的位置（读失败就清掉），主播要游戏情境时用；站桩中顺带喂给看门狗作位移进展
            position = self_position(body)
            self._last_position = (position, self._clock()) if position is not None else None
            coords = self_coords(body.data) if body.ok else None
            if coords is not None:
                self._last_self_coords = coords
                self._solo_pacing.note_position(coords)
                if self._wait_progress.standing:
                    self._wait_progress.observe_state(coords, self._tracked_goal_doings())
            # 先更新名册再写身边：起过名的按名字称呼，墓碑对到死者
            scene = await self._read_creatures(body)
            self._nearby_players = visible_nearby_player_names(scene)
            self._online_players = online_player_names(scene)
            if scene.ok and isinstance(scene.data, Mapping):
                self._sync_nearby_player_uuids(scene.data)
            view.update(glance_scene(scene, self._creatures.nicknames_by_scene_id()))
            creatures = self._creatures.status_view()
            if creatures:
                view["creatures"] = creatures
            # 看自己 -> 看周围 -> 取记住的地点名（多数时候取缓存）：被问到"传送门在哪"时主播先知道记没记过，
            # 和角色同一个维度的排前面，所以把这次看自己读到的维度一并交过去现排
            memory = await self._read_remembered_places()
            dimension = str(view.get("body", {}).get("dimension") or "")
            view.update(glance_world_memory(memory, dimension))
            worth = glance_worth_seeing(scene, memory.data.get("places") if memory.ok else None, dimension)
            if worth:
                view["worth_seeing"] = worth
            # 拿这次读到的位置和地点清单认"走近""离开"了哪个记住的地点（不多读游戏），连同待发的一起发出
            marks = self._near_places.observe(self._world.save_fields()[0], self._current_situation())
            for mark in marks:
                self._queue_place_mark(mark)
            await self._flush_place_marks()
            if self._in_lead_mode and any(mark.kind == "near" for mark in marks):
                await self._prepare_place_arrival_flash(marks)
        view["work"] = self._glance_work()
        return {"tool": "glance", "brief": glance_brief(view), **view}

    def _queue_place_mark(self, mark: PlaceMark) -> None:
        """一条地点动静连同此刻的存档与时刻排进待发队列（存档按认出动静的那一刻填，不按发出时）。"""
        save_id, save_name = self._world.save_fields()
        self._pending_place_marks.append(
            GamePlacePayload(
                game="minecraft",
                kind=mark.kind,
                place=mark.place,
                distance=mark.distance,
                save_id=save_id,
                save_name=save_name,
            )
        )

    async def _flush_place_marks(self) -> None:
        """把待发的地点动静发出去：只有存储订阅，主播不收、不进她的时间线。"""
        while self._pending_place_marks:
            await self.emit_event(CoreEvents.GAME_PLACE_NOTED, self._pending_place_marks.pop(0))

    def _current_situation(self) -> Optional[GameSituation]:
        """游戏情境：最近一次速览读到的位置 + 速览缓存的地点清单，现算同一维度里最近的几个地点。

        主播判断"是不是走到了某个记住的地点跟前"用。只读已有的缓存，不向游戏发请求，也不缩短
        地点缓存的有效期；位置没读到过、或地点清单被整份丢掉了（换存档、连接变化）时为 None。
        """
        position = self._last_position
        places = self._remembered_places.last_known()
        if position is None or places is None:
            return None
        where, read_at = position
        age_ms = max(0, int((self._clock() - read_at) * 1000))
        return GameSituation(places=nearest_places(places, where), age_ms=age_ms, players=self._online_players)

    async def _read_remembered_places(self) -> MaicraftReply:
        """速览与设施短目录共用的记住地点快照：缓存新鲜时直接复用，否则真读一次 ``observe(what="places")``。

        顺序：缓存还新鲜 -> 直接用（保留 ``places`` / ``regions`` / ``stations``）；否则首选读
        ``observe(what="places")`` -> 旧版 Mod 不认识该视图退回 ``observe(what="world_memory")`` ->
        成功就记进缓存（缺失的节按空列表）；读失败时有这个存档的旧快照就接着用旧的（记个警告，
        并把清单的岁数交给渲染层标陈旧度），连旧的都没有才把失败原样返回。
        """
        cached = self._remembered_places.fresh_snapshot()
        if cached is not None:
            return MaicraftReply(ok=True, data=cached)
        # 读之前记下作废次数：读的途中刚记了地点或换了存档，这次读回的只给这一次用，不进缓存
        generation = self._remembered_places.generation
        # 首选 Mod 的紧凑 places 视图：只给命名地点、建筑/机器档案、地盘与加工站，不拉整份无界容器记录
        reply = await self._call_maicraft(OBSERVE, {"what": "places"})
        if not reply.ok and _places_view_unknown_to_mod(reply):
            # 旧版 Mod 把 what="places" 当未知视图拒收：退回整份 world_memory 的旧问法
            reply = await self._call_maicraft(OBSERVE, {"what": "world_memory"})
        if reply.ok:
            raw_places = reply.data.get("places")
            places = raw_places if isinstance(raw_places, list) else []
            raw_regions = reply.data.get("regions")
            regions = raw_regions if isinstance(raw_regions, list) else []
            raw_stations = reply.data.get("stations")
            stations = raw_stations if isinstance(raw_stations, list) else []
            self._remembered_places.store(places, generation, regions=regions, stations=stations)
            return MaicraftReply(ok=True, data={"places": places, "regions": regions, "stations": stations})
        previous = self._remembered_places.last_known_snapshot()
        if previous is None:
            return reply
        self._logger.warning(f"读记住的地点失败，速览先用上次读到的清单：{reply.error_message or reply.error_code}")
        return MaicraftReply(ok=True, data={**previous, "places_age_s": self._remembered_places.read_age_s()})

    def _has_active_delegation_task(self) -> bool:
        """当前是否处于正在执行委派/游戏任务的活跃态（空闲时恒为 False，保证空闲零消耗）。"""
        return bool(self._live_active and not self._task_run_state.finished)

    @staticmethod
    def _chat_should_wake_waiting_task(payload: GameChatPayload, content: str) -> bool:
        """活跃任务在等待期间收到玩家游戏公屏时，是否需要立即唤醒任务循环评估停手或转向。"""
        if payload.private:
            return True
        if any(getattr(m, "type", "") == "self" for m in (payload.mentions or [])):
            return True
        wake_hints = ("停", "过来", "别", "不用", "算了", "跟着", "等一下", "回来", "收手", "换")
        return any(hint in content for hint in wake_hints)

    def _enqueue_chat_notice(self, source_key: str, notice: str, *, wake_if_waiting: bool) -> None:
        """把一条 [游戏公屏] 只读现场通知注入当前活跃任务的上下文队列，并按需唤醒等待中的任务循环。

        去重仅在 5 秒短时间窗内生效（基于注入单调时钟，换新任务亦会清空）：既抑制瞬时回声重复，
        又保证同伴几秒后再次喊"过来/停/等一下"时正常入队并唤醒。
        """
        now_s = float(self._clock())
        window_s = _CHAT_NOTICE_DEDUP_WINDOW_MS / 1000.0
        # 顺手清理过期去重条目，保持映射轻量有界
        expired_keys = [key for key, at_s in self._recent_chat_notices.items() if (now_s - at_s) >= window_s]
        for key in expired_keys:
            self._recent_chat_notices.pop(key, None)
        dedup_key = (source_key, notice)
        last_at_s = self._recent_chat_notices.get(dedup_key)
        if last_at_s is not None and (now_s - last_at_s) < window_s:
            return
        self._recent_chat_notices[dedup_key] = now_s
        self._wake_queue.push_notice(notice)
        # 任务活跃且未处于挂起等主播定夺状态时，按需立即唤醒正在等后台目标的循环
        if wake_if_waiting and not self._task_run_state.suspended:
            self._wake_event.set()

    def _enqueue_system_chat_notice(
        self,
        content: str,
        *,
        detail: str = "",
        message_key: str = "",
        upstream_suppressed: int = 0,
    ) -> None:
        """对非死亡服务器系统提示执行 15 秒短窗去重节流：首次立即入队，同前缀重复刷屏合并计数。

        当系统消息携带附加描述（如成就/进度悬停说明 ``detail``）时，拼成自然说明便于游戏主控直接读懂含义。
        """
        now_s = float(self._clock())
        detail_text = " ".join((detail or "").split())
        rendered = f"{content}（描述：{detail_text}）" if detail_text else content
        throttle_key = _system_chat_throttle_key(rendered, message_key)
        # 顺手排空其他已到期的合并窗口；跳过当前键，避免刚到期又重发时连续产出两条消息
        self._flush_throttled_system_chats(now_s=now_s, skip_key=throttle_key)

        entry = self._system_chat_throttle.get(throttle_key)
        if entry is not None and (now_s - float(entry[0])) < _SYSTEM_CHAT_THROTTLE_WINDOW_S:
            # 15 秒窗口内相同前缀/内容重复刷屏：仅累加次数与最新原文，不刷爆模型上下文
            entry[1] = int(entry[1]) + 1 + max(0, upstream_suppressed)
            entry[2] = rendered
            return

        notice = f"[系统提示] {rendered}"
        if entry is not None and int(entry[1]) > 0:
            total_merged = int(entry[1]) + max(0, upstream_suppressed)
            notice += f"（前 15 秒内已重复合并 {total_merged} 次）"
        elif upstream_suppressed > 0:
            notice += f"（上游已合并 {upstream_suppressed} 条）"

        self._system_chat_throttle[throttle_key] = [now_s, 0, rendered]
        if self._in_lead_mode:
            self._reset_lead_idle_state()
        self._enqueue_chat_notice(f"system:{throttle_key}", notice, wake_if_waiting=True)

    def _flush_throttled_system_chats(
        self,
        *,
        now_s: Optional[float] = None,
        skip_key: Optional[str] = None,
    ) -> None:
        """排空已超过 15 秒节流窗且累计了重复次数的服务器系统提示，每个归并键仅发一条汇总通知。"""
        if not self._system_chat_throttle:
            return
        current_s = float(self._clock()) if now_s is None else float(now_s)
        active = bool(self._live_active and (self._in_lead_mode or not self._task_run_state.finished))
        for key, entry in list(self._system_chat_throttle.items()):
            if key == skip_key:
                continue
            window_start_s, suppressed_count, latest_content = float(entry[0]), int(entry[1]), str(entry[2])
            if (current_s - window_start_s) < _SYSTEM_CHAT_THROTTLE_WINDOW_S:
                continue
            self._system_chat_throttle.pop(key, None)
            if suppressed_count > 0 and active:
                summary = f"[系统提示] {latest_content}（15 秒内重复 {suppressed_count} 次）"
                if self._in_lead_mode:
                    self._reset_lead_idle_state()
                self._enqueue_chat_notice(f"system:{key}:merged", summary, wake_if_waiting=True)

    # ==================================================================
