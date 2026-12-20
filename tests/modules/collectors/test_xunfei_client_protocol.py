"""XunfeiIatClient 协议层测试：帧构造、认证 URL、连接维护、接收循环。

覆盖目标（改前覆盖率 13%）：
- ``_build_auth_url`` 的必填校验与签名参数
- ``_build_frame`` 的首帧/中间帧/末帧形态
- ``send_frame`` 的超时与记录末帧音频
- ``ensure_connection`` 的配置缺失失败路径与已连接短路
- ``close`` 的各分支（无连接 / 已关闭 / 正常收尾 / 结束帧失败）
- ``dispose`` 的会话清理
- ``_receive_loop`` 对识别结果 / API 错误 / 坏 JSON / WS 错误 / 关闭消息的处理
"""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

import aiohttp
import pytest

import tests.modules.collectors.fakes as fakes
from src.modules.collectors.stt.xunfei_client import (
    STATUS_CONTINUE_FRAME,
    STATUS_FIRST_FRAME,
    STATUS_LAST_FRAME,
    XunfeiIatClient,
)

_FULL_CONFIG = {
    "appid": "test_appid",
    "api_key": "test_key",
    "api_secret": "test_secret",
    "host": "iat-api.xfyun.com",
    "path": "/v2/iat",
    "language": "zh_cn",
    "domain": "iat",
    "accent": "mandarin",
}


def make_client(
    config: Any = None,
    *,
    should_run: Any = None,
    session: Any = None,
) -> XunfeiIatClient:
    return XunfeiIatClient(
        config=config if config is not None else dict(_FULL_CONFIG),
        sample_rate=16000,
        vad_eos_ms=1000,
        message_config={"user_id": "u1", "user_nickname": "联动对象"},
        should_run=should_run,
        session=session,
    )


def make_text_message(data: str) -> Any:
    return _FakeWsMessage(aiohttp.WSMsgType.TEXT, data)


def _fake_api_response(status: int, text: str = "", code: int = 0) -> str:
    return json.dumps(
        {
            "code": code,
            "message": "" if code == 0 else "出错",
            "data": {"status": status, "result": {"ws": [{"cw": [{"w": part} for part in text]}]}},
        }
    )


class _FakeWsMessage:
    def __init__(self, msg_type: Any, data: Any = "") -> None:
        self.type = msg_type
        self.data = data


# ---------------- 认证 URL ----------------


def test_build_auth_url_missing_credentials_raises_value_error() -> None:
    client = make_client({"appid": "a"})
    with pytest.raises(ValueError, match="讯飞配置缺少必要字段"):
        client._build_auth_url()


def test_build_auth_url_contains_host_path_and_authorization() -> None:
    client = make_client()
    url = client._build_auth_url()
    assert url.startswith("wss://iat-api.xfyun.com/v2/iat?")
    assert "host=iat-api.xfyun.com" in url
    assert "authorization=" in url
    authorization = url.split("authorization=")[1].split("&")[0]
    decoded = base64.b64decode(authorization).decode("utf-8")
    assert 'api_key="test_key"' in decoded
    assert 'algorithm="hmac-sha256"' in decoded


# ---------------- 帧构造 ----------------


def test_build_frame_first_frame_carries_common_and_business() -> None:
    client = make_client()
    frame = json.loads(client._build_frame(STATUS_FIRST_FRAME, b"\x01\x02"))
    assert frame["common"] == {"app_id": "test_appid"}
    assert frame["business"]["vad_eos"] == 1000
    assert frame["data"]["status"] == STATUS_FIRST_FRAME
    assert frame["data"]["audio"] == base64.b64encode(b"\x01\x02").decode()
    assert frame["data"]["format"] == "audio/L16;rate=16000"


@pytest.mark.parametrize(
    "status",
    [STATUS_CONTINUE_FRAME, STATUS_LAST_FRAME],
    ids=["中间帧", "末帧"],
)
def test_build_frame_later_frames_only_carry_data(status: int) -> None:
    client = make_client()
    frame = json.loads(client._build_frame(status, b""))
    assert set(frame.keys()) == {"data"}
    assert frame["data"]["status"] == status
    assert frame["data"]["audio"] == ""


# ---------------- send_frame ----------------


async def test_send_frame_sends_bytes_and_records_last_audio() -> None:
    client = make_client()
    ws = fakes.FakeXunfeiWs()
    client.attach_ws(ws)

    await client.send_frame(STATUS_CONTINUE_FRAME, b"audio", timeout=1.0)

    assert isinstance(ws, fakes.FakeXunfeiWs)
    sent = ws.sent
    assert sent and json.loads(sent[0])["data"]["status"] == STATUS_CONTINUE_FRAME
    assert client._last_audio_chunk == b"audio"  # noqa: SLF001 - 末帧音频记录无公有观察点


async def test_send_frame_timeout_raises_to_caller() -> None:
    client = make_client()

    class _SlowWs:
        closed = False

        async def send_bytes(self, data: bytes) -> None:
            await asyncio.sleep(10)

    client.attach_ws(_SlowWs())
    with pytest.raises(asyncio.TimeoutError):
        await client.send_frame(STATUS_CONTINUE_FRAME, b"audio", timeout=0.05)


# ---------------- 连接维护 ----------------


async def test_ensure_connection_short_circuits_when_ws_and_receiver_alive() -> None:
    client = make_client()
    ws = fakes.FakeXunfeiWs(closed=False)
    receiver = asyncio.create_task(asyncio.sleep(10))
    client.attach_ws(ws, receiver_task=receiver)

    assert await client.ensure_connection() is True

    receiver.cancel()
    with pytest.raises(asyncio.CancelledError):
        await receiver


async def test_ensure_connection_missing_config_returns_false_without_network() -> None:
    """凭证缺失时建连失败并以 False 应答，不发起真实网络请求。"""
    client = make_client(config={"appid": "a"})
    assert await client.ensure_connection() is False
    assert client.has_ws is False
    await client.dispose()


async def test_ensure_connection_ws_connect_failure_returns_false() -> None:
    client = make_client()
    client.aiohttp = _FakeAiohttpModule(session=fakes.FakeAiohttpSession(connect_error=OSError("连不上")))  # type: ignore[assignment]
    assert await client.ensure_connection() is False
    await client.dispose()


class _FakeAiohttpModule:
    """替代 aiohttp 模块引用：ClientSession 返回预置会话替身。"""

    def __init__(self, session: Any) -> None:
        self.ClientSession = lambda: session
        self.WSMsgType = aiohttp.WSMsgType


async def test_close_without_ws_cancels_receiver_and_returns() -> None:
    client = make_client()
    receiver = asyncio.create_task(asyncio.sleep(10))
    client.attach_ws(None, receiver_task=receiver)

    await client.close(send_last_frame=False)

    with pytest.raises(asyncio.CancelledError):
        await receiver
    assert client.has_ws is False


async def test_close_already_closed_ws_skips_send_and_close() -> None:
    client = make_client()
    ws = fakes.FakeXunfeiWs(closed=True)
    client.attach_ws(ws)

    await client.close(send_last_frame=True)

    assert ws.sent == []
    assert ws.close_calls == 0
    assert client.has_ws is False


async def test_close_open_ws_sends_last_frame_then_closes() -> None:
    client = make_client()
    ws = fakes.FakeXunfeiWs()
    client.attach_ws(ws)

    await client.close(send_last_frame=True)

    assert ws.sent and json.loads(ws.sent[0])["data"]["status"] == STATUS_LAST_FRAME
    assert ws.close_calls == 1


async def test_close_send_last_frame_failure_still_closes_ws() -> None:
    client = make_client()
    ws = fakes.FakeXunfeiWs(send_error=RuntimeError("管道已断"))
    client.attach_ws(ws)

    await client.close(send_last_frame=True)

    assert ws.close_calls == 1


async def test_close_last_frame_with_explicit_audio_chunk() -> None:
    client = make_client()
    ws = fakes.FakeXunfeiWs()
    client.attach_ws(ws)

    await client.close(send_last_frame=True, last_audio_chunk=b"explicit")

    assert base64.b64decode(json.loads(ws.sent[0])["data"]["audio"]) == b"explicit"


async def test_close_last_frame_falls_back_to_recorded_middle_frame_audio() -> None:
    """未显式传末帧音频时，用中间帧记录的音频作结束帧兜底素材。"""
    client = make_client()
    ws = fakes.FakeXunfeiWs()
    client.attach_ws(ws)

    await client.send_frame(STATUS_CONTINUE_FRAME, b"recorded", timeout=1.0)
    await client.close(send_last_frame=True)

    assert base64.b64decode(json.loads(ws.sent[0])["data"]["audio"]) == b"recorded"


async def test_dispose_closes_session_and_resets_state() -> None:
    session = fakes.FakeAiohttpSession()
    client = make_client(session=session)
    client.attach_ws(fakes.FakeXunfeiWs())

    await client.dispose()

    assert session.closed_count == 1
    assert client._session is None  # noqa: SLF001 - 会话复位无公有观察点
    assert client.has_ws is False


# ---------------- 接收循环 ----------------


def _message_config() -> dict:
    return {"user_id": "u1", "user_nickname": "联动对象"}


async def _run_receive_loop(client: XunfeiIatClient, ws: Any) -> None:
    task = asyncio.create_task(client._receive_loop(ws))
    done, _ = await asyncio.wait({task}, timeout=5.0)
    if task not in done:
        task.cancel()
        pytest.fail("接收循环未在预期内退出")


async def test_receive_loop_collects_text_until_last_frame() -> None:
    client = make_client()
    ws = fakes.FakeXunfeiWs(
        [
            make_text_message(_fake_api_response(0, "你")),
            make_text_message(_fake_api_response(STATUS_LAST_FRAME, "好")),
        ]
    )

    await _run_receive_loop(client, ws)

    assert client.result_queue.qsize() == 1
    payload = client.result_queue.get_nowait()
    assert payload.content == "你好"
    assert payload.message_type == "partner_speech"
    assert payload.user.id == "u1"


async def test_receive_loop_api_error_breaks_and_no_payload() -> None:
    client = make_client()
    ws = fakes.FakeXunfeiWs([make_text_message(json.dumps({"code": 10105, "message": "非法请求"}))])

    await _run_receive_loop(client, ws)

    assert client.result_queue.empty()


async def test_receive_loop_bad_json_breaks() -> None:
    client = make_client()
    ws = fakes.FakeXunfeiWs([make_text_message("这不是 json")])

    await _run_receive_loop(client, ws)

    assert client.result_queue.empty()


async def test_receive_loop_ws_error_breaks() -> None:
    client = make_client()
    ws = fakes.FakeXunfeiWs([_FakeWsMessage(aiohttp.WSMsgType.ERROR)], exception=RuntimeError("底层错误"))

    await _run_receive_loop(client, ws)

    assert client.result_queue.empty()


async def test_receive_loop_closed_message_breaks() -> None:
    client = make_client()
    ws = fakes.FakeXunfeiWs([_FakeWsMessage(aiohttp.WSMsgType.CLOSED)], close_code=1000)

    await _run_receive_loop(client, ws)

    assert client.result_queue.empty()


async def test_receive_loop_stops_when_should_run_turns_false() -> None:
    client = make_client(should_run=lambda: False)
    ws = fakes.FakeXunfeiWs([make_text_message(_fake_api_response(0, "你"))])

    await _run_receive_loop(client, ws)

    assert client.result_queue.empty()


async def test_receive_loop_empty_result_not_enqueued() -> None:
    """末帧但识别文本为空：不产出 payload（连接继续等下一帧）。"""
    client = make_client()
    ws = fakes.FakeXunfeiWs(
        [
            make_text_message(_fake_api_response(STATUS_LAST_FRAME, "")),
            _FakeWsMessage(aiohttp.WSMsgType.CLOSED),
        ]
    )

    await _run_receive_loop(client, ws)

    assert client.result_queue.empty()


# ---------------- 属性 ----------------


def test_has_ws_and_is_open_reflect_ws_state() -> None:
    client = make_client()
    assert client.has_ws is False
    assert client.is_open is False

    ws = fakes.FakeXunfeiWs()
    client.attach_ws(ws)
    assert client.has_ws is True
    assert client.is_open is True

    ws.closed = True
    assert client.is_open is False
