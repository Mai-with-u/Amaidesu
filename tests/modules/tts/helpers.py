"""TTS 引擎测试共享的替身与事件录制。"""

from __future__ import annotations

import base64
import json
import struct
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np

from src.modules.audio.pcm_stream_buffer import UnderrunStats
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.utterance import (
    UtteranceFailedPayload,
    UtteranceFinishedPayload,
    UtteranceStartedPayload,
)
from src.modules.llm.payload import Response
from tests.modules.llm.fakes import FakeLLMManager


def sse_event(payload: Dict[str, Any]) -> bytes:
    """把一段 JSON 包成单条 SSE 事件（``data:`` 行 + 空行结尾）。"""
    return b"data: " + json.dumps(payload).encode() + b"\n\n"


def sse_audio_delta(pcm: bytes, *, response_format: str = "pcm", audio_field: str = "delta") -> bytes:
    """OpenAI speech 事件流的增量音频事件：PCM 经 base64 装在音频字段里。

    ``audio_field`` 默认 ``delta``（自建 GPT-SoVITS 网关的命名）；官方
    ``SpeechAudioDeltaEvent`` 用 ``audio``，需要验官方形状时显式传入。
    """
    return sse_event(
        {
            "type": "speech.audio.delta",
            audio_field: base64.b64encode(pcm).decode("ascii"),
            "response_format": response_format,
        }
    )


LIFECYCLE_EVENTS = (
    (CoreEvents.TTS_UTTERANCE_STARTED, UtteranceStartedPayload),
    (CoreEvents.TTS_UTTERANCE_FINISHED, UtteranceFinishedPayload),
    (CoreEvents.TTS_UTTERANCE_FAILED, UtteranceFailedPayload),
)


def record_lifecycle(bus: EventBus) -> list[tuple[str, object]]:
    """订阅 started / finished / failed 三类事件，按到达序记录 (事件名, 载荷)。"""
    captured: list[tuple[str, object]] = []

    async def capture(event_name: str, data: object, source: str) -> None:
        captured.append((event_name, data))

    for name, model in LIFECYCLE_EVENTS:
        bus.on(name, capture, model_class=model)
    return captured


def make_audio_manager() -> MagicMock:
    """声卡管理器替身：play_audio 会被 await 所以用 AsyncMock，流式三件套与 stop_audio 是同步方法。"""
    return MagicMock(play_audio=AsyncMock())


async def setup_with_audio_manager(provider, mgr: Optional[MagicMock] = None) -> MagicMock:
    """提前完成 setup 并把声卡管理器换成替身，handle_speech 的自治 ensure_setup 就不会再覆盖它。

    引擎内部用 ``from src.modules.audio import ProcessAudioDeviceManager`` 构造，所以拦截构造函数本身。
    """
    mgr = mgr or make_audio_manager()
    with patch("src.modules.audio.ProcessAudioDeviceManager", return_value=mgr):
        await provider.setup()
    return mgr


def make_wav_base64(sample_count: int = 2400) -> str:
    """最小合法 WAV（24kHz 单声道 int16 静音）的 base64 串。"""
    data = b"\x00\x00" * sample_count
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(data),
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        24000,
        48000,
        2,
        16,
        b"data",
        len(data),
    )
    return base64.b64encode(header + data).decode("ascii")


def audio_response(
    *,
    audio_base64: Optional[str] = None,
    content: Optional[str] = None,
    success: bool = True,
    error: Optional[str] = None,
) -> Response:
    """全模态模型的音频应答；audio_base64 缺省给一段合法 WAV，传空串表示应答里没有音频。"""
    return Response(
        success=success,
        content=content,
        error=error,
        audio_base64=audio_base64 if audio_base64 is not None else make_wav_base64(),
        audio_format="wav",
    )


class FakeLLM(FakeLLMManager):
    """AudioLLMInvoker 形状的记录替身（统一假件 :class:`FakeLLMManager` 的薄封装）。"""

    def __init__(self, response: Optional[Response] = None, error: Optional[Exception] = None) -> None:
        super().__init__(response, error=error)


def fake_http_session():
    """替换 Voicebox 的 aiohttp 会话：setup 的健康检查不打真实网络，会话保持未关闭状态。"""
    return patch(
        "src.modules.tts.backends.voicebox.provider.aiohttp.ClientSession", return_value=MagicMock(closed=False)
    )


class SimulatedBreezeAudioManager:
    """用可推进假时钟模拟真实播放器消费与欠载补零，不拉声卡子进程。

    写入时按假时钟推进播放游标：缓冲耗尽且上游未到句尾时记一次真实欠载，
    补块到达后无缝继续；打开会话后首个写入触发开播回调，与生产播放器的
    “预缓冲为 0、首批 PCM 到达即开播”行为一致。
    """

    def __init__(self, clock_ms: Callable[[], int], sample_rate: int = 24000) -> None:
        self._clock_ms = clock_ms
        self.sample_rate = sample_rate
        self._callback: Optional[Callable[[str], None]] = None
        self._utterance_id = ""
        self._session_open = False
        self.started = False
        self._buffer_frames = 0.0
        self._last_s: Optional[float] = None
        self._started_s: Optional[float] = None
        self._in_underrun = False
        self._underrun_events = 0
        self._underrun_frames = 0.0
        self._max_contiguous_frames = 0.0
        self._current_underrun_frames = 0.0
        self._played_frames = 0.0
        self.writes: List[tuple[float, int]] = []
        self.stop_calls: List[bool] = []

    def _now(self) -> float:
        return self._clock_ms() / 1000.0

    def set_playback_started_callback(self, callback: Optional[Callable[[str], None]]) -> None:
        self._callback = callback

    def warmup(self) -> None:
        return None

    def open_output_stream(self) -> object:
        return object()

    def start_prepared_stream(self, stream: Any, utterance_id: str = "") -> None:
        _ = stream
        self._utterance_id = utterance_id
        self._session_open = True
        self.started = False
        self._buffer_frames = 0.0
        self._last_s = None
        self._started_s = None
        self._in_underrun = False
        self._underrun_events = 0
        self._underrun_frames = 0.0
        self._max_contiguous_frames = 0.0
        self._current_underrun_frames = 0.0
        self._played_frames = 0.0
        self.writes = []
        self.stop_calls = []

    def _advance_to(self, now: float) -> None:
        if not self.started or self._last_s is None:
            self._last_s = now
            return
        dt = max(0.0, now - self._last_s)
        self._last_s = now
        if dt <= 0:
            return
        consume = min(self._buffer_frames, dt * self.sample_rate)
        self._buffer_frames -= consume
        self._played_frames += consume
        leftover_s = (dt * self.sample_rate - consume) / self.sample_rate
        if leftover_s <= 1e-9:
            self._in_underrun = False
            self._current_underrun_frames = 0.0
            return
        if not self._in_underrun:
            self._in_underrun = True
            self._underrun_events += 1
            self._current_underrun_frames = 0.0
        missing_frames = leftover_s * self.sample_rate
        self._underrun_frames += missing_frames
        self._current_underrun_frames += missing_frames
        self._max_contiguous_frames = max(self._max_contiguous_frames, self._current_underrun_frames)

    def write_chunk(self, chunk: np.ndarray) -> None:
        arr = np.asarray(chunk).reshape(-1)
        if arr.size == 0:
            return
        now = self._now()
        if not self.started:
            self.started = True
            self._started_s = now
            self._last_s = now
            if self._callback is not None:
                self._callback(self._utterance_id)
        else:
            self._advance_to(now)
        self._buffer_frames += float(arr.size)
        self._in_underrun = False
        self._current_underrun_frames = 0.0
        self.writes.append((now, int(arr.size)))

    @property
    def buffered_frames(self) -> int:
        return int(max(0.0, self._buffer_frames))

    @property
    def is_stream_started(self) -> bool:
        return self.started

    @property
    def stream_underrun_stats(self) -> UnderrunStats:
        return UnderrunStats(
            events=self._underrun_events,
            frames=int(round(self._underrun_frames)),
            max_contiguous_frames=int(round(self._max_contiguous_frames)),
            played_frames=int(round(self._played_frames)),
            sample_rate=self.sample_rate,
        )

    @property
    def driver_statuses(self) -> List[str]:
        return []

    def stop_stream(self, discard_pending: bool = False) -> None:
        self.stop_calls.append(bool(discard_pending))
        if not self._session_open:
            return
        now = self._now()
        if discard_pending:
            self._buffer_frames = 0.0
            self._session_open = False
            self.started = False
            return
        if not self.started and self._buffer_frames > 0:
            self.started = True
            self._started_s = now
            self._last_s = now
            if self._callback is not None:
                self._callback(self._utterance_id)
        if self.started:
            self._advance_to(now)
            # 句尾到达后余量按实时节奏排空，不再记欠载
            self._played_frames += self._buffer_frames
            self._buffer_frames = 0.0
        self._session_open = False
        self.started = False

    def stop_audio(self) -> None:
        return None
