"""主播 Agent 游戏事件簇：game.* / game.body.* / game.chat.* / game.self.chatted 四条采集线入
待写队列、即时反应与待定夺信号联动、游戏那边此刻读数、出声前核对与口头流水记录。
"""

from __future__ import annotations

from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    Iterable,
    List,
    Literal,
    Optional,
    Sequence,
    Tuple,
)

from src.modules.agents.lead import SELF_CHAT_ECHO_SOURCE
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.game import GamePayload
from src.modules.events.payloads.body import BodyEventPayload
from src.modules.events.payloads.game_chat import GameChatPayload, GameSelfChattedPayload
from src.modules.utils.task_utils import spawn_background_task
from src.modules.tools.models import ToolInvocation
from src.modules.tools.tasks import (
    IN_PROGRESS_TASK_STATES,
    REPLY_NOTE_AT_KEY,
    REPLY_NOTE_KEY,
    TERMINAL_TASK_STATES,
)
from src.modules.utils.time_utils import now_ms
from src.modules.vision.image_store import get_image_store

from .mouth import (
    HIGH_RISK_ATTACKED_KEY,
    MOUTH_BODY_KINDS,
    SCENE_CHANGING_BODY_KINDS,
    is_high_risk_attacked,
)
from .mouth_reconcile import (
    ReconcileVerdict,
    extract_player_join_name,
    reconcile_with_mouth,
)
from .scene_card import brief_of
from .game_timeline import GameTimeline
from .game_now import AgentNow, GameNow, goal_results_from_tasks, goal_results_row

if TYPE_CHECKING:
    from src.modules.events.payloads.tasks import TaskChangedPayload

from .round_context import (
    _PROFILE_REPLIER,
    _PROFILE_VERIFIER,
    _ROUND_BATCH_NAMES,
)


_DEATH_TEXT_MARKERS = ("死了", "阵亡", "倒下", "重生", "死回", "死亡")

# 生存急事开始与结束（本能接管与收尾）：主播主控态下需要置位待定夺信号唤醒规划器的
# 身体事件种类。这两种原先由游戏侧经 attention_required 事件唤醒；游戏侧路由改道
# （改成只通知游戏 Agent 自己）后改由本采集器路径补上，语义与原事件唤醒等价。
_REFLEX_WAKE_BODY_KINDS = frozenset({"reflex_started", "reflex_finished"})


def _looks_like_death_text(text: str) -> bool:
    """判断一句即时反应由头/口播是否在讲死亡（用于两种出口间的同死亡去重）。"""
    content = str(text or "")
    return any(marker in content for marker in _DEATH_TEXT_MARKERS)


def _chat_speaker(payload: GameChatPayload) -> str:
    """这句游戏聊天是谁说的：核对过在线的玩家写 UUID，认不出是谁的玩家聊天写 "?"，系统消息为空。"""
    if payload.kind != "player":
        return ""
    return payload.sender_id if payload.sender_id and payload.sender_online else "?"


def self_mention_word(payload: GameChatPayload) -> str:
    """这条游戏聊天里采集器判定的自提及名字（玩家聊天正文提到她的名字）；没提及为空串。

    名字取自 payload 的 ``type="self"`` 点名词条目：采集器在进游戏的进程里按文本判的事实，
    规划器只转写标注、不重新判。
    """
    return next((m.name for m in payload.mentions if m.type == "self" and m.name), "")


def _game_chat_line(payload: GameChatPayload) -> str:
    """游戏里别人说的一句话写成给决策看的一行：发言人 + 标注 + 原话 + 截断/刷屏说明。

    实时写入与续播重放共用这一份写法，私聊、归属说明（如"没有发言人凭据"）等标注两边逐字一致。
    """
    speaker = "系统消息" if payload.kind == "system" else f"玩家 {payload.sender or '（名字未知）'}"
    if payload.private:
        # 私聊标在发言人后面：决策看到这是只发给我的话，不在直播里念出或转述
        speaker += "（私聊，只发给我）"
    if payload.note:
        # 采集器的归属说明同样跟在发言人后面：模组借我名义发的机器消息不会被当成又一个玩家
        speaker += f"（{payload.note}）"
    note = "（原话过长已截断）" if payload.truncated else ""
    if payload.suppressed:
        note += f"（之前还有 {payload.suppressed} 条重复或刷屏的没转过来）"
    line = f"{speaker}：{payload.content}{note}"
    detail = (payload.detail or "").strip()
    if detail:
        # 补充说明（如成就或进度悬停描述）跟在整行末尾，让决策与回复器看得懂具体含义而不猜词
        line = f"{line}（描述：{detail}）"
    return line


class StreamerGameEventsMixin:
    """游戏事件：采集线写入、即时反应联动与游戏读数。"""

    async def _on_game_event(
        self,
        event_name: str,
        payload: GamePayload,
        source: str,
    ) -> None:
        """game.* 事件回调：事件行入待写队列，下个决策回合边界批量追加进时间线。

        行标签带事件类型（``游戏·<类型>``），规划器据此区分"剧情推进"
        （milestone）与"需要定夺"（report）；message 本体经术语脱敏（任务号/观测
        引用等内部标识不进主播上下文）。``report`` 类型（交付总结/升级决策）同时
        置位待定夺触发信号——游戏停在选项处等主播定夺，下次空缓冲 tick 应促发
        一轮主动决策。
        """
        try:
            self._note_game_activity(payload.game)
            event_ts = payload.timestamp_ms or self._clock()
            message = self._game_timeline.record_event(
                payload.game,
                payload.event_type,
                payload.message,
                event_ts,
                # 失败/未确认产出的里程碑不受同类限流压制，否则机器区的失败回执会被静默吞掉
                notable=payload.notable or payload.is_failure,
            )
            if payload.event_type in ("milestone", "report") and message:
                self._enter_welcome.note_activity(message, at_ms=event_ts)
            if self._mouth is not None and payload.event_type != "error" and message:
                # 非报错的游戏进展与交付留进即时反应的近期背景，使事实快照知道刚做成什么；
                # 只有高光里程碑（如开箱发现稀罕宝物）才让即时反应当场惊呼一句（P1 高光优先级）
                self._mouth.note_game(message)
                if payload.event_type == "milestone" and payload.notable:
                    self._mouth.react("game:notable_milestone", message, kind="milestone")
            if payload.event_type == "report":
                if not self._is_game_lead_active():
                    self._proactive_signals.set_game()
                # 游戏里做完或卡住待定夺：【我手头在游戏里做的事】里那件事随之标成已上报
                self._planner.workbench.note_game_report(
                    payload.game, payload.report_kind or "", payload.delegation_ids
                )
            # 主播主控态下交付上报、需要主播定夺、异常或高光事件到达时，打断正在等待放行的旧自主独白
            if not self._is_game_lead_active() and (
                payload.event_type in ("report", "attention_required", "error") or payload.notable
            ):
                self._notify_fresh_input()
        except Exception as exc:  # noqa: BLE001 - 收集失败不阻断
            self._logger.warning(f"收集游戏事件失败: {exc}", exc=True)

    def _notify_fresh_input(self) -> None:
        """记录到达了新的即时输入（观众弹幕、玩家游戏公屏、游戏急事/上报、运营递话等），并唤醒放行等待与 flush 循环。"""
        self._fresh_input_version += 1
        self._pace_wakeup.set()
        self._flush_kick.set()

    @property
    def _game_timeline(self) -> GameTimeline:
        """游戏时间线写入面（game.* 回调写入口；持有者见 ``SessionScope.game_timeline``）。"""
        return self._scope.game_timeline

    def on_task_notification(self, payload: TaskChangedPayload) -> None:
        """任务变化通知（``task.changed``，仅发起方是自己时被调）：停滞告警送进决策回合并履行决断义务。

        数据接入修复（场 65 实证）：基类默认只记日志，停滞告警进不了决策上下文，
        告警发了主播也做不出决断（全场 11 次告警零反应）。这里把 alert 类告警
        （``payload.alert=True``）记进游戏时间线当决策回合必读材料（委派原话、已停
        多久、第几次告警，形态同遭遇 / 递话类注入）并置位待定夺信号唤醒决策；
        同一委派按决断兜底计数，排队 / 停着等定夺的第 N 次告警仍无决断时自动
        撤单并补一条场记事实（"这件事我喊停了"），主播下一窗顺带交代。非告警
        的变化只喂给决断兜底核对（终态出册、真变化重置计数）。
        """
        if not getattr(payload, "alert", False):
            self._stall_watch.note_change(payload)
            return
        outcome = self._stall_watch.note_alert(payload)
        if outcome is None:
            return
        try:
            self._game_timeline.record_event(
                outcome.executor, "task_alert", outcome.material, payload.timestamp_ms or now_ms()
            )
            if outcome.auto_cancel:
                self._game_timeline.record_event(
                    outcome.executor,
                    "auto_cancel",
                    f"派去 {outcome.executor} 的委派「{outcome.own_words}」一直没进展也没人撤，我把它喊停了，"
                    "待会儿跟观众交代一下这件事",
                    now_ms(),
                )
        except Exception as exc:  # noqa: BLE001 - 写入失败不阻断撤单兜底
            self._logger.warning(f"停滞告警材料写入失败（task_id={payload.task_id}）: {exc}", exc=exc)
        # 游戏自主主控态下由前线游戏侧自主调度，不再通过停滞告警置位 game_pending 唤醒主播 Planner
        if not self._is_game_lead_active():
            self._proactive_signals.set_game()
            self._notify_fresh_input()
        if outcome.auto_cancel:
            spawn_background_task(
                self._cancel_stalled_delegation(str(payload.task_id)),
                logger=self._logger,
                tasks=self._memory_tasks,
                label="StreamerAgent.stall_auto_cancel",
            )

    async def _on_provider_task_terminal(self, event_name: str, payload: TaskChangedPayload, source: str) -> None:
        """``task.changed`` 回调（不过滤发起方）：provider 型目标走到终态时置位主动唤醒，下一轮立刻醒来。

        目标成败行的数据源（记录表 ``recent_provider_outcomes``）在终态写入时就绪，但基类默认订阅
        按"发起方==自己"过滤，游戏 Agent 自己发起的目标进不来——结果落地后主播要等到下一轮周期
        兜底才醒，开口还说着"还在做"。这里不过滤发起方单独订阅，让下一轮决策开窗时【游戏那边此刻】
        的近期目标成败清单已经带着刚落地的终态。游戏自主主控态下由前线游戏侧自主调度，不唤醒主播
        Planner（与 game.report 到达时的处置一致）。
        """
        del event_name, source
        if payload.source != "provider" or payload.status not in TERMINAL_TASK_STATES:
            return
        if not self._is_game_lead_active():
            self._proactive_signals.set_game()
            self._notify_fresh_input()

    async def _cancel_stalled_delegation(self, task_id: str) -> None:
        """决断兜底的自动撤单：走 framework_task_settle(outcome='drop')（待办直撤，在做的收手后自动送达下一件）。"""
        if self._tool_registry is None:
            self._logger.warning(f"停滞决断兜底跳过撤单（task_id={task_id}）：工具注册表未注入")
            return
        try:
            result = await self._tool_registry.invoke(
                ToolInvocation(
                    tool_name="framework_task_settle",
                    arguments={"item": task_id, "outcome": "drop"},
                    source="streamer_stall_watch",
                    invoking_agent="streamer",
                )
            )
        except Exception as exc:  # noqa: BLE001 - 撤单失败只记日志，记录等下一轮告警重判
            self._logger.warning(f"停滞决断兜底自动撤单失败（task_id={task_id}）: {exc}", exc=exc)
            return
        if result.success:
            self._logger.info(f"停滞决断兜底已自动撤单: task_id={task_id}")
        else:
            self._logger.warning(f"停滞决断兜底自动撤单被拒（task_id={task_id}）: {result.error_message}")

    def _record_delegation(self, agent: str, instruction: str) -> None:
        """Planner 受理委派后回调：把"我在哪个游戏里开始做什么"按此刻进时间线。

        委派行直写时间线，不进决策回合批次（批次只收三类游戏事件通道的条目）。
        受理即算"开始玩这个游戏"：游戏承诺线索据此出现，不必等那个游戏报出第一个事件；
        同时第一件委派已落地，开播【上次收尾】提前收闸不再注入。
        """
        self._opening_wrapup_active = False
        self._note_game_activity(agent)
        self._scope.note_delegation(agent, instruction)

    async def _on_body_event(
        self,
        event_name: str,
        payload: BodyEventPayload,
        source: str,
    ) -> None:
        """``game.body.*`` 回调：AI 玩家身体侧事件入待写队列（标签 ``遭遇·<种类>``）。

        与游戏进展（``game.*``）同走追加式历史，行标签区分两条线；同一件事两条线
        都报（任务中遭遇攻击）时，由提示词规定只讲一次、以带任务上下文的那条为准。
        死亡是要紧事：置位待定夺信号（与 game.report 同款），下次空缓冲 tick 立即
        促发一轮决策，主播当场知道、当场解说。
        """
        try:
            self._note_game_activity(payload.game)
            event_ts = payload.timestamp_ms or self._clock()
            # 主动回城也已离开先前的危险。先撤回受击台词，再处理本次死亡是否需要播报。
            if self._mouth is not None and payload.kind in SCENE_CHANGING_BODY_KINDS:
                self._mouth.end_danger(payload.game)
            # 角色死亡属于重大时间线转折：递增死亡代际号拦截死前在途普通解说、清理队列里尚未开播的死前普通解说、
            # 清空已失效的死前活动摘要并释放同轮去重锚点（绝不触碰 mouth 死亡播报与死后新解说）；
            # 仅非自选的意外死亡写入 30 秒危急窗，主动寻死回家不压制正常进房欢迎
            if event_name == CoreEvents.GAME_BODY_DIED or payload.kind == "died":
                self._commentary_gate.note_death(event_ts)
                if not payload.intentional:
                    self._enter_welcome.note_danger(event_ts, "died")
                self._enter_welcome.clear_activity()
                self._commentary_gate.release_round(reason="body_died", game=payload.game)
                await self._speech.purge_stale_commentary(reason="death_stale_commentary")
            elif payload.kind == "dimension_changed":
                # 切换维度后，先前维度里缓存的旧活动/计划摘要立即失效，防止进房欢迎仍复述过时打算
                self._enter_welcome.clear_activity()
            elif payload.kind == "attacked" and is_high_risk_attacked(
                payload.summary,
                attacker=payload.attacker,
                hits=payload.hits,
            ):
                # 仅高危受击/战斗态（有敌对攻击者、多连击或高危环境/重伤）写入 30 秒危急窗，
                # 与下方即时反应高危受击口径保持一致，避免普通轻微摔伤误压制进房欢迎
                self._enter_welcome.note_danger(event_ts, "attacked")
            elif payload.kind == "reflex_started" and payload.reflex_in_danger:
                # 只有战斗/自卫类本能接管视为危急态；睡觉、吃饭等生存调度不压制正常进房欢迎
                self._enter_welcome.note_danger(event_ts, "reflex")
            summary = self._game_timeline.record_encounter(
                payload.game,
                payload.kind,
                payload.summary,
                bool(getattr(payload, "resolved", False)),
                event_ts,
                # 只有冲她做肢体动作的玩家算找过她，本回合据此推他的玩家线索；跟随状况上挂的是她跟着的人，
                # 他没来找她，不推他的线索、不算她在回应谁
                player=payload.player_uuid if payload.kind == "player_body_language" else "",
                # 冲她做动作的人的名字：回复器据此说清是谁扔来的、谁拍的她，不说成凭空到手
                who=payload.player_name if payload.kind == "player_body_language" else "",
            )
            if self._mouth is not None and summary:
                # 所有身体侧经历都留进即时反应的近期背景，普通轻摔伤、天色变换等仅记背景不叫唤
                self._mouth.note_game(summary)
            death_already_explained = payload.kind == "died" and self._death_already_explained(event_ts)
            if payload.kind == "died" and not death_already_explained:
                self._last_death_event_at_ms = event_ts
            # 主动寻死同样先经即时反应出一句当场反应（独立冷却桶，不占意外死亡），不按事故唤醒 Planner；
            # 已经出过声的同一死亡不再重复反应
            should_react_and_wake = payload.kind in MOUTH_BODY_KINDS and not death_already_explained
            if should_react_and_wake:
                if self._mouth is not None and summary:
                    cooldown_key = (
                        f"sighting:{payload.sighting_kind or 'rare'}"
                        if payload.kind == "rare_sighted"
                        else (
                            "body:died_intentional"
                            if payload.kind == "died" and payload.intentional
                            else f"body:{payload.kind}"
                        )
                    )
                    self._mouth.react(
                        cooldown_key,
                        summary,
                        refresh_scene=payload.kind in SCENE_CHANGING_BODY_KINDS,
                        kind=payload.kind,
                    )
                # 主播主控态下：视野撞见强敌/稀有矿藏或意外真死亡时立即唤醒规划器下发任务；
                # 游戏自主主控态下：由游戏侧直接应急处置，主播侧只经即时反应即时出声而不拉起重型 Planner
                if not payload.intentional and not self._is_game_lead_active():
                    self._proactive_signals.set_game()
                    self._notify_fresh_input()
            elif payload.kind == "attacked" and is_high_risk_attacked(
                summary or payload.summary,
                attacker=payload.attacker,
                hits=payload.hits,
            ):
                # 高危受击（爆炸、着火、存在敌对攻击者、重伤或多连击）：即便处于游戏自主主控态，
                # 也允许经独立长冷却桶发出一句简短临场惊呼（有效冷却由 Mouth._cooldown_for 单点取配置与下限的较大值），
                # 不额外唤醒重型规划器；普通轻摔伤保持静默
                if self._mouth is not None and summary:
                    self._mouth.react(
                        HIGH_RISK_ATTACKED_KEY,
                        summary,
                        refresh_scene=False,
                        kind="attacked",
                        game=payload.game,
                    )
            elif payload.kind in _REFLEX_WAKE_BODY_KINDS and not self._is_game_lead_active():
                # 生存急事开始与结束：主播主控态下置位待定夺信号唤醒规划器（与原 attention_required
                # 事件的唤醒等价，无附加节流）；游戏自主主控态下由游戏侧直接应急处置，不拉起规划器
                self._proactive_signals.set_game()
                self._notify_fresh_input()
        except Exception as exc:  # noqa: BLE001 - 收集失败不阻断
            self._logger.warning(f"收集身体侧事件失败: {exc}", exc=True)

    async def _on_game_chat(
        self,
        event_name: str,
        payload: GameChatPayload,
        source: str,
    ) -> None:
        """``game.chat.*`` 回调：游戏里别人说的话入待写队列；主播主控态下玩家搭话促发一轮决策。

        玩家聊天是有人在跟游戏里的我说话：主播主控态下置位待决策信号及时接住；
        游戏自主主控态下由游戏侧直接主导游戏公屏交流，主播侧仅记录近况供回答观众知情，
        不触发主播主动决策，避免与游戏侧抢回游戏公屏。系统消息只作参考。私聊行不进时间线。
        """
        del event_name, source
        try:
            self._note_game_activity(payload.game)
            body = _game_chat_line(payload)
            if payload.private:
                self._scope.record_private_chat(f"[{payload.game}] {body}")
            else:
                # 记下这句是谁说的：本回合只有一位核对过的玩家开口时，她这一窗的话落库时记成在回应他
                # 带上玩家名：回复器据此分清这句是哪位玩家说的，不安到刚点过名的女仆、宠物头上
                self._game_timeline.record_chat(
                    payload.game,
                    body,
                    payload.timestamp_ms or now_ms(),
                    speaker=_chat_speaker(payload),
                    who=payload.sender if payload.kind == "player" else "",
                    message_id=payload.message_id,
                    # 采集器判定的自提及（玩家聊天正文提到她的名字）：决策行据此挂 [提及…] 标注
                    mention=self_mention_word(payload),
                )
                if self._mouth is not None:
                    self._mouth.note_game(body, is_player_chat=(payload.kind == "player"))
                if payload.kind != "player":
                    # 游戏公屏系统消息里的玩家加入提示（如"系统消息：玩家甲加入了游戏"）：登记待欢迎名，防即时反应与决策重复欢迎
                    joined_player = extract_player_join_name(payload.content) or extract_player_join_name(body)
                    if joined_player:
                        self._room_state.record_player_join(joined_player)
            if payload.kind == "player":
                # 游戏自主主控态下仅记近况供回答观众知情，不唤醒主播 Planner 抢回游戏公屏
                if not self._is_game_lead_active():
                    self._proactive_signals.set_game()
                    self._notify_fresh_input()
                # 游戏里说过话的人记成已知玩家名：游戏情境查询发给嵌入服务前把它换掉
                if self._memory_cues is not None:
                    if payload.sender:
                        self._memory_cues.note_name(payload.sender)
                    # 游戏主控态收到公开游戏公屏时顺手在后台非阻塞预取查询向量，供 2 秒合批刷出时零等待命中
                    if self._is_game_lead_active() and not payload.private and payload.content:
                        self._memory_cues.prefetch_game_text(payload.content)
        except Exception as exc:  # noqa: BLE001 - 收集失败不阻断
            self._logger.warning(f"收集游戏聊天失败: {exc}", exc=True)

    async def _on_self_chatted(self, event_name: str, payload: GameSelfChattedPayload, source: str) -> None:
        """``game.self.chatted`` 回调：她在游戏公屏说出去的一句入待写队列，下个决策回合进时间线。

        游戏那一面会自己找玩家搭话（第 58 场问人要蒲公英），不记下来的话玩家回一句"找到了"，
        她在直播里接不上。这是她自己的话：不促发决策、不交回复器当别人刚说的话。
        """
        del event_name, source
        try:
            self._note_game_activity(payload.game)
            at_ms = payload.timestamp_ms or now_ms()
            self._game_timeline.record_self_chat(payload.game, payload.message, at_ms)
            # 同一句也记进游戏那边的流水：【游戏那边此刻】列她近五分钟在游戏公屏说过什么
            self._game_side.note_self_chat(payload.game, payload.message, at_ms)
            # 回投给当前主控游戏侧防复读：主控在自己下一推理步的只读回执里看到自己刚发过什么，
            # 不把整包同样的话对同一位同伴再发一遍（场115 实证：隔 8 分钟对同一人重发 22:05 的回答）。
            # 只回投说话游戏自己正主控的那份：别的游戏的公屏话与主控侧无关，喂进去会变成它的假记忆
            if self._is_game_lead_active() and payload.game == (self._active_game_lead_agent() or ""):
                self._on_spoken_echo(payload.message, at_ms, source=SELF_CHAT_ECHO_SOURCE)
        except Exception as exc:  # noqa: BLE001 - 收集失败不阻断
            self._logger.warning(f"收集她自己的游戏公屏话失败: {exc}", exc=True)

    def _game_now(self, agents: Sequence[str]) -> GameNow:
        """游戏那边此刻的读数（Planner 每回合拼【游戏那边此刻】用）：各 Agent 此刻那一步与最近的判断、近期目标成败，加她的游戏公屏话。"""
        current = now_ms()
        readings: Dict[str, AgentNow] = {}
        for agent in agents:
            step, step_at_ms = self._latest_game_step(agent)
            judgement, judged_at_ms = self._latest_game_judgement(agent)
            readings[agent] = AgentNow(
                step=step, step_at_ms=step_at_ms, judgement=judgement, judgement_at_ms=judged_at_ms
            )
        return GameNow(
            agents=readings,
            self_chat=self._game_side.recent_self_chat(current),
            goal_results=goal_results_from_tasks(self._task_records, current_ms=current, exclude_initiator=self.name),
        )

    def _latest_game_step(self, agent: str) -> Tuple[str, int]:
        """这个游戏 Agent 此刻在做的那一步：委派记录里它自己发起、还在跑的最近一步的目的与开始时刻。

        只认它自己发起、自己驱动的那几步（provider 型）；它接下的委派不是"一步"。目的取执行侧快照里约定的
        ``purpose``（这一步要干什么），没写目的的那一步不报。没接委派记录或没有在跑的一步时为 ("", 0)。
        """
        if self._task_records is None:
            return "", 0
        latest = None
        for task_id in self._task_records.active_task_ids():
            record = self._task_records.get(task_id)
            if record is None or record.source != "provider" or record.initiator != agent:
                continue
            if record.status not in IN_PROGRESS_TASK_STATES:
                continue
            # 同一毫秒登记的几步取后登记的那一步（记录按登记先后列）
            if latest is None or record.created_at_ms >= latest.created_at_ms:
                latest = record
        if latest is None:
            return "", 0
        return str((latest.snapshot or {}).get("purpose") or "").strip(), latest.created_at_ms

    def _latest_game_judgement(self, agent: str) -> Tuple[str, int]:
        """这个游戏 Agent 最近说的一句判断与时刻：委派记录里它名下在跑的委派快照的旁注，取最新的一句。

        这是游戏那一面自己的推理（"门在左边，先拆一格墙出去"），可能看错，所以只进【游戏那边此刻】并标明
        不一定对；不进对话时间线、不促发决策。每回合决策前读一次，不订阅它的回复事件——Agent 只听输入与
        基础设施事件。没接委派记录或没有时为 ("", 0)。
        """
        if self._task_records is None:
            return "", 0
        latest: Tuple[str, int] = ("", 0)
        for task_id in self._task_records.active_task_ids():
            record = self._task_records.get(task_id)
            if record is None or record.source != "agent" or record.executor != agent:
                continue
            snapshot = record.snapshot or {}
            text = str(snapshot.get(REPLY_NOTE_KEY) or "").strip()
            at_ms = int(snapshot.get(REPLY_NOTE_AT_KEY) or 0)
            if text and at_ms >= latest[1]:
                latest = (text, at_ms)
        return latest

    def _current_segment_title(self) -> str:
        """当前流程单环节的标题（即时反应的事实快照用）；没有流程单为空。"""
        return self._rundown_coord.current_segment_title()

    async def _read_scene_brief(self) -> str:
        """读一句话现场：逐个调配置的参考工具，取第一个结果里的 ``brief``；都没有返回空串。"""
        if self._tool_registry is None:
            return ""
        for name in self.typed_config.reference_tools:
            try:
                result = await self._tool_registry.invoke(
                    ToolInvocation(
                        tool_name=name,
                        arguments={},
                        source="mouth-scene",
                        caller_profile=_PROFILE_REPLIER,
                        invoking_agent="streamer",
                    )
                )
            except Exception as exc:  # noqa: BLE001 - 读不到现场不挡反应
                self._logger.warning(f"即时反应读现场工具 '{name}' 失败: {exc}", exc=True)
                continue
            brief = brief_of(result.structured_content) if result.success else ""
            if brief:
                return brief
        return ""

    def _on_speech_emitted(self, text: str, at_ms: int, source: str) -> None:
        """发声分发器每播出一句台词（规划器或即时反应）后同步记入本场口头流水、核销已欢迎名单并喂给即时反应。"""
        resolved_source: Literal["mouth", "planner"] = "mouth" if source == "mouth" else "planner"
        self._spoken_log.record(text, at_ms, source=resolved_source)
        self._room_state.note_spoken(text)
        # 任一出口新发言后立即复位静默暖场提醒冷却
        self._last_silence_nudge_ms = None
        if self._mouth is not None:
            self._mouth.note_speech(text, at_ms)

    def _on_mouth_spoken(self, text: str, at_ms: int, trigger_text: str) -> None:
        """即时反应发声完成后补记触发由头，让规划器出声前核对时知道即时反应刚才接的是哪件事。"""
        self._spoken_log.record(text, at_ms, source="mouth", trigger=trigger_text)
        if _looks_like_death_text(trigger_text):
            self._death_explained_at_ms = at_ms

    def _death_already_explained(self, event_ts: int = 0) -> bool:
        """这一段开播内是否已有针对该死亡（或更晚死亡）的实际说明。"""
        explained = int(getattr(self, "_death_explained_at_ms", 0) or 0)
        if explained <= 0:
            return False
        if event_ts and explained < int(event_ts):
            return False
        return self._clock() - explained <= 30_000

    def _suppress_duplicate_death_commentary(self, summary: str) -> bool:
        """即时反应已经说明过同一死亡时，普通主控口播不再重复说明一遍。"""
        if not _looks_like_death_text(summary):
            return False
        return self._death_already_explained(self._last_death_event_at_ms)

    def _note_commentary_death_explained(self, summary: str) -> None:
        """主控口播实际派发死亡说明后记下时刻，供反向顺序的迟到死亡事件去重。"""
        if _looks_like_death_text(summary):
            self._death_explained_at_ms = self._clock()

    async def _reconcile_with_mouth(
        self,
        candidate: str,
        since_ms: int,
        *,
        replying_names: Iterable[str] = (),
    ) -> ReconcileVerdict:
        """决策台词出声前核对：剥掉本场重复欢迎，并对照 ``since_ms`` 之后即时反应说出口的话及新到游戏事件裁决。"""
        # 读取当前渲染窗口内尚未欢迎的进房观众名单，避免同一分句同时提到新人与已欢迎者时误杀新人欢迎
        unwelcomed = [name for _uid, name in self._room_state.recent_unwelcomed_enters(now_ms=self._clock()) if name]
        active_replying = [*_ROUND_BATCH_NAMES.get(), *(name for name in replying_names if name)]
        # 在途比对样本剔除这句自己：此刻它已进发言管线的在途暂存，不剔除会和自身逐字撞车
        pending = [text for text in self._speech.staged_texts() if text != candidate]
        return await reconcile_with_mouth(
            candidate,
            mouth_entries=self._spoken_log.mouth_since(since_ms),
            new_game_lines=self._game_timeline.pending_lines(),
            welcomed_names=self._room_state.welcomed_names,
            unwelcomed_names=unwelcomed,
            replying_names=active_replying,
            pending_texts=pending,
            llm_service=self._llm,
            profile=_PROFILE_VERIFIER,
        )

    def _repeat_guard_texts(self) -> List[str]:
        """近逐字复读守卫在生成时点应比对的台词样本（旧→新）：最近已说的几句 + 已生成未出口的在途台词。

        规划器路径的已说台词快照在本回合开窗时算好，到生成时点已滞后——开窗后其他出口说出的、
        还在等播放空档的话都不在里面（场115 实证的前一句未出口、第二句照抄）。交给回复器只作
        守卫比对，不进提示词渲染。
        """
        try:
            staged = list(self._speech.staged_texts())
        except Exception as exc:  # noqa: BLE001 - 在途样本读不到时退回已说流水
            self._logger.warning(f"读在途台词失败，守卫样本退回已说流水: {exc}", exc=True)
            staged = []
        return [*self._spoken_log.recent_texts(limit=8), *staged]

    async def _fresh_context_since_open(self, since_ms: int) -> Dict[str, Any]:
        """决策台词因与即时反应或新现场矛盾退回重想时，附上本回合开窗后即时反应说的话、待写新事件与最新一句话现场。

        同时带上最新的近期目标成败行：矛盾常出在刚落地的终态（刚做成的目标她还说"还在等"），
        重想那一步直接看到记录里刚写下的成败，不再按旧印象重说一遍。
        """
        ctx: Dict[str, Any] = {
            "mouth_just_said": [entry.text for entry in self._spoken_log.mouth_since(since_ms)],
            "latest_game_events": self._game_timeline.pending_lines()[-8:],
        }
        current = now_ms()
        goal_row = goal_results_row(
            goal_results_from_tasks(self._task_records, current_ms=current, exclude_initiator=self.name),
            current,
        )
        if goal_row:
            ctx["latest_goal_results"] = goal_row
        scene = await self._read_scene_brief()
        if scene:
            ctx["latest_scene"] = scene
        return ctx

    def _on_mouth_superseded(self) -> None:
        """出声前因现场已变撤回过时台词后：主播主控态且时间线已有新游戏事件待落时唤醒下一轮评估。"""
        # 游戏自主主控态下现场事件由前线游戏侧消化，不因主播侧撤回过时台词而置位 game_pending 唤醒 Planner
        if self._is_game_lead_active():
            return
        if self._game_timeline.pending_lines():
            self._proactive_signals.set_game()
            self._flush_kick.set()

    def _latest_live_frame(self) -> Optional[Any]:
        """最新一帧直播画面（图像暂存 latest 槽位快照；从未采样过为 None）。"""
        return get_image_store().latest()
