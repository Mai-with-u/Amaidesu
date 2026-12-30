"""流式 TTS 的共享起播门控、预测与播放指标。

本模块只处理“收到 PCM 后什么时候交给播放器”，不感知具体引擎、HTTP 接口或 Breeze 参数：

- :class:`Pcm16Framer` 把任意 HTTP/SSE 字节块拼成完整的 int16 样本，跨块保留
  半个样本，避免相邻样本错位；
- :class:`StreamingPlaybackHistory` 记录历史语音时长、首包延迟和稳态 RTF，
  按是否带 ``instructions`` 分开维护，避免不同 CFG 路径互相污染；
- :class:`StreamingPlaybackController` 在起播前持有 PCM，按 none / fixed / adaptive /
  full 四种模式决定放行时机；放行后把已攒 PCM 合并成一批交给播放器，后续块继续流式写入。
  另支持预取保持（``hold_gate``）：门保持关闭只攒不写、放行判定全部挂起，
  由播放半显式调用 ``release_gate`` 放行（两段式合成-播放接口的预取半）。

起播后的实时欠载与恢复由现有播放器完成；本模块只在句末结算统计并记录逐句
指标。所有时间通过注入的单调时钟读取，便于测试用假时钟复现 Breeze 的慢速
生成时间线。
"""

from __future__ import annotations

import asyncio
import json
import numbers
import re
import time
from collections import deque
from dataclasses import asdict, dataclass
from typing import Any, AsyncIterator, Awaitable, Callable, Deque, Dict, Optional

import numpy as np

from src.modules.config.core_schemas import StreamingPlaybackParams
from src.modules.logging import get_logger
from src.modules.utils.time_utils import now_ms

# 文本时长先验：标点停顿按常见汉语 TTS 节奏给固定初值；历史按“单位时长”学习，
# 标点停顿作为先验加数，避免把标点也当成逐字匀速的字符。
_COMMA_PUNCTUATION = "，,、；;：:"
_SENTENCE_PUNCTUATION = "。.！？!?…～~"
_COMMA_PAUSE_MS = 120
_SENTENCE_PAUSE_MS = 250

# 保守系数：时长与 RTF 都按略偏大预测，宁可多等一点，不用过早开口换来欠载。
_DURATION_CONSERVATIVE_FACTOR = 1.05
_RTF_CONSERVATIVE_FACTOR = 1.05

# 历史指数滑动平均权重：窗口内每完成一句按此比例吸收新样本。
_HISTORY_EWMA_ALPHA = 0.3

# 生成速度用时间窗口估算，避免网络把多个生成段合并成一个大块时单次间隔失真。
_RATE_WINDOW_S = 2.0
_MIN_RATE_WINDOW_TIME_S = 0.15
_MIN_RATE_AUDIO_S = 0.05
_RTF_HISTORY_WEIGHT_AUDIO_S = 3.0
_RTF_MAX_OBSERVED_AUDIO_WEIGHT_S = 3.0

# 未收到 EOS 时至少认为还有一小段音频未生成，防止提前把剩余时间预测成 0。
_MIN_REMAINING_AUDIO_S = 0.2

# 稳态 RTF 只在首包之后确实还有一段音频时学习，避免单块整段返回算出极小值。
_STEADY_RTF_MIN_AUDIO_S = 0.1

# 疑似截断告警的估算时长下限：估算短于此的句子比例失真噪声大，不告警。
_TRUNCATION_ALERT_MIN_ESTIMATED_MS = 10_000

# 疑似截断告警的时长比阈值：实际音频时长/文本估算时长低于它即告警。口径依据生产结算
# 指标实测（2026-12-18~12-30 约 1300 句）：估算 ≥10 秒的正常句该比最低 0.85、被截断句
# 最高 0.61，取 0.7 居中分离。
_TRUNCATION_ALERT_ACTUAL_EST_RATIO = 0.7


@dataclass(frozen=True)
class TextFeatures:
    """文本的字面特征：发声单位数与标点停顿先验。"""

    units: int
    pause_ms: int


@dataclass
class StreamingPlaybackReport:
    """单句流式播放的结算指标（同时写入日志和 Provider 统计）。"""

    utterance_id: str
    mode: str
    status: str = "unknown"
    retry_count: int = 0
    degraded: bool = False
    degrade_policy: str = ""
    degrade_reason: str = ""
    timed_out: bool = False
    timeout_reason: str = ""
    text_units: int = 0
    pause_ms: int = 0
    estimated_duration_ms: int = 0
    actual_duration_ms: int = 0
    first_packet_ms: Optional[int] = None
    prestart_wait_ms: Optional[int] = None
    request_to_playback_ms: Optional[int] = None
    enqueue_to_playback_ms: Optional[int] = None
    buffered_at_start_ms: Optional[int] = None
    required_buffer_at_start_ms: Optional[int] = None
    predicted_rtf: Optional[float] = None
    actual_rtf: Optional[float] = None
    predicted_finish_error_ms: Optional[int] = None
    predicted_duration_error_ms: Optional[int] = None
    predicted_rtf_error: Optional[float] = None
    underrun_events: int = 0
    underrun_duration_ms: int = 0
    underrun_max_contiguous_ms: int = 0
    min_buffer_after_start_ms: Optional[int] = None

    def as_dict(self) -> Dict[str, Any]:
        """转换为日志/JSON 友好的字典。"""
        return asdict(self)


class PlaybackStartTimeoutError(RuntimeError):
    """流式播放达到最大等待或首包超时，未能进入播放。"""


def estimate_text_features(text: str) -> TextFeatures:
    """把文本折算成发声单位数与标点停顿毫秒数。

    发声单位只统计中日韩汉字与字母数字（空白和标点不计入匀速段），标点按逗号类
    与句末类分别累加停顿先验。历史学习的是“单位时长”，所以中文/英文混排或
    标点密度变化不会把停顿误算进语速。
    """
    units = len(re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", text))
    comma_count = sum(text.count(mark) for mark in _COMMA_PUNCTUATION)
    sentence_count = sum(text.count(mark) for mark in _SENTENCE_PUNCTUATION)
    pause_ms = comma_count * _COMMA_PAUSE_MS + sentence_count * _SENTENCE_PAUSE_MS
    return TextFeatures(units=max(1, units), pause_ms=pause_ms)


class Pcm16Framer:
    """跨任意字节块把 little-endian int16 PCM 拼成按样本对齐的数组。

    每次 ``feed`` 返回当前能凑齐的完整样本，不足一个样本的尾字节留到下一次；
    流结束时仍剩下的残字节通过 ``leftover_bytes`` 暴露给调用方记告警。
    """

    def __init__(self, dtype: Any = np.int16) -> None:
        self._dtype = np.dtype(dtype)
        self._sample_bytes = self._dtype.itemsize
        self._leftover = b""

    @property
    def leftover_bytes(self) -> int:
        """当前残留的不足一个样本的字节数。"""
        return len(self._leftover)

    def feed(self, raw: bytes) -> np.ndarray:
        """喂入一段原始 PCM 字节，返回对齐后的样本数组（可能为空）。"""
        if not raw:
            return np.empty(0, dtype=self._dtype)
        data = self._leftover + raw
        usable = len(data) - len(data) % self._sample_bytes
        self._leftover = data[usable:]
        if usable == 0:
            return np.empty(0, dtype=self._dtype)
        return np.frombuffer(data[:usable], dtype=self._dtype)

    def reset(self) -> None:
        """开始新的请求尝试前清空残字节。"""
        self._leftover = b""


async def iter_aligned_pcm16(
    byte_stream: AsyncIterator[bytes],
    framer: Pcm16Framer,
) -> AsyncIterator[np.ndarray]:
    """把字节流适配成对齐的 int16 样本流；残字节由调用方持有的 framer 保留。"""
    async for raw in byte_stream:
        if not raw:
            continue
        samples = framer.feed(raw)
        if samples.size:
            yield samples


class StreamingPlaybackHistory:
    """单条历史曲线：学习该引擎/该 CFG 路径的时长、首包与稳态 RTF。"""

    def __init__(self, config: StreamingPlaybackParams) -> None:
        self._config = config
        self._seconds_per_unit: Optional[float] = None
        self._steady_rtf: Optional[float] = None
        self._first_packet_s: Optional[float] = None
        self._samples = 0

    @property
    def rtf_prior(self) -> float:
        """稳态 RTF 先验：有历史用历史，否则用配置初值。"""
        return self._steady_rtf if self._steady_rtf is not None else float(self._config.initial_rtf)

    @property
    def first_packet_prior_s(self) -> float:
        """首包延迟先验（秒）。"""
        if self._first_packet_s is not None:
            return self._first_packet_s
        return max(0.0, self._config.initial_first_packet_ms / 1000.0)

    @property
    def seconds_per_unit(self) -> float:
        """每秒发声单位耗时（秒/单位）先验。"""
        if self._seconds_per_unit is not None:
            return self._seconds_per_unit
        return 1.0 / max(0.1, float(self._config.initial_chars_per_second))

    def estimate_duration_s(self, features: TextFeatures) -> float:
        """预估整句语音时长（秒），乘保守系数避免低估。"""
        base = max(
            0.05,
            features.units * self.seconds_per_unit + features.pause_ms / 1000.0,
        )
        return base * _DURATION_CONSERVATIVE_FACTOR

    def record(
        self,
        *,
        actual_duration_s: float,
        features: TextFeatures,
        first_packet_s: Optional[float],
        steady_rtf: Optional[float],
    ) -> None:
        """用一句成功完播的观测更新历史；无效值不污染现有先验。"""
        self._samples += 1
        pause_s = features.pause_ms / 1000.0
        observed_spu = max(0.02, (max(0.0, actual_duration_s) - pause_s) / max(1, features.units))
        if self._seconds_per_unit is None:
            self._seconds_per_unit = observed_spu
        else:
            self._seconds_per_unit = (
                1.0 - _HISTORY_EWMA_ALPHA
            ) * self._seconds_per_unit + _HISTORY_EWMA_ALPHA * observed_spu
        if first_packet_s is not None and first_packet_s >= 0:
            if self._first_packet_s is None:
                self._first_packet_s = first_packet_s
            else:
                self._first_packet_s = (
                    1.0 - _HISTORY_EWMA_ALPHA
                ) * self._first_packet_s + _HISTORY_EWMA_ALPHA * first_packet_s
        if steady_rtf is not None and steady_rtf > 0:
            if self._steady_rtf is None:
                self._steady_rtf = steady_rtf
            else:
                self._steady_rtf = (1.0 - _HISTORY_EWMA_ALPHA) * self._steady_rtf + _HISTORY_EWMA_ALPHA * steady_rtf

    def snapshot(self) -> Dict[str, Any]:
        """返回历史摘要（诊断/统计展示用）。"""
        return {
            "samples": self._samples,
            "seconds_per_unit": self._seconds_per_unit,
            "first_packet_s": self._first_packet_s,
            "steady_rtf": self._steady_rtf,
        }


class StreamingPlaybackHistories:
    """按是否携带 ``instructions`` 分开保存历史，防止不同 CFG 路径互相污染。"""

    def __init__(self, config: StreamingPlaybackParams) -> None:
        self._by_instructions: Dict[bool, StreamingPlaybackHistory] = {
            False: StreamingPlaybackHistory(config),
            True: StreamingPlaybackHistory(config),
        }

    def for_instructions(self, instructions: str) -> StreamingPlaybackHistory:
        """按是否存在非空风格提示选取历史曲线。"""
        return self._by_instructions[bool((instructions or "").strip())]

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        """返回两条历史曲线的摘要。"""
        return {
            "without_instructions": self._by_instructions[False].snapshot(),
            "with_instructions": self._by_instructions[True].snapshot(),
        }


def _as_number(value: Any) -> Optional[float]:
    """只接受真实数值，避免把测试替身的 MagicMock 属性误当统计值。"""
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        return None
    return float(value)


class StreamingPlaybackController:
    """单句流的起播门控：缓冲、预测、放行与逐句指标。

    播放器预缓冲应设为 0；本类决定放行时把已攒 PCM 一次性合并交给播放器，
    避免播放器二次预缓冲或 IPC 小块间隔造成额外等待和初始欠载。
    """

    def __init__(
        self,
        *,
        config: StreamingPlaybackParams,
        sample_rate: int,
        text_features: TextFeatures,
        history: StreamingPlaybackHistory,
        audio_manager: Any,
        utterance_id: Optional[str],
        request_started_at: float,
        write_chunk: Callable[[np.ndarray], Awaitable[None]],
        on_before_first_submit: Optional[Callable[[], None]] = None,
        clock: Optional[Callable[[], float]] = None,
        wall_clock_ms: Optional[Callable[[], int]] = None,
        logger_name: str = "StreamingPlaybackController",
        hold_gate: bool = False,
    ) -> None:
        """构造单句起播门控。

        Args:
            hold_gate: 预取保持。True 时门保持关闭、只攒不写，起播判定与
                最大等待/首包超时全部挂起，直到显式调用 :meth:`release_gate`
                才放行——供两段式合成-播放接口的预取半使用：上一段播放期间
                先把本段音频攒齐，前段播完再放行起播。EOS 到达也不放行。
        """
        self.config = config
        self.sample_rate = max(1, int(sample_rate))
        self.text_features = text_features
        self.history = history
        self.audio_manager = audio_manager
        self.utterance_id = utterance_id or ""
        self.request_started_at = float(request_started_at)
        self._write_chunk = write_chunk
        self._on_before_first_submit = on_before_first_submit
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        self._wall_clock_ms: Callable[[], int] = wall_clock_ms if wall_clock_ms is not None else now_ms
        self.logger = get_logger(logger_name)

        self._estimated_duration_s = history.estimate_duration_s(text_features)
        self._pending_chunks = []
        self._attempt_audio_s = 0.0
        self._attempt_samples = 0
        self._first_audio_at: Optional[float] = None
        self._first_chunk_audio_s = 0.0
        self._rate_samples: Deque[tuple[float, float]] = deque()
        self._eos_at: Optional[float] = None
        self._eos_observed = False
        self._gate_opened = False
        self._gate_opened_at: Optional[float] = None
        self._submitted_samples = 0
        self._enqueue_anchor_ms: Optional[int] = None
        self._retry_count = 0

        self._degraded = False
        self._degrade_policy = ""
        self._degrade_reason = ""
        self._timed_out = False
        self._timeout_reason = ""
        self._wait_full_degraded = False

        self._buffered_at_start_s: Optional[float] = None
        self._required_buffer_at_start_s: Optional[float] = None
        self._predicted_rtf_at_start: Optional[float] = None
        self._predicted_finish_at: Optional[float] = None
        self._actual_playback_started_at: Optional[float] = None
        self._actual_playback_started_wall_ms: Optional[int] = None
        self._min_buffer_after_start_s: Optional[float] = None
        self._finalized = False
        self._report: Optional[StreamingPlaybackReport] = None
        self._hold_gate = hold_gate

    @property
    def submitted_samples(self) -> int:
        """已经提交给播放器的样本总数（重试后从未提交时为 0）。"""
        return self._submitted_samples

    @property
    def has_submitted_audio(self) -> bool:
        """是否已有音频交给播放器；一旦为真，失败后不允许整句重试。"""
        return self._submitted_samples > 0

    def set_enqueue_anchor_ms(self, timestamp_ms: Optional[int]) -> None:
        """设置发言入队锚点（以相邻的 streamer.speech 事件时刻近似）。"""
        self._enqueue_anchor_ms = timestamp_ms

    def mark_playback_started(self) -> None:
        """由音频管理器的开播回调调用，记录真实出声时刻。"""
        if self._actual_playback_started_at is not None:
            return
        self._actual_playback_started_at = self._clock()
        self._actual_playback_started_wall_ms = self._wall_clock_ms()

    def reset_for_retry(self) -> None:
        """失败未播放时丢弃本次尝试的缓冲与观测，保留总请求起点和最大等待。"""
        if self.has_submitted_audio:
            raise RuntimeError("已向播放器提交音频后不能重置重试")
        self._pending_chunks.clear()
        self._attempt_audio_s = 0.0
        self._attempt_samples = 0
        self._first_audio_at = None
        self._first_chunk_audio_s = 0.0
        self._rate_samples.clear()
        self._eos_at = None
        self._eos_observed = False
        self._retry_count += 1

    async def play_stream(self, stream: AsyncIterator[np.ndarray]) -> None:
        """消费一条对齐后的 PCM 样本流，按门控决定何时写入播放器。"""
        iterator = stream.__aiter__()
        next_task: Optional[asyncio.Future[Any]] = None
        try:
            while True:
                if next_task is None:
                    next_task = asyncio.ensure_future(iterator.__anext__())
                    # 让流读取任务先推进一拍：测试时间线可在产出前推进假时钟；
                    # 生产环境也让网络读有机会立即完成。
                    await asyncio.sleep(0)
                if not next_task.done():
                    timeout = self._gate_timeout_s()
                    if timeout is not None:
                        done, _ = await asyncio.wait({next_task}, timeout=timeout)
                        if not done:
                            await self._on_deadline()
                            continue
                    else:
                        # 不能直接 await 任务：流正常结束时 __anext__ 抛出的
                        # StopAsyncIteration 会在这里提前冒泡，绕过下面的统一收尾，
                        # 把已经播完的句子误判成渲染失败。wait 只等完成，结果统一由
                        # result() 取并在这里吞掉 StopAsyncIteration。
                        await asyncio.wait({next_task})
                try:
                    chunk = next_task.result()
                except StopAsyncIteration:
                    next_task = None
                    await self._handle_eos()
                    return
                next_task = None
                await self._handle_chunk(chunk)
        finally:
            if next_task is not None and not next_task.done():
                next_task.cancel()
                try:
                    await next_task
                except asyncio.CancelledError:
                    pass
                except Exception as exc:  # noqa: BLE001 - 清理阶段只留痕，不覆盖原异常/取消
                    self.logger.debug(f"清理挂起的流读取任务异常（已忽略）: {exc}", exc=True)

    def _gate_timeout_s(self) -> Optional[float]:
        """自适应门控到最大等待截止的剩余秒数；无需计时返回 None。"""
        if self._hold_gate or self._gate_opened or self.config.mode != "adaptive" or self._wait_full_degraded:
            return None
        deadline = self.request_started_at + max(0, int(self.config.max_wait_ms)) / 1000.0
        return max(0.0, deadline - self._clock())

    def _window_rtf(self, now: float) -> Optional[float]:
        """用最近时间窗口的累计音频增量估算当前 RTF，不使用单块间隔。"""
        samples = self._rate_samples
        if len(samples) < 2:
            return None
        cutoff = now - _RATE_WINDOW_S
        # 保留窗口起点前最后一帧作为锚点，窗口内至少保留两个进度点
        while len(samples) > 2 and samples[1][0] <= cutoff:
            samples.popleft()
        t0, a0 = samples[0]
        t1, a1 = samples[-1]
        dt = t1 - t0
        da = a1 - a0
        if dt < _MIN_RATE_WINDOW_TIME_S or da < _MIN_RATE_AUDIO_S:
            return None
        rtf = dt / da
        return max(0.05, min(20.0, rtf))

    def _predict_adaptive(self, now: float) -> tuple[float, float, float, float, float]:
        """返回 (所需缓冲秒, 预测 RTF, 预估总时长, 剩余音频, 预测完成时刻)。"""
        duration_hat = self._estimated_duration_s
        audio_s = self._attempt_audio_s
        if not self._eos_observed:
            duration_hat = max(duration_hat, audio_s + _MIN_REMAINING_AUDIO_S)
        remaining_s = max(0.0, duration_hat - audio_s)

        rtf_hist = self.history.rtf_prior
        rtf_now = self._window_rtf(now)
        if rtf_now is None:
            rtf_base = rtf_hist
        else:
            observed_audio = max(0.0, audio_s - self._first_chunk_audio_s)
            weight_now = min(
                max(observed_audio, 0.25),
                _RTF_MAX_OBSERVED_AUDIO_WEIGHT_S,
            )
            blended = (rtf_hist * _RTF_HISTORY_WEIGHT_AUDIO_S + rtf_now * weight_now) / (
                _RTF_HISTORY_WEIGHT_AUDIO_S + weight_now
            )
            # 保守取当前观测与融合值的较大者：生成变慢时立即多留缓冲，变快时
            # 仍受历史先验约束，避免刚变快就提前开口。
            rtf_base = max(blended, rtf_now)
        rtf_hat = max(0.1, min(10.0, rtf_base * _RTF_CONSERVATIVE_FACTOR))

        safety_s = min(max(0.0, self.config.safety_margin_ms / 1000.0), duration_hat)
        required_s = max(0.0, remaining_s * (rtf_hat - 1.0)) + safety_s
        predicted_finish = now + remaining_s * rtf_hat
        return required_s, rtf_hat, duration_hat, remaining_s, predicted_finish

    async def _handle_chunk(self, chunk: np.ndarray) -> None:
        """处理一个到达的 PCM 样本块。"""
        arr = np.asarray(chunk)
        if arr.size == 0:
            return
        # 单声道样本数：扁平化后按采样率折算时长
        size = int(arr.size)
        duration_s = size / self.sample_rate
        now = self._clock()

        if self._first_audio_at is None:
            self._first_audio_at = now
            self._first_chunk_audio_s = duration_s
        self._attempt_audio_s += duration_s
        self._attempt_samples += size
        self._rate_samples.append((now, self._attempt_audio_s))

        if self._gate_opened:
            await self._write_chunk(arr)
            self._submitted_samples += size
            self._capture_buffer_min()
            return

        self._pending_chunks.append(arr.copy())

        if self._hold_gate:
            # 预取保持：只攒不写，起播判定（含各模式的放行条件）全部挂起，
            # 放行由播放半显式调用 release_gate 触发
            return

        if self.config.mode == "none":
            await self._open_gate(now, "none")
            return
        if self.config.mode == "fixed":
            threshold_s = max(0.0, self.config.fixed_prebuffer_ms / 1000.0)
            if self._attempt_audio_s >= threshold_s:
                await self._open_gate(now, "fixed_threshold")
            return
        if self.config.mode == "full":
            return

        # adaptive：先看当前是否已经可以连续播放，再看是否越过最大等待。
        if self._wait_full_degraded:
            # 已明确降级为“等整句生成完再播”：不再因缓冲增长提前开口
            return
        required_s, rtf_hat, _, _, predicted_finish = self._predict_adaptive(now)
        self._required_buffer_at_start_s = required_s
        self._predicted_finish_at = predicted_finish
        if self._predicted_rtf_at_start is None:
            self._predicted_rtf_at_start = rtf_hat
        if self._attempt_audio_s >= required_s:
            await self._open_gate(
                now,
                "adaptive_predicted_safe",
                required_buffer_s=required_s,
                predicted_rtf=rtf_hat,
                predicted_finish_at=predicted_finish,
            )
            return
        elapsed_s = now - self.request_started_at
        if elapsed_s >= max(0, int(self.config.max_wait_ms)) / 1000.0:
            await self._apply_deadline_policy(now, "max_wait_reached")

    async def release_gate(self) -> None:
        """预取放行：把已攒 PCM 一次性放行给播放器（两段式接口的播放半入口）。

        供预取半（``hold_gate=True``）在获得播放许可后调用；与 ``_open_gate``
        同一条放行路径——已攒 PCM 合并成一批写入预缓冲为 0 的播放器。门已
        放行时本调用无事发生（幂等）。
        """
        await self._open_gate(self._clock(), "prefetch_release")

    async def _handle_eos(self) -> None:
        """上游样本流结束（EOS）：音频已全部生成，立即允许起播。"""
        now = self._clock()
        self._eos_at = now
        self._eos_observed = True
        if self._gate_opened:
            return
        if self._hold_gate:
            # 预取保持：音频已全部在手，门仍不放行，等待播放半的 release_gate
            return
        if self._attempt_audio_s > 0:
            reason = "full_generated" if self.config.mode == "full" else "eos"
            if self.config.mode == "adaptive":
                if self._degraded:
                    reason = f"eos_after_{self._degrade_policy}"
            await self._open_gate(
                now,
                reason,
                required_buffer_s=self._required_buffer_at_start_s,
            )
            return
        # 空流或长时间连首包都没有：按首包超时明确失败，而不是静默完成。
        if self.config.mode == "adaptive":
            elapsed_s = now - self.request_started_at
            if elapsed_s >= max(0, int(self.config.max_wait_ms)) / 1000.0:
                self._mark_timeout("first_packet_timeout")
                raise PlaybackStartTimeoutError(f"playback_start_timeout: {self.config.max_wait_ms}ms 内未收到首包音频")

    async def _open_gate(
        self,
        now: float,
        reason: str,
        *,
        required_buffer_s: Optional[float] = None,
        predicted_rtf: Optional[float] = None,
        predicted_finish_at: Optional[float] = None,
    ) -> None:
        """放行起播：把已攒 PCM 合并成一批写入预缓冲为 0 的播放器。"""
        if self._gate_opened:
            return
        self._gate_opened = True
        self._gate_opened_at = now
        self._buffered_at_start_s = self._attempt_audio_s
        if required_buffer_s is not None:
            self._required_buffer_at_start_s = required_buffer_s
        if predicted_rtf is not None and self._predicted_rtf_at_start is None:
            self._predicted_rtf_at_start = predicted_rtf
        if predicted_finish_at is not None and self._predicted_finish_at is None:
            self._predicted_finish_at = predicted_finish_at

        pending = self._pending_chunks
        self._pending_chunks = []
        if not pending:
            return
        if len(pending) == 1:
            combined = pending[0]
        else:
            combined = np.concatenate(pending)
        if self._on_before_first_submit is not None:
            self._on_before_first_submit()
        await self._write_chunk(combined)
        self._submitted_samples += int(combined.size)

    async def _on_deadline(self) -> None:
        """定时器到达最大等待截止时调用。"""
        now = self._clock()
        elapsed_s = now - self.request_started_at
        if self._first_audio_at is None:
            self._mark_timeout("first_packet_timeout")
            self.logger.warning(
                f"流式播放超时：{self.config.max_wait_ms}ms 内未收到首包 "
                f"(utterance_id={self.utterance_id or '-'}, elapsed_ms={int(elapsed_s * 1000)})"
            )
            raise PlaybackStartTimeoutError(f"playback_start_timeout: {self.config.max_wait_ms}ms 内未收到首包音频")
        await self._apply_deadline_policy(now, "max_wait_reached")

    async def _apply_deadline_policy(self, now: float, trigger: str) -> None:
        """最大等待已到且尚不能连续播放时，按配置策略明确处理并记录日志。"""
        if self._gate_opened or self._wait_full_degraded:
            return
        policy = self.config.degrade_policy
        required_s, rtf_hat, _, _, predicted_finish = self._predict_adaptive(now)
        self._required_buffer_at_start_s = required_s
        self._degraded = True
        self._degrade_policy = policy
        self._degrade_reason = trigger
        elapsed_ms = int((now - self.request_started_at) * 1000)
        buffered_ms = int(self._attempt_audio_s * 1000)
        required_ms = int(required_s * 1000)

        if policy == "start_now":
            self.logger.warning(
                f"流式起播降级 start_now：已达最大等待 {elapsed_ms}ms，"
                f"当前缓冲 {buffered_ms}ms 低于预测所需 {required_ms}ms，立即开口并接受可能欠载 "
                f"(utterance_id={self.utterance_id or '-'}, trigger={trigger})"
            )
            await self._open_gate(
                now,
                f"degrade_{trigger}_start_now",
                required_buffer_s=required_s,
                predicted_rtf=rtf_hat,
                predicted_finish_at=predicted_finish,
            )
            return
        if policy == "wait_full":
            self._wait_full_degraded = True
            if self._predicted_rtf_at_start is None:
                self._predicted_rtf_at_start = rtf_hat
            if self._predicted_finish_at is None:
                self._predicted_finish_at = predicted_finish
            self.logger.warning(
                f"流式起播降级 wait_full：已达最大等待 {elapsed_ms}ms，"
                f"当前缓冲 {buffered_ms}ms 低于预测所需 {required_ms}ms，"
                f"改为等整句生成完成再连续播放 "
                f"(utterance_id={self.utterance_id or '-'}, trigger={trigger})"
            )
            return
        self._mark_timeout("max_wait_fail")
        if self._predicted_rtf_at_start is None:
            self._predicted_rtf_at_start = rtf_hat
        if self._predicted_finish_at is None:
            self._predicted_finish_at = predicted_finish
        self.logger.warning(
            f"流式起播超时 fail：已达最大等待 {elapsed_ms}ms，"
            f"当前缓冲 {buffered_ms}ms 无法满足预测所需 {required_ms}ms，放弃本句 "
            f"(utterance_id={self.utterance_id or '-'}, trigger={trigger})"
        )
        raise PlaybackStartTimeoutError(f"playback_start_timeout: {elapsed_ms}ms 内无法在保证连续播放的条件下起播")

    def _mark_timeout(self, reason: str) -> None:
        """记录超时状态，供最终指标日志使用。"""
        self._timed_out = True
        self._timeout_reason = reason
        if not self._degrade_reason:
            self._degrade_reason = reason
        self._degraded = True

    def _capture_buffer_min(self) -> None:
        """采样播放器当前缓冲余量，记录起播后的最低余量。"""
        frames = _as_number(getattr(self.audio_manager, "buffered_frames", None))
        if frames is None or frames < 0:
            return
        buffer_s = frames / self.sample_rate
        if self._min_buffer_after_start_s is None or buffer_s < self._min_buffer_after_start_s:
            self._min_buffer_after_start_s = buffer_s

    def _actual_steady_rtf(self) -> Optional[float]:
        """从首包之后到 EOS 的时间/音频增量计算稳态 RTF。"""
        if not self._eos_observed or self._first_audio_at is None or self._eos_at is None:
            return None
        actual_duration_s = self._attempt_samples / self.sample_rate
        delta_audio = actual_duration_s - self._first_chunk_audio_s
        delta_time = self._eos_at - self._first_audio_at
        if delta_audio < _STEADY_RTF_MIN_AUDIO_S or delta_time <= 0:
            return None
        return max(0.05, min(20.0, delta_time / delta_audio))

    def _read_underrun_stats(self) -> tuple[int, int, int]:
        """从播放器读取欠载次数、累计时长与最长连续时长（替身缺失时按 0）。"""
        stats = getattr(self.audio_manager, "stream_underrun_stats", None)
        if stats is None:
            return 0, 0, 0
        events = _as_number(getattr(stats, "events", 0)) or 0.0
        duration_ms = _as_number(getattr(stats, "duration_ms", 0)) or 0.0
        max_contiguous_ms = _as_number(getattr(stats, "max_contiguous_ms", 0)) or 0.0
        return int(events), int(duration_ms), int(max_contiguous_ms)

    def finalize(self, status: str) -> StreamingPlaybackReport:
        """结算单句指标、更新成功样本历史并输出结构化日志。幂等。"""
        if self._report is not None:
            return self._report

        actual_duration_s = self._attempt_samples / self.sample_rate
        actual_duration_ms = int(round(actual_duration_s * 1000))
        estimated_duration_ms = int(round(self._estimated_duration_s * 1000))
        first_packet_ms: Optional[int] = None
        if self._first_audio_at is not None:
            first_packet_ms = int(round((self._first_audio_at - self.request_started_at) * 1000))
        prestart_wait_ms: Optional[int] = None
        if self._gate_opened_at is not None:
            prestart_wait_ms = int(round((self._gate_opened_at - self.request_started_at) * 1000))

        request_to_playback_ms: Optional[int] = None
        enqueue_to_playback_ms: Optional[int] = None
        if self._actual_playback_started_at is not None:
            request_to_playback_ms = int(round((self._actual_playback_started_at - self.request_started_at) * 1000))
            if self._enqueue_anchor_ms is not None and self._actual_playback_started_wall_ms is not None:
                enqueue_to_playback_ms = max(0, self._actual_playback_started_wall_ms - self._enqueue_anchor_ms)

        actual_rtf = self._actual_steady_rtf()
        underrun_events, underrun_duration_ms, underrun_max_ms = self._read_underrun_stats()
        predicted_finish_error_ms: Optional[int] = None
        if self._eos_at is not None and self._predicted_finish_at is not None:
            predicted_finish_error_ms = int(round((self._eos_at - self._predicted_finish_at) * 1000))

        report = StreamingPlaybackReport(
            utterance_id=self.utterance_id,
            mode=self.config.mode,
            status=status,
            retry_count=self._retry_count,
            degraded=self._degraded,
            degrade_policy=self._degrade_policy,
            degrade_reason=self._degrade_reason,
            timed_out=self._timed_out,
            timeout_reason=self._timeout_reason,
            text_units=self.text_features.units,
            pause_ms=self.text_features.pause_ms,
            estimated_duration_ms=estimated_duration_ms,
            actual_duration_ms=actual_duration_ms,
            first_packet_ms=first_packet_ms,
            prestart_wait_ms=prestart_wait_ms,
            request_to_playback_ms=request_to_playback_ms,
            enqueue_to_playback_ms=enqueue_to_playback_ms,
            buffered_at_start_ms=(
                int(round(self._buffered_at_start_s * 1000)) if self._buffered_at_start_s is not None else None
            ),
            required_buffer_at_start_ms=(
                int(round(self._required_buffer_at_start_s * 1000))
                if self._required_buffer_at_start_s is not None
                else None
            ),
            predicted_rtf=self._predicted_rtf_at_start,
            actual_rtf=actual_rtf,
            predicted_finish_error_ms=predicted_finish_error_ms,
            predicted_duration_error_ms=actual_duration_ms - estimated_duration_ms,
            predicted_rtf_error=(
                actual_rtf - self._predicted_rtf_at_start
                if actual_rtf is not None and self._predicted_rtf_at_start is not None
                else None
            ),
            underrun_events=underrun_events,
            underrun_duration_ms=underrun_duration_ms,
            underrun_max_contiguous_ms=underrun_max_ms,
            min_buffer_after_start_ms=(
                int(round(self._min_buffer_after_start_s * 1000))
                if self._min_buffer_after_start_s is not None
                else None
            ),
        )
        self._report = report

        if status == "ok" and self._gate_opened and self._submitted_samples > 0:
            self.history.record(
                actual_duration_s=actual_duration_s,
                features=self.text_features,
                first_packet_s=(
                    (self._first_audio_at - self.request_started_at) if self._first_audio_at is not None else None
                ),
                steady_rtf=actual_rtf,
            )

        if (
            status == "ok"
            and self._gate_opened
            and self._submitted_samples > 0
            and estimated_duration_ms >= _TRUNCATION_ALERT_MIN_ESTIMATED_MS
            and actual_duration_ms < estimated_duration_ms * _TRUNCATION_ALERT_ACTUAL_EST_RATIO
        ):
            self.logger.warning(
                f"合成音频实际时长明显短于文本估算，疑似合成被提前截断 "
                f"(utterance_id={self.utterance_id or '-'}, "
                f"估算 {estimated_duration_ms / 1000:.1f}s, 实际 {actual_duration_ms / 1000:.1f}s, "
                f"发声单位 {self.text_features.units})"
            )

        payload = json.dumps(report.as_dict(), ensure_ascii=False, sort_keys=True)
        if report.degraded or report.timed_out or status != "ok":
            self.logger.warning(f"流式播放结算指标: {payload}")
        else:
            self.logger.info(f"流式播放结算指标: {payload}")
        return report


__all__ = [
    "Pcm16Framer",
    "PlaybackStartTimeoutError",
    "StreamingPlaybackController",
    "StreamingPlaybackHistories",
    "StreamingPlaybackHistory",
    "StreamingPlaybackReport",
    "TextFeatures",
    "estimate_text_features",
    "iter_aligned_pcm16",
]
