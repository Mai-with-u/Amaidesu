"""collectors 域测试假对象集中地。

覆盖 STT（讯飞客户端 / 音频设备）、Bilibili HTTP 会话等生产接口的替身；
各测试文件从这里导入，同一生产接口的替身全库只此一份。
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Dict, List, Optional

from src.modules.events.payloads.room import RoomMessagePayload, RoomMessageUser


class FakeXunfeiIatClient:
    """替代 STTCollector 内嵌的 :class:`XunfeiIatClient`。

    只实现采集器用到的公有面：连接状态（``has_ws`` / ``is_open``）、
    ``ensure_connection`` / ``send_frame`` / ``close`` / ``dispose`` 与
    ``result_queue``。行为经构造参数编排，各方法把调用记录到 ``calls``
    供断言。
    """

    def __init__(
        self,
        *,
        ensure_ok: bool = True,
        send_error: Optional[Exception] = None,
        payloads: Optional[List[RoomMessagePayload]] = None,
    ) -> None:
        self.calls: List[tuple] = []
        self.ensure_ok = ensure_ok
        self.send_error = send_error
        self.result_queue: asyncio.Queue = asyncio.Queue()
        for payload in payloads or []:
            self.result_queue.put_nowait(payload)
        self._has_ws = True

    @property
    def has_ws(self) -> bool:
        return self._has_ws

    @property
    def is_open(self) -> bool:
        return self._has_ws

    def set_ws_gone(self) -> None:
        self._has_ws = False

    async def ensure_connection(self) -> bool:
        self.calls.append(("ensure_connection", None))
        return self.ensure_ok

    async def send_frame(self, status: int, audio_chunk_bytes: bytes, timeout: float) -> None:
        self.calls.append(("send_frame", status, audio_chunk_bytes))
        if self.send_error is not None:
            raise self.send_error

    async def close(self, send_last_frame: bool = True, last_audio_chunk: Optional[bytes] = None) -> None:
        self.calls.append(("close", send_last_frame))
        self._has_ws = False

    async def dispose(self) -> None:
        self.calls.append(("dispose", None))


class FakeSoundDeviceModule:
    """替代 ``sounddevice`` 模块：可编排 ``query_devices`` 结果与默认设备。"""

    def __init__(
        self,
        devices: Optional[List[Dict[str, Any]]] = None,
        default_device: tuple = (0, 1),
        query_error: Optional[Exception] = None,
    ) -> None:
        self._devices = devices or []
        self.default = type("_Default", (), {"device": default_device})()
        self._query_error = query_error

    def query_devices(self, index: Optional[int] = None) -> Any:
        if self._query_error is not None:
            raise self._query_error
        if index is not None:
            return self._devices[index]
        return self._devices


class FakeTorchModule:
    """替代 ``torch``：只提供 VAD 评估用到的 ``from_numpy`` 与 ``hub`` 接口。"""

    def __init__(self) -> None:
        self.from_numpy = lambda arr: arr
        self.hub = type(
            "_Hub", (), {"get_dir": staticmethod(lambda: "/tmp/hub"), "set_dir": staticmethod(lambda d: None)}
        )()


class FakeVadModel:
    """可编排概率输出的 VAD 模型替身。"""

    def __init__(self, prob: float = 0.0, error: Optional[Exception] = None) -> None:
        self.prob = prob
        self.error = error
        self.calls: List[Any] = []

    def __call__(self, tensor: Any, sample_rate: int) -> Any:
        self.calls.append((tensor, sample_rate))
        if self.error is not None:
            raise self.error

        value = self.prob

        class _Tensor:
            def item(self) -> float:
                return value

        return _Tensor()


class FakeLocalStream:
    """记录 stop/close 的本地音频流替身；可编排 stop 抛错。"""

    def __init__(self, stop_error: Optional[Exception] = None) -> None:
        self.calls: List[str] = []
        self.stop_error = stop_error

    def start(self) -> None:
        self.calls.append("start")

    def stop(self) -> None:
        self.calls.append("stop")
        if self.stop_error is not None:
            raise self.stop_error

    def close(self) -> None:
        self.calls.append("close")


class FakeSoundDeviceWithStream(FakeSoundDeviceModule):
    """``InputStream`` 返回预置流的 sounddevice 替身（采集循环用）。"""

    def __init__(self, stream: FakeLocalStream) -> None:
        super().__init__(
            devices=[{"name": "Fake Mic", "max_input_channels": 1, "max_output_channels": 0}],
            default_device=(0, 1),
        )
        self.stream = stream
        self.last_callback: Optional[Callable[..., Any]] = None

    def InputStream(self, **kwargs: Any) -> FakeLocalStream:
        self.last_callback = kwargs.get("callback")
        return self.stream


def make_room_payload(content: str = "文本") -> RoomMessagePayload:
    """构造 partner_speech 语义载荷（STT 结果队列的素材）。"""
    return RoomMessagePayload(
        message_type="partner_speech",
        user=RoomMessageUser(id="partner", name="联动对象"),
        content=content,
    )


class FakeAiohttpSession:
    """记录 ws_connect / close 调用的 aiohttp ClientSession 替身。

    ``ws_connect`` 按编排返回预置对象或抛 ``connect_error``；
    ``closed`` 属性与 ``closed_count`` 供断言。
    """

    def __init__(
        self,
        ws: Any = None,
        connect_error: Optional[Exception] = None,
    ) -> None:
        self.ws = ws
        self.connect_error = connect_error
        self.connect_calls: List[tuple] = []
        self.closed_count = 0

    @property
    def closed(self) -> bool:
        return False

    async def ws_connect(self, url: str, **kwargs: Any) -> Any:
        self.connect_calls.append((url, kwargs))
        if self.connect_error is not None:
            raise self.connect_error
        return self.ws

    async def close(self) -> None:
        self.closed_count += 1


class FakeXunfeiWs:
    """替代 aiohttp 的 WebSocket 连接对象（讯飞接收循环测试用）。

    ``messages`` 里的条目被异步迭代逐条吐出后迭代即挂起；
    ``send_bytes`` / ``close`` 记录调用，``closed`` / ``close_code`` 可编排。
    """

    def __init__(
        self,
        messages: Optional[List[Any]] = None,
        *,
        closed: bool = False,
        close_code: Optional[int] = None,
        exception: Optional[Exception] = None,
        send_error: Optional[Exception] = None,
        close_error: Optional[Exception] = None,
    ) -> None:
        self.messages = list(messages or [])
        self.closed = closed
        self.close_code = close_code
        self._exception = exception
        self._send_error = send_error
        self._close_error = close_error
        self.sent: List[bytes] = []
        self.close_calls = 0

    def exception(self) -> Optional[Exception]:
        return self._exception

    async def send_bytes(self, data: bytes) -> None:
        if self._send_error is not None:
            raise self._send_error
        self.sent.append(data)

    async def close(self) -> None:
        self.close_calls += 1
        if self._close_error is not None:
            raise self._close_error
        self.closed = True

    def __aiter__(self) -> "FakeXunfeiWs":
        return self

    async def __anext__(self) -> Any:
        if not self.messages:
            await asyncio.Event().wait()
        return self.messages.pop(0)


class FakeBiliResponse:
    """替代 aiohttp 的 GET 响应（异步上下文管理器）。"""

    def __init__(self, json_data: Any = None, status: int = 200) -> None:
        self.status = status
        self.json_data = json_data if json_data is not None else {}

    async def json(self) -> Any:
        return self.json_data

    async def __aenter__(self) -> "FakeBiliResponse":
        return self

    async def __aexit__(self, *exc_info: Any) -> bool:
        return False


class FakeBiliSession:
    """替代 aiohttp ClientSession（B 站轮询采集用）。

    ``get`` 返回预置响应或抛 ``error``；``closed`` / ``close`` 供清理路径断言。
    """

    def __init__(
        self,
        response: Any = None,
        error: Optional[Exception] = None,
    ) -> None:
        self.response = response
        self.error = error
        self.get_calls: List[str] = []
        self.closed_count = 0
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def get(self, url: str, timeout: Any = None) -> Any:
        self.get_calls.append(url)
        if self.error is not None:
            raise self.error
        return self.response

    async def close(self) -> None:
        self.closed_count += 1
        self._closed = True
