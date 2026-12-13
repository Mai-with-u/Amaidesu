"""OpenAI 语音合成客户端（``POST /v1/audio/speech``）

对接 OpenAI 官方语音合成端点：请求体描述"念什么、用什么模型与音色、以
什么封装返回"，响应体是音频字节流（HTTP chunked transfer encoding，边合成
边下发）。本客户端把这条线翻译成"PCM 字节片段异步流"，供 Provider 逐块写
声卡。

- 认证：``Authorization: Bearer <api_key>`` 请求头
- 封装固定 ``pcm``：服务端返回裸 PCM（24kHz、16-bit signed、little-endian、
  无封装头），解码与逐块写出都无需解析容器；mp3/opus 等封装形态在流式
  逐块播放时另有帧边界问题。采样率由接口固定，不可配
- 流式形态显式发送 ``stream_format=sse``：``sse`` 是事件流（每块 base64
  音频装在 JSON 事件里），``audio`` 是连续音频字节流。两者在服务端都是边
  合成边下发，但经反向代理/网关转发时 ``audio`` 的二进制 body 常被整体
  缓冲（首字节要等整句合成完，实测 15 秒级），``sse`` 则被逐行透传——
  所以默认走 ``sse``，配置可退回 ``audio``
- 事件 schema 按官方 ``SpeechAudioDeltaEvent`` 走：``type=speech.audio.delta``，
  音频在 ``audio`` 字段（base64）。自建网关曾用 Realtime API 的 ``delta``
  命名，两个字段都认；两者皆空视为 schema 不符，直接报错而不是丢弃音频
- 响应形态按 ``Content-Type`` 判而不是按请求参数判：服务端可能忽略
  ``stream_format`` 仍回连续音频（如老版本 tts-1 系列、未适配的兼容端点），
  此时直接透传字节流，不必为兼容性多开一条配置分支
- 风格提示 ``instructions`` 仅 gpt-4o-mini-tts 生效；调用方决定是否携带，
  本客户端只负责"非空才放进请求体"
- 音色字段只接内置音色名（字符串）：自定义克隆音色需要传对象形态
  ``{"id": ...}``，其 ID 命名与申请流程随账号开通方式而变，不在此猜测
"""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

import aiohttp
from aiohttp.http_exceptions import ContentLengthError, TransferEncodingError

from src.modules.logging import get_logger

# 连接超时 / 握手超时 / 单次读超时（秒）：
# 单次读超时须覆盖服务端硬打断交接期最多 15 秒串行排队 + 5–8 秒首包推理以及长句块间生成最坏间隔
_CONNECT_TIMEOUT_S = 10.0
_SOCK_CONNECT_TIMEOUT_S = 10.0
_SOCK_READ_TIMEOUT_S = 120.0

# 响应封装：裸 PCM 逐块即播，无需容器解析（采样率 24kHz 由接口固定）
_RESPONSE_FORMAT = "pcm"

# 流式形态：sse 事件流经网关逐行透传，audio 连续字节流常被网关整体缓冲
_STREAM_FORMAT_SSE = "sse"

# SSE 结构：事件之间空行分隔，载荷在 data: 行（内容为单行 JSON）
_SSE_EVENT_DELIMITERS = (b"\n\n", b"\r\n\r\n")
_SSE_DATA_FIELD = "data:"
_SSE_CONTENT_TYPE = "text/event-stream"

# SSE 事件类型：增量音频 / 正常收尾 / 流内错误
_SSE_EVENT_DELTA = "speech.audio.delta"
_SSE_EVENT_DONE = "speech.audio.done"
_SSE_EVENT_ERROR = "speech.audio.error"

# 增量事件的音频字段名：官方用 audio，自建网关沿用 Realtime API 的 delta
_SSE_AUDIO_FIELDS = ("audio", "delta")


class OpenAITTSApiError(Exception):
    """OpenAI 语音合成接口不可达 / 请求被拒。

    aiohttp 的连接类异常字符串携带完整 URL 与底层连接池细节，直接抛出会
    把日志刷成数百行 traceback；本异常只保留对排查有用的简短信息（状态码
    + 服务端错误描述），原始异常经 ``__cause__`` 保留供调试器查看。
    """

    def __init__(self, message: str, *, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code: Optional[int] = status_code

    @property
    def server_disconnected(self) -> bool:
        """响应头前直接断连，或收到响应头后分块传输、定长响应提前中断。"""
        cause = self.__cause__
        return self.status_code is None and (
            isinstance(cause, aiohttp.ServerDisconnectedError)
            or isinstance(cause, aiohttp.ClientPayloadError)
            and isinstance(cause.__cause__, (ContentLengthError, TransferEncodingError))
        )


class OpenAITTSClient:
    """OpenAI 语音合成客户端：文本进，PCM 字节片段流出。

    合成参数（模型 / 音色 / 风格提示 / 语速）在构造时一次性绑定，逐句合成
    只传文本——与端点"每请求自足描述"的形态对应，绑定来源是引擎配置而非
    会话状态（服务端零会话）。
    """

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        voice: str,
        instructions: str = "",
        speed: float = 1.0,
        stream_format: str = _STREAM_FORMAT_SSE,
        connect_timeout_s: float = _CONNECT_TIMEOUT_S,
        sock_connect_timeout_s: float = _SOCK_CONNECT_TIMEOUT_S,
        sock_read_timeout_s: float = _SOCK_READ_TIMEOUT_S,
        session_factory: Optional[Callable[[aiohttp.ClientTimeout], Any]] = None,
    ) -> None:
        self.base_url = base_url
        self.api_key = api_key
        self.model = model
        self.voice = voice.strip()
        self.instructions = instructions.strip()
        self.speed = speed
        self.stream_format = stream_format.strip().lower()
        self._connect_timeout_s = max(0.1, float(connect_timeout_s))
        self._sock_connect_timeout_s = max(0.1, float(sock_connect_timeout_s))
        self._sock_read_timeout_s = max(0.1, float(sock_read_timeout_s))
        self._session_factory = session_factory
        self.logger = get_logger("OpenAITTSClient")
        self._session: Optional[Any] = None

    @property
    def client_timeout(self) -> aiohttp.ClientTimeout:
        """返回底层 HTTP 会话使用的超时配置（total 不设上限，建连/握手/读超时独立受控）。"""
        return aiohttp.ClientTimeout(
            total=None,
            connect=self._connect_timeout_s,
            sock_connect=self._sock_connect_timeout_s,
            sock_read=self._sock_read_timeout_s,
        )

    # ----- 请求组装（纯函数，测试直接断言形状）-----

    def _build_headers(self) -> Dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }

    def _build_payload(self, text: str) -> Dict[str, Any]:
        """组装请求体：必填三项（模型/文本/音色）+ 可选风格提示与语速。"""
        payload: Dict[str, Any] = {
            "model": self.model,
            "input": text,
            "voice": self.voice,
            "response_format": _RESPONSE_FORMAT,
            "speed": self.speed,
        }
        # 空提示不携带：该字段对 tts-1 系列无效，发了只会被静默忽略
        if self.instructions:
            payload["instructions"] = self.instructions
        # audio 是接口缺省形态，不必显式声明；只有 sse 需要点名
        if self.stream_format == _STREAM_FORMAT_SSE:
            payload["stream_format"] = _STREAM_FORMAT_SSE
        return payload

    # ----- 会话与合成 -----

    async def _ensure_session(self) -> Any:
        """取复用会话（惰性创建；句间复用连接池）。"""
        if self._session is None or self._session.closed:
            timeout = self.client_timeout
            if self._session_factory is not None:
                self._session = self._session_factory(timeout)
            else:
                self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close(self) -> None:
        """关闭底层会话（幂等）。"""
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def stream_synthesize(self, text: str) -> AsyncIterator[bytes]:
        """合成一段文本，逐块产出 PCM 字节片段。

        收到多少音频就往下游交多少——不按帧对齐、不做缓冲重组，块边界由
        服务端下发节奏决定。响应形态按 ``Content-Type`` 分流：事件流解析出
        每块音频，连续字节流直接透传。HTTP 非 200 抛
        :class:`OpenAITTSApiError`（携带 ``status_code``），服务端错误描述截断保留。

        取消语义：调用方取消或显式关闭生成器（``CancelledError`` / ``GeneratorExit``）
        时，立即主动关闭底层 HTTP 响应连接，避免单并发远端推理机槽位悬空。
        """
        session = await self._ensure_session()
        try:
            async with session.post(
                self.base_url, headers=self._build_headers(), json=self._build_payload(text)
            ) as response:
                try:
                    if response.status != 200:
                        try:
                            body = await response.text()
                        except aiohttp.ClientPayloadError as exc:
                            # 错误正文也可能断流，保留已知状态，避免把鉴权失败误判为可重试的断连。
                            raise OpenAITTSApiError(
                                f"接口返回 HTTP {response.status}，错误正文不完整", status_code=response.status
                            ) from exc
                        raise OpenAITTSApiError(
                            f"接口返回 HTTP {response.status}: {self._error_detail(body)}",
                            status_code=response.status,
                        )
                    if _SSE_CONTENT_TYPE in response.headers.get("Content-Type", ""):
                        async for pcm in self._iter_sse_audio(response.content):
                            yield pcm
                    else:
                        async for chunk in response.content.iter_any():
                            if chunk:
                                yield chunk
                except (asyncio.CancelledError, GeneratorExit):
                    # 硬打断或提前关闭生成器时立刻断开底层响应流，尽快通知远端释放并发槽位；
                    # 半开/断连状态关流若抛异常只记 debug，绝不覆盖正在传播的 CancelledError / GeneratorExit
                    close_fn = getattr(response, "close", None)
                    if callable(close_fn):
                        try:
                            close_fn()
                        except Exception as close_exc:  # noqa: BLE001
                            self.logger.debug(f"取消路径关闭响应流异常（已忽略）: {close_exc}", exc=True)
                    raise
        except (aiohttp.ClientError, TimeoutError) as e:
            raise OpenAITTSApiError(f"连接 OpenAI 失败（{type(e).__name__}）: {e}") from e

    async def _iter_sse_audio(self, body: Any) -> AsyncIterator[bytes]:
        """从事件流里逐块取出音频载荷。

        事件之间的空行是唯一可靠边界，按它切块；传输块可能把事件切在任意
        字节处，所以未凑满一条事件的残余留在缓冲里等下一个传输块。流结束时
        缓冲里若还压着一条事件（服务端没补尾随空行），补发一次解析——不
        flush 会丢掉每句话的最后一段音频。
        """
        buffer = b""
        async for chunk in body.iter_any():
            buffer += chunk
            while True:
                boundary = self._find_event_boundary(buffer)
                if boundary is None:
                    break
                event, buffer = buffer[: boundary[0]], buffer[boundary[1] :]
                pcm = self._parse_event(event)
                if pcm is None:
                    return  # 收尾事件：此后不应再有音频
                if pcm:
                    yield pcm
        pcm = self._parse_event(buffer)
        if pcm:
            yield pcm

    @staticmethod
    def _find_event_boundary(buffer: bytes) -> Optional[tuple[int, int]]:
        """定位最早的事件结束符，返回 (事件体末端, 下一事件起点)；未出现返回 None。"""
        best: Optional[tuple[int, int]] = None
        for delimiter in _SSE_EVENT_DELIMITERS:
            index = buffer.find(delimiter)
            if index == -1:
                continue
            start = index + len(delimiter)
            if best is None or index < best[0]:
                best = (index, start)
        return best

    @classmethod
    def _parse_event(cls, event: bytes) -> Optional[bytes]:
        """解析单条事件：返回音频字节；空音频事件返回 ``b""``；收尾事件返回 ``None``。

        事件体内可能有 ``event:`` / ``id:`` 等字段行，音频只认 ``data:`` 行。
        """
        payload_text = cls._event_data(event)
        if not payload_text:
            return b""  # 心跳注释行等无载荷事件
        try:
            data = json.loads(payload_text)
        except json.JSONDecodeError as e:
            raise OpenAITTSApiError(f"事件流载荷不是合法 JSON: {payload_text[:100]}") from e
        event_type = data.get("type")
        if event_type == _SSE_EVENT_DONE:
            return None
        if event_type == _SSE_EVENT_ERROR:
            raise OpenAITTSApiError(f"服务端中断合成: {cls._event_error_message(data)}")
        if event_type != _SSE_EVENT_DELTA:
            return b""  # 未知事件类型：向后兼容新事件，跳过不影响已收音频
        audio = cls._event_audio_field(data)
        if audio is None:
            # 载荷字段整个缺失，说明对端 schema 与本地解析不符。静默返回空块会
            # 让整句音频凭空消失且不报错，故显式失败。
            raise OpenAITTSApiError(
                f"事件流音频块缺少载荷字段（键={sorted(data.keys())}）；对端事件 schema 与本地解析规则不一致"
            )
        if not audio:
            return b""  # 字段在但为空串：对端的心跳式空块，跳过
        try:
            return base64.b64decode(audio)
        except (ValueError, TypeError) as e:
            raise OpenAITTSApiError("事件流音频块不是合法 base64") from e

    @staticmethod
    def _event_audio_field(data: Dict[str, Any]) -> Optional[str]:
        """取增量事件里的 base64 音频串。

        官方 ``SpeechAudioDeltaEvent`` 的字段名是 ``audio``；我们自己的
        GPT-SoVITS 网关早期实现用的是 ``delta``（Realtime API 的命名），
        两个都认，优先官方字段。

        返回 ``None`` 表示两个字段都不存在（schema 不符，须报错）；返回空串
        表示字段存在但没有内容（对端空块，可跳过）。同时出现时取第一个非空
        串，避免 ``{"audio": null, "delta": "<有效>"}`` 这类混合形状被前一个
        空值遮住。
        """
        present = False
        for key in _SSE_AUDIO_FIELDS:
            if key not in data:
                continue
            present = True
            value = data[key]
            if isinstance(value, str) and value:
                return value
        return "" if present else None

    @staticmethod
    def _event_error_message(data: Dict[str, Any]) -> str:
        """取错误事件的描述文本。

        官方 openapi 没有定义 ``speech.audio.error``，这条是各网关自造的扩展，
        形状不统一：既可能是顶层 ``message``，也可能是嵌套 ``error.message``
        （vllm-omni 的形状）。
        """
        error = data.get("error")
        if isinstance(error, dict):
            message = error.get("message")
            if isinstance(message, str) and message:
                return message
        message = data.get("message")
        if isinstance(message, str) and message:
            return message
        return "未提供原因"

    @staticmethod
    def _event_data(event: bytes) -> str:
        """取事件体里 ``data:`` 行的载荷；多条 data 行按 SSE 规范以换行拼接。"""
        lines: List[str] = []
        for raw_line in event.replace(b"\r\n", b"\n").split(b"\n"):
            if not raw_line.startswith(_SSE_DATA_FIELD.encode()):
                continue
            value = raw_line[len(_SSE_DATA_FIELD) :].lstrip()
            lines.append(value.decode("utf-8", errors="replace"))
        return "\n".join(lines)

    @staticmethod
    def _error_detail(body: str) -> str:
        """从错误响应体提取可读描述；非 JSON 或形状不符时原样截断。"""
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            return body[:200]
        error = data.get("error") if isinstance(data, dict) else None
        message = error.get("message") if isinstance(error, dict) else None
        return str(message)[:200] if message else body[:200]


__all__ = ["OpenAITTSApiError", "OpenAITTSClient"]
