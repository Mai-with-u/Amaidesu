"""留言板主题测试：解析渲染、签出/工具/SSE 三路拉取投递、贴留言与端名册留档。"""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from pathlib import Path
from typing import Any, List

from src.modules.events.event_bus import EventBus
from src.modules.events.payloads.live import LiveStartedPayload
from src.modules.maigo_sync import ReceivedItemLog
from src.modules.types.session_kind import SESSION_KIND_LIVE
from tests.modules.maigo_sync.fakes import _BOARD_RAW_MESSAGES, StubMaiGOClient
from tests.modules.maigo_sync.helpers import make_bridge


def test_parse_board_messages_tolerates_bad_rows_and_renders_lines() -> None:
    from src.modules.maigo_sync.board import parse_board_messages, render_board_messages_for_prompt

    entries = parse_board_messages(
        [
            *_BOARD_RAW_MESSAGES,
            {"id": "bad", "summary": "编号不是整数"},
            {"id": 14, "summary": ""},
            "junk",
            None,
        ]
    )
    assert [e.id for e in entries] == [12, 13]
    assert entries[0].materials[0].kind == "link" and entries[0].materials[0].url == "https://example.com/v"
    assert entries[0].materials[1].material_id == 3 and entries[0].materials[1].mime_type == "image/png"

    rendered = render_board_messages_for_prompt(entries)
    lines = rendered.splitlines()
    assert lines[0] == "- #12（来自maibot）：群里聊过粘土手工视频（附链接：视频页）（附图）对方备注：想顺带聊聊翻车经历"
    assert lines[1] == "- #13（来自bilibili_ops）：B站粉丝过千"
    assert "{" not in rendered  # 渲染结果里不出现 JSON

    # materials 缺失/非列表时不抛错
    assert parse_board_messages([{"id": 20, "summary": "无材料", "materials": "oops"}])[0].materials == []
    assert parse_board_messages("not-a-list") == []


def test_board_targets_include_self_filters_non_list_targets() -> None:
    from src.modules.maigo_sync.live_signals import board_targets_include_self

    assert board_targets_include_self("amaidesu", {"targets": ["Amaidesu", "maibot"]}) is True
    assert board_targets_include_self("amaidesu", {"targets": ["maibot"]}) is False
    assert board_targets_include_self("amaidesu", {"targets": "amaidesu"}) is False
    assert board_targets_include_self("amaidesu", {}) is False


async def test_checkout_parses_board_messages_into_extension_and_received_log(tmp_path: Path) -> None:
    now_val = 1_900_000_000_000
    bus = EventBus()
    client = StubMaiGOClient()
    client.checkout_response["board_messages"] = _BOARD_RAW_MESSAGES
    received_log = ReceivedItemLog(tmp_path / "received.jsonl")
    bridge = make_bridge(
        bus,
        client,
        branch_id="amaidesu",
        sse_enabled=False,
        received_log=received_log,
        clock_ms=lambda: now_val,
    )
    try:
        assert await bridge.lifecycle.ensure_checked_out(LiveStartedPayload(live_session_id=61, kind=SESSION_KIND_LIVE))
        extension = bridge.agent_view.render_brief_extension()
        assert "【留言板留言】" in extension
        assert "- #12（来自maibot）：群里聊过粘土手工视频" in extension
        assert "（附图）" in extension and "对方备注：想顺带聊聊翻车经历" in extension

        rows = [r for r in received_log.read_all() if r["kind"] == "board_message"]
        assert [r["message_id"] for r in rows] == [12, 13]
        assert all(r["received_via"] == "checkout" for r in rows)
        assert rows[0]["live_session_id"] == 61
        assert rows[0]["received_at_ms"] == now_val
        assert rows[0]["materials"][1]["material_id"] == 3
    finally:
        await bridge.lifecycle.stop()


async def test_board_section_survives_promise_resolve_recalc() -> None:
    """结案跨端约定重算扩展简报时，留言段不得被抹掉。"""
    bus = EventBus()
    client = StubMaiGOClient()
    client.checkout_response["board_messages"] = _BOARD_RAW_MESSAGES
    bridge = make_bridge(bus, client, branch_id="amaidesu", sse_enabled=False)
    try:
        assert await bridge.lifecycle.ensure_checked_out(LiveStartedPayload(live_session_id=62, kind=SESSION_KIND_LIVE))
        assert (await bridge.agent_view.resolve_promise_now(9))["ok"] is True  # 签出默认含 maibot 的约#9
        assert "【留言板留言】" in bridge.agent_view.render_brief_extension()
        assert "- #12（来自maibot）" in bridge.agent_view.render_brief_extension()
    finally:
        await bridge.lifecycle.stop()


async def test_check_cross_branch_messages_returns_and_logs_board_messages(tmp_path: Path) -> None:
    now_val = 1_910_000_000_000
    bus = EventBus()
    client = StubMaiGOClient()
    client.context_response = {"live_context": "群里刚聊了新建筑计划", "board_messages": _BOARD_RAW_MESSAGES}
    received_log = ReceivedItemLog(tmp_path / "received.jsonl")
    bridge = make_bridge(
        bus,
        client,
        branch_id="amaidesu",
        sse_enabled=False,
        received_log=received_log,
        clock_ms=lambda: now_val,
    )
    try:
        assert await bridge.lifecycle.ensure_checked_out(LiveStartedPayload(live_session_id=63, kind=SESSION_KIND_LIVE))
        res = await bridge.agent_view.check_cross_branch_messages()
        assert res["ok"] is True
        assert [m["id"] for m in res["board_messages"]] == [12, 13]
        assert res["board_messages"][0]["materials"][0]["kind"] == "link"
        # 这里只看动态与留言；话题有自己的下发途径，不随这次查看重复拉取
        assert client.context_requests == [{"branch_id": "amaidesu", "include_topics": False}]

        rows = [r for r in received_log.read_all() if r["kind"] == "board_message"]
        assert [r["message_id"] for r in rows] == [12, 13]
        assert all(r["received_via"] == "check_tool" for r in rows)
    finally:
        await bridge.lifecycle.stop()


async def test_sse_board_message_pulls_and_delivers(tmp_path: Path) -> None:
    now_val = 1_920_000_000_000
    bus = EventBus()
    client = StubMaiGOClient()
    client.context_response = {"live_context": "", "board_messages": _BOARD_RAW_MESSAGES}
    received_log = ReceivedItemLog(tmp_path / "received.jsonl")
    bridge = make_bridge(
        bus,
        client,
        branch_id="amaidesu",
        sse_enabled=True,
        received_log=received_log,
        clock_ms=lambda: now_val,
    )
    delivered = asyncio.Event()
    got: List[Any] = []

    async def _handler(entries: List[Any]) -> bool:
        got.extend(entries)
        delivered.set()
        return True

    bridge.lifecycle.bind_board_message_handler(_handler)
    client.notification_frames = [
        ("board_message", {"message_id": 12, "source_branch": "maibot", "targets": ["amaidesu"], "ts_ms": 1})
    ]
    try:
        assert await bridge.lifecycle.ensure_checked_out(LiveStartedPayload(live_session_id=64, kind=SESSION_KIND_LIVE))
        await asyncio.wait_for(delivered.wait(), timeout=2.0)
        assert [e.id for e in got] == [12, 13]

        rows = [r for r in received_log.read_all() if r["kind"] == "board_message"]
        assert rows and all(r["received_via"] == "live" for r in rows)
    finally:
        await bridge.lifecycle.stop()


async def test_board_roster_refresh_filters_self_and_tolerates_failure() -> None:
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = make_bridge(bus, client, branch_id="amaidesu", sse_enabled=False)
    try:
        assert bridge.agent_view.board_roster() == []

        client.branches_response = {
            "known_branches": [
                {"branch_id": "amaidesu", "label": "直播端"},
                {"branch_id": "maibot", "label": "副屏记忆端"},
                {"branch_id": "", "label": "无名端"},
                "junk",
            ]
        }
        await bridge.agent_view.refresh_branch_roster()
        assert bridge.agent_view.board_roster() == [("maibot", "副屏记忆端")]

        client.fail_list_branches_error = RuntimeError("MaiGO 离线")
        await bridge.agent_view.refresh_branch_roster()
        assert bridge.agent_view.board_roster() == [("maibot", "副屏记忆端")]  # 失败保留上次名册
    finally:
        await bridge.lifecycle.stop()


def test_received_board_messages_log_records_three_vias(tmp_path: Path) -> None:
    from src.modules.maigo_sync.board import parse_board_messages

    messages = [asdict(entry) for entry in parse_board_messages(_BOARD_RAW_MESSAGES)]
    log = ReceivedItemLog(tmp_path / "received.jsonl")
    log.append_board_messages(live_session_id=1, messages=messages, received_via="checkout", received_at_ms=100)
    log.append_board_messages(live_session_id=1, messages=messages[:1], received_via="live", received_at_ms=200)
    log.append_board_messages(live_session_id=1, messages=messages[:1], received_via="check_tool", received_at_ms=300)

    records = log.read_all()
    assert len(records) == 4
    assert [r["received_via"] for r in records] == ["checkout", "checkout", "live", "check_tool"]
    assert records[0]["message_id"] == 12 and records[0]["source_branch"] == "maibot"
    assert records[0]["reaction"] == "想顺带聊聊翻车经历"
    assert records[0]["materials"][1]["material_id"] == 3
    assert records[-1]["received_at_ms"] == 300
