"""OpenAITTSClient 特有行为：请求组装、音色形态、错误响应提取、音频流形态分流

六个引擎共同的事件契约见 test_engine_contract.py。
"""

from __future__ import annotations

import json
from typing import Any, AsyncIterator, Dict, List

import aiohttp
import pytest

from src.modules.tts.backends.openai.client import OpenAITTSApiError, OpenAITTSClient
from tests.modules.tts.helpers import sse_audio_delta, sse_event


def make_client(**overrides: Any) -> OpenAITTSClient:
    params: dict[str, Any] = {
        "base_url": "https://api.openai.com/v1/audio/speech",
        "api_key": "sk-test",
        "model": "gpt-4o-mini-tts",
        "voice": "alloy",
        "instructions": "用轻快的语气说话",
        "speed": 1.1,
    }
    params.update(overrides)
    return OpenAITTSClient(**params)


# ----- 请求组装 -----


def test_payload_carries_speech_endpoint_shape() -> None:
    payload = make_client()._build_payload("你好")
    assert payload["model"] == "gpt-4o-mini-tts"
    assert payload["input"] == "你好"
    assert payload["voice"] == "alloy"
    assert payload["response_format"] == "pcm"  # 裸 PCM：逐块即播，无需容器解析
    assert payload["speed"] == 1.1
    assert payload["instructions"] == "用轻快的语气说话"


def test_payload_requests_sse_stream_by_default() -> None:
    """默认点名 sse：audio 形态经网关常被整体缓冲，首字节要等整句合成完。"""
    assert make_client()._build_payload("你好")["stream_format"] == "sse"


def test_payload_sends_explicit_audio_stream_format() -> None:
    """必须显式发送 audio：部分网关（Breeze）不传该字段会退回完整音频响应。"""
    assert make_client(stream_format="audio")._build_payload("你好")["stream_format"] == "audio"


def test_payload_omits_empty_instructions() -> None:
    """空风格提示不携带：该字段对 tts-1 系列无效，发空串只会被静默忽略。"""
    assert "instructions" not in make_client(instructions="  ")._build_payload("你好")


def test_headers_carry_bearer_token() -> None:
    headers = make_client()._build_headers()
    assert headers["Authorization"] == "Bearer sk-test"
    assert headers["Content-Type"] == "application/json"


# ----- 错误响应提取 -----


def test_error_detail_extracts_openai_error_message() -> None:
    body = json.dumps({"error": {"message": "Invalid voice 'nope'.", "type": "invalid_request_error"}})
    assert OpenAITTSClient._error_detail(body) == "Invalid voice 'nope'."


def test_error_detail_falls_back_to_raw_body_when_not_json() -> None:
    """网关返回 HTML 或其他非 JSON 时原样截断保留，不能因解析失败再抛一次。"""
    assert OpenAITTSClient._error_detail("<html>502 Bad Gateway</html>") == "<html>502 Bad Gateway</html>"


def test_error_detail_falls_back_when_json_shape_is_unexpected() -> None:
    assert OpenAITTSClient._error_detail(json.dumps({"detail": "boom"})) == '{"detail": "boom"}'


# ----- 音频流 -----


class _FakeContent:
    """aiohttp 响应体替身：iter_any 按给定字节序列吐块。"""

    def __init__(self, *pieces: bytes) -> None:
        self._pieces = list(pieces)

    async def iter_any(self) -> AsyncIterator[bytes]:
        for piece in self._pieces:
            yield piece


class _FakeResponse:
    def __init__(
        self,
        status: int,
        body: List[bytes] | None = None,
        error_text: str = "",
        content_type: str = "audio/pcm",
    ) -> None:
        self.status = status
        self.headers = {"Content-Type": content_type}
        self.content = _FakeContent(*(body or [b""])) if status == 200 else _FakeContent()
        self._error_text = error_text
        self.closed = False

    async def text(self) -> str:
        return self._error_text

    def close(self) -> None:
        self.closed = True


class _FakeContext:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    async def __aenter__(self) -> _FakeResponse:
        return self._response

    async def __aexit__(self, *args: Any) -> None:
        return None


class _FakeSession:
    closed = False

    def __init__(self, response: _FakeResponse) -> None:
        self._response = response
        self.posted: Dict[str, Any] = {}

    def post(self, url: str, **kwargs: Any) -> _FakeContext:
        self.posted = {"url": url, **kwargs}
        return _FakeContext(self._response)


async def _collect(client: OpenAITTSClient, text: str = "你好") -> list[bytes]:
    return [chunk async for chunk in client.stream_synthesize(text)]


def _delta_event(pcm: bytes) -> bytes:
    return sse_audio_delta(pcm)


def _sse_event(payload: Dict[str, Any]) -> bytes:
    return sse_event(payload)


async def test_stream_synthesize_yields_response_chunks_verbatim() -> None:
    """连续字节流形态：收到多少交多少，不重组、不解析。"""
    session = _FakeSession(_FakeResponse(200, [b"\x01\x02\x03\x04"]))
    client = make_client(stream_format="audio")
    client._session = session  # type: ignore[assignment]

    assert await _collect(client) == [b"\x01\x02\x03\x04"]
    assert session.posted["url"] == "https://api.openai.com/v1/audio/speech"
    assert session.posted["json"]["input"] == "你好"


async def test_stream_synthesize_decodes_sse_delta_payloads() -> None:
    """事件流形态：每块音频藏在 delta 的 base64 里，解出来按序交付。"""
    body = [_delta_event(b"\x01\x00" * 3), _delta_event(b"\x02\x00" * 2), _sse_event({"type": "speech.audio.done"})]
    client = make_client()
    client._session = _FakeSession(_FakeResponse(200, body, content_type="text/event-stream; charset=utf-8"))  # type: ignore[assignment]

    assert await _collect(client) == [b"\x01\x00" * 3, b"\x02\x00" * 2]


async def test_stream_synthesize_reassembles_sse_events_split_across_transport_chunks() -> None:
    """传输块可能把一条事件切在任意字节处：拼接后的事件必须完整解出。

    这是真实网络下的常态——事件边界与 TCP 分块无关，按定位符切会切坏 base64。
    """
    stream = _delta_event(b"\x03\x00" * 4) + _sse_event({"type": "speech.audio.done"})
    pieces = [stream[:9], stream[9:23], stream[23:]]
    client = make_client()
    client._session = _FakeSession(_FakeResponse(200, pieces, content_type="text/event-stream"))  # type: ignore[assignment]

    assert await _collect(client) == [b"\x03\x00" * 4]


async def test_stream_synthesize_flushes_trailing_event_without_blank_line() -> None:
    """服务端没给尾随空行时，最后一条事件仍要交付——否则丢掉每句话的结尾音频。"""
    body = [_delta_event(b"\x04\x00"), _delta_event(b"\x05\x00")[:-2]]  # 最后一条去掉空行
    client = make_client()
    client._session = _FakeSession(_FakeResponse(200, body, content_type="text/event-stream"))  # type: ignore[assignment]

    assert await _collect(client) == [b"\x04\x00", b"\x05\x00"]


async def test_stream_synthesize_raises_on_sse_error_event() -> None:
    """流内错误事件要变成业务异常，不能当作正常收尾静默结束。"""
    body = [_sse_event({"type": "speech.audio.error", "message": "engine overloaded"})]
    client = make_client()
    client._session = _FakeSession(_FakeResponse(200, body, content_type="text/event-stream"))  # type: ignore[assignment]

    with pytest.raises(OpenAITTSApiError, match="engine overloaded"):
        await _collect(client)


async def test_stream_synthesize_skips_unknown_and_empty_events() -> None:
    """未知事件类型与无载荷心跳不影响已收音频。"""
    body = [
        b": keep-alive\n\n",
        _sse_event({"type": "speech.audio.metadata", "foo": 1}),
        _delta_event(b"\x06\x00"),
        _sse_event({"type": "speech.audio.done"}),
    ]
    client = make_client()
    client._session = _FakeSession(_FakeResponse(200, body, content_type="text/event-stream"))  # type: ignore[assignment]

    assert await _collect(client) == [b"\x06\x00"]


async def test_stream_synthesize_accepts_official_audio_field() -> None:
    """官方 SpeechAudioDeltaEvent 的音频字段是 audio（不是 Realtime API 的 delta）。"""
    body = [
        sse_audio_delta(b"\x07\x00" * 2, audio_field="audio"),
        _sse_event({"type": "speech.audio.done"}),
    ]
    client = make_client()
    client._session = _FakeSession(_FakeResponse(200, body, content_type="text/event-stream"))  # type: ignore[assignment]

    assert await _collect(client) == [b"\x07\x00" * 2]


async def test_stream_synthesize_raises_when_delta_has_no_audio_field() -> None:
    """音频字段整个缺失 = 对端 schema 与本地解析不符，必须显式失败。

    静默返回空块会让整句凭空消失且无报错——这正是官方 ``audio`` 字段与
    自建网关 ``delta`` 字段分道扬镳时的表现。
    """
    body = [_sse_event({"type": "speech.audio.delta", "payload": "whatever"})]
    client = make_client()
    client._session = _FakeSession(_FakeResponse(200, body, content_type="text/event-stream"))  # type: ignore[assignment]

    with pytest.raises(OpenAITTSApiError, match="缺少载荷字段"):
        await _collect(client)


async def test_stream_synthesize_skips_empty_audio_field() -> None:
    """字段在但为空串属于对端空块，跳过而不是报错。"""
    body = [
        _sse_event({"type": "speech.audio.delta", "delta": ""}),
        sse_audio_delta(b"\x08\x00"),
        _sse_event({"type": "speech.audio.done"}),
    ]
    client = make_client()
    client._session = _FakeSession(_FakeResponse(200, body, content_type="text/event-stream"))  # type: ignore[assignment]

    assert await _collect(client) == [b"\x08\x00"]


async def test_stream_synthesize_raises_on_malformed_json_event() -> None:
    body = [b"data: {not json}\n\n"]
    client = make_client()
    client._session = _FakeSession(_FakeResponse(200, body, content_type="text/event-stream"))  # type: ignore[assignment]

    with pytest.raises(OpenAITTSApiError, match="不是合法 JSON"):
        await _collect(client)


async def test_stream_synthesize_raises_on_invalid_base64_payload() -> None:
    body = [_sse_event({"type": "speech.audio.delta", "delta": "!!!not-base64!!!"})]
    client = make_client()
    client._session = _FakeSession(_FakeResponse(200, body, content_type="text/event-stream"))  # type: ignore[assignment]

    with pytest.raises(OpenAITTSApiError, match="合法 base64"):
        await _collect(client)


async def test_stream_synthesize_raises_on_nested_error_event() -> None:
    """错误事件的嵌套形状（vllm-omni 的 error.message）也要取出原因。"""
    body = [_sse_event({"type": "speech.audio.error", "error": {"message": "上游模型超时", "code": "timeout"}})]
    client = make_client()
    client._session = _FakeSession(_FakeResponse(200, body, content_type="text/event-stream"))  # type: ignore[assignment]

    with pytest.raises(OpenAITTSApiError, match="上游模型超时"):
        await _collect(client)


async def test_stream_synthesize_error_event_without_message_still_fails() -> None:
    """错误事件没带可读原因时仍要失败，不能退化成静默结束。"""
    body = [_sse_event({"type": "speech.audio.error"})]
    client = make_client()
    client._session = _FakeSession(_FakeResponse(200, body, content_type="text/event-stream"))  # type: ignore[assignment]

    with pytest.raises(OpenAITTSApiError, match="未提供原因"):
        await _collect(client)


async def test_stream_synthesize_raises_with_server_message_on_http_error() -> None:
    """HTTP 非 200 抛简短业务异常，携带服务端错误描述与 status_code（便于上层按状态码决策重试）。"""
    body = json.dumps({"error": {"message": "Incorrect API key provided."}})
    client = make_client()
    client._session = _FakeSession(_FakeResponse(401, error_text=body))  # type: ignore[assignment]

    with pytest.raises(OpenAITTSApiError, match="HTTP 401.*Incorrect API key") as exc_info:
        await _collect(client)
    assert exc_info.value.status_code == 401


def test_api_error_status_code_is_optional() -> None:
    """OpenAITTSApiError 保持位置参数兼容，缺省 status_code 为 None。"""
    err = OpenAITTSApiError("连接超时")
    assert str(err) == "连接超时"
    assert err.status_code is None


async def test_stream_synthesize_closes_response_immediately_on_aclose() -> None:
    """调用方硬打断关闭异步生成器（GeneratorExit）时，底层 HTTP 响应立即 close 释放远端槽位。"""
    response = _FakeResponse(200, [b"\x01\x00", b"\x02\x00"])
    client = make_client(stream_format="audio")
    client._session = _FakeSession(response)  # type: ignore[assignment]

    stream = client.stream_synthesize("你好")
    first = await stream.__anext__()
    assert first == b"\x01\x00"
    assert response.closed is False

    await stream.aclose()
    assert response.closed is True


async def test_stream_synthesize_ignores_response_close_error_on_aclose() -> None:
    """半开/断连状态底层 response.close() 抛出 RuntimeError 时不得向外传播或掩盖关闭语义。"""

    class _ExplodingCloseResponse(_FakeResponse):
        def close(self) -> None:
            self.closed = True
            raise RuntimeError("socket already closed")

    response = _ExplodingCloseResponse(200, [b"\x01\x00", b"\x02\x00"])
    client = make_client(stream_format="audio")
    client._session = _FakeSession(response)  # type: ignore[assignment]

    stream = client.stream_synthesize("你好")
    assert await stream.__anext__() == b"\x01\x00"
    await stream.aclose()
    assert response.closed is True


async def test_default_client_timeout_covers_server_queue_and_passes_to_session() -> None:
    """默认超时配置不设 total 上限且 sock_read 充分覆盖服务端 15 秒排队 + 首包推理耗时。"""
    seen_timeouts: List[aiohttp.ClientTimeout] = []

    def _factory(timeout: aiohttp.ClientTimeout) -> _FakeSession:
        seen_timeouts.append(timeout)
        return _FakeSession(_FakeResponse(200, [b"\x01\x00"]))

    client = make_client(stream_format="audio", session_factory=_factory)
    assert client.client_timeout.total is None
    assert client.client_timeout.connect == 10.0
    assert client.client_timeout.sock_connect == 10.0
    assert client.client_timeout.sock_read is not None and client.client_timeout.sock_read >= 30.0
    assert client.client_timeout.sock_read == 120.0

    assert await _collect(client) == [b"\x01\x00"]
    assert seen_timeouts == [client.client_timeout]


async def test_stream_synthesize_wraps_builtin_timeout_error_as_api_error() -> None:
    """底层抛出原生 TimeoutError（非 aiohttp.ClientError 子类）时同样包装成业务异常并保留 __cause__。"""

    class _TimeoutSession:
        closed = False

        def post(self, url: str, **kwargs: Any) -> Any:
            del url, kwargs

            class _RaisingCtx:
                async def __aenter__(self) -> Any:
                    raise TimeoutError("header wait timed out")

                async def __aexit__(self, *args: Any) -> None:
                    return None

            return _RaisingCtx()

    client = make_client(session_factory=lambda _timeout: _TimeoutSession())
    with pytest.raises(OpenAITTSApiError, match="TimeoutError") as exc_info:
        await _collect(client)
    assert isinstance(exc_info.value.__cause__, TimeoutError)
