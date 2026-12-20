"""ObsClient（obs-websocket-py 包装层）的连接、请求往返与错误面测试。

覆盖目标（改前覆盖率 43%）：connect 的连接失败还原（OSError 透传）、call 的
成功回执 / 被拒（OBSRequestError 携带协议错误码）/ 超时 / 回执缺状态段、
disconnect 委托。底层 obsws 对象以实例属性注入替身，不连真实 OBS。
"""

from __future__ import annotations

import threading
from typing import Any, Dict, List, Optional

import pytest

from src.modules.studio.obs.obs_client import AVAILABLE, OBSRequestError, ObsClient
from src.modules.studio.obs.obs_errors import describe_obs_error


class _FakeObswsClient:
    """替代 obsws 实例：id 发号、events/answers 回执簿、ws.send 可编排。"""

    def __init__(
        self,
        *,
        timeout: float = 0.5,
        answer: Optional[Dict[str, Any]] = None,
        send_error: Optional[Exception] = None,
    ) -> None:
        self.id = 1
        self.timeout = timeout
        self.events: Dict[str, threading.Event] = {}
        self.answers: Dict[str, Any] = {}
        self.ws = _FakeWs(answer=answer, send_error=send_error)


class _FakeWs:
    def __init__(self, answer: Optional[Dict[str, Any]], send_error: Optional[Exception]) -> None:
        self._answer = answer
        self._send_error = send_error
        self.sent: List[str] = []

    def send(self, data: str) -> None:
        if self._send_error is not None:
            raise self._send_error
        self.sent.append(data)


def _wire_replies(fake: _FakeObswsClient) -> None:
    """把回执簿接线到 ws.send：send 后立刻填写应答并唤醒等待者。

    call() 在发送前已把等待事件登记进 ``fake.events``，发送即代表"回执到达"。
    """

    import json

    original_send = fake.ws.send

    def send_with_reply(data: str) -> None:
        original_send(data)
        if fake.ws._send_error is not None or fake.ws._answer is None:
            return
        message_id = json.loads(data)["d"]["requestId"]
        fake.answers[message_id] = fake.ws._answer
        event = fake.events.get(message_id)
        if event is not None:
            event.set()

    fake.ws.send = send_with_reply  # type: ignore[method-assign]


class _FakeRequest:
    """替代 obs_requests 请求对象：记录 input 填充。"""

    name = "SetInputSettings"

    def data(self) -> Dict[str, Any]:
        return {"inputName": "text"}

    def input(self, data: Dict[str, Any], _overwrite: bool) -> None:
        self.filled = data


def make_client(
    answer: Optional[Dict[str, Any]] = None, send_error: Optional[Exception] = None
) -> tuple[ObsClient, _FakeObswsClient]:
    """底层 obsws 替身经构造器接缝注入 ObsClient；send_error 建替身时就给定。"""
    fake = _FakeObswsClient(answer=answer, send_error=send_error)
    _wire_replies(fake)
    client = ObsClient(host="127.0.0.1", port=4455, password="", timeout=1, client=fake)
    return client, fake


# ---------------- 构造与可用性 ----------------


def test_available_flag_is_bool() -> None:
    assert isinstance(AVAILABLE, bool)


def test_request_error_carries_name_code_comment() -> None:
    error = OBSRequestError("SetCurrentProgramScene", 600, "找不到场景")
    assert error.req_name == "SetCurrentProgramScene"
    assert error.code == 600
    assert str(error) == "找不到场景"


# ---------------- connect ----------------


def test_default_constructor_builds_underlying_client() -> None:
    """无注入时走生产构造路径（obswebsocket 已安装）：底层客户端被真实创建。"""
    client = ObsClient(host="127.0.0.1", port=4455, password="", timeout=1)
    assert client._client is not None  # noqa: SLF001 - 底层客户端无公有观察点


def test_connect_success_is_silent() -> None:
    class _Ok:
        def connect(self) -> None:
            return None

    client = ObsClient(host="127.0.0.1", port=4455, password="", timeout=1, client=_Ok())
    client.connect()  # 不抛即通过


def test_connect_restores_underlying_os_error() -> None:
    from obswebsocket import exceptions as obs_exceptions

    class _Broken:
        def connect(self) -> None:
            try:
                raise ConnectionRefusedError("OBS 没开")
            except ConnectionRefusedError as e:
                raise obs_exceptions.ConnectionFailure(str(e)) from e

    client = ObsClient(host="127.0.0.1", port=4455, password="", timeout=1, client=_Broken())
    with pytest.raises(ConnectionRefusedError):
        client.connect()


def test_connect_keeps_non_os_failure_wrapped() -> None:
    from obswebsocket import exceptions as obs_exceptions

    class _Broken:
        def connect(self) -> None:
            raise obs_exceptions.ConnectionFailure("协议层失败")

    client = ObsClient(host="127.0.0.1", port=4455, password="", timeout=1, client=_Broken())
    with pytest.raises(obs_exceptions.ConnectionFailure):
        client.connect()


# ---------------- call ----------------


def test_call_success_fills_request_and_returns_it() -> None:
    client, _ = make_client(answer={"requestStatus": {"result": True, "code": 0}, "responseData": {"ok": 1}})
    request = _FakeRequest()

    returned = client.call(request)

    assert returned is request
    assert getattr(request, "filled", None) == {"ok": 1}


def test_call_rejected_request_raises_with_code_and_comment() -> None:
    client, _ = make_client(answer={"requestStatus": {"result": False, "code": 600}, "comment": "找不到来源"})
    with pytest.raises(OBSRequestError) as exc_info:
        client.call(_FakeRequest())
    assert exc_info.value.code == 600
    assert exc_info.value.comment == "找不到来源"


def test_call_without_request_status_reads_as_rejected() -> None:
    client, _ = make_client(answer={})
    with pytest.raises(OBSRequestError) as exc_info:
        client.call(_FakeRequest())
    assert exc_info.value.code is None
    assert exc_info.value.comment == ""


def test_call_timeout_raises_builtin_timeout() -> None:
    client = ObsClient(
        host="127.0.0.1", port=4455, password="", timeout=1, client=_FakeObswsClient(timeout=0.05, answer=None)
    )  # 不回执
    with pytest.raises(TimeoutError):
        client.call(_FakeRequest())


def test_call_send_error_propagates_and_cleans_pending_state() -> None:
    client, fake = make_client(send_error=RuntimeError("管道已断"))
    with pytest.raises(RuntimeError):
        client.call(_FakeRequest())
    # 失败后回执簿不留悬空条目
    assert fake.events == {}


# ---------------- disconnect ----------------


def test_disconnect_delegates_to_underlying() -> None:
    calls: List[str] = []

    class _Disconnectable:
        def disconnect(self) -> None:
            calls.append("disconnect")

    client = ObsClient(host="127.0.0.1", port=4455, password="", timeout=1, client=_Disconnectable())
    client.disconnect()
    assert calls == ["disconnect"]


# ---------------- 错误翻译层的输入形态 ----------------


def test_describe_obs_error_translates_request_error() -> None:
    error = OBSRequestError("SetCurrentProgramScene", 600, "scene not found")
    text = describe_obs_error(error, host="127.0.0.1", port=4455, password_setting="pw", not_found="")
    assert text  # 翻译层产出非空原因
