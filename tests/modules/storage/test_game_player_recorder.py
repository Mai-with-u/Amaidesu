"""游戏里的人落库器：按 UUID 认人，游戏公屏只落游戏公屏，互动记到对的人头上，游戏公屏受保留期管。

认人口径（代码行为，全部要满分）：
- 带 UUID、游戏核对过在线的发言人才建玩家；没有 UUID 或没核对过的只占一行位置、不存原话
- 私聊、系统消息不落库；没归属场次的事件不落库
- 肢体动作、切磋各记一条对的互动；切磋只有名字时找本场唯一同名玩家，对不上不记
"""

from __future__ import annotations

from pathlib import Path
from typing import AsyncIterator, Tuple

import pytest

from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.game_chat import GameChatPayload, GameSelfChattedPayload
from src.modules.events.payloads.game_player import GamePlayerInteractedPayload
from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.game_player_recorder import GamePlayerRecorder
from src.modules.storage.privacy import PrivacyService
from src.modules.storage.retention import RetentionService

_ALEX = "0f0e0d0c-1111-2222-3333-444455556666"


@pytest.fixture()
async def wired(tmp_path: Path) -> AsyncIterator[Tuple[SQLiteDatabase, EventBus, int]]:
    """接好落库器的库与事件总线，外加一场已开播的场次。"""
    store = SQLiteDatabase(tmp_path / "data" / "recorder.db")
    await store.initialize()
    bus = EventBus()
    recorder = GamePlayerRecorder(bus, store.game_players)
    await recorder.start()
    session_id = await store.sessions.insert_live_session(started_at_ms=1_000, kind="live")
    try:
        yield store, bus, session_id
    finally:
        await recorder.stop()
        await bus.cleanup()
        await store.close()


def _chat(session_id: int, content: str, **kwargs: object) -> GameChatPayload:
    fields = {"game": "minecraft", "kind": "player", "content": content, "live_session_id": session_id}
    fields.update(kwargs)
    return GameChatPayload(**fields)  # type: ignore[arg-type]


async def test_only_checked_players_get_a_record_and_others_only_hold_a_place(wired) -> None:
    store, bus, session_id = wired
    for payload in (
        _chat(
            session_id,
            "来切磋",
            sender="Alex",
            sender_id=_ALEX,
            sender_online=True,
            save_id="w1",
            save_online_mode="off",
        ),
        # 控制台借名发的：没有 UUID，也没核对过
        _chat(session_id, "[Server] 重启", sender="Server"),
        # 有 UUID 但没核对过在线：不建玩家
        _chat(session_id, "我是 Alex", sender="Alex", sender_id="uuid-fake", sender_online=False),
        _chat(session_id, "悄悄话", sender="Alex", sender_id=_ALEX, sender_online=True, private=True),
        _chat(session_id, "Alex 加入了游戏", kind="system"),
        _chat(0, "没开播时说的", sender="Alex", sender_id=_ALEX, sender_online=True),
    ):
        # 事件总线并发扇出：逐条等落库，聊天行的先后才和发出的先后一致
        await bus.emit(CoreEvents.GAME_CHAT_RECEIVED, payload, source="test")
        await bus.wait_until_drained()
    await bus.emit(
        CoreEvents.GAME_SELF_CHATTED,
        GameSelfChattedPayload(game="minecraft", message="来就来", live_session_id=session_id),
        source="test",
    )
    await bus.wait_until_drained()

    (alex,) = await store.game_players.list_players()
    assert (alex.uuid, alex.name, [save.save_id for save in alex.saves]) == (_ALEX, "Alex", ["w1"])
    assert alex.saves[0].online_mode == "off", "这台服务器验不验账号随存档记下"
    lines = await store.game_players.list_session_game_chat(live_session_id=session_id)
    assert [(line.direction, line.player_id, line.content) for line in lines] == [
        ("player", alex.id, "来切磋"),
        ("other", None, ""),
        ("other", None, ""),
        ("streamer", None, "来就来"),
    ]


async def test_body_language_and_spars_land_on_the_right_player(wired) -> None:
    store, bus, session_id = wired
    common = {"game": "minecraft", "live_session_id": session_id}
    for payload in (
        GamePlayerInteractedPayload(
            kind="greet", player_uuid=_ALEX, player_name="Alex", actions=["蹲起", "挥手"], **common
        ),
        GamePlayerInteractedPayload(kind="greet", player_uuid=_ALEX, player_name="Alex", actions=["蹲起"], **common),
        GamePlayerInteractedPayload(
            kind="gift", player_uuid=_ALEX, player_name="Alex", fact={"said": "朝我扔了 3 个面包"}, **common
        ),
        # 切磋只有名字：本场见过的 Alex 只有一位，记到他头上；没见过的 Steve 对不上，不记
        GamePlayerInteractedPayload(kind="spar", player_name="Alex", fact={"result": "won"}, **common),
        GamePlayerInteractedPayload(kind="spar", player_name="Steve", fact={"result": "lost"}, **common),
    ):
        await bus.emit(CoreEvents.GAME_PLAYER_INTERACTED, payload, source="test")
        await bus.wait_until_drained()

    (alex,) = await store.game_players.list_players()
    rows = await store.game_players.list_interactions(player_id=alex.id)
    facts = sorted((row.kind, tuple(sorted(row.fact.items(), key=str))) for row in rows)
    assert facts == [
        ("gift", (("said", "朝我扔了 3 个面包"),)),
        ("greet", (("actions", {"蹲起": 2, "挥手": 1}), ("count", 2))),
        ("spar", (("result", "won"),)),
    ]


async def test_public_chat_expires_with_the_session_but_her_lines_stay(wired, tmp_path: Path) -> None:
    store, bus, session_id = wired
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=2_000)
    await bus.emit(
        CoreEvents.GAME_CHAT_RECEIVED,
        _chat(session_id, "来切磋", sender="Alex", sender_id=_ALEX, sender_online=True),
        source="test",
    )
    await bus.emit(CoreEvents.GAME_CHAT_RECEIVED, _chat(session_id, "[Server] 重启", sender="Server"), source="test")
    await bus.emit(
        CoreEvents.GAME_SELF_CHATTED,
        GameSelfChattedPayload(game="minecraft", message="来就来", live_session_id=session_id),
        source="test",
    )
    await bus.wait_until_drained()

    privacy = PrivacyService(store.manager, db_path=store.db_path, key_path=tmp_path / "secrets" / "forget.key")
    await privacy.initialize()
    try:
        retention = RetentionService(store.manager, privacy, db_path=store.db_path, raw_days=1, clock=lambda: 10**12)
        result = await retention.run_cleanup()
    finally:
        await privacy.close()

    lines = await store.game_players.list_session_game_chat(live_session_id=session_id)
    assert [(line.direction, line.content) for line in lines] == [("streamer", "来就来")]
    assert result.chat_deleted == 2
    # 人还认得：保留期只清聊天这类工作数据
    assert len(await store.game_players.list_players()) == 1


async def test_retention_keeps_the_line_an_approved_self_statement_hangs_on(wired, tmp_path: Path) -> None:
    """批准进玩家线索的自述挂着他那句游戏公屏：保留期到了那句留着，自述不被级联删；待审的随那句一起删。"""
    store, bus, session_id = wired
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=2_000)
    player = await store.game_players.meet_player(
        game="minecraft", uuid=_ALEX, name="玩家甲", live_session_id=session_id, at_ms=1_100
    )
    approved_line = await store.game_players.add_game_chat(
        live_session_id=session_id,
        game="minecraft",
        direction="player",
        content="我住在雪山脚下",
        player_id=player.id,
        at_ms=1_200,
    )
    pending_line = await store.game_players.add_game_chat(
        live_session_id=session_id,
        game="minecraft",
        direction="player",
        content="我的猫叫团子",
        player_id=player.id,
        at_ms=1_300,
    )
    with store.manager.transaction() as conn:
        for chat_id, status in ((approved_line, "approved"), (pending_line, "pending")):
            conn.execute(
                "INSERT INTO player_candidates(live_session_id, player_id, title, player_chat_id, player_quote,"
                " reply_quote, status, created_at_ms) VALUES (?, ?, '他说的事', ?, '原话', '回他', ?, 1500)",
                (session_id, player.id, chat_id, status),
            )

    privacy = PrivacyService(store.manager, db_path=store.db_path, key_path=tmp_path / "secrets" / "forget.key")
    await privacy.initialize()
    try:
        retention = RetentionService(store.manager, privacy, db_path=store.db_path, raw_days=1, clock=lambda: 10**12)
        await retention.run_cleanup()
    finally:
        await privacy.close()

    lines = await store.game_players.list_session_game_chat(live_session_id=session_id)
    assert [line.id for line in lines] == [approved_line]
    assert [item.player_chat_id for item in await store.game_players.list_player_candidates()] == [approved_line]


async def test_chat_rows_keep_message_id_including_placeholders(wired) -> None:
    """玩家原话行与占位行都记下采集时的消息号。"""
    store, bus, session_id = wired
    for payload in (
        _chat(session_id, "来切磋", sender="Alex", sender_id=_ALEX, sender_online=True, message_id="m1"),
        _chat(session_id, "[Server] 重启", sender="Server", message_id="m2"),
    ):
        await bus.emit(CoreEvents.GAME_CHAT_RECEIVED, payload, source="test")
        await bus.wait_until_drained()
    lines = await store.game_players.list_session_game_chat(live_session_id=session_id)
    assert [(line.direction, line.content, line.message_id) for line in lines] == [
        ("player", "来切磋", "m1"),
        ("other", "", "m2"),
    ]
