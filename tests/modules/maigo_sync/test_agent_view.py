"""MaiGO 播中视图测试：跨端简报渲染、约定结案、心跳身体负荷与话头卡、会话回执。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.game import GamePayload
from src.modules.events.payloads.live import LiveStartedPayload
from src.modules.events.payloads.tasks import TaskChangedPayload
from src.modules.events.payloads.utterance import (
    UtteranceDroppedPayload,
    UtteranceFinishedPayload,
    UtteranceStartedPayload,
)
from src.modules.maigo_sync import HttpMaiGOClient, MaiGORejected
from src.modules.maigo_sync.brief_format import format_brief_extension
from src.modules.maigo_sync.checkin_payload import CachedPromiseEntry
from src.modules.types.session_kind import SESSION_KIND_LIVE
from tests.modules.maigo_sync.fakes import StubMaiGOClient
from tests.modules.maigo_sync.helpers import make_bridge


def test_format_brief_extension_rewrites_promise_tags_and_deduplicates_self_branch_echoes() -> None:
    """跨端简报改写 `[约#N]` 为 `[跨端约#N]`、滤除本端回流约定并去重，同时保留真正异端约定且不误伤日常数字。"""
    stable_brief = (
        "# 今日动态\n"
        "- 下午逛了约 5 分钟社区，提到约#88 的闲聊话题。\n\n"
        "【跨端还惦记的约定】\n"
        "- [约#15] 整理树场苗槽\n"
        "- [约#16] 砌菜地墙（来自amaidesu）\n"
        "- [约#32] 周末在群里发新歌单（来自maibot）\n"
    )
    open_promises = [
        CachedPromiseEntry(anchor_id=15, content="整理树场苗槽", status="open", source_branch="amaidesu"),
        CachedPromiseEntry(anchor_id=16, content="砌菜地墙", status="open", source_branch="amaidesu"),
        CachedPromiseEntry(anchor_id=32, content="周末在群里发新歌单", status="open", source_branch="maibot"),
        CachedPromiseEntry(anchor_id=41, content="下周和群友联机挖矿", status="open", source_branch="maibot"),
    ]

    rendered = format_brief_extension(
        stable_brief=stable_brief,
        open_promises=open_promises,
        save_brief="存档备注提到 [约#91] 待跟进",
        current_branch_id="amaidesu",
    )

    # 绝不残留裸 `[约#N]` 或 `约#N`，且日常“约 5 分钟”原样保留
    assert "[约#" not in rendered
    assert "约#15" not in rendered and "约#16" not in rendered
    assert "约 5 分钟" in rendered
    assert "跨端约#88" in rendered
    assert "[跨端约#32] 周末在群里发新歌单（来自maibot）" in rendered
    assert "[跨端约#91]" in rendered
    # 本端同步回流的 amaidesu 约定在两段均被剔除
    assert "整理树场苗槽" not in rendered
    assert "砌菜地墙" not in rendered
    # 已在 stable_brief 出现的异端约#32 不在【跨端还惦记的公开约定】里重复出现，仅补挂未出现过的约#41
    assert rendered.count("周末在群里发新歌单") == 1
    assert "【跨端还惦记的公开约定】" in rendered
    assert "- 跨端约#41（来自maibot）：下周和群友联机挖矿" in rendered

    # 若【跨端还惦记的约定】下全部条目均为本端回流，空分段标题也一并清理
    only_self = format_brief_extension(
        stable_brief="# 今日动态\n- 逛了一圈。\n\n【跨端还惦记的约定】\n- [约#15] 整理树场苗槽\n",
        open_promises=[
            CachedPromiseEntry(anchor_id=15, content="整理树场苗槽", status="open", source_branch="amaidesu")
        ],
        save_brief="",
        current_branch_id="amaidesu",
    )
    assert only_self == "# 今日动态\n- 逛了一圈。"

    # 本端有“修建新木屋”时，明确标注异端来源或编号属已知异端的同词约定绝不因模糊子串被误删
    overlapping_other = format_brief_extension(
        stable_brief=(
            "【跨端还惦记的约定】\n"
            "- [约#15] 修建新木屋\n"
            "- [约#32] 周末群里发修建新木屋的截图（来自maibot）\n"
            "- [约#33] 分享修建新木屋设计草图\n"
        ),
        open_promises=[
            CachedPromiseEntry(anchor_id=15, content="修建新木屋", status="open", source_branch="amaidesu"),
            CachedPromiseEntry(
                anchor_id=32, content="周末群里发修建新木屋的截图", status="open", source_branch="maibot"
            ),
            CachedPromiseEntry(anchor_id=33, content="分享修建新木屋设计草图", status="open", source_branch="maibot"),
        ],
        save_brief="",
        current_branch_id="amaidesu",
    )
    assert "[跨端约#15]" not in overlapping_other
    assert "[跨端约#32] 周末群里发修建新木屋的截图（来自maibot）" in overlapping_other
    assert "[跨端约#33] 分享修建新木屋设计草图" in overlapping_other
    assert "【跨端还惦记的公开约定】" not in overlapping_other


def test_format_brief_extension_appends_source_group_note_only_when_present() -> None:
    """约定带来源群时在分支标注后追加群标注；来源群为空（旧服务端/非群聊来源）保持原样不显示。"""
    rendered = format_brief_extension(
        stable_brief="",
        open_promises=[
            CachedPromiseEntry(
                anchor_id=51,
                content="开播后给群友发翻新完成的截图",
                status="open",
                source_branch="maibot",
                source_group="某开发群",
            ),
            CachedPromiseEntry(
                anchor_id=52,
                content="下次直播示范新皮肤",
                status="open",
                source_branch="amaidesu",
            ),
            CachedPromiseEntry(
                anchor_id=53,
                content="周末在群里发新歌单",
                status="open",
                source_branch="maibot",
                source_group="",
            ),
        ],
        save_brief="",
        current_branch_id="amaidesu",
    )
    assert "- 跨端约#51（来自maibot，群「某开发群」）：开播后给群友发翻新完成的截图" in rendered
    # 不来自群聊或来源群为空的条目不显示群标注，分支标注原样保留
    assert "- 跨端约#53（来自maibot）：周末在群里发新歌单" in rendered
    assert "跨端约#52" not in rendered  # 本端（amaidesu）条目照旧被回流过滤剔除


async def test_checkout_keeps_source_group_and_tolerates_missing_field(tmp_path: Path) -> None:
    """签出响应解析来源群字段；服务端未升级未返回该字段时缓存为空串且注入文本不显示群标注。"""
    bus = EventBus()
    client = StubMaiGOClient(
        checkout_response={
            "checkout_id": "chk-src-group",
            "brief_etag": "etag-src",
            "stable_brief": "",
            "live_context": "",
            "open_promises": [
                {
                    "id": 61,
                    "content": "开播后给群友发翻新完成的截图",
                    "status": "open",
                    "source_branch": "maibot",
                    "source_group": "某开发群",
                },
                # 服务端未升级时没有 source_group 字段，解析不得报错
                {"id": 62, "content": "周末在群里发新歌单", "status": "open", "source_branch": "maibot"},
            ],
            "topic_cards": [],
            "person_directory": [],
            "save_brief": "",
        }
    )
    bridge = make_bridge(bus, client, sse_enabled=False)
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=401, kind=SESSION_KIND_LIVE)
        )
        with_group = bridge.agent_view.get_open_promise(61)
        assert with_group is not None and with_group.source_group == "某开发群"
        without_group = bridge.agent_view.get_open_promise(62)
        assert without_group is not None and without_group.source_group == ""

        ext = bridge.agent_view.render_brief_extension()
        assert "（来自maibot，群「某开发群」）" in ext
        assert "（来自maibot）：" in ext
        assert "群「" in ext and ext.count("群「") == 1
    finally:
        await bridge.lifecycle.stop()


async def test_internal_topic_card_not_injected_and_not_marked_consumed() -> None:
    """签出载荷里 internal=true 的运营内部话题卡不注入主播话题匣，也不标记已用（跨端侧仍可正常消费）。"""
    bus = EventBus()
    client = StubMaiGOClient(
        checkout_response={
            "checkout_id": "chk-internal-1",
            "brief_etag": "etag-internal",
            "stable_brief": "",
            "live_context": "",
            "open_promises": [],
            "topic_cards": [
                {
                    "id": 31,
                    "title": "运营内部话题安排",
                    "summary": "仅运营侧可见，主播不该抽到。",
                    "reaction": "",
                    "source_branch": "bilibili_ops",
                    "transition_hint": "",
                    "internal": True,
                },
                {
                    "id": 32,
                    "title": "群里聊到的墙体翻新进度",
                    "summary": "群友分享翻新照片。",
                    "reaction": "",
                    "source_branch": "maibot",
                    "transition_hint": "",
                },
            ],
            "person_directory": [],
            "save_brief": "",
        }
    )
    bridge = make_bridge(bus, client, sse_enabled=False)
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=411, kind=SESSION_KIND_LIVE)
        )
        # 内部卡不注入；同场普通卡照常注入，跳过是按 internal 标记选择性的
        assert [c.id for c in bridge.agent_view.virtual_cards()] == [-32]

        # 未置已用：播中心跳回传的已用话头编号不含内部卡编号
        assert await bridge.agent_view.flush_heartbeat() is True
        assert client.heartbeats[-1][1]["consumed_seed_ids"] == []
    finally:
        await bridge.lifecycle.stop()


@pytest.mark.parametrize(
    "internal_kw",
    [
        pytest.param({}, id="internal-key-missing-old-server"),
        pytest.param({"internal": False}, id="internal-false-explicit"),
    ],
)
async def test_topic_card_without_internal_true_injects_normally(internal_kw: Dict[str, Any]) -> None:
    """internal 键缺失（旧服务端载荷）或显式 false 的话头卡按未标记解析，照常注入主播话题匣。"""
    bus = EventBus()
    client = StubMaiGOClient(
        checkout_response={
            "checkout_id": "chk-internal-plain",
            "brief_etag": "etag-internal-plain",
            "stable_brief": "",
            "live_context": "",
            "open_promises": [],
            "topic_cards": [
                {
                    "id": 41,
                    "title": "群里聊到的墙体翻新进度",
                    "summary": "群友分享翻新照片。",
                    "reaction": "",
                    "source_branch": "maibot",
                    "transition_hint": "",
                    **internal_kw,
                }
            ],
            "person_directory": [],
            "save_brief": "",
        }
    )
    bridge = make_bridge(bus, client, sse_enabled=False)
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=412, kind=SESSION_KIND_LIVE)
        )
        cards = bridge.agent_view.virtual_cards()
        assert [c.id for c in cards] == [-41]
        assert cards[0].title == "[群里刚在聊] 群里聊到的墙体翻新进度"
    finally:
        await bridge.lifecycle.stop()


async def test_resolve_promise_http_immediate_and_offline_fallback(tmp_path: Path) -> None:
    """HttpMaiGOClient.resolve_promise 直连端点正确；Bridge 在线即同步摘除简报，离线转下播兜底。"""
    seen_requests: List[Tuple[str, Dict[str, Any]]] = []

    async def _handle_resolve(request: web.Request) -> web.Response:
        body = await request.json()
        seen_requests.append((request.match_info["anchor_id"], dict(body)))
        return web.json_response(
            {"ok": True, "anchor_id": int(request.match_info["anchor_id"]), "status": body["status"]}
        )

    app = web.Application()
    app.router.add_post("/api/v1/promises/{anchor_id}/resolve", _handle_resolve)
    async with TestServer(app) as server:
        http_client = HttpMaiGOClient(base_url=str(server.make_url("")), token="t")
        try:
            resp = await http_client.resolve_promise(82, status="closed", note="水桶已交付", branch_id="amaidesu")
            assert resp["ok"] is True
            assert seen_requests == [("82", {"status": "closed", "note": "水桶已交付", "branch_id": "amaidesu"})]
        finally:
            await http_client.close()

    # Bridge：覆盖 embedded 于 stable_brief 与仅在 open_promises 两种场景的即时摘除 + 离线转兜底
    bus = EventBus()
    client = StubMaiGOClient(
        checkout_response={
            "checkout_id": "chk-res-1",
            "brief_etag": "etag-1",
            "stable_brief": "## 还记挂的事\n- [约#82] 下次回营拿水桶（来自maibot）\n- [约#83] 周末去海边玩（来自maibot）",
            "live_context": "",
            "open_promises": [
                {"id": 82, "content": "下次回营拿水桶", "status": "open", "source_branch": "maibot", "save_id": "s1"},
                {"id": 83, "content": "周末去海边玩", "status": "open", "source_branch": "maibot", "save_id": "s1"},
                {"id": 84, "content": "帮群友测试红沙线", "status": "open", "source_branch": "maibot", "save_id": "s1"},
            ],
            "topic_cards": [],
            "person_directory": [],
            "save_brief": "",
        }
    )
    bridge = make_bridge(bus, client, sse_enabled=False)
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=301, kind=SESSION_KIND_LIVE)
        )
        ext_before = bridge.agent_view.render_brief_extension()
        assert "跨端约#82" in ext_before and "跨端约#84" in ext_before

        # 1) 在线即时结案：HTTP 调用成功，且从扩展简报立即摘除
        r1 = await bridge.agent_view.resolve_promise_now(82, status="closed", note="已放回箱子")
        assert r1["ok"] is True and r1["synced_now"] is True and r1["queued_for_checkin"] is False
        assert bridge.agent_view.get_open_promise(82) is None
        assert "跨端约#82" not in bridge.agent_view.render_brief_extension()
        assert "跨端约#83" in bridge.agent_view.render_brief_extension()

        # 2) 服务端暂时断连时降级兜底：记入下播签入待推列表并同样立即摘除简报
        client.fail_resolve_error = ConnectionError("temporary offline")
        r2 = await bridge.agent_view.resolve_promise_now(84, status="void", note="条件已失效")
        assert r2["ok"] is True and r2["synced_now"] is False and r2["queued_for_checkin"] is True
        assert "跨端约#84" not in bridge.agent_view.render_brief_extension()

        # 4xx 拒收绝不静默伪造成功
        client.fail_resolve_error = MaiGORejected("HTTP 404: not found")
        r3 = await bridge.agent_view.resolve_promise_now(83, status="closed", note="试试")
        assert r3["ok"] is False and bridge.agent_view.get_open_promise(83) is not None
    finally:
        await bridge.lifecycle.stop()


async def test_embodied_load_tracking_through_utterance_and_game_task_events() -> None:
    """验证发声生命周期、游戏操作委派任务与 45 秒陈旧清理精确驱动心跳身体负荷字段。"""
    now_val = 1_940_000_000_000
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = make_bridge(bus, client, sse_enabled=False, clock_ms=lambda: now_val)
    bridge.lifecycle.setup()
    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=71, kind=SESSION_KIND_LIVE, title="建筑直播", started_at_ms=now_val),
            source="test",
        )
        await bus.wait_until_drained()

        # 发声开始且跨过节流窗口：speaking=True, hands_busy=False, attention_load=medium
        now_val += 6_000
        await bus.emit(
            CoreEvents.TTS_UTTERANCE_STARTED,
            UtteranceStartedPayload(utterance_id="utt-1", speech_text="大家好呀", engine="edge"),
            source="tts",
        )
        await bus.wait_until_drained()
        act1 = client.heartbeats[-1][1]["live_activity"]
        assert act1["speaking"] is True
        assert act1["hands_busy"] is False
        assert act1["attention_load"] == "medium"

        # 工具型后台任务不得误判为占用游戏双手；仅 source="agent" 的游戏任务置 hands_busy=True, attention_load=high
        now_val += 6_000
        await bus.emit(
            CoreEvents.TASK_CHANGED,
            TaskChangedPayload(
                task_id="prov-1", status="running", initiator="streamer", executor="web", source="provider"
            ),
            source="tasks",
        )
        await bus.emit(
            CoreEvents.TASK_CHANGED,
            TaskChangedPayload(
                task_id="game-1", status="running", initiator="streamer", executor="minecraft", source="agent"
            ),
            source="tasks",
        )
        await bus.wait_until_drained()
        act2 = client.heartbeats[-1][1]["live_activity"]
        assert act2["speaking"] is True
        assert act2["hands_busy"] is True
        assert act2["attention_load"] == "high"

        # 正常结束或队列丢弃清空说话态；同刻连续状态跳变先防抖仅发 1 次心跳，跨过节流或下次心跳后两侧均解除
        now_val += 6_000
        count_before_end = len(client.heartbeats)
        await bus.emit(
            CoreEvents.TTS_UTTERANCE_FINISHED,
            UtteranceFinishedPayload(utterance_id="utt-1", engine="edge", duration_ms=2_000),
            source="tts",
        )
        await bus.emit(
            CoreEvents.TASK_CHANGED,
            TaskChangedPayload(
                task_id="game-1", status="succeeded", initiator="streamer", executor="minecraft", source="agent"
            ),
            source="tasks",
        )
        await bus.wait_until_drained()
        assert len(client.heartbeats) == count_before_end + 1
        now_val += 6_000
        assert await bridge.agent_view.flush_heartbeat() is True
        act3 = client.heartbeats[-1][1]["live_activity"]
        assert act3["speaking"] is False
        assert act3["hands_busy"] is False
        assert act3["last_speech_end_ms"] == now_val - 6_000

        # 若新一轮发声异常丢失结束事件，经过 45 秒清理阈值且超过 8 秒余韵窗后自动回归低负荷
        now_val += 10_000
        await bus.emit(
            CoreEvents.TTS_UTTERANCE_STARTED,
            UtteranceStartedPayload(utterance_id="utt-orphan", speech_text="意外中断", engine="edge"),
            source="tts",
        )
        await bus.wait_until_drained()
        assert client.heartbeats[-1][1]["live_activity"]["speaking"] is True

        now_val += 46_000
        assert await bridge.agent_view.flush_heartbeat() is True
        act4 = client.heartbeats[-1][1]["live_activity"]
        assert act4["speaking"] is False
        assert act4["attention_load"] == "low"

        # 队列丢弃同样解除说话态
        now_val += 6_000
        await bus.emit(
            CoreEvents.TTS_UTTERANCE_STARTED,
            UtteranceStartedPayload(utterance_id="utt-drop", speech_text="被插断", engine="edge"),
            source="tts",
        )
        await bus.wait_until_drained()
        now_val += 6_000
        await bus.emit(
            CoreEvents.TTS_UTTERANCE_DROPPED,
            UtteranceDroppedPayload(utterance_id="utt-drop", reason="segment_interrupted"),
            source="tts",
        )
        await bus.wait_until_drained()
        assert client.heartbeats[-1][1]["live_activity"]["speaking"] is False
    finally:
        await bridge.lifecycle.stop()


async def test_heartbeat_hotplugs_group_topics_into_virtual_cards() -> None:
    """验证播中心跳增量带回群聊公共热议话题后，话题匣冷场立即可抽且选用后不重复拉取。"""
    now_val = 1_941_000_000_000
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = make_bridge(bus, client, sse_enabled=False, clock_ms=lambda: now_val)
    bridge.lifecycle.setup()
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=72, kind=SESSION_KIND_LIVE, title="夜间聊天", started_at_ms=now_val)
        )
        initial_ids = [c.id for c in bridge.agent_view.virtual_cards()]
        assert initial_ids == [-21]

        # 播中 QQ 群聊热议生成一条公共见闻（编号大于开播时最大编号 21）
        client.fresh_topics = [
            {
                "id": 35,
                "title": "群里刚聊的开源端侧模型",
                "summary": "群里大家刚在讨论端侧量化速度表现。",
                "reaction": "",
                "source_branch": "maibot",
                "transition_hint": "",
            }
        ]
        assert await bridge.agent_view.flush_heartbeat() is True
        hb_req = client.heartbeats[-1][1]
        assert hb_req["include_fresh_topics"] is True
        assert hb_req["last_topic_id"] == 21

        cards = {c.id: c for c in bridge.agent_view.virtual_cards()}
        assert -35 in cards
        assert cards[-35].title == "[群里刚在聊] 群里刚聊的开源端侧模型"

        # 选用该虚拟卡后，再次心跳推进游标且不重复插卡
        bridge.agent_view.mark_card_used(-35)
        assert await bridge.agent_view.flush_heartbeat() is True
        hb_req2 = client.heartbeats[-1][1]
        assert hb_req2["consumed_seed_ids"] == [35]
        assert hb_req2["last_topic_id"] == 35
        assert -35 not in [c.id for c in bridge.agent_view.virtual_cards()]
    finally:
        await bridge.lifecycle.stop()


async def test_game_progress_skips_failure_milestone_and_undelivered_escalation_reports() -> None:
    """失败转发的 milestone 与 undelivered/escalation 报告不写入副屏动态高亮也不触发即时心跳。"""
    now_val = 1_942_000_000_000
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = make_bridge(bus, client, sse_enabled=False, clock_ms=lambda: now_val)
    bridge.lifecycle.setup()
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=91, kind=SESSION_KIND_LIVE, title="夜间探险", started_at_ms=now_val)
        )
        hb_before = len(client.heartbeats)

        # 失败转发的 milestone 与非交付终态 report 一律跳过
        await bus.emit(
            CoreEvents.GAME_MILESTONE,
            GamePayload(game="minecraft", event_type="milestone", message="采集橡木原木未完成", is_failure=True),
            source="minecraft",
        )
        await bus.emit(
            CoreEvents.GAME_REPORT,
            GamePayload(
                game="minecraft",
                event_type="report",
                report_kind="undelivered",
                message="停手了但包里没见到铜锭",
            ),
            source="minecraft",
        )
        await bus.emit(
            CoreEvents.GAME_REPORT,
            GamePayload(
                game="minecraft",
                event_type="report",
                report_kind="escalation",
                message="背包已满需要主播决定扔哪格",
            ),
            source="minecraft",
        )
        await bus.wait_until_drained()
        assert len(client.heartbeats) == hb_before

        assert await bridge.agent_view.flush_heartbeat() is True
        act = client.heartbeats[-1][1]["live_activity"]
        assert act["recent_highlights"] == []
        assert act["current_activity"] == ""

        # 正常的正面 milestone 与 delivery report 仍照常写入并推进 current_activity
        now_val += 10_000
        await bus.emit(
            CoreEvents.GAME_MILESTONE,
            GamePayload(game="minecraft", event_type="milestone", message="挖到 3 颗钻石"),
            source="minecraft",
        )
        await bus.wait_until_drained()
        now_val += 10_000
        await bus.emit(
            CoreEvents.GAME_REPORT,
            GamePayload(
                game="minecraft",
                event_type="report",
                report_kind="delivery",
                message="铁矿已经放进熔炉箱",
            ),
            source="minecraft",
        )
        await bus.wait_until_drained()
        act_ok = client.heartbeats[-1][1]["live_activity"]
        assert act_ok["recent_highlights"] == ["挖到 3 颗钻石", "铁矿已经放进熔炉箱"]
        assert act_ok["current_activity"] == "铁矿已经放进熔炉箱"
    finally:
        await bridge.lifecycle.stop()


async def test_session_receipts_record_post_update_board_and_reset_on_new_checkout() -> None:
    """post_to_group/update_live_signal/post_board_message 成功后写入本场回执，下次签出清空。"""
    now_val = 1_943_000_000_000
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = make_bridge(bus, client, sse_enabled=False, clock_ms=lambda: now_val)
    bridge.lifecycle.setup()
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=92, kind=SESSION_KIND_LIVE, title="建筑直播", started_at_ms=now_val)
        )
        long_post = "今天准备把仓库东侧墙体全部翻修一遍，" + "测试补充文本" * 16 + "并且顺便留个尾巴关键字"
        res_post = await bridge.agent_view.post_to_group(content=long_post)
        assert res_post["ok"] is True

        res_note = await bridge.agent_view.update_live_signal(12, status="done", result="合金锭已放进工坊箱")
        assert res_note["ok"] is True

        res_board = await bridge.agent_view.post_board_message(content="今晚把东门墙修好了", targets=["maibot"])
        assert res_board["ok"] is True

        receipts = bridge.agent_view.session_receipts()
        joined = "\n".join(receipts)
        assert "并且顺便留个尾巴关键字" in joined
        assert "便条 #12 已更新为 done" in joined
        assert "合金锭已放进工坊箱" in joined
        assert "已贴到留言板并提及 maibot：今晚把东门墙修好了" in joined

        # 结束本场并开始新场签出时，上一场的回执清空不串场
        await bridge.lifecycle.stop()
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(
                live_session_id=93, kind=SESSION_KIND_LIVE, title="下一场", started_at_ms=now_val + 60_000
            )
        )
        assert bridge.agent_view.session_receipts() == []
    finally:
        await bridge.lifecycle.stop()
