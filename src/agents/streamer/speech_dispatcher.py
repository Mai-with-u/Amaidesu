"""发言管线（speech → TTS / 字幕）。

决策循环消费 reply 结构化结果后的全部下游扇出收在这里：
业务事件 ``streamer.speech``、TTS 编排队列、字幕推送。情绪渲染不在
本管线扇出——虚拟形象适配器订阅 ``streamer.speech`` 自行反射（自动情绪
路径），主播域不携带任何虚拟形象平台知识。TTS 队列生命周期由本组件自持
（``start``/``stop``），失败一律降级不阻断决策循环。

扇出策略：``streamer.speech`` 业务事件在派发路径上同步 ``await`` 发出——
观察端时间线按实际发生顺序渲染，依赖"发言先于轮末决策记录与空闲状态"
的先后契约，不能延后一拍；TTS 启用且开启发言等播放时，业务事件发出前
先在播放队列上做背压等待（未播的话 ≤ max_pending 才放行，默认 1 = 播放
中允许下一句先排队；0 = 旧语义等队列排空），TTS 入队为等待后的同步
``await``（纯内存操作，dispatch 返回即已入队）；字幕推送仍为异步扇出
（任务强引用持有 ``_bg_tasks`` 集合，``stop()`` 末尾限期 2 秒汇合，防止
悬挂任务在进程退出/重启窗口继续调用业务事件总线），对齐
``EventBus._background_tasks`` 正典模式。
"""

from __future__ import annotations

import asyncio
from collections import deque
from typing import Any, Awaitable, Callable, Coroutine, Deque, Dict, List, Optional, Sequence, Tuple

from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.speech import StreamerSpeechPayload
from src.modules.logging import ModuleLogger, get_logger
from src.modules.subtitle.playback_follower import (
    PlaybackSubtitleHandle,
    bind_playback_subtitle,
    unbind_playback_subtitle,
)
from src.modules.subtitle.protocol import ReplyQuote
from src.modules.utils.time_utils import now_ms

from .scene_token import SceneToken
from .speech_guard import normalize_spoken_punctuation
from .speech_splitter import split_synthesis_segments
from .utterance_queue import (
    DEFAULT_MAX_PENDING,
    DEFAULT_MAX_QUEUE,
    DEFAULT_MAX_UNITS_PER_REQUEST,
    DEFAULT_RENDER_TIMEOUT_MS,
    DEFAULT_WAIT_PLAYBACK_TIMEOUT_MS,
    SPEECH_PRIORITY_AUDIENCE,
    SPEECH_PRIORITY_EMERGENCY,
    SPEECH_PRIORITY_HIGHLIGHT,
    SPEECH_PRIORITY_NORMAL,
    UtteranceQueue,
)

__all__ = [
    "SpeechDispatcher",
    "SPEECH_PRIORITY_NORMAL",
    "SPEECH_PRIORITY_HIGHLIGHT",
    "SPEECH_PRIORITY_AUDIENCE",
    "SPEECH_PRIORITY_EMERGENCY",
]


class SpeechDispatcher:
    """发言管线编排：业务事件 + TTS 队列 + 字幕 + 表情。"""

    def __init__(
        self,
        *,
        event_bus: Optional[EventBus],
        subtitle_service: Optional[Any],
        tts_engine: Optional[Any],
        speech_config: Optional[Dict[str, Any]] = None,
        logger: Optional[ModuleLogger] = None,
    ) -> None:
        """``speech_config`` 形态见 StreamerAgent 构造参数文档
        （enabled / max_queue / render_timeout_ms / wait_playback /
        wait_playback_timeout_ms / max_pending / max_units_per_request）；
        ``None`` 或 ``enabled=False`` 时管线
        整体关闭。``subtitle_service`` / ``tts_engine`` 均鸭子消费（仅调
        公开方法）。字幕源择流守三条规则（单一源、装配期定死、两模式互斥）：
        以构造注入的 ``tts_engine`` 是否在位为判据——有引擎时本管线订阅
        ``tts.utterance.*`` 让字幕跟随播放、派发直出停用；无引擎时保持
        派发直出。裁决在本组件完成，组合根不再做参数塑形。
        """
        self._logger = logger or get_logger("StreamerAgent.SpeechDispatcher")
        self._event_bus = event_bus
        speech_cfg = speech_config or {}
        self._tts_enabled: bool = bool(speech_cfg.get("enabled", False))
        self._speech_max_queue: int = int(speech_cfg.get("max_queue", DEFAULT_MAX_QUEUE))
        self._speech_render_timeout_ms: int = int(speech_cfg.get("render_timeout_ms", DEFAULT_RENDER_TIMEOUT_MS))
        # 发言等播放（背压）：上一句播完才放行下一句，发言节奏 = 嘴速。
        # 默认开启——TTS 开着时思考快过嘴速的错位（想完五句嘴还在念第二句）
        # 是直播观感缺陷；关闭即退回 fire-and-forget。超时 fail-open 不丢发言。
        self._speech_wait_playback: bool = bool(speech_cfg.get("wait_playback", True))
        self._speech_wait_timeout_ms: int = int(
            speech_cfg.get("wait_playback_timeout_ms", DEFAULT_WAIT_PLAYBACK_TIMEOUT_MS)
        )
        # 未播积压上限（句）：放行条件从"队列排空"放宽为"未播的话 ≤ max_pending"——
        # 播放中允许下一句先排队，决策不必等嘴念完才有资格出声（想与说节拍
        # 解耦的出口保险）；0 = 旧行为（等队列排空）。
        self._speech_max_pending: int = int(speech_cfg.get("max_pending", DEFAULT_MAX_PENDING))
        # 单次合成请求的发声单位预算：超预算的台词在句末标点处拆成多次请求
        # 逐段合成（服务端对过长输入会截断音频）；0 = 不拆分，整段一次请求。
        self._speech_max_units_per_request: int = int(
            speech_cfg.get("max_units_per_request", DEFAULT_MAX_UNITS_PER_REQUEST)
        )
        self._tts_engine = tts_engine
        self._subtitle_service = subtitle_service
        # 字幕源择流：初始以构造注入的 ``tts_engine`` 是否在位为判据——有引擎时
        # 本管线订阅 ``tts.utterance.*`` 让字幕跟随播放、派发直出停用；无引擎时
        # 保持派发直出。启动结果可修正这一裁决：``start()`` 降级关闭 TTS 后跟随
        # 源失去事件生产者，此时解绑跟随器、回切直出（两模式仍互斥，任一时刻
        # 只有一种生效）；启动完成后择流定死，运行期不再变动。裁决在本组件完成，
        # 组合根不再做参数塑形。
        self._subtitle_follows_playback = tts_engine is not None
        self._playback_subtitle_handle: Optional[PlaybackSubtitleHandle] = None
        if self._subtitle_follows_playback:
            self._playback_subtitle_handle = bind_playback_subtitle(event_bus, subtitle_service, self._logger)
            if self._playback_subtitle_handle is not None:
                self._logger.info("字幕源已择流：跟随 TTS 播放事件（tts.utterance.*）")
            else:
                self._logger.warning("字幕跟随播放不可用（缺事件总线或字幕服务），字幕不显示")
        else:
            self._logger.info("字幕源已择流：编排层派发直出（无 TTS 引擎）")
        self._utterance_queue: Optional[UtteranceQueue] = None
        # utterance_id 自增计数器（进程内单调；启动时复位为 0，首次自增到 1）
        self._utterance_seq: int = 0
        # 异步扇出任务强引用集合（fire-and-forget 不阻塞决策循环；持有以避免
        # 事件循环的弱引用导致任务被 GC；停止时限期汇合防止悬挂）。
        self._bg_tasks: set = set()
        # 每句话发出后的回调（嘴用它记下她说过的每句话，Planner 的与嘴自己的都算）。
        # 代码直连而不是订阅 streamer.speech：Agent 不订阅自己的输出事件
        self._spoken_listener: Optional[Callable[[str, int], None]] = None
        self._source_spoken_listeners: List[Callable[[str, int, str], None]] = []
        # 已生成未出口的在途台词：进入发言管线、还没经已发声回调记为已说的（主要在等播放空档）。
        # 各出口的近逐字复读守卫在生成时点把它并入比对样本，前一句还在排队时这一句就不会照抄
        # （场115 实证：前一句生成后 7 秒、还在排队未出声，第二句逐字照抄没被守卫看见）
        self._staged: Deque[str] = deque(maxlen=8)
        # 空档占位：一路发言等到嘴空、到它那句排进播放队列之间，别的发言都当嘴还忙。
        # 不占位的话，Planner 那句和嘴的反应同时等到空档时都会放行，嘴那句被挤到后面晚十几秒才出声
        self._slot_claimed = False
        self._slot_free = asyncio.Event()
        self._slot_free.set()
        # 单条语音未实际完播（dropped / failed）时的代码直连回调（参数：utterance_id, status）
        self._undelivered_listener: Optional[Callable[[str, str], None]] = None

    def _spawn(self, coro: Coroutine[Any, Any, Any], *, label: str) -> None:
        """把后台 coroutine 创建并纳入强引用持有（决策循环同步返回，不等待）。

        行为对齐 ``EventBus._background_tasks`` 正典模式：
        - ``RuntimeError``（无事件循环等）→ WARN 返回，不抛
        - 成功则 ``_bg_tasks.add(task)`` + ``add_done_callback`` 自动 ``discard``
        - 非取消导致的未捕获异常 → WARN（异常已吞，不外传）
        """
        try:
            task = asyncio.create_task(coro)
        except RuntimeError as exc:
            self._logger.warning(f"{label} 任务创建失败（已忽略）: err={exc}")
            return

        self._bg_tasks.add(task)

        def _on_done(t: asyncio.Task) -> None:
            self._bg_tasks.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                self._logger.warning(f"{label} 后台任务未捕获异常: err={exc}")

        task.add_done_callback(_on_done)

    def bind_spoken_listener(self, listener: Optional[Callable[[str, int], None]]) -> None:
        """挂上"每句话发出后"的回调：参数是台词与发出时刻（Unix 毫秒）；传 None 摘掉。"""
        self._spoken_listener = listener

    def add_spoken_listener(self, listener: Callable[[str, int, str], None]) -> None:
        """追加带出口来源（``"planner"`` / ``"mouth"`` / ``"game_commentary"``）的已发声回调，供核对流水与已欢迎表同步记录。"""
        self._source_spoken_listeners.append(listener)

    def staged_texts(self) -> List[str]:
        """已生成未出口的在途台词（旧→新）：已进发言管线、还没经已发声回调记为已说的台词。

        复读守卫的比对样本源：台词从生成完成到记为"已说"之间（主要是等播放空档）不进任何
        已说流水，守卫只比已说样本时看不见这段窗口里的话；这里把它单独递出来，等播放的
        台词一记为已说就从暂存移除，不会被重复计入。
        """
        return list(self._staged)

    def _stage(self, text: str) -> None:
        """一句台词进入派发流程时记入在途暂存；同文已在暂存时不重复记。"""
        cleaned = (text or "").strip()
        if cleaned and cleaned not in self._staged:
            self._staged.append(cleaned)

    def _unstage(self, text: str) -> None:
        """派发流程收尾时把这句从在途暂存移除（此刻它要么已记为已说、要么已放弃出口）；没有时不动。"""
        cleaned = (text or "").strip()
        if cleaned in self._staged:
            self._staged.remove(cleaned)

    def _notify_spoken(self, text: str, *, source: str = "planner") -> None:
        ts = now_ms()
        listener = self._spoken_listener
        if listener is not None:
            try:
                listener(text, ts)
            except Exception as exc:  # noqa: BLE001 - 旁路记录失败不挡发言
                self._logger.warning(f"发言回调失败（已忽略）: {exc}", exc=True)
        for source_listener in self._source_spoken_listeners:
            try:
                source_listener(text, ts, source)
            except Exception as exc:  # noqa: BLE001 - 旁路记录失败不挡发言
                self._logger.warning(f"带来源发言回调失败（已忽略）: {exc}", exc=True)

    # -----只读状态（只读观察者 / 测试）-----

    @property
    def tts_enabled(self) -> bool:
        """TTS 下游管线当前是否启用（降级后为 False）。"""
        return self._tts_enabled

    @property
    def utterance_queue(self) -> Optional[UtteranceQueue]:
        """编排队列实例（未启动 / 降级时为 None）。"""
        return self._utterance_queue

    @property
    def utterance_seq(self) -> int:
        """utterance_id 计数器当前值（只读观察者用）。"""
        return self._utterance_seq

    # ==================================================================
    # 生命周期（TTS 编排队列自持）
    # ==================================================================

    async def start(self) -> None:
        """启动发言管线：仅在 TTS 显式启用且引擎注入时构造队列；
        否则保持禁用（决策循环行为与管线关闭时一致：只读 result.success，
        不消费 result.content）。启动失败降级为关闭（fail-soft），降级时
        若字幕处于跟随模式则解绑跟随器并回切派发直出——跟随源失去事件
        生产者，不回切字幕会全哑。
        """
        if not self._tts_enabled:
            return
        if self._tts_engine is None:
            self._logger.warning("TTS 已启用但未注入 tts_engine，发言管线降级为关闭")
            self._tts_enabled = False
            return
        try:
            engine = self._tts_engine

            async def _speak(
                text: str,
                utterance_id: Optional[str] = None,
                emotion: Optional[str] = None,
                emotion_intensity: Optional[float] = None,
            ) -> None:
                """编排队列 → TTS 引擎的 speak 适配器。"""
                await engine.handle_speech(
                    text,
                    utterance_id=utterance_id,
                    emotion=emotion,
                    emotion_intensity=emotion_intensity,
                )

            self._utterance_queue = UtteranceQueue(
                speak=_speak,
                event_bus=self._event_bus,
                logger_name="StreamerAgent.UtteranceQueue",
                max_queue=self._speech_max_queue,
                render_timeout_ms=self._speech_render_timeout_ms,
                on_undelivered=self._notify_undelivered,
                can_cancel_before_playback=getattr(engine, "can_cancel_before_playback", None),
                prepare_speech=getattr(engine, "prepare_speech", None),
                play_prepared=getattr(engine, "play_prepared", None),
                discard_prepared=getattr(engine, "discard_prepared", None),
            )
            await self._utterance_queue.start()
        except Exception as exc:
            self._logger.warning(f"启动发言管线失败，已降级为关闭: {exc}")
            self._utterance_queue = None
            self._tts_enabled = False
            self._fallback_subtitle_to_direct()

    def _fallback_subtitle_to_direct(self) -> None:
        """字幕跟随模式回切派发直出（TTS 管线降级关闭后跟随源失去事件生产者）。

        解绑 ``tts.utterance.*`` 订阅、翻转择流标志使派发直出恢复生效；
        两模式保持互斥。已在直出模式（未绑定跟随器）时无事可做。
        """
        if not self._subtitle_follows_playback:
            return
        unbind_playback_subtitle(self._event_bus, self._playback_subtitle_handle, self._logger)
        self._playback_subtitle_handle = None
        self._subtitle_follows_playback = False
        self._logger.warning("TTS 管线已降级关闭，字幕从跟随播放回切为派发直出")

    async def wait_idle(self, *, timeout_ms: int) -> bool:
        """等播放队列把已派发的台词播完（队列空且当前句播完），最多 ``timeout_ms``；返回是否等到。

        下播整理前、Agent 停止前调用：她最后几句（道别、"下次继续……"）常排在队尾，
        先让它们真的播出去，整理和停队列才往下走。TTS 关闭或启动降级时没有播放队列，
        没有要等的，立即返回 True；等满上限仍没播完返回 False，是否照常往下走由调用方决定。
        """
        queue = self._utterance_queue
        if queue is None:
            return True
        return await queue.wait_idle(timeout_ms=timeout_ms)

    async def stop(self) -> None:
        """停止发言管线：先停 TTS 队列，再汇合在飞扇出任务；可重复调用。

        顺序：``utterance_queue.stop()`` → ``wait_for(gather(_bg_tasks))``。
        队列 worker 持有的 invoke 会先被取消，剩余扇出（业务事件 / 字幕）
        在 2 秒内汇合；超时 WARN 不抛，避免阻塞停止流程。
        """
        if self._utterance_queue is not None:
            try:
                await self._utterance_queue.stop()
            except Exception as exc:
                self._logger.warning(f"停止发言管线失败: {exc}")
            self._utterance_queue = None

        if self._bg_tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*self._bg_tasks, return_exceptions=True),
                    timeout=2.0,
                )
            except asyncio.TimeoutError:
                self._logger.warning(f"停止时仍有 {len(self._bg_tasks)} 个后台扇出任务未汇合（timeout=2.0s）")
            except Exception as exc:
                self._logger.warning(f"汇合后台扇出任务失败: {exc}")

    # ==================================================================
    # 派发入口
    # ==================================================================

    def _next_utterance_id(self) -> str:
        """生成下一个 utterance_id（格式 ``utt_{epoch_ms}_{seq}``）。

        自增计数器在 ``__init__`` 中初始化为 0，首次调用返回 seq=1。
        seq 是进程内单调递增，保证同场内 utterance_id 唯一。
        """
        self._utterance_seq += 1
        return f"utt_{now_ms()}_{self._utterance_seq}"

    def bind_undelivered_listener(self, listener: Optional[Callable[[str, str], None]]) -> None:
        """接线语音未实际完播（``dropped`` / ``failed``）的直连回调；传 None 摘掉。"""
        self._undelivered_listener = listener

    def _notify_undelivered(self, utterance_id: str, status: str) -> None:
        """将播放队列上报的未送达状态转发给已绑定监听器；异常隔离不阻断队列。"""
        listener = self._undelivered_listener
        if listener is None or not utterance_id:
            return
        try:
            listener(utterance_id, status)
        except Exception as exc:  # noqa: BLE001 - 旁路回调失败不阻断发言管线
            self._logger.warning(
                f"未送达回调执行异常（已忽略）: utterance_id={utterance_id}, status={status}, err={exc}",
                exc=True,
            )

    async def purge_stale_commentary(
        self,
        *,
        before_or_at_ms: Optional[int] = None,
        reason: str = "death_stale_commentary",
    ) -> List[str]:
        """清理播放队列中尚未开始合成的过时普通实况解说（绝不触碰 ``mouth`` 急报、观众回复或死后新解说）。"""
        queue = self._utterance_queue
        if queue is None:
            return []
        return await queue.drop_stale_pending(
            sources=("game_commentary",),
            max_priority=SPEECH_PRIORITY_NORMAL,
            before_or_at_ms=before_or_at_ms,
            reason=reason,
        )

    async def _enqueue_paragraph(
        self,
        utterance_id: str,
        text: str,
        *,
        priority: int = 0,
        emotion: Optional[str] = None,
        emotion_intensity: Optional[float] = None,
        source: str = "",
    ) -> None:
        """决策台词入播放队列；超预算的长台词在句末标点处拆成多段逐段合成。

        预算内（或预算设 0 关闭拆分）维持单请求行为：同一 utterance_id 一次
        入队、不带段落号。拆段时首段沿用原 utterance_id，后续段派生
        ``_pN`` 编号（字幕引用行对该形态按基编号回退查询），所有段共用段落号
        ``segment=原 utterance_id``——正在播的段被更急台词插断时余段随段落
        作废（沿用队列既有机制）；情绪、优先级与来源各段相同。业务事件与
        字幕仍整段一次，拆段只发生在本层。
        """
        queue = self._utterance_queue
        if queue is None:
            return
        segments = split_synthesis_segments(text, self._speech_max_units_per_request)
        if len(segments) <= 1:
            await queue.enqueue(
                utterance_id,
                text,
                priority=priority,
                emotion=emotion,
                emotion_intensity=emotion_intensity,
                source=source,
            )
            return
        for index, segment_text in enumerate(segments):
            segment_utterance_id = utterance_id if index == 0 else f"{utterance_id}_p{index + 1}"
            await queue.enqueue(
                segment_utterance_id,
                segment_text,
                priority=priority,
                emotion=emotion,
                emotion_intensity=emotion_intensity,
                source=source,
                segment=utterance_id,
            )

    async def _preempt_queue(
        self,
        queue: UtteranceQueue,
        *,
        priority: int,
        allow_hard_interrupt: bool,
    ) -> bool:
        """高优发言入队前按两级打断规则清理低优语音。

        - 二级硬打断：仅当显式开启 ``allow_hard_interrupt=True`` 且 ``priority >= SPEECH_PRIORITY_EMERGENCY``
          时触发，掐断当前正在播放的 P0 低优条目（绝不硬打断 P1 高光或 P2 观众回复）；触发成功后
          内部已顺带清理待播低优队列，未触发则继续走一级打断；
        - 一级打断：只要 ``priority > SPEECH_PRIORITY_NORMAL``，清理所有尚未开播且优先级低于本次
          发言的待播条目（在播段落余句走 ``segment_interrupted``，其余走 ``priority_preempted``）。

        Returns:
            是否实际执行了二级硬打断（调用方据此跳过句间留白 ``gap_ms``，立刻接播极急台词）。
        """
        if allow_hard_interrupt and priority >= SPEECH_PRIORITY_EMERGENCY:
            hard_cut = await queue.hard_interrupt_playing(
                priority,
                max_victim_priority=SPEECH_PRIORITY_NORMAL,
            )
            if hard_cut:
                return True
        if priority > SPEECH_PRIORITY_NORMAL:
            await queue.interrupt_lower_priority(priority)
        return False

    async def dispatch(
        self,
        reply_payload: Any,
        *,
        target_user_id: Optional[str] = None,
        reply_to_message_id: Optional[str] = None,
        reply_quote: Optional[ReplyQuote] = None,
        round_id: str = "",
        live_session_id: int = 0,
        memory_refs: Optional[Sequence[str]] = None,
        reply_player: Tuple[str, str] = ("", ""),
        before_emit: Optional[Callable[[str], Awaitable[Optional[str]]]] = None,
        priority: int = SPEECH_PRIORITY_NORMAL,
        allow_hard_interrupt: bool = False,
        source: str = "planner",
    ) -> Optional[Tuple[str, str, str]]:
        """消费 reply 结构化结果并触发下游管线（决策循环安全：永不抛异常）。

        Args:
            reply_payload: ``ToolExecutionResult.structured_content``（dict），
                形态 ``{speech, emotion}``；emotion 为
                ``{"name": str, "intensity": float}``（name 必为合法枚举值、
                intensity 已 clamp，由 replier 保证）。
            target_user_id: 本次回复的观众 user_id（可选；透传到
                ``streamer.speech`` 业务事件，None 表示主动发言/无特定对象）。
            reply_to_message_id: 本次回复所指向弹幕的 message_id（可选；
                来自 Planner 决策输出，透传到发言事件并落库为互动关联）。
            reply_quote: 本次回复的引用弹幕（发送者昵称 + 原文，可选）；
                透传到发言事件与字幕 show 链，字幕小部件显示引用行用，
                None 表示无回复目标/未解析到。
            round_id: 决策轮次 ID（可选；透传到 ``streamer.speech`` 事件供
                观察器把发言卡与该轮思考过程成组）。
            memory_refs: 这句点名用了哪几条旧事（记忆编号文本，如 约#7；落库为
                记忆引用列，供"用上即停"与复盘核对）。
            reply_player: 这句在回应游戏里的哪位玩家，(游戏, UUID)：Planner 点名回应的、或本回合唯一在游戏公屏
                开口又正是她在回的那位；落库时记成在回应他，否则两个空串。
            live_session_id: 这句台词归属的场次主键。0（常规路径）= 交给场次
                盖章拦截器按进行中场次补；收播道别那一轮场次已结算、拦截器解析
                不到，由调用方给出刚结束那一场的编号——拦截器只补 0、不覆盖非 0
                值，记录器按这个编号把道别句落进那一场。

        Returns:
            ``(speech, emotion, utterance_id)`` 三元组（speech 为空或输入
            非 dict 时返回 None）。

        行为契约：
        - 非 dict 输入 → WARN 日志 + 直接返回（决策循环不受影响）
        - TTS 未启用 → 仍发布 ``streamer.speech`` 业务事件（存储落库由 StorageRecorder 订阅完成）
          （TTS 启用与否与主播发言业务事实正交；下游消费者仅依赖业务事件）
        - speech 非空 → 生成 utterance_id + 发布业务事件 + 写入历史；TTS 启用时
          复用同一 utterance_id 入 TTS 队列（与 ``tts.utterance.*`` 共用关联键；
          超预算长台词拆成多段逐段合成，后续段用 ``_pN`` 派生编号，见
          :meth:`_enqueue_paragraph`）
        - TTS 启用且开启发言等播放（wait_playback）→ 业务事件发出前先等
          未播积压降到 ``max_pending`` 及以内（背压：默认 1 = 播放中允许下一句
          先排队；0 = 旧行为等队列排空）；等待超时 fail-open 放行，
          TTS 关闭/降级/开关关闭时直接放行
        - 业务事件同步 await 发出，先于本轮 ``planner.decision`` 与 idle 状态——
          观察端时间线按实际发生顺序渲染依赖该先后关系
        - emotion 随业务事件发布，由虚拟形象适配器订阅反射（本管线不做情绪扇出）
        """
        if not isinstance(reply_payload, dict):
            self._logger.warning(f"reply structured_content 非 dict，跳过发言管线: {type(reply_payload).__name__}")
            return None

        speech = reply_payload.get("speech", "")
        emotion = reply_payload.get("emotion", {})

        # 书面标点规范化：无论回复器写了什么，出声、字幕与落库文本统一在此换成口语标点
        cleaned_speech = normalize_spoken_punctuation(speech.strip()) if isinstance(speech, str) else ""
        # 情绪契约：replier 保证 emotion 为 {name, intensity} 且 name 已降级为
        # 合法枚举值（缺失→neutral）、intensity 已 clamp——此处规范化后透传，
        # 使 ``streamer.speech`` 事件的 emotion/emotion_intensity 必有值；
        # 键缺失时按生产者同款语义取 neutral / 0.5（dispatch 永不抛异常边界）。
        emotion_obj = emotion if isinstance(emotion, dict) else {}
        cleaned_emotion = str(emotion_obj.get("name") or "").strip() or "neutral"
        try:
            cleaned_emotion_intensity = min(1.0, max(0.0, float(emotion_obj.get("intensity", 0.5))))
        except (TypeError, ValueError):
            cleaned_emotion_intensity = 0.5

        # speech 非空：先按优先级执行一级/二级打断与背压等待，
        # 再发布业务事件 + 写历史（与 TTS 启用与否正交），TTS 启用时复用
        # 同一 utterance_id 入 TTS 队列。
        if cleaned_speech:
            # 这句已受理、还没记为已说：先入在途暂存再等播放空档，并发的生成在守卫比对时看得见它；
            # 派发收尾（已记为已说或出口前被拦）时从暂存移除。
            # 出口前核对可能改写台词：暂存条目按受理时的原文移除，改写后的文本由已发声回调另记
            staged_text = cleaned_speech
            self._stage(staged_text)
            try:
                if self._tts_enabled and self._utterance_queue is not None:
                    await self._preempt_queue(
                        self._utterance_queue,
                        priority=priority,
                        allow_hard_interrupt=allow_hard_interrupt,
                    )
                claimed = await self._wait_for_playback_slot()
                try:
                    # 占住播放空档后、真正发出业务事件前做最后一道核对：拦截等前一句播放期间被嘴抢先说完或推翻的旧话
                    if before_emit is not None:
                        revised = await before_emit(cleaned_speech)
                        cleaned_speech = (
                            normalize_spoken_punctuation(revised.strip()) if isinstance(revised, str) else ""
                        )
                        if not cleaned_speech:
                            return None
                    utterance_id = self._next_utterance_id()
                    await self._emit_streamer_speech(
                        utterance_id,
                        cleaned_speech,
                        cleaned_emotion,
                        cleaned_emotion_intensity,
                        target_user_id,
                        reply_to_message_id=reply_to_message_id,
                        reply_quote=reply_quote,
                        round_id=round_id,
                        llm_request_id=reply_payload.get("llm_request_id"),
                        live_session_id=live_session_id,
                        memory_refs=list(memory_refs or ()),
                        reply_player=reply_player,
                        priority=priority,
                        source=source,
                    )
                    self._schedule_subtitle_show(cleaned_speech, utterance_id, reply_quote=reply_quote)
                    self._notify_spoken(cleaned_speech, source=source)
                    if self._tts_enabled and self._utterance_queue is not None:
                        await self._enqueue_paragraph(
                            utterance_id,
                            cleaned_speech,
                            priority=priority,
                            emotion=cleaned_emotion,
                            emotion_intensity=cleaned_emotion_intensity,
                            source=source,
                        )
                finally:
                    if claimed:
                        self._release_slot()
                return cleaned_speech, cleaned_emotion, utterance_id
            finally:
                self._unstage(staged_text)

        return None

    async def dispatch_reaction(
        self,
        speech: str,
        *,
        emotion: str,
        emotion_intensity: float,
        wait_ms: int,
        gap_ms: int = 0,
        priority: int = 5,
        allow_hard_interrupt: bool = False,
        round_id: str = "",
        llm_request_id: Optional[str] = None,
        on_started: Optional[Callable[[], None]] = None,
        scene_token: Optional[SceneToken] = None,
        follow_ups: Sequence[Tuple[str, str]] = (),
    ) -> Optional[str]:
        """嘴的发声方式：前面还有话没播完时最多等 ``wait_ms``，等不到整句作废；能出声的插到其他待播台词前面。

        和 :meth:`dispatch` 的区别：dispatch 等待超时照样放行（发言总要发），而突发反应过了时效
        就不该再说。作废发生在业务事件发出之前，记录里不会留下"说了却没出声"的台词。
        前面那句刚播完时再空 ``gap_ms`` 才出声，两句不挤在一起；空完重新看一眼，空档已经被
        Planner 那句占了，就在剩下的时间里接着等。``wait_ms`` 从调用时算起，总共只等这么久。

        ``on_started`` 在这句轮到播放、交给 TTS 的那一刻调用（TTS 关着时就是发出的那一刻），
        即时反应用它记录延迟。若等待期间 ``scene_token`` 已作废（现场已变），整句不再派发。

        ``follow_ups`` 是紧跟在后面的几句 ``(台词, 情绪)``：情绪在一次反应里转了，就拆成几句、
        每句带自己的情绪。它们和第一句同一个段落号排在后面，各发一条发言事件并标
        ``emotion_at_playback``，形象等轮到那句播放时再切表情；被更急的台词插断时剩下的
        句子随段落作废。没有语音播放时没有"轮到那句"的时刻可对齐，几句合成一句发出，
        情绪取第一句的。

        Returns:
            本句的 utterance_id；空台词或作废时返回 None。
        """
        # 书面标点规范化：嘴的突发反应与 Planner 发言同走这一出口，出声与字幕统一无书面标点
        text = normalize_spoken_punctuation(speech.strip())
        if not text or (scene_token is not None and scene_token.invalidated):
            return None
        queue = self._utterance_queue
        playing = self._tts_enabled and queue is not None
        follow = [
            (normalize_spoken_punctuation(line.strip()), mood) for line, mood in follow_ups if line and line.strip()
        ]
        if follow and not playing:
            text += "".join(line for line, _ in follow)
            follow = []
        # 这句已受理、还没记为已说：先入在途暂存再等前一句播完，并发的生成在守卫比对时看得见它；
        # 派发收尾（已记为已说或等不到空档作废）时从暂存移除
        self._stage(text)
        try:
            claimed = False
            if self._tts_enabled and queue is not None:
                hard_cut = await self._preempt_queue(
                    queue,
                    priority=priority,
                    allow_hard_interrupt=allow_hard_interrupt,
                )
                # 刚掐断在播 P0 的极急反应必须立刻接播，跳过句间留白 gap_ms，避免空等并防止被普通发言插队
                effective_gap_ms = 0 if hard_cut else gap_ms
                claimed = await self._claim_slot(timeout_ms=max(1, wait_ms), gap_ms=effective_gap_ms)
                if not claimed:
                    self._logger.info(f"反应等不到前一句播完（>{wait_ms}ms），整句作废: {text[:30]}")
                    return None
            try:
                if scene_token is not None and scene_token.invalidated:
                    self._logger.info("等前一句播完期间现场已变，撤回即时反应")
                    return None
                utterance_id = self._next_utterance_id()
                await self._emit_streamer_speech(
                    utterance_id,
                    text,
                    emotion,
                    emotion_intensity,
                    round_id=round_id,
                    llm_request_id=llm_request_id,
                    priority=priority,
                    source="mouth",
                )
                # 字幕直出模式下整段一次显示（跟随播放模式由 tts 事件逐句驱动，这里不出字）
                self._schedule_subtitle_show(text + "".join(line for line, _ in follow), utterance_id)
                self._notify_spoken(text, source="mouth")
                if playing:
                    assert queue is not None  # noqa: S101 playing 已判定
                    # 整段共用同一个场景失效令牌，入队后才换场时，未播的余句也能随之撤回。
                    segment = utterance_id if follow else ""
                    await queue.enqueue(
                        utterance_id,
                        text,
                        priority=priority,
                        segment=segment,
                        on_start=on_started,
                        invalidated=scene_token,
                        source="mouth",
                    )
                    for line, mood in follow:
                        follow_id = self._next_utterance_id()
                        await self._emit_streamer_speech(
                            follow_id,
                            line,
                            mood,
                            emotion_intensity,
                            round_id=round_id,
                            llm_request_id=llm_request_id,
                            emotion_at_playback=True,
                            priority=priority,
                            source="mouth",
                        )
                        self._notify_spoken(line, source="mouth")
                        await queue.enqueue(
                            follow_id, line, priority=priority, segment=segment, source="mouth", invalidated=scene_token
                        )
                elif on_started is not None:
                    on_started()
            finally:
                if claimed:
                    self._release_slot()
            return utterance_id
        finally:
            self._unstage(text)

    def _slot_taken(self) -> bool:
        """嘴是否被占着：前一句还在合成或播放、队里还有待播的，或者另一路发言已经占下了空档。"""
        queue = self._utterance_queue
        return self._slot_claimed or (queue is not None and queue.busy)

    async def _claim_slot(
        self,
        *,
        timeout_ms: Optional[int],
        gap_ms: int = 0,
        max_pending: Optional[int] = None,
    ) -> bool:
        """等到可以出声并占下这个空档；超时返回 False，不占位。

        判定空闲与占位之间没有 await：两路发言同时等到空档时只有先判定的那路占得到，另一路接着等
        （占位那路的台词入队后队列变忙，后到的那路再等这一句播完）。``gap_ms``：等过前一句时再空
        这么久才开口，空完重新判定一次。``timeout_ms=None`` 表示不限时。

        ``max_pending``：放行谓词（"欠一句"）——未播积压 ≤ ``max_pending`` 即视为有空档，
        当前句在播不算占用；None = 旧语义（等嘴完全空，队列排空且当前句播完）。
        """
        deadline = None if timeout_ms is None else now_ms() + timeout_ms
        waited = False
        while True:
            queue = self._utterance_queue
            if max_pending is None:
                free = not self._slot_taken()
            else:
                free = not self._slot_claimed and (queue is None or queue.size <= max_pending)
            if free:
                if waited and gap_ms > 0:
                    waited = False
                    await asyncio.sleep(gap_ms / 1000.0)
                    continue
                self._slot_claimed = True
                self._slot_free.clear()
                return True
            remaining = None if deadline is None else deadline - now_ms()
            if remaining is not None and remaining <= 0:
                return False
            waited = True
            if self._slot_claimed or queue is None:
                # 另一路已占下空档、正在发出它那句：等它让出，再回头看队列
                try:
                    await asyncio.wait_for(
                        self._slot_free.wait(), timeout=None if remaining is None else remaining / 1000.0
                    )
                except asyncio.TimeoutError:
                    return False
            elif max_pending is None:
                if not await queue.wait_idle(timeout_ms=remaining):
                    return False
            elif not await queue.wait_pending_capacity(max_pending, timeout_ms=remaining):
                return False

    def _release_slot(self) -> None:
        """占位那路的台词已经入队（或中途出错），让出空档。"""
        self._slot_claimed = False
        self._slot_free.set()

    async def _wait_for_playback_slot(self) -> bool:
        """背压闸：未播的话不超过 ``max_pending``（0 = 旧行为等队列排空）才放行本次发言。

        放行条件不要求队列排空：若要求排空，发言节奏将完全跟随语音播放，
        决策循环单点串行（``_flush_lock``），该等待会把整个"想"的节奏限到"说"的节奏。
        放行条件放宽为"未播的话 ≤ max_pending"（默认 1）：播放期间允许下一句
        先排队，决策不必等嘴念完才有资格出声；限住"想到就说"的过时上界，
        burst 时队满即暂停放行。放行条件任一即跳过等待：开关关闭、TTS
        未启用/降级（无队列）。等待超时 fail-open——发言总是要发，节奏
        错位可接受，丢发言不可接受；超时上限 0 表示不限时（依赖引擎侧
        fail-fast 与 render_timeout 看门狗排空队列）。

        等到了就占下空档（见 :meth:`_claim_slot`）并返回 True，调用方在这句入队后让出；
        跳过等待或超时放行时不占位，返回 False。
        """
        queue = self._utterance_queue
        if not self._speech_wait_playback or not self._tts_enabled or queue is None:
            return False
        timeout_ms = self._speech_wait_timeout_ms
        max_pending = self._speech_max_pending if self._speech_max_pending > 0 else None
        claimed = await self._claim_slot(timeout_ms=timeout_ms if timeout_ms > 0 else None, max_pending=max_pending)
        if not claimed:
            self._logger.warning(f"等待播放空档超时（>{timeout_ms}ms），放行本轮发言（播放继续追赶）")
        return claimed

    # ==================================================================
    # 下游扇出（业务事件同步发出；字幕/TTS 异步扇出不阻塞决策循环）
    # ==================================================================

    async def _emit_streamer_speech(
        self,
        utterance_id: str,
        text: str,
        emotion: str,
        emotion_intensity: float,
        target_user_id: Optional[str] = None,
        reply_to_message_id: Optional[str] = None,
        reply_quote: Optional[ReplyQuote] = None,
        round_id: str = "",
        llm_request_id: Optional[str] = None,
        emotion_at_playback: bool = False,
        live_session_id: int = 0,
        memory_refs: Optional[List[str]] = None,
        reply_player: Tuple[str, str] = ("", ""),
        priority: int = 0,
        source: str = "",
    ) -> None:
        """发布 ``streamer.speech`` 业务事件（同步 await 发出，保证先于轮末决策记录与空闲状态；失败不反噬决策循环）。

        ``live_session_id`` 非 0 时随事件带出（道别句归刚结束的那一场），0 由场次盖章拦截器补。
        ``priority`` / ``source`` 随事件带出发言管线优先级与来源标识，供控制台观测排序。
        """
        event_bus = self._event_bus
        if event_bus is None:
            return
        payload = StreamerSpeechPayload(
            utterance_id=utterance_id,
            round_id=round_id or None,
            live_session_id=live_session_id,
            text=text,
            emotion=emotion,
            emotion_intensity=emotion_intensity,
            target_user_id=target_user_id,
            reply_to_message_id=reply_to_message_id,
            reply_to_user_name=reply_quote.user_name if reply_quote else None,
            reply_to_text=reply_quote.text if reply_quote else None,
            llm_request_id=llm_request_id,
            emotion_at_playback=emotion_at_playback,
            memory_refs=list(memory_refs or ()),
            reply_player_game=reply_player[0],
            reply_player_uuid=reply_player[1],
            priority=priority,
            source=source,
        )

        try:
            await event_bus.emit(
                CoreEvents.STREAMER_SPEECH,
                payload,
                source="streamer_agent.speech",
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 观测事件不阻断决策循环
            self._logger.warning(f"streamer.speech 发布失败（已忽略）: utterance_id={utterance_id}, err={exc}")

    def _schedule_subtitle_show(self, text: str, utterance_id: str, reply_quote: Optional[ReplyQuote] = None) -> None:
        """异步触发字幕推送（异步扇出不阻塞决策循环；任务强引用持有，停止时限期汇合）。

        调用 ``SubtitleService.show(text, utterance_id, reply_quote)``：服务内部并行
        广播到所有已注册 Backend，单 Backend 故障隔离由服务负责，本方法
        只关心"任务跑出去"。与 ``_emit_streamer_speech`` 同模式——
        决策循环同步路径绝不 await 异步操作。字幕跟随播放模式（构造期已
        择流）下不直出——显示/清空由 ``tts.utterance.*`` 订阅驱动，两模式
        互斥。
        """
        service = self._subtitle_service
        if service is None or self._subtitle_follows_playback:
            return

        async def _do_show() -> None:
            try:
                await service.show(text, utterance_id, reply_quote)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 异步背景任务边界
                self._logger.warning(f"字幕 show 异常（已忽略）: utterance_id={utterance_id}, err={exc}")

        self._spawn(_do_show(), label=f"subtitle show (utt={utterance_id})")
