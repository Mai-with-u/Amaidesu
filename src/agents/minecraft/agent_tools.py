"""MinecraftAgent 的工具执行与结果吸收方法（混入类，由 MinecraftAgent 继承）。

方法由 MinecraftAgent 继承组装；跨簇共享的常量与模块函数
分别落在 config.py 与各簇模块，经模块导入引用。
"""

from __future__ import annotations

import asyncio
import base64
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from src.agents.minecraft.site_map import render_site_map
from src.agents.minecraft.attention_matrix import item_name
from src.agents.minecraft.glance import (
    online_player_names,
    self_position,
    visible_nearby_player_names,
)
from src.agents.minecraft.goal_records import (
    use_air_misuse_hint,
)
from src.agents.minecraft.known_places import short_dimension_name
from src.agents.minecraft.maicraft import (
    EXECUTE,
    GOAL,
    LOOKUP,
    OBSERVE,
    PROVIDER,
    REMEMBER,
    GoalRun,
    MaicraftReply,
    goal_run_of,
    model_view_of,
    reply_of,
)
from src.agents.minecraft.picture import (
    PICTURE_NOT_DESCRIBED,
    is_picture_busy_error,
    is_picture_call,
    picture_images,
    picture_question,
    read_clean_photo_file,
    shrink_picture,
)
from src.agents.minecraft.place_marks import place_change_of
from src.agents.minecraft.public_chat_split import (
    _PUBLIC_CHAT_SPLIT_NOTE_MARKER,
    PUBLIC_CHAT_SOFT_LENGTH_LIMIT,
    _ability_short_name,
    _normalize_chat_goal_with_message,
    plan_public_chat_split_arguments,
)
from src.agents.minecraft.wait_progress import self_coords
from src.modules.agents.photo_sink import DEFAULT_TTL_MS
from src.modules.code_version import current_code_version
from src.modules.context import (
    absorb_result_images,
    is_visual_caller,
)
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.game import GameSelfObservedPayload
from src.modules.storage.evidence import format_self_observation
from src.modules.tools.conversation import extract_image_data_urls, to_conversation_view
from src.modules.llm.payload import ToolCall
from src.modules.tools.models import ToolExecutionResult, ToolInvocation
from src.modules.vision.image_store import get_image_store

from .agent_chat_gate import _extract_public_chat_messages_from_goal
from .agent_reporting import _extract_sequence_self_chats
from .config import MINECRAFT_PROFILE
from .context import json_text

# 跨端晒图池的截图有效期（分钟，源自 PhotoSink 协议常量）：观察回执与提示词文案引用同一来源
_PHOTO_TTL_MINUTES = DEFAULT_TTL_MS // 60_000


# 成功后会变更世界设施短目录的能力短名：直接改写地点/建筑/机器档案，及显式带 save_archive 的设计/勘察能力
_KNOWN_PLACES_DIRECT_MUTATE_ABILITIES = frozenset({"remember", "build", "machine_build"})
_KNOWN_PLACES_ARCHIVE_MUTATE_ABILITIES = frozenset({"design", "machine_inspect"})


def _mutates_known_places(ability: str, arguments: Optional[Mapping[str, Any]] = None) -> bool:
    """判断一次能力调用成功后是否可能变更世界设施短目录（需作废缓存并触发重读）。"""
    short = _ability_short_name(ability)
    if short in _KNOWN_PLACES_DIRECT_MUTATE_ABILITIES:
        return True
    if short not in _KNOWN_PLACES_ARCHIVE_MUTATE_ABILITIES:
        return False
    if not isinstance(arguments, Mapping):
        return False
    goal = arguments.get("goal")
    params = goal.get("parameters") if isinstance(goal, Mapping) else None
    if not isinstance(params, Mapping):
        return False
    return bool(params.get("save_archive"))


def _public_chat_length_note(arguments: Mapping[str, Any], *, limit: int = PUBLIC_CHAT_SOFT_LENGTH_LIMIT) -> str:
    """检查本次 ``maicraft_execute`` 的普通公屏消息长度：超限时返回温和非阻断提醒，不拦截不报错。"""
    if arguments.get("dry_run") is True:
        return ""
    messages = _extract_public_chat_messages_from_goal(arguments.get("goal"))
    over_lengths = [len(msg) for msg in messages if len(msg) > limit]
    if not over_lengths:
        return ""
    max_len = max(over_lengths)
    return f"这条公屏消息有 {max_len} 字，游戏聊天栏较窄，下次可以更简短一点或拆成几句说。"


def _append_observation_note(observation: Dict[str, Any], note: str) -> None:
    """向工具返回字典的 ``notes`` 列表追加一条去重提醒（无 ``notes`` 时自动创建列表）。"""
    cleaned = note.strip()
    if not cleaned:
        return
    raw_notes = observation.get("notes")
    if isinstance(raw_notes, list):
        notes = list(raw_notes)
    elif raw_notes:
        notes = [raw_notes]
    else:
        notes = []
    if cleaned not in notes:
        notes.append(cleaned)
    observation["notes"] = notes


# 只读查询目标的操作：一整轮都在查还在跑的目标、没做别的，就是在轮询等结果。
_GOAL_POLLING_OPERATIONS = frozenset({"get", "list"})

# 天然只读的工具：看现场、查资料、读回已移出的历史原文——用它们拼出的一整轮没有推进任务。
# goal 与 minecraft_skill 不在此列：goal 须命中在跑查询，minecraft_skill 仅 read/list 算只读（upsert/patch/remove 属写入推进）。
_READ_ONLY_TOOL_NAMES = frozenset({OBSERVE, LOOKUP, "minecraft_context_recall"})


class ToolAbsorbMixin:
    """MinecraftAgent 的工具执行与结果吸收方法。"""

    # 工具执行与结果吸收
    # ==================================================================

    async def _read_group(self, calls: list[ToolCall], start: int, round_id: str) -> dict[int, ToolExecutionResult]:
        # 只并发已经确定相互独立的读取。看到写入、截图或本地工具即止步，按原调用次序吸收。
        group = []
        for call in calls[start : start + 4]:
            args = call.arguments if isinstance(call.arguments, dict) else {}
            if not (
                call.name == LOOKUP
                or (call.name == OBSERVE and not is_picture_call(call.name, args))
                or (call.name == GOAL and args.get("operation") in ("get", "list"))
            ):
                break
            group.append(
                ToolInvocation(
                    tool_name=call.name,
                    arguments=args,
                    source="minecraft-react",
                    round_id=round_id,
                    caller_profile=MINECRAFT_PROFILE,
                    invoking_agent="minecraft",
                )
            )
        if len(group) < 2 or self._tool_registry is None:
            return {}
        # 并发列表可能早于下一次死亡发出，按发起读取时已存在的问题核对。
        before = self._work.open_decisions()
        results = await asyncio.gather(*(self._tool_registry.invoke(inv) for inv in group))
        for inv, result in zip(group, results, strict=True):
            if before and inv.tool_name == GOAL and inv.arguments.get("operation") == "list":
                reply = reply_of(result)
                if reply.ok:
                    self._work.reconcile_decisions(reply.data, before)
        return dict(enumerate(results, start))

    async def _execute_tool(
        self,
        name: str,
        arguments: Dict[str, Any],
        *,
        round_id: str = "",
        read_result: ToolExecutionResult | None = None,
    ) -> Dict[str, Any]:
        """串行执行单个工具调用：统一经 ToolRegistry（观测/停用/熔断复用既有机制）。

        MaiCraft 工具的观察就是它原样的 JSON 回复；连接失败等拿不到回复时写明原因。
        看画面（observe 的 picture 视图）先过额度，拍成后图按模型能不能看图分路（见 ``_absorb_picture``）。
        registry 工具的观察走对话安全视图：base64 二进制载荷（截图等）属
        tool.result 事件的 UI 展示通道，在对话里以占位符出现。视觉调用方
        且工具结果带图时，图经 absorb_result_images 入库换句柄、登记到易逝图，
        下一次推理请求时挂在序列最后让模型看一次；历史里始终只有文字观察。
        """
        if self._tool_registry is None:
            return {"ok": False, "error": "工具执行失败：tool_registry 未注入", "tool": name}
        picture_call = is_picture_call(name, arguments)
        photo_for = arguments.get("photo_for")
        if "photo_for" in arguments and name in (OBSERVE, EXECUTE):
            if type(photo_for) is not int or not 0 <= photo_for <= 9223372036854775807:
                return {"ok": False, "error": "photo_for 请填原便条编号或主动分享的 0，也可留空待选。"}
            if name == OBSERVE or arguments.get("dry_run") is True:
                arguments = {k: v for k, v in arguments.items() if k != "photo_for"}
        if picture_call:
            # 看画面先过额度：这个任务看够了次数、离上一张太近，就不调 Mod，直接回一句改用结构化数据
            refusal = self._picture_budget.refusal()
            if refusal:
                refusal_observation = {"ok": False, "error": {"code": "picture_limit", "message": refusal}}
                self._note_tool_receipt(name, arguments, refusal_observation)
                return refusal_observation
        if name == EXECUTE:
            if "reply_player" in arguments:
                goal = arguments.get("goal")
                lines = _extract_public_chat_messages_from_goal(goal)
                if (
                    not isinstance(goal, Mapping)
                    or _ability_short_name(str(goal.get("ability"))) != "chat"
                    or len(lines) != 1
                ):
                    return {"ok": False, "error": "reply_player 只用于单条普通游戏公屏发言。"}
                account = self._chat_gate.current_account(str(arguments["reply_player"]))
                if not account:
                    return {"ok": False, "error": "未能核实这个账号近期在服，未发出。可查看游戏现场或核对发言来源。"}
                arguments = {k: v for k, v in arguments.items() if k != "reply_player"}
                arguments["goal"] = _normalize_chat_goal_with_message(goal, f"{account}，{lines[0]}")
            planned_calls, raw_len, split_count = plan_public_chat_split_arguments(arguments)
            if split_count > 0:
                split_observation = await self._execute_split_public_chat(
                    planned_calls,
                    raw_len=raw_len,
                    split_count=split_count,
                    round_id=round_id,
                )
                self._note_tool_receipt(name, arguments, split_observation)
                return model_view_of(split_observation)
        if (name == EXECUTE and arguments.get("dry_run") is not True) or (
            name == GOAL and arguments.get("operation") not in ("get", "list")
        ):
            reply = await self._submit_action(name, arguments, round_id=round_id)
            self._note_tool_receipt(name, arguments, reply.raw)
            return model_view_of(reply.raw)
        invocation = ToolInvocation(
            tool_name=name,
            arguments=arguments,
            source="minecraft-react",
            round_id=round_id,
            caller_profile=MINECRAFT_PROFILE,
            invoking_agent="minecraft",
        )
        before = self._work.open_decisions() if name == GOAL and read_result is None else set()
        if read_result is not None:
            result = read_result
        elif picture_call:
            # 主动看画面与自动拍图共用宿主拍图通道锁，避免同时撞 Mod"同一时间只允许一张"限制
            async with self._picture_capture_lock:
                result = await self._tool_registry.invoke(invocation)
        else:
            result = await self._tool_registry.invoke(invocation)
        if name.startswith(f"{PROVIDER}_"):
            reply = reply_of(result)
            if name == OBSERVE and arguments.get("what") == "self" and reply.ok:
                await self._sync_world_fields(reply.data, from_observation=True)
                await self._publish_self_observation(reply.data)
            if name == OBSERVE and arguments.get("what") == "site_map" and reply.ok:
                self._attach_site_map(reply.data, "主动勘查")
            if picture_call and reply.ok:
                picture_observation = await self._absorb_picture(arguments, reply, result, photo_for=photo_for)
                self._note_tool_receipt(name, arguments, picture_observation)
                return picture_observation
            if name == GOAL and reply.ok:
                if arguments.get("operation") == "list":
                    if not self._visit_ready and reply.data.get("goal_protocol") == 1 and reply.data.get("play_id"):
                        # 首轮开局代读 goal(list) 拿到现场身份后直接落位并恢复该角色待办，
                        # 避免冷重启首步在后台事件轮询尚未完成时漏掉持久化遗留委派。
                        self._visit_seq += 1
                        seq = self._visit_seq
                        previous = self._work.play
                        ready = await self._work.load_visit(reply.data, lambda: seq == self._visit_seq)
                        if seq == self._visit_seq:
                            self._visit_ready = ready
                            if ready and previous != self._work.play and self._live_active:
                                self._delegations.restore(self._work.board())
                            if ready:
                                self._check_due.set()
                    if reply.data.get("play_id") == self._work.play:
                        # 普通目标不能因列表省略而结算，死亡问题按当前现场的完整列表撤下。
                        self._work.reconcile_decisions(reply.data, before)
                        self._work.retry.clear()
                        self._check_due.set()
                        for item in reply.data.get("goals", []):
                            if self._goals.tracking(item.get("goal_id")) and item.get("state") != "running":
                                await self._goals.refresh(item["goal_id"])
                elif goal_run_of(reply.data) and self._work.owner(reply.data["goal_id"]):
                    if reply.data.get("play_id") != self._work.play:
                        return {"ok": False, "error": "角色现场已变，请重新查看"}
                    self._work.merge(reply.data)
                    latest = self._work.goals.get(f"{self._work.play}/{reply.data['goal_id']}")
                    if latest:
                        reply.data = latest
                        reply.raw = {**reply.raw, "data": latest}
                self._work.remember_view(reply.data)
            observation = model_view_of(reply.raw)
            self._note_tool_receipt(name, arguments, reply.raw)
            return observation
        if result.success:
            data: Dict[str, Any] = (
                dict(result.structured_content)
                if isinstance(result.structured_content, dict)
                else {
                    "ok": True,
                    "content": result.content,
                }
            )
            observation = to_conversation_view(data)
            absorb_result_images(
                self._transient_images,
                self._llm,
                MINECRAFT_PROFILE,
                name,
                result,
                fit_picture=self._shrink_picture_for_model,
            )
            self._note_tool_receipt(name, arguments, observation)
            return observation
        failure_observation = {"ok": False, "error": result.error_message or "工具执行失败", "tool": name}
        self._note_tool_receipt(name, arguments, failure_observation)
        return failure_observation

    async def _execute_split_public_chat(
        self,
        planned_calls: Sequence[Dict[str, Any]],
        *,
        raw_len: int,
        split_count: int,
        round_id: str,
    ) -> Dict[str, Any]:
        """执行宿主按句界拆出的多条普通游戏公屏消息（零额外 LLM 成本）。

        - 顶层普通游戏公屏拆出的多条独立 ``chat``（保持 ``CUTS_IN`` 插队语义，不打断在跑主目标）：
          按顺序依次下发；前 N-1 条下发后立刻同步吸收回复并冲刷自发聊天队列（登记目标跟踪与去重），
          最后一条交由主循环统一吸收；任一条失败即中止后续分片并向模型如实回报进度。
        - ``sequence`` 内嵌超长游戏公屏原地展开为多步 ``chat`` 后为单次调用，直接执行并附提示。
        """
        assert self._tool_registry is not None
        if len(planned_calls) == 1:
            # sequence 内嵌超长游戏公屏原地展开：一次下发，结束时由 attempts 逐句提取登记去重
            obs = dict((await self._submit_action(EXECUTE, planned_calls[0], round_id=round_id)).raw)
            if obs.get("ok") is True:
                _append_observation_note(
                    obs,
                    f"sequence 内含较长游戏公屏发言，{_PUBLIC_CHAT_SPLIT_NOTE_MARKER} {split_count} 条短句顺序发送。",
                )
            return obs

        total_parts = len(planned_calls)
        sent_parts = 0
        last_obs: Dict[str, Any] = {}
        for idx, part_args in enumerate(planned_calls):
            part_obs = dict((await self._submit_action(EXECUTE, part_args, round_id=round_id)).raw)
            last_obs = part_obs
            if part_obs.get("ok") is not True:
                if sent_parts > 0:
                    _append_observation_note(
                        part_obs,
                        f"{_PUBLIC_CHAT_SPLIT_NOTE_MARKER} {total_parts} 条短句，前 {sent_parts} 条已下发，"
                        f"第 {idx + 1} 条未受理，剩余分片已停止下发。",
                    )
                return part_obs
            sent_parts += 1
            if idx < total_parts - 1:
                # 前序分片立即走吸收与自发聊天冲刷，避免延迟滞留或遗漏前几句去重与目标跟踪
                self._absorb_reply(EXECUTE, part_args, part_obs, skip_chat_length_note=True)
                await self._flush_self_chats()
        _append_observation_note(
            last_obs,
            f"这条游戏公屏消息有 {raw_len} 字，{_PUBLIC_CHAT_SPLIT_NOTE_MARKER} {total_parts} 条短句依次发送；"
            "游戏聊天栏较窄，下次直接发更简短的句子即可。",
        )
        return last_obs

    async def _absorb_picture(
        self,
        arguments: Dict[str, Any],
        reply: MaicraftReply,
        result: ToolExecutionResult,
        *,
        photo_for: int | None = None,
    ) -> Dict[str, Any]:
        """拍成了一张画面：文字那一块照旧当观察，图按模型能不能看图分两路，额度记一次。

        能看图：图入库换句柄，挂在下一次请求尾部看一眼就丢，历史里只有文字观察。
        不能看图：按这次调用拼问题（看的是哪个编号、图上标了哪些编号），经视觉模型转成文字，
        接在观察后面；转不出来（视觉模型没配、调用失败、图解不开）就照实说"画面没能转成文字"。
        观察文字里的画面尺寸与编号坐标是 Mod 上报的原始像素，图缩到配置最宽时与缩后
        的图比例一致，不跟着改。
        """
        self._picture_budget.taken()
        observation = model_view_of(reply.raw)
        images = picture_images(result)
        # 显式请求了无标注干净画面（unlabeled=true）时顺手缓存到跨端晒图池，方便后续按 photo_id 分享给群友
        if arguments.get("unlabeled") is True and images:
            first_bytes, first_mime = images[0]
            summary = str(reply.data.get("summary") or "").strip() if isinstance(reply.data, dict) else ""
            photo_id = self._stash_clean_photo(
                first_bytes,
                mime_type=first_mime,
                summary=summary,
                source="observe_unlabeled",
                note_id=photo_for,
            )
            if photo_id:
                observation["photo_id"] = photo_id
                observation["photo_for"] = photo_for
                _append_observation_note(
                    observation,
                    f"这张干净无标注截图已缓存为 {photo_id}（{_PHOTO_TTL_MINUTES} 分钟有效）；如需分享到副屏 QQ 群，"
                    f'可带 photo_id="{photo_id}"。{self._photo_hint(photo_id)}',
                )
        if is_visual_caller(self._llm, MINECRAFT_PROFILE):
            absorb_result_images(
                self._transient_images,
                self._llm,
                MINECRAFT_PROFILE,
                OBSERVE,
                result,
                fit_picture=self._shrink_picture_for_model,
            )
            return observation
        if not any(block.kind == "image" and block.data for block in result.blocks):
            # 旧版 Mod 或这次没带图：只有文字那一块，原样当观察
            return observation
        # 带了图却一张都解不开时 images 为空，下面照"画面没能转成文字"如实说
        question = picture_question(arguments, reply.data)
        descriptions: List[str] = []
        for image, mime_type in images:
            text = await self._picture_reader.read(image, mime_type=mime_type, question=question)
            if text:
                descriptions.append(text)
        if not descriptions:
            self._logger.warning("画面没能转成文字：视觉模型没有返回内容，这一步只给文字那一块")
        observation["picture_description"] = "\n".join(descriptions) or PICTURE_NOT_DESCRIBED
        return observation

    def _stash_clean_photo(
        self,
        image_bytes: bytes,
        *,
        mime_type: str = "image/jpeg",
        summary: str = "",
        source: str = "photograph",
        saved_path: str = "",
        note_id: Optional[int] = None,
    ) -> Optional[str]:
        """将干净无标注的游戏截图写入共享缓存池并返回短编号 ``photo_N``；未接入跨端池时返回 None。"""
        if self._photo_buffer is None:
            return None
        try:
            photo_id = self._photo_buffer.stash(
                image_bytes,
                mime_type=mime_type,
                summary=summary,
                source=source,
                saved_path=saved_path,
                note_id=note_id,
            )
            return str(photo_id) if photo_id else None
        except Exception as exc:  # noqa: BLE001 - 截图池异常绝不阻断正常游戏观察或目标结算
            self._logger.warning(f"写入干净游戏截图缓存池失败（忽略）: {exc}")
            return None

    def _photo_hint(self, photo_id: str) -> str:
        """两种拍摄方式共用实际缓存归属，避免模型从构图描述猜收件人。"""
        note = self._photo_buffer.purpose_of(photo_id) if self._photo_buffer else None
        if note:
            return f"便条 #{note} 的照片，选用时通过 maigo_update_note 的 reply 回原群。"
        if note == 0:
            return "主动分享照片，可用 maigo_post_to_group。"
        return "用途待选。委托用 maigo_update_note 的 reply 回原便条，主动分享用 maigo_post_to_group 并确认 share_photo=true。"

    def _absorb_photograph_sync(self, run: GoalRun) -> Tuple[Optional[str], Optional[Tuple[bytes, str]]]:
        """同步吸收已完成的 ``maicraft:photograph`` 目标：读本地落盘 JPEG、入晒图池并给视觉模型挂尾预览。

        返回 ``(photo_id, (raw_bytes, mime_type) 或 None)``；同一落盘路径仅挂图一次避免重复消费。
        """
        if not run.finished or run.result_status != "done" or _ability_short_name(run.ability) != "photograph":
            return None, None
        details = run.result.get("details") if isinstance(run.result, dict) else None
        if not isinstance(details, Mapping):
            return None, None
        saved_path = str(details.get("saved_path") or "").strip()
        if not saved_path:
            return None, None
        loaded = read_clean_photo_file(saved_path)
        if loaded is None:
            return None, None
        raw_bytes, mime_type = loaded
        summary = str(run.result.get("summary") or "").strip() if isinstance(run.result, dict) else ""
        # 以宿主登记的委托为准，兼容旧目标用途里的编号。
        photo_for = self._work.photo_for(run.goal_id)
        marker = re.match(r"^\s*(?:便条\s*)?#([1-9][0-9]{0,17})(?!\d)", run.purpose)
        if marker and photo_for is not None and photo_for != int(marker[1]):
            self._logger.warning(f"拍摄目标 {run.goal_id} 的用途与委托编号冲突，仅供预览")
            return None, loaded
        photo_id = self._stash_clean_photo(
            raw_bytes,
            mime_type=mime_type,
            summary=summary,
            source="photograph",
            saved_path=saved_path,
            note_id=photo_for if photo_for is not None else (int(marker[1]) if marker else None),
        )
        already_seen = saved_path in self._seen_photograph_paths
        if not already_seen:
            self._seen_photograph_paths.append(saved_path)
            if is_visual_caller(self._llm, MINECRAFT_PROFILE):
                data_url = f"data:{mime_type};base64,{base64.b64encode(raw_bytes).decode('ascii')}"
                self._transient_images.add(
                    [get_image_store().put(self._shrink_picture_for_model(data_url))],
                    source="maicraft:photograph",
                )
        return photo_id, (None if already_seen else loaded)

    async def _format_photograph_addon(self, run: GoalRun) -> str:
        """在后台 ``photograph`` 完工唤醒时补充可发群 ``photo_id`` 提示与非视觉模型的画面简述。"""
        photo_id, fresh_loaded = self._absorb_photograph_sync(run)
        parts: List[str] = []
        if fresh_loaded is not None and not is_visual_caller(self._llm, MINECRAFT_PROFILE):
            raw_bytes, mime_type = fresh_loaded
            try:
                desc = await self._picture_reader.read(
                    raw_bytes,
                    mime_type=mime_type,
                    question="这是刚用游戏拍照能力拍下的干净截图，请简明描述画面主体、构图是否端正以及清晰度，方便决定要不要发给群友。",
                )
            except Exception as exc:  # noqa: BLE001
                self._logger.warning(f"视觉模型描述 photograph 截图失败（忽略）: {exc}")
                desc = ""
            if desc:
                parts.append(f"[照片自检画面] {desc}")
        if photo_id:
            parts.append(
                f"[可发群照片 {photo_id}] 已缓存这张干净截图（{_PHOTO_TTL_MINUTES} 分钟有效）；先看清刚拍出的画面，"
                f'构图满意且想分享给副屏 QQ 群时，可带 photo_id="{photo_id}"。{self._photo_hint(photo_id)}'
            )
        return "\n".join(parts)

    async def _call_maicraft_result(self, name: str, arguments: Dict[str, Any]) -> Optional[ToolExecutionResult]:
        """宿主自己调 MaiCraft 的原始工具结果（含图片内容块）；Mod 没连上返回 ``None``。

        要图片的调用方走这里，只要文字回复的经 :meth:`_call_maicraft`；两条通道共用
        这一处 ``provider.invoke``，都不进模型的工具记录。
        """
        provider = self._mcp_provider
        if provider is None:
            return None
        return await provider.invoke(
            ToolInvocation(tool_name=name, arguments=arguments, source="minecraft-host", invoking_agent="minecraft")
        )

    async def _call_maicraft(self, name: str, arguments: Dict[str, Any]) -> MaicraftReply:
        """宿主自己读 MaiCraft（目标跟踪、看一眼）：直接经私有 provider，不进模型的工具记录。"""
        result = await self._call_maicraft_result(name, arguments)
        if result is None:
            return MaicraftReply(ok=False, error_code="not_connected", error_message="游戏连接还没就绪")
        return reply_of(result)

    async def _take_problem_feedback_snapshot(self, feedback_id: int, created_at_ms: int) -> Optional[bytes]:
        """问题反馈落库后取一张她眼前的整幅画面（回调签名由记录服务规定，两个参数都由服务传入）。

        经宿主内部通道调 ``observe(what="picture")``（``with_menu`` 连同开着的界面
        一起拍、``unlabeled`` 图上不标编号）；Mod 没连上、回错误、没带图都返回
        ``None``——截图失败只是这条记录没有画面，不影响记录本身。不占模型"看画面"
        的额度，不进模型历史、晒图缓存与工具回执缓冲。
        """
        del feedback_id, created_at_ms
        async with self._picture_capture_lock:
            result = await self._call_maicraft_result(
                OBSERVE, {"what": "picture", "with_menu": True, "unlabeled": True}
            )
        if result is None or not result.success:
            return None
        images = picture_images(result)
        if not images:
            return None
        return images[0][0]

    def _attach_site_map(self, details: Any, source: str) -> None:
        """勘查与相机共用请求尾部，保留格子原文。非视觉模型也能核实位置和确认范围。"""
        grid = details.get("site_map") if isinstance(details, dict) else None
        if not isinstance(grid, dict) or not is_visual_caller(self._llm, MINECRAFT_PROFILE):
            return
        try:
            url = self._shrink_picture_for_model(render_site_map(grid))
            self._transient_images.add(
                [get_image_store().put(url)],
                source="选址地图",
                note=f"{source}，北朝上，黑点是你，紫框是计划，红色叹号是冲突。拆改对象与坐标按文字清单核对。",
            )
        except (KeyError, IndexError, TypeError, ValueError, OSError, AttributeError, OverflowError) as exc:
            self._logger.warning(f"{source}选址地图绘制失败，保留文字勘查结果：{exc}", exc=True)

    def _shrink_picture_for_model(self, url: str) -> str:
        """发给模型前把画面缩到配置的最宽像素（``picture.max_width``）；缩小失败回退原图。

        挂图这条路的既有原则是失败方向是少做一步、绝不打断行动循环：画面数据
        坏了等缩不动时用原图，只记日志。
        """
        try:
            return shrink_picture(url, self._picture_max_width)
        except Exception as exc:  # noqa: BLE001 - 缩图失败改用原图，不阻断挂图路径
            self._logger.warning(f"画面缩到最宽 {self._picture_max_width}px 失败，改用原图: {exc}", exc=True)
            return url

    async def _attach_step_picture(self) -> None:
        """行动步画面：每个行动步推理请求前自动拍一张当前视角，缩到配置最宽后挂进易逝图。

        与模型主动看画面（observe 的 picture 视图）分开：走宿主内部通道，不占看画面
        额度、不进模型工具记录。门控（开关、模型能看图）任一不满足直接返回，失败方向
        是少拍一张。重挂的最近帧是已缩过的图，不再缩一次。尾注 JSON 里的画面尺寸与
        编号坐标仍是 Mod 上报的原始像素，与缩后的图比例一致，不跟着改。Mod 侧限制
        （同时一张、至少隔 1 秒）导致拍不成时重挂最近拍成的一张并注明可能过时；
        任何异常只记日志，绝不打断行动循环。
        """
        if not self._step_picture_enabled or not is_visual_caller(self._llm, MINECRAFT_PROFILE):
            return
        try:
            now = self._clock()
            skip_reason = self._step_picture_budget.skip_reason()
            if not skip_reason and self._picture_capture_lock.locked():
                skip_reason = "concurrent"
            if skip_reason:
                self._step_picture_budget.note_skip(skip_reason)
                self._attach_cached_step_frame(skip_reason, now)
                return
            self._step_picture_budget.note_attempt()
            async with self._picture_capture_lock:
                result = await self._call_maicraft_result(OBSERVE, {"what": "picture"})
            reply = reply_of(result) if result is not None else None
            urls = extract_image_data_urls(result) if result is not None else []
            shot_ok = result is not None and result.success and reply is not None and reply.ok and bool(urls)
            if shot_ok:
                # 存缩过的图：重挂最近帧时直接用，不必每次重缩
                url = self._shrink_picture_for_model(urls[0])
                note = "宿主每个行动步自动拍的当前视角画面：" + json_text(reply.raw)
                captured_at = self._clock()
                self._last_step_frame = (url, note, captured_at)
                self._step_picture_budget.note_success()
                self._transient_images.add([get_image_store().put(url)], source="行动步画面", note=note)
            else:
                busy = is_picture_busy_error(reply)
                self._step_picture_budget.note_failure(busy=busy)
                self._logger.debug(f"行动步画面这次没拍成（busy={busy}），重挂最近拍成的一张（若有）")
                self._attach_cached_step_frame("busy" if busy else "failed", self._clock())
                return
        except Exception as exc:  # noqa: BLE001 - 挂图失败绝不打断行动循环
            self._step_picture_budget.note_failure(busy=False)
            self._logger.warning(f"行动步画面挂载失败（忽略，不影响本步推理）: {exc}", exc=True)

    def _attach_stashed_photo_preview(self) -> None:
        """缓存池待分享照片预览：用途未定的最新一张干净截图每个请求重挂进易逝图。

        发群配文在调用 ``maigo_post_to_group`` 那一步才写，距拍照可能已隔数轮，拍照回执
        附过的图早已用完即弃。这里把"已 stash、用途未定（note_id 为空）"的最新一张每次
        请求重新挂上，写配文时看得见图；照片绑定用途（发群 share_photo 或回便条）后
        不再挂，过期按缓存池 TTL 自然淘汰。缩图按 photo_id 缓存，重挂不重复缩放。
        失败方向是少看一张图，任何异常只记日志，绝不打断行动循环。
        """
        if self._photo_buffer is None or not is_visual_caller(self._llm, MINECRAFT_PROFILE):
            return
        try:
            recent = self._photo_buffer.list_recent()
            # 缩图缓存只留当前池内仍存在的编号：照片被淘汰/清池后旧缓存跟着丢，长跑不积 data URL
            live_ids = {str(item.get("photo_id") or "") for item in recent}
            for stale_id in [pid for pid in self._photo_preview_refs if pid not in live_ids]:
                self._photo_preview_refs.pop(stale_id, None)
            target = next((item for item in recent if item.get("note_id") is None), None)
            if target is None:
                return
            photo = self._photo_buffer.get(str(target.get("photo_id") or ""))
            if photo is None:
                return
            url = self._photo_preview_refs.get(photo.photo_id)
            if url is None:
                data_url = f"data:{photo.mime_type};base64,{base64.b64encode(photo.image_bytes).decode('ascii')}"
                url = self._shrink_picture_for_model(data_url)
                self._photo_preview_refs[photo.photo_id] = url
            note = (
                f"缓存池里用途未定的待分享照片 {photo.photo_id}（{photo.summary or '无描述'}）："
                "本条消息最后一张图就是它，发群配文前以这张画面为准。"
            )
            self._transient_images.add([get_image_store().put(url)], source="缓存池照片", note=note)
        except Exception as exc:  # noqa: BLE001 - 预览挂载失败绝不打断行动循环
            self._logger.warning(f"待分享照片预览挂载失败（忽略）: {exc}", exc=True)

    def _attach_cached_step_frame(self, reason: str, now: float) -> None:
        """复用最近拍成的自动画面；标注真实年龄与没重拍的原因，太旧则不再挂载。"""
        if self._last_step_frame is None:
            self._logger.debug("行动步画面没有最近拍成帧，本步不附图")
            return
        url, _, captured_at = self._last_step_frame
        age_s = max(0.0, now - captured_at)
        if self._step_picture_max_stale_age_ms > 0 and age_s * 1000 > self._step_picture_max_stale_age_ms:
            self._step_picture_budget.note_skip("stale")
            self._logger.debug(f"最近行动步画面已过期（{age_s:.1f}s），本步不附图")
            return
        if reason == "interval":
            prefix = f"距上次自动拍图不到 {self._step_picture_budget.min_interval_s:.1f} 秒，这次没能重拍；"
        elif reason == "busy":
            prefix = "上一张自动拍图遇到相机忙或限频，这次没能重拍；"
        elif reason == "failures":
            prefix = "自动拍图连续失败已达上限，这次没能重拍；"
        elif reason == "concurrent":
            prefix = "另一路拍图正在进行，这次没能重拍；"
        else:
            prefix = "这次没能重拍；"
        note = f"{prefix}这是最近拍成的一张画面（约 {int(round(age_s))} 秒前），内容可能已过时。"
        self._transient_images.add([get_image_store().put(url)], source="行动步画面", note=note)

    def _sync_todo_from_maigo_note(self, observation: Dict[str, Any], *, correcting: bool) -> None:
        """按便条编号同步办理结果和明确更正后的剩余工作。"""
        try:
            signal_id = int(observation.get("signal_id") or 0)
        except (TypeError, ValueError) as exc:
            self._logger.warning(f"便条回执编号异常，未同步待办：{exc}")
            return
        status = str(observation.get("status") or "").strip().lower()
        if correcting and status == "accepted":
            if observation.get("idempotent"):
                return
            correction = str(observation.get("result") or "").removeprefix("更正：").strip()
            if self._mc_state.sync_note_status(signal_id, "correct", correction):
                self._chat_gate.correct_note(signal_id, correction)
            return
        self._mc_state.sync_note_status(signal_id, status)

    def _note_tool_receipt(self, name: str, arguments: Dict[str, Any], observation: Dict[str, Any]) -> None:
        """把一次工具执行记进最近回执缓冲（问题反馈证据用）；缓冲有界，超出挤掉最旧的。"""
        self._recent_tool_receipts.append(
            {"tool": name, "arguments": dict(arguments), "result": dict(observation), "at_ms": self._wall_clock_ms()}
        )

    def _problem_feedback_task_context(self) -> Optional[tuple[str, Optional[str]]]:
        """问题反馈证据里的任务原话与任务号；没有任务原话（指令列表为空）时返回 ``None``，这一类证据不带。

        任务号是最近一条任务指令所带的委派任务号；没有（自主领航、非委派指令）则为 ``None``。
        """
        if not self._task_instructions:
            return None
        return self._task_instructions[-1].strip(), self._last_task_instruction_task_id

    async def _observe_self_state(self) -> Optional[Mapping[str, Any]]:
        """调 Mod ``observe(what="self")`` 取自身状态（复用宿主读取通道）；读不到返回 None。"""
        save_id = self._world.save_fields()[0]
        reply = await self._call_maicraft(OBSERVE, {"what": "self"})
        if reply.ok and isinstance(reply.data, Mapping) and save_id == self._world.save_fields()[0]:
            self._note_inventory_readings(reply.data)
            await self._publish_self_observation(reply.data)
            return reply.data
        return None

    async def _publish_self_observation(self, data: Mapping[str, Any]) -> None:
        """把一次自身读数的背包与主手落成只落库证据；无总线、非直播中或没有读数时不发。

        事件只给下播核验“当前持有”用，不唤醒主播、不进对话时间线。背包条目补上显示名，
        核对声明里的中文物品名时不至于只剩英文 ID 对不上。事件由场次盖章拦截器归属当前场次。
        """
        if self._event_bus is None or not self._live_active:
            return
        raw_inventory = data.get("inventory")
        inventory: List[Dict[str, Any]] = []
        if isinstance(raw_inventory, list):
            for entry in raw_inventory:
                if not isinstance(entry, Mapping):
                    continue
                item = str(entry.get("item") or entry.get("id") or "").strip()
                count = entry.get("count")
                if not item or isinstance(count, bool) or not isinstance(count, int) or count <= 0:
                    continue
                inventory.append({"item": item, "name": item_name(item), "count": count})
        held_raw = data.get("held") or data.get("mainhand") or ""
        held = str(held_raw).strip() if isinstance(held_raw, str) else ""
        if not inventory and not held:
            return
        now_ms_value = self._wall_clock_ms()
        signature = (tuple((str(item["item"]), int(item["count"])) for item in inventory), held)
        if self._last_self_observation == signature and now_ms_value - self._last_self_observation_at_ms < 2_000:
            return
        save_id, save_name = self._world.save_fields()
        payload = GameSelfObservedPayload(
            game="minecraft",
            inventory=inventory,
            held=held,
            save_id=save_id,
            save_name=save_name,
            timestamp_ms=now_ms_value,
        )
        self._last_self_observation = signature
        self._last_self_observation_at_ms = now_ms_value
        await self.emit_event(CoreEvents.GAME_SELF_OBSERVED, payload)

    def _mod_version(self) -> str:
        """游戏 Mod（MaiCraft）侧的版本标识：握手应答里对方自报的版本；连接没就绪时为空串。"""
        provider = self._mcp_provider
        version = getattr(provider, "server_version", "") if provider is not None else ""
        return str(version or "")

    async def _record_problem_feedback(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """``minecraft_problem_feedback`` 的记录入口：采集证据、带上场次与存档，交记录服务落库。

        服务抛出的 ``ValueError``（参数不合法）原样上抛给工具层兜；其余异常同样上抛，
        由工具层统一回"没记上"。
        """
        assert self._problem_feedback_service is not None  # 处理器按服务在册注入
        assert self._problem_feedback_collector is not None
        # 代码版本首次解析要起 git 子进程：先在线程里把它算好（结果进程内缓存），不在事件循环线程里跑；
        # 取不到版本标识只少一份 environment 证据，不挡这次记录
        try:
            await asyncio.to_thread(current_code_version)
        except Exception as exc:  # noqa: BLE001 - 版本标识失败不弄丢她记的内容
            self._logger.warning("读取代码版本失败，environment 证据将缺失", exc=exc)
        save = self._world.game_save()
        feedback_id = await self._problem_feedback_service.record(
            kind=str(args.get("kind") or ""),
            intent=str(args.get("intent") or ""),
            observed=str(args.get("observed") or ""),
            evidence=await self._problem_feedback_collector.collect(),
            live_session_id=self._current_session_id,
            save_id=save.id if save is not None else "",
            save_name=save.name if save is not None else "",
            snapshot_taker=self._take_problem_feedback_snapshot,
        )
        return {"recorded": True, "feedback_id": feedback_id}

    def _finish_goal(self, run: GoalRun, arguments: Optional[Dict[str, Any]] = None) -> bool:
        """直接回包、目标查询、事件和按键核实共用一次结算。"""
        if not self._work.claim_finished(run):
            return False
        self._goals.untrack(run.goal_id)
        self._note_gift_ack_from_run(run)
        tracked_mutating = run.goal_id in self._known_places_mutating_goals
        self._known_places_mutating_goals.discard(run.goal_id)
        # 远行结束（包括走到半途失败）以后，同维度内的当前基地和设施距离也会变化。
        if self._known_places_cache.get("bases") and _ability_short_name(run.ability) in {
            "travel",
            "suicide",
            "sequence",
        }:
            self._mark_known_places_dirty()
        if run.result_status == "done" and (tracked_mutating or _mutates_known_places(run.ability, arguments)):
            self._mark_known_places_dirty()
        if arguments is not None and run.ability == REMEMBER and run.result_status == "done":
            change = place_change_of(arguments)
            if change is not None:
                self._queue_place_mark(change)
        # 角色可能已经走远，不能让上一件事的坐标成为下一件的站桩基线。
        self._last_self_coords = None
        if arguments is not None:
            self._goal_records.remember_finished(run)
            self._goal_records.register_and_settle(run)
        else:
            self._goal_records.settle_finished(run)
        self._solo_pacing.note_goal_finished(run.goal_id, run.ability, run.purpose, run.result_status)
        # 直接回执和后台结束共用一次结算，不因事件与查询同时到达而发两张图。
        self._attach_site_map((run.result or {}).get("details"), f"目标 {run.goal_id} 施工勘查")
        self._mining_facts.absorb_goal_result(self._mining_world_key(), run.result)
        owner = self._wait_owner(run)
        self._furnace_waits.absorb(run, work=owner)
        self._wait_progress.absorb_timer(run, arguments, work=owner)
        return True

    def _absorb_reply(
        self,
        name: str,
        arguments: Dict[str, Any],
        observation: Dict[str, Any],
        *,
        skip_chat_length_note: bool = False,
    ) -> None:
        """从 observe / execute / goal 的回复里同步坐标基线与目标运行：没结束的开始跟踪，状态变化记下，结束的收起。"""
        is_commentary = name == "framework_commentary"
        if name == OBSERVE and arguments.get("what", "scene") == "scene" and observation.get("ok") is not True:
            self._chat_gate.clear_roster()
        if observation.get("ok") is not True and not (is_commentary and observation.get("accepted") is True):
            return
        self._note_gift_acknowledgement(name, arguments, observation)
        self._record_tool_evidence(name, arguments, observation)
        if is_commentary and observation.get("accepted") is True and observation.get("spoken", True) is not False:
            self._outspoken_claims.record_spoken(
                str(arguments.get("summary") or ""),
                at_ms=self._wall_clock_ms(),
                correction=bool(arguments.get("correction")),
            )
        # 副屏便条结单/暂缓/撤回后，同步把待办里带同一编号的事项标完成或移出，避免便条已结而待办仍挂着
        if name == "maigo_update_note":
            self._sync_todo_from_maigo_note(
                observation, correcting=str(arguments.get("status") or "").strip().lower() == "correct"
            )
        data = observation.get("data") if isinstance(observation.get("data"), dict) else {}
        if name == OBSERVE and arguments.get("what") == "self":
            self._mining_facts.absorb_self(self._mining_world_key(data), data)
            self._check_base_changes(data)
            self._note_inventory_readings(data)
            coords = self_coords(data)
            if coords is not None:
                self._last_self_coords = coords
                self._solo_pacing.note_position(coords)
            pos = self_position(MaicraftReply(ok=True, data=data))
            if pos is not None:
                self._last_position = (pos, self._clock())
            pos_raw = data.get("position") if isinstance(data.get("position"), dict) else {}
            dim = str(pos_raw.get("dimension") or "").strip()
            if dim:
                if self._last_dimension:
                    if short_dimension_name(dim) != short_dimension_name(self._last_dimension):
                        # 角色跨维度切换（如主世界 <-> 下界）：失效旧缓存并标记下一步按新维度重排 known_places
                        self._mark_known_places_dirty()
                elif self._in_lead_mode:
                    # 首次认出当前或新切换存档的维度（"" -> dim）：不作废原始地点缓存，仅标记按新维度刷新 known_places
                    self._known_places_dirty = True
                self._last_dimension = dim
            return
        if name == OBSERVE and arguments.get("what", "scene") == "scene":
            # 拆分真实身边玩家名单（喂给游戏公屏门控降级判定 [游戏公屏·身边]）与全服在线名单（喂给外部脱敏）；
            # 并提取视野内在线玩家 UUID，供游戏主控态拉取权威承诺表
            scene_reply = MaicraftReply(ok=True, data=data)
            self._nearby_players = visible_nearby_player_names(scene_reply)
            self._online_players = online_player_names(scene_reply)
            self._sync_nearby_player_uuids(data)
            self._chat_gate.record_roster(self._nearby_players, self._online_players, self._player_aliases_by_name)
            return

        if name not in (EXECUTE, GOAL):
            return
        if name == EXECUTE and not skip_chat_length_note:
            # 已被宿主自动按句界拆发的调用不再重复追加普通超长提醒
            raw_notes = observation.get("notes")
            already_split = isinstance(raw_notes, list) and any(
                isinstance(item, str) and _PUBLIC_CHAT_SPLIT_NOTE_MARKER in item for item in raw_notes
            )
            if not already_split:
                # 普通游戏公屏单条超过 45 字时附温和非阻断轻提醒（不拦截、不报错，兼容直接 chat 与 sequence 内嵌 chat）
                length_note = _public_chat_length_note(arguments)
                if length_note:
                    _append_observation_note(observation, length_note)
        if name == GOAL and arguments.get("operation") == "list":
            # 列表只是摘要。跟踪中的变化已按编号取回完整事实。
            return
        run = goal_run_of(data)
        if run is None:
            # 某些瞬发档案写入（如带 save_archive 的 design 同步返回无 goal_id 回执）也须失效设施短目录缓存
            if name == EXECUTE:
                goal_arg = arguments.get("goal") if isinstance(arguments.get("goal"), Mapping) else {}
                if _mutates_known_places(str(goal_arg.get("ability") or ""), arguments):
                    self._mark_known_places_dirty()
            return
        if run.data.get("play_id") and run.data["play_id"] != self._work.play:
            return
        if run.finished:
            if not self._work.belongs(run.goal_id, include_interaction=True):
                self._goals.untrack(run.goal_id)
                self._goal_records.forget(run.goal_id)
                self._goal_records.update_task_records(run)
                return
            if not self._finish_goal(run, arguments if name == EXECUTE else None):
                return
            self._queue_self_chats_from_reply(run)
            photo_id, _ = self._absorb_photograph_sync(run)
            if photo_id:
                _append_observation_note(
                    observation,
                    f'这张干净截图已缓存为 {photo_id}（{_PHOTO_TTL_MINUTES} 分钟有效）；构图满意可带 photo_id="{photo_id}"。{self._photo_hint(photo_id)}',
                )
        if name == EXECUTE:
            run_ability_short = _ability_short_name(run.ability)
            if run_ability_short == "chat" or (
                run_ability_short == "sequence" and bool(_extract_public_chat_messages_from_goal(arguments.get("goal")))
            ):
                # 角色发游戏内 chat（含 sequence 内嵌公屏 chat）时把目标玩家或刚回应的对话人记入近 2 分钟互动同伴窗
                self._note_chat_partner_from_execute(arguments)
            if run.finished:
                repeat_notice = self._repeat_failures.on_goal_finished(run, arguments)
                if repeat_notice:
                    _append_observation_note(observation, repeat_notice)
                misuse_hint = use_air_misuse_hint(run)
                if misuse_hint:
                    _append_observation_note(observation, misuse_hint)
                return
            self._repeat_failures.note_arguments(run.goal_id, arguments)
            if _mutates_known_places(run.ability, arguments):
                # 后台异步执行且成功后可能改写建筑/机器档案的目标记下编号，完工时失效设施短目录缓存
                self._known_places_mutating_goals.add(run.goal_id)
            # 切磋下令时记下点名的对手：旧版 Mod 的结果不带对手，收手时按这个名字给存储记一笔互动
            self._spar_opponents.note(run.goal_id, arguments)
            self._track_goal(run)
            return
        if run.finished:
            return
        if not self._goals.tracking(run.goal_id) and arguments.get("operation") == "resume":
            # 重启或重进世界后恢复的目标：模型明确解除暂停，从此由宿主跟踪。
            self._track_goal(run)
            return
        if self._goals.tracking(run.goal_id):
            self._goal_records.note(run)
            self._goal_records.update_task_records(run)

    def _settle_gift_ack_text(self, text: str) -> None:
        if not self._social_gifts.has_pending():
            return
        cleared = self._social_gifts.acknowledge(text)
        if cleared:
            self._logger.info(f"送礼义务已得到语义回应并结清（{len(cleared)} 份）")

    def _note_gift_acknowledgement(self, name: str, arguments: Dict[str, Any], observation: Mapping[str, Any]) -> None:
        """主控口播只有实际播出（TTS 完播或未走 TTS 的已发声回执）才结清送礼义务。"""
        if not self._social_gifts.has_pending():
            return
        if name == "framework_commentary":
            if observation.get("spoken") is not True:
                return
            summary = str(arguments.get("summary") or "").strip()
            if not summary:
                return
            utterance_id = str(observation.get("utterance_id") or "").strip()
            if observation.get("delivery_pending") and utterance_id:
                status = self._tts_utterance_results.get(utterance_id)
                if status == "finished":
                    self._settle_gift_ack_text(summary)
                elif status in ("failed", "dropped"):
                    self._logger.info("送礼口播未实际播出，保留送礼义务")
                else:
                    # 先登记，等 tts.utterance.finished 到达后再结清；failed/dropped 则义务继续保留
                    self._pending_gift_ack_by_utterance[utterance_id] = summary
                    self._logger.info(f"送礼口播已派发，等待 TTS 完播确认：{utterance_id}")
                return
            self._settle_gift_ack_text(summary)

    def _note_gift_ack_from_run(self, run: GoalRun) -> None:
        """目标终态确认后才按实际提交结果结清送礼义务，受理态不提前结清。"""
        if not run.finished or run.result_status != "done" or not self._social_gifts.has_pending():
            return
        ability = _ability_short_name(run.ability)
        result = run.result if isinstance(run.result, Mapping) else {}
        details = result.get("details") if isinstance(result.get("details"), Mapping) else {}
        if ability == "chat":
            message = str(details.get("message") or "").strip()
            if details.get("submitted") is True and "to" not in details and message and not message.startswith("/"):
                self._settle_gift_ack_text(message)
            return
        if ability == "sequence":
            for message in _extract_sequence_self_chats(run):
                self._settle_gift_ack_text(message)
            return
        if ability == "body_language":
            done_text = str(details.get("done") or "")
            target = str(details.get("to") or "").strip()
            if not target or not done_text or details.get("skipped"):
                return
            if not any(word in done_text for word in ("点头", "挥手", "鞠躬")):
                return
            cleared = self._social_gifts.acknowledge_gesture(target)
            if cleared:
                self._logger.info(f"动作回应已确认对 {target} 完成，结清送礼义务（{len(cleared)} 份）")

    def _record_tool_evidence(self, name: str, arguments: Dict[str, Any], observation: Dict[str, Any]) -> None:
        """把成功回执里的结果摘要收进近期证据池，供解说提交前核对与已播事实纠偏。"""
        data = observation.get("data") if isinstance(observation.get("data"), dict) else {}
        texts: List[str] = []
        if name == OBSERVE and arguments.get("what") == "self" and data:
            inventory = data.get("inventory") if isinstance(data.get("inventory"), list) else []
            held = str(data.get("held") or data.get("mainhand") or "")
            texts.append(format_self_observation(inventory=inventory, mainhand=held))
        else:
            for source in (data, observation):
                for key in ("summary", "message"):
                    value = source.get(key)
                    if isinstance(value, str) and value.strip():
                        texts.append(value.strip())
                nested = source.get("result") if isinstance(source.get("result"), dict) else None
                if nested is not None:
                    summary = nested.get("summary")
                    if isinstance(summary, str) and summary.strip():
                        texts.append(summary.strip())
        if name == EXECUTE:
            goal = arguments.get("goal") if isinstance(arguments.get("goal"), Mapping) else {}
            ability = str(goal.get("ability") or "").strip()
            purpose = str(goal.get("purpose") or "").strip()
            if ability and purpose and not texts:
                texts.append(f"{ability}：{purpose}")
        if texts:
            self._note_evidence(" ".join(dict.fromkeys(texts)))

    def _note_evidence(self, text: str) -> None:
        """记录一条新回执并检查是否推翻已播出口的重要事实；只提醒一次。"""
        cleaned = str(text or "").strip()
        if not cleaned:
            return
        self._recent_evidence.append(cleaned[:800])
        for notice in self._outspoken_claims.scan_evidence([cleaned], now_ms=self._wall_clock_ms()):
            self._logger.info("已播事实被新回执推翻，提醒自然更正一次")
            self._inject_wakeup_message(notice)

    def _call_is_read_only(self, name: str, arguments: Dict[str, Any]) -> bool:
        """这次调用只读取信息、不推进任务（纯读轮判定用）。

        看现场、查资料、读回已移出的历史原文天然只读；minecraft_skill 仅 read/list 算只读
        （upsert/patch/remove 属于写入沉淀，不算纯读）；goal 只有在查在跟踪的在跑目标时
        才算读——带 ``path`` 读证据、回答提问、暂停取消都是在做事，不算读。
        """
        if name in _READ_ONLY_TOOL_NAMES:
            return True
        if name == "minecraft_skill":
            action = str(arguments.get("action") or "read").strip().lower()
            return action in ("read", "list")
        if name == GOAL:
            return self._polls_running_goal(name, arguments)
        return False

    def _polls_running_goal(self, name: str, arguments: Dict[str, Any]) -> bool:
        """这次调用只是在查询还在跑的目标（没提问、没被暂停），不算推进。

        带 ``path`` 的 get 读的是结束了的目标里折起来的证据，不是在等进展：结束的目标本来就已移出跟踪名单，
        这里再明说一次，不靠名单碰巧对得上——宿主还没收到结束事件时，模型照着结果去读证据也不会被并入等待。
        """
        if name != GOAL or arguments.get("operation") not in _GOAL_POLLING_OPERATIONS:
            return False
        if arguments.get("path"):
            return False
        tracked = self._goals.tracked_ids()
        if not tracked or self._goal_records.actionable_goal_ids():
            return False
        goal_id = arguments.get("goal_id")
        return arguments.get("operation") == "list" or goal_id in tracked

    # ==================================================================
