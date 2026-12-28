"""字幕播放事件跟随器（字幕源 = TTS 播放事件）

字幕"一源 → 三面"的播放对齐模式：TTS 引擎在位时，字幕跟随
``tts.utterance.*`` 生命周期——``started`` 把 speech_text 按停顿标点
（逗号/分号/句末标点，顿号与冒号不切、引号内不切）切段建会话但**不出字**；
``tts.utterance.playback_started``（首个音频块写进声卡，播放路径分接发布）
到达才显示第一段，其后把上屏文本切到下一段；``failed`` 照常显示该句全文
（无声音也要给文本，原文由 ``speech_text`` 必选字段承载，不分段）；
``finished`` 清空。字幕与声音同锚：出声前字幕保持空窗，不领先语音。
各事件的链级顺序、缺席与作废约定见 docs/architecture/event-system.md
〈语音播放链时序契约〉节，本 docstring 只写本模块的消费纪律。

首段显示与估算时钟同锚"真正出声"：流式引擎的 started 在合成前发布，从
started 到真正出声隔着合成首块延迟加声卡预缓冲（量级可达数秒），首段若
在 started 就上屏会领先语音、观众先看字后听声。playback_started 到达时
才显示第一段并起跑估算。出声信号缺席（播放分接未挂/整句无声）时首段由
兜底定时显示（``_FIRST_SHOW_FALLBACK_MS``）：超时出字但不起跑估算（没有
出声事实就没有可信零点），字幕停在第一段，由 ``failed``（显全文）与
``finished``（清空）兜底收尾。

段切换的计时用**说话进度钟**而非墙钟：从 playback_started 起累计"实际
在说话"的时长——每收到一条句边界事件（无论该事件是否推进段），从墙钟
差里扣掉事件携带的停顿时长（``gap_duration_ms``）。沉默是沉默，是否切段
是另一回事：不扣停顿的估算会把停顿当成说话，语速先验被系统性拉高，切
换时刻逐段漂移。段切换的信号有两路：

- **句边界事件**（``tts.utterance.sentence_boundary``）：播放路径静音检测
  在停顿结束（声音恢复）时发布，事件时刻即真实切换点，天然对齐。停顿数
  与文本段数不保证一致——凑块停顿、字间碎停顿也报，按序硬配会把文本段
  提前耗尽、字幕跑在语音前面，故事件须过**说话量闸门**：当前段"已说话
  量"（事件时刻 − 段锚点 − 期间已扣停顿）不足"预计说话量"（段字数 × 语
  速）减容差（``_BOUNDARY_EARLY_TOLERANCE_MS``）的碎停顿拒绝（段不消耗），
  不足量的真停顿（上一段确实讲了这么久）照常采纳。每句第一次切段豁免
  此闸（只受最短显示闸约束）：校准前语速先验不可信，拒真首边界会整句连
  锁错位；误纳碎停顿只提前一段，下一真边界在进度钟下自愈；
- **估算兜底定时**：防"检测不工作导致字幕卡在第一段"——按当前段预计说
  话量（段字数 × 语速，初值 160ms/字、由已采纳边界的实测说话量在线校准）
  加停顿余量（``_TIMER_PAUSE_ALLOWANCE_MS``）换算成墙钟时长建定时，事件
  先到取消定时、被拒则据已扣停顿重排；定时到点但边界事件还没到 → 照切
  （估算节奏）。定时语速取校准值与先验的较大者（保守值）：早切会让边界
  与文本段的按序配对连环错位且不能自愈，晚切只损失兜底节奏，宁可晚切不
  早切。检测工作 = 事件精确对齐，检测失效 = 估算节奏 + 余量（此时进度钟
  与墙钟重合），任何情况下观众都能看到全部文本。定时另受停顿事件对挂起：
  ``tts.utterance.pause_started``（静音攒到检测阈值）一到就撤定时，
  ``tts.utterance.pause_ended``（声音恢复）再重挂——句间缓冲节流会把停顿
  拉长到数秒，静音里墙钟到点会把下一段提前上屏；这对事件与句边界同源，
  分接未挂时同样缺席，缺席时（检测失效）定时行为不受影响。

两道闸共用最短段显示时长（``_MIN_SEGMENT_SHOW_MS``，墙钟）：当前段上屏
不足该时长不切，防细段闪切。

引用弹幕（本句在回复谁的哪条发言）不随 ``tts.utterance.*`` 走：跟随器
额外订阅 ``streamer.speech``，按 utterance_id 记住该句的回复目标
（有界映射，旧条目按先后挤出），显示每段字幕时反查带上——杂谈档分段
连播时派生编号（基编号加 ``_pN`` 后缀）回退基编号查。发言事件先于语音
合成发布，而合成首块延迟远大于事件总线一次后台派发，"先记后查"时序
天然成立。派发直出模式不经本模块，引用随 ``show`` 调用显式携带。

择源在装配期完成（有 TTS 引擎 → 本跟随器；无 → 编排层派发直出），
两种模式互斥，非两套源同时跑。
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.speech import StreamerSpeechPayload
from src.modules.events.payloads.utterance import (
    UtteranceFailedPayload,
    UtteranceFinishedPayload,
    UtterancePlaybackPauseEndedPayload,
    UtterancePlaybackPauseStartedPayload,
    UtterancePlaybackStartedPayload,
    UtteranceSentenceBoundaryPayload,
    UtteranceStartedPayload,
)
from src.modules.logging import ModuleLogger
from src.modules.utils.time_utils import now_ms

from .protocol import ReplyQuote

# 停顿标点集合：句末标点（含叠用省略号/叠用叹号等）与句内停顿（逗号/分号）；
# 切分点下沉到逗号级——真机上按句末标点切段过粗（"一逗到底"句整句不换行），
# 且播放路径静音检测对逗号停顿同样报边界，段数须与边界数同量级；段尾标点不显示
_CLAUSE_SPLIT_PATTERN = re.compile(r"[，,；。！？…]+")
# 引号配对表：开引号 → 对应闭引号；引号内的停顿标点不切（对话内的逗号不是字幕分段的停顿）
_QUOTE_CLOSERS = {"“": "”", "『": "』", "「": "」", '"': '"'}
# 最短段显示时长（墙钟）：逗号级切分后单段变短，切早了画面闪切；
# 估算定时与边界事件消费共用此下限
_MIN_SEGMENT_SHOW_MS = 800
# 兜底语速估算初值：每字约 160ms。这是纯说话口径的先验（进度钟已把停顿
# 扣掉），初值只在语速校准起算前使用
_FALLBACK_MS_PER_CHAR = 160
# 说话量闸门容差：边界事件到达时当前段"已说话量"（进度钟口径）不足预计
# 说话量减此容差的停顿视为碎停顿（凑块停顿、字间碎停顿），不推进段——
# 按序硬配会把文本提前耗尽，字幕跑在语音前面
_BOUNDARY_EARLY_TOLERANCE_MS = 800
# 兜底定时的停顿余量：定时排程 = 预计剩余说话量 + 此余量。定时只兜"检测
# 失效"（事件路径永远优先），而段间停顿与语速误差都让它系统性早于事件——
# 早切会让边界与文本段的按序配对连环错位且不能自愈，晚切只损失兜底节奏，
# 宁可晚切不早切
_TIMER_PAUSE_ALLOWANCE_MS = 1000
# 语速校准的起算字数：样本太少（首段常只有两三个字）时单段时长换算的语速
# 方差过大，攒够字数才开始用实测语速替换兜底值
_RATE_CALIBRATION_MIN_CHARS = 6
# 出声等待兜底超时：started 后迟迟等不到 playback_started（播放分接未挂/
# 整句无声）时按此超时把第一段兜底上屏——正常句出声在数秒内，兜底被出声
# 事件先行取消；超时值须明显大于正常首声延迟（合成首块+预缓冲），只兜
# 真正没有出声信号的反常路径
_FIRST_SHOW_FALLBACK_MS = 12_000
# 校准语速的上下限：极端样本（异常拖长音的段）不把估算拉到离谱
_MS_PER_CHAR_MIN = 80
_MS_PER_CHAR_MAX = 500
# 回复目标映射的容量上限：只服务"当前正在显示的字幕"，超过即挤掉最早登记的；
# 杂谈档分段派生编号共享基编号条目，不占额外容量
_QUOTE_CACHE_MAX = 64
# 杂谈档分段连播的派生编号后缀（基编号加 _p2 / _p3 …），反查引用时剥掉
_PART_SUFFIX_PATTERN = re.compile(r"_p\d+$")


def split_subtitle_segments(text: str) -> List[str]:
    """按停顿标点把整句字幕切段；段尾标点不显示。

    切分点：逗号/分号/句末标点；顿号（并列）、冒号（引出）不是停顿不切；
    引号内的标点不切（引号配对栈跟踪，引号整体随所在段显示）。
    无任何停顿标点的文本返回单段（整句），调用方按单段处理即维持原行为。
    """
    segments: List[str] = []
    buf: List[str] = []
    quote_closers: List[str] = []
    for ch in text:
        closer = _QUOTE_CLOSERS.get(ch)
        if closer is not None:
            quote_closers.append(closer)
        elif quote_closers and ch == quote_closers[-1]:
            quote_closers.pop()
        if not quote_closers and _CLAUSE_SPLIT_PATTERN.match(ch):
            stripped = "".join(buf).strip()
            if stripped:
                segments.append(stripped)
            buf.clear()
            continue
        buf.append(ch)
    stripped = "".join(buf).strip()
    if stripped:
        segments.append(stripped)
    return segments


class _SegmentSchedule:
    """一句话的分段会话：当前段号与当前段的说话量估算。

    估算按说话进度钟口径：每段预计说话量 = 段字数 × 语速（毫秒/字）。语
    速初值 160ms/字，每次采纳的切换用刚讲完段的"字数 / 实际说话量（进度
    钟差）"在线校准——累计字数过少（单段字数太少时方差大）不用，超出上
    下限截断，防异常样本把估算拉偏。
    """

    def __init__(self, utterance_id: str, segments: List[str]) -> None:
        self.utterance_id = utterance_id
        self.segments = segments
        self.current_index = 0
        # 流式估算的语速（毫秒/字）与在线校准的累计样本
        self.ms_per_char = float(_FALLBACK_MS_PER_CHAR)
        self._calibrated_chars = 0
        self._calibrated_ms = 0
        # 当前段起讲锚：墙钟时刻（日志/核对用）与进度钟读数（说话量差值的基点）
        self.segment_start_wall_ms = 0
        self.segment_start_progress_ms = 0

    def start_segment(self, wall_ms: int, progress_ms: int, *, calibrate: bool = True) -> None:
        """记录当前段起讲锚；默认顺带用刚讲完的一段校准语速。

        校准样本 = 上一段的字数与其实际说话量（切换前后两次进度钟读数之
        差，停顿已被扣掉）；累计字数够起算标准后把语速替换为实测均值。
        ``calibrate=False`` 供兜底定时的切段：定时到点是估算到期而非说话
        事实，把墙钟差当说话量校准会系统性抬高语速，后续真边界被误拒、
        字幕滞后语音数段。
        """
        if calibrate and self.current_index > 0:
            spoken_ms = progress_ms - self.segment_start_progress_ms
            spoken_chars = len(self.segments[self.current_index - 1])
            if spoken_ms > 0 and spoken_chars > 0:
                self._calibrated_ms += spoken_ms
                self._calibrated_chars += spoken_chars
                if self._calibrated_chars >= _RATE_CALIBRATION_MIN_CHARS:
                    self.ms_per_char = min(
                        max(self._calibrated_ms / self._calibrated_chars, float(_MS_PER_CHAR_MIN)),
                        float(_MS_PER_CHAR_MAX),
                    )
        self.segment_start_wall_ms = wall_ms
        self.segment_start_progress_ms = progress_ms

    def next_segment_expected_spoken_ms(self, *, conservative: bool = False) -> Optional[int]:
        """当前段预计说话量（毫秒）；已无下一段时返回 None（无可估算的切换）。

        ``conservative`` 供兜底定时排程使用：语速取校准值与先验的较大者——
        校准被快语速段拉低时短段预计量过小，是定时抢跑事件（早切）的直接
        推手；说话量闸门仍用校准值，不受此项影响。
        """
        next_index = self.current_index + 1
        if next_index >= len(self.segments):
            return None
        rate = max(self.ms_per_char, float(_FALLBACK_MS_PER_CHAR)) if conservative else self.ms_per_char
        return int(len(self.segments[self.current_index]) * rate)

    def spoken_so_far_ms(self, progress_ms: int) -> int:
        """当前段已说话量（毫秒，进度钟口径）。"""
        return progress_ms - self.segment_start_progress_ms

    def advance(self) -> bool:
        """切到下一段；返回是否确实有下一段（False = 文本段已耗尽）。"""
        if self.current_index + 1 >= len(self.segments):
            return False
        self.current_index += 1
        return True


class _LoopScheduler:
    """默认定时器：asyncio 事件循环 call_later；返回取消函数。"""

    def schedule(self, delay_ms: int, callback: Callable[[], None]) -> Callable[[], None]:
        handle = asyncio.get_running_loop().call_later(max(0.0, delay_ms / 1000), callback)
        return handle.cancel


class _PlaybackSubtitleController:
    """字幕分段状态的管理面：会话登记、首段出声显示（超时兜底）、段切换（事件/定时双路）、清理。

    时间口径：``_started_ms`` 是出声锚（playback_started 时刻，进度钟零点），
    ``_paused_total_ms`` 是句边界事件累计扣掉的停顿——墙钟时刻 t 的进度钟
    读数 = t − _started_ms − _paused_total_ms。段切换估算与说话量闸门全部
    用进度钟口径；最短段显示闸单独用墙钟（防闪切看的是观众观感）。
    """

    def __init__(
        self,
        subtitle_service: Any,
        logger: ModuleLogger,
        *,
        now_ms_fn: Callable[[], int] = now_ms,
        scheduler: Any = None,
    ) -> None:
        self._subtitle_service = subtitle_service
        self._logger = logger
        self._now_ms = now_ms_fn
        self._scheduler = scheduler if scheduler is not None else _LoopScheduler()
        self._session: Optional[_SegmentSchedule] = None
        self._started_ms = 0
        # 句边界事件累计扣掉的停顿总量（毫秒）：墙钟差减它得说话进度钟
        self._paused_total_ms = 0
        # 当前段上屏时刻（墙钟）：最短段显示时长的计时锚点
        self._last_switch_ms = 0
        self._cancel_timer: Optional[Callable[[], None]] = None
        # 首段是否已上屏：出声显示与超时兜底两路共用，防迟到出声信号重复显示
        self._first_segment_shown: bool = False
        # 本句是否已处理过一条过了最短显示闸的边界事件：首边界豁免说话量
        # 闸门（校准前语速先验不可信），此后的事件才参与闸门比较
        self._boundary_seen: bool = False
        # 出声等待兜底定时（started 起挂，playback_started 或兜底出字时撤）
        self._cancel_first_show_fallback: Optional[Callable[[], None]] = None
        # utterance_id → 该句回复的观众发言；streamer.speech 订阅登记，
        # 显示每段字幕时反查带上（容量超限挤最早条目）
        self._reply_quotes: Dict[str, ReplyQuote] = {}

    def remember_quote(self, utterance_id: str, quote: ReplyQuote) -> None:
        """登记一句发言的回复目标（streamer.speech 订阅回调的落点）。

        按 utterance_id 覆盖登记；容量超限时按登记先后挤出最早条目。
        """
        if utterance_id in self._reply_quotes:
            del self._reply_quotes[utterance_id]
        self._reply_quotes[utterance_id] = quote
        while len(self._reply_quotes) > _QUOTE_CACHE_MAX:
            oldest = next(iter(self._reply_quotes))
            del self._reply_quotes[oldest]

    def quote_for(self, utterance_id: str) -> Optional[ReplyQuote]:
        """反查一句字幕的回复目标；查不到返回 None（不渲染引用行）。

        分段连播的派生编号（基编号加 ``_pN`` 后缀）在基编号下查不到时
        剥掉后缀回退基编号——几句共用同一次决策的回复目标。
        """
        quote = self._reply_quotes.get(utterance_id)
        if quote is not None:
            return quote
        base_id = _PART_SUFFIX_PATTERN.sub("", utterance_id)
        if base_id != utterance_id:
            return self._reply_quotes.get(base_id)
        return None

    async def on_started(self, payload: UtteranceStartedPayload) -> None:
        self._cancel_session()
        segments = split_subtitle_segments(payload.speech_text)
        if not segments:
            return
        # 出声前不出字：started（合成前发布）只切段建会话并挂出声等待兜底，
        # 首段显示与估算零点都等 playback_started——合成首块延迟+声卡预缓冲
        # 的时长不可预知，先行上屏必领先语音
        self._session = _SegmentSchedule(payload.utterance_id, segments)
        self._first_segment_shown = False
        self._boundary_seen = False
        self._paused_total_ms = 0
        self._arm_first_show_fallback()

    async def on_failed(self, payload: UtteranceFailedPayload) -> None:
        # 运行期逐句降级：合成失败该句照常显示全文（无声音也要给文本），不分段
        self._cancel_session()
        await self._show(payload.speech_text, payload.utterance_id, self.quote_for(payload.utterance_id))

    async def on_finished(self, payload: UtteranceFinishedPayload) -> None:
        self._cancel_session()
        await self._clear()

    async def on_boundary(self, payload: UtteranceSentenceBoundaryPayload) -> None:
        session = self._session
        if session is None or payload.utterance_id != session.utterance_id:
            return  # 无会话 / 已结束 utterance 的迟到事件：丢弃
        if not self._first_segment_shown:
            return  # 首段尚未显示（出声信号缺席的兜底等待中）：无上屏文本可推进
        # 停顿从墙钟差里扣除（无论本事件是否推进段）：沉默是沉默，是否切段
        # 是另一回事——不扣会把停顿算成说话，估算逐段漂移
        event_ms = payload.timestamp_ms
        self._paused_total_ms += payload.gap_duration_ms
        if self._now_ms() - self._last_switch_ms < _MIN_SEGMENT_SHOW_MS:
            # 当前段上屏不足最短时长：早到的边界忽略，段不被提前消耗；
            # 已扣的停顿进入定时重排（排程随真实停顿顺延）
            self._rearm_timer()
            return
        progress_ms = event_ms - self._started_ms - self._paused_total_ms
        # 说话量闸门（首边界豁免）：已说话量不足预计量减容差的停顿是碎停顿
        # （凑块停顿、字间碎停顿），不推进段，估算定时到点照切；够量的真
        # 停顿不受影响，事件时刻即停顿结束点，天然对齐
        if self._boundary_seen:
            expected_ms = session.next_segment_expected_spoken_ms()
            spoken_ms = session.spoken_so_far_ms(progress_ms)
            if expected_ms is not None and spoken_ms < expected_ms - _BOUNDARY_EARLY_TOLERANCE_MS:
                # 拒绝也重排定时：本事件携带的停顿已扣进进度钟，定时据此顺延
                self._rearm_timer()
                return
        self._boundary_seen = True
        self._disarm_timer()
        await self._advance(session, event_ms, progress_ms)

    async def on_playback_started(self, payload: UtterancePlaybackStartedPayload) -> None:
        session = self._session
        if session is None or payload.utterance_id != session.utterance_id:
            return  # 无会话 / 已结束 utterance 的迟到事件：丢弃
        self._disarm_first_show_fallback()
        now = self._now_ms()
        if not self._first_segment_shown:
            # 首段此刻才上屏：与声音同锚，出声前字幕空窗
            self._first_segment_shown = True
            await self._show(session.segments[0], session.utterance_id, self.quote_for(session.utterance_id))
            self._last_switch_ms = now
        # 进度钟零点 = 真正出声时刻：合成首块延迟不计入估算窗口，此刻才起跑
        # （兜底已先出字时此处只补锚零点）；句边界事件其后仍优先接管
        self._started_ms = now
        session.start_segment(now, 0)
        self._disarm_timer()
        self._arm_fallback_timer()

    async def on_pause_started(self, payload: UtterancePlaybackPauseStartedPayload) -> None:
        session = self._session
        if session is None or payload.utterance_id != session.utterance_id:
            return  # 无会话 / 已结束 utterance 的迟到事件：丢弃
        # 静音开始即撤兜底定时：停顿可能被句间缓冲节流拉长到数秒，静音里
        # 墙钟到点会把下一段提前上屏（观众看到的"停顿后字幕错位"）；定时
        # 到声音恢复再重挂，段切换仍由句边界事件承担
        self._disarm_timer()

    async def on_pause_ended(self, payload: UtterancePlaybackPauseEndedPayload) -> None:
        session = self._session
        if session is None or payload.utterance_id != session.utterance_id:
            return  # 无会话 / 已结束 utterance 的迟到事件：丢弃
        if self._first_segment_shown:
            self._arm_fallback_timer()

    def _arm_first_show_fallback(self) -> None:
        """出声等待兜底：playback_started 超时未到就把第一段兜底上屏。

        出声信号缺席（播放分接未挂/整句无声）时观众仍能看到文本；正常句在
        数秒内出声，兜底被出声事件先行取消。兜底出字不起跑估算——没有出声
        事实就没有可信零点，段切换维持"停在第一段"。
        """

        def _fire() -> None:
            if self._session is not None:
                asyncio.get_running_loop().create_task(self._show_first_segment_now())

        self._cancel_first_show_fallback = self._scheduler.schedule(_FIRST_SHOW_FALLBACK_MS, _fire)

    def _disarm_first_show_fallback(self) -> None:
        if self._cancel_first_show_fallback is not None:
            try:
                self._cancel_first_show_fallback()
            except Exception as exc:  # noqa: BLE001 - 装饰性路径边界
                self._logger.debug(f"出声等待兜底定时取消失败（已忽略）: {exc}")
            self._cancel_first_show_fallback = None

    async def _show_first_segment_now(self) -> None:
        """兜底出字：显示第一段；迟到的出声信号随后到达时只补锚零点不重复显示。"""
        session = self._session
        if session is None or self._first_segment_shown:
            return
        self._first_segment_shown = True
        await self._show(session.segments[0], session.utterance_id, self.quote_for(session.utterance_id))
        self._last_switch_ms = self._now_ms()

    def _rearm_timer(self) -> None:
        """撤下并按当前状态重排兜底定时（边界事件被拒绝路径的收尾动作）。"""
        self._disarm_timer()
        self._arm_fallback_timer()

    def _arm_fallback_timer(self) -> None:
        """按当前段预计说话量 + 停顿余量重排兜底定时；已耗尽段时不再建。

        预计剩余说话量（进度钟口径，语速取保守值）加停顿余量换算成墙钟延
        时，并抬到最短段显示时长的剩余量。检测失效时进度钟与墙钟重合，定
        时打在预计说话量 + 余量上——比估算节奏晚一个余量，但保证不早切。
        """
        session = self._session
        if session is None:
            return
        expected_ms = session.next_segment_expected_spoken_ms(conservative=True)
        if expected_ms is None:
            return
        now = self._now_ms()
        progress_ms = now - self._started_ms - self._paused_total_ms
        remaining_spoken_ms = expected_ms + _TIMER_PAUSE_ALLOWANCE_MS - session.spoken_so_far_ms(progress_ms)
        remaining_show_ms = _MIN_SEGMENT_SHOW_MS - (now - self._last_switch_ms)
        delay_ms = max(remaining_spoken_ms, remaining_show_ms, 0)
        if delay_ms <= 0:
            return

        def _fire() -> None:
            # 定时到点但句边界事件还没到：照切（估算兜底节奏）；
            # 切段要 await 字幕写入，调度回事件循环异步执行
            if self._session is session:
                asyncio.get_running_loop().create_task(self._fire_timer_advance(session))

        self._cancel_timer = self._scheduler.schedule(delay_ms, _fire)

    async def _fire_timer_advance(self, session: _SegmentSchedule) -> None:
        """兜底定时到点的切段：以当前墙钟与进度钟落点推进（估算节奏）。"""
        now = self._now_ms()
        progress_ms = now - self._started_ms - self._paused_total_ms
        await self._advance(session, now, progress_ms, from_boundary=False)

    def _disarm_timer(self) -> None:
        if self._cancel_timer is not None:
            try:
                self._cancel_timer()
            except Exception as exc:  # noqa: BLE001 - 装饰性路径边界
                self._logger.debug(f"字幕兜底定时取消失败（已忽略）: {exc}")
            self._cancel_timer = None

    async def _advance(
        self, session: _SegmentSchedule, wall_ms: int, progress_ms: int, *, from_boundary: bool = True
    ) -> None:
        """推进到下一段：落点 = 事件时刻（停顿结束点）或定时到点时刻。

        ``from_boundary=False``（兜底定时的切段）顺带把首边界豁免标记为已
        消耗：豁免只属于本句第一次切段，切段若由定时完成，其后到达的同
        一停顿的真边界须按普通闸门比对——否则该边界凭豁免再切一段，同
        一次停顿被消费两次，其后全部错位。定时切段也不校准语速（见
        ``start_segment``）。
        """
        self._boundary_seen = True
        if not session.advance():
            self._cancel_session()
            return
        await self._show(
            session.segments[session.current_index],
            session.utterance_id,
            self.quote_for(session.utterance_id),
        )
        self._last_switch_ms = wall_ms
        session.start_segment(wall_ms, progress_ms, calibrate=from_boundary)
        self._arm_fallback_timer()

    def _cancel_session(self) -> None:
        self._disarm_timer()
        self._disarm_first_show_fallback()
        self._session = None

    async def _show(self, text: str, utterance_id: str, quote: Optional[ReplyQuote] = None) -> None:
        try:
            await self._subtitle_service.show(text, utterance_id, quote)
        except Exception as exc:  # noqa: BLE001 - 装饰性路径边界
            self._logger.warning(f"字幕 show 异常（已忽略）: utterance_id={utterance_id}, err={exc}")

    async def _clear(self) -> None:
        try:
            await self._subtitle_service.clear()
        except Exception as exc:  # noqa: BLE001 - 装饰性路径边界
            self._logger.warning(f"字幕 clear 异常（已忽略）: err={exc}")


# 跟随器 handler 的总线统一调用形态：EventBus 以 (事件名, payload, 来源) 调用
_SubscriptionHandler = Callable[[str, Any, str], Awaitable[None]]


class PlaybackSubtitleHandle:
    """播放字幕跟随器的订阅句柄：持有本次 bind 建立的 (事件名, handler) 对序列。

    bind 的订阅循环与本句柄共用同一份名单——事件名与 handler 的对应关系只在
    这一处登记，退订按句柄内的对逐条摘除，不再另写一份顺序耦合的事件名清单。
    """

    def __init__(self, subscriptions: Sequence[Tuple[str, _SubscriptionHandler]]) -> None:
        # 冻结为不可变序列：句柄交由消费方长期持有，登记内容不被中途改写
        self._subscriptions: Tuple[Tuple[str, _SubscriptionHandler], ...] = tuple(subscriptions)

    @property
    def subscriptions(self) -> Tuple[Tuple[str, _SubscriptionHandler], ...]:
        """本次订阅的 (事件名, handler) 对序列，顺序与 bind 的订阅顺序一致。"""
        return self._subscriptions


def bind_playback_subtitle(
    event_bus: Optional[EventBus],
    subtitle_service: Any,
    logger: ModuleLogger,
    *,
    now_ms_fn: Callable[[], int] = now_ms,
    scheduler: Any = None,
) -> Optional[PlaybackSubtitleHandle]:
    """订阅 ``tts.utterance.*`` 驱动字幕分段显示/清空 + ``streamer.speech``
    登记回复目标；返回订阅句柄供退订（``unbind_playback_subtitle`` 按句柄
    内登记的 (事件名, handler) 对逐条摘除）。

    handler 内部对 ``SubtitleService.show`` / ``clear`` 与分段会话做异常隔离
    （字幕是装饰性路径，异常吞掉记日志，不影响 TTS 生命周期广播的其他消费者）。

    Args:
        event_bus: 事件总线；None 或 subtitle_service 为 None 时不绑定。
        subtitle_service: 字幕服务（``show(text, utterance_id, reply_quote)`` /
            ``clear()``）。
        logger: 项目门面 logger。
        now_ms_fn: 毫秒时刻入口（可注入假时钟供测试）。
        scheduler: 段切换兜底定时器（``schedule(delay_ms, callback) → cancel``）；
            缺省用 asyncio 事件循环定时。
    """
    if event_bus is None or subtitle_service is None:
        return None
    controller = _PlaybackSubtitleController(subtitle_service, logger, now_ms_fn=now_ms_fn, scheduler=scheduler)

    async def on_started(event_name: str, payload: UtteranceStartedPayload, source: str) -> None:
        await controller.on_started(payload)

    async def on_failed(event_name: str, payload: UtteranceFailedPayload, source: str) -> None:
        await controller.on_failed(payload)

    async def on_finished(event_name: str, payload: UtteranceFinishedPayload, source: str) -> None:
        await controller.on_finished(payload)

    async def on_boundary(event_name: str, payload: UtteranceSentenceBoundaryPayload, source: str) -> None:
        await controller.on_boundary(payload)

    async def on_playback_started(event_name: str, payload: UtterancePlaybackStartedPayload, source: str) -> None:
        await controller.on_playback_started(payload)

    async def on_pause_started(event_name: str, payload: UtterancePlaybackPauseStartedPayload, source: str) -> None:
        await controller.on_pause_started(payload)

    async def on_pause_ended(event_name: str, payload: UtterancePlaybackPauseEndedPayload, source: str) -> None:
        await controller.on_pause_ended(payload)

    async def on_speech(event_name: str, payload: StreamerSpeechPayload, source: str) -> None:
        user_name = payload.reply_to_user_name
        text = payload.reply_to_text
        if not user_name or not text:
            return  # 主动发言 / 未解析到回复目标：无引用可登记
        controller.remember_quote(payload.utterance_id, ReplyQuote(user_name=user_name, text=text))

    # 订阅名单：事件名、handler 与载荷类型在此一处登记，订阅循环与返回的
    # 句柄共用——顺序即订阅顺序，退订按同一份名单逐条摘除
    subscriptions: List[Tuple[str, _SubscriptionHandler, Any]] = [
        (CoreEvents.TTS_UTTERANCE_STARTED, on_started, UtteranceStartedPayload),
        (CoreEvents.TTS_UTTERANCE_FAILED, on_failed, UtteranceFailedPayload),
        (CoreEvents.TTS_UTTERANCE_FINISHED, on_finished, UtteranceFinishedPayload),
        (CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, on_boundary, UtteranceSentenceBoundaryPayload),
        (CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, on_playback_started, UtterancePlaybackStartedPayload),
        (CoreEvents.TTS_UTTERANCE_PAUSE_STARTED, on_pause_started, UtterancePlaybackPauseStartedPayload),
        (CoreEvents.TTS_UTTERANCE_PAUSE_ENDED, on_pause_ended, UtterancePlaybackPauseEndedPayload),
        (CoreEvents.STREAMER_SPEECH, on_speech, StreamerSpeechPayload),
    ]
    for event_name, handler, model_class in subscriptions:
        event_bus.on(event_name, handler, model_class=model_class)
    logger.debug(
        "已订阅 tts.utterance.* → 字幕跟随播放（started 建会话不出字，playback_started 出声显示首段"
        "并起跑说话进度钟，句边界事件按说话量闸门切换、停顿从墙钟差扣除，估算定时兜底，"
        "停顿事件对在静音期间挂起兜底定时、声音恢复重挂，"
        "出声信号超时兜底显示首段，failed 显示全文，finished 清空）；"
        "streamer.speech → 登记回复目标随字幕显示引用行"
    )
    return PlaybackSubtitleHandle((event_name, handler) for event_name, handler, _ in subscriptions)


def unbind_playback_subtitle(
    event_bus: Optional[EventBus],
    handle: Optional[PlaybackSubtitleHandle],
    logger: Optional[ModuleLogger] = None,
) -> None:
    """退订播放字幕跟随器（shutdown 时调用；未绑定静默）。

    按句柄内登记的 (事件名, handler) 对逐条摘除——名单与 bind 的订阅共用，
    事件名与 handler 的配对不在此处复写。
    """
    if event_bus is None or handle is None:
        return
    for event_name, handler in handle.subscriptions:
        try:
            event_bus.off(event_name, handler)
        except Exception as exc:  # noqa: BLE001 - 退订失败不阻断清理
            if logger is not None:
                logger.debug(f"tts.utterance.* 字幕退订失败（已忽略）: {exc}")


__all__ = [
    "PlaybackSubtitleHandle",
    "bind_playback_subtitle",
    "unbind_playback_subtitle",
    "split_subtitle_segments",
]
