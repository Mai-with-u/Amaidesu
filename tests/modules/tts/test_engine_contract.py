"""七个 TTS 引擎的共同契约：utterance 生命周期事件、失败上抛、TTSProvider 协议、已退役的工具化入口"""

from __future__ import annotations

import asyncio
import importlib.util
from contextlib import ExitStack
from typing import Any, Callable
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest

from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.utterance import (
    UtteranceFailedPayload,
    UtteranceFinishedPayload,
    UtteranceStartedPayload,
)
from src.modules.tts import TTSProvider
from src.modules.tts.backends.edge.provider import EdgeTTSProvider
from src.modules.tts.backends.gptsovits.provider import DTYPE, GPTSoVITSProvider
from src.modules.tts.backends.index_tts.provider import IndexTTSProvider
from src.modules.tts.backends.minimax.provider import MiniMaxTTSProvider
from src.modules.tts.backends.omni.provider import OmniTTSProvider
from src.modules.tts.backends.openai.provider import OpenAITTSProvider
from src.modules.tts.backends.voicebox.provider import VoiceboxProvider
from src.modules.tts.protocol import TTSProvider as TTSProviderDirect
from src.modules.tts.protocol import TtsObservation
from tests.modules.tts.helpers import (
    FakeLLM,
    audio_response,
    fake_http_session,
    make_audio_manager,
    record_lifecycle,
    setup_with_audio_manager,
)


class _Engine:
    """一个引擎的装配与合成替身。

    build 构造 Provider；prepare 在 setup 之后补齐替身；synth_patches 打开成功/失败的合成补丁。
    """

    name: str
    duration_ms: int | None  # started 事件里的时长：全量引擎是精确值，流式引擎是 None
    finished_ms: int | None = None  # finished 事件里的时长；None 时沿用 duration_ms 的断言口径
    sent_text: Callable[[], str]  # synth_patches 之后可读：送进合成的文本（规范化后）

    def build(self, bus: EventBus | None, fail: bool) -> Any:
        raise NotImplementedError

    def setup_patches(self, stack: ExitStack) -> None:
        return None

    async def prepare(self, provider: Any) -> None:
        return None

    def synth_patches(self, provider: Any, stack: ExitStack, fail: bool) -> None:
        raise NotImplementedError


class _Edge(_Engine):
    name, duration_ms = "edge_tts", 1000  # 48000 样本 @ 48kHz

    def build(self, bus, fail):
        return EdgeTTSProvider(config={"type": "edge_tts"}, event_bus=bus)

    def synth_patches(self, provider, stack, fail):
        synth = AsyncMock(side_effect=RuntimeError("boom") if fail else None)
        synth.return_value = (np.zeros(48000, dtype=np.float32), 48000)
        stack.enter_context(patch.object(provider, "synthesize", new=synth))
        self.sent_text = lambda: synth.call_args.args[0]


class _Voicebox(_Engine):
    name, duration_ms = "voicebox", 2000  # 48000 样本 @ 24kHz

    def build(self, bus, fail):
        return VoiceboxProvider(config={"type": "voicebox", "profile_id": "p1", "sample_rate": 24000}, event_bus=bus)

    def setup_patches(self, stack):
        stack.enter_context(fake_http_session())  # setup 的健康检查不打真实网络

    def synth_patches(self, provider, stack, fail):
        create = AsyncMock(side_effect=RuntimeError("boom")) if fail else AsyncMock(return_value="gen-1")
        stack.enter_context(patch.object(provider, "_create_generation", new=create))
        self.sent_text = lambda: create.call_args.args[0]
        stack.enter_context(patch.object(provider, "_wait_for_completion", new=AsyncMock()))
        stack.enter_context(patch.object(provider, "_download_audio", new=AsyncMock(return_value=b"raw")))
        stack.enter_context(patch("src.modules.tts.wav_decoder.extract_pcm_from_wav", return_value=bytes(48000 * 2)))


class _GptSovits(_Engine):
    name, duration_ms = "gptsovits", None  # 流式引擎：合成未完，started 时长为 None
    finished_ms = 64  # 两块 1024 样本 @ 32kHz，finished 按写往声卡的样本数精确计算

    def build(self, bus, fail):
        # api_v2 每请求必填参考音频，走合成路径要用已配置参考音频的引擎
        config = {"type": "gptsovits", "ref_audio_path": "referenceAudio/ref.wav", "prompt_text": "参考转写"}
        return GPTSoVITSProvider(config=config, event_bus=bus)

    async def prepare(self, provider):
        provider.tts_client = MagicMock()  # 预热任务走替身客户端，不连真实服务
        if provider._warmup_task is not None:  # setup 调度的预热任务要收尾，避免测试 loop 关闭时残留
            await asyncio.gather(provider._warmup_task, return_exceptions=True)

    def synth_patches(self, provider, stack, fail):
        stream = MagicMock(side_effect=RuntimeError("boom")) if fail else MagicMock(return_value=iter([b"c1", b"c2"]))
        stack.enter_context(patch.object(provider, "tts_client", new=MagicMock(tts_stream=stream)))
        self.sent_text = lambda: stream.call_args.kwargs["text"]

        async def decode(chunk: bytes, dtype: Any = None) -> np.ndarray:
            return np.arange(1024, dtype=DTYPE)

        stack.enter_context(patch("src.modules.tts.wav_decoder.decode_wav_chunk", new=decode))


class _Omni(_Engine):
    name, duration_ms = "omni_tts", 100  # 2400 样本 @ 24kHz

    def build(self, bus, fail):
        self.llm = FakeLLM(error=RuntimeError("boom")) if fail else FakeLLM(audio_response())
        return OmniTTSProvider(config={"type": "omni_tts", "voice": "Chelsie"}, event_bus=bus, llm_service=self.llm)

    def synth_patches(self, provider, stack, fail):
        self.sent_text = lambda: self.llm.calls[0]["input"]  # 合成走 FakeLLM，无需补丁


class _Minimax(_Engine):
    name, duration_ms = "minimax_tts", None  # 流式引擎：合成未完，started 时长为 None
    finished_ms = 85  # 两块各 1024 样本 @ 24kHz，finished 按写往声卡的样本数精确计算

    def build(self, bus, fail):
        config = {"type": "minimax_tts", "api_key": "mk-test", "voice_id": "female-tianmei"}
        return MiniMaxTTSProvider(config=config, event_bus=bus)

    def synth_patches(self, provider, stack, fail):
        async def _gen(_text: str):
            if fail:
                raise RuntimeError("boom")
            yield b"\x00\x00" * 1024
            yield b"\x00\x00" * 1024

        client = MagicMock()
        client.stream_synthesize = MagicMock(side_effect=lambda text: _gen(text))
        stack.enter_context(patch.object(provider, "client", new=client))
        self.sent_text = lambda: client.stream_synthesize.call_args.args[0]


class _OpenAI(_Engine):
    name, duration_ms = "openai_tts", None  # 流式引擎：合成未完，started 时长为 None
    finished_ms = 85  # 两块各 1024 样本 @ 24kHz，finished 按写往声卡的样本数精确计算

    def build(self, bus, fail):
        config = {"type": "openai_tts", "api_key": "sk-test", "voice": "alloy"}
        return OpenAITTSProvider(config=config, event_bus=bus)

    def synth_patches(self, provider, stack, fail):
        async def _gen(_text: str):
            if fail:
                raise RuntimeError("boom")
            yield b"\x00\x00" * 1024
            yield b"\x00\x00" * 1024

        client = MagicMock()
        client.stream_synthesize = MagicMock(side_effect=lambda text: _gen(text))
        stack.enter_context(patch.object(provider, "client", new=client))
        self.sent_text = lambda: client.stream_synthesize.call_args.args[0]


class _IndexTTS(_Engine):
    name, duration_ms = "index_tts", None  # 流式引擎：合成未完，started 时长为 None
    finished_ms = 64  # 两块各 1024 样本 @ 32kHz，finished 按写往声卡的样本数精确计算

    def build(self, bus, fail):
        return IndexTTSProvider(config={"type": "index_tts", "sample_rate": 32000}, event_bus=bus)

    async def prepare(self, provider):
        provider.client = MagicMock()  # 预热任务走替身客户端，不连真实服务
        if provider._warmup_task is not None:  # setup 调度的预热任务要收尾，避免测试 loop 关闭时残留
            await asyncio.gather(provider._warmup_task, return_exceptions=True)

    def synth_patches(self, provider, stack, fail):
        async def _gen(_text: str, emo_vector=None):
            if fail:
                raise RuntimeError("boom")
            yield b"\x00\x00" * 1024
            yield b"\x00\x00" * 1024

        client = MagicMock()
        client.stream_synthesize = MagicMock(side_effect=lambda text, emo_vector=None: _gen(text, emo_vector))
        stack.enter_context(patch.object(provider, "client", new=client))
        self.sent_text = lambda: client.stream_synthesize.call_args.args[0]


ENGINES = [_Edge(), _Voicebox(), _GptSovits(), _Omni(), _Minimax(), _OpenAI(), _IndexTTS()]


def _skip_unless_edge_tts_installed() -> None:
    """edge_tts 是可选依赖（pyproject 的 [edge] extra）：未安装时跳过会触发引擎已安装检查的用例。"""
    if importlib.util.find_spec("edge_tts") is None:
        pytest.skip("缺可选依赖 edge-tts（安装项目的 [edge] extra 后可运行）")


async def _speak(
    engine: _Engine, bus: EventBus | None, *, utterance_id: str | None, fail: bool = False, text: str = "你好"
) -> None:
    if isinstance(engine, _Edge):  # 只有 edge 的 setup 会检查真包是否已导入；接线替身用例（create=True）不在此列
        _skip_unless_edge_tts_installed()
    provider = engine.build(bus, fail)
    with ExitStack() as stack:
        engine.setup_patches(stack)
        await setup_with_audio_manager(provider, make_audio_manager())
    await engine.prepare(provider)
    with ExitStack() as stack:
        engine.synth_patches(provider, stack, fail)
        await provider.handle_speech(text, utterance_id=utterance_id)


@pytest.mark.parametrize("engine", ENGINES, ids=lambda e: e.name)
async def test_utterance_events_started_then_finished(engine: _Engine, event_bus: EventBus) -> None:
    captured = record_lifecycle(event_bus)
    await _speak(engine, event_bus, utterance_id="utt_1")
    await event_bus.cleanup()  # 等后台派发完成

    assert [name for name, _ in captured] == [CoreEvents.TTS_UTTERANCE_STARTED, CoreEvents.TTS_UTTERANCE_FINISHED]
    started, finished = (payload for _, payload in captured)
    assert isinstance(started, UtteranceStartedPayload) and isinstance(finished, UtteranceFinishedPayload)
    assert (started.utterance_id, started.speech_text, started.engine) == ("utt_1", "你好", engine.name)
    assert started.duration_ms == engine.duration_ms
    assert (finished.utterance_id, finished.engine) == ("utt_1", engine.name)
    expected_finished = engine.finished_ms if engine.finished_ms is not None else engine.duration_ms
    if expected_finished is not None:
        assert finished.duration_ms == expected_finished


@pytest.mark.parametrize("engine", ENGINES, ids=lambda e: e.name)
async def test_event_keeps_the_original_text_while_synthesis_gets_the_normalized_one(
    engine: _Engine, event_bus: EventBus
) -> None:
    """含符号文本：事件 speech_text 传规范化前原文（字幕等展示面不被清洗改写），清洗只进合成侧。"""
    captured = record_lifecycle(event_bus)
    await _speak(engine, event_bus, utterance_id="utt_sym", text="大家好～(鼓掌)")
    await event_bus.cleanup()

    started = next(payload for name, payload in captured if name == CoreEvents.TTS_UTTERANCE_STARTED)
    assert started.speech_text == "大家好～(鼓掌)"
    sent = engine.sent_text()
    assert sent != started.speech_text and "～" not in sent  # 符号映射为停顿，与展示文本分离


@pytest.mark.parametrize("engine", ENGINES, ids=lambda e: e.name)
async def test_no_utterance_id_or_no_bus_emits_nothing_and_does_not_raise(engine: _Engine, event_bus: EventBus) -> None:
    captured = record_lifecycle(event_bus)
    await _speak(engine, event_bus, utterance_id=None)  # 手动/直调场景无 utterance 上下文
    await _speak(engine, None, utterance_id="utt_no_bus")  # event_bus=None 静默跳过
    await event_bus.cleanup()
    assert captured == []


@pytest.mark.parametrize("engine", ENGINES, ids=lambda e: e.name)
async def test_synthesis_failure_emits_failed_and_reraises(engine: _Engine, event_bus: EventBus) -> None:
    captured = record_lifecycle(event_bus)
    with pytest.raises(RuntimeError, match="boom"):  # 异常继续上抛，由编排队列兜底
        await _speak(engine, event_bus, utterance_id="utt_fail", fail=True)
    await event_bus.cleanup()

    failed = [p for name, p in captured if name == CoreEvents.TTS_UTTERANCE_FAILED]
    assert len(failed) == 1 and isinstance(failed[0], UtteranceFailedPayload)
    assert (failed[0].utterance_id, failed[0].engine, failed[0].speech_text) == ("utt_fail", engine.name, "你好")
    assert "boom" in failed[0].error_message
    assert not any(name == CoreEvents.TTS_UTTERANCE_FINISHED for name, _ in captured)


def _streaming_provider_builders() -> list[tuple[str, Callable[[Any], Any]]]:
    """四个流式引擎（走 open_output_stream 播放通路）的 (名字, 注入播放器工厂的构造闭包)。"""

    def _make_builder(name: str) -> Callable[..., Any]:
        def _build(mgr: Any = None, bus: Any = None) -> Any:
            def _factory() -> Any:
                return mgr

            kwargs: dict[str, Any] = {"audio_manager_factory": _factory}
            if bus is not None:
                kwargs["event_bus"] = bus
            if name == "openai_tts":
                return OpenAITTSProvider(config={"type": "openai_tts", "api_key": "sk", "voice": "alloy"}, **kwargs)
            if name == "minimax_tts":
                return MiniMaxTTSProvider(config={"type": "minimax_tts", "api_key": "mk", "voice_id": "v"}, **kwargs)
            if name == "gptsovits":
                return GPTSoVITSProvider(
                    config={"type": "gptsovits", "ref_audio_path": "ref.wav", "prompt_text": "参考"},
                    **kwargs,
                )
            return IndexTTSProvider(config={"type": "index_tts"}, **kwargs)

        return _build

    return [(name, _make_builder(name)) for name in ("openai_tts", "minimax_tts", "gptsovits", "index_tts")]


@pytest.mark.parametrize(
    ("name", "build"),
    _streaming_provider_builders(),
    ids=[name for name, _ in _streaming_provider_builders()],
)
async def test_playback_warmup_builds_manager_and_setup_reuses_it(name: str, build: Callable[[Any], Any]) -> None:
    """装配期播放预热经注入工厂造播放器并保活；setup 已有播放器时直接复用不重造。

    背景（2026-12-07 场 90 事故）：播放子进程懒到第一句才拉起，冷启动数秒
    撞首句 open 握手超时，整句静音且记录上写正常完成。
    """
    mgr = MagicMock()
    provider = build(mgr)
    provider.warmup_playback()
    assert provider.audio_manager is mgr and mgr.warmup.called

    # setup 不重造：预热先到先得后，setup 复用同一播放器
    with patch("src.modules.audio.ProcessAudioDeviceManager") as ctor:
        await provider.setup()
    assert provider.audio_manager is mgr
    ctor.assert_not_called()
    await provider.cleanup()


@pytest.mark.parametrize(
    ("name", "build"),
    _streaming_provider_builders(),
    ids=[name for name, _ in _streaming_provider_builders()],
)
async def test_open_stream_failure_emits_failed_and_reraises(
    name: str, build: Callable[[Any], Any], event_bus: EventBus
) -> None:
    """打开播放会话失败按语句失败记录（tts.utterance.failed）并上抛，不再静音走完整句。

    旧行为 open 失败返回 None 时整句静音且记录写 finished（场 90 实证）。
    """
    captured = record_lifecycle(event_bus)
    mgr = MagicMock()
    mgr.open_output_stream.side_effect = RuntimeError("打开声卡输出流失败: boom")
    provider = build(mgr, bus=event_bus)
    await setup_with_audio_manager(provider, mgr)
    if name == "gptsovits":
        # 合成客户端走替身（setup 后替换，同 test_engine_contract 的 prepare 模式）：
        # gptsovits 先合成后开流，open 失败发生在合成开始之后，替换只为兜住失败路径的收尾
        provider.tts_client = MagicMock(tts_stream=MagicMock())  # type: ignore[assignment]
    with pytest.raises(RuntimeError, match="boom"):
        await provider.handle_speech("你好", utterance_id="utt_open_fail")
    await event_bus.cleanup()

    failed = [p for name_, p in captured if name_ == CoreEvents.TTS_UTTERANCE_FAILED]
    assert len(failed) == 1 and isinstance(failed[0], UtteranceFailedPayload)
    assert "boom" in failed[0].error_message
    assert not any(name_ == CoreEvents.TTS_UTTERANCE_FINISHED for name_, _ in captured)


def _instances() -> list[Any]:
    return [
        EdgeTTSProvider(config={}),
        GPTSoVITSProvider(config={}),
        VoiceboxProvider(config={}),
        OmniTTSProvider(config={}, llm_service=object()),  # llm_service 是 Omni 的构造硬前置
        MiniMaxTTSProvider(config={}),
        OpenAITTSProvider(config={}),
        IndexTTSProvider(config={}),
    ]


@pytest.mark.parametrize("provider", _instances(), ids=lambda p: type(p).__name__)
def test_engine_conforms_to_protocol_and_has_no_retired_entrypoints(provider: Any) -> None:
    assert isinstance(provider, TTSProvider)
    assert provider.name == type(provider).PROVIDER_NAME and hasattr(type(provider), "ConfigSchema")
    assert not hasattr(provider, "invoke") and not hasattr(provider, "list_tools")  # 工具化已退役
    assert "output_device_name" not in type(provider).ConfigSchema.model_fields
    assert not hasattr(provider, "output_device_name")


@pytest.mark.parametrize("provider", _instances(), ids=lambda p: type(p).__name__)
def test_engine_conforms_to_observation_protocol(provider: Any) -> None:
    """只读观察者契约：六个引擎都满足 TtsObservation（dashboard 只读依赖按它收窄）。"""
    assert isinstance(provider, TtsObservation)


@pytest.mark.parametrize("provider", _instances(), ids=lambda p: type(p).__name__)
def test_playback_warmup_capability_only_on_player_backends(provider: Any) -> None:
    """播放预热能力契约：带本地播放子进程的引擎（GPT-SoVITS/MiniMax/OpenAI/IndexTTS）
    满足 PlaybackWarmup，纯合成型引擎（Edge/Voicebox/Omni）不满足。"""
    from src.modules.tts.protocol import PlaybackWarmup

    has_player_backend = isinstance(
        provider, (GPTSoVITSProvider, MiniMaxTTSProvider, OpenAITTSProvider, IndexTTSProvider)
    )
    assert isinstance(provider, PlaybackWarmup) is has_player_backend


# 播放器装配接线：各引擎默认配置下的播放形状（采样率, 声道, 样本类型），与改动前构造点逐字段一致
_WIRING_ENGINES: tuple[tuple[str, tuple[int, int, type]], ...] = (
    ("edge_tts", (48000, 1, np.float32)),
    ("gptsovits", (32000, 1, np.int16)),
    ("voicebox", (24000, 1, np.int16)),
    ("omni_tts", (24000, 1, np.int16)),
    ("minimax_tts", (24000, 1, np.int16)),
    ("openai_tts", (24000, 1, np.int16)),
    ("index_tts", (22050, 1, np.int16)),
)


def _build_engine_for_wiring(name: str, config: dict[str, Any], sink: Any) -> Any:
    """按引擎名构造 Provider（默认配置 + 可选 playback 覆盖，统一注入哨兵分接）。"""
    config = {"type": name, **config}
    if name == "edge_tts":
        return EdgeTTSProvider(config=config, audio_sink=sink)
    if name == "gptsovits":
        return GPTSoVITSProvider(config=config, audio_sink=sink)
    if name == "voicebox":
        return VoiceboxProvider(config=config, audio_sink=sink, session=MagicMock(closed=False))
    if name == "omni_tts":
        # setup 对音色硬校验：配置面补非空 voice 才能走到播放器装配（音色不进播放器构造参数）
        return OmniTTSProvider(
            config={"type": name, "voice": "Chelsie", **config}, audio_sink=sink, llm_service=object()
        )
    if name == "minimax_tts":
        return MiniMaxTTSProvider(config=config, audio_sink=sink)
    if name == "openai_tts":
        return OpenAITTSProvider(config=config, audio_sink=sink)
    return IndexTTSProvider(config=config, audio_sink=sink)


async def _build_engine_player(name: str, provider: Any) -> MagicMock:
    """经公共入口触发播放器装配，返回被拦截的播放器构造替身。"""
    with patch("src.modules.audio.ProcessAudioDeviceManager") as ctor:
        if name == "edge_tts":
            # edge_tts 是可选依赖，setup 只做 presence 检查：补一个替身进 globals，不触真实合成
            with patch("src.modules.tts.backends.edge.provider.edge_tts", MagicMock(), create=True):
                await provider.setup()
        elif name in ("omni_tts", "voicebox"):
            await provider.setup()
        else:
            provider.warmup_playback()
    return ctor


@pytest.mark.parametrize(
    ("name", "shape"),
    _WIRING_ENGINES,
    ids=[name for name, _ in _WIRING_ENGINES],
)
async def test_playback_config_reaches_player_constructor(name: str, shape: tuple[int, int, type]) -> None:
    """句间缓冲配置经各引擎流入播放器构造参数，默认与显式覆盖两条路径都生效。

    六个非 openai 引擎此前恒吃播放器构造默认（4000），接线后默认值与覆盖值
    都落到构造参数；openai 另带 prebuffer_seconds=0.0（起播时机由流式播放
    控制器决定），其余引擎不带该键、吃构造默认。
    """
    sample_rate, channels, dtype = shape
    sink = object()
    for playback_config in ({}, {"playback": {"sentence_gap_min_buffer_ms": 1234}}):
        provider = _build_engine_for_wiring(name, playback_config, sink)
        ctor = await _build_engine_player(name, provider)
        kwargs = ctor.call_args.kwargs
        assert kwargs["sentence_gap_min_buffer_ms"] == (1234 if playback_config else 4000)
        assert (kwargs["sample_rate"], kwargs["channels"], kwargs["dtype"]) == (sample_rate, channels, dtype)
        assert kwargs["sink"] is sink
        if name == "openai_tts":
            assert kwargs["prebuffer_seconds"] == 0.0
        else:
            assert "prebuffer_seconds" not in kwargs


def test_protocol_rejects_incomplete_objects_and_has_one_public_identity() -> None:
    class MissingHandleSpeech:  # 补齐其他成员以隔离单点缺失
        PROVIDER_NAME = "fake"
        name = "fake"

        class ConfigSchema:
            pass

        async def setup(self) -> None: ...
        async def cleanup(self) -> None: ...
        def get_stats(self) -> dict:
            return {}

    assert not any(isinstance(obj, TTSProvider) for obj in (MissingHandleSpeech(), object(), {}, None))
    assert TTSProvider is TTSProviderDirect  # 包级 re-export 与协议模块是同一对象


# 各引擎的特有行为


async def test_edge_skips_blank_text_and_lazily_sets_up(event_bus: EventBus) -> None:
    _skip_unless_edge_tts_installed()
    provider = EdgeTTSProvider(config={"type": "edge_tts"}, event_bus=event_bus)
    assert provider._has_started is False
    mgr = await setup_with_audio_manager(provider)
    assert provider._has_started is True

    await provider.handle_speech("")  # 空文本跳过渲染，不增计数
    assert provider.render_count == 0
    synth = AsyncMock(return_value=(np.zeros(48000, dtype=np.float32), 48000))
    with patch.object(provider, "synthesize", new=synth):
        await provider.handle_speech("你好")
    assert provider.render_count == 1 and mgr.play_audio.await_count == 1


async def test_edge_synthesize_failure_propagates_instead_of_silent_audio(event_bus: EventBus) -> None:
    """真路径失败上抛：直压 edge_tts.Communicate，穿过真实方法体。

    上面参数化的失败契约用整方法替身换掉 ``synthesize``，守不住
    方法体内部的吞错——引擎曾把合成异常吃掉并返回静音假音频（错误计数与
    failed 事件全被绕过），只有真路径红灯能拦住这类回归。
    """
    provider = EdgeTTSProvider(config={"type": "edge_tts"}, event_bus=event_bus)
    fake_edge = MagicMock(Communicate=MagicMock(side_effect=RuntimeError("boom")))
    with patch("src.modules.tts.backends.edge.provider.edge_tts", fake_edge, create=True):
        with pytest.raises(RuntimeError, match="boom"):
            await provider.synthesize("你好")


async def test_voicebox_without_profile_id_fails_before_synthesis(event_bus: EventBus) -> None:
    provider = VoiceboxProvider(config={"type": "voicebox"}, event_bus=event_bus)  # 不带 profile_id
    with fake_http_session():
        await setup_with_audio_manager(provider)
    with pytest.raises(RuntimeError, match="profile_id"):
        await provider.handle_speech("x")


async def test_index_tts_emotion_maps_to_per_request_vector(event_bus: EventBus) -> None:
    """情绪映射：枚举词→8 维向量随请求携带（强度缩放）；neutral 与词表外不携带（回退静态配置）。"""
    provider = IndexTTSProvider(config={"type": "index_tts"}, event_bus=event_bus)
    await setup_with_audio_manager(provider, make_audio_manager())
    calls: list[dict] = []

    async def _gen(_text: str, emo_vector=None):
        calls.append({"text": _text, "emo_vector": emo_vector})
        yield b"\x00\x00" * 1024

    client = MagicMock()
    client.stream_synthesize = MagicMock(side_effect=lambda text, emo_vector=None: _gen(text, emo_vector))
    provider.client = client
    if provider._warmup_task is not None:
        await asyncio.gather(provider._warmup_task, return_exceptions=True)

    await provider.handle_speech("开心一句", utterance_id="u1", emotion="happy", emotion_intensity=0.5)
    # 官方单维风格：基准喜 0.8 × 强度 0.5 → 偏置 0.9375 后 0.375（总和 0.375 ≤ 0.8 不触发上限）
    assert calls[-1]["emo_vector"] == pytest.approx([0.375, 0, 0, 0, 0, 0, 0, 0])

    await provider.handle_speech("兴奋一句", utterance_id="u2", emotion="excited", emotion_intensity=1.0)
    full = calls[-1]["emo_vector"]
    assert full[0] == pytest.approx(0.6, abs=1e-3)  # 偏置 0.9375 后 0.75 → 0.6 上限压平（音色优先）
    assert sum(full) == pytest.approx(0.6, abs=1e-3)

    await provider.handle_speech("害羞一句", utterance_id="u3", emotion="shy")
    assert calls[-1]["emo_vector"] is None  # 无直接对应维度 → 不携带（回退参考音频情绪锚）

    await provider.handle_speech("中性一句", utterance_id="u4", emotion="neutral")
    assert calls[-1]["emo_vector"] is None

    await provider.handle_speech("词表外一句", utterance_id="u5", emotion="wtf")
    assert calls[-1]["emo_vector"] is None


async def test_index_tts_debug_synthesize_returns_full_wav_and_rejects_blank(event_bus: EventBus) -> None:
    """调试试听契约：返回整段 wav 字节、纯空白文本早退；overrides 为 GSV 签名占位不生效。"""
    provider = IndexTTSProvider(config={"type": "index_tts"}, event_bus=event_bus)
    await setup_with_audio_manager(provider, make_audio_manager())
    client = MagicMock()
    client.synthesize_full = AsyncMock(return_value=b"WAVDATA")
    provider.client = client

    assert await provider.debug_synthesize("你好") == b"WAVDATA"
    assert client.synthesize_full.call_args.args[0] == "你好"
    # GSV 签名的覆盖参数对本引擎是占位：携带也不报错、不改变调用
    assert await provider.debug_synthesize("你好", {"temperature": 0.5}) == b"WAVDATA"

    with pytest.raises(ValueError, match="无可合成内容"):
        await provider.debug_synthesize("   ")
