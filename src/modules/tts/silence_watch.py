"""播放路径静音间隙检测（字幕拆句的句边界信号源）

TTS 音频写到声卡的同一时刻顺带算窗口能量：检出 ≥ 检测阈值（约 200ms）的
静音间隙、且此前确有发声（开头静音不误触发）时**不立即发**句边界事件，
而是记下待发布的间隙；等同一 utterance 的音频恢复（检测器重新见到有声帧）
才发布，事件时刻即真实停顿的结束点。停在停顿中间发布会让字幕切换抢跑
语音——停顿检出时声音往往还要 0.3~0.9s 才恢复，字幕天然提前。挂在播放
路径（音频分接 ``AudioSink``）而非合成路径的原因：流式引擎在 started 事件
发出时音频还没合成完，无法预计算边界；播放路径的递入节奏与观众听感天然
同步，且全量/流式两种播法共用同一分接点，接线只此一处。

两个部件：

- :class:`SilenceGapDetector`：纯状态机，逐块喂 PCM（归一化 → 定长帧
  RMS → 有声/静音判定）。``feed`` 返回"本块内是否跨过句间隙阈值"（间隙
  达到 ``min_gap_ms`` 那一刻，真值恰一次）；间隙的起止与时长用公开查询方
  法取：触发时以 :meth:`SilenceGapDetector.accumulated_silence_ms` 反推间隙
  起点，恢复时以 :meth:`SilenceGapDetector.poll_resumed_gap_ms` 取整段间隙
  时长。单次间隙只报一次，重新发声后重新武装；无副作用之外的异常由调用
  方兜底。
- :class:`SentenceBoundarySink`：``AudioSink`` 协议形状的分接接收方。
  ``feed`` 是同步接口（不得拖慢播放），承担三个发布职责，都经
  ``call_soon_threadsafe`` 把事件发布调度回事件循环异步执行——流式播法的
  ``feed`` 在工作线程被调，事件总线只能在事件循环线程上操作。其一：本次
  发声首个音频块递入即发 ``tts.utterance.playback_started``（真正出声时刻，
  字幕估算时钟的锚点）；其二：间隙触发时记待发布间隙（起点 = 触发时刻 −
  已攒静音），音频恢复时发 ``tts.utterance.sentence_boundary``，载荷带间隙
  时长；低于发布下限（:data:`MIN_PUBLISHED_GAP_MS`，约 300ms）的字间碎停
  顿/声母爆破低能量段不发布。检测与发布的任何异常都就地吞掉记日志，绝
  不影响音频播放本身。

会话形状（``start → feed×N → stop``）即 utterance 生命周期：start 复位
检测器并记录 utterance_id，stop 复位一切状态、丢弃未发布的待发间隙（句尾
静音不需要事件）；utterance 结束后其迟到状态自然丢弃。
"""

from __future__ import annotations

import asyncio
from typing import Optional

import numpy as np

from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.utterance import (
    UtterancePlaybackPauseEndedPayload,
    UtterancePlaybackPauseStartedPayload,
    UtterancePlaybackStartedPayload,
    UtteranceSentenceBoundaryPayload,
)
from src.modules.logging import get_logger
from src.modules.utils.time_utils import now_ms

# 判为静音间隙的最短检测时长；中文 TTS 句间停顿普遍在 200ms 上下，检测
# 阈值定在此处才能把句间停顿都接住（发布侧另有下限二次过滤）
DEFAULT_MIN_GAP_MS = 200
# 句边界事件的发布下限：间隙时长低于此值不发布事件。字间碎停顿与声母爆
# 破后的低能量段（实测 230ms 字间隙）落在此区间，发出去只会让字幕误切
MIN_PUBLISHED_GAP_MS = 300
# 能量判定的帧长；太长会把短促发声糊进静音帧，太短则单帧抖动敏感
DEFAULT_FRAME_MS = 10
# 帧 RMS 低于此值判静音。输入先归一化到 [-1, 1]（整型除以满幅），正常
# 语音帧 RMS 远高于此、TTS 间隙帧接近 0，阈值只需区分两者
DEFAULT_SILENCE_THRESHOLD = 0.01


class SilenceGapDetector:
    """逐块喂 PCM 的静音间隙状态机；单次间隙只报一次，重新发声后重新武装。

    内部把输入按定长帧切窗算 RMS，维护"是否已有发声帧 + 当前连续静音帧
    数"。连续静音攒够 ``min_gap_ms`` 且此前出现过发声帧时，含该块的
    ``feed`` 返回 True 一次（间隙触发）；之后的静音帧不再重复报。间隙结束
    （触发后重新见到有声帧）时置位恢复信号，由
    :meth:`poll_resumed_gap_ms` 取走——返回整段间隙的时长（触发前已攒静音
    加触发后继续静音，帧精度）。开头静音、句尾收尾静音都不会造成误报或
    重复报。
    """

    def __init__(
        self,
        *,
        min_gap_ms: int = DEFAULT_MIN_GAP_MS,
        frame_ms: int = DEFAULT_FRAME_MS,
        silence_threshold: float = DEFAULT_SILENCE_THRESHOLD,
    ) -> None:
        self._min_gap_ms = min_gap_ms
        self._frame_ms = frame_ms
        self._silence_threshold = silence_threshold
        self._leftover = np.empty(0, dtype=np.float64)
        self.reset()

    def reset(self) -> None:
        """回到尚未发声、无连续静音的初始状态（新 utterance 开始时调用）。"""
        self._has_voiced = False
        self._silent_frames = 0
        self._gap_reported = False
        self._resumed_gap_ms = 0

    def feed(self, samples: "np.ndarray", sample_rate: int, channels: int = 1) -> bool:
        """喂入一个 PCM 块；返回本块内是否跨过了句间隙阈值（最多一次）。

        Args:
            samples: PCM 样本（一维或多维数组；多维按行摊平后取声道均值），
                整型按满幅归一化，浮点原样使用。
            sample_rate: 采样率（Hz）；非正数时忽略本块。
            channels: 声道数；小于 1 视为 1。

        Returns:
            本块内间隙时长是否首次达到检测阈值。
        """
        if sample_rate <= 0:
            return False
        channels = max(1, channels)
        mono = self._to_mono_float(samples, channels)
        if mono.size == 0:
            return False

        frame_samples = max(1, int(sample_rate * self._frame_ms / 1000))
        # 帧可能跨块边界：上一块的余量先拼回来，凑满整帧的处理，余量留待下块
        data = np.concatenate((self._leftover, mono)) if self._leftover.size else mono
        frame_count = data.size // frame_samples
        if frame_count == 0:
            self._leftover = data
            return False
        self._leftover = data[frame_count * frame_samples :].copy()

        frames = data[: frame_count * frame_samples].reshape(frame_count, frame_samples)
        rms = np.sqrt(np.mean(np.square(frames), axis=1))
        crossed = False
        for is_silent in rms < self._silence_threshold:
            if is_silent:
                self._silent_frames += 1
                if (
                    self._has_voiced
                    and not self._gap_reported
                    and self._silent_frames * self._frame_ms >= self._min_gap_ms
                ):
                    self._gap_reported = True
                    crossed = True
            else:
                if self._gap_reported:
                    # 触发后重新见到有声帧：间隙结束，记下整段时长供查询
                    self._resumed_gap_ms = self._silent_frames * self._frame_ms
                    self._gap_reported = False
                self._has_voiced = True
                self._silent_frames = 0
        return crossed

    def accumulated_silence_ms(self) -> int:
        """当前连续静音的累计时长（帧精度）。

        间隙触发（``feed`` 返回 True）后立即查询，得到触发时刻已攒的静音
        时长，调用方用"当前时刻 − 该值"反推间隙起点。
        """
        return self._silent_frames * self._frame_ms

    def poll_resumed_gap_ms(self) -> int:
        """取走最近一次恢复的间隙时长（毫秒，帧精度）；无未取的恢复信号返回 0。

        "恢复"指间隙触发之后检测器重新见到有声帧；返回非零即消费掉该信号，
        再次调用返回 0，直到下一个间隙结束。
        """
        gap_ms = self._resumed_gap_ms
        self._resumed_gap_ms = 0
        return gap_ms

    @staticmethod
    def _to_mono_float(samples: "np.ndarray", channels: int) -> "np.ndarray":
        """任意输入转成一维单声道 float64 数组（整型满幅归一化）。"""
        array = np.asarray(samples).reshape(-1)
        if array.size == 0:
            return np.empty(0, dtype=np.float64)
        if np.issubdtype(array.dtype, np.integer):
            info = np.iinfo(array.dtype)
            span = float(max(abs(info.min), info.max))
            array = array.astype(np.float64) / span
        else:
            array = array.astype(np.float64)
        if channels > 1 and array.size >= channels:
            # 摊平后的交错多声道取声道均值（尾部不足一帧声道的不完整样本丢弃）
            usable = array.size - (array.size % channels)
            array = array[:usable].reshape(-1, channels).mean(axis=1)
        return array


class SentenceBoundarySink:
    """音频分接接收方（``AudioSink`` 会话形状）：报出声时刻、间隙恢复后发句边界事件。

    一次发言 = 一次 ``start → feed×N → stop``。``feed`` 同步、非阻塞：首个
    块先报 ``playback_started``（真正出声，只报一次），再算检测器；间隙触
    发只记待发布（起点 = 触发时刻 − 触发时已攒静音），音频恢复时把事件发
    布调度回事件循环，不在播放线程上做任何慢操作；会话结束（``stop``）时
    未恢复的待发间隙直接丢弃。发布为何选"声音恢复"时刻、句尾静音为何不发，
    属链级时序契约：见 docs/architecture/event-system.md〈语音播放链时序
    契约〉节。
    """

    def __init__(
        self,
        event_bus: Optional[EventBus],
        *,
        detector: Optional[SilenceGapDetector] = None,
        logger_name: str = "SentenceBoundarySink",
    ) -> None:
        self._event_bus = event_bus
        self._detector = detector if detector is not None else SilenceGapDetector()
        self.logger = get_logger(logger_name)
        self._utterance_id: str = ""
        self._segment_index = 0
        self._playback_started_sent = False
        # 待发布的间隙：起点毫秒时刻（间隙在声卡上开始静音的时刻）；None =
        # 当前没有待发布的间隙（同一时间至多一个，间隙之间必有发声）
        self._pending_gap_start_ms: Optional[int] = None
        # feed 可能从播放工作线程被调（流式写块走线程池），事件发布须回到
        # 事件循环线程：start 时（必在循环线程）捕获循环引用
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def start(self, utterance_id: str = "") -> None:
        """会话开始（播放器开播时同步调用）：复位检测器并记录 utterance_id。"""
        try:
            self._detector.reset()
            self._utterance_id = utterance_id
            self._segment_index = 0
            self._playback_started_sent = False
            self._pending_gap_start_ms = None
            self._loop = asyncio.get_running_loop()
        except Exception as exc:  # noqa: BLE001 - 装饰性路径边界
            # 现役调用路径不可触发的防御分支。try 块里唯一可能抛异常的是
            # get_running_loop（其余是纯内存赋值），它只在"调用线程当前没有
            # 正在运行的事件循环"时抛 RuntimeError；start 的全部调用点
            # （流式引擎 start_prepared_stream、全量引擎 play_audio，经播放
            # 器 _sink_start 透传）都在事件循环线程上执行，被 to_thread 下放
            # 工作线程的只有 open_output_stream / write_chunk / stop_stream。
            # 一旦触发即意味着未来出现了工作线程调用点：清空 utterance_id 使
            # 本句不检测（字幕退到兜底定时推进），warning 日志留痕。
            self.logger.warning(f"句间隙检测会话启动异常（本句不检测）: {exc}")
            self._utterance_id = ""

    def feed(self, chunk: "np.ndarray", sample_rate: int) -> None:
        """递入一个音频块（同步、非阻塞）；首块报出声时刻，间隙恢复报句边界。"""
        if not self._utterance_id:
            return
        try:
            if not self._playback_started_sent:
                # 出声事实先于检测发布：检测器失效不抹掉"音频确实开播了"
                self._playback_started_sent = True
                self._schedule_playback_started()
            if self._detector.feed(chunk, sample_rate):
                # 间隙触发：起点 = 本块时刻 − 触发时已攒静音（帧精度反推）
                trigger_ms = now_ms() - self._detector.accumulated_silence_ms()
                self._pending_gap_start_ms = trigger_ms
                # 停顿开始即发（不等恢复）：静音可能被句间缓冲节流拉长到数秒，
                # 订阅方（字幕跟随器）须在静音开始时就挂起墙钟兜底定时
                self._schedule_pause_started(trigger_ms)
            resumed_gap_ms = self._detector.poll_resumed_gap_ms()
            if resumed_gap_ms > 0 and self._pending_gap_start_ms is not None:
                resume_ms = now_ms()
                self._pending_gap_start_ms = None
                # 声音恢复必发（不论是否达到句边界发布下限）：订阅方据此重挂兜底定时
                self._schedule_pause_ended(resume_ms, resumed_gap_ms)
                if resumed_gap_ms >= MIN_PUBLISHED_GAP_MS:
                    self._segment_index += 1
                    self._schedule_emit(resume_ms, resumed_gap_ms)
        except Exception as exc:  # noqa: BLE001 - 装饰性路径边界
            self.logger.warning(f"句间隙检测异常（已忽略）: utterance_id={self._utterance_id}, err={exc}")

    def stop(self) -> None:
        """会话结束（播放器播完时同步调用）：复位一切会话状态。

        未发布（音频恢复前会话就结束）的待发间隙直接丢弃：句尾静音不需要
        事件，字幕段切换由 finished 与兜底定时收尾。
        """
        self._detector.reset()
        self._utterance_id = ""
        self._segment_index = 0
        self._playback_started_sent = False
        self._pending_gap_start_ms = None
        self._loop = None

    def _schedule_emit(self, resume_ms: int, gap_duration_ms: int) -> None:
        """把事件发布调度回事件循环线程（feed 可能在工作线程）。"""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        utterance_id = self._utterance_id
        segment_index = self._segment_index
        loop.call_soon_threadsafe(self._spawn_emit, utterance_id, segment_index, resume_ms, gap_duration_ms)

    def _schedule_pause_started(self, trigger_ms: int) -> None:
        """把停顿开始事件发布调度回事件循环线程（feed 可能在工作线程）。"""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        utterance_id = self._utterance_id
        loop.call_soon_threadsafe(self._spawn_pause_started_emit, utterance_id, trigger_ms)

    def _schedule_pause_ended(self, resume_ms: int, gap_duration_ms: int) -> None:
        """把声音恢复事件发布调度回事件循环线程（feed 可能在工作线程）。"""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        utterance_id = self._utterance_id
        loop.call_soon_threadsafe(self._spawn_pause_ended_emit, utterance_id, resume_ms, gap_duration_ms)

    def _schedule_playback_started(self) -> None:
        """把播放开始事件发布调度回事件循环线程（feed 可能在工作线程）。"""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        utterance_id = self._utterance_id
        loop.call_soon_threadsafe(self._spawn_playback_started_emit, utterance_id)

    def _spawn_emit(self, utterance_id: str, segment_index: int, resume_ms: int, gap_duration_ms: int) -> None:
        """在事件循环线程创建发布任务（call_soon_threadsafe 的回调面）。"""
        asyncio.get_running_loop().create_task(self._emit(utterance_id, segment_index, resume_ms, gap_duration_ms))

    def _spawn_pause_started_emit(self, utterance_id: str, trigger_ms: int) -> None:
        """在事件循环线程创建停顿开始发布任务（call_soon_threadsafe 的回调面）。"""
        asyncio.get_running_loop().create_task(self._emit_pause_started(utterance_id, trigger_ms))

    def _spawn_pause_ended_emit(self, utterance_id: str, resume_ms: int, gap_duration_ms: int) -> None:
        """在事件循环线程创建声音恢复发布任务（call_soon_threadsafe 的回调面）。"""
        asyncio.get_running_loop().create_task(self._emit_pause_ended(utterance_id, resume_ms, gap_duration_ms))

    def _spawn_playback_started_emit(self, utterance_id: str) -> None:
        """在事件循环线程创建播放开始发布任务（call_soon_threadsafe 的回调面）。"""
        asyncio.get_running_loop().create_task(self._emit_playback_started(utterance_id))

    async def _emit(self, utterance_id: str, segment_index: int, resume_ms: int, gap_duration_ms: int) -> None:
        """发布句边界事件；发布失败只记日志（字幕还有兜底定时，不致命）。"""
        if self._event_bus is None:
            return
        try:
            payload = UtteranceSentenceBoundaryPayload(
                utterance_id=utterance_id,
                segment_index=segment_index,
                gap_duration_ms=gap_duration_ms,
                timestamp_ms=resume_ms,
            )
            await self._event_bus.emit(CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY, payload, source="tts")
        except Exception as exc:  # noqa: BLE001 - 装饰性路径边界
            self.logger.warning(f"句边界事件发布异常（已忽略）: utterance_id={utterance_id}, err={exc}")

    async def _emit_pause_started(self, utterance_id: str, trigger_ms: int) -> None:
        """发布停顿开始事件；发布失败只记日志（订阅方兜底定时照旧，不致命）。"""
        if self._event_bus is None:
            return
        try:
            payload = UtterancePlaybackPauseStartedPayload(utterance_id=utterance_id, timestamp_ms=trigger_ms)
            await self._event_bus.emit(CoreEvents.TTS_UTTERANCE_PAUSE_STARTED, payload, source="tts")
        except Exception as exc:  # noqa: BLE001 - 装饰性路径边界
            self.logger.warning(f"停顿开始事件发布异常（已忽略）: utterance_id={utterance_id}, err={exc}")

    async def _emit_pause_ended(self, utterance_id: str, resume_ms: int, gap_duration_ms: int) -> None:
        """发布声音恢复事件；发布失败只记日志（订阅方定时挂起到下一事件，不致命）。"""
        if self._event_bus is None:
            return
        try:
            payload = UtterancePlaybackPauseEndedPayload(
                utterance_id=utterance_id, gap_duration_ms=gap_duration_ms, timestamp_ms=resume_ms
            )
            await self._event_bus.emit(CoreEvents.TTS_UTTERANCE_PAUSE_ENDED, payload, source="tts")
        except Exception as exc:  # noqa: BLE001 - 装饰性路径边界
            self.logger.warning(f"声音恢复事件发布异常（已忽略）: utterance_id={utterance_id}, err={exc}")

    async def _emit_playback_started(self, utterance_id: str) -> None:
        """发布播放开始事件；发布失败只记日志（字幕估算时钟停在 started 锚点）。"""
        if self._event_bus is None:
            return
        try:
            payload = UtterancePlaybackStartedPayload(
                utterance_id=utterance_id,
                timestamp_ms=now_ms(),
            )
            await self._event_bus.emit(CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED, payload, source="tts")
        except Exception as exc:  # noqa: BLE001 - 装饰性路径边界
            self.logger.warning(f"播放开始事件发布异常（已忽略）: utterance_id={utterance_id}, err={exc}")


__all__ = [
    "SilenceGapDetector",
    "SentenceBoundarySink",
    "DEFAULT_MIN_GAP_MS",
    "MIN_PUBLISHED_GAP_MS",
    "DEFAULT_FRAME_MS",
    "DEFAULT_SILENCE_THRESHOLD",
]
