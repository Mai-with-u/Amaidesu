"""OpenAIClient：请求拼装、认证方式、思考解析、流式增量、usage 捕获、音频模态、tool 带图守卫与错误翻译"""

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from openai import APIConnectionError, APIStatusError

from src.modules.llm.clients.openai.client import OpenAIClient, _format_cause_chain
from src.modules.llm.errors import FatalError, LLMInterruptedError, LLMTimeoutError, RetryableError
from src.modules.llm.payload import GenerateRequest, ImagePart, Message, ToolCall, ToolSpec, Usage
from src.modules.llm.stall import DEFAULT_STALL_TIMEOUT_MS, StreamStallGuard
from tests.helpers import FakeClock
from tests.modules.llm.fakes import (
    ClockAdvancingStream,
    FakeStream,
    HangingStream,
    SDK_PATH,
    chunk,
    fake_stall_waiter,
    make_openai_client,
    sdk_reply,
    tool_delta,
    usage,
)


def _connection_error() -> APIConnectionError:
    """模拟传输层故障：连接失败。"""
    request = httpx.Request("POST", "https://api.example.com/v1/chat/completions")
    return APIConnectionError(message="Connection error.", request=request)


def _status_error(status: int) -> APIStatusError:
    """模拟服务端明确拒绝：带响应体的状态错误。"""
    body = {"error": {"message": "rejected"}}
    response = httpx.Response(status, json=body, request=httpx.Request("POST", "https://api.example.com/v1/x"))
    return APIStatusError(f"Error code: {status}", response=response, body=body)


def _request(*parts: Any, **fields: Any) -> GenerateRequest:
    return GenerateRequest(messages=[Message(role="user", parts=list(parts or ["hi"]))], **fields)


def _sent(sdk_client: MagicMock) -> dict:
    return sdk_client.chat.completions.create.await_args.kwargs


class _SdkUsage:
    """模拟 SDK CompletionUsage：属性可访问，model_dump 输出原始 dict。"""

    def __init__(self, data: dict) -> None:
        self._data = data
        for key, value in data.items():
            setattr(self, key, value)

    def model_dump(self) -> dict:
        return self._data


async def test_chat_basic_and_slow_reply_ignores_legacy_timeout() -> None:
    client, sdk = make_openai_client({"timeout": 0.001})
    sdk.chat.completions.create.return_value = sdk_reply(usage=usage())
    result = await client.generate(_request("hello", temperature=0.7), model="test-model")
    assert (result.content, result.model) == ("world", "test-model")
    assert result.usage == Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    sdk.chat.completions.create.assert_awaited_once_with(
        model="test-model", messages=[{"role": "user", "content": "hello"}], temperature=0.7
    )

    # 较慢的完整回复不会因旧 provider 时限被取消
    async def delayed(**kwargs: Any) -> Any:
        await asyncio.sleep(0.03)
        return sdk_reply()

    sdk.chat.completions.create.side_effect = delayed
    assert (await client.generate(_request("hello"), model="test-model")).content == "world"


async def test_chat_interrupt_aborts_with_classified_error() -> None:
    """主动中断走 guarded_call 的分类异常（Engine 表消费 abort），不再折叠为失败响应。"""
    client, sdk = make_openai_client({"timeout": 5})
    interrupt_flag = asyncio.Event()

    async def slow_create(**_kwargs: object) -> object:
        await asyncio.sleep(10)
        return sdk_reply()

    sdk.chat.completions.create.side_effect = slow_create
    asyncio.get_running_loop().call_later(0.1, interrupt_flag.set)
    with pytest.raises(LLMInterruptedError, match="中断"):
        await client.generate(_request("hello"), model="test-model", interrupt_flag=interrupt_flag)


async def test_vision_builds_image_parts() -> None:
    client, sdk = make_openai_client()
    sdk.chat.completions.create.return_value = sdk_reply(content="an image", reasoning_content="visual reasoning")
    result = await client.generate_vision(_request("hello"), [b"not-a-real-image"], model="test-model")

    assert (result.content, result.reasoning_content) == ("an image", "visual reasoning")
    user_content = _sent(sdk)["messages"][-1]["content"]
    assert user_content[0] == {"type": "text", "text": "hello"}
    assert user_content[1]["image_url"]["url"].startswith("data:image/png;base64,")


@pytest.mark.parametrize("arguments", ['{"city": "Tokyo"}', '{"city": "Tokyo",}'], ids=["valid", "repaired"])
async def test_tool_calls_parse_arguments(arguments: str) -> None:
    client, sdk = make_openai_client()
    call = SimpleNamespace(id="call-1", type="function", function=SimpleNamespace(name="weather", arguments=arguments))
    sdk.chat.completions.create.return_value = sdk_reply(tool_calls=[call])

    result = await client.generate(_request("hello", tools=[ToolSpec(name="w")]), model="test-model")
    assert result.tool_calls == [ToolCall(id="call-1", name="weather", arguments={"city": "Tokyo"})]
    assert _sent(sdk)["tool_choice"] == "auto"


@pytest.mark.parametrize(
    ("mode", "content", "native", "expected"),
    [
        ("native", "world", "思考过程", ("world", "思考过程")),
        ("think_tag", "<think>internal</think>hello", None, ("hello", "internal")),
        ("none", "<think>internal</think>hello", "native", ("<think>internal</think>hello", None)),
    ],
)
async def test_reasoning_parse_modes(mode: str, content: str, native, expected) -> None:
    client, sdk = make_openai_client({"reasoning_parse_mode": mode})
    sdk.chat.completions.create.return_value = sdk_reply(content=content, reasoning_content=native)
    result = await client.generate(_request("hello"), model="test-model")
    assert (result.content, result.reasoning_content) == expected


@pytest.mark.parametrize(
    ("auth", "api_key", "headers", "query"),
    [
        ({}, "secret", None, None),
        (
            {"auth_type": "header", "auth_header_name": "X-API-Key", "auth_header_prefix": ""},
            "sk-dummy",
            {"X-API-Key": "secret"},
            None,
        ),
        ({"auth_type": "query", "auth_query_name": "key"}, "sk-dummy", None, {"key": "secret"}),
        ({"auth_type": "none"}, "sk-dummy", None, None),
    ],
    ids=["bearer", "header", "query", "none"],
)
def test_auth_modes(auth: dict, api_key: str, headers, query) -> None:
    with patch(SDK_PATH) as openai_class:
        OpenAIClient({"api_key": "secret", "base_url": "https://api.example.com/v1", **auth})
    openai_class.assert_called_once_with(
        api_key=api_key,
        base_url="https://api.example.com/v1",
        default_headers=headers,
        default_query=query,
        timeout=None,
    )


def test_base_url_normalization() -> None:
    with patch(SDK_PATH) as openai_class:
        client = OpenAIClient({"api_key": "secret", "base_url": "localhost:8080/v1///", "model": "info-model"})
    assert openai_class.call_args.kwargs["base_url"] == "http://localhost:8080/v1"
    assert client.get_info() == {"name": "OpenAIClient", "model": "info-model", "base_url": "localhost:8080/v1///"}


# 流式路径（on_delta 非 None）：传输层流式、语义层整段


async def test_streaming_emits_deltas_and_assembles_text() -> None:
    client, sdk = make_openai_client()
    sdk.chat.completions.create.return_value = FakeStream(
        [
            chunk(reasoning="想一"),
            chunk(reasoning="想二"),
            chunk(content="你"),
            chunk(content="好"),
            chunk(usage=usage(7, 3)),
        ]
    )
    received = []
    result = await client.generate(
        _request("hello"), model="test-model", on_delta=lambda kind, text: received.append((kind, text))
    )

    assert (result.content, result.reasoning_content) == ("你好", "想一想二")
    assert result.usage == Usage(prompt_tokens=7, completion_tokens=3, total_tokens=10)
    assert received == [
        ("reasoning", "想一"),
        ("reasoning", "想二"),
        ("content", "你"),
        ("content", "好"),
        ("stream_end", ""),
    ]


async def test_streaming_accumulates_tool_call_fragments_without_emitting_them() -> None:
    client, sdk = make_openai_client({"reasoning_parse_mode": "none"})
    sdk.chat.completions.create.return_value = FakeStream(
        [
            chunk(reasoning="决定回应"),
            chunk(tool_calls=[tool_delta(0, call_id="call_1", name="reply")]),
            chunk(tool_calls=[tool_delta(0, arguments='{"speech"')]),
            chunk(tool_calls=[tool_delta(0, arguments=': "大家好"}')]),
            chunk(),
        ]
    )
    received = []
    result = await client.generate(
        _request("hello"), model="test-model", on_delta=lambda kind, text: received.append((kind, text))
    )

    assert received == [("reasoning", "决定回应"), ("stream_end", "")]
    assert result.tool_calls == [ToolCall(id="call_1", name="reply", arguments={"speech": "大家好"})]


async def test_streaming_mid_stream_error_still_emits_stream_end() -> None:
    """流中途异常（服务端拒绝）：finally 保证仍发出一次 stream_end 收尾信号。"""
    client, sdk = make_openai_client()

    class _StreamFailsMidway(FakeStream):
        async def __anext__(self):
            if self._chunks:
                return self._chunks.pop(0)
            raise _status_error(500)

    sdk.chat.completions.create.return_value = _StreamFailsMidway([chunk(reasoning="想")])
    received = []
    with pytest.raises(RetryableError):
        await client.generate(
            _request("hello"), model="test-model", on_delta=lambda kind, text: received.append((kind, text))
        )

    assert received == [("reasoning", "想"), ("stream_end", "")]


async def test_non_streaming_path_emits_no_stream_end() -> None:
    """非流式路径（supports_streaming=false）：全程无增量也无 stream_end——前端本就没有进行中的段。"""
    client, sdk = make_openai_client({"supports_streaming": False})
    sdk.chat.completions.create.return_value = sdk_reply(content="整段回复")
    received = []
    result = await client.generate(
        _request("hello"), model="test-model", on_delta=lambda kind, text: received.append((kind, text))
    )

    assert result.content == "整段回复"
    assert received == []


async def test_streaming_connection_error_falls_back_to_non_streaming() -> None:
    """流式请求因传输层故障失败（连接断了）→ 降级非流式重发一次，不产生增量。"""
    client, sdk = make_openai_client()
    sdk.chat.completions.create.side_effect = [_connection_error(), sdk_reply(content="fb")]
    received = []
    result = await client.generate(
        _request("hello"), model="test-model", on_delta=lambda kind, text: received.append((kind, text))
    )
    assert (result.content, received, sdk.chat.completions.create.await_count) == ("fb", [], 2)


@pytest.mark.parametrize("status", [400, 401, 402])
async def test_streaming_status_error_is_not_resent(status: int) -> None:
    """服务端明确拒绝（重试无意义）→ 只发一次请求，按不可恢复失败上抛。"""
    client, sdk = make_openai_client()
    sdk.chat.completions.create.side_effect = _status_error(status)

    with pytest.raises(FatalError, match=f"HTTP {status}"):
        await client.generate(_request("hello"), model="test-model", on_delta=lambda kind, text: None)

    assert sdk.chat.completions.create.await_count == 1


@pytest.mark.parametrize("finish_reason", ["stop", "length"])
async def test_empty_completed_stream_is_left_to_engine_retry(finish_reason: str) -> None:
    """收流后没有正文或工具调用：交给 Engine 重试，客户端不暗中再发一份请求。"""
    client, sdk = make_openai_client()
    final = chunk(usage=usage(8000, 4096))
    final.choices[0].finish_reason = finish_reason
    stream = FakeStream([chunk(reasoning="考虑当前任务"), final])
    sdk.chat.completions.create.side_effect = [stream, sdk_reply(content="unwanted fallback")]

    with pytest.raises(RetryableError) as error:
        await client.generate(_request("推进任务"), model="test-model", on_delta=lambda kind, text: None)
    assert sdk.chat.completions.create.await_count == 1 and stream.closed
    # 保留失败原因和计费量级，不把模型思考正文写进异常日志
    message = str(error.value)
    assert f"finish_reason={finish_reason}" in message and "completion_tokens=4096" in message
    assert "reasoning_chars=6" in message and "考虑当前任务" not in message


# 流式停滞判据：连续一段时间内没有任何输出块即判定上游挂死


def _stall_client(clock: FakeClock) -> tuple[OpenAIClient, MagicMock]:
    """带假时钟与假等待的客户端（时间流逝不靠真实等待）。"""
    return make_openai_client(
        stall_guard_factory=lambda: StreamStallGuard(
            DEFAULT_STALL_TIMEOUT_MS, clock=clock.now_ms, wait=fake_stall_waiter(clock)
        )
    )


async def test_streaming_stall_fails_the_request_without_resending() -> None:
    """上游挂死（连接还在但不再产出输出块）：按失败交回上层，不降级非流式重发。"""
    clock = FakeClock()
    client, sdk = _stall_client(clock)
    stream = HangingStream()
    sdk.chat.completions.create.return_value = stream

    with pytest.raises(LLMTimeoutError, match="停滞"):
        await client.generate(_request("hello"), model="test-model", on_delta=lambda kind, text: None)

    assert sdk.chat.completions.create.await_count == 1
    assert stream.closed


async def test_streaming_keeps_going_while_output_keeps_arriving() -> None:
    """慢而活的流：块间隔没超过停滞上限就不算挂死（整段耗时可以远超上限）。"""
    clock = FakeClock()
    started_at = clock.now_ms()
    client, sdk = _stall_client(clock)
    sdk.chat.completions.create.return_value = ClockAdvancingStream(
        [chunk(reasoning="想"), chunk(content="你"), chunk(content="好")], clock, gap_ms=20_000
    )

    result = await client.generate(_request("hello"), model="test-model", on_delta=lambda kind, text: None)

    assert result.content == "你好"
    assert clock.now_ms() - started_at == 60_000  # 整段 60 秒，但没有任何一段间隔超过 30 秒


async def test_streaming_tool_call_fragments_count_as_output() -> None:
    """工具调用参数碎片也是模型在产出：只有碎片时不算停滞。"""
    clock = FakeClock()
    client, sdk = _stall_client(clock)
    sdk.chat.completions.create.return_value = ClockAdvancingStream(
        [
            chunk(tool_calls=[tool_delta(0, call_id="call_1", name="reply")]),
            chunk(tool_calls=[tool_delta(0, arguments='{"speech": "大家好"}')]),
        ],
        clock,
        gap_ms=20_000,
    )

    result = await client.generate(
        _request("hello", tools=[ToolSpec(name="w")]), model="test-model", on_delta=lambda kind, text: None
    )

    assert result.tool_calls[0].name == "reply"


# 中立 payload → OpenAI 协议翻译


async def test_generate_translates_text_parts_and_tool_context() -> None:
    client, sdk = make_openai_client({"reasoning_parse_mode": "none"})
    # 裸字符串 parts 是中立契约的文本简写，与 TextPart 等价
    await client.generate(
        GenerateRequest(messages=[Message(role="user", parts=["你好"])], system="你是助手"), model="m"
    )
    assert _sent(sdk)["messages"] == [{"role": "system", "content": "你是助手"}, {"role": "user", "content": "你好"}]

    request = GenerateRequest(
        messages=[
            Message(
                role="assistant", parts=[""], tool_calls=[ToolCall(id="c1", name="query_memory", arguments={"q": "x"})]
            ),
            Message(role="tool", parts=['{"ok": true}'], tool_call_id="c1"),
        ]
    )
    await client.generate(request, model="m")
    messages = _sent(sdk)["messages"]
    assert messages[0]["tool_calls"] == [
        {"id": "c1", "type": "function", "function": {"name": "query_memory", "arguments": '{"q": "x"}'}}
    ]
    assert messages[1] == {"role": "tool", "tool_call_id": "c1", "content": '{"ok": true}'}


@pytest.mark.parametrize(
    ("vendor_fields", "expected"),
    [
        ({"completion_tokens_details": SimpleNamespace(reasoning_tokens=123)}, 123),
        ({"completion_tokens_details": {"reasoning_tokens": 456}}, 456),
        ({"completion_reasoning_tokens": 77}, 77),  # DeepSeek 风格
        ({}, None),  # 未上报则不含该键
    ],
)
def test_extract_usage_reasoning_tokens(vendor_fields: dict, expected) -> None:
    extracted = OpenAIClient._extract_usage(
        SimpleNamespace(prompt_tokens=100, completion_tokens=20, total_tokens=120, **vendor_fields)
    )
    assert (extracted.reasoning_tokens if extracted else None) == expected


@pytest.mark.parametrize("streaming", [False, True])
async def test_response_carries_raw_usage_json(streaming: bool) -> None:
    client, sdk = make_openai_client()
    usage = _SdkUsage(
        {
            "prompt_tokens": 7,
            "completion_tokens": 3,
            "total_tokens": 10,
            "completion_tokens_details": {"reasoning_tokens": 5},
        }
    )
    if streaming:
        sdk.chat.completions.create.return_value = FakeStream([chunk(content="ok"), chunk(usage=usage)])
    else:
        sdk.chat.completions.create.return_value = sdk_reply(usage=usage)

    on_delta = (lambda kind, text: None) if streaming else None
    result = await client.generate(_request(), model="test-model", on_delta=on_delta)
    assert result.usage.reasoning_tokens == 5
    assert json.loads(result.usage_raw_json)["completion_tokens_details"]["reasoning_tokens"] == 5


@pytest.mark.parametrize("path", ["generate", "stream", "vision"])
@pytest.mark.parametrize(
    ("extra_body", "effort", "expected"),
    [
        (
            {"vendor": {"nested": True}},
            "medium",
            {"reasoning_effort": "medium", "extra_body": {"vendor": {"nested": True}}},
        ),
        (None, None, {}),
        ({}, "", {}),  # 空串与空 dict 都视为未配置
    ],
    ids=["set", "unset", "empty"],
)
async def test_reasoning_effort_and_extra_body_sent_only_when_set(path: str, extra_body, effort, expected) -> None:
    client, sdk = make_openai_client({"extra_body": extra_body} if extra_body is not None else None)
    request_fields: dict[str, Any] = {}
    if effort is not None:
        request_fields["reasoning_effort"] = effort
    if path == "stream":
        sdk.chat.completions.create.return_value = FakeStream([chunk(content="ok"), chunk(usage=usage(1, 1))])
        await client.generate(_request(**request_fields), model="test-model", on_delta=lambda kind, text: None)
    elif path == "vision":
        await client.generate_vision(_request("描述这张图", **request_fields), [b"img"], model="test-model")
    else:
        await client.generate(_request(**request_fields), model="test-model")

    sent = _sent(sdk)
    assert {k: sent[k] for k in ("reasoning_effort", "extra_body") if k in sent} == expected


@pytest.mark.parametrize("path", ["generate", "stream", "vision"])
@pytest.mark.parametrize("disable_effort", ["none", "off", "disabled"])
async def test_deepseek_disable_reasoning_effort_translates_to_thinking_disabled(
    path: str, disable_effort: str
) -> None:
    """DeepSeek 端点收到关思考档位时翻译为 extra_body.thinking.disabled 且不污染原始配置 dict。"""
    original_extra = {"custom_flag": 1, "thinking": {"type": "enabled"}}
    client, sdk = make_openai_client({"base_url": "https://api.deepseek.com", "extra_body": original_extra})
    request = _request(reasoning_effort=disable_effort)
    if path == "stream":
        sdk.chat.completions.create.return_value = FakeStream([chunk(content="ok"), chunk(usage=usage(1, 1))])
        await client.generate(request, model="deepseek-flash", on_delta=lambda kind, text: None)
    elif path == "vision":
        await client.generate_vision(
            _request("描述图", reasoning_effort=disable_effort), [b"img"], model="deepseek-flash"
        )
    else:
        await client.generate(request, model="deepseek-flash")

    sent = _sent(sdk)
    assert "reasoning_effort" not in sent
    assert sent["extra_body"] == {"custom_flag": 1, "thinking": {"type": "disabled"}}
    # 浅拷贝保护：provider 原配置 dict 不被本次请求覆写
    assert original_extra == {"custom_flag": 1, "thinking": {"type": "enabled"}}


async def test_deepseek_low_effort_and_non_deepseek_none_effort_pass_through() -> None:
    """DeepSeek 传 low 原样发顶层 reasoning_effort；非 DeepSeek 端点传 none 仍发顶层 reasoning_effort。"""
    ds_client, ds_sdk = make_openai_client({"base_url": "https://api.deepseek.com"})
    await ds_client.generate(_request(reasoning_effort="low"), model="deepseek-flash")
    assert _sent(ds_sdk)["reasoning_effort"] == "low"
    assert "extra_body" not in _sent(ds_sdk)

    oa_client, oa_sdk = make_openai_client({"base_url": "https://api.openai.com/v1"})
    await oa_client.generate(_request(reasoning_effort="none"), model="gpt-5")
    assert _sent(oa_sdk)["reasoning_effort"] == "none"
    assert "extra_body" not in _sent(oa_sdk)


async def test_deepseek_disable_reasoning_does_not_fill_empty_reasoning_content() -> None:
    """DeepSeek 显式关闭思考时，不因端点启发式给跨模型工具历史误塞空 reasoning_content。"""
    client, sdk = make_openai_client({"base_url": "https://api.deepseek.com"})
    request = GenerateRequest(
        messages=[
            Message(role="assistant", parts=[""], tool_calls=[ToolCall(id="c1", name="ping", arguments={})]),
            Message(role="tool", parts=['{"ok": true}'], tool_call_id="c1"),
        ],
        reasoning_effort="none",
        reasoning_echo=True,
    )
    await client.generate(request, model="deepseek-flash")
    assistant_msg = _sent(sdk)["messages"][0]
    assert "reasoning_content" not in assistant_msg


# generate_audio：音频输出模态（omni_tts 引擎消费）


@pytest.mark.parametrize(
    "audio",
    [SimpleNamespace(data="QUJD", transcript="你好世界"), {"data": "QUJD", "transcript": "你好世界"}],
    ids=["object", "dict"],
)
async def test_generate_audio_requests_audio_modality_and_backfills_transcript(audio) -> None:
    client, sdk = make_openai_client()
    sdk.chat.completions.create.return_value = sdk_reply(content=None, model="qwen3-omni")
    sdk.chat.completions.create.return_value.choices[0].message.audio = audio

    result = await client.generate_audio(_request("你好世界"), model="qwen3-omni", voice="Chelsie", audio_format="wav")

    sent = _sent(sdk)
    assert sent["modalities"] == ["text", "audio"] and "stream" not in sent
    assert sent["audio"] == {"voice": "Chelsie", "format": "wav"}
    # 语音文本经 transcript 回填 content
    assert (result.audio_base64, result.audio_format, result.content) == ("QUJD", "wav", "你好世界")


async def test_generate_audio_without_audio_returns_plain_text() -> None:
    """端点不支持音频模态时按普通文本响应返回，不报错。"""
    client, sdk = make_openai_client()
    sdk.chat.completions.create.return_value = sdk_reply(content="plain", model="qwen3-omni")
    result = await client.generate_audio(_request("你好"), model="qwen3-omni", voice="Chelsie")
    assert (result.success, result.audio_base64, result.content) == (True, None, "plain")


# tool 消息带图守卫；user 消息带图为合法通道


def _translate(*messages: Message) -> list[dict]:
    client = OpenAIClient({"name": "test", "client_type": "openai", "base_url": "https://api.test.com/v1"})
    return client._request_to_openai_messages(GenerateRequest(messages=list(messages)))


def _image(tag: str) -> ImagePart:
    return ImagePart(image=f"data:image/png;base64,{tag}")


@pytest.mark.parametrize(
    "image_part",
    [_image("AAAA"), {"type": "image", "image": "data:image/png;base64,AAAA"}],
    ids=["typed", "dict"],
)
def test_tool_message_with_image_raises(image_part: Any) -> None:
    """tool 角色只收文本：携带图像片段（typed 或 dict 形态）即硬错。"""
    with pytest.raises(TypeError, match="tool 消息不允许携带图像；图的合法通道是引擎注水后的 user 消息"):
        _translate(Message(role="tool", parts=['{"ok": true}', image_part], tool_call_id="c1"))


def test_tool_message_without_image_stays_single_text() -> None:
    """无图 tool 观察保持单条文本消息；多工具回执序列原样保序。"""
    calls = [ToolCall(id="c1", name="shot_a", arguments={}), ToolCall(id="c2", name="shot_b", arguments={})]
    messages = _translate(
        Message(role="assistant", parts=[""], tool_calls=calls),
        Message(role="tool", parts=['{"ok": true}'], tool_call_id="c1"),
        Message(role="tool", parts=['{"ok": true}'], tool_call_id="c2"),
    )
    assert [m["role"] for m in messages] == ["assistant", "tool", "tool"]
    assert [m["tool_call_id"] for m in messages[1:]] == ["c1", "c2"]
    assert all(m["content"] == '{"ok": true}' for m in messages[1:])


def test_user_message_with_images_converts_in_order() -> None:
    """user 消息带多图：每个 ImagePart 原位转 image_url，保序不合并。"""
    (user,) = _translate(Message(role="user", parts=["看这两张图", _image("AAAA"), _image("BBBB")]))
    assert user["content"] == [
        {"type": "text", "text": "看这两张图"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,BBBB"}},
    ]


@pytest.mark.parametrize(
    ("status", "message", "expected"),
    [
        (400, "insufficient tool messages following tool_calls message", "insufficient tool messages"),
        (422, "x" * 800, "…（截断）"),
    ],
)
def test_translate_status_error_carries_truncated_server_body(status: int, message: str, expected: str) -> None:
    """拒绝原因是定位参数问题的第一手证据；超长响应体截断，不撑爆单行展示。"""
    body = {"error": {"message": message}}
    response = httpx.Response(status, json=body, request=httpx.Request("POST", "https://api.test.com/v1/x"))
    translated = OpenAIClient._translate_sdk_error(
        APIStatusError(f"Error code: {status}", response=response, body=body)
    )

    assert isinstance(translated, FatalError)
    assert f"HTTP {status}" in str(translated) and expected in str(translated)
    assert len(str(translated)) < 600


# 连接失败日志：显式异常链打平输出，定位 DNS / TCP / TLS 故障层次


def test_format_cause_chain_joins_layers_with_arrow() -> None:
    """有 cause 的异常渲染出各层并用箭头连接。"""

    class ConnectError(Exception):
        pass

    top = APIConnectionError(message="Connection error.", request=httpx.Request("POST", "https://api.test.com/v1/x"))
    top.__cause__ = ConnectError("[Errno 11001] getaddrinfo failed")

    rendered = _format_cause_chain(top)
    assert rendered == "APIConnectionError: Connection error. ← ConnectError: [Errno 11001] getaddrinfo failed"


def test_format_cause_chain_without_cause_renders_top_only() -> None:
    """无 cause 的异常只渲染自己。"""
    exc = RuntimeError("only layer")
    assert _format_cause_chain(exc) == "RuntimeError: only layer"


def test_format_cause_chain_truncates_beyond_four_layers() -> None:
    """超过 4 层的深链在第 4 层截断，不再向下走。"""
    deepest = Exception("layer4")
    current = deepest
    for i in range(6, 0, -1):
        outer = Exception(f"layer{i}")
        outer.__cause__ = current
        current = outer

    rendered = _format_cause_chain(current)
    assert rendered == "Exception: layer1 ← Exception: layer2 ← Exception: layer3 ← Exception: layer4"


def test_translate_connection_error_is_retryable_with_connection_flag() -> None:
    """连接失败翻译为可重试异常且标记 is_connection_error，供 Engine 表消费。"""
    translated = OpenAIClient._translate_sdk_error(_connection_error())
    assert isinstance(translated, RetryableError)
    assert translated.is_connection_error is True
    assert "网络连接失败" in str(translated)
