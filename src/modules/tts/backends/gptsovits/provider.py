"""GPTSoVITSProvider - GPT-SoVITS 语音合成引擎

- 引擎：GPT-SoVITS 客户端初始化 + 流式合成 + AudioDeviceManager 播放
- 调用方：``src.agents.streamer.utterance_queue``（编排层确定性调用）
- 自治生命周期：``handle_speech()`` 入口自动 ensure_setup，调用方无需预调
- 错误语义：合成失败主动发 ``tts.utterance.failed`` 并 raise，由队列兜底
- 接受可选 ``utterance_id`` 参数：传入时按 ``tts.utterance.*`` 生命周期发布
  事件；缺省/None 时静默跳过（手动 / 直调场景无 utterance 上下文）
"""

from __future__ import annotations

import asyncio
from collections import deque
from typing import Any, AsyncIterator, Callable, Dict, Optional, cast

import numpy as np

from src.modules.config.core_schemas import GPTSoVITSParams
from src.modules.events.event_bus import EventBus
from src.modules.logging import get_logger
from ...common import (
    normalize_tts_text,
    build_stats_dict,
    compute_duration_ms,
    prepare_speech_text,
    emit_utterance_failed,
    emit_utterance_finished,
    emit_utterance_started,
)
from .client import GPTSoVITSClient, GPTSoVITSServiceError


# 音频流参数
CHANNELS = 1
DTYPE = np.int16
BLOCKSIZE = 1024
SAMPLE_SIZE = DTYPE().itemsize
BUFFER_REQUIRED_BYTES = BLOCKSIZE * CHANNELS * SAMPLE_SIZE


class GPTSoVITSProvider:
    """GPT-SoVITS 语音合成引擎。

    引擎通过 ``handle_speech(text, utterance_id)`` 暴露唯一入口；调用方
    （编排队列）无需关心 setup / cleanup 生命周期——``handle_speech`` 开头
    自动 ensure_setup。
    """

    PROVIDER_NAME = "gptsovits"

    # 参数 Schema 单一事实源在 config 侧（core_schemas），此处仅别名引用
    ConfigSchema = GPTSoVITSParams

    def __init__(
        self,
        config: Dict[str, Any],
        event_bus: Optional[EventBus] = None,
        audio_sink: Optional[Any] = None,
        *,
        audio_manager_factory: Optional[Callable[[], Any]] = None,
    ) -> None:
        self.config = config
        self.event_bus = event_bus
        # 音频分接（AudioSink 协议形状；口型分析等消费者经装配链注入）
        self.audio_sink = audio_sink
        self.logger = get_logger(self.__class__.__name__)

        self.typed_config = self.ConfigSchema.from_dict(config)
        self.host = self.typed_config.host
        self.port = self.typed_config.port
        self.ref_audio_path = self.typed_config.ref_audio_path
        self.prompt_text = self.typed_config.prompt_text
        self.text_language = self.typed_config.text_language
        self.prompt_language = self.typed_config.prompt_language
        self.top_k = self.typed_config.top_k
        self.top_p = self.typed_config.top_p
        self.temperature = self.typed_config.temperature
        self.speed_factor = self.typed_config.speed_factor
        self.streaming_mode = self.typed_config.streaming_mode
        self.media_type = self.typed_config.media_type
        self.text_split_method = self.typed_config.text_split_method
        self.batch_size = self.typed_config.batch_size
        self.batch_threshold = self.typed_config.batch_threshold
        self.repetition_penalty = self.typed_config.repetition_penalty
        self.sample_steps = self.typed_config.sample_steps
        self.super_sampling = self.typed_config.super_sampling
        self.sample_rate = self.typed_config.sample_rate

        self.input_pcm_queue = deque(b"")
        self.audio_data_queue = deque(maxlen=1000)

        self.render_count = 0
        self.error_count = 0
        self.tts_client: Optional[GPTSoVITSClient] = None
        self.audio_manager: Any = None
        # 播放器构造入口（可注入替身，测试不拉真实播放子进程）；None 用内建构造
        self._audio_manager_factory = audio_manager_factory
        self._is_connected = False
        self._has_started = False
        # 启动预热任务（服务端首推理惩罚挪出直播首句）；可变状态在 __init__ 初始化
        self._warmup_task: Optional[asyncio.Task] = None
        # 串行化锁
        self.tts_lock = asyncio.Lock()

    @property
    def name(self) -> str:
        return self.PROVIDER_NAME

    # ===== 生命周期 =====

    def _build_audio_manager(self) -> Any:
        if self._audio_manager_factory is not None:
            return self._audio_manager_factory()
        # 函数内 import：src.modules.audio 顶层即拉起 numpy（重型数值依赖）仅在需要音频设备管理时加载；声卡库初始化已移入播放子进程
        from src.modules.audio import build_process_player

        return build_process_player(
            self.typed_config.playback,
            sample_rate=self.sample_rate,
            channels=CHANNELS,
            dtype=DTYPE,
            sink=self.audio_sink,
        )

    def warmup_playback(self) -> None:
        """装配期播放预热：提前拉起播放子进程，不等第一句。

        播放子进程冷启动（解释器与音频库加载数秒）会让首句 open 握手撞 5 秒
        应答超时，整句静音且记录上写正常完成（2026-12-07 场 90 实证）。播放器已
        在（setup 已跑）时只确保子进程存活；未建时就地构造（与 setup 的懒构
        造同型，两处都只在缺时构造，先到先得）。
        """
        if self.audio_manager is None:
            try:
                self.audio_manager = self._build_audio_manager()
            except Exception as e:  # noqa: BLE001 - 预热失败不影响装配，首句播放时按原路径重试
                self.logger.warning(f"播放预热未完成（首句播放时将重试）: {e}")
                return
        self.audio_manager.warmup()

    async def setup(self) -> None:
        """初始化引擎（幂等）。"""
        if self._has_started:
            return
        self.tts_client = GPTSoVITSClient(self.host, self.port)
        self.tts_client.initialize()

        if self.ref_audio_path and self.prompt_text:
            self.tts_client.set_refer_audio(self.ref_audio_path, self.prompt_text)
        else:
            self.logger.error(
                "GPT-SoVITS api_v2 每请求必填参考音频：请在配置 [tts.gptsovits] 填写 "
                "ref_audio_path（相对 GPT-SoVITS 根目录）与 prompt_text（参考音频转写），否则合成将失败"
            )

        # 首次导入声卡库会初始化 PortAudio（实测约半秒），setup 多在第一句话时懒触发，放工作线程，
        # 免得第一句开口时整个事件循环（形象逐帧驱动、弹幕、控制台）一起顿住；
        # 装配期已播放预热（warmup_playback）时播放器已在，直接复用
        if self.audio_manager is None:
            self.audio_manager = await asyncio.to_thread(self._build_audio_manager)

        self.tts_client.load_preset("default")
        self._has_started = True
        self._is_connected = True
        self._warmup_task = asyncio.create_task(self._warmup())
        self.logger.info("GPTSoVITSProvider 设置完成")

    async def _warmup(self) -> None:
        """启动预热：把服务端冷启动惩罚挪出直播首句。

        两步——/set_refer_audio 触发参考音频预处理缓存；极短文本合成触发
        模型加载后的首次推理（CUDA Graph 编译等，实测约 5 秒）。全程
        fire-and-forget：服务未起/预热失败只记 warning，不影响装配，真实
        首句合成自带兜底（最多退化为承担一次冷启动延迟）。
        """
        try:
            if self.ref_audio_path:
                await asyncio.to_thread(
                    lambda: self.tts_client.set_refer_audio_remote(self.ref_audio_path)  # type: ignore[union-attr]
                )
            await asyncio.to_thread(
                lambda: self.tts_client.tts("预热。")  # type: ignore[union-attr]
            )
            self.logger.info("GPT-SoVITS 预热完成，首句合成已是热态")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.logger.warning(f"GPT-SoVITS 预热未完成（服务未启动或异常，首句合成将承担冷启动延迟）: {e}")

    async def cleanup(self) -> None:
        if not self._has_started:
            return
        self.logger.info("GPTSoVITSProvider 清理中...")
        if self._warmup_task is not None and not self._warmup_task.done():
            self._warmup_task.cancel()
        if self.audio_manager:
            self.audio_manager.stop_stream(discard_pending=True)
        self.input_pcm_queue.clear()
        self.audio_data_queue.clear()
        self._is_connected = False
        self._has_started = False
        self.logger.info("GPTSoVITSProvider 清理完成")

    # ===== 业务方法 =====

    def _synthesis_params(self, text: str, *, streaming: bool) -> Dict[str, Any]:
        """引擎配置 → 服务端合成参数的统一映射（三条合成路径共用，逐键单一事实源）。

        Args:
            text: 已规范化的待合成文本。
            streaming: True 走流式档位（``tts_stream``，档位取配置
                ``streaming_mode``）；False 取 0（完整返回，``client.tts``
                的 int 形参语义，与调试/整段合成路径原值一致）。
        """
        return {
            "text": text,
            "text_lang": self.text_language,
            "prompt_lang": self.prompt_language,
            "top_k": self.top_k,
            "top_p": self.top_p,
            "temperature": self.temperature,
            "speed_factor": self.speed_factor,
            "text_split_method": self.text_split_method,
            "batch_size": self.batch_size,
            "batch_threshold": self.batch_threshold,
            "repetition_penalty": self.repetition_penalty,
            "sample_steps": self.sample_steps,
            "super_sampling": self.super_sampling,
            "media_type": self.media_type,
            "streaming_mode": self.streaming_mode if streaming else 0,
        }

    async def handle_speech(
        self,
        text: str,
        utterance_id: Optional[str] = None,
        emotion: Optional[str] = None,
        emotion_intensity: Optional[float] = None,
    ) -> None:
        """合成并播放语音。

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
        # 流式引擎合成未完时 duration_ms 传 None；started 在首块 PCM 写声卡前发布。
        # 事件 speech_text 传规范化前原文：字幕是展示面，不随合成清洗改写
        await emit_utterance_started(
            self.event_bus,
            utterance_id=utterance_id,
            speech_text=original_text,
            engine=self.PROVIDER_NAME,
            duration_ms=None,
        )

        # 在途任务句柄与持锁标志：取消可能落在等锁 / 发请求 / 写入 / 排空任一阶段，
        # 仅持锁方有权重置当前声卡会话，等锁期被取消不得误杀正在播的上一句
        lock_acquired = False
        in_flight_task: Optional[asyncio.Task[Any]] = None
        try:
            if not (self.ref_audio_path and self.prompt_text):
                raise RuntimeError(
                    "参考音频未配置：api_v2 每请求必填，请在配置 [tts.gptsovits] "
                    "填写 ref_audio_path（相对 GPT-SoVITS 根目录）与 prompt_text"
                )

            async with self.tts_lock:
                lock_acquired = True
                # 同步 requests 调用（连接+等待响应头），放线程池执行：GPTSoVITS
                # 推理慢时在事件循环线程内等待会冻结整个循环（WebUI 同循环全卡）
                audio_stream = await asyncio.to_thread(
                    lambda: self.tts_client.tts_stream(  # type: ignore[union-attr]
                        **self._synthesis_params(final_text, streaming=True)
                    )
                )

                # 打开声卡输出流放工作线程（在事件循环里同步打开，每句开口形象都顿一两百毫秒）；
                # 开始这一句仍在事件循环上做：口型分析器要在循环里起后台任务
                stream = await asyncio.to_thread(self.audio_manager.open_output_stream)
                self.audio_manager.start_prepared_stream(stream, utterance_id=utterance_id)

                chunk_index = 0
                # 累计写往声卡的 PCM 样本数（单声道：ndarray.size 即样本数），
                # finished 事件的 duration_ms 由"样本数 ÷ 采样率"精确计算
                total_samples = 0
                async for chunk in self._process_audio_stream(audio_stream):
                    if chunk is not None:
                        in_flight_task = asyncio.create_task(asyncio.to_thread(self.audio_manager.write_chunk, chunk))
                        await in_flight_task
                        chunk_index += 1
                        total_samples += int(chunk.size)

                # 收尾放工作线程等待回调流播完余量，期间被取消则由取消分支立即 abort 唤醒
                in_flight_task = asyncio.create_task(asyncio.to_thread(self.audio_manager.stop_stream))
                await in_flight_task

            self.logger.debug(f"TTS 播放完成: '{final_text[:30]}...'")
            self.render_count += 1

            await emit_utterance_finished(
                self.event_bus,
                utterance_id=utterance_id,
                engine=self.PROVIDER_NAME,
                duration_ms=compute_duration_ms(total_samples, self.sample_rate),
            )

        except asyncio.CancelledError:
            # 先同步 abort+丢弃缓冲唤醒可能在排空的 stop_stream，再等在途工作线程收敛
            if lock_acquired:
                self.audio_manager.stop_stream(discard_pending=True)
                if in_flight_task is not None and not in_flight_task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(in_flight_task), timeout=1.0)
                    except Exception as exc:  # noqa: BLE001 — 流已关闭的在途任务收尾异常属预期
                        self.logger.debug(f"取消路径在途写/收尾收敛等待失败（流已关闭，属预期）: {exc}", exc=True)
            self.logger.warning(f"TTS 渲染被取消（已截断播放）: utterance_id={utterance_id}")
            raise
        except GPTSoVITSServiceError as e:
            # 服务未启动等环境故障是预期内的：简短告警即可，不打全量 traceback。
            # 失败路径同样关流并丢弃未播缓冲
            if lock_acquired:
                self.audio_manager.stop_stream(discard_pending=True)
            self.error_count += 1
            self.logger.warning(f"TTS 渲染失败: {e}（本条放弃，等待服务恢复）")
            # 先发 failed 让字幕出字再上抛；cause=e 给异常打"已报告"标记，队列兜底不再补发第二条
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
            # 同上：仅持锁方负责关流
            if lock_acquired:
                self.audio_manager.stop_stream(discard_pending=True)
            self.error_count += 1
            self.logger.exception(f"TTS 渲染失败: {e}")
            # 同上：事件发出后给异常打"已报告"标记，避免队列再补发一条重复的 failed
            await emit_utterance_failed(
                self.event_bus,
                utterance_id=utterance_id,
                speech_text=text,
                engine=self.PROVIDER_NAME,
                error_message=f"{type(e).__name__}: {e}",
                cause=e,
            )
            raise

    def synthesize_bytes(self, text: str) -> bytes:
        """按当前配置合成整段音频字节（不播放、不发事件）。

        与 ``handle_speech`` 同源的合成路径：同一份文本规范化与参数组装，
        供批量回放/巡检等离线场景复用；仅传输方式为整段返回（服务端合成
        逻辑与流式完全一致）。

        Args:
            text: 待合成文本（内部先做规范化）。

        Returns:
            完整 WAV 字节；规范化后为空文本时返回空字节。
        """
        if not self._has_started or self.tts_client is None:
            raise RuntimeError("引擎未初始化：请先调用 setup()")
        final_text = normalize_tts_text(text)
        if not final_text.strip():
            return b""
        return self.tts_client.tts(**self._synthesis_params(final_text, streaming=False))  # type: ignore[union-attr]

    async def _process_audio_stream(self, audio_stream: Any) -> AsyncIterator[np.ndarray]:
        """处理音频流（同步/异步迭代器）"""
        # 函数体内导入：单元测试 patch wav_decoder.decode_wav_chunk 拦截解码，
        # 顶部导入会使 patch 失效
        from src.modules.tts.wav_decoder import decode_wav_chunk

        try:
            if hasattr(audio_stream, "__aiter__"):
                async for chunk in audio_stream:
                    if not chunk:
                        continue
                    audio_chunk = await decode_wav_chunk(chunk, dtype=DTYPE)
                    if audio_chunk is not None:
                        yield audio_chunk
            else:
                # requests 流式生成器的 next() 会同步阻塞读 socket，逐块放线程池
                # 迭代：服务端推理间隙（chunk 间隔可达数十秒）冻结事件循环的元凶
                loop = asyncio.get_running_loop()
                chunk_iter = iter(audio_stream)
                sentinel = object()
                while True:
                    chunk = await loop.run_in_executor(None, next, chunk_iter, sentinel)
                    if chunk is sentinel:
                        break
                    if not chunk:
                        continue
                    audio_chunk = await decode_wav_chunk(cast(bytes, chunk), dtype=DTYPE)
                    if audio_chunk is not None:
                        yield audio_chunk
        except Exception as e:
            self.logger.exception(f"处理音频流失败: {e}")
            raise

    async def debug_synthesize(self, text: str, overrides: Optional[Dict[str, Any]] = None) -> bytes:
        """调试合成：按配置 + 覆盖参数合成完整音频并返回 wav 字节。

        与 ``handle_speech`` 的差异：不写声卡、不发 utterance 事件，供调
        试面板做参数对比试听与下载。覆盖键与合成参数同名（temperature /
        speed_factor / sample_steps / top_k / top_p），None 值不覆盖。
        自治 ensure_setup 与 ``tts_lock`` 串行化内聚于此（与 handle_speech
        同语义），调用方无需预调 setup——首次直调（未试说过）也能工作。
        """
        if not self._has_started:
            await self.setup()
        clean = normalize_tts_text(text)
        if not clean.strip():
            raise ValueError("文本规范化后为空，无可合成内容")

        # 调试合成取完整 wav：固定非流式，忽略外部 streaming_mode
        params = self._synthesis_params(clean, streaming=False)
        for key, value in (overrides or {}).items():
            if value is not None and key in params:
                params[key] = value
        async with self.tts_lock:
            return await asyncio.to_thread(self.tts_client.tts, **params)  # type: ignore[union-attr]

    def get_stats(self) -> Dict[str, Any]:
        stats = build_stats_dict(
            name=self.__class__.__name__,
            is_connected=self._is_connected,
            render_count=self.render_count,
            error_count=self.error_count,
        )
        # 对接的 GPT-SoVITS API 后端（调试页状态 chip 展示用）
        stats["backend"] = "api_v2"
        # 调试页参数表单的描述表：每项含键名/中文标签/值域/步长/小数位/默认值，
        # 默认值与 debug_synthesize 覆盖键取同一份实例配置，前端按此表渲染参数区
        stats["debug_params"] = [
            {
                "key": "temperature",
                "label": "温度",
                "min": 0.0,
                "max": 2.0,
                "step": 0.1,
                "precision": 1,
                "default": self.temperature,
            },
            {
                "key": "speed_factor",
                "label": "语速",
                "min": 0.1,
                "max": 3.0,
                "step": 0.1,
                "precision": 1,
                "default": self.speed_factor,
            },
            {
                "key": "sample_steps",
                "label": "采样步数",
                "min": 1,
                "max": 50,
                "step": 1,
                "precision": 0,
                "default": self.sample_steps,
            },
            {
                "key": "top_k",
                "label": "Top-K",
                "min": 1,
                "max": 100,
                "step": 1,
                "precision": 0,
                "default": self.top_k,
            },
            {
                "key": "top_p",
                "label": "Top-P",
                "min": 0.0,
                "max": 1.0,
                "step": 0.05,
                "precision": 2,
                "default": self.top_p,
            },
        ]
        # 参考音频转写：调试页文本框的默认值（试说参考音频原句）
        stats["prompt_text"] = self.prompt_text
        return stats


def create_gptsovits_provider(
    config: Dict[str, Any],
    event_bus: Optional[EventBus] = None,
    audio_sink: Optional[Any] = None,
) -> GPTSoVITSProvider:
    """工厂：构造 ``GPTSoVITSProvider`` 实例。

    装配阶段由编排队列持有 Provider 实例并直接调用 ``handle_speech``。
    """
    return GPTSoVITSProvider(
        config=config,
        event_bus=event_bus,
        audio_sink=audio_sink,
    )


__all__ = ["GPTSoVITSProvider", "create_gptsovits_provider"]
