"""主播记忆与话题匣对接 MaiGOBridge 的联动测试。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from src.agents.streamer.memory.cues import MemoryCueProvider
from src.agents.streamer.memory.recall import SCOPE_ALL, SCOPE_THIS_STREAM, MemoryRecallService, RecallEntry
from src.agents.streamer.talk.deck import TopicDeck
from src.modules.events.event_bus import EventBus
from src.modules.events.payloads.live import LiveStartedPayload
from src.modules.events.payloads.room import RoomMessageUser
from src.modules.maigo_sync import MaiGOBridge
from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.models.talk_card import TalkCard
from src.modules.storage.privacy import PrivacyService
from src.modules.types.session_kind import SESSION_KIND_LIVE
from tests.modules.storage.helpers import make_room_message


class _LocalMemoryCardStore:
    """仅记录本地卡片调用的内存 Store，用于验证负数跨端卡不写入本地卡池。"""

    def __init__(self, cards: List[TalkCard]) -> None:
        self.cards = {c.id: c for c in cards}
        self.mark_used_calls: List[int] = []

    async def list_cards(self, *, kind: Optional[str] = None, enabled_only: bool = False) -> List[TalkCard]:
        rows = [c for c in self.cards.values() if kind is None or c.kind == kind]
        return [c for c in rows if c.enabled or not enabled_only]

    async def get_card(self, card_id: int) -> Optional[TalkCard]:
        return self.cards.get(card_id)

    async def mark_used(self, card_id: int, *, session_id: Optional[int], at_ms: int) -> bool:
        self.mark_used_calls.append(card_id)
        return card_id in self.cards


class _FakeMaiGOClient:
    def __init__(self) -> None:
        self.heartbeats: List[Dict[str, Any]] = []

    async def checkout(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        del payload
        return {
            "checkout_id": "chk-stream-1",
            "brief_etag": "etag-s1",
            "stable_brief": "# 麦麦的今日生活（截至目前）\n- 下午：在B站刷到手工视频并评论。",
            "live_context": "",
            "open_promises": [],
            "topic_cards": [
                {
                    "id": 33,
                    "title": "粘土手工视频",
                    "summary": "下午在B站刷到手工视频并留评",
                    "reaction": "想顺便聊聊翻车经历",
                    "source_branch": "bilibili_ops",
                    "consumed_branches": ["maibot"],
                    "transition_hint": "（群里提过一嘴）",
                }
            ],
            "person_directory": [
                {
                    "person_id": 5,
                    "platform": "bilibili",
                    "external_id": "20002",
                    "display_name": "老熟人甲",
                    "prompt_hint": "老熟人甲：在群里聊过手工视频，也是同一位好友。",
                },
                {
                    "person_id": 5,
                    "platform": "minecraft",
                    "external_id": "00000000-0000-0000-0000-000000000001",
                    "display_name": "老熟人甲",
                    "prompt_hint": "老熟人甲：在群里聊过手工视频，也是游戏好友。",
                },
            ],
            "save_brief": "",
        }

    async def heartbeat(self, checkout_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        del checkout_id
        self.heartbeats.append(dict(payload))
        return {"ok": True}

    async def checkin(self, checkout_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        del checkout_id, payload
        return {"ok": True}

    async def consume_topic(self, topic_id: int, *, branch_id: str) -> Dict[str, Any]:
        del topic_id, branch_id
        return {"ok": True}

    async def close(self) -> None:
        return None


async def test_topic_deck_merges_and_consumes_virtual_maigo_cards() -> None:
    bus = EventBus()
    client = _FakeMaiGOClient()
    bridge = MaiGOBridge(event_bus=bus, client=client, retry_delays_ms=())
    assert await bridge.lifecycle.ensure_checked_out(LiveStartedPayload(live_session_id=1, kind=SESSION_KIND_LIVE))

    local_store = _LocalMemoryCardStore(
        [TalkCard(id=2, kind="episode", title="本地往场趣事", created_at_ms=1, updated_at_ms=1)]
    )
    deck = TopicDeck(
        local_store,
        session_id_fn=lambda: 1,
        clock=lambda: 1_000,
        extra_cards_provider=bridge.agent_view.virtual_cards,
        on_extra_card_used=bridge.agent_view.mark_card_used,
    )
    preset = await deck.refresh(should_preset=True)
    # 负数编号的跨端话头排在正数本地 episode 卡前面
    assert [c.id for c in preset] == [-33, 2]
    rendered = deck.render()
    assert "[今日见闻] 粘土手工视频" in rendered and "（群里提过一嘴）" in rendered

    chosen = await deck.use_card(-33)
    assert chosen is not None and chosen.id == -33
    assert local_store.mark_used_calls == []
    assert [c.id for c in deck.preset_cards()] == [2]
    assert await bridge.agent_view.flush_heartbeat() is True
    assert client.heartbeats[0]["consumed_seed_ids"] == [33]
    await bridge.lifecycle.stop()


async def test_memory_cues_cross_channel_person_and_forgetting_guard(tmp_path: Path) -> None:
    db = SQLiteDatabase(tmp_path / "cues_switch.db")
    await db.initialize()
    privacy = PrivacyService(db.manager, db_path=db.db_path, key_path=tmp_path / "k.key", bot_name="麦麦")
    await privacy.initialize()
    bus = EventBus()
    client = _FakeMaiGOClient()
    bridge = MaiGOBridge(event_bus=bus, client=client, retry_delays_ms=())
    now_value = 1_000_000_000_000

    try:
        sid = await db.sessions.insert_live_session(started_at_ms=now_value)
        assert await bridge.lifecycle.ensure_checked_out(
            LiveStartedPayload(live_session_id=sid, kind=SESSION_KIND_LIVE, started_at_ms=now_value)
        )
        provider = MemoryCueProvider(
            commitments_repo=db.commitments,
            chat_repo=db.chat,
            viewer_repo=db.viewers,
            game_player_repo=db.game_players,
            privacy_service=privacy,
            current_session_provider=lambda: sid,
            cross_channel_person_lookup=bridge.agent_view.lookup_person_cue,
            clock=lambda: now_value,
        )

        # 弹幕发言命中 B 站绑定熟人，返回脱敏线索（不含任何外部数字账号）
        danmaku = make_room_message(
            platform="bilibili",
            user=RoomMessageUser(id="20002", name="老熟人甲"),
            content="主播下午在看啥",
            message_id="msg-1",
            timestamp_ms=now_value,
        )
        cues = await provider.collect(batch=[danmaku])
        assert cues.card_count == 1
        assert "【跨端熟人线索】" in cues.text and "老熟人甲" in cues.text
        assert "20002" not in cues.text

        # 同批再以相同 person_id 的 MC 玩家出现，10 分钟内受冷却共享拦截
        cues_cooldown = await provider.collect(
            batch=[],
            game_players=[("minecraft", "00000000-0000-0000-0000-000000000001")],
        )
        assert cues_cooldown.card_count == 0

        # 超过 10 分钟后由 MC 玩家出场命中第 2 次（达到每场上限）
        now_value += 11 * 60 * 1000
        cues_mc = await provider.collect(
            batch=[],
            game_players=[("minecraft", "00000000-0000-0000-0000-000000000001")],
        )
        assert cues_mc.card_count == 1
        assert "【跨端熟人线索】" in cues_mc.text and "游戏好友" in cues_mc.text

        # 若玩家已被标为宽限删除（忘了我），绝不推出跨端熟人线索
        sid2 = await db.sessions.insert_live_session(started_at_ms=now_value)
        p_row = await db.game_players.meet_player(
            game="minecraft",
            uuid="00000000-0000-0000-0000-000000000001",
            name="老熟人甲",
            live_session_id=sid2,
            at_ms=now_value,
        )
        await db.execute(
            "UPDATE game_players SET forget_requested_at_ms=? WHERE id=?",
            (now_value, p_row.id),
        )
        provider_forget = MemoryCueProvider(
            commitments_repo=db.commitments,
            chat_repo=db.chat,
            viewer_repo=db.viewers,
            game_player_repo=db.game_players,
            privacy_service=privacy,
            current_session_provider=lambda: sid2,
            cross_channel_person_lookup=bridge.agent_view.lookup_person_cue,
            clock=lambda: now_value,
        )
        blocked = await provider_forget.collect(
            batch=[],
            game_players=[("minecraft", "00000000-0000-0000-0000-000000000001")],
        )
        assert blocked.card_count == 0
    finally:
        await bridge.lifecycle.stop()
        await privacy.close()
        await db.close()


async def test_memory_recall_federates_cross_branch_in_all_scope_only(tmp_path: Path) -> None:
    """验证 memory_recall 仅在 scope=all 时并行召回跨端分支并对已知观众昵称遮名。"""
    db = SQLiteDatabase(tmp_path / "recall_fed.db")
    await db.initialize()
    try:
        sid = await db.sessions.insert_live_session(started_at_ms=1_000_000)
        await db.execute(
            "INSERT INTO viewers (id, platform, account_id, user_name, name_seen_ms, last_active_ms) "
            "VALUES (1, 'bilibili', 'u-1', '测试老粉丙', 1000000, 1000000)"
        )
        called_queries: List[str] = []

        async def _fake_cross_branch(query: str, limit: int) -> List[RecallEntry]:
            del limit
            called_queries.append(query)
            return [
                RecallEntry(
                    source="cross_branch",
                    source_id=501,
                    timestamp_ms=999_000,
                    text="- 【跨端回忆】[2026-11-26 · QQ群] 下午和 测试老粉丙 一起吐槽手工粘土翻车",
                )
            ]

        svc = MemoryRecallService(
            chat_repo=db.chat,
            commitments_repo=db.commitments,
            archive_repo=db.archive,
            viewer_repo=db.viewers,
            current_session_provider=lambda: sid,
            cross_branch_recall=_fake_cross_branch,
            clock=lambda: 1_001_000,
        )

        # scope=all 并行查出跨端记录，并自动把已知观众昵称遮蔽成“某位观众”
        all_out = await svc.recall("粘土 翻车", scope=SCOPE_ALL)
        assert "【跨端回忆】" in all_out and "手工粘土翻车" in all_out
        assert "测试老粉丙" not in all_out and "某位观众" in all_out
        assert len(called_queries) == 1

        # scope=this_stream 只查本场，绝不触发跨端联邦查询
        this_out = await svc.recall("粘土 翻车", scope=SCOPE_THIS_STREAM)
        assert "【跨端回忆】" not in this_out
        assert len(called_queries) == 1
    finally:
        await db.close()


async def test_streamer_routes_group_idea_with_low_priority_source() -> None:
    """验证 StreamerAgent 将 kind=idea 路由为低权 group_idea（与 self_note 隔离）。"""
    from src.agents.streamer.config import StreamerConfig
    from src.agents.streamer.constructor_params import StreamerServices
    from src.agents.streamer.streamer_agent import StreamerAgent
    from src.modules.maigo_sync import LiveSignalEntry
    from src.modules.prompts import get_prompt_manager
    from tests.modules.llm.fakes import FakeLLMManager

    captured: List[tuple[str, str]] = []

    class _FakeLead:
        is_game_lead = True

        async def send_suggestion(self, content: str, *, source: str = "streamer") -> Dict[str, Any]:
            captured.append((source, content))
            return {"accepted": True}

    agent = StreamerAgent(
        config=StreamerConfig(),
        services=StreamerServices(
            llm_manager=FakeLLMManager(),
            prompt_manager=get_prompt_manager(),
            lead_coordinator=_FakeLead(),  # type: ignore[arg-type]
        ),
    )

    ok_idea = await agent._on_maigo_live_signal(
        LiveSignalEntry(id=41, kind="idea", requester="群友甲", content="屋顶换成铜块试试", reply_back=False)
    )
    ok_action = await agent._on_maigo_live_signal(
        LiveSignalEntry(id=42, kind="action", requester="群友乙", content="把水桶放进终端", reply_back=True)
    )
    assert ok_idea is True and ok_action is True
    assert captured[0][0] == "group_idea" and "屋顶换成铜块试试" in captured[0][1]
    assert captured[1][0] == "self_note" and "便条 #42" in captured[1][1]


async def test_streamer_ignores_self_authored_idea_signal_and_consumes_it() -> None:
    """本人发出回流成 kind=idea 的轻想法应直接忽略并返回 True 消费，前缀相似观众不受影响。"""
    from src.agents.streamer.config import StreamerConfig
    from src.agents.streamer.constructor_params import StreamerServices
    from src.agents.streamer.streamer_agent import StreamerAgent
    from src.modules.maigo_sync import LiveSignalEntry
    from src.modules.prompts import get_prompt_manager
    from tests.modules.llm.fakes import FakeLLMManager

    captured: List[tuple[str, str]] = []

    class _FakeLead:
        is_game_lead = True

        async def send_suggestion(self, content: str, *, source: str = "streamer") -> Dict[str, Any]:
            captured.append((source, content))
            return {"accepted": True}

    cfg = StreamerConfig()
    cfg.persona.bot_name = "MaiMai"
    agent = StreamerAgent(
        config=cfg,
        services=StreamerServices(
            llm_manager=FakeLLMManager(),
            prompt_manager=get_prompt_manager(),
            lead_coordinator=_FakeLead(),  # type: ignore[arg-type]
        ),
    )

    # 本人昵称（含大小写与首尾空白变化）的 idea 吞掉且标为已消费，不投递给游戏前线也不落提醒队列
    self_res = await agent._on_maigo_live_signal(
        LiveSignalEntry(id=51, kind="idea", requester=" maimai ", content="等会去看看樱花林", reply_back=False)
    )
    assert self_res is True
    assert captured == []
    assert agent._drain_reminders() == ""

    # 主播自身主控态下，本人的 idea 同样直接忽略并标记已消费，不落入提醒队列
    streamer_only_agent = StreamerAgent(
        config=cfg,
        services=StreamerServices(
            llm_manager=FakeLLMManager(),
            prompt_manager=get_prompt_manager(),
            lead_coordinator=None,
        ),
    )
    assert (
        await streamer_only_agent._on_maigo_live_signal(
            LiveSignalEntry(id=53, kind="idea", requester="MaiMai", content="晚点再去砍树", reply_back=False)
        )
        is True
    )
    assert streamer_only_agent._drain_reminders() == ""

    # 名字以主播名开头但并非同一人的观众 idea 仍正常低权送达
    other_res = await agent._on_maigo_live_signal(
        LiveSignalEntry(id=52, kind="idea", requester="maimai粉", content="记得带火把下矿", reply_back=False)
    )
    assert other_res is True
    assert len(captured) == 1
    assert captured[0][0] == "group_idea" and "记得带火把下矿" in captured[0][1]


async def test_streamer_routes_board_messages_to_lead_with_board_source() -> None:
    """验证 StreamerAgent 把留言板新留言整批渲染并按 board_message 来源送进主控建议通道。"""
    from src.agents.streamer.config import StreamerConfig
    from src.agents.streamer.constructor_params import StreamerServices
    from src.agents.streamer.streamer_agent import StreamerAgent
    from src.modules.maigo_sync.board import BoardMaterialEntry, BoardMessageEntry
    from src.modules.prompts import get_prompt_manager
    from tests.modules.llm.fakes import FakeLLMManager

    captured: List[tuple[str, str]] = []

    class _FakeLead:
        is_game_lead = True

        async def send_suggestion(self, content: str, *, source: str = "streamer") -> Dict[str, Any]:
            captured.append((source, content))
            return {"accepted": True}

    agent = StreamerAgent(
        config=StreamerConfig(),
        services=StreamerServices(
            llm_manager=FakeLLMManager(),
            prompt_manager=get_prompt_manager(),
            lead_coordinator=_FakeLead(),  # type: ignore[arg-type]
        ),
    )

    entries = [
        BoardMessageEntry(
            id=12,
            source_branch="maibot",
            kind="browsed",
            summary="群里聊过粘土手工视频",
            reaction="想顺带聊聊翻车经历",
            materials=[BoardMaterialEntry(kind="link", url="https://example.com/v", title="视频页")],
        ),
        BoardMessageEntry(id=13, source_branch="bilibili_ops", kind="milestone", summary="B站粉丝过千"),
    ]
    delivered = await agent._on_maigo_board_messages(entries)
    assert delivered is True
    source, text = captured[0]
    assert source == "board_message"
    assert text.startswith("留言板 2 条新留言：")
    assert "- #12（来自maibot）：群里聊过粘土手工视频（附链接：视频页）对方备注：想顺带聊聊翻车经历" in text
    assert "- #13（来自bilibili_ops）：B站粉丝过千" in text

    # 空批次直接拒绝，不产生投递
    assert await agent._on_maigo_board_messages([]) is False
    assert len(captured) == 1
