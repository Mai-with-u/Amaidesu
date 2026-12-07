"""开播/下播粉丝群通知：文案模板分支、发送出口成败分支，以及桥在事件回调里的发送时机。"""

from __future__ import annotations

from typing import Any, Dict, Optional

import pytest

from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.live import LiveEndedPayload, LiveStartedPayload
from src.modules.maigo_sync.bridge import MaiGOBridge
from src.modules.maigo_sync.stream_notice import StreamNoticeSender, build_end_notice, build_start_notice
from src.modules.types.session_kind import SESSION_KIND_LIVE, SESSION_KIND_REHEARSAL
from tests.modules.maigo_sync.fakes import StubMaiGOClient


class LivePostStubMaiGOClient(StubMaiGOClient):
    """post_signal 返回带 live=True 的替身：模拟服务端处于活跃签出、信令正常投递。"""

    def __init__(self) -> None:
        super().__init__()
        self.fail_post_signal: Optional[Exception] = None
        self.post_live: bool = True

    async def post_signal(self, checkout_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.posted_signals.append((checkout_id, dict(payload)))
        if self.fail_post_signal is not None:
            raise self.fail_post_signal
        if not self.post_live:
            return {"ok": True, "live": False, "message": "当前没有进行中的直播场次"}
        return {"ok": True, "live": True, "signal": {"id": 500 + len(self.posted_signals)}}


def _make_sender(
    client: StubMaiGOClient, branch_id: str = "amaidesu", group_target: str = "fans-group-123"
) -> StreamNoticeSender:
    return StreamNoticeSender(client=client, branch_id=branch_id, group_target=group_target)


# ---- 文案模板 ----


@pytest.mark.parametrize(
    ("title", "room_id", "expected"),
    [
        ("周末杂谈", "9001", "开播啦！本场：周末杂谈，房间号：9001"),
        ("", "9001", "开播啦！房间号：9001"),
        ("周末杂谈", "", "开播啦！本场：周末杂谈"),
        ("", "", "开播啦！"),
    ],
)
def test_build_start_notice_branches(title: str, room_id: str, expected: str) -> None:
    assert build_start_notice(title=title, room_id=room_id) == expected


@pytest.mark.parametrize(
    ("duration_ms", "expected"),
    [
        (None, "下播啦。感谢陪伴，下次直播见~"),
        (30_000, "下播啦，本场时长约 不到1分钟。感谢陪伴，下次直播见~"),
        (5 * 60_000, "下播啦，本场时长约 5分钟。感谢陪伴，下次直播见~"),
        (2 * 3_600_000, "下播啦，本场时长约 2小时。感谢陪伴，下次直播见~"),
        (90 * 60_000, "下播啦，本场时长约 1小时30分。感谢陪伴，下次直播见~"),
    ],
)
def test_build_end_notice_branches(duration_ms: Optional[int], expected: str) -> None:
    assert build_end_notice(duration_ms=duration_ms) == expected


# ---- 发送出口 ----


async def test_send_start_notice_posts_group_signal_payload() -> None:
    client = LivePostStubMaiGOClient()
    sender = _make_sender(client, branch_id="Amaidesu")
    ok = await sender.send_start_notice(checkout_id="chk-9", title="周末杂谈", room_id="9001")
    assert ok is True
    assert len(client.posted_signals) == 1
    checkout_id, payload = client.posted_signals[0]
    assert checkout_id == "chk-9"
    # 分支标识与装配口径一致（去空白转小写），群标识取装配期解析好的真实值
    assert payload["source_branch"] == "amaidesu"
    assert payload["target_branch"] == "maibot"
    assert payload["target_scope"] == "fans-group-123"
    assert payload["visibility"] == "group"
    assert payload["content"] == "开播啦！本场：周末杂谈，房间号：9001"
    assert payload["reply_back"] is False


async def test_send_end_notice_passes_duration_through_template() -> None:
    client = LivePostStubMaiGOClient()
    sender = _make_sender(client)
    ok = await sender.send_end_notice(checkout_id="chk-9", duration_ms=90 * 60_000)
    assert ok is True
    assert client.posted_signals[0][1]["content"] == "下播啦，本场时长约 1小时30分。感谢陪伴，下次直播见~"


async def test_send_notice_soft_rejected_when_server_says_not_live() -> None:
    """服务端软拒（ok=True 但 live=False）时返回 False 且不抛异常。"""
    client = LivePostStubMaiGOClient()
    client.post_live = False
    sender = _make_sender(client)
    ok = await sender.send_start_notice(checkout_id="chk-9", title="t", room_id="1")
    assert ok is False


async def test_send_notice_client_exception_returns_false() -> None:
    """客户端异常只记日志，返回 False 不向上抛。"""
    client = LivePostStubMaiGOClient()
    client.fail_post_signal = ConnectionError("MaiGO 离线")
    sender = _make_sender(client)
    ok = await sender.send_end_notice(checkout_id="chk-9", duration_ms=None)
    assert ok is False


# ---- 桥的事件回调时机 ----


async def _emit_started(bus: EventBus, sid: int = 11, *, kind: str = SESSION_KIND_LIVE, resumed: bool = False) -> None:
    await bus.emit(
        CoreEvents.LIVE_STARTED,
        LiveStartedPayload(
            live_session_id=sid,
            kind=kind,
            title="周末杂谈",
            platform="bilibili",
            room_id="9001",
            started_at_ms=1_000_000,
            resumed=resumed,
        ),
        source="test",
    )
    await bus.wait_until_drained()


async def _emit_ended(
    bus: EventBus,
    sid: int = 11,
    *,
    duration_ms: Optional[int] = 90 * 60_000,
    empty_discarded: bool = False,
    superseded: bool = False,
) -> None:
    await bus.emit(
        CoreEvents.LIVE_ENDED,
        LiveEndedPayload(
            live_session_id=sid,
            kind=SESSION_KIND_LIVE,
            duration_ms=duration_ms,
            empty_discarded=empty_discarded,
            superseded=superseded,
            ended_at_ms=1_090 * 60_000,
        ),
        source="test",
    )
    await bus.wait_until_drained()


async def test_bridge_sends_start_notice_after_checkout() -> None:
    client = LivePostStubMaiGOClient()
    bus = EventBus()
    sender = _make_sender(client)
    bridge = MaiGOBridge(
        event_bus=bus, client=client, heartbeat_interval_ms=60_000, retry_delays_ms=(), stream_notice=sender
    )
    bridge.setup()
    try:
        await _emit_started(bus)
        # 开播通知在签出之后发，checkout_id 取自该场签出结果
        assert len(client.checkouts) == 1
        assert len(client.posted_signals) == 1
        checkout_id, payload = client.posted_signals[0]
        assert checkout_id == "chk-101"
        assert payload["content"] == "开播啦！本场：周末杂谈，房间号：9001"
    finally:
        await bridge.stop()


async def test_bridge_skips_start_notice_for_rehearsal_resumed_and_unconfigured() -> None:
    bus = EventBus()
    client = LivePostStubMaiGOClient()

    # 彩排场：签出直接跳过（无 state），不发通知
    sender = _make_sender(client)
    bridge = MaiGOBridge(
        event_bus=bus, client=client, heartbeat_interval_ms=60_000, retry_delays_ms=(), stream_notice=sender
    )
    bridge.setup()
    try:
        await _emit_started(bus, sid=20, kind=SESSION_KIND_REHEARSAL)
        assert client.posted_signals == []

        # 断线续播：不发开播通知
        await _emit_started(bus, sid=21, resumed=True)
        assert client.posted_signals == []
    finally:
        await bridge.stop()

    # 未配置 sender：行为与现状一致，不发
    bridge2 = MaiGOBridge(event_bus=bus, client=client, heartbeat_interval_ms=60_000, retry_delays_ms=())
    bridge2.setup()
    try:
        await _emit_started(bus, sid=22)
        assert client.posted_signals == []
    finally:
        await bridge2.stop()


async def test_bridge_sends_end_notice_before_checkin_on_normal_end() -> None:
    client = LivePostStubMaiGOClient()
    bus = EventBus()
    sender = _make_sender(client)
    bridge = MaiGOBridge(
        event_bus=bus, client=client, heartbeat_interval_ms=60_000, retry_delays_ms=(), stream_notice=sender
    )
    bridge.setup()
    try:
        await _emit_started(bus)
        assert len(client.posted_signals) == 1  # 开播通知已发
        await _emit_ended(bus)
        assert len(client.posted_signals) == 2
        checkout_id, payload = client.posted_signals[1]
        assert checkout_id == "chk-101"
        assert payload["content"] == "下播啦，本场时长约 1小时30分。感谢陪伴，下次直播见~"
        # 正常结束路径的签入在下播整理流程才发生，此处不应已签入
        assert client.checkins == []
    finally:
        await bridge.stop()


async def test_bridge_skips_end_notice_for_discarded_superseded_and_unknown_session() -> None:
    bus = EventBus()
    client = LivePostStubMaiGOClient()
    sender = _make_sender(client)
    bridge = MaiGOBridge(
        event_bus=bus, client=client, heartbeat_interval_ms=60_000, retry_delays_ms=(), stream_notice=sender
    )
    bridge.setup()
    try:
        # 从未签出的场（sessions 里无 state）：回调早退，不发
        await _emit_ended(bus, sid=30)
        assert client.posted_signals == []

        # 空场次丢弃：不是真下播，不发（此时仅有开播通知这一条）
        await _emit_started(bus, sid=31)
        await _emit_ended(bus, sid=31, empty_discarded=True)
        assert len(client.posted_signals) == 1

        # 被新场顶掉：不是真下播，不发
        await _emit_started(bus, sid=32)
        await _emit_ended(bus, sid=32, superseded=True)
        assert len(client.posted_signals) == 2
    finally:
        await bridge.stop()
