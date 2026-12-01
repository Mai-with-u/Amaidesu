"""嵌入客户端：分批、按序号排回、核对条数与维度，失败一律变成 EmbeddingError；没配置就不建客户端。

用真实的 OpenAI SDK 发请求，传输层换成进程内的假服务端，请求体与返回体都按 ``/embeddings``
的线上格式走。
"""

from __future__ import annotations

import json
from typing import Any, Callable, Dict, List, Optional

import httpx
import pytest
from openai import APIStatusError, AsyncOpenAI

from src.modules.config.model_schemas import EmbeddingConfig, LLMProviderConfig
from src.modules.llm.embedding import (
    BACKOFF_BASE_MS,
    MAX_EMBED_INPUT_CHARS,
    EmbeddingClient,
    EmbeddingError,
    build_embedding_client,
)
from tests.helpers import FakeClock

Handler = Callable[[Dict[str, Any]], httpx.Response]


def _client(
    handler: Handler,
    *,
    requests: List[Dict[str, Any]],
    clock: Optional[Callable[[], int]] = None,
    **config: Any,
) -> EmbeddingClient:
    """建一个连着假服务端的客户端；每次请求的 JSON 体记进 ``requests``；``clock`` 给了就按它判退避期。"""

    def _route(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        return handler(body)

    sdk = AsyncOpenAI(
        api_key="sk-test",
        base_url="https://embed.example/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(_route)),
    )
    embedding = EmbeddingConfig(model_identifier="bge-m3", provider="default", **config)
    if clock is None:
        return EmbeddingClient(sdk=sdk, config=embedding)
    return EmbeddingClient(sdk=sdk, config=embedding, clock=clock)


def _vectors_reply(body: Dict[str, Any], *, width: int = 3, reverse: bool = True) -> httpx.Response:
    """按输入条数回向量；第 i 段的向量是 [i, i, ...]，默认倒序返回，考验按序号排回。"""
    items = [{"object": "embedding", "index": i, "embedding": [float(i)] * width} for i in range(len(body["input"]))]
    if reverse:
        items.reverse()
    return httpx.Response(200, json={"object": "list", "data": items, "model": body["model"]})


async def test_batches_and_restores_input_order() -> None:
    requests: List[Dict[str, Any]] = []
    client = _client(_vectors_reply, requests=requests, batch_size=2)

    vectors = await client.embed(["芝麻", "水渠", "甘蔗", "熔炉", "鳕鱼"])

    assert [len(body["input"]) for body in requests] == [2, 2, 1]
    assert [vector[0] for vector in vectors] == [0.0, 1.0, 0.0, 1.0, 0.0]
    assert "dimensions" not in requests[0], "没配维度时不让服务端截短"
    assert client.model_key == "bge-m3"


async def test_configured_dimensions_are_requested_and_checked() -> None:
    requests: List[Dict[str, Any]] = []
    client = _client(lambda body: _vectors_reply(body, width=4), requests=requests, dimensions=4)

    assert [len(vector) for vector in await client.embed(["芝麻"])] == [4]
    assert requests[0]["dimensions"] == 4
    assert client.model_key == "bge-m3@4", "换维度要整表重算，标识里带上维度"

    wrong = _client(lambda body: _vectors_reply(body, width=3), requests=[], dimensions=4)
    with pytest.raises(EmbeddingError, match="4 维"):
        await wrong.embed(["芝麻"])


@pytest.mark.parametrize(
    ("handler", "reason"),
    [
        (lambda body: httpx.Response(500, json={"error": {"message": "boom"}}), "嵌入请求失败"),
        (lambda body: httpx.Response(404, json={"error": {"message": "model not found"}}), "嵌入请求失败"),
        (lambda body: _vectors_reply({"input": body["input"][:-1], "model": "m"}), "返回了 1 个向量"),
        (lambda body: _vectors_reply(body, width=0), "维度不一致或为空"),
    ],
)
async def test_failures_become_embedding_errors_with_a_reason(handler: Handler, reason: str) -> None:
    client = _client(handler, requests=[])
    with pytest.raises(EmbeddingError, match=reason):
        await client.embed(["芝麻", "水渠"])


async def test_connection_failure_is_an_embedding_error() -> None:
    def _refuse(_body: Dict[str, Any]) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(EmbeddingError, match="嵌入请求失败"):
        await _client(_refuse, requests=[]).embed(["芝麻"])


async def test_empty_text_is_rejected_without_a_request() -> None:
    requests: List[Dict[str, Any]] = []
    with pytest.raises(ValueError, match="不能为空"):
        await _client(_vectors_reply, requests=requests).embed(["芝麻", "  "])
    assert requests == []


async def test_overlong_text_is_clipped_on_wire_without_mutating_caller_document() -> None:
    """超长单段文本送往嵌入接口前截到安全上限，防撑破模型上下文报 400 卡死退避队列，且调用方原字符串不变。"""
    requests: List[Dict[str, Any]] = []
    raw_long = "高炉蒸汽管" * 1_600  # 8000 字 > MAX_EMBED_INPUT_CHARS (6000)
    short = "正常短句"
    vectors = await _client(_vectors_reply, requests=requests).embed([raw_long, short])

    assert len(vectors) == 2
    sent_long, sent_short = requests[0]["input"]
    assert len(sent_long) == MAX_EMBED_INPUT_CHARS
    assert sent_long == raw_long[:MAX_EMBED_INPUT_CHARS]
    assert sent_short == short
    assert len(raw_long) == 8_000


def test_not_configured_builds_no_client_and_says_why() -> None:
    """模型名留空、段关着、引用的提供方没填密钥（默认的硅基流动就是这样）：都不建客户端，并说明原因。"""
    providers = [LLMProviderConfig(), LLMProviderConfig(name="siliconflow", base_url="https://api.siliconflow.cn/v1")]

    no_model = build_embedding_client(EmbeddingConfig(model_identifier=""), providers)
    assert no_model.client is None and "没填嵌入模型" in no_model.note

    disabled = build_embedding_client(EmbeddingConfig(enabled=False), providers)
    assert disabled.client is None and "关着" in disabled.note

    no_key = build_embedding_client(EmbeddingConfig(), providers)
    assert no_key.client is None and "嵌入未配置" in no_key.note and "siliconflow" in no_key.note

    # 装配方没经过加载期校验、引用的 provider 不在：同样不建客户端，不挡启动
    missing = build_embedding_client(EmbeddingConfig(), [LLMProviderConfig()])
    assert missing.client is None and "嵌入未配置" in missing.note


def test_configured_builds_a_client_named_in_the_note() -> None:
    # 本地端点不需要密钥：鉴权方式填 none
    providers = [
        LLMProviderConfig(),
        LLMProviderConfig(name="local", base_url="http://127.0.0.1:11434/v1", auth_type="none"),
    ]
    embedding = EmbeddingConfig(provider="local", model_identifier="bge-m3", dimensions=512)
    setup = build_embedding_client(embedding, providers)
    assert setup.client is not None and setup.client.model_key == "bge-m3@512"
    assert "bge-m3@512" in setup.note and "local" in setup.note


async def test_failure_backs_off_without_sending_until_the_window_passes() -> None:
    """失败后退避：退避期内不发请求、直接抛错；期满放行，再失败退避翻倍；成功一次清零。"""
    clock = FakeClock()
    requests: List[Dict[str, Any]] = []
    down = {"value": True}

    def _handler(body: Dict[str, Any]) -> httpx.Response:
        if down["value"]:
            return httpx.Response(503, json={"error": {"message": "busy"}})
        return _vectors_reply(body)

    client = _client(_handler, requests=requests, clock=clock.now_ms)

    with pytest.raises(EmbeddingError, match="嵌入请求失败"):
        await client.embed(["芝麻"])
    assert (client.failures, client.backing_off) == (1, True)
    with pytest.raises(EmbeddingError, match="退避中"):
        await client.embed(["水渠"])
    assert len(requests) == 1, "退避期内不发请求"

    clock.tick(BACKOFF_BASE_MS)
    with pytest.raises(EmbeddingError, match="嵌入请求失败"):
        await client.embed(["水渠"])
    clock.tick(BACKOFF_BASE_MS)
    assert client.backing_off is True, "第二次失败退避翻倍"

    down["value"] = False
    clock.tick(BACKOFF_BASE_MS)
    assert len(await client.embed(["甘蔗"])) == 1
    assert (client.failures, client.backing_off, len(requests)) == (0, False, 3)


async def test_transport_error_rebuilds_sdk_while_api_status_error_does_not() -> None:
    """传输或超时异常会关闭失效旧客户端并重建恢复；非传输业务报错不触发重建。"""

    class _FakeEmbeddingsAPI:
        def __init__(self, handler: Callable[[], Any]) -> None:
            self._handler = handler

        async def create(self, **kwargs: Any) -> Any:
            return await self._handler()

    class _FakeSDK:
        def __init__(self, handler: Callable[[], Any]) -> None:
            self.embeddings = _FakeEmbeddingsAPI(handler)
            self.closed = 0

        async def close(self) -> None:
            self.closed += 1

    clock = FakeClock()
    created: List[_FakeSDK] = []
    mode = {"kind": "timeout"}

    def _factory() -> Any:
        idx = len(created)

        async def _call() -> Any:
            if idx == 0 and mode["kind"] == "timeout":
                raise httpx.ReadTimeout("read timed out")
            if mode["kind"] == "status_error":
                req = httpx.Request("POST", "https://embed.example/v1/embeddings")
                resp = httpx.Response(400, json={"error": {"message": "bad request"}}, request=req)
                raise APIStatusError("bad request", response=resp, body=None)
            item = type("Emb", (), {"index": 0, "embedding": [0.1, 0.2, 0.3]})()
            return type("Resp", (), {"data": [item]})()

        sdk = _FakeSDK(_call)
        created.append(sdk)
        return sdk

    cfg = EmbeddingConfig(model_identifier="bge-m3", provider="default")
    client = EmbeddingClient(sdk=_factory(), config=cfg, clock=clock.now_ms, sdk_factory=_factory)

    # 1) 传输超时：抛 EmbeddingError，旧 SDK 被 close，且重建出新 SDK
    with pytest.raises(EmbeddingError, match="嵌入请求失败"):
        await client.embed(["红沙"])
    assert len(created) == 2 and created[0].closed == 1

    # 2) 退避期满后用重建出来的新 SDK 请求恢复成功
    clock.tick(BACKOFF_BASE_MS)
    vectors = await client.embed(["红沙"])
    assert vectors == [[0.1, 0.2, 0.3]]
    assert client.failures == 0

    # 3) 业务 APIStatusError（非连接/超时故障）：不关闭也不重建当前 SDK
    async def _bad_status() -> Any:
        req = httpx.Request("POST", "https://embed.example/v1/embeddings")
        resp = httpx.Response(400, json={"error": {"message": "bad"}}, request=req)
        raise APIStatusError("bad input", response=resp, body=None)

    created[-1].embeddings = _FakeEmbeddingsAPI(_bad_status)
    with pytest.raises(EmbeddingError, match="嵌入请求失败"):
        await client.embed(["坏请求"])
    assert len(created) == 2 and created[-1].closed == 0
