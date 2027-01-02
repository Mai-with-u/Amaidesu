"""MinecraftAgent 的等待、任务状态与历史整理方法（混入类，由 MinecraftAgent 继承）。

方法由 MinecraftAgent 继承组装；跨簇共享的常量与模块函数
分别落在 config.py 与各簇模块，经模块导入引用。
"""

from __future__ import annotations

import asyncio
import json
import re
from copy import deepcopy
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from src.agents.minecraft.context import (
    INSTRUCTION_KEY,
    STATE_KEY,
    json_text,
)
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
from src.agents.minecraft.lead_mode import (
    LEAD_HANDOVER_BRIEF_TASK_ENTRY,
    format_legacy_delegations_notice,
)
from src.agents.minecraft.maicraft import (
    OBSERVE,
    MaicraftReply,
)
from src.agents.minecraft.place_marks import PlaceMark
from src.agents.minecraft.recall import RECALL_MAX_CHARS
from src.agents.minecraft.social_rules import SOCIAL_RULES_MSG_KEY, WORLD_SOCIAL_RULES_KEY
from src.agents.minecraft.wait_progress import self_coords
from src.agents.minecraft.work_log_snapshot import RESTORED_TODOS_NOTICE, build_snapshot, unavailable_snapshot
from src.agents.minecraft.world_identity import world_ref_of
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.game_chat import GameChatPayload
from src.modules.events.payloads.game_place import GamePlacePayload
from src.modules.types.game_situation import GameSituation

from .config import _GAME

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
        if not self._unfinished_todos():
            self._lead_idle_state.note_no_open_todos()
        settled = self._chat_gate.reconcile_operator_todos(todos)
        if settled:
            self._logger.info(f"MinecraftAgent 运营递话待办已办结移除（编号：{','.join(str(n) for n in settled)}）")

    def _current_task_context(self, *, include_dialogue: bool = True) -> Dict[str, Any]:
        """任务恢复都保留：原始指令、待办、笔记、在跑的目标与最近结束的目标，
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
        if work := self._work.snapshot():
            context["game_work"] = work
        if self._mc_state.todos_from_last_session:
            # 待办仍是上一场收播时的清单：待办段尾附固定说明，提示先重建本场待办（重写后自动消失）
            context["todo_notice"] = RESTORED_TODOS_NOTICE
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
        # 独立钉住规矩（长期 + 本场临时；常驻固定层不随请求预算移出；为空时不占键）
        if self._mc_state.pinned_rules:
            context["pinned_rules"] = list(self._mc_state.pinned_rules)
        if self._mc_state.session_rules:
            context["session_rules"] = list(self._mc_state.session_rules)
        # 近期人类原话滚动窗（仅存在近期游戏公屏或主播建议时提供，供重开对话时查阅，不改写头部固定层）
        recent_human = self._chat_gate.format_recent_human_lines(include_dialogue=include_dialogue)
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
        # 背包读数随本次请求更新，不把之前的读数当作本次获得量。
        if self._in_lead_mode and self._inventory_readings_cache:
            context["inventory"] = deepcopy(self._inventory_readings_cache)
        return context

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

    def _first_open_commitment(self, concerns_player: Callable[[str], bool]) -> Optional[str]:
        """open 承诺快照里第一条被判定命中的条目摘要（``what``，带承诺编号后缀）；无命中返回 None。

        判定 ``concerns_player`` 由调用方提供（传入条目摘要文本，回答这段文字是否挂着某位玩家的事）；
        open 桶名与条目字段（``what`` / ``target`` / ``id``）只由本方法和 ``_normalize_commitment_ledger``
        认识：``what`` 或 ``target`` 任一命中即可，摘要在 ``what`` 后附编号便于对回承诺表。
        """
        for entry in self._commitment_ledger_cache.get("open") or ():
            if not isinstance(entry, Mapping):
                continue
            what = " ".join(str(entry.get("what") or "").split())
            target = " ".join(str(entry.get("target") or "").split())
            if concerns_player(what) or concerns_player(target):
                commitment_id = " ".join(str(entry.get("id") or "").split())
                return f"{what}（{commitment_id}）" if commitment_id else what
        return None

    def _clear_known_places_state(self) -> None:
        """清空世界设施短目录缓存、已展示快照、脏标记与在跑写档目标集合（换档/下播/退出主控/断连共用）。"""
        self._known_places_cache.clear()
        self._known_places_dirty = False
        self._known_places_mutating_goals.clear()

    def _check_base_changes(self, data: Mapping[str, Any]) -> None:
        """直播和常驻角色共用基地。看到另一端换家时刷新设施，不因在家走了一步就重读。"""
        if not data.get("bases"):
            return
        snapshot = self._remembered_places.fresh_snapshot()
        if snapshot is None:
            self._known_places_dirty = True
            return

        def layout(view: Mapping[str, Any]) -> List[Dict[str, Any]]:
            return [
                {key: entry.get(key) for key in ("name", "status", "center", "radius")}
                for entry in view.get("bases", [])
                if isinstance(entry, Mapping)
            ]

        if snapshot.get("current_base") != data.get("current_base") or layout(snapshot) != layout(data):
            self._mark_known_places_dirty()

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
        return deepcopy(catalog)

    def _note_inventory_readings(self, data: Mapping[str, Any]) -> None:
        """记录最新背包快照，按物品合并多组读数，不用耐久推断数量。"""
        raw = data.get("inventory")
        if not isinstance(raw, list):
            return
        readings: Dict[str, Any] = {}
        for entry in raw:
            if not isinstance(entry, Mapping):
                continue
            item = str(entry.get("item") or entry.get("id") or "").strip()
            if item:
                count = entry.get("count")
                prior = readings.get(item, 0)
                readings[item] = prior + count if type(count) is int and type(prior) is int else "?"
        self._inventory_readings_cache = readings

    def _recent_request_tail(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        tail: List[Dict[str, Any]],
        *,
        decision: dict | None = None,
        notices: dict | None = None,
    ) -> List[Dict[str, Any]]:
        """在真实时刻、截图和状态计入预算后才移出旧组。状态不进入下一轮历史。"""
        history = self._recent_history
        facts = self._current_task_context(include_dialogue=False)
        # 本轮发令只引用这一份现场修订。经过里可能有已撤下的问题和交接后的结果。
        if decision:
            facts["本轮目标与问题"] = list(decision.values())
        if notices:
            facts["核实到的经过，可能已交接"] = [
                {
                    k: v
                    for k, v in item.items()
                    if k
                    in (
                        "goal_id",
                        "revision",
                        "ability",
                        "state",
                        "question",
                        "result",
                        "stopping_for",
                        "stop_unconfirmed",
                        "self_brief",
                        "message",
                        "kind",
                    )
                }
                for item in notices.values()
            ]
        # 主控要求已在固定前缀，当前状态只需带上之后新增的要求。
        if (
            self._task_instructions
            and self._task_instructions[0] != LEAD_HANDOVER_BRIEF_TASK_ENTRY
            and any(m.get(INSTRUCTION_KEY) for m in messages)
        ):
            supplements = self._task_instructions[1:]
            if supplements:
                facts["original_instructions"] = supplements
            else:
                facts.pop("original_instructions", None)
        facts.pop("pinned_rules", None)
        facts.pop("session_rules", None)
        if any(m.get(SOCIAL_RULES_MSG_KEY) for m in messages):
            facts.pop(WORLD_SOCIAL_RULES_KEY, None)
        if self._in_lead_mode or self._task_instructions:
            now = self._clock_ms()
            query = self._short_term_memory.dialogue_query(now)
            dialogue = self._short_term_memory.dialogue_context(query, now_ms=now)
            if dialogue:
                facts["recent_human_lines"] = "\n".join(filter(None, (facts.get("recent_human_lines"), dialogue)))
        facts = {k: v for k, v in facts.items() if v and k != "reasoning_steps_used"}
        budget = self._request_budget.budget_lines()

        def render() -> List[Dict[str, Any]]:
            if ref := history.references():
                facts["history"] = ref
            legacy_delegations = self._pending_legacy_delegations()
            if not facts and not legacy_delegations:
                return tail
            parts: List[str] = []
            if facts:
                parts.append("[当前任务状态]\n" + json_text(facts))
            if legacy_delegations:
                parts.append(format_legacy_delegations_notice(legacy_delegations))
            return [
                {
                    "role": "user",
                    "content": "\n\n".join(parts),
                    STATE_KEY: True,
                    "_transient_state": True,
                },
                *tail,
            ]

        result = render()
        for keep, limit in (
            (self.typed_config.context.recent_turns, max(budget.prepare, budget.target)),
            (1, budget.budget),
        ):
            tokens = self._request_budget.measure([*messages, *result], tools)
            if tokens <= limit:
                return result
            if history.trim(messages, self._history_archive, excess=tokens - budget.target, keep=keep):
                self._prefix_guard.expect_rewrite("旧操作已移至原文查询")
                self._skill_support.note_context_evicted()
                result = render()
        # 最近的一组也可能含超长回执。保留调用与回执配对，仅将无法装入的正文改成可分页读取的原文引用。
        tokens = self._request_budget.measure([*messages, *result], tools)
        if tokens > budget.budget:
            if history.fit_latest(messages, self._history_archive, excess=tokens - budget.budget):
                self._prefix_guard.expect_rewrite("超长工具结果改为原文引用")
                self._skill_support.note_context_evicted()
            tokens = self._request_budget.measure([*messages, *result], tools)
            if tokens > budget.budget:
                self._logger.warning(f"固定输入和当前状态仍超预算：{tokens}/{budget.budget}，继续发送现有信息")
        return result

    async def _recall_context(self, block: str, query: str, offset: int = 0) -> Dict[str, Any]:
        """按编号或关键词查原文，公开话题同时取回相邻问答。"""
        page_chars = min(RECALL_MAX_CHARS, max(256, self._request_budget.budget_lines().budget // 8))
        result = self._history_archive.recall(block=block, query=query, max_chars=page_chars, offset=offset)
        clean_block = (block or "").strip()
        clean_query = (query or "").strip()
        if not clean_block and clean_query and result.get("ok"):
            # 旧问句与答复可能分处不同消息组。按查询词把公开原话及邻近回应一起取回。
            dialogue = self._short_term_memory.dialogue_context(clean_query, now_ms=self._clock_ms(), related_only=True)
            if dialogue:
                result.pop("note", None)
                result["related_dialogue"] = dialogue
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
            self._chat_gate.clear_roster()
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
            if body.ok:
                self._check_base_changes(body.data)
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
                self._chat_gate.record_roster(self._nearby_players, self._online_players, self._player_aliases_by_name)
            else:
                self._chat_gate.clear_roster()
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
            # 地点和所属基地使用同一份快照，切档或搬家后不把旧址的设备接到新目录。
            snapshot: Dict[str, Any] = {"places": places, "regions": regions, "stations": stations}
            bases = reply.data.get("bases")
            if isinstance(bases, list) and bases:
                snapshot["bases"] = bases
                if isinstance(reply.data.get("current_base"), str):
                    snapshot["current_base"] = reply.data["current_base"]
            if generation != self._remembered_places.generation:
                return MaicraftReply(ok=True, data={})
            self._remembered_places.store(generation=generation, **snapshot)
            return MaicraftReply(ok=True, data=snapshot)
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
            self._lead_idle_state.reset()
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
                    self._lead_idle_state.reset()
                self._enqueue_chat_notice(f"system:{key}:merged", summary, wake_if_waiting=True)

    # ==================================================================
