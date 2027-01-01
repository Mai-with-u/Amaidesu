"""MaiGO 工具 provider 测试：播中信令收发、工具分发路由、发群频道别名与防刷屏。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.live import LiveStartedPayload
from src.modules.maigo_sync import MaiGOToolProvider, ReceivedItemLog
from src.modules.maigo_sync.config_schema import GroupChannelConfig
from src.modules.tools.models import ToolInvocation
from src.modules.tools.registry import ToolRegistry
from src.modules.types.session_kind import SESSION_KIND_LIVE
from tests.modules.maigo_sync.fakes import StubMaiGOClient
from tests.modules.maigo_sync.helpers import make_bridge


@pytest.mark.asyncio
async def test_realtime_signals_live_activity_and_maigo_tool_provider() -> None:
    """验证播中实时信令收发、游戏里程碑近况同步与工具清单动态可见名单。"""
    from src.modules.events.payloads.game import GamePayload
    from src.modules.maigo_sync import LiveSignalEntry, MaiGOToolProvider
    from src.modules.tools.models import ToolInvocation

    now_val = 1_800_100_000_000
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = make_bridge(
        bus,
        client,
        branch_id="amaidesu",
        sse_enabled=False,
        clock_ms=lambda: now_val,
    )
    bridge.lifecycle.setup()

    received: List[LiveSignalEntry] = []

    async def _handler(entry: LiveSignalEntry) -> bool:
        received.append(entry)
        return True

    bridge.lifecycle.bind_signal_handler(_handler)

    try:
        started = LiveStartedPayload(
            live_session_id=88,
            kind=SESSION_KIND_LIVE,
            title="工坊实况",
            platform="bilibili",
            room_id="9001",
            started_at_ms=now_val,
        )
        assert await bridge.lifecycle.ensure_checked_out(started, save_id="save-demo-1") is True

        # 1. 收到副屏托付：通过心跳增量拉回、触发回调、去重并回写 delivered
        client.pending_signals = [
            {
                "id": 12,
                "kind": "action",
                "requester": "群友乙",
                "content": "往营地仓储终端放一桶水",
                "status": "pending",
                "reply_back": True,
                "created_at_ms": now_val + 1_000,
            }
        ]
        assert await bridge.agent_view.flush_heartbeat() is True
        assert len(received) == 1
        assert received[0].id == 12 and received[0].requester == "群友乙"
        assert client.signal_patches[-1] == ("chk-101", 12, {"status": "delivered"})

        # 再次心跳带上游标 last_signal_id=12，不重复投递
        assert await bridge.agent_view.flush_heartbeat() is True
        assert len(received) == 1
        assert client.heartbeats[-1][1]["last_signal_id"] == 12

        # 2. 游戏里程碑事件自动写入 live_activity 并在节流窗口满足时触发心跳上报
        now_val += 10_000
        await bus.emit(
            CoreEvents.GAME_MILESTONE,
            GamePayload(
                live_session_id=88,
                game="minecraft",
                event_type="milestone",
                message="已经把一桶水存进营地仓储终端",
            ),
            source="minecraft",
        )
        await bus.wait_until_drained()
        last_hb = client.heartbeats[-1][1]
        assert "live_activity" in last_hb
        assert "已经把一桶水存进营地仓储终端" in last_hb["live_activity"]["recent_highlights"]

        # 3. MaiGOToolProvider 动态跟随当前主控 Agent，并打通结单、主动发群与查看副屏动态
        current_lead: List[Optional[str]] = [None]
        provider = MaiGOToolProvider(bridge.agent_view, lead_agent_provider=lambda: current_lead[0])
        specs_streamer = list(provider.list_tools())
        assert {s.full_name for s in specs_streamer} == {
            "maigo_update_note",
            "maigo_post_to_group",
            "maigo_check_messages",
            "maigo_post_board_message",
        }
        assert all(s.visible_to == ["streamer"] for s in specs_streamer)

        current_lead[0] = "minecraft"
        specs_game = list(provider.list_tools())
        assert all(s.visible_to == ["streamer", "minecraft"] for s in specs_game)
        assert "maigo_update_note" in provider.guide_for("minecraft")

        # 调用 maigo_update_note 结单
        upd_res = await provider.invoke(
            ToolInvocation(
                tool_name="update_note",
                arguments={"signal_id": 12, "status": "done", "result": "水放进终端啦"},
            )
        )
        assert upd_res.success is True
        assert client.signal_patches[-1] == ("chk-101", 12, {"status": "done", "reply_note": "水放进终端啦"})
        assert bridge.agent_view.open_live_signals() == []

        # 调用 maigo_post_to_group 主动向副屏群聊说话：未登记频道名录时不该暴露 group 参数，发往默认主互通群
        post_spec = next(s for s in specs_game if s.name == "post_to_group")
        assert "group" not in post_spec.parameters_schema["properties"]
        post_res = await provider.invoke(
            ToolInvocation(
                tool_name="post_to_group",
                arguments={"content": "做出第一块合金锭啦！"},
            )
        )
        assert post_res.success is True
        assert client.posted_signals[-1][1]["direction"] == "from_live"
        assert client.posted_signals[-1][1]["target_scope"] == ""

        # 调用 maigo_check_messages 查看副屏动态
        chk_res = await provider.invoke(ToolInvocation(tool_name="check_messages", arguments={}))
        assert chk_res.success is True
        assert "新建筑计划" in chk_res.content
    finally:
        await bridge.lifecycle.stop()


async def test_photo_buffer_ttl_dedup_upload_and_idea_signal_isolation() -> None:
    """干净截图池去重/过期/带图发群与结单，以及 kind=idea 不进入未办便条义务清单。"""
    from src.modules.maigo_sync import LiveSignalEntry, MaiGOToolProvider, SharedPhotoBuffer
    from src.modules.tools.models import ToolInvocation

    now_val = 2_000_000_000_000
    jpeg_bytes = b"\xff\xd8\xff\xe0" + b"fake-jpeg-payload" * 8
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"fake-png-payload" * 8

    buf = SharedPhotoBuffer(max_items=2, ttl_ms=300_000, clock_ms=lambda: now_val)
    # 非图片字节直接拒收
    assert buf.stash(b"not-an-image") is None
    pid1 = buf.stash(jpeg_bytes, summary="新灯塔全景", saved_path="/tmp/photo-1.jpg")
    assert pid1 == "photo_1"
    # 同路径再次入池直接复用原编号，防多路回调重复占槽
    assert buf.stash(jpeg_bytes, summary="新灯塔全景", saved_path="/tmp/photo-1.jpg") == "photo_1"
    pid2 = buf.stash(png_bytes, summary="仓库箱子界面", saved_path="/tmp/photo-2.png")
    assert pid2 == "photo_2"

    class _PhotoClient(StubMaiGOClient):
        def __init__(self) -> None:
            super().__init__()
            self.uploaded: List[bytes] = []

        async def upload_media(
            self,
            image_bytes: bytes,
            *,
            timeout_ms: Optional[int] = None,
        ) -> Dict[str, Any]:
            del timeout_ms
            self.uploaded.append(image_bytes)
            return {"ok": True, "media_id": f"200000000000{len(self.uploaded)}-abcdef123456.jpg"}

    bus = EventBus()
    client = _PhotoClient()
    bridge = make_bridge(
        bus,
        client,
        sse_enabled=False,
        clock_ms=lambda: now_val,
        photo_buffer=buf,
    )
    delivered: List[LiveSignalEntry] = []

    async def _handler(sig: LiveSignalEntry) -> bool:
        delivered.append(sig)
        return True

    bridge.lifecycle.bind_signal_handler(_handler)
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=202, kind=SESSION_KIND_LIVE)
        )
        # 开播签出会清空上一场遗留截图，重新放入本场刚拍的两张干净截图
        assert buf.get("photo_1") is None
        pid_post = buf.stash(jpeg_bytes, summary="飞艇外景", saved_path="/tmp/live-1.jpg")
        pid_done = buf.stash(png_bytes, summary="水桶放好", saved_path="/tmp/live-2.png")
        assert pid_post is not None and pid_done is not None

        # 收到一条群友轻想法（kind=idea）与一条亲口答应事项（kind=action）
        client.pending_signals = [
            {
                "id": 31,
                "kind": "idea",
                "requester": "群友丙",
                "content": "要不顺便把屋顶换成铜块",
                "status": "pending",
                "reply_back": False,
                "created_at_ms": now_val,
            },
            {
                "id": 32,
                "source_scope": "group:demo",
                "kind": "action",
                "requester": "群友丁",
                "content": "把铁锭放进二号箱",
                "status": "pending",
                "reply_back": True,
                "created_at_ms": now_val + 1,
            },
        ]
        assert await bridge.agent_view.pull_pending_signals() == 2
        assert [s.kind for s in delivered] == ["idea", "action"]
        # idea 绝不进入本场必须履约结案的 open_live_signals 清单，只留 action
        assert [s.id for s in bridge.agent_view.open_live_signals()] == [32]

        provider = MaiGOToolProvider(bridge.agent_view, lead_agent_provider=lambda: "minecraft")
        pending = await provider.invoke(
            ToolInvocation(tool_name="post_to_group", arguments={"content": "看看", "photo_id": pid_post})
        )
        assert not pending.success and "share_photo" in pending.error_message and not client.uploaded
        # 晒图发群：先上传拿 media_id，再附带在 from_live post 信令里
        post_res = await provider.invoke(
            ToolInvocation(
                tool_name="post_to_group",
                arguments={"content": "快看我刚试飞的飞艇！", "photo_id": pid_post, "share_photo": True},
            )
        )
        assert post_res.success is True
        assert len(client.uploaded) == 1
        assert client.posted_signals[-1][1]["media_id"].endswith(".jpg")

        # 带图结单先投递原群，等待发送回执。
        upd_res = await provider.invoke(
            ToolInvocation(
                tool_name="update_note",
                arguments={"signal_id": 32, "status": "done", "result": "放好啦，截图给你看", "photo_id": pid_done},
            )
        )
        assert upd_res.success is True
        assert len(client.uploaded) == 2
        assert client.posted_signals[-1][1]["media_id"].endswith(".jpg")
        assert client.posted_signals[-1][1]["reply_to_signal_id"] == 32
        assert not any(patch.get("status") == "done" for _, _, patch in client.signal_patches)

        # 超过 5 分钟 TTL 后再引用旧 photo_id 应明确拒收并提示
        now_val += 301_000
        expired_res = await provider.invoke(
            ToolInvocation(
                tool_name="post_to_group",
                arguments={"content": "过期旧图测试", "photo_id": pid_post},
            )
        )
        assert expired_res.success is False
        assert "过期" in (expired_res.error_message or "")
    finally:
        await bridge.lifecycle.stop()


async def test_maigo_tool_provider_dispatches_prefixed_names_through_tool_registry(tmp_path: Path) -> None:
    """经过真实 ToolRegistry 注册并按 maigo_* 全名调用三个工具时，均正确路由而不报未知工具。"""

    bus = EventBus()
    client = StubMaiGOClient()
    bridge = make_bridge(
        bus,
        client,
        pending_log_path=tmp_path / "pending.jsonl",
        sse_enabled=False,
        clock_ms=lambda: 88_000,
    )
    bridge.lifecycle.setup()
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=501, kind=SESSION_KIND_LIVE)
        )
        client.pending_signals = [
            {
                "id": 77,
                "kind": "action",
                "requester": "群友甲",
                "content": "记得修一下门口轨道",
                "status": "pending",
                "reply_back": True,
                "created_at_ms": 87_500,
            }
        ]
        assert await bridge.agent_view.flush_heartbeat() is True

        registry = ToolRegistry()
        registry.register_provider(MaiGOToolProvider(bridge.agent_view, lead_agent_provider=lambda: "minecraft"))

        chk_res = await registry.invoke(ToolInvocation(tool_name="maigo_check_messages", arguments={}))
        assert chk_res.success is True
        assert chk_res.tool_name == "maigo_check_messages"
        assert "记得修一下门口轨道" in chk_res.content

        post_res = await registry.invoke(
            ToolInvocation(
                tool_name="maigo_post_to_group",
                arguments={"content": "轨道已经修通啦"},
            )
        )
        assert post_res.success is True
        assert post_res.tool_name == "maigo_post_to_group"
        assert client.posted_signals[-1][1]["content"] == "轨道已经修通啦"

        upd_res = await registry.invoke(
            ToolInvocation(
                tool_name="maigo_update_note",
                arguments={"signal_id": 77, "status": "done", "result": "门口轨道已修好"},
            )
        )
        assert upd_res.success is True
        assert upd_res.tool_name == "maigo_update_note"
        assert client.signal_patches[-1] == ("chk-101", 77, {"status": "done", "reply_note": "门口轨道已修好"})
        assert bridge.agent_view.open_live_signals() == []
    finally:
        await bridge.lifecycle.stop()


async def test_post_to_group_resolves_channel_alias_and_rejects_unknown(tmp_path: Path) -> None:
    """登记频道后直播端只报别名：真实群标识进信令而不出现在提示词里，报未登记别名当场拒收。"""

    bus = EventBus()
    client = StubMaiGOClient()
    bridge = make_bridge(
        bus,
        client,
        pending_log_path=tmp_path / "pending.jsonl",
        sse_enabled=False,
        clock_ms=lambda: 99_000,
        group_channels=[
            GroupChannelConfig(id="dev", target="A" * 32, purpose="开发反馈"),
            GroupChannelConfig(id="fans", target="B" * 32, purpose="日常晒图"),
        ],
    )
    bridge.lifecycle.setup()
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=502, kind=SESSION_KIND_LIVE)
        )
        provider = MaiGOToolProvider(bridge.agent_view, lead_agent_provider=lambda: "minecraft")

        spec = next(s for s in provider.list_tools() if s.name == "post_to_group")
        group_schema = spec.parameters_schema["properties"]["group"]
        assert group_schema["enum"] == ["dev", "fans"]
        assert "开发反馈" in group_schema["description"] and "日常晒图" in group_schema["description"]
        # 群标识只在配置里：工具说明与结果里都不许出现
        assert "A" * 32 not in json.dumps(spec.parameters_schema, ensure_ascii=False)

        ok_res = await provider.invoke(
            ToolInvocation(tool_name="post_to_group", arguments={"content": "卡住了，求救", "group": "dev"})
        )
        assert ok_res.success is True
        assert client.posted_signals[-1][1]["target_scope"] == "A" * 32
        assert "A" * 32 not in ok_res.content

        bad_res = await provider.invoke(
            ToolInvocation(tool_name="post_to_group", arguments={"content": "发错地方了", "group": "核心开发群"})
        )
        assert bad_res.success is False
        assert bad_res.failure_kind == "business"
        assert "dev" in (bad_res.error_message or "") and "fans" in (bad_res.error_message or "")
        assert len(client.posted_signals) == 1
    finally:
        await bridge.lifecycle.stop()


async def test_post_to_group_multi_channel_requires_group_and_guards_spam(tmp_path: Path) -> None:
    """多频道时 group 必填；同群 60 秒内连发与 5 分钟内近义复读均作业务拒收，推进假时钟后恢复可发。"""

    now_val = 1_000_000
    bus = EventBus()
    client = StubMaiGOClient()
    bridge = make_bridge(
        bus,
        client,
        pending_log_path=tmp_path / "pending.jsonl",
        sse_enabled=False,
        clock_ms=lambda: now_val,
        group_channels=[
            GroupChannelConfig(id="dev", target="A" * 32, purpose="开发反馈"),
            GroupChannelConfig(id="fans", target="B" * 32, purpose="粉丝日常"),
        ],
    )
    bridge.lifecycle.setup()
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=503, kind=SESSION_KIND_LIVE)
        )
        provider = MaiGOToolProvider(bridge.agent_view, lead_agent_provider=lambda: "minecraft")
        spec = next(s for s in provider.list_tools() if s.name == "post_to_group")
        assert "group" in spec.parameters_schema["required"]

        # 省略 group 应业务拒收
        missing_group = await provider.invoke(
            ToolInvocation(tool_name="post_to_group", arguments={"content": "忘了填群"})
        )
        assert missing_group.success is False and missing_group.failure_kind == "business"

        # 首次发往 fans 成功
        ok1 = await provider.invoke(
            ToolInvocation(
                tool_name="post_to_group", arguments={"content": "今天把风车水轮全搭好啦！", "group": "fans"}
            )
        )
        assert ok1.success is True

        # 10 秒后同群连发另一句 → 冷却业务拒收；但发往不同频道 dev 不受 fans 冷却阻塞
        now_val += 10_000
        cool_hit = await provider.invoke(
            ToolInvocation(
                tool_name="post_to_group", arguments={"content": "再补一句完全不同的新进展", "group": "fans"}
            )
        )
        assert cool_hit.success is False and cool_hit.failure_kind == "business"
        other_ch = await provider.invoke(
            ToolInvocation(
                tool_name="post_to_group", arguments={"content": "这边遇到个小报错需要看一眼", "group": "dev"}
            )
        )
        assert other_ch.success is True

        # 超过 60 秒冷却但仍在 5 分钟重复窗口内发高度相似内容 → 去重业务拒收
        now_val += 70_000
        dup_hit = await provider.invoke(
            ToolInvocation(tool_name="post_to_group", arguments={"content": "今天把风车水轮全搭好啦", "group": "fans"})
        )
        assert dup_hit.success is False and dup_hit.failure_kind == "business"

        # 发全新内容即可放行
        ok2 = await provider.invoke(
            ToolInvocation(
                tool_name="post_to_group", arguments={"content": "顺手在河边钓到了三条鲑鱼", "group": "fans"}
            )
        )
        assert ok2.success is True
        assert len(client.posted_signals) == 3
    finally:
        await bridge.lifecycle.stop()


async def test_post_board_message_payload_and_rejections(tmp_path: Path) -> None:
    now_val = 1_930_000_000_000
    bus = EventBus()
    client = StubMaiGOClient()
    received_log = ReceivedItemLog(tmp_path / "received.jsonl")
    bridge = make_bridge(
        bus,
        client,
        branch_id="amaidesu",
        sse_enabled=False,
        received_log=received_log,
        clock_ms=lambda: now_val,
    )
    current_lead: List[Optional[str]] = [None]
    provider = MaiGOToolProvider(bridge.agent_view, lead_agent_provider=lambda: current_lead[0])
    try:
        # 未签出时门面与工具都拒收
        res = await bridge.agent_view.post_board_message(content="hi", targets=["maibot"])
        assert res["ok"] is False
        no_session = await provider.invoke(
            ToolInvocation(tool_name="post_board_message", arguments={"content": "hi", "to": ["maibot"]})
        )
        assert no_session.success is False

        assert await bridge.lifecycle.ensure_checked_out(LiveStartedPayload(live_session_id=65, kind=SESSION_KIND_LIVE))

        # 名册未拉到时工具 spec 不带 enum，description 提示常见端标识
        spec = next(s for s in provider.list_tools() if s.name == "post_board_message")
        assert spec.parameters_schema["properties"]["to"]["items"] == {"type": "string"}
        assert "enum" not in spec.parameters_schema["properties"]["to"]

        # 成功路径：payload 形状与去自己/去重/去空
        res = await bridge.agent_view.post_board_message(
            content="今天挖到钻石了",
            targets=["AMAIDESU", "maibot", "", "maibot"],
            link_url="https://example.com/v",
            link_title="钻石点位",
        )
        assert res["ok"] is True and res["message_id"] == 12
        payload = client.posted_board_messages[-1]
        assert payload["idempotency_key"] and payload["branch_id"] == "amaidesu"
        assert payload["occurred_at_ms"] == now_val
        assert payload["kind"] == "speech" and payload["actor_role"] == "self" and payload["visibility"] == "public"
        assert payload["to"] == ["maibot"]
        assert payload["materials"] == [{"kind": "link", "url": "https://example.com/v", "title": "钻石点位"}]

        # 无效照片编号 → 如实拒回，不发留言
        fail_photo = await bridge.agent_view.post_board_message(
            content="看这个", targets=["maibot"], photo_id="photo-nope"
        )
        assert fail_photo["ok"] is False and "photo-nope" in fail_photo["error"]
        assert len(client.posted_board_messages) == 1

        # 服务端异常 → 如实拒回
        client.fail_board_error = RuntimeError("MaiGO 离线")
        fail_net = await bridge.agent_view.post_board_message(content="看这个", targets=["maibot"])
        assert fail_net["ok"] is False and "MaiGO 离线" in fail_net["error"]
        client.fail_board_error = None

        # 全是自提及/空串 → 拒收
        fail_self = await bridge.agent_view.post_board_message(content="hi", targets=["amaidesu", "  "])
        assert fail_self["ok"] is False

        # 工具路径：拉到名册后 enum 出现、未知端拒回、自提及拒回
        client.branches_response = {
            "known_branches": [
                {"branch_id": "amaidesu", "label": "直播端"},
                {"branch_id": "maibot", "label": "副屏记忆端"},
                {"branch_id": "bilibili_ops", "label": "B站运营"},
            ]
        }
        await bridge.agent_view.refresh_branch_roster()
        assert bridge.agent_view.board_roster() == [("maibot", "副屏记忆端"), ("bilibili_ops", "B站运营")]

        spec2 = next(s for s in provider.list_tools() if s.name == "post_board_message")
        to_schema = spec2.parameters_schema["properties"]["to"]
        assert to_schema["items"]["enum"] == ["maibot", "bilibili_ops"]
        assert "maibot（副屏记忆端）" in to_schema["description"]

        unknown = await provider.invoke(
            ToolInvocation(tool_name="post_board_message", arguments={"content": "hi", "to": ["qq_ops"]})
        )
        assert unknown.success is False and "qq_ops" in unknown.error_message
        assert "maibot、bilibili_ops" in unknown.error_message

        self_mention = await provider.invoke(
            ToolInvocation(tool_name="post_board_message", arguments={"content": "hi", "to": ["amaidesu"]})
        )
        assert self_mention.success is False and "不能提及自己" in self_mention.error_message

        empty_to = await provider.invoke(
            ToolInvocation(tool_name="post_board_message", arguments={"content": "hi", "to": []})
        )
        assert empty_to.success is False

        bad_photo_tool = await provider.invoke(
            ToolInvocation(
                tool_name="post_board_message",
                arguments={"content": "下播后想试试那个粘土教程", "to": ["maibot"], "photo_id": "photo-nope"},
            )
        )
        assert bad_photo_tool.success is False and "photo-nope" in bad_photo_tool.error_message
    finally:
        await bridge.lifecycle.stop()


async def test_note_photo_returns_to_source_before_completion(tmp_path: Path) -> None:
    """群外的默认频道不能取代便条原群，文字和图片有各自的回执。"""
    client = StubMaiGOClient()
    bridge = make_bridge(
        EventBus(),
        client,
        setup=True,
        sse_enabled=False,
        pending_log_path=tmp_path / "pending.jsonl",
        group_channels=[GroupChannelConfig(id="fans", target="B" * 32), GroupChannelConfig(id="dev", target="C" * 32)],
    )
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=541, kind=SESSION_KIND_LIVE)
        )
        view = bridge.agent_view
        provider = MaiGOToolProvider(view, lead_agent_provider=lambda: "minecraft")
        group = "A" * 32
        client.pending_signals = [
            {"id": i, "content": "请发全图和近景", "source_scope": scope, "reply_back": i != 43, "kind": "action"}
            for i, scope in [
                (41, "group:" + group),
                (42, "stream:other"),
                (43, "group:" + group),
                (44, "group:" + group),
            ]
        ]
        await view.pull_pending_signals()
        photo = view.photo_buffer.stash(b"\xff\xd8\xff\xe0" + b"photo" * 50, note_id=41)
        assert photo
        wrong = await provider.invoke(
            ToolInvocation(
                tool_name="post_to_group", arguments={"group": "fans", "photo_id": photo, "content": "画墙全图"}
            )
        )
        assert not wrong.success and "#41" in wrong.error_message
        premature = await view.update_live_signal(41, status="done", result="图发到原群了")
        assert not premature["ok"] and not client.signal_patches
        for invalid in (42, 43, 44, 999):
            assert not (await view.update_live_signal(invalid, status="reply", result="全图", photo_id=photo))["ok"]
        assert not (await view.update_live_signal(42, status="done", result="全图", photo_id=photo))["ok"]
        assert not (await view.update_live_signal(41, status="deferred", result="延期", photo_id=photo))["ok"]
        assert not client.uploaded_media and not client.posted_signals
        args = {"signal_id": 41, "status": "reply", "result": "全图", "photo_id": photo}
        res = await provider.invoke(ToolInvocation(tool_name="update_note", arguments=args))
        assert res.success and group not in res.content and "pending" in res.content
        checkout, payload = client.posted_signals[0]
        assert payload["target_scope"] == group and payload["media_id"] == "media-1"
        assert payload["reply_to_signal_id"] == 41
        assert not (await view.update_live_signal(41, status="done", result="发完了"))["ok"]
        assert (await view.update_live_signal(41, status="reply", result="改配文", photo_id=photo))["ok"]
        assert len(client.posted_signals) == 1
        client.outbound_signals = [
            {
                **payload,
                "source_scope": "signal:41",
                "id": 501,
                "checkout_id": checkout,
                "status": "done",
                "notified_at_ms": 123,
                "reply_note": "图片已发送",
            }
        ]
        receipt = client.outbound_signals[0]
        for key, other in (
            ("media_id", "other"),
            ("target_scope", "wrong"),
            ("source_scope", "signal:44"),
            ("reply_note", ""),
            ("checkout_id", "old"),
        ):
            client.outbound_signals = [{**receipt, key: other}]
            assert not (await view.update_live_signal(41, status="done", result="交付"))["ok"]
        client.outbound_signals = [receipt]
        checked = await view.check_cross_branch_messages()
        assert checked["deliveries"][0]["status"] == "sent" and group not in str(checked)
        assert (await view.update_live_signal(41, status="done", result="已交付"))["ok"]
        assert not (await view.update_live_signal(41, status="reply", result="重复", photo_id=photo))["ok"]
    finally:
        await bridge.lifecycle.stop()


async def test_photo_retries_reuse_queue_entry_and_keep_first_note(tmp_path: Path) -> None:
    client = StubMaiGOClient()
    bridge = make_bridge(EventBus(), client, setup=True, sse_enabled=False, pending_log_path=tmp_path / "pending.jsonl")
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=773, kind=SESSION_KIND_LIVE)
        )
        view = bridge.agent_view
        client.pending_signals = [
            {"id": i, "kind": "action", "content": "请发图", "source_scope": "group:demo"} for i in (21, 22)
        ]
        await view.pull_pending_signals()
        photo = view.photo_buffer.stash(bytes.fromhex("ffd8ff") + b"photo" * 30)
        assert photo
        client.lose_next_post_response = True
        assert not (await view.update_live_signal(21, status="reply", result="第一张", photo_id=photo))["ok"]
        assert not (await view.update_live_signal(22, status="reply", result="另一单", photo_id=photo))["ok"]
        assert not (await view.update_live_signal(21, status="done", result="已经交了"))["ok"]
        results = await asyncio.gather(
            *(view.update_live_signal(21, status="reply", result=body, photo_id=photo) for body in ("再试", "再确认"))
        )
        assert all(r["ok"] and r["post_id"] == 501 for r in results)
        assert len(client.uploaded_media) == len(client.posted_signals) == 1
        assert not view.photo_buffer.bind(photo, 0)
        assert not (await view.post_board_message(content="发错地方", targets=["maibot"], photo_id=photo))["ok"]
    finally:
        await bridge.lifecycle.stop()


async def test_older_missing_receipt_cannot_hide_newer_photo(tmp_path: Path) -> None:
    """第一条仍未送达，之后超过一页的回执仍须可见。"""
    client = StubMaiGOClient()
    bridge = make_bridge(EventBus(), client, setup=True, sse_enabled=False, pending_log_path=tmp_path / "pending.jsonl")
    try:
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=779, kind=SESSION_KIND_LIVE)
        )
        view = bridge.agent_view
        for i in range(52):
            target = f"channel-{i}"
            photo = view.photo_buffer.stash(bytes.fromhex("ffd8ff") + bytes([i]) * 40, note_id=0)
            assert photo
            result = await view.post_to_group(content="照片", group_target=target, photo_id=photo)
            assert result["ok"]
            checkout, payload = client.posted_signals[-1]
            if i:
                client.outbound_signals.append(
                    {
                        **payload,
                        "id": result["post_id"],
                        "status": "done",
                        "checkout_id": checkout,
                        "reply_note": "图片已发送",
                        "notified_at_ms": 123,
                    }
                )
        checked = await view.check_cross_branch_messages()
        assert checked["deliveries"][-1]["post_id"] == 552
        assert checked["deliveries"][-1]["status"] == "sent"
    finally:
        await bridge.lifecycle.stop()
