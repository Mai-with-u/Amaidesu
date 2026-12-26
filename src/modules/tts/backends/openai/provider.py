"""OpenAITTSProvider - OpenAI 语音合成引擎（openai_tts）

- 引擎：经 OpenAI ``POST /v1/audio/speech`` 流式合成（响应体按 ``stream_format``
  为事件流或连续音频流，两者都归结为裸 PCM 片段），逐块写声卡播放，首块
  到达即出声
- 调用方：``src.agents.streamer.utterance_queue``（编排层确定性调用）
- 自治生命周期：``handle_speech()`` 入口自动 ensure_setup，调用方无需预调
- 错误语义：合成失败主动发 ``tts.utterance.failed`` 并 raise，由队列兜底；
  失败半句的声卡预缓冲直接丢弃，不冲播出半句话
- 接受可选 ``utterance_id`` 参数：传入时按 ``tts.utterance.*`` 生命周期发布
  事件；缺省/None 时静默跳过（手动 / 直调场景无 utterance 上下文）
- 密钥段内自持：``api_key`` 在 ``[tts.openai_tts]`` 段，与 LLM 提供商密钥
  互不相干（先例：MiniMax TTS、讯飞 STT 采集器、web 搜索工具）

与同名的 ``omni_tts`` 的区别：omni_tts 走 LLM 的 chat 模态音频输出（
``modalities=audio`` 的 OpenAI 兼容线协议，经 model.toml 的 profile 取端点与
密钥）；本引擎走专用 speech 端点，模型、音色与风格提示都是该端点自己的词表。

红线边界：引擎是被动驱动的工具，只做"文本→音频"纯转换——说什么永远由
主播 Agent 定稿；风格提示 / 语速只静态注入合成参数，不承载台词内容。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable, Dict, Optional, Sequence, Tuple

import numpy as np

from src.modules.config.core_schemas import OpenAITTSParams
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.speech import StreamerSpeechPayload
from src.modules.logging import get_logger
from src.modules.utils.time_utils import now_ms
from ...common import (
    build_stats_dict,
    compute_duration_ms,
    emit_utterance_failed,
    emit_utterance_finished,
    emit_utterance_started,
    prepare_speech_text,
)
from ...streaming_playback import (
    Pcm16Framer,
    PlaybackStartTimeoutError,
    StreamingPlaybackController,
    StreamingPlaybackHistories,
    StreamingPlaybackReport,
    estimate_text_features,
    iter_aligned_pcm16,
)
from .client import OpenAITTSApiError, OpenAITTSClient

# speech 端点的 pcm 封装固定为 24kHz / int16 / 单声道（接口无采样率参数）
SAMPLE_RATE = 24000
CHANNELS = 1
DTYPE = np.int16
# 远端单并发推理机硬打断交接期返回 HTTP 503 时的默认阶梯退避重试间隔（毫秒）：
# 旧句剩余同步推理释放单并发槽位通常需 1.5–4s，5 步阶梯退避合计 5.25s 覆盖交接窗口
DEFAULT_BUSY_RETRY_DELAYS_MS: Tuple[int, ...] = (250, 500, 1000, 1500, 2000)
# 触发短退避重试的远端繁忙状态码
_HTTP_SERVICE_UNAVAILABLE = 503


class OpenAITTSProvider:
    """OpenAI 语音合成引擎。

    引擎通过 ``handle_speech(text, utterance_id)`` 暴露唯一入口；调用方
    （编排队列）无需关心 setup / cleanup 生命周期——``handle_speech`` 开头
    自动 ensure_setup。
    """

    PROVIDER_NAME = "openai_tts"

    # 参数 Schema 单一事实源在 config 侧（core_schemas），此处仅别名引用
    ConfigSchema = OpenAITTSParams

    def __init__(
        self,
        config: Dict[str, Any],
        event_bus: Optional[EventBus] = None,
        audio_sink: Optional[Any] = None,
        *,
        busy_retry_delays_ms: Sequence[int] = DEFAULT_BUSY_RETRY_DELAYS_MS,
        sleep_fn: Optional[Callable[[float], Awaitable[None]]] = None,
        audio_manager_factory: Optional[Callable[[], Any]] = None,
        clock: Optional[Callable[[], float]] = None,
        wall_clock_ms: Optional[Callable[[], int]] = None,
    ) -> None:
        self.config = config
        self.event_bus = event_bus
        # 音频分接（AudioSink 协议形状；口型分析等消费者经装配链注入）
        self.audio_sink = audio_sink
        self.logger = get_logger(self.__class__.__name__)

        self.typed_config = self.ConfigSchema.from_dict(config)
        self.base_url = self.typed_config.base_url
        self.api_key = self.typed_config.api_key.strip()
        self.model = self.typed_config.model
        self.voice = self.typed_config.voice.strip()
        self.instructions = self.typed_config.instructions
        self.speed = self.typed_config.speed
        self.stream_format = self.typed_config.stream_format

        # HTTP 503 短退避重试参数与可注入异步等待函数（测试注入零耗时等待以确定性验证退避序列）
        self._busy_retry_delays_ms: Tuple[int, ...] = tuple(max(0, int(ms)) for ms in busy_retry_delays_ms)
        self._sleep_fn: Callable[[float], Awaitable[None]] = sleep_fn if sleep_fn is not None else asyncio.sleep

        self.client: Optional[OpenAITTSClient] = None
        self.audio_manager: Any = None
        # 播放器构造入口（可注入替身，测试不拉真实播放子进程）；None 用内建构造
        self._audio_manager_factory = audio_manager_factory
        # 时间入口可注入：测试用假时钟复现 Breeze chunk 时间线
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        self._wall_clock_ms: Callable[[], int] = wall_clock_ms if wall_clock_ms is not None else now_ms
        self._playback_histories = StreamingPlaybackHistories(self.typed_config.playback)
        self._last_playback_report: Optional[StreamingPlaybackReport] = None
        self._active_controller: Optional[StreamingPlaybackController] = None
        # streamer.speech 紧邻 queue.enqueue，其时间戳用作发言入队锚点（不改队列）
        self._speech_dispatch_ms: Dict[str, int] = {}
        self._speech_listener_registered = False
        self.render_count = 0
        self.error_count = 0
        self._is_connected = False
        self._has_started = False
        # 串行化锁：同一时间只合成一句话
        self.tts_lock = asyncio.Lock()
        self._awaiting_audio: Optional[str] = None

    def can_cancel_before_playback(self, utterance_id: str) -> bool:
        """只在本句尚未向声卡提交首块时允许因台词过时而撤回。"""
        return self._awaiting_audio == utterance_id

    @property
    def name(self) -> str:
        return self.PROVIDER_NAME

    # ===== 生命周期 =====

    def _build_audio_manager(self) -> Any:
        if self._audio_manager_factory is not None:
            return self._audio_manager_factory()
        # 函数内 import：src.modules.audio 顶层即拉起 numpy（重型数值依赖）仅在需要音频设备管理时加载；声卡库初始化已移入播放子进程
        from src.modules.audio import ProcessAudioDeviceManager

        return ProcessAudioDeviceManager(
            sample_rate=SAMPLE_RATE,
            channels=CHANNELS,
            dtype=DTYPE,
            sink=self.audio_sink,
            # 起播时机由 StreamingPlaybackController 决定，播放器收到首批 PCM 即开播
            prebuffer_seconds=0.0,
            # 句间缓冲节流下限随配置生效（0=关闭）：长句播到中后段吃穿缓冲时，
            # 子进程在句间隙延长停顿等合成追上，不在句中插碎静音
            sentence_gap_min_buffer_ms=int(self.typed_config.playback.sentence_gap_min_buffer_ms),
        )

    def _bind_audio_callbacks(self) -> None:
        """把声卡流实际开播通知接到当前控制器，用于记录真实开口延迟。"""
        if self.audio_manager is None:
            return
        setter = getattr(self.audio_manager, "set_playback_started_callback", None)
        if callable(setter):
            setter(self._on_audio_playback_started)

    def _on_audio_playback_started(self, utterance_id: str) -> None:
        controller = self._active_controller
        if controller is None:
            return
        if utterance_id and controller.utterance_id != utterance_id:
            return
        controller.mark_playback_started()

    async def _on_streamer_speech(self, event_name: str, payload: StreamerSpeechPayload, source: str) -> None:
        """记录发言派发时刻（紧邻入队），供统计“入队到实际出声”延迟。"""
        _ = (event_name, source)
        utterance_id = payload.utterance_id
        if not utterance_id:
            return
        timestamp_ms = int(payload.timestamp_ms)
        self._speech_dispatch_ms[utterance_id] = timestamp_ms
        while len(self._speech_dispatch_ms) > 64:
            self._speech_dispatch_ms.pop(next(iter(self._speech_dispatch_ms)))
        controller = self._active_controller
        if controller is not None and controller.utterance_id == utterance_id:
            controller.set_enqueue_anchor_ms(timestamp_ms)

    def warmup_playback(self) -> None:
        """装配期播放预热：提前拉起播放子进程，不等第一句。

        播放子进程冷启动（解释器与音频库加载数秒）会让首句 open 握手撞 5 秒
        应答超时，整句静音且记录上写正常完成（2026-12-07 场 90 实证）。播放器已
        在（setup 已跑）时只确保子进程存活；未建时就地构造（与 setup 的懒构
        造同型，两处都只在缺时构造，先到先得）。常驻空闲子进程的内存代价已
        由该预热决策接受。
        """
        if self.audio_manager is None:
            try:
                self.audio_manager = self._build_audio_manager()
            except Exception as e:  # noqa: BLE001 - 预热失败不影响装配，首句播放时按原路径重试
                self.logger.warning(f"播放预热未完成（首句播放时将重试）: {e}")
                return
        self._bind_audio_callbacks()
        self.audio_manager.warmup()

    async def setup(self) -> None:
        """初始化引擎（幂等）。配置缺陷（密钥/音色/模型未填）在此硬错。"""
        if self._has_started:
            return
        if not self.api_key:
            raise RuntimeError("未配置 api_key：请在 [tts.openai_tts].api_key 填写 OpenAI API 密钥")
        if not self.model:
            raise RuntimeError("未配置 model：请在 [tts.openai_tts].model 填写合成模型（如 gpt-4o-mini-tts）")
        if not self.voice:
            raise RuntimeError("未配置 voice：请在 [tts.openai_tts].voice 填写音色名（如 alloy）")

        self.client = OpenAITTSClient(
            base_url=self.base_url,
            api_key=self.api_key,
            model=self.model,
            voice=self.voice,
            instructions=self.instructions,
            speed=self.speed,
            stream_format=self.stream_format,
        )

        # 首次导入声卡库会初始化 PortAudio（实测约半秒），setup 多在第一句话时懒触发，放工作线程，
        # 免得第一句开口时整个事件循环（形象逐帧驱动、弹幕、控制台）一起顿住；
        # 装配期已播放预热（warmup_playback）时播放器已在，直接复用
        if self.audio_manager is None:
            self.audio_manager = await asyncio.to_thread(self._build_audio_manager)
        self._bind_audio_callbacks()
        if self.event_bus is not None and not self._speech_listener_registered:
            self.event_bus.on(CoreEvents.STREAMER_SPEECH, self._on_streamer_speech, StreamerSpeechPayload)
            self._speech_listener_registered = True

        self._has_started = True
        self._is_connected = True
        self.logger.info(f"OpenAITTSProvider 设置完成（model={self.model}, voice={self.voice}）")

    async def cleanup(self) -> None:
        if self._speech_listener_registered and self.event_bus is not None:
            self.event_bus.off(CoreEvents.STREAMER_SPEECH, self._on_streamer_speech)
            self._speech_listener_registered = False
        if not self._has_started:
            return
        self.logger.info("OpenAITTSProvider 清理中...")
        if self.audio_manager:
            self.audio_manager.stop_stream(discard_pending=True)
        if self.client:
            await self.client.close()
        self._is_connected = False
        self._has_started = False
        self.logger.info("OpenAITTSProvider 清理完成")

    # ===== 业务方法 =====

    async def handle_speech(
        self,
        text: str,
        utterance_id: Optional[str] = None,
        emotion: Optional[str] = None,
        emotion_intensity: Optional[float] = None,
    ) -> None:
        """合成并播放语音（流式主干：合成与播放同时进行，首块到达即出声）。

        Args:
            text: 要合成的文本。
            utterance_id: 一次发声实例的唯一 ID；非 None 时按
                ``tts.utterance.*`` 生命周期发布事件。
            emotion / emotion_intensity: 情绪提示；本引擎不支持动态情感，忽略。
        """
        if not self._has_started:
            await self.setup()
        original_text = text.strip()
        final_text = prepare_speech_text(self.logger, original_text)
        if final_text is None:
            return

        # 流式引擎不走 common 编排骨架：started 须在合成前发布（duration=None）、
        # finished 时长按写往声卡的 PCM 样本数精确计算、截断须先等在途写线程收敛
        # 再关流——事件时序与截断语义同全量骨架本质不同
        # （见 common.synthesize_play_and_notify 设计约束）。
        # 事件 speech_text 传规范化前原文：字幕是展示面，不随合成清洗改写
        await emit_utterance_started(
            self.event_bus,
            utterance_id=utterance_id,
            speech_text=original_text,
            engine=self.PROVIDER_NAME,
            duration_ms=None,
        )

        lock_acquired = False
        in_flight_task: Optional[asyncio.Task[Any]] = None
        controller: Optional[StreamingPlaybackController] = None
        playback_status = "failed"
        try:
            async with self.tts_lock:
                lock_acquired = True
                self._awaiting_audio = utterance_id
                request_started_at = self._clock()
                # 打开声卡输出流放工作线程（在事件循环里同步打开，每句开口形象都顿一两百毫秒）；
                # 开始这一句仍在事件循环上做：口型分析器要在循环里起后台任务
                stream = await asyncio.to_thread(self.audio_manager.open_output_stream)
                self.audio_manager.start_prepared_stream(stream, utterance_id=utterance_id)

                async def _write_chunk(chunk: np.ndarray) -> None:
                    nonlocal in_flight_task
                    # 与提交写入之间不让出事件循环，避免撤回已经开始播放的句子。
                    self._awaiting_audio = None
                    in_flight_task = asyncio.create_task(asyncio.to_thread(self.audio_manager.write_chunk, chunk))
                    await in_flight_task

                controller = StreamingPlaybackController(
                    config=self.typed_config.playback,
                    sample_rate=SAMPLE_RATE,
                    text_features=estimate_text_features(final_text),
                    history=self._playback_histories.for_instructions(self.instructions),
                    audio_manager=self.audio_manager,
                    utterance_id=utterance_id,
                    request_started_at=request_started_at,
                    write_chunk=_write_chunk,
                    clock=self._clock,
                    wall_clock_ms=self._wall_clock_ms,
                )
                if utterance_id:
                    controller.set_enqueue_anchor_ms(self._speech_dispatch_ms.pop(utterance_id, None))
                self._active_controller = controller

                attempt = 0
                retried_disconnect = False
                while True:
                    # 每次尝试重置样本对齐器；起播前失败重试不会重置总请求起点和最大等待。
                    framer = Pcm16Framer(DTYPE)
                    retry_delay_ms: Optional[int] = None
                    synth_stream = self.client.stream_synthesize(final_text)  # type: ignore[union-attr]
                    try:
                        await controller.play_stream(iter_aligned_pcm16(synth_stream, framer))
                        if framer.leftover_bytes:
                            # 流结束仍剩半个样本：接口实现异常，丢弃并留痕（不值得为半个
                            # 样本失败整句，但静默丢字节会让音频问题无从追查）
                            self.logger.warning(f"流结束时残留半个样本（{framer.leftover_bytes} 字节，已丢弃）")
                        break
                    except PlaybackStartTimeoutError:
                        raise
                    except OpenAITTSApiError as exc:
                        # 重发会从头合成整句。已经交给播放器（已放行）就不能重发，避免重复播出；
                        # 仍停留在上层门控缓冲、尚未提交给播放器的音频可以清掉后安全重试。
                        if controller.has_submitted_audio or attempt >= len(self._busy_retry_delays_ms):
                            raise
                        if exc.server_disconnected and not retried_disconnect:
                            # 复用连接可能恰好被远端关闭，只补试一次，和繁忙重试共用总次数。
                            retried_disconnect = True
                            reason = "服务端断开连接"
                        elif exc.status_code == _HTTP_SERVICE_UNAVAILABLE:
                            reason = "推理机繁忙（HTTP 503）"
                        else:
                            raise
                        retry_delay_ms = self._busy_retry_delays_ms[attempt]
                        attempt += 1
                        self.logger.warning(
                            f"TTS {reason}，{retry_delay_ms}ms 后进行第 "
                            f"{attempt}/{len(self._busy_retry_delays_ms)} 次重试: utterance_id={utterance_id}",
                            exc=True,
                        )
                    finally:
                        # 无论正常结束、异常失败还是写声卡期被硬打断取消，均立即关闭异步生成器释放 HTTP 连接；
                        # 关闭自身异常只记 debug，绝不覆盖正在传播的 CancelledError 或业务异常
                        aclose = getattr(synth_stream, "aclose", None)
                        if callable(aclose):
                            try:
                                await aclose()
                            except Exception as close_exc:  # noqa: BLE001
                                self.logger.debug(
                                    f"关闭 TTS 合成流异常（已忽略，保留原始异常）: {close_exc}",
                                    exc=True,
                                )

                    if retry_delay_ms is not None:
                        # 先释放旧流再进入短退避；期间收到 CancelledError 直接向外传播至取消分支，绝不吞取消也不再重试
                        await self._sleep_fn(retry_delay_ms / 1000.0)
                        controller.reset_for_retry()

                # 收尾放工作线程等待回调流播完余量，期间被取消则由取消分支立即 abort 唤醒
                in_flight_task = asyncio.create_task(asyncio.to_thread(self.audio_manager.stop_stream))
                await in_flight_task

            self._last_playback_report = controller.finalize("ok")
            playback_status = "ok"
            self.logger.debug(f"TTS 播放完成: '{final_text[:30]}...'")
            self.render_count += 1

            await emit_utterance_finished(
                self.event_bus,
                utterance_id=utterance_id,
                engine=self.PROVIDER_NAME,
                duration_ms=compute_duration_ms(controller.submitted_samples, SAMPLE_RATE),
            )

        except asyncio.CancelledError:
            # 仅持锁方有权重置当前声卡会话：先同步 abort+丢弃缓冲再等工作线程退出，避免等锁任务误杀正在播的句子
            if lock_acquired:
                self.audio_manager.stop_stream(discard_pending=True)
                if in_flight_task is not None and not in_flight_task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(in_flight_task), timeout=1.0)
                    except Exception as exc:  # noqa: BLE001 — 流已关闭的在途任务收尾异常属预期
                        self.logger.debug(f"取消路径在途写/收尾收敛等待失败（流已关闭，属预期）: {exc}", exc=True)
            if controller is not None:
                self._last_playback_report = controller.finalize("cancelled")
            playback_status = "cancelled"
            self.logger.warning(f"TTS 渲染被取消（已截断播放）: utterance_id={utterance_id}")
            raise
        except PlaybackStartTimeoutError as e:
            if lock_acquired:
                self.audio_manager.stop_stream(discard_pending=True)
            if controller is not None:
                self._last_playback_report = controller.finalize("failed")
            playback_status = "failed"
            self.error_count += 1
            self.logger.warning(f"TTS 起播超时: {e}（本条放弃，等待服务恢复）")
            await emit_utterance_failed(
                self.event_bus,
                utterance_id=utterance_id,
                speech_text=text,
                engine=self.PROVIDER_NAME,
                error_message=str(e),
                cause=e,
            )
            raise
        except OpenAITTSApiError as e:
            # 接口不可达 / 请求被拒是预期内的环境故障：简短告警即可，不打全量 traceback。
            # 错误路径仅在持锁时关流并丢弃预缓冲（失败半句不冲播）
            if lock_acquired:
                self.audio_manager.stop_stream(discard_pending=True)
            if controller is not None:
                self._last_playback_report = controller.finalize("failed")
            playback_status = "failed"
            self.error_count += 1
            self.logger.warning(f"TTS 渲染失败: {e}（本条放弃，等待服务恢复）")
            await emit_utterance_failed(
                self.event_bus,
                utterance_id=utterance_id,
                speech_text=text,
                engine=self.PROVIDER_NAME,
                error_message=str(e),
                cause=e,
            )
            raise
        except Exception as e:
            if lock_acquired:
                self.audio_manager.stop_stream(discard_pending=True)
            if controller is not None:
                self._last_playback_report = controller.finalize("failed")
            playback_status = "failed"
            self.error_count += 1
            self.logger.exception(f"TTS 渲染失败: {e}")
            # 先发 failed 让字幕出字再上抛；cause=e 给异常打"已报告"标记，队列兜底不再补发第二条
            await emit_utterance_failed(
                self.event_bus,
                utterance_id=utterance_id,
                speech_text=text,
                engine=self.PROVIDER_NAME,
                error_message=f"{type(e).__name__}: {e}",
                cause=e,
            )
            raise
        finally:
            if controller is not None:
                try:
                    self._last_playback_report = controller.finalize(playback_status)
                except Exception as exc:  # noqa: BLE001 - 指标结算只留痕，不覆盖原异常/取消
                    self.logger.warning(f"流式播放指标结算异常（已忽略）: {exc}", exc=True)
            if self._active_controller is controller:
                self._active_controller = None
            if lock_acquired and self._awaiting_audio == utterance_id:
                self._awaiting_audio = None

    def get_stats(self) -> Dict[str, Any]:
        report = self._last_playback_report
        return build_stats_dict(
            name=self.__class__.__name__,
            is_connected=self._is_connected,
            render_count=self.render_count,
            error_count=self.error_count,
            extra={
                "model": self.model,
                "voice": self.voice,
                "streaming_playback": {
                    "mode": self.typed_config.playback.mode,
                    "degrade_policy": self.typed_config.playback.degrade_policy,
                    "max_wait_ms": self.typed_config.playback.max_wait_ms,
                    "safety_margin_ms": self.typed_config.playback.safety_margin_ms,
                    "histories": self._playback_histories.snapshot(),
                    "last_report": report.as_dict() if report is not None else None,
                },
            },
        )


def create_openai_tts_provider(
    config: Dict[str, Any],
    event_bus: Optional[EventBus] = None,
    audio_sink: Optional[Any] = None,
) -> OpenAITTSProvider:
    """工厂：构造 ``OpenAITTSProvider`` 实例。

    装配阶段由编排队列持有 Provider 实例并直接调用 ``handle_speech``。
    """
    return OpenAITTSProvider(
        config=config,
        event_bus=event_bus,
        audio_sink=audio_sink,
    )


__all__ = ["OpenAITTSProvider", "create_openai_tts_provider"]
