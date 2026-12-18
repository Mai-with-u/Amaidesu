"""OpenAI TTS 流式起播回归：Breeze 时间线、延迟指标、重试总等待与取消。"""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator, List, Sequence
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest

from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.speech import StreamerSpeechPayload
from src.modules.tts.backends.openai.client import OpenAITTSApiError
from src.modules.tts.backends.openai.provider import SAMPLE_RATE, OpenAITTSProvider
from src.modules.tts.streaming_playback import PlaybackStartTimeoutError
from tests.helpers import FakeClock
from tests.modules.tts.helpers import (
    SimulatedBreezeAudioManager,
    make_audio_manager,
    record_lifecycle,
    setup_with_audio_manager,
)


def _breeze_schedule(
    total_audio_s: float,
    *,
    first_packet_ms: int = 600,
    rtf: float = 1.7,
    chunk_s: float = 0.25,
) -> List[tuple[int, bytes]]:
    """模拟 Breeze：首包到达后按 RTF 慢于实时逐块产出 24k mono s16le PCM。"""
    chunk_samples = int(chunk_s * SAMPLE_RATE)
    count = int(round(total_audio_s / chunk_s))
    payload = np.zeros(chunk_samples, dtype=np.int16).tobytes()
    schedule: List[tuple[int, bytes]] = []
    for index in range(count):
        at_ms = round(first_packet_ms + index * chunk_s * rtf * 1000.0)
        schedule.append((at_ms, payload))
    return schedule


def _timeline_client(
    fake_clock: FakeClock,
    schedule: Sequence[tuple[int, bytes]],
) -> MagicMock:
    """按绝对毫秒时间线推进假时钟并产出块的客户端替身。"""
    client = MagicMock()
    client.close = AsyncMock()

    async def _gen(_text: str) -> AsyncIterator[bytes]:
        last_ms = 0
        for at_ms, payload in schedule:
            if at_ms > last_ms:
                fake_clock.tick(at_ms - last_ms)
                last_ms = at_ms
            yield payload

    client.stream_synthesize = MagicMock(side_effect=lambda text: _gen(text))
    return client


def _provider(
    fake_clock: FakeClock,
    *,
    mode: str,
    text: str,
    event_bus: EventBus | None = None,
    **playback_overrides: Any,
) -> OpenAITTSProvider:
    playback = {
        "mode": mode,
        "fixed_prebuffer_ms": 2500,
        "max_wait_ms": 5000,
        "safety_margin_ms": 500,
        "degrade_policy": "wait_full",
        "initial_chars_per_second": 4.0,
        "initial_first_packet_ms": 600,
        "initial_rtf": 1.7,
    }
    playback.update(playback_overrides)
    return OpenAITTSProvider(
        config={
            "type": "openai_tts",
            "api_key": "sk-test",
            "voice": "alloy",
            "playback": playback,
        },
        event_bus=event_bus,
        clock=lambda: fake_clock.now_ms() / 1000.0,
        wall_clock_ms=fake_clock.now_ms,
    )


async def _run_timeline(
    *,
    mode: str,
    text: str,
    total_audio_s: float,
) -> tuple[Any, SimulatedBreezeAudioManager]:
    fake_clock = FakeClock(start_ms=0)
    manager = SimulatedBreezeAudioManager(fake_clock.now_ms, sample_rate=SAMPLE_RATE)
    provider = _provider(fake_clock, mode=mode, text=text)
    await setup_with_audio_manager(provider, manager)
    provider.client = _timeline_client(fake_clock, _breeze_schedule(total_audio_s, first_packet_ms=600, rtf=1.7))
    await provider.handle_speech(text, utterance_id=f"utt_{mode}")
    report = provider.get_stats()["streaming_playback"]["last_report"]
    return report, manager


async def test_breeze_short_sentence_adaptive_opens_earlier_than_fixed_without_underrun() -> None:
    text = "哈" * 16
    adaptive, adaptive_manager = await _run_timeline(mode="adaptive", text=text, total_audio_s=4.0)
    fixed, fixed_manager = await _run_timeline(mode="fixed", text=text, total_audio_s=4.0)

    assert adaptive["request_to_playback_ms"] < fixed["request_to_playback_ms"]
    assert adaptive["request_to_playback_ms"] == int(adaptive_manager.writes[0][0] * 1000)
    assert fixed["request_to_playback_ms"] == int(fixed_manager.writes[0][0] * 1000)
    assert adaptive["degraded"] is False
    assert adaptive["underrun_events"] == 0 and fixed["underrun_events"] == 0
    assert adaptive["underrun_duration_ms"] == 0 and fixed["underrun_duration_ms"] == 0


async def test_breeze_long_sentence_adaptive_degrades_to_wait_full_while_fixed_underruns() -> None:
    text = "哈" * 32
    adaptive, adaptive_manager = await _run_timeline(mode="adaptive", text=text, total_audio_s=8.0)
    fixed, fixed_manager = await _run_timeline(mode="fixed", text=text, total_audio_s=8.0)

    # fixed 固定 2.5s 在 5 秒红线内开口，但后面生成跟不上，出现明显欠载
    assert fixed["request_to_playback_ms"] < 5000
    assert fixed["underrun_events"] >= 1
    assert fixed["underrun_duration_ms"] > 1000
    # adaptive 在 5 秒内无法保证连续，明确降级为等整句生成完再播，不掩盖红线
    assert adaptive["degraded"] is True
    assert adaptive["degrade_policy"] == "wait_full"
    assert adaptive["degrade_reason"] == "max_wait_reached"
    assert adaptive["timed_out"] is False
    assert adaptive["request_to_playback_ms"] == int(adaptive_manager.writes[0][0] * 1000)
    assert adaptive["underrun_events"] == 0
    assert adaptive["underrun_duration_ms"] == 0
    assert adaptive["request_to_playback_ms"] > fixed["request_to_playback_ms"]
    assert adaptive_manager.writes and len(adaptive_manager.writes) == 1
    assert fixed_manager.writes and len(fixed_manager.writes) > 1


async def test_enqueue_and_request_to_playback_latencies_are_recorded(event_bus: EventBus) -> None:
    fake_clock = FakeClock(start_ms=0)
    manager = SimulatedBreezeAudioManager(fake_clock.now_ms, sample_rate=SAMPLE_RATE)
    provider = _provider(fake_clock, mode="none", text="你好世界", event_bus=event_bus)
    await setup_with_audio_manager(provider, manager)
    provider.client = _timeline_client(fake_clock, _breeze_schedule(0.5, first_packet_ms=600))

    await event_bus.emit(
        CoreEvents.STREAMER_SPEECH,
        StreamerSpeechPayload(
            utterance_id="utt_latency",
            text="你好世界",
            emotion="neutral",
            emotion_intensity=0.5,
            timestamp_ms=0,
        ),
        source="test",
    )
    await event_bus.wait_until_drained()
    await provider.handle_speech("你好世界", utterance_id="utt_latency")

    report = provider.get_stats()["streaming_playback"]["last_report"]
    assert report["request_to_playback_ms"] == 600
    assert report["enqueue_to_playback_ms"] == 600
    assert report["first_packet_ms"] == 600
    assert report["prestart_wait_ms"] == 600


async def test_retry_does_not_reset_total_wait_or_first_packet_deadline(event_bus: EventBus) -> None:
    fake_clock = FakeClock(start_ms=0)
    manager = make_audio_manager()

    async def _fake_sleep(seconds: float) -> None:
        fake_clock.tick(int(round(seconds * 1000)))

    provider = OpenAITTSProvider(
        config={
            "type": "openai_tts",
            "api_key": "sk-test",
            "voice": "alloy",
            "playback": {
                "mode": "adaptive",
                "max_wait_ms": 3000,
                "degrade_policy": "fail",
            },
        },
        event_bus=event_bus,
        busy_retry_delays_ms=(1500, 2000),
        sleep_fn=_fake_sleep,
        clock=lambda: fake_clock.now_ms() / 1000.0,
        wall_clock_ms=fake_clock.now_ms,
    )
    captured = record_lifecycle(event_bus)
    attempts = {"n": 0}

    def _stream_factory(_text: str) -> AsyncIterator[bytes]:
        attempt = attempts["n"]
        attempts["n"] += 1

        async def _gen() -> AsyncIterator[bytes]:
            if attempt < 2:
                raise OpenAITTSApiError("接口返回 HTTP 503: busy", status_code=503)
            await asyncio.Event().wait()
            yield b""

        return _gen()

    client = MagicMock()
    client.close = AsyncMock()
    client.stream_synthesize = MagicMock(side_effect=_stream_factory)
    await setup_with_audio_manager(provider, manager)
    provider.client = client

    with pytest.raises(PlaybackStartTimeoutError, match="未收到首包"):
        await provider.handle_speech("你好", utterance_id="utt_retry_timeout")
    await event_bus.wait_until_drained()

    assert attempts["n"] == 3
    assert fake_clock.now_ms() == 3500
    report = provider.get_stats()["streaming_playback"]["last_report"]
    assert report["retry_count"] == 2
    assert report["timed_out"] is True
    assert report["timeout_reason"] == "first_packet_timeout"
    assert report["request_to_playback_ms"] is None
    failed = [p for name, p in captured if name == CoreEvents.TTS_UTTERANCE_FAILED]
    assert len(failed) == 1 and "未收到首包" in failed[0].error_message


async def test_cancel_while_prebuffering_discards_pending_without_playback(event_bus: EventBus) -> None:
    fake_clock = FakeClock(start_ms=0)
    manager = SimulatedBreezeAudioManager(fake_clock.now_ms, sample_rate=SAMPLE_RATE)
    provider = _provider(fake_clock, mode="fixed", text="你好", event_bus=event_bus)
    await setup_with_audio_manager(provider, manager)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def _slow_stream(_text: str) -> AsyncIterator[bytes]:
        fake_clock.tick(100)
        yield np.zeros(2400, dtype=np.int16).tobytes()
        entered.set()
        await release.wait()

    client = MagicMock()
    client.close = AsyncMock()
    client.stream_synthesize = MagicMock(side_effect=_slow_stream)
    provider.client = client
    captured = record_lifecycle(event_bus)

    task = asyncio.create_task(provider.handle_speech("你好", utterance_id="utt_cancel_prebuffer"))
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await event_bus.wait_until_drained()

    assert manager.writes == []
    assert manager.stop_calls[-1] is True
    assert [name for name, _ in captured] == [CoreEvents.TTS_UTTERANCE_STARTED]
    report = provider.get_stats()["streaming_playback"]["last_report"]
    assert report["status"] == "cancelled"
