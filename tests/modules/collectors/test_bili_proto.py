"""Proto（B 站 WebSocket 协议处理器）打包 / 解包 / 消息类型判定测试。

覆盖目标（改前覆盖率 48%）：短包、异常包长、异常包头、空包体、坏字节、
操作码映射与有效性判定。
"""

from __future__ import annotations

import struct

import pytest

from src.modules.collectors.bilibili.official.client.proto import Proto


def make_packet(op: int, body: str = "", seq: int = 1, header_len: int = 16) -> bytes:
    """构造合法协议包（大端：4B 包长 / 2B 头长 / 2B 版本 / 4B op / 4B seq / 包体）。"""
    body_bytes = body.encode("utf-8")
    packet_len = len(body_bytes) + header_len
    return (
        struct.pack(">i", packet_len)
        + struct.pack(">h", header_len)
        + struct.pack(">h", 0)
        + struct.pack(">i", op)
        + struct.pack(">i", seq)
        + body_bytes
    )


def test_pack_roundtrip_preserves_fields() -> None:
    proto = Proto()
    proto.op = 5
    proto.seq = 42
    proto.body = '{"cmd":"DANMU_MSG"}'

    buf = proto.pack()

    other = Proto()
    other.unpack(buf)
    assert other.packet_len == len('{"cmd":"DANMU_MSG"}'.encode()) + 16
    assert other.header_len == 16
    assert other.op == 5
    assert other.seq == 42
    assert other.body == '{"cmd":"DANMU_MSG"}'
    assert other.is_valid() is True


def test_pack_body_length_counts_bytes_not_chars() -> None:
    proto = Proto()
    proto.body = "弹幕"  # 6 字节 UTF-8
    buf = proto.pack()
    assert struct.unpack(">i", buf[0:4])[0] == 6 + 16


@pytest.mark.parametrize(
    "packet",
    [b"", b"\x00" * 8],
    ids=["空包", "不足 16 字节"],
)
def test_unpack_too_short_packet_warns_and_keeps_defaults(packet: bytes) -> None:
    proto = Proto()
    proto.unpack(packet)
    assert proto.packet_len == 0
    assert proto.body == ""
    assert proto.is_valid() is False


def test_unpack_packet_len_exceeding_max_is_rejected() -> None:
    proto = Proto()
    buf = make_packet(op=5, body="x" * 8)
    buf = struct.pack(">i", proto.max_body + 1) + buf[4:]
    proto.unpack(buf)
    assert proto.body == ""
    assert proto.is_valid() is False


def test_unpack_negative_packet_len_is_rejected() -> None:
    proto = Proto()
    buf = struct.pack(">i", -1) + make_packet(op=2)[4:]
    proto.unpack(buf)
    assert proto.body == ""


def test_unpack_nonstandard_header_len_is_rejected() -> None:
    proto = Proto()
    buf = make_packet(op=2, header_len=20)
    proto.unpack(buf)
    assert proto.body == ""


def test_unpack_zero_body_len_clears_body() -> None:
    proto = Proto()
    proto.unpack(make_packet(op=2, body=""))
    assert proto.body == ""


def test_unpack_invalid_utf8_body_is_swallowed_to_empty() -> None:
    proto = Proto()
    buf = (
        struct.pack(">i", 18)
        + struct.pack(">h", 16)
        + struct.pack(">h", 0)
        + struct.pack(">i", 5)
        + struct.pack(">i", 1)
        + b"\xff\xfe"
    )
    proto.unpack(buf)
    assert proto.body == ""


@pytest.mark.parametrize(
    ("op", "expected"),
    [(2, "heartbeat"), (3, "heartbeat_reply"), (5, "notification"), (7, "auth"), (8, "auth_reply"), (99, "unknown")],
)
def test_get_message_type_maps_op(op: int, expected: str) -> None:
    proto = Proto()
    proto.op = op
    assert proto.get_message_type() == expected


def test_is_valid_rejects_zero_packet_len() -> None:
    proto = Proto()
    assert proto.is_valid() is False
    proto.packet_len = 16
    assert proto.is_valid() is True
