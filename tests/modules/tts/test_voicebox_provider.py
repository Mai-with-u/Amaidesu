"""VoiceboxProvider 状态轮询行为测试：非对象 JSON 帧跳过、状态流未宣告完成即断开时不报错。

只测 ``_wait_for_completion`` 的 SSE 帧解析分支；HTTP 三段流程的其余部分
依赖真实服务，不在单测范围。
"""

from __future__ import annotations

import json
from typing import Any, AsyncIterator, List, cast

import pytest

from src.modules.tts.backends.voicebox.provider import VoiceboxProvider


def make_provider(lines: List[bytes]) -> VoiceboxProvider:
    """预置假会话构造：经构造器注入（生产缺省路径自建会话，行为不变）。"""
    return VoiceboxProvider(config={}, session=cast(Any, _FakeSession(lines)))


class _FakeContent:
    """模拟 aiohttp 响应体：逐行产出预置的 SSE 字节行。"""

    def __init__(self, lines: List[bytes]) -> None:
        self._lines = lines

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for line in self._lines:
            yield line


class _FakeResponse:
    def __init__(self, lines: List[bytes]) -> None:
        self.status = 200
        self.content = _FakeContent(lines)

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        return None

    async def text(self) -> str:
        return ""


class _FakeSession:
    """模拟 aiohttp ClientSession：get 返回预置响应。"""

    def __init__(self, lines: List[bytes]) -> None:
        self._lines = lines
        self.closed = False

    def get(self, url: str, timeout: Any = None) -> _FakeResponse:
        return _FakeResponse(self._lines)


def _sse(payload: Any) -> bytes:
    return f"data: {json.dumps(payload)}".encode("utf-8")


async def test_wait_for_completion_skips_non_object_json_frame() -> None:
    """合法 JSON 但非对象（如数组）的帧按解析失败同路跳过，不抛 AttributeError。"""
    provider = make_provider([_sse([1, 2]), _sse({"status": "completed"})])

    await provider._wait_for_completion("gen1")  # 坏帧被跳过，正常走到 completed 返回


async def test_wait_for_completion_returns_when_stream_ends_without_completed() -> None:
    """状态流未发 completed/failed 就断流：函数正常返回（继续下载是调用方既有行为）。"""
    provider = make_provider([_sse({"status": "processing"})])

    await provider._wait_for_completion("gen1")


async def test_wait_for_completion_raises_on_failed_status() -> None:
    """failed 状态仍按原语义抛 RuntimeError。"""
    provider = make_provider([_sse({"status": "failed", "error": "引擎炸了"})])

    with pytest.raises(RuntimeError, match="Voicebox 生成失败"):
        await provider._wait_for_completion("gen1")
