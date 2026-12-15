"""主播 Agent 说话档位簇：按流程单环节模式、游戏启用与委派等待判定边玩边说 / 纯杂谈档，
同步话头工作台、渲染窗口话头与可抽话题卡，并在一轮说完或沉默后推进工作台进度。
"""

from __future__ import annotations

from typing import (
    Any,
    Optional,
)

from src.modules.tools.tasks import (
    IN_PROGRESS_TASK_STATES,
)

from .talk.deck import TopicDeck
from .talk.speech_mode import SpeechMode, resolve_speech_mode
from .talk.workbench import TalkWorkbench
from .trigger_cause import (
    ROUND_TRIGGER_CAUSE,
    TriggerCause,
    TriggerKind,
)


class StreamerTalkModeMixin:
    """说话档位与话头工作台。"""

    @property
    def talk_workbench(self) -> TalkWorkbench:
        """话头工作台（只读观测入口）。"""
        return self._talk_workbench

    @property
    def topic_deck(self) -> Optional[TopicDeck]:
        """自备话题匣（未注入话题卡仓储时为 None）。"""
        return self._topic_deck

    @property
    def current_speech_mode(self) -> SpeechMode:
        """当前说话档位（"play" 边玩边说 / "talk" 杂谈唠嗑）。"""
        return self._current_speech_mode()

    @property
    def current_speaking_mode(self) -> str:
        """记忆摘要使用的当前说话模式（"gameplay" 常规边玩边说 / "zatsudan" 纯杂谈）。"""
        return self._current_speaking_mode()

    def _has_enabled_game(self) -> bool:
        """本场是否挂有游戏（启用了游戏工具清单，或本场已出现过游戏动静/在途委派）。"""
        return bool(self._enabled_game_names() or self._session_games or self._playing_games())

    def _is_game_waiting(self) -> bool:
        """在途游戏委派是否全部处于停滞或等待定夺（游戏暂时没法推进时切杂谈档撑场）。"""
        if self._task_records is None:
            return False
        has_active = False
        for task_id in self._task_records.active_task_ids():
            record = self._task_records.get(task_id)
            if record is None or record.status not in IN_PROGRESS_TASK_STATES:
                continue
            has_active = True
            snap = record.snapshot if isinstance(record.snapshot, dict) else {}
            if not snap.get("stalled_goals") and record.status != "waiting":
                return False
        return has_active

    def _current_speech_mode(self) -> SpeechMode:
        """按当前流程单环节模式、游戏启用与失联等待判定说话档位。"""
        return resolve_speech_mode(
            segment_mode=self._rundown_coord.current_segment_mode(),
            game_active=self._has_enabled_game(),
            game_waiting=self._is_game_waiting(),
        )

    def _current_speaking_mode(self) -> str:
        """判定记忆摘要使用的环节说话模式（"zatsudan" 纯杂谈 / "gameplay" 常规边玩边说）。

        流程单当前环节显式标为 talk，或流程单已加载且本场未启用任何游戏时按纯杂谈展开跨存档名场面；
        主线游玩环节、启用了游戏的常规直播（含游戏委派短暂等待回复期间）均保持边玩边说的严格存档隔离，
        避免游玩中途因委派短暂挂起而抖动提示词前缀缓存或串入其他存档记忆。
        """
        seg_mode = self._rundown_coord.current_segment_mode()
        if seg_mode == "talk":
            return "zatsudan"
        if seg_mode == "play":
            return "gameplay"
        if self._rundown_coord.is_available() and not self._has_enabled_game():
            return "zatsudan"
        return "gameplay"

    def _sync_talk_workbench(self) -> None:
        """同步话头工作台到当前流程单环节（同环节同提纲幂等，换环节自动重置）。"""
        segment = self._rundown_coord.current_segment()
        if segment is None:
            self._talk_workbench.sync_segment(None, [])
        else:
            self._talk_workbench.sync_segment(segment.id, list(segment.beats))

    def _is_card_friendly_segment(self) -> bool:
        """当前环节或当前提纲要点是否属于提问箱/话题卡/自由闲聊环节。"""
        segment = self._rundown_coord.current_segment()
        if segment is None:
            return False
        haystack = f"{segment.id} {segment.title} {segment.task_description}"
        remaining = self._talk_workbench.remaining_beats(segment.id, list(segment.beats))
        if remaining:
            haystack += " " + remaining[0]
        return any(hint in haystack for hint in ("提问箱", "棉花糖", "话题卡", "话题匣", "qna", "快问快答", "自由闲聊"))

    def _render_talk_workbench_for_window(self, has_viewer_batch: bool, *, urgent_game: bool = False) -> str:
        """为本决策回合渲染话头工作台（杂谈档【当前话头与本节提纲】或边玩边说档【刚聊开的话头】）；空闲窗读完即清尾句提醒。"""
        self._sync_talk_workbench()
        if self._current_speech_mode() == "talk":
            rendered = self._talk_workbench.render()
            if rendered and not has_viewer_batch:
                self._talk_workbench.consume_interrupted_tail()
            return rendered
        cause = ROUND_TRIGGER_CAUSE.get()
        if cause is not None and cause.kind in (TriggerKind.SIGNOFF, TriggerKind.RESUME):
            return ""
        # 边玩边说档：当前若有待定夺信号、由游戏急事触发本轮或时间线内已有待写突发遭遇事件，立即清空余温
        is_urgent = (
            urgent_game
            or self._proactive_signals.game_pending
            or (cause is not None and cause.kind is TriggerKind.GAME)
            or self._game_timeline.has_pending_urgent()
        )
        rendered = self._talk_workbench.render_play_window(
            now_ms=self._clock(),
            has_viewer_batch=has_viewer_batch,
            urgent_game=is_urgent,
        )
        if rendered and not has_viewer_batch:
            self._talk_workbench.consume_interrupted_tail()
        return rendered

    async def _refresh_talk_cards_for_window(self, has_viewer_batch: bool) -> str:
        """为本决策回合刷新并渲染【可抽的话题卡 / 提问箱】（真人弹幕在场时不预摆）。"""
        if self._topic_deck is None:
            return ""
        self._sync_talk_workbench()
        should_preset = (
            self._current_speech_mode() == "talk"
            and not has_viewer_batch
            and not self._talk_workbench.has_active_card()
            and (not self._talk_workbench.has_open_beat() or self._is_card_friendly_segment())
        )
        await self._topic_deck.refresh(should_preset=should_preset)
        return self._topic_deck.render()

    async def _on_round_spoken(self, outcome: Any, had_viewer_batch: bool) -> None:
        """一轮决策成功发出台词后更新话题匣与话头工作台进度（含边玩边说档的观众话头短余温）。"""
        self._sync_talk_workbench()
        used_card = False
        if outcome.use_card_id is not None and self._topic_deck is not None:
            card = await self._topic_deck.use_card(outcome.use_card_id)
            if card is not None:
                self._talk_workbench.start_card(card.id, card.title)
                used_card = True
        if self._current_speech_mode() != "talk":
            cause = ROUND_TRIGGER_CAUSE.get()
            if cause is not None and cause.kind in (TriggerKind.SIGNOFF, TriggerKind.RESUME):
                return
            # 边玩边说档回应观众弹幕或付费留言（排除对游戏内玩家的回应）且未声明收尾时，启动或刷新 1 拍短余温；
            # 无弹幕主动轮发声或显式声明 beat_done=True 时推进清空余温，确保无追问时最多顺延 1 拍即收束回游戏
            answering_viewer = not bool(outcome.reply_player[0]) and (bool(outcome.target) or had_viewer_batch)
            if answering_viewer and not outcome.beat_done:
                self._talk_workbench.start_viewer_tangent(
                    outcome.topic_tag,
                    outcome.topic_summary,
                    at_ms=self._clock(),
                )
            else:
                self._talk_workbench.consume_viewer_tangent_round()
                if outcome.beat_done:
                    self._talk_workbench.clear_viewer_tangent()
                    self._talk_workbench.consume_interrupted_tail()
            return
        # 观众弹幕或玩家开口的插话轮若未主动选卡、也未声明收束要点，不扣减当前提纲要点轮数
        answering_digression = bool(had_viewer_batch or outcome.target or outcome.reply_player[0])
        if used_card or outcome.beat_done or not answering_digression:
            self._talk_workbench.record_round(beat_done=outcome.beat_done)
        if outcome.beat_done:
            self._talk_workbench.consume_interrupted_tail()

    def _on_round_silent(self, had_viewer_batch: bool, proactive: bool, trigger_cause: TriggerCause) -> None:
        """边玩边说档无观众弹幕的主动轮沉默收尾时消费当次余温机会，防止多个主动窗反复提示同一余温。"""
        if not proactive or had_viewer_batch:
            return
        if trigger_cause.kind in (TriggerKind.SIGNOFF, TriggerKind.RESUME):
            return
        if self._current_speech_mode() == "play":
            self._talk_workbench.consume_viewer_tangent_round()
