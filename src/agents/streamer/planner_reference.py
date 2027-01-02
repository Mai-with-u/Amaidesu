"""参考装配：每个决策回合把情境标注、话头工作台、游戏那边此刻等素材组装成参考段文本。

从 planner.py 拆出的参考装配簇（ReferenceAssembler）：依赖经构造器显式注入
（provider 束沿用 PlannerEnv 原对象传入），Planner 持有并装配本类，方法逻辑
与拆分前逐字一致。
"""

from __future__ import annotations

import inspect
import json
from typing import TYPE_CHECKING, Any, Callable, List, Optional, Sequence, Set, Tuple

from src.agents.streamer.delegation_workbench import DelegationWorkbench
from src.agents.streamer.game_now import GameNow, actual_doing_map, render_game_now
from src.agents.streamer.planner_context import AssemblerInputs, EnvironmentBlock, PlannerAssembler, age_text
from src.agents.streamer.planner_render import (
    forced_situation,
    render_delegation_backlog,
    render_delegations,
    render_game_speakers,
    render_recent_intents,
    render_recent_relays,
    render_silence,
    render_social_facts,
)
from src.agents.streamer.planner_types import PLANNER_PROFILE, RoundContext
from src.agents.streamer.term_sanitizer import sanitize_internal_terms
from src.agents.streamer.trigger_cause import (
    ROUND_TRIGGER_CAUSE,
    TriggerCause,
    TriggerKind,
    TriggerWrapupPhase,
)
from src.modules.agents.control import PROVIDER_NAME as FRAMEWORK_PROVIDER
from src.modules.logging import get_logger
from src.modules.tools.conversation import to_conversation_view
from src.modules.tools.models import ToolInvocation
from src.modules.utils.time_utils import now_ms

from .room_state import RoomState

if TYPE_CHECKING:
    from src.agents.streamer.planner import PlannerConfig, PlannerEnv


class ReferenceAssembler:
    """参考段装配器：plan() 开窗后把本回合素材组装成参考段（含各只读来源的降级读取）。"""

    _NON_GAME_GUIDE_PROVIDERS: Tuple[str, ...] = ("avatar", "talk", "streamer", "rundown", "memory", "maigo")

    def __init__(
        self,
        *,
        env: Optional[PlannerEnv],
        workbench: DelegationWorkbench,
        room_state: RoomState,
        tool_registry: Any,
        typed_config: Optional[PlannerConfig],
        assembler: PlannerAssembler,
        cold_silence_ms: int,
        context_enabled: bool,
        social_fact_tool_ready: Callable[[], bool],
        memory_correct_tool_ready: Callable[[], bool],
        avatar_act_tool_ready: Callable[[], bool],
    ) -> None:
        """装配参考段所需的显式依赖；provider 束经 env 原样传入（None 即能力降级缺席）。"""
        self._tool_registry = tool_registry
        self.typed_config = typed_config
        self.workbench = workbench
        self._room_state = room_state
        self._cold_silence_ms = cold_silence_ms
        self._assembler = assembler
        self._context_enabled = context_enabled
        # 工具注册就绪检查：归属提示词区块模块（Planner 装配期把它的检查方法注进来，两簇共用一份判断）
        self._social_fact_tool_ready = social_fact_tool_ready
        self._memory_correct_tool_ready = memory_correct_tool_ready
        self._avatar_act_tool_ready = avatar_act_tool_ready
        self._clock: Callable[[], int] = env.clock if env else now_ms
        self._elapsed_live_provider = env.elapsed_live_provider if env else None
        self._brief_ids_provider = env.brief_ids_provider if env else None
        self._brief_archive_ids_provider = env.brief_archive_ids_provider if env else None
        self._memory_cues_provider = env.memory_cues_provider if env else None
        self._open_games_provider = env.open_games_provider if env else None
        self._opening_wrapup_provider = env.opening_wrapup_provider if env else None
        self._game_now_provider = env.game_now_provider if env else None
        self._speech_mode_provider = env.speech_mode_provider if env else None
        self._talk_workbench_provider = env.talk_workbench_provider if env else None
        self._talk_cards_provider = env.talk_cards_provider if env else None
        self._talk_cards_available_provider = env.talk_cards_available_provider if env else None
        self._proactive_silent_provider = env.proactive_silent_provider if env else None
        self._working_note_provider = env.working_note_provider if env else None
        self._game_lead_agent_provider = env.game_lead_agent_provider if env else None
        self._wrapup_active_provider = env.wrapup_active_provider if env else None
        self.logger = get_logger("Planner")

    async def _collect_memory_cues(self, batch: List[Any], ctx: RoundContext) -> Any:
        """算本批的线索（承诺线索、老观众在场一行、遗忘回执）；没注入或出错都返回 None。"""
        if self._memory_cues_provider is None:
            return None
        open_games: Sequence[str] = ()
        if self._open_games_provider is not None:
            try:
                open_games = tuple(self._open_games_provider() or ())
            except Exception as exc:
                self.logger.warning(f"读当前开着的游戏失败（本批不出游戏承诺线索）: {exc}", exc=True)
        try:
            return await self._memory_cues_provider(list(batch), open_games, ctx.game_players)
        except Exception as exc:
            self.logger.warning(f"线索推送失败（本批不带提示行，不挡决策）: {exc}", exc=True)
            return None

    async def _load_opening_wrapup(self) -> Optional[Any]:
        """开播头两窗（且本场尚未受理委派）读取【上次收尾】；其余窗返回 None，失败只告警不挡决策。"""
        if self._opening_wrapup_provider is None:
            return None
        try:
            return await self._opening_wrapup_provider()
        except Exception as exc:  # noqa: BLE001 - 开场交接读不到只少这一块，不挡决策
            self.logger.warning(f"读开播【上次收尾】失败（本回合省略该段）: {exc}", exc=True)
            return None

    def _round_commitment_ids(self, cues: Any) -> Set[int]:
        """本回合合法的点名编号：记忆摘要里的加本批线索里的。"""
        ids: Set[int] = set()
        if self._brief_ids_provider is not None:
            try:
                ids.update(int(item) for item in self._brief_ids_provider() or ())
            except Exception as exc:
                self.logger.warning(f"读记忆摘要的承诺编号失败（本回合只能点名本批线索）: {exc}", exc=True)
        card_ids = getattr(cues, "commitment_ids", ()) if cues is not None else ()
        ids.update(int(item) for item in card_ids)
        return ids

    def _round_archive_line_ids(self, cues: Any) -> Set[int]:
        """本回合合法的档案行点名编号：记忆摘要里标着编号的加本批线索里的。"""
        ids: Set[int] = set()
        if self._brief_archive_ids_provider is not None:
            try:
                ids.update(int(item) for item in self._brief_archive_ids_provider() or ())
            except Exception as exc:
                self.logger.warning(f"读记忆摘要的档案行编号失败（本回合只能点名本批线索）: {exc}", exc=True)
        card_ids = getattr(cues, "archive_ids", ()) if cues is not None else ()
        ids.update(int(item) for item in card_ids)
        return ids

    def _visible_guides(self) -> List[tuple[str, str]]:
        """注册表里对主播可见的各提供者使用说明；读取失败时降级为空列表。"""
        if self._tool_registry is None:
            return []
        try:
            return list(self._tool_registry.guides(for_agent="streamer"))
        except Exception as exc:
            self.logger.warning(f"读取工具清单使用说明失败（本轮按没有游戏处理）: {exc}", exc=True)
            return []

    def _active_game_lead_agent(self) -> Optional[str]:
        """查询当前处于游戏自主主控态的 Agent 注册名；主播主控态或未装配时返回 None。"""
        if self._game_lead_agent_provider is None:
            return None
        try:
            name = (self._game_lead_agent_provider() or "").strip()
            return name or None
        except Exception as exc:  # noqa: BLE001 - 查询主控态失败时按主播主控保守兜底
            self.logger.warning(f"查询当前游戏主控状态失败（按主播主控处理）: {exc}", exc=True)
            return None

    def _read_wrapup_active(self) -> bool:
        """读取当前是否处于准备下播中；未装配或查询失败按不在收尾（本回合不注入持续提示）。"""
        if self._wrapup_active_provider is None:
            return False
        try:
            return bool(self._wrapup_active_provider())
        except Exception as exc:  # noqa: BLE001 - 状态读取失败时本回合不注入，不挡决策
            self.logger.warning(f"读取准备下播状态失败（本回合不注入）: {exc}", exc=True)
            return False

    def _round_wrapup_phase(self) -> Optional[TriggerWrapupPhase]:
        """读取本轮的准备下播相位（仅准备下播触发轮有值，常规轮返回 None）。"""
        cause = ROUND_TRIGGER_CAUSE.get()
        if cause is None:
            return None
        return cause.wrapup_phase

    def _round_game_wrapup_announcement(self) -> str:
        """读取本轮已送达的游戏侧收尾宣告原文（仅宣告已送达的进入收尾轮有值，其余轮空串）。"""
        cause = ROUND_TRIGGER_CAUSE.get()
        if cause is None:
            return ""
        return (cause.game_wrapup_announcement or "").strip()

    def _has_delegable_game(self) -> bool:
        """是否存在能接收委派的游戏工具清单（游戏自主主控态下返回 False，不走委派路径）。"""
        if self._active_game_lead_agent() is not None:
            return False
        return any(provider == FRAMEWORK_PROVIDER for provider, _text in self._visible_guides())

    def _has_any_game(self) -> bool:
        """是否启用了任何游戏工具清单（形象、话题卡等舞台工具不算游戏）。"""
        return any(provider not in self._NON_GAME_GUIDE_PROVIDERS for provider, _text in self._visible_guides())

    def _resolve_speech_mode(self) -> str:
        """读本决策回合说话档位（"talk" / "play"）；未注入或异常时按 "play" 兜底。"""
        if self._speech_mode_provider is None:
            return "play"
        try:
            mode = self._speech_mode_provider()
            return "talk" if mode == "talk" else "play"
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(f"读取说话档位失败（按 play 处理）: {exc}", exc=True)
            return "play"

    def _read_talk_workbench(self, has_viewer_batch: bool, *, urgent_game: bool = False) -> str:
        """读取话头工作台本回合渲染文本（杂谈提纲或边玩边说刚聊开的话头）；兼容单参替身，异常时为空串。"""
        if self._talk_workbench_provider is None:
            return ""
        try:
            params = inspect.signature(self._talk_workbench_provider).parameters
            accepts_urgent = "urgent_game" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            raw = (
                self._talk_workbench_provider(has_viewer_batch, urgent_game=urgent_game)
                if accepts_urgent
                else self._talk_workbench_provider(has_viewer_batch)
            )
            return (raw or "").strip()
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(f"读取话头工作台失败（本回合省略该段）: {exc}", exc=True)
            return ""

    async def _read_talk_cards(self, has_viewer_batch: bool) -> str:
        """异步刷新话题匣并读取【可抽的话题卡 / 提问箱】文本；未注入或异常时为空串。"""
        if self._talk_cards_provider is None:
            return ""
        try:
            return ((await self._talk_cards_provider(has_viewer_batch)) or "").strip()
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(f"刷新话题匣失败（本回合不预摆话题卡）: {exc}", exc=True)
            return ""

    async def _has_available_talk_cards(self, talk_cards_text: str) -> bool:
        """核对本回合话题匣是否存在可用卡片，用于决定是否暴露 ``talk_draw_cards`` 工具。

        判定顺序：显式余量回调 → 本回合已预摆非空文本 → 通过 ``talk_cards_provider``
        绑定宿主公开的 ``topic_deck.available_cards(limit=1)`` 查余量 → 纯文本回调空串按无卡处理；
        未注入任何话题卡提供者时返回 True，不干扰独立工具桩场景。
        """
        if self._talk_cards_available_provider is not None:
            try:
                return bool(await self._talk_cards_available_provider())
            except Exception as exc:  # noqa: BLE001 - 探测异常时退回预摆文本判定，不挡决策
                self.logger.warning(f"查询话题匣可用状态失败（按预摆文本判定）: {exc}", exc=True)
                return bool(talk_cards_text)
        if talk_cards_text:
            return True
        if self._talk_cards_provider is None:
            return True
        owner = getattr(self._talk_cards_provider, "__self__", None)
        deck = getattr(owner, "topic_deck", None) if owner is not None else None
        available_fn = getattr(deck, "available_cards", None) if deck is not None else None
        if callable(available_fn):
            try:
                return bool(await available_fn(limit=1))
            except Exception as exc:  # noqa: BLE001 - 查卡池异常时保守隐藏，避免空抽循环
                self.logger.warning(f"检查话题匣余量失败（本回合按无可用卡处理）: {exc}", exc=True)
                return False
        return False

    def _was_proactive_silent(self) -> bool:
        """上一轮主动决策回合是否以沉默收场（play 档游戏平静时免等满 45 秒即可聊周边素材）。"""
        if self._proactive_silent_provider is None:
            return False
        try:
            return bool(self._proactive_silent_provider())
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(f"读取主动沉默状态失败（按未沉默处理）: {exc}", exc=True)
            return False

    async def _assemble_reference(
        self,
        batch: List[Any],
        history: Optional[List[Any]],
        rundown_text: Optional[str],
        forced: bool,
        proactive: bool,
        reminders: str = "",
        resume_replay: str = "",
        resume_gift_replay: str = "",
        opening_wrapup: str = "",
        game_events: Optional[List[str]] = None,
        fresh_game_chat: Optional[List[str]] = None,
        private_game_chat: Optional[List[str]] = None,
        overview: str = "",
        trigger_cause: Optional[TriggerCause] = None,
        memory_cues: Any = None,
        talk_workbench_text: str = "",
        talk_cards_text: str = "",
        ctx: Optional[RoundContext] = None,
    ) -> Tuple[Optional[str], Optional[str]]:
        """构造参考段，返回（参考段文本, 失败原因）。

        内容 = 情境标注（强制/主动，按触发原因取条件子句）+ 私密游戏聊天 + 运营提醒 +
        续播重放（重启前可能还没回的话 / 还没谢过的礼物）+ 组装器元数据段（环节描述 /
        直播间快照）+ 本批线索块。对话内容与游戏事件不在此处——历史（含 game 条目）
        与本批走 canonical 映射的原生消息通道；记忆摘要与老梗栏在系统提示词里，不占参考段。
        组装失败时文本为 None，失败原因随 outcome.error 写进决策事件。
        """
        ctx = ctx or RoundContext()
        signoff_window = trigger_cause is not None and trigger_cause.kind is TriggerKind.SIGNOFF
        resume_window = trigger_cause is not None and trigger_cause.kind is TriggerKind.RESUME
        wrapup_phase = self._round_wrapup_phase()
        idle_fallback_window = trigger_cause is not None and trigger_cause.kind is TriggerKind.GAME_LEAD_IDLE_FALLBACK
        self_wake_window = trigger_cause is not None and trigger_cause.kind is TriggerKind.GAME_LEAD_SELF_WAKE
        wrapup_active = self._read_wrapup_active()
        lines: List[str] = []
        if forced and not (signoff_window or resume_window or wrapup_phase is not None):
            # signoff / resume / wrapup 是流程自身触发的收尾轮、接回轮与准备下播轮，
            # 不是观众付费或点名的强制回应情境，不按 forced_situation 措辞标注
            lines.append(forced_situation(batch))
        if signoff_window:
            lines.append(
                "【情境】场次已结束（收播道别）：向观众道别收束本场；若收尾环节刚已道别过，"
                "则简短收束即可，不必重复告别。"
            )
        elif resume_window:
            lines.append(
                "【情境】直播刚才短暂中断过，现在已继续（断线续播）：像没离开过一样，"
                "按对话历史里刚才聊到的地方自然接下去说，手头在做的事照常继续；"
                "刚才的间隙不解释、不提及，不重新自我介绍或重新开场，也不必道歉。"
            )
        elif wrapup_phase is TriggerWrapupPhase.STARTED:
            game_announcement = self._round_game_wrapup_announcement()
            if game_announcement:
                # 游戏侧收尾宣告已送达并播出：本场游戏事实的收尾由游戏 Agent 在自己上下文里
                # 生成（它看得到完整回执），这一轮只负责直播业务的收尾与结束流程
                lines.append(
                    "【情境】运营已发起准备下播，本场进入收尾阶段：本场游戏事实的收尾宣告已由游戏侧"
                    f"提交播出——「{game_announcement}」。这一轮由你负责直播业务的收尾（向观众收束本场的话），"
                    "游戏里做到哪、拿到了什么以刚才那句宣告为准；收尾的方式与节奏由你自行决定，"
                    "做完该做的收尾后，调用 streamer_end_session 结束本场。场次要等这一轮的话都说"
                    "出口之后才真正结束，所以收场的话和结束调用可以放在同一轮。"
                )
            else:
                # 宣告未送达（主播主控态、超时或收尾侧未回应）：收尾词退回由规划器在本轮自己写
                lines.append(
                    "【情境】运营已发起准备下播，本场进入收尾阶段：收尾的方式与节奏由你自行决定，"
                    "做完该做的收尾后，调用 streamer_end_session 结束本场。场次要等这一轮的话都说"
                    "出口之后才真正结束，所以收场的话和结束调用可以放在同一轮。"
                )
        elif wrapup_phase is TriggerWrapupPhase.CANCELLED:
            lines.append("【情境】刚才的准备下播已取消，直播继续：按此前的节奏正常推进即可。")
        elif wrapup_active:
            # 准备下播期间的常规回合：持续提醒她本场正在收尾（跨多轮的持续事实）
            lines.append(
                "【准备下播】本场正处于准备下播阶段：运营已发起收尾，由你自行安排收尾，"
                "收完时调用 streamer_end_session 结束本场。"
            )
        elif idle_fallback_window:
            # 游戏主控低频冷场兜底：仅在确有值得分享的近期变化、未接过的房间动态或新话头时暖一句；
            # 无弹幕、无新进房、无可用话题卡且游戏常规推进时允许自然沉默，不强推展开人设或抽卡
            lines.append(
                "【情境】当前处于游戏自主推进期间，直播间已连续静默一段时间（低频冷场兜底）："
                "仅当存在值得分享的近期变化、未接过的房间动态或确有新话头时才和观众轻松暖一句，"
                "不干预或指挥游戏行动；游戏里正在推进的事（进度、材料、打算）由解说要点通道讲给观众，"
                "不归这一轮当话头；若本回合无弹幕、无新进房、无可用话题卡且游戏处于常规推进，"
                "保持沉默完全合适，不必硬聊或反复展开静态背景设定。"
            )
        elif self_wake_window:
            # 游戏主控低频自醒：不是回弹幕的轮次——没人找她说话，到了自醒间隔主动
            # 想一遍有没有值得跟观众说的；素材取观众侧，游戏里正在推进的事由解说通道讲给观众
            lines.append(
                "【情境】游戏正由她自主推进中，这一轮是到自醒间隔主动起的思考窗，不是回应弹幕："
                "想想有没有值得跟观众说的——本场聊过的话头的延伸、她对在场人或东西的看法、"
                "杂谈话题卡或观众可能感兴趣的事，有本场还没说过的就照增量检验开口讲；"
                "游戏里正在推进的事（进度、材料、打算）由解说要点通道讲给观众，不归这一轮当话头；"
                "没有要说的就自然沉默结束本轮，不必硬找话。"
            )
        elif proactive:
            # 主动窗按当前实际装配说明触发来源与可选行动：没接委派游戏时不提委派与游戏工作日志，
            # 纯杂谈场不会对着空气找游戏工具
            has_game_activity = self._has_any_game() or bool(
                game_events or fresh_game_chat or private_game_chat or ctx.player_notes
            )
            sources = "定时、环节推进或游戏里有新动静" if has_game_activity else "定时或环节推进"
            delegate_actions = (
                "安排游戏里的活（framework_delegate 委派、framework_prompt 补要求、"
                "framework_task_settle 结单/搁下/撤单）、查游戏那边的工作日志、"
                if self._has_delegable_game()
                else ""
            )
            lines.append(
                f"【情境】本回合为主动触发（{sources}）——弹幕可能为空；"
                "这一轮不一定开口，不开口也有别的事可做：推进流程单（rundown_control 的 next / goto）、"
                + delegate_actions
                + "查自己记得的事（memory_recall）、"
                + ("更正记忆摘要里的旧记忆（streamer_memory_correct）、" if self._memory_correct_tool_ready() else "")
                + ("记一笔游戏里的社交事实（streamer_social_fact）、" if self._social_fact_tool_ready() else "")
                + ("让形象动一下（avatar_act，不出声不占台词预算）、" if self._avatar_act_tool_ready() else "")
                + "也可以什么都不做，等下一个事件。"
                "这些只是此刻能做的几类，不限于此——手上有什么活、想做什么，就做什么。"
            )
        if opening_wrapup:
            # 开播头两窗（或第一件委派受理前）注入确定性【上次收尾】，让主播开场知道上次停在哪、最后说了什么
            lines.append(opening_wrapup)
        current_ms = self._clock()
        activity = self._room_state.activity_line()
        if activity:
            # 房间活跃度事实一行（观众增量+弹幕量）：互动话术密度与发言策略的校准依据，
            # 空房间连续提问/求押注只会自问自答
            lines.append(f"【房间活跃度】{activity}")
        silence = render_silence(self._room_state.last_speech_ms, self._cold_silence_ms, current_ms)
        if not silence and idle_fallback_window:
            silence = (
                "【冷场】游戏主控推进期间全场已连续静默一段时间："
                "有近期新变化、未接过的房间动态或确有新话头时再暖一句；"
                "若无弹幕、无新进房、无可用话题卡且游戏平稳推进，本轮保持沉默同样合适。"
            )
        if not silence and proactive and not batch:
            # 解开 rundown_ready（15~30s）与【冷场】（45s）的死锁：
            # 杂谈档无弹幕时直接点亮找话提示；边玩边说档在游戏无新事件且上一轮主动窗已沉默过一次时同样点亮
            if ctx.speech_mode == "talk":
                silence = (
                    "【冷场】当前为杂谈节奏且本回合没有新弹幕：按本节提纲或话题卡推进话头，"
                    "也可从设定档案与冷场素材里挑本场没聊过的内容开口"
                )
            elif not game_events and self._was_proactive_silent():
                silence = (
                    "【冷场】游戏那边暂时没有新动静，且上一轮主动窗已沉默过一次："
                    "这一轮可以从冷场素材里挑本场没聊过的内容开口，不必等满冷场阈值"
                )
        if silence:
            lines.append(silence)
        if talk_workbench_text and not (self_wake_window or idle_fallback_window):
            # 自主起话头的窗（自醒/低频冷场兜底）不喂提纲段：游戏主控期提纲写的是游戏里的活，
            # 留着只会诱发从游戏进展里找话说——与下面对游戏那边此刻不注入目标成败行同一道理
            lines.append(talk_workbench_text)
        if talk_cards_text:
            lines.append(talk_cards_text)
        if private_game_chat:
            # 私密游戏聊天：只发给我一个人的话，不进对话历史（回复器看不到），只在本回合参考段出现。
            # 决策据此安排回应，但原话与内容不能被当众念出或转述
            lines.append("【私密游戏聊天】（只发给我，不在直播里念出或转述）\n" + "\n".join(private_game_chat))
        # 本回合有玩家在游戏公屏说话时，先结合本轮自动读取的现场速览核对发言玩家是否在角色身边，
        # 再生成回话提醒与全服广播归属提示，避免把远处玩家的环境感叹误认成自己工位脚下的状况
        speakers = render_game_speakers(ctx.player_notes, overview=overview)
        if speakers:
            lines.append(speakers)
        state_facts = ctx.facts_text
        if state_facts:
            # 状态跃迁事实块：只收本轮新写入批次里的死亡/重生/任务开始结束/交付类条目，
            # 供客观核对——叙事讲经历，这里只列可核对的状态
            lines.append(f"【当前状态（客观事实）】\n{state_facts}")
        social_facts_text = render_social_facts(
            ctx.social_facts,
            current_ms,
            age_text,
            current_session_id=ctx.social_facts_session[0],
            recent_two_session_ids=ctx.social_facts_session[1],
        )
        if social_facts_text:
            # 游戏社交事实：环境里人与人怎么相处的现行事实（登记下一轮可见）；
            # 游戏里接话、安排给谁做什么时照这里的现状说
            lines.append(social_facts_text)
        # 现读委派看板并同步手头在做视图：已送达的进【我手头在游戏里做的事】，其余在【待办】
        boards = self.workbench.sync_from_delegation_records()
        now_reading = self._read_game_now()
        doing_map = actual_doing_map(self.workbench.delegations, now_reading, current_ms)
        work = render_delegations(
            self.workbench.delegations,
            self.workbench.delegation_status_provider,
            current_ms,
            actual_doing=doing_map,
        )
        if work:
            # 我手头在游戏里做的事：短编号、原话、已做时长、进展，加游戏那边此刻实际在做什么
            lines.append(f"【我手头在游戏里做的事】\n{work}")
        backlog = render_delegation_backlog(boards, current_ms)
        if backlog:
            # 待办：现读委派看板，没送达过的写"还没开工"，先搁下的写"搁下了，做到：……"
            lines.append(f"【待办】\n{backlog}")
        relays = render_recent_relays(self.workbench.recent_relays, current_ms)
        if relays:
            # 补充过的要求紧跟在手头的事后面：同一件事已经交代过什么一眼可见，没有新要求就不再补
            lines.append(f"【我最近给手上的事补充过的要求】\n{relays}")
        intents = render_recent_intents(
            self.workbench.recent_intents,
            self.workbench.delegations,
            current_ms,
            # 滑出最近几轮的话题名也列上：同一个段子隔半小时别再当新话题讲
            earlier_topics=self.workbench.earlier_topics,
        )
        if intents:
            # 已聊话题清单 + 硬规则：把"清单重叠必须有新东西"写成清单旁的显式注入规则，不靠模型自觉。
            # 增量判定的定义以系统提示词"开口与沉默都过增量检验"为唯一权威处，这里只留
            # 清单旁确需的当场提醒（讲过的结论和打算不逐句复述、换场景可自然重申）。
            if ctx.speech_mode == "talk":
                talk_tail = (
                    "杂谈环节围绕当前提纲要点或话题卡顺着讲出新的具体细节、来龙去脉算推进话头；"
                    "把讲过的同一层意思换词重讲才算重复。"
                )
            elif "【刚聊开的话头】" in talk_workbench_text:
                # 边玩边说档存在观众刚引出话头的 1 拍余温时，放行这一轮延伸看法或设定喜好，聊完即收束回游戏
                talk_tail = (
                    "当参考段存在【刚聊开的话头】时，围绕该话头顺延这一轮讲出本场未说过的延伸看法或设定喜好算有增量"
                    "（聊完即收束回游戏）。"
                )
            else:
                talk_tail = ""
            lines.append(
                "【已聊话题】（由旧到新，同一话题合并成一行：话题名（轮数，时间跨度）：最近一轮她当时说的那句。"
                "都是当时的说法，不代表游戏里现在的样子）\n"
                f"{intents}\n"
                '硬规则：本轮想说的话题与清单重叠时，增量判定按系统提示词"开口与沉默都过增量检验"办；'
                "清单里讲过的结论和打算不逐句复述，换场景或观众可能听漏时可以自然重申。"
                + talk_tail
                + "拿不出就换话题，或者干脆不开口。"
            )
        if resume_replay:
            # 续播时补回的玩家聊天：上一进程最后一轮播出台词的决策之后才到的那几句，随重启没接上；
            # 找不到那一轮时是重启前几分钟整段，里面可能有她回过的，所以标题写明回过的别再回（读取即清空，注入一次制）
            lines.append(
                "【重启前可能还没回的话】（程序重启前最后几分钟里游戏里玩家说的话，可能还没回，"
                "也可能已经回过；对话历史里回过的别再回）\n" + resume_replay
            )
        if resume_gift_replay:
            # 续播时补回的礼物：她最后一轮真正发声之后才到的，随重启没来得及谢（读取即清空，注入一次制）
            lines.append(
                "【重启前刚收到、还没谢过的礼物】（程序重启前她最后一轮发言之后观众送的礼物，"
                "还没来得及致谢，自然补上感谢）\n" + resume_gift_replay
            )
        if reminders:
            # 运营提醒：后台递话，必达素材——不伪装观众弹幕、不进对话历史，
            # 仅进本轮参考块（消费即送达，由调用方在决策回合入口取空队列）。
            lines.append(f"【运营提醒】{reminders}")
        situation_text = "\n".join(lines)
        # 游戏那边此刻（含本轮决策前自动读取的现场速览）整块放在参考段最后：新读数离决策最近，
        # 不被前面已聊话题里的旧说法盖住；单槽工作便签紧邻其上（同处尾部动态区，不破坏前缀缓存）
        working_note_text = self._read_working_note()
        wrapup_announced = wrapup_phase is TriggerWrapupPhase.STARTED and bool(self._round_game_wrapup_announcement())
        game_now_text = render_game_now(
            self.workbench.delegations,
            self.workbench.delegation_status_provider,
            now_reading,
            overview,
            current_ms,
            # 自醒轮不碰游戏话题：近期目标成败行是"已成/没成"状态断言的直接素材源，
            # 自醒思考窗用不上、留着只会诱发从游戏进展里找话说，整行不注入；
            # 宣告已送达的准备下播进入轮同样不注入：本场游戏事实已由游戏侧宣告播出，
            # 速览行的截断读数再留在本轮只会诱发规划器把游戏事实复述一遍；
            # 弹幕轮、主动窗与宣告未送达的收尾轮（规划器自写收尾词需要它）照旧注入
            include_goal_results=not self_wake_window and not wrapup_announced,
        )

        if not self._context_enabled:
            # 裸消息路径：跳过环境快照与记忆召回，仅保留情境标注、私密聊天、工作便签与游戏那边此刻等本回合素材
            return "\n\n".join(block for block in (situation_text, working_note_text, game_now_text) if block), None

        duration_so_far_ms = 0
        if self._elapsed_live_provider is not None:
            try:
                duration_so_far_ms = int(self._elapsed_live_provider() or 0)
            except Exception as exc:
                self.logger.warning(f"读取开播时长失败（按 0 处理，快照省略该行）: {exc}")
        # RoomState.topics 是字符级词频（落库统计口径），单字进 prompt 是噪声，
        # 话题信息由 unread_summary（LLM 摘要）承载。
        # 未读摘要消费语义：本决策回合取走即清空，后台只在有新弹幕时才生成新摘要，
        # 同一段摘要在多轮请求里反复出现会诱导主播重复播报同一件事；
        # 快照的热度/词频等统计字段由 background 自行读取，规划器侧不再整快照
        env_block = EnvironmentBlock(
            minute_bucket_ms=(current_ms // 60000) * 60000,
            duration_so_far_ms=duration_so_far_ms,
            unread_summary=self._room_state.consume_topic_summary(),
        )

        try:
            assembler_inputs = AssemblerInputs(
                stage_descriptions=rundown_text or "",
                environment=env_block,
            )
            assembled_text = self._assembler.assemble(assembler_inputs)
        except Exception as e:
            self.logger.exception(f"PlannerAssembler 组装失败: {e}")
            return None, f"assembler_failed: {e}"

        cue_text = (getattr(memory_cues, "text", "") or "").strip() if memory_cues is not None else ""
        parts = [
            block for block in (situation_text, assembled_text, cue_text, working_note_text, game_now_text) if block
        ]
        return "\n\n".join(parts), None

    def _read_working_note(self) -> str:
        """读取未过期的单槽工作便签渲染文本；未注入、为空或读取失败时返回空串。"""
        if self._working_note_provider is None:
            return ""
        try:
            return (self._working_note_provider() or "").strip()
        except Exception as exc:  # noqa: BLE001 - 便签读不到只省略该段，不挡决策
            self.logger.warning(f"读取工作便签失败（本回合省略该段）: {exc}", exc=True)
            return ""

    def _read_game_now(self) -> GameNow:
        """读取游戏那边此刻的结构化快照；没接环境或读取出错时退回空快照，不挡决策。"""
        delegations = self.workbench.delegations
        if self._game_now_provider is None:
            return GameNow()
        try:
            return self._game_now_provider(list(delegations))
        except Exception as exc:  # noqa: BLE001 - 读数缺一块不挡决策
            self.logger.warning(f"读游戏那边此刻失败，这一块只给委派与现场速览: {exc}", exc=True)
            return GameNow()

    def _render_game_now(self, overview: str, current_ms: int) -> str:
        """【游戏那边此刻】一块：手上的事各自的读数、近期目标成败、她近几分钟的游戏公屏话，最后是现场速览。"""
        now = self._read_game_now()
        return render_game_now(
            self.workbench.delegations, self.workbench.delegation_status_provider, now, overview, current_ms
        )

    async def _read_reference_tools(self, round_id: str) -> str:
        """逐个调用配置的只读参考工具（无参数），按工具名列出结果；失败照实写出原因，不中断决策。"""
        if self._tool_registry is None or not self.typed_config.reference_tools:
            return ""
        parts: List[str] = []
        for name in self.typed_config.reference_tools:
            try:
                result = await self._tool_registry.invoke(
                    ToolInvocation(
                        tool_name=name,
                        arguments={},
                        source="planner-reference",
                        round_id=round_id,
                        caller_profile=PLANNER_PROFILE,
                        invoking_agent="streamer",
                    )
                )
            except Exception as e:
                self.logger.warning(f"参考工具 '{name}' 调用异常: {e}", exc=True)
                parts.append(f"{name}: 读取失败（{type(e).__name__}: {e}）")
                continue
            if not result.success:
                parts.append(f"{name}: 读取失败（{result.error_message or '未知原因'}）")
                continue
            body = (
                result.structured_content
                if isinstance(result.structured_content, dict) and result.structured_content
                else result.content
            )
            # 参考段与工具观察同走对话安全视图：参考工具返回截图等二进制载荷时以占位符进文本
            text = (
                body
                if isinstance(body, str)
                else json.dumps(to_conversation_view(body), ensure_ascii=False, default=str)
            )
            # 现场速览来自 minecraft 查询工具，回执里常带观测引用等内部标识：进参考段前脱敏
            parts.append(f"{name}: {sanitize_internal_terms(text)}")
        return "\n".join(parts)
