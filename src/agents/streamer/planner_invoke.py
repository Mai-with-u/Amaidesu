"""回复调用族：ReAct 循环内 reply 工具与注册表工具的执行。

从 planner.py 拆出的回复调用簇（ReplyInvoker）：streamer_reply 的退回规则
（点名复提、游戏公屏先回字、嘴部核对）、registry 工具调用与观察回灌、本轮游戏
公屏已回结算。Provider 束沿用 PlannerEnv 原对象传入；工具表构建、玩家条目存储
与回复目标解析由 Planner 接线注入，方法逻辑与拆分前逐字一致。
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from src.agents.streamer import canonical
from src.agents.streamer.delegation_workbench import DelegationWorkbench, observation_data
from src.agents.streamer.game_timeline import GameTimeline, mark_answered
from src.agents.streamer.memory.render import render_archive_number
from src.agents.streamer.plan import ReplyRoundAttachment
from src.agents.streamer.planner_render import Intent, render_observation
from src.agents.streamer.planner_types import PLANNER_PROFILE, RoundContext, RoundOutcome
from src.agents.streamer.thinking_stream import ThinkingStreamContext
from src.agents.streamer.timeline import PlayerNote
from src.modules.agents.control import SuggestAttachment
from src.modules.context import TransientImages, absorb_result_images
from src.modules.logging import get_logger
from src.modules.utils.time_utils import now_ms
from src.modules.tools.models import ToolCallAttachment, ToolInvocation

if TYPE_CHECKING:
    from src.agents.streamer.planner import PlannerEnv


#: 主播直发游戏公屏文字的工具全名：游戏公屏发言只有经它真实发送成功才算在游戏内已回
GAME_CHAT_SEND_TOOL_NAME: str = "minecraft_chat_send"
#: 游戏主控态下向主控游戏转达观众建议的工具全名（调用时随宿主 attachment 透传本回合观众原话）
FRAMEWORK_SUGGEST_TOOL_NAME: str = "framework_suggest"
#: canonical 观众弹幕行尾的消息 ID 标签（透传给游戏侧原话时剥离内部 ID 噪声，保留昵称、坐标与物品名）
_ID_TAG_TAIL_RE = re.compile(r"\s*\[id:[^\]]+\]\s*$")

#: 付费事件消息类型（礼物/醒目留言/上舰）：本批含此类事件时直接判回应观众，避免无 message_id 回退错绑游戏同伴
_PAID_MESSAGE_TYPES: frozenset[str] = frozenset({"gift", "super_chat", "guard"})


def _has_paid_event(batch: Optional[Sequence[Any]]) -> bool:
    """判断本轮消息批是否包含付费事件（礼物/醒目留言/上舰）。"""
    return any(str(getattr(msg, "message_type", "") or "").strip() in _PAID_MESSAGE_TYPES for msg in (batch or ()))


def _answers_danmaku(target: Any, danmaku: Sequence[Tuple[str, str]]) -> bool:
    """这句的回应目标对不对得上本回合一条弹幕：编号相等，或那条弹幕原文等于、包含这段目标。

    编号按 Planner 照抄的几种写法归一（``[id:m1]`` / ``id:m1`` / ``m1`` 都算 m1）：提示词让它
    照着 ``[id:…]`` 抄，只比裸编号会把回弹幕的这句误记成在回应玩家。
    对不上的不算在回弹幕：她拿游戏公屏上玩家的原话当回应目标时，这句在回玩家，不能因为本回合恰好也有
    弹幕就丢掉回应玩家，否则对他的承诺就平白落空。对不上时也不兜底到最后一条弹幕。
    """
    if not isinstance(target, str) or not target:
        return False
    message = canonical.normalize_message_id(target)
    return any(message == message_id or (text and target in text) for message_id, text in danmaku)


def _repeated_memory_error(number: str) -> str:
    """本场已提过的旧事被主动点名时退回给 Planner 的理由。"""
    return (
        f"{number} 这件事本场已经提过（记忆摘要里标着（本场已提过）），这句先不说：同一件旧事一场提一次就够，"
        "再提观众听着就是车轱辘话。换个话题再调用 streamer_reply，或者这一轮不说。"
        "观众或玩家问起这件事时照常点名：回观众时 target 指向那条弹幕，回玩家时 to_player 写他。"
        "这一窗只退这一次：再点名这一条会照常说出去。"
    )


def _mouth_contradicted_error(reason: str) -> str:
    """构思期间现场已变且嘴已先回应、原台词与最新情况矛盾时退回给 Planner 重想一步的理由。"""
    return (
        f"刚才构思这句台词期间游戏现场已变化且嘴已经先回应（{reason}），这句原话已过时未播出。"
        "请结合返回字段里的最新现场决定：还有新的话要补充就按新情况重新调用 streamer_reply，"
        "没有要补充的就直接结束本轮不说话。"
    )


def _viewer_message_in(target: Any, history: Sequence[Any]) -> bool:
    """回应目标是不是本场更早的一条观众消息（上一窗问的、这一窗才回）：编号对得上历史里观众发的那一行。

    游戏条目没有消息编号；只认观众发的（role 为 user），她自己的台词不算。
    """
    message_id = canonical.normalize_message_id(target) if isinstance(target, str) else ""
    if not message_id:
        return False
    for turn in history:
        role = getattr(getattr(turn, "role", ""), "value", getattr(turn, "role", ""))
        if role == "user" and str(getattr(turn, "message_id", "") or "") == message_id:
            return True
    return False


def _held_reply_words(args: Dict[str, Any]) -> Dict[str, str]:
    """被压住的那句话的原意（话题与指引），原样退回给 Planner 改。"""
    return {key: str(args.get(key) or "") for key in ("topic_summary", "reply_guidance")}


def _missing_game_chat_error(player_name: str) -> str:
    """回应游戏公屏玩家却尚未发游戏聊天时，退回口播的提示。"""
    return (
        f"玩家 {player_name} 是在游戏公屏说话，听不到直播口播，而本轮尚未成功调用 "
        f"{GAME_CHAT_SEND_TOOL_NAME} 在游戏里回字。这句口播先压住（原意在 held_reply）："
        f"若需要向对方回话，请先调用 {GAME_CHAT_SEND_TOOL_NAME} 把游戏内文字发进游戏公屏，再同一步或下一步调用 "
        "streamer_reply 完成直播口播；若判断只是无需回字的纯感叹，再次调用 streamer_reply 将直接放行出声。"
    )


class ReplyInvoker:
    """回复调用执行器：reply 收尾（含退回规则与嘴部核对）与注册表工具的统一调用。"""

    def __init__(
        self,
        *,
        llm_service: Any,
        tool_registry: Any,
        workbench: DelegationWorkbench,
        transient_images: TransientImages,
        max_steps: int,
        env: Optional[PlannerEnv],
        build_tool_list: Callable[[], List[Dict[str, Any]]],
        recent_notes_getter: Callable[[], Tuple[PlayerNote, ...]],
        recent_notes_setter: Callable[[Tuple[PlayerNote, ...]], None],
        resolve_use_memory: Callable[[Dict[str, Any], RoundContext], Awaitable[Tuple[str, List[str]]]],
        repeated_archive_id: Callable[[Dict[str, Any]], Optional[int]],
        reply_player_name: Callable[[Dict[str, Any], RoundContext], str],
        reply_player_identity: Callable[[str, str, RoundContext], Tuple[str, str]],
        answers_someone: Callable[[int, bool, str, RoundContext], bool],
        load_fresh_context: Callable[[int], Awaitable[Dict[str, Any]]],
    ) -> None:
        """装配回复调用所需的显式依赖；工具表构建、玩家条目与目标解析由 Planner 接线注入。"""
        self._llm_service = llm_service
        self._tool_registry = tool_registry
        self.workbench = workbench
        self._transient_images = transient_images
        self.max_steps = max_steps
        self._build_tool_list = build_tool_list
        self._clock: Callable[[], int] = env.clock if env else now_ms
        self._mouth_reconciler = env.mouth_reconciler if env else None
        self._get_recent_player_notes = recent_notes_getter
        self._set_recent_player_notes = recent_notes_setter
        self._resolve_use_memory = resolve_use_memory
        self._repeated_archive_id = repeated_archive_id
        self._reply_player_name = reply_player_name
        self._reply_player_identity = reply_player_identity
        self._answers_someone = answers_someone
        self._load_fresh_context = load_fresh_context
        self.logger = get_logger("Planner")

    @property
    def _recent_player_notes(self) -> Tuple[PlayerNote, ...]:
        """最近几分钟玩家找她的条目（存储在 Planner，此处经注入读写）。"""
        return self._get_recent_player_notes()

    @_recent_player_notes.setter
    def _recent_player_notes(self, value: Tuple[PlayerNote, ...]) -> None:
        self._set_recent_player_notes(value)

    async def _invoke_reply(
        self,
        args: Dict[str, Any],
        outcome: RoundOutcome,
        *,
        batch: Optional[List[Any]] = None,
        thinking: Optional[ThinkingStreamContext] = None,
        round_id: str = "",
        game_chat: Optional[List[str]] = None,
        speech_history: Optional[List[str]] = None,
        ctx: Optional[RoundContext] = None,
    ) -> tuple[str, RoundOutcome, bool]:
        """执行 reply 工具（经 ToolRegistry 统一调用）；成功时把产出并进 outcome 并返回 (观察, 更新后 outcome, replied=True)。

        统一调用路径：reply 与其他工具一样经 ``registry.invoke``（观测/停用/
        熔断复用既有机制，tool.result 事件照发）。本回合发言要点（thinking 回调/
        弹幕批/游戏聊天/状态事实块/她刚说过的台词）打包进 ``ReplyRoundAttachment``、
        随 ``ToolInvocation.attachment`` 传入——材料生命周期 = 调用生命周期，
        调用即弃，无跨轮残留。
        新颖自检（``is_novel`` 申报）在 reply 工具内部执行：打回以工具错误
        形态回到 ReAct 循环。
        """
        ctx = ctx or RoundContext()
        if self._tool_registry is None:
            return (
                json.dumps({"ok": False, "error": "reply 工具不可用（tool_registry 未注入）"}, ensure_ascii=False),
                replace(outcome, reply_failures=outcome.reply_failures + 1),
                False,
            )
        invoke_started_ms = now_ms()
        # 这句的回应目标对得上本回合一条弹幕（编号或原文）：对象是那位观众。即使本回合只有一位玩家在游戏公屏开口，
        # 也不记成在回应他——否则答应观众的事会被整理记到玩家头上。对不上的（拿游戏公屏原话当目标）照旧在回玩家
        answers_danmaku = _answers_danmaku(args.get("target"), ctx.danmaku)
        # 本批含付费事件（礼物/醒目留言/上舰）时直接判回应观众：付费礼物常无 message_id，
        # 绝不能因未命中弹幕编号而回退匹配游戏同伴名或绑定游戏玩家 UUID
        has_paid_event = ctx.has_paid_event or _has_paid_event(batch)
        # 回的是本场更早一窗的观众弹幕（上一窗问的、这一窗才回）同样是在回观众，不是在回游戏里的玩家
        answers_viewer = answers_danmaku or has_paid_event or _viewer_message_in(args.get("target"), ctx.history)
        answering_player = "" if answers_viewer else self._reply_player_name(args, ctx)
        sent_to_player = ctx.game_chat_sent or answering_player.casefold() in ctx.directed_chat_players
        # 本场已经提过的旧事又被点名、这句又不是在回人：先退回一次，让她换个话题。第 58 场 14 条旧事里
        # 8 条各提了两次，第二次全是冷场时主动点名的。每回合只退一次：退过还点名就照常说出去，免得一窗里
        # 接连被退、整窗哑掉；点名留着，这句照样记成提过、计进唠叨指标
        repeated = self._repeated_archive_id(args)
        if repeated is not None and not self._answers_someone(repeated, answers_viewer, answering_player, ctx):
            number = render_archive_number(repeated)
            if not ctx.memory_bounced:
                ctx.memory_bounced = True
                self.logger.info(f"{number} 本场已提过、没人问起，这句先退回")
                return (
                    json.dumps({"ok": False, "error": _repeated_memory_error(number)}, ensure_ascii=False),
                    replace(outcome, memory_repeat_bounces=outcome.memory_repeat_bounces + 1),
                    False,
                )
            self.logger.info(f"{number} 本回合已退回过一次，这句照常说（点名留着，照样记成提过）")
        # 回应对象是游戏公屏里开口且尚未回字的玩家，而本轮工具表有直发游戏公屏工具却还没成功发过文字时：
        # 在进入回复器渲染前先退回一次，让规划器先调用 minecraft_chat_send 把游戏内文字回出去再完成口播；
        # 同一轮仅拦截一次且要求还有剩余步数，若模型第二次仍直接调用 streamer_reply 则放行出声以免整窗静默。
        if (
            answering_player
            and self._has_unanswered_player_chat(answering_player, ctx)
            and self._has_round_tool(GAME_CHAT_SEND_TOOL_NAME, ctx)
            and not sent_to_player
            and not ctx.game_chat_bounced
            and outcome.steps < self.max_steps
        ):
            ctx.game_chat_bounced = True
            held = _held_reply_words(args)
            self.logger.info(f"回应游戏公屏玩家「{answering_player}」前尚未成功发送游戏聊天，先退回一次口播")
            return (
                json.dumps(
                    {
                        "ok": False,
                        "error": _missing_game_chat_error(answering_player),
                        "held_reply": held,
                    },
                    ensure_ascii=False,
                ),
                outcome,
                False,
            )
        try:
            remembered, memory_ids = await self._resolve_use_memory(args, ctx)
            attachment = ReplyRoundAttachment(
                # 思考流回调只在调用单上活一次，不经 LLM、模型不可伪造
                thinking_callback=thinking.callback_for("replier", 1) if thinking else None,
                # 点名的那条旧事（回复器档写法）：回复器只有它，没有编号与原话
                remembered=remembered,
                # 回复器要看到观众原话才能接上话
                round_batch=list(batch or []),
                # 游戏里有人搭话促发的一轮弹幕批是空的，原话同样交给回复器
                game_chat=list(game_chat or []),
                # 状态跃迁事实块：回复器的客观事实底稿（含本轮观察工具回执要点）
                state_facts=GameTimeline.compose_facts(ctx.facts_text, self.workbench.round_receipts),
                # 她本回合开始前说过的台词：回复器据此看见自己刚说过什么（None = 本回合无历史可查）
                speech_history=speech_history,
                # 最近几分钟玩家找她的条目：谁在游戏公屏说了什么、谁冲她扔了什么，台词照这个归到人头上
                game_people=list(self._recent_player_notes),
                # 回应对象：Planner 在 to_player 点名的玩家；没点名时，本回合唯一在游戏公屏开口、话题摘要里又提到的那位
                reply_to=answering_player,
                speech_mode=ctx.speech_mode,
                familiarity_by_message_id=dict(ctx.familiarity_by_msg_id),
            )
            result = await self._tool_registry.invoke(
                ToolInvocation(
                    tool_name="streamer_reply",
                    arguments=args,
                    source="planner-react",
                    round_id=round_id,
                    caller_profile=PLANNER_PROFILE,
                    attachment=attachment,
                    invoking_agent="streamer",
                )
            )
        except Exception as e:
            self.logger.warning(f"reply 工具执行异常: {e}", exc=True)
            return (
                json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False),
                replace(
                    outcome,
                    reply_duration_ms=outcome.reply_duration_ms + now_ms() - invoke_started_ms,
                    reply_failures=outcome.reply_failures + 1,
                ),
                False,
            )
        outcome = replace(outcome, reply_duration_ms=outcome.reply_duration_ms + now_ms() - invoke_started_ms)

        if not result.success:
            return (
                json.dumps({"ok": False, "error": result.error_message or "reply 失败"}, ensure_ascii=False),
                replace(outcome, reply_failures=outcome.reply_failures + 1),
                False,
            )

        payload = dict(result.structured_content) if isinstance(result.structured_content, dict) else {}
        raw_speech = str(payload.get("speech") or "").strip()
        checked_ms = self._clock()
        if raw_speech and self._mouth_reconciler is not None:
            # 出声前第一道关口：对照本轮开窗后嘴说出口的话及本场已欢迎名单，拦住重复欢迎、重复反应与相邻矛盾
            verdict = await self._mouth_reconciler(raw_speech, ctx.started_ms)
            if verdict.action == "duplicate":
                self.logger.info(f"Planner 台词已被嘴覆盖或属重复欢迎，本轮不再出声: {raw_speech!r}")
                return (
                    json.dumps({"ok": True, "speech_delivered": False, "covered_by_mouth": True}, ensure_ascii=False),
                    replace(outcome, replied=False, silent_reason="mouth_covered", mouth_checked_ms=checked_ms),
                    True,
                )
            if verdict.action == "contradicted":
                if not ctx.mouth_bounced and outcome.steps < self.max_steps:
                    ctx.mouth_bounced = True
                    fresh_ctx = await self._load_fresh_context(ctx.started_ms)
                    ctx.started_ms = checked_ms
                    self.logger.info(
                        f"Planner 台词与本回合嘴/新事件矛盾（{verdict.reason}），退回按新现场重想一步: {raw_speech!r}"
                    )
                    return (
                        json.dumps(
                            {
                                "ok": False,
                                "error": _mouth_contradicted_error(verdict.reason),
                                "superseded_speech": raw_speech,
                                **fresh_ctx,
                            },
                            ensure_ascii=False,
                        ),
                        outcome,
                        False,
                    )
                self.logger.info(f"Planner 台词与最新现场矛盾且本回合不再重想，静默作废: {raw_speech!r}")
                return (
                    json.dumps({"ok": False, "error": verdict.reason or "台词已过时"}, ensure_ascii=False),
                    replace(outcome, replied=False, silent_reason="mouth_superseded", mouth_checked_ms=checked_ms),
                    True,
                )
            if verdict.action == "trim":
                payload = {**payload, "speech": verdict.speech}

        emotion = payload.get("emotion") if isinstance(payload.get("emotion"), dict) else {}
        metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
        reply_to = args.get("target")
        raw_card_id = metadata.get("use_card_id", args.get("use_card_id"))
        parsed_card_id: Optional[int] = None
        if raw_card_id is not None and not isinstance(raw_card_id, bool):
            try:
                parsed_card_id = int(raw_card_id)
            except (TypeError, ValueError):
                parsed_card_id = None
        outcome = replace(
            outcome,
            replied=True,
            speech=payload.get("speech"),
            emotion=emotion.get("name"),
            emotion_intensity=emotion.get("intensity", 0.5),
            reply_payload=payload,
            target=metadata.get("target") or args.get("target"),
            topic_summary=str(args.get("topic_summary", "") or ""),
            reply_guidance=str(args.get("reply_guidance", "") or ""),
            topic_tag=str(args.get("topic_tag", "") or ""),
            reply_to=reply_to if isinstance(reply_to, str) and reply_to else None,
            memory_refs=memory_ids,
            # 落库的"回应哪位玩家"和交给回复器的回应对象同一口径：点了名的按他记，没点名时是本回合唯一开口的那位
            reply_player=self._reply_player_identity(str(args.get("to_player") or ""), answering_player, ctx),
            mouth_checked_ms=checked_ms,
            beat_done=bool(metadata.get("beat_done") or args.get("beat_done") is True),
            use_card_id=parsed_card_id,
        )
        # 口播送出且回应对象是游戏里的某位玩家时：仅当本轮已真实成功发送游戏公屏文字，才把他的游戏公屏发言标已接过；
        # 单独口播只消费投掷送礼等肢体动作，绝不把尚未在游戏聊天栏实际回字的游戏公屏话误标为已接过
        if answering_player:
            self._recent_player_notes = mark_answered(
                self._recent_player_notes,
                answering_player,
                include_chat=sent_to_player,
                include_actions=True,
            )
            ctx.player_notes = mark_answered(
                ctx.player_notes,
                answering_player,
                include_chat=sent_to_player,
                include_actions=True,
            )
            if sent_to_player:
                ctx.answered_chat_players.add(answering_player)
        # 话说出口了才记下这轮的打算；表达失败或被净化丢弃的不算，观众没听到
        self.workbench.note_intent(
            Intent(
                at_ms=now_ms(),
                topic_summary=outcome.topic_summary,
                reply_guidance=outcome.reply_guidance,
                topic_tag=outcome.topic_tag,
                speech=str(payload.get("speech") or ""),
            )
        )

        self.logger.info(f"Planner ReAct 收尾：reply 成功 (target={outcome.target!r}, steps={outcome.steps})")
        return json.dumps({"ok": True, "speech_delivered": True}, ensure_ascii=False), outcome, True

    async def _invoke_registry_tool(
        self,
        name: str,
        args: Dict[str, Any],
        round_id: str = "",
        source_dialogue: Optional[List[Dict[str, Any]]] = None,
        relay_without_input: bool = False,
        ctx: Optional[RoundContext] = None,
    ) -> str:
        """经 ToolRegistry 执行工具调用，返回观察 JSON 文本。

        委派型游戏的两个框架工具名（framework_delegate / framework_prompt）整体
        委托给"手头的事"工作台受理——状态迁移规则在其拦截规则表里，不在本循环。
        其余工具走本方法：视觉调用方且工具结果带图时，图经 absorb_result_images
        入库换句柄、登记到易逝图，下一步请求时挂在序列最后让模型看一次；
        观察文本里图位是占位说明。
        """
        if self._tool_registry is None:
            return json.dumps({"ok": False, "error": "tool_registry 未注入"}, ensure_ascii=False)
        if self.workbench.handles(name):
            return await self.workbench.handle(
                name,
                args,
                round_id=round_id,
                caller_profile=PLANNER_PROFILE,
                source_dialogue=source_dialogue,
                relay_without_input=relay_without_input,
                on_result=partial(absorb_result_images, self._transient_images, self._llm_service, PLANNER_PROFILE),
            )
        attachment: Optional[ToolCallAttachment] = None
        if name == FRAMEWORK_SUGGEST_TOOL_NAME and source_dialogue:
            # 游戏主控态下转达观众建议时，经宿主 attachment 附带本回合观众原话，保证精确坐标与物品名逐字送达且不污染工具 Schema
            suggest_lines = self._suggest_source_dialogue(source_dialogue)
            if suggest_lines:
                attachment = SuggestAttachment(source_dialogue=suggest_lines)
        try:
            result = await self._tool_registry.invoke(
                ToolInvocation(
                    tool_name=name,
                    arguments=args,
                    source="planner-react",
                    round_id=round_id,
                    caller_profile=PLANNER_PROFILE,
                    attachment=attachment,
                    invoking_agent="streamer",
                )
            )
        except Exception as e:
            self.logger.warning(f"工具 '{name}' 执行异常: {e}", exc=True)
            return json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False)
        absorb_result_images(self._transient_images, self._llm_service, PLANNER_PROFILE, name, result)
        if result.success:
            data = observation_data(result)
            # 直发游戏公屏工具返回 dict 经外层包装后可能带 success=False，需核对业务载荷确认真实发出去才计入已发
            if name == GAME_CHAT_SEND_TOOL_NAME and self._is_game_chat_send_succeeded(result):
                if ctx is None:
                    ctx = RoundContext()
                account = str(args.get("reply_player") or "").strip()
                if account:
                    ctx.directed_chat_players.add(account.casefold())
                else:
                    ctx.game_chat_sent = True
            # 本轮回执进状态素材：reply 交接时的状态跃迁事实块从这里取观察工具的关键字段
            self.workbench.note_receipt(name, data)
        else:
            data = {"ok": False, "error": result.error_message or "工具执行失败"}
        return render_observation(data)

    @staticmethod
    def _suggest_source_dialogue(source_dialogue: Optional[List[Dict[str, Any]]]) -> List[str]:
        """从本回合来源对话提取透传给 framework_suggest 的原话行（优先保留观众弹幕，剥离尾部消息 ID 噪声）。"""
        if not source_dialogue:
            return []
        viewer_lines: List[str] = []
        fallback_lines: List[str] = []
        for entry in source_dialogue:
            if not isinstance(entry, Mapping):
                continue
            raw = str(entry.get("content") or "").strip()
            if not raw:
                continue
            cleaned = _ID_TAG_TAIL_RE.sub("", raw).strip()
            if not cleaned:
                continue
            if entry.get("role") == "user":
                viewer_lines.append(f"[直播间弹幕] {cleaned}")
            else:
                fallback_lines.append(cleaned)
        return viewer_lines if viewer_lines else fallback_lines

    def _has_round_tool(self, tool_name: str, ctx: RoundContext) -> bool:
        """本轮请求的工具表里是否存在指定工具（未走 plan 入口的单测按实时工具表兜底）。"""
        if ctx.tool_names is not None:
            return tool_name in ctx.tool_names
        return any(isinstance(item, Mapping) and item.get("name") == tool_name for item in self._build_tool_list())

    def _has_unanswered_player_chat(self, who: str, ctx: RoundContext) -> bool:
        """指定玩家在最近或本回合互动条目里，是否仍有未在游戏公屏回复过的游戏公屏发言。"""
        if not who:
            return False
        return any(
            note.who == who and note.said and not note.answered
            for note in (*self._recent_player_notes, *ctx.player_notes)
        )

    def _settle_round_game_chat(self, ctx: RoundContext) -> None:
        """定向发言只确认对应账号。普通公屏缺少收件人，不能替多位玩家同时结算。"""
        if not ctx.game_chat_sent and not ctx.directed_chat_players:
            return
        recent = {n.who for n in self._recent_player_notes if n.said and not n.answered and n.who}
        current = {n.who for n in ctx.player_notes if n.said and not n.answered and n.who}
        targets = {name for name in current | recent if name.casefold() in ctx.directed_chat_players}
        if ctx.game_chat_sent and not ctx.answered_chat_players and len(current or recent) == 1:
            targets.update(current or recent)
        for who in targets:
            self._recent_player_notes = mark_answered(
                self._recent_player_notes, who, include_chat=True, include_actions=False
            )
            ctx.player_notes = mark_answered(ctx.player_notes, who, include_chat=True, include_actions=False)
            ctx.answered_chat_players.add(who)

    @staticmethod
    def _is_game_chat_send_succeeded(result: Any) -> bool:
        """核对游戏公屏发送工具是否真实业务成功：外层执行成功且返回载荷显式带 ``success is True``。"""
        if not getattr(result, "success", False):
            return False
        structured = getattr(result, "structured_content", None)
        if isinstance(structured, Mapping):
            return structured.get("success") is True
        content = getattr(result, "content", "")
        if isinstance(content, str) and content.strip():
            try:
                parsed = json.loads(content)
            except ValueError:
                return False
            if isinstance(parsed, Mapping):
                return parsed.get("success") is True
        return False
