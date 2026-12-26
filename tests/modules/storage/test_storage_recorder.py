"""StorageRecorder 集成测试：事件分发落库、观众统计直写、场次归属与失败隔离"""

from __future__ import annotations

from typing import Any, Optional

import pytest

from src.modules.events.event_bus import EventBus
from src.modules.events.interceptors.session_stamp import SessionStampInterceptor
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.body import BodyEventPayload
from src.modules.events.payloads.game import GamePayload, GameSelfObservedPayload
from src.modules.events.payloads.game_place import GamePlacePayload
from src.modules.events.payloads.live import LiveEndedPayload
from src.modules.events.payloads.room import RoomMessagePayload, RoomMessageUser
from src.modules.events.payloads.speech import StreamerSpeechPayload
from src.modules.events.payloads.tasks import TaskChangedPayload
from src.modules.session import LiveSessionManager
from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.privacy import PrivacyService
from src.modules.storage.storage_recorder import StorageRecorder
from tests.modules.session.fakes import FakeSessionManager
from tests.modules.storage.helpers import make_room_message

# 场次管理器替身解析出的场次主键（模拟"显式场次进行中"）
_FAKE_PK = 4242
_TABLES = ("live_chat", "gifts", "super_chats", "game_events")


@pytest.fixture
async def make_recorder(event_bus: EventBus, store: SQLiteDatabase):
    created: list[StorageRecorder] = []

    def _make(pk: Optional[int] = _FAKE_PK, name_match_window_ms: Optional[int] = None) -> StorageRecorder:
        recorder = StorageRecorder(
            event_bus=event_bus,
            chat_repo=store.chat,
            viewer_repo=store.viewers,
            event_repo=store.events,
            session_manager=FakeSessionManager(active_pk=pk),
            name_match_window_ms=name_match_window_ms,
        )
        created.append(recorder)
        return recorder

    yield _make
    for recorder in created:
        await recorder.stop()


@pytest.fixture
async def recorder(make_recorder) -> StorageRecorder:
    recorder = make_recorder()
    await recorder.start()
    return recorder


async def _emit(bus: EventBus, event: str, payload: Any) -> None:
    await bus.emit(event, payload, source="test")
    await bus.wait_until_drained()


def _speech(text: str, **kwargs: Any) -> StreamerSpeechPayload:
    kwargs.setdefault("timestamp_ms", 1_700_000_000_000)
    return StreamerSpeechPayload(
        utterance_id=f"utt_{text}", emotion="neutral", emotion_intensity=0.5, text=text, **kwargs
    )


def _game(event_type: str, message: str = "游戏事件", **kwargs: Any) -> GamePayload:
    return GamePayload(live_session_id=0, game="minecraft", event_type=event_type, message=message, **kwargs)


async def _counts(store: SQLiteDatabase) -> dict[str, int]:
    return {t: (await store.execute(f"SELECT COUNT(*) AS n FROM {t}"))[0]["n"] for t in _TABLES}


@pytest.mark.parametrize(
    ("event", "payload_kwargs", "table", "expected"),
    [
        (
            CoreEvents.ROOM_MESSAGE_DANMAKU,
            {"message_type": "danmaku", "content": "主播好可爱"},
            "live_chat",
            {"content": "主播好可爱", "sender_id": "tester", "message_type": "danmaku", "simulated": 0},
        ),
        (
            CoreEvents.ROOM_MESSAGE_GIFT,
            {"message_type": "gift", "gift_name": "小星星", "gift_count": 5},
            "gifts",
            {"gift_name": "小星星", "quantity": 5, "unit_price": 1000, "total_price": 5000},
        ),
        (
            CoreEvents.ROOM_MESSAGE_SUPER_CHAT,
            {"message_type": "super_chat", "content": "SC 文本", "sc_amount": 99.0},
            "super_chats",
            {"total_price": 99_000, "currency": "bilibili_gold_coin", "message": "SC 文本"},
        ),
        (
            CoreEvents.ROOM_MESSAGE_GUARD,
            {"message_type": "guard", "content": "测试观众 开通了舰长"},
            "live_chat",
            {"content": "测试观众 开通了舰长", "sender_role": "viewer", "message_type": "guard"},
        ),
        (
            CoreEvents.ROOM_MESSAGE_PARTNER_SPEECH,
            {"message_type": "partner_speech", "content": "我来了！"},
            "live_chat",
            {"content": "我来了！", "sender_role": "partner", "message_type": "partner_speech"},
        ),
    ],
)
async def test_room_message_lands_only_in_its_table(
    recorder, store: SQLiteDatabase, event_bus: EventBus, event, payload_kwargs, table, expected
) -> None:
    await _emit(event_bus, event, make_room_message(**payload_kwargs))

    assert await _counts(store) == {t: int(t == table) for t in _TABLES}
    row = (await store.execute(f"SELECT * FROM {table}"))[0]
    assert {k: row[k] for k in expected} == expected
    # 未盖章（0）的载荷经场次管理器解析归属
    assert row["live_session_id"] == _FAKE_PK
    if payload_kwargs["message_type"] == "partner_speech":
        assert await store.execute("SELECT * FROM viewers") == [], "联动对象发言不计观众统计"


async def test_simulated_flag_flows_to_column(recorder, store: SQLiteDatabase, event_bus: EventBus) -> None:
    for content, simulated in (("真弹幕", False), ("假弹幕", True)):
        msg = make_room_message(content=content, simulated=simulated)
        await _emit(event_bus, CoreEvents.ROOM_MESSAGE_DANMAKU, msg)

    rows = await store.execute("SELECT content, simulated FROM live_chat ORDER BY id")
    assert [(r["content"], r["simulated"]) for r in rows] == [("真弹幕", 0), ("假弹幕", 1)]
    real = await store.execute("SELECT content FROM live_chat WHERE simulated=0")
    assert [r["content"] for r in real] == ["真弹幕"]


@pytest.mark.parametrize(
    ("event", "payload_kwargs", "expected"),
    [
        (
            CoreEvents.ROOM_MESSAGE_DANMAKU,
            {"message_type": "danmaku", "content": "第一条弹幕"},
            {"message_count": 1, "gift_count": 0, "replied_count": 0, "interaction_count": 1},
        ),
        (
            CoreEvents.ROOM_MESSAGE_GIFT,
            {"message_type": "gift", "gift_count": 3},
            {"message_count": 0, "gift_count": 1, "interaction_count": 1, "paid_count": 1, "paid_amount": 3000},
        ),
        # SC 与礼物同为付费行为，但不落 live_chat，不计发言
        (
            CoreEvents.ROOM_MESSAGE_SUPER_CHAT,
            {"message_type": "super_chat", "sc_amount": 99.0},
            {"message_count": 0, "interaction_count": 1, "paid_count": 1, "paid_amount": 99_000},
        ),
    ],
)
async def test_room_message_upserts_viewer_stats(
    recorder, store: SQLiteDatabase, event_bus: EventBus, event, payload_kwargs, expected
) -> None:
    user = RoomMessageUser(id="v1", name="观众甲")
    await _emit(event_bus, event, make_room_message(user=user, timestamp_ms=1_700_000_000_001, **payload_kwargs))

    (row,) = await store.execute("SELECT * FROM viewers WHERE account_id='v1'")
    assert {k: row[k] for k in expected} == expected
    assert (row["user_name"], row["last_active_ms"]) == ("观众甲", 1_700_000_000_001)
    # 明细行挂上内部观众 ID，并记下原始外部 ID 的种类
    table = {"danmaku": "live_chat", "gift": "gifts", "super_chat": "super_chats"}[payload_kwargs["message_type"]]
    (detail,) = await store.execute(f"SELECT viewer_id, id_kind FROM {table}")
    assert (detail["viewer_id"], detail["id_kind"]) == (row["id"], "account")


async def test_viewer_avatar_url_written_on_resolve_and_follows_updates(
    recorder, store: SQLiteDatabase, event_bus: EventBus
) -> None:
    """事件载荷的头像 URL 随身份解析写入观众行：建行带上、换头像跟随、空值不覆盖。"""
    url_v1 = "https://i1.hdslb.com/bfs/face/old.jpg"
    url_v2 = "https://i1.hdslb.com/bfs/face/new.jpg"
    user = RoomMessageUser(id="v1", name="观众甲", avatar_url=url_v1)
    await _emit(event_bus, CoreEvents.ROOM_MESSAGE_DANMAKU, make_room_message(user=user, timestamp_ms=1))

    (row,) = await store.execute("SELECT avatar_url FROM viewers WHERE account_id='v1'")
    assert row["avatar_url"] == url_v1

    # 同一观众换了头像：新弹幕的非空值覆盖旧值
    user = RoomMessageUser(id="v1", name="观众甲", avatar_url=url_v2)
    await _emit(event_bus, CoreEvents.ROOM_MESSAGE_DANMAKU, make_room_message(user=user, timestamp_ms=2))
    (row,) = await store.execute("SELECT avatar_url FROM viewers WHERE account_id='v1'")
    assert row["avatar_url"] == url_v2

    # 拿不到头像的来源（空串）不动既有值
    await _emit(
        event_bus,
        CoreEvents.ROOM_MESSAGE_DANMAKU,
        make_room_message(user=RoomMessageUser(id="v1", name="观众甲"), timestamp_ms=3),
    )
    (row,) = await store.execute("SELECT avatar_url FROM viewers WHERE account_id='v1'")
    assert row["avatar_url"] == url_v2


async def test_streamer_speech_persists_reply_link_and_replied_stat(
    recorder, store: SQLiteDatabase, event_bus: EventBus
) -> None:
    question = make_room_message(content="主播玩什么游戏？", message_id="msg_viewer_1")
    await _emit(event_bus, CoreEvents.ROOM_MESSAGE_DANMAKU, question)
    speech = _speech("今天玩《双人成行》！", target_user_id="tester", reply_to_message_id="msg_viewer_1")
    await _emit(event_bus, CoreEvents.STREAMER_SPEECH, speech)

    (row,) = await store.execute("SELECT * FROM live_chat WHERE message_type='speak'")
    assert (row["sender_role"], row["sender_name"], row["content"]) == ("assistant", "主播", "今天玩《双人成行》！")
    assert (row["simulated"], row["timestamp_ms"], row["live_session_id"]) == (0, 1_700_000_000_000, _FAKE_PK)
    # "主播回应了哪条弹幕"可关联查询
    joined = await store.execute(
        "SELECT a.content AS reply FROM live_chat a JOIN live_chat q ON a.reply_to_message_id = q.message_id "
        "WHERE q.message_id = 'msg_viewer_1'"
    )
    assert [r["reply"] for r in joined] == ["今天玩《双人成行》！"]

    (viewer,) = await store.execute("SELECT * FROM viewers WHERE account_id='tester'")
    assert (viewer["replied_count"], viewer["interaction_count"], viewer["message_count"]) == (1, 2, 1)

    # 回复一个从没发过言（未建档）的外部 ID：只落主播发言，不凭空建观众
    await _emit(event_bus, CoreEvents.STREAMER_SPEECH, _speech("你好陌生人", target_user_id="u_unknown"))
    assert len(await store.execute("SELECT * FROM viewers")) == 1


async def test_streamer_speech_records_which_player_it_answers(event_bus: EventBus, store: SQLiteDatabase) -> None:
    """发言事件带着本回合唯一开口的玩家 UUID：落库时按玩家表记成在回应他；玩家表里没有的不记。"""
    session_id = await store.sessions.insert_live_session(started_at_ms=1_000, kind="live")
    alex = await store.game_players.meet_player(
        game="minecraft", uuid="uuid-a", name="Alex", live_session_id=session_id, at_ms=1_100
    )
    recorder = StorageRecorder(
        event_bus=event_bus,
        chat_repo=store.chat,
        viewer_repo=store.viewers,
        event_repo=store.events,
        session_manager=FakeSessionManager(active_pk=session_id),
        game_player_repo=store.game_players,
    )
    await recorder.start()
    try:
        await _emit(
            event_bus,
            CoreEvents.STREAMER_SPEECH,
            _speech("好呀 Alex", reply_player_game="minecraft", reply_player_uuid="uuid-a"),
        )
        await _emit(
            event_bus,
            CoreEvents.STREAMER_SPEECH,
            _speech("你是谁", reply_player_game="minecraft", reply_player_uuid="uuid-nobody"),
        )
        await _emit(event_bus, CoreEvents.STREAMER_SPEECH, _speech("大家好"))
    finally:
        await recorder.stop()

    rows = await store.execute("SELECT content, reply_player_id FROM live_chat ORDER BY id")
    assert [(row["content"], row["reply_player_id"]) for row in rows] == [
        ("好呀 Alex", alex.id),
        ("你是谁", None),
        ("大家好", None),
    ]


async def test_streamer_speech_insert_failure_is_swallowed(
    recorder, store: SQLiteDatabase, event_bus: EventBus, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0
    original_insert = recorder.chat_repo.insert_live_chat

    async def flaky_insert(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("模拟 SQLite 写失败")
        return await original_insert(*args, **kwargs)

    monkeypatch.setattr(recorder.chat_repo, "insert_live_chat", flaky_insert)
    await _emit(event_bus, CoreEvents.STREAMER_SPEECH, _speech("第一次会失败"))
    await _emit(event_bus, CoreEvents.STREAMER_SPEECH, _speech("第二次应落库"))

    rows = await store.execute("SELECT content FROM live_chat WHERE message_type='speak'")
    assert [r["content"] for r in rows] == ["第二次应落库"]
    # 无回复对象的发言不建观众行
    assert await store.execute("SELECT * FROM viewers") == []


@pytest.mark.parametrize(
    ("method", "event", "payload"),
    [
        ("resolve_viewer", CoreEvents.ROOM_MESSAGE_DANMAKU, make_room_message(content="upsert 会炸")),
        ("find_viewer_id", CoreEvents.STREAMER_SPEECH, _speech("upsert 会炸", target_user_id="u_exc")),
    ],
)
async def test_viewer_upsert_failure_keeps_main_row(
    recorder, store: SQLiteDatabase, event_bus: EventBus, monkeypatch: pytest.MonkeyPatch, method, event, payload
) -> None:
    async def boom(*args, **kwargs):
        raise RuntimeError("模拟 viewers upsert 失败")

    monkeypatch.setattr(recorder.viewer_repo, method, boom)
    await _emit(event_bus, event, payload)

    assert len(await store.execute("SELECT * FROM live_chat WHERE content='upsert 会炸'")) == 1
    assert await store.execute("SELECT * FROM viewers") == []


_UID_USER = RoomMessageUser(id="1001", name="老王")
_OPEN_USER = RoomMessageUser(id="39b8fedb-60a5-4e29-ac75-b16955f7e632", name="老王", id_kind="open", open_app_id="a")


async def test_switching_source_by_default_splits_and_suggests_merge(
    recorder, store: SQLiteDatabase, event_bus: EventBus
) -> None:
    """默认配置不按昵称自动关联：换源后同名的新 ID 先成为另一位观众，挂一条并入建议等运营者确认。"""
    await _emit(event_bus, CoreEvents.ROOM_MESSAGE_DANMAKU, make_room_message(user=_UID_USER, content="一"))
    await _emit(event_bus, CoreEvents.ROOM_MESSAGE_DANMAKU, make_room_message(user=_OPEN_USER, content="二"))

    old, new = await store.execute("SELECT * FROM viewers ORDER BY id")
    assert (old["account_id"], old["open_id"], old["message_count"]) == ("1001", None, 1)
    assert (new["open_id"], new["message_count"], new["link_status"], new["link_candidate_id"]) == (
        _OPEN_USER.id,
        1,
        "pending",
        old["id"],
    )


async def test_switching_source_keeps_one_viewer_by_name_when_enabled(
    make_recorder, store: SQLiteDatabase, event_bus: EventBus
) -> None:
    """使用者打开了按昵称关联（填了时限）：LAPLACE 源给账号 uid，换到官方开放平台源后只有 open_id，
    同名、时限内 → 仍是同一位观众。"""
    await make_recorder(name_match_window_ms=90 * 86_400_000).start()
    uid_user, open_user = _UID_USER, _OPEN_USER
    await _emit(event_bus, CoreEvents.ROOM_MESSAGE_DANMAKU, make_room_message(user=uid_user, content="一"))
    await _emit(event_bus, CoreEvents.ROOM_MESSAGE_DANMAKU, make_room_message(user=open_user, content="二"))

    (viewer,) = await store.execute("SELECT * FROM viewers")
    assert (viewer["account_id"], viewer["open_id"], viewer["message_count"]) == ("1001", open_user.id, 2)
    chat = await store.execute("SELECT sender_id, viewer_id, id_kind FROM live_chat ORDER BY id")
    assert [(r["sender_id"], r["viewer_id"], r["id_kind"]) for r in chat] == [
        ("1001", viewer["id"], "account"),
        (open_user.id, viewer["id"], "open"),  # 明细保留收到时的原始外部 ID 与种类
    ]


async def test_broken_gift_does_not_block_next_write(recorder, store: SQLiteDatabase, event_bus: EventBus) -> None:
    broken = RoomMessagePayload(
        live_session_id=0,
        message_type="gift",  # type: ignore[arg-type]
        user=RoomMessageUser(id="u", name="n"),
        content="",
        gift=None,
        timestamp_ms=1,
    )
    await _emit(event_bus, CoreEvents.ROOM_MESSAGE_GIFT, broken)
    await _emit(event_bus, CoreEvents.ROOM_MESSAGE_GIFT, make_room_message(message_type="gift", gift_name="Y"))

    assert "Y" in {r["gift_name"] for r in await store.execute("SELECT gift_name FROM gifts")}


async def test_game_events_persist_with_null_empty_scene(recorder, store: SQLiteDatabase, event_bus: EventBus) -> None:
    milestone = _game("milestone", "挖到钻石了！", scene="y=-12", timestamp_ms=1_700_000_000_020)
    await _emit(event_bus, "game.milestone", milestone)
    await _emit(event_bus, "game.attention_required", _game("attention_required"))
    await _emit(event_bus, "game.error", _game("error"))

    rows = await store.execute("SELECT * FROM game_events ORDER BY id")
    assert [r["event_type"] for r in rows] == ["milestone", "attention_required", "error"]
    first = rows[0]
    assert (first["live_session_id"], first["game"], first["message"]) == (_FAKE_PK, "minecraft", "挖到钻石了！")
    assert (first["scene"], first["timestamp_ms"]) == ("y=-12", 1_700_000_000_020)
    # scene 留空落 NULL，便于区分"无场景上下文"
    assert rows[1]["scene"] is None


async def test_self_observation_persists_as_evidence_not_progress(
    recorder, store: SQLiteDatabase, event_bus: EventBus
) -> None:
    """observe self 读数落成 inventory_observed 证据行：默认进展查询不含它，核验白名单读得到。"""
    payload = GameSelfObservedPayload(
        live_session_id=0,
        game="minecraft",
        inventory=[{"item": "createaddition:copper_wire", "name": "铜线", "count": 2}],
        held="createaddition:copper_wire",
        save_id="save-a",
        save_name="测试档",
        timestamp_ms=1_700_000_000_030,
    )
    await _emit(event_bus, CoreEvents.GAME_SELF_OBSERVED, payload)
    rows = await store.execute("SELECT event_type, message, save_id FROM game_events")
    assert len(rows) == 1
    assert rows[0]["event_type"] == "inventory_observed"
    assert "铜线" in rows[0]["message"] and "×2" in rows[0]["message"]
    assert rows[0]["save_id"] == "save-a"

    assert await store.events.list_session_game_events(live_session_id=_FAKE_PK) == []
    evidence_rows = await store.events.list_session_game_events(
        live_session_id=_FAKE_PK, event_types=("inventory_observed",)
    )
    assert [row.event_type for row in evidence_rows] == ["inventory_observed"]


async def test_game_events_keep_save_reported_by_publisher(
    recorder, store: SQLiteDatabase, event_bus: EventBus
) -> None:
    """发布方填的存档原样落库；不分存档的游戏不填，落空串。"""
    await _emit(event_bus, "game.milestone", _game("milestone", save_id="ab12", save_name="新的世界"))
    await _emit(event_bus, "game.milestone", _game("milestone"))

    rows = await store.execute("SELECT save_id, save_name FROM game_events ORDER BY id")
    assert [(r["save_id"], r["save_name"]) for r in rows] == [("ab12", "新的世界"), ("", "")]


async def test_place_marks_land_as_place_rows_and_stay_out_of_game_progress(
    recorder, store: SQLiteDatabase, event_bus: EventBus
) -> None:
    """地点动静落成 place_* 行，只给下播整理认地点；按场读游戏进展、按类型计数都不含它们。"""
    await _emit(event_bus, "game.milestone", _game("milestone", "灯塔盖好了", timestamp_ms=1_000))
    near = GamePlacePayload(game="minecraft", kind="near", place="灯塔", distance=7, save_id="a", timestamp_ms=2_000)
    await _emit(event_bus, CoreEvents.GAME_PLACE_NOTED, near)
    await _emit(
        event_bus,
        CoreEvents.GAME_PLACE_NOTED,
        GamePlacePayload(game="minecraft", kind="remembered", place="家", timestamp_ms=3_000),
    )

    marks = await store.events.list_session_place_marks(live_session_id=_FAKE_PK)
    assert [(m.kind, m.place, m.distance, m.save_id) for m in marks] == [
        ("near", "灯塔", 7, "a"),
        ("remembered", "家", None, ""),
    ]
    progress = await store.events.list_session_game_events(live_session_id=_FAKE_PK)
    assert [record.message for record in progress] == ["灯塔盖好了"]
    counts = await store.events.count_game_events_by_type(live_session_ids=[_FAKE_PK])
    assert [(count.event_type, count.n) for count in counts] == [("milestone", 1)]


def _task(task_id: str, status: str, **kwargs: Any) -> TaskChangedPayload:
    kwargs.setdefault("source", "agent")
    kwargs.setdefault("executor", "minecraft")
    return TaskChangedPayload(task_id=task_id, status=status, initiator="streamer", **kwargs)


async def test_delegation_accept_and_end_land_as_paired_rows_outside_game_progress(
    recorder, store: SQLiteDatabase, event_bus: EventBus
) -> None:
    """委派的受理与终态各落一行、按任务号配成一条记录，记下发起方；受理行只存发起方原话，附带的来源对话
    （观众昵称、弹幕原话）不落库；过程变化、停滞提醒与 provider 型任务不落；
    委派记录不算游戏进展、不进按类型计数（不进记忆检索见记忆索引的白名单测试）。"""
    own = "把营地的门装好" + "，门外垫平" * 60
    instruction = f'[本次目标]\n{own}\n\n[来源对话：逐字引用]\n[{{"content": "观众甲: 要橡木门"}}]'
    await _emit(
        event_bus,
        CoreEvents.TASK_CHANGED,
        _task("deleg_1", "accepted", snapshot={"instruction": instruction, "own_words": own}, timestamp_ms=1_000),
    )
    await _emit(
        event_bus,
        CoreEvents.TASK_CHANGED,
        _task("deleg_1", "waiting_for_decision", summary="卡住了", timestamp_ms=1_500),
    )
    await _emit(
        event_bus,
        CoreEvents.TASK_CHANGED,
        _task("deleg_1", "running", alert=True, summary="很久没进展", timestamp_ms=1_600),
    )
    await _emit(event_bus, CoreEvents.TASK_CHANGED, _task("goal-9", "succeeded", source="provider", timestamp_ms=1_700))
    await _emit(
        event_bus,
        CoreEvents.TASK_CHANGED,
        _task("deleg_1", "undelivered", summary="停了但没交付结果；停下前最后一句：门装好了吧", timestamp_ms=2_000),
    )
    await _emit(event_bus, "game.milestone", _game("milestone", "门装好了", timestamp_ms=1_800))

    [record] = await store.events.list_session_delegations(live_session_id=_FAKE_PK)
    assert record.model_dump() == {
        "live_session_id": _FAKE_PK,
        "task_id": "deleg_1",
        "game": "minecraft",
        "initiator": "streamer",
        "instruction": own,
        "status": "undelivered",
        "summary": "停了但没交付结果；停下前最后一句：门装好了吧",
        "started_ms": 1_000,
        "ended_ms": 2_000,
    }
    progress = await store.events.list_session_game_events(live_session_id=_FAKE_PK)
    assert [row.message for row in progress] == ["门装好了"]
    counts = await store.events.count_game_events_by_type(live_session_ids=[_FAKE_PK])
    assert [(count.event_type, count.n) for count in counts] == [("milestone", 1)]
    stored = [row["message"] for row in await store.execute("SELECT message FROM game_events")]
    assert not any("观众甲" in message for message in stored), "来源对话不落库"


async def test_startup_marks_leftover_open_delegations_interrupted(make_recorder, store: SQLiteDatabase) -> None:
    """上一个进程留下的、还挂着受理的委派：落库器一启动就记成被打断（续播、开新场、收尾残留场都一样）。"""
    await store.events.insert_delegation_event(
        live_session_id=_FAKE_PK,
        game="minecraft",
        task_id="deleg_left",
        kind="accepted",
        text="把门装好",
        timestamp_ms=1_000,
        initiator="planner-react",
    )
    recorder = make_recorder()
    await recorder.start()

    [record] = await store.events.list_session_delegations(live_session_id=_FAKE_PK)
    assert (record.status, record.summary) == ("interrupted", "重启前在做，被打断了，做到哪不确定")


async def test_undelivered_report_is_left_to_the_delegation_recorder(
    recorder, store: SQLiteDatabase, event_bus: EventBus
) -> None:
    """ "停了没交付"的代发上报不落成游戏事件行（委派记录里有终态行）；交付与卡住的上报照常落。"""
    await _emit(event_bus, "game.report", _game("report", "游戏那边停了，没交付结果", report_kind="undelivered"))
    await _emit(event_bus, "game.report", _game("report", "门装好了", report_kind="delivery"))

    rows = await store.execute("SELECT event_type, message FROM game_events")
    assert [(row["event_type"], row["message"]) for row in rows] == [("report", "门装好了")]


async def test_game_event_write_failure_is_swallowed(
    recorder, store: SQLiteDatabase, event_bus: EventBus, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(**kwargs):
        raise RuntimeError("db locked")

    monkeypatch.setattr(recorder.event_repo, "insert_game_event", boom)
    await _emit(event_bus, "game.error", _game("error", "写入会炸"))
    assert (await _counts(store))["game_events"] == 0


_ALL_EVENTS = [
    (CoreEvents.ROOM_MESSAGE_DANMAKU, make_room_message(content="弹幕")),
    (CoreEvents.ROOM_MESSAGE_GIFT, make_room_message(message_type="gift")),
    (CoreEvents.STREAMER_SPEECH, _speech("发言")),
    ("game.milestone", _game("milestone")),
]


async def _seed_live_session(store: SQLiteDatabase, session_id: int) -> None:
    """造一场正式场（kind='live'）：来访链只认正式场，测试里先落场次行。"""
    await store.execute(
        "INSERT INTO live_sessions(id, stream_id, platform, started_at_ms, kind, updated_at_ms)"
        " VALUES (?, '', 'bilibili', ?, 'live', ?)",
        (session_id, 1_700_000_000_000, 1_700_000_000_000),
    )


async def test_enter_event_persists_visit_and_counts_session(
    recorder, store: SQLiteDatabase, event_bus: EventBus
) -> None:
    """进房事件落 viewer_visits 明细并计入来访场次（每次一行；沉默到场者也有来访痕迹）。"""
    await _seed_live_session(store, _FAKE_PK)
    await _emit(event_bus, CoreEvents.ROOM_MESSAGE_ENTER, make_room_message(message_type="enter"))
    visits = await store.execute("SELECT live_session_id, viewer_id, simulated FROM viewer_visits")
    assert len(visits) == 1
    assert visits[0]["live_session_id"] == _FAKE_PK
    assert visits[0]["viewer_id"] is not None
    assert visits[0]["simulated"] == 0
    viewer = await store.viewers.get_viewer(viewer_id=int(visits[0]["viewer_id"]))
    assert viewer is not None
    assert viewer.sessions_count == 1
    assert viewer.last_session_id == _FAKE_PK
    assert viewer.prev_seen_ms is None  # 建档与首笔进房同毫秒，"上次来访"保持未知
    # 进房不写 live_chat 等原有明细表
    assert set((await _counts(store)).values()) == {0}


async def test_enter_twice_persists_two_visit_rows(recorder, store: SQLiteDatabase, event_bus: EventBus) -> None:
    """同观众同场两次进房落两行（写入层不去重）；来访场次不重复计次。"""
    await _seed_live_session(store, _FAKE_PK)
    await _emit(event_bus, CoreEvents.ROOM_MESSAGE_ENTER, make_room_message(message_type="enter", timestamp_ms=1_000))
    await _emit(
        event_bus,
        CoreEvents.ROOM_MESSAGE_ENTER,
        make_room_message(message_type="enter", timestamp_ms=2_000),
    )
    rows = await store.execute("SELECT timestamp_ms FROM viewer_visits ORDER BY timestamp_ms")
    assert [row["timestamp_ms"] for row in rows] == [1_000, 2_000]
    viewer = await store.execute("SELECT sessions_count, last_session_id FROM viewers")
    assert viewer[0]["sessions_count"] == 1
    assert viewer[0]["last_session_id"] == _FAKE_PK


async def test_enter_then_danmaku_same_session_counts_once(
    recorder, store: SQLiteDatabase, event_bus: EventBus
) -> None:
    """同场先进房后发言：来访只计一次（last_session_id 天然去重），发言另计发言数。"""
    await _seed_live_session(store, _FAKE_PK)
    user = RoomMessageUser(id="v1", name="观众甲")
    await _emit(
        event_bus,
        CoreEvents.ROOM_MESSAGE_ENTER,
        make_room_message(user=user, timestamp_ms=1_700_000_000_001, message_type="enter"),
    )
    await _emit(
        event_bus,
        CoreEvents.ROOM_MESSAGE_DANMAKU,
        make_room_message(user=user, timestamp_ms=1_700_000_000_002, content="来了"),
    )
    (row,) = await store.execute("SELECT sessions_count, last_session_id, message_count FROM viewers")
    assert (row["sessions_count"], row["last_session_id"], row["message_count"]) == (1, _FAKE_PK, 1)


async def test_like_event_persists_like_and_counts_session(
    recorder, store: SQLiteDatabase, event_bus: EventBus
) -> None:
    """点赞事件落 viewer_likes 明细、like_count 按聚合次数累加并计入来访场次。"""
    await _seed_live_session(store, _FAKE_PK)
    await _emit(event_bus, CoreEvents.ROOM_MESSAGE_LIKE, make_room_message(message_type="like", like_num=3))
    rows = await store.execute("SELECT live_session_id, viewer_id, like_num, simulated FROM viewer_likes")
    assert len(rows) == 1
    assert rows[0]["live_session_id"] == _FAKE_PK
    assert rows[0]["like_num"] == 3
    assert rows[0]["simulated"] == 0
    viewer = await store.viewers.get_viewer(viewer_id=int(rows[0]["viewer_id"]))
    assert viewer is not None
    assert viewer.like_count == 3
    assert viewer.sessions_count == 1
    assert viewer.last_session_id == _FAKE_PK
    # 点赞不写 live_chat 等原有明细表
    assert set((await _counts(store)).values()) == {0}


async def test_like_without_payload_is_skipped(recorder, store: SQLiteDatabase, event_bus: EventBus) -> None:
    """like 事件缺结构化载荷（采集器层没补上）时跳过明细落库与计数，不产生半行。

    身份解析发生在类型分支之前（与礼物缺载荷同机制）：观众行已建档不算缺陷，
    断言点是点赞明细与计数不落。
    """
    payload = RoomMessagePayload(
        live_session_id=_FAKE_PK,
        message_type="like",
        platform="bilibili",
        user=RoomMessageUser(id="tester", name="测试观众"),
        content="",
    )
    await _emit(event_bus, CoreEvents.ROOM_MESSAGE_LIKE, payload)
    assert (await store.execute("SELECT COUNT(*) AS n FROM viewer_likes"))[0]["n"] == 0
    (row,) = await store.execute("SELECT like_count, sessions_count FROM viewers")
    assert (row["like_count"], row["sessions_count"]) == (0, 0)


async def test_nothing_persists_without_any_attributable_session(
    make_recorder, store: SQLiteDatabase, event_bus
) -> None:
    """一场都没结束过（没有可归属的场次）：消息只在内存流转，全部类型都不落库。"""
    await make_recorder(pk=None).start()
    for event, payload in _ALL_EVENTS:
        await _emit(event_bus, event, payload)
    assert set((await _counts(store)).values()) == {0}


async def test_post_session_speech_lands_in_last_ended_session(store: SQLiteDatabase, event_bus: EventBus) -> None:
    """场后发言（上一场已结束、本场未开）落进刚结束的那一场，不再凭空消失。

    走真实装配：盖章拦截器 + StorageRecorder + LiveSessionManager——收播道别
    与场后观众消息记成 0 时会被落库路径整体跳过，统计里凭空少一段。
    """
    manager = LiveSessionManager(store.sessions, store.chat, event_bus, platform="bilibili")
    await manager.start()
    event_bus.add_interceptor(SessionStampInterceptor(manager))
    recorder = StorageRecorder(
        event_bus=event_bus,
        chat_repo=store.chat,
        viewer_repo=store.viewers,
        event_repo=store.events,
        session_manager=manager,
    )
    await recorder.start()
    try:
        pk = await manager.open_session(kind="live")
        await _emit(event_bus, CoreEvents.ROOM_MESSAGE_DANMAKU, make_room_message(content="播中弹幕"))
        await manager.close_session()
        await event_bus.wait_until_drained()

        # 场后：上一场已结束、本场未开——道别发言归刚结束的那一场
        await _emit(event_bus, CoreEvents.STREAMER_SPEECH, _speech("今晚就到这儿吧"))

        rows = await store.execute(
            "SELECT live_session_id, content FROM live_chat WHERE message_type='speak' ORDER BY id"
        )
        assert [(r["live_session_id"], r["content"]) for r in rows] == [(pk, "今晚就到这儿吧")]
        # 播中那条弹幕仍归本场，不受场后归属影响
        chat = await store.execute("SELECT live_session_id, content FROM live_chat WHERE message_type='danmaku'")
        assert [(r["live_session_id"], r["content"]) for r in chat] == [(pk, "播中弹幕")]
    finally:
        await recorder.stop()


async def test_repeated_start_then_stop_unsubscribes_everything(
    make_recorder, store: SQLiteDatabase, event_bus
) -> None:
    recorder = make_recorder()
    await recorder.start()
    await recorder.start()
    await recorder.stop()
    for event, payload in _ALL_EVENTS:
        await _emit(event_bus, event, payload)
    assert set((await _counts(store)).values()) == {0}


async def test_dimension_changed_body_event_persists_to_game_events(
    recorder: StorageRecorder,
    store: SQLiteDatabase,
    event_bus: EventBus,
) -> None:
    """三层身体事件 game.body.dimension_changed 显式落入 game_events，可供概览与整理证源读取。"""
    payload = BodyEventPayload(
        game="minecraft",
        kind="dimension_changed",
        summary="从主世界到了下界",
        occurred_at_ms=1_700_000_500_000,
        timestamp_ms=1_700_000_501_000,
    )
    await _emit(event_bus, CoreEvents.GAME_BODY_DIMENSION_CHANGED, payload)

    rows = await store.events.list_session_game_events(live_session_id=_FAKE_PK)
    assert len(rows) == 1
    assert (rows[0].game, rows[0].event_type, rows[0].message, rows[0].timestamp_ms) == (
        "minecraft",
        "dimension_changed",
        "从主世界到了下界",
        1_700_000_500_000,
    )
    sampled = await store.events.list_session_game_events_sampled(live_session_id=_FAKE_PK)
    assert len(sampled) == 1 and sampled[0].event_type == "dimension_changed"


async def test_others_things_stored_and_items_tossed_persist_as_item_delivery(
    recorder: StorageRecorder,
    store: SQLiteDatabase,
    event_bus: EventBus,
) -> None:
    """往他人容器存物（stored，含嵌套 details 形态）与朝玩家扔出物品落库 item_delivery；取/拆/改不落库。"""
    # 1. 顶层 action="stored" → 落 item_delivery，带 save_id / save_name / occurred_at_ms
    await _emit(
        event_bus,
        CoreEvents.GAME_BODY_OTHERS_THINGS_TOUCHED,
        BodyEventPayload(
            game="sandbox_world",
            kind="others_things_touched",
            summary="往 PlayerA 放的木桶存进了 1 个钻石",
            occurred_at_ms=1_700_000_600_000,
            timestamp_ms=1_700_000_600_500,
            save_id="save-1",
            save_name="联机一档",
            details={"action": "stored"},
        ),
    )
    # 2. 兼容嵌套 others_things.action="stored" → 同样落 item_delivery
    await _emit(
        event_bus,
        CoreEvents.GAME_BODY_OTHERS_THINGS_TOUCHED,
        BodyEventPayload(
            game="sandbox_world",
            kind="others_things_touched",
            summary="往 PlayerB 放的箱子存进了 2 个铁锭",
            occurred_at_ms=1_700_000_610_000,
            timestamp_ms=1_700_000_610_500,
            save_id="save-1",
            save_name="联机一档",
            details={"others_things": {"action": "stored"}},
        ),
    )
    # 3. 非 stored（取物 / 拆块 / 改动 / 无明细）一律不落 item_delivery
    for details in (
        {"action": "took"},
        {"action": "broke"},
        {"others_things": {"action": "changed"}},
        {},
    ):
        await _emit(
            event_bus,
            CoreEvents.GAME_BODY_OTHERS_THINGS_TOUCHED,
            BodyEventPayload(
                game="sandbox_world",
                kind="others_things_touched",
                summary="从 PlayerA 放的箱子拿了 1 个木板",
                occurred_at_ms=1_700_000_620_000,
                save_id="save-1",
                save_name="联机一档",
                details=details,
            ),
        )
    # 4. 扔出物品事件 game.body.items_tossed → 落 item_delivery
    await _emit(
        event_bus,
        CoreEvents.GAME_BODY_ITEMS_TOSSED,
        BodyEventPayload(
            game="sandbox_world",
            kind="items_tossed",
            summary="朝 PlayerA 扔出了 3 个钻石",
            occurred_at_ms=1_700_000_630_000,
            timestamp_ms=1_700_000_630_500,
            save_id="save-1",
            save_name="联机一档",
            details={"items_tossed": {"target": "PlayerA", "count": 3}},
        ),
    )

    rows = await store.events.list_session_game_events(live_session_id=_FAKE_PK)
    assert [(r.game, r.event_type, r.message, r.timestamp_ms, r.save_id, r.save_name) for r in rows] == [
        (
            "sandbox_world",
            "item_delivery",
            "往 PlayerA 放的木桶存进了 1 个钻石",
            1_700_000_600_000,
            "save-1",
            "联机一档",
        ),
        (
            "sandbox_world",
            "item_delivery",
            "往 PlayerB 放的箱子存进了 2 个铁锭",
            1_700_000_610_000,
            "save-1",
            "联机一档",
        ),
        ("sandbox_world", "item_delivery", "朝 PlayerA 扔出了 3 个钻石", 1_700_000_630_000, "save-1", "联机一档"),
    ]


async def test_stop_unsubscribes_item_delivery_body_events(
    make_recorder,
    store: SQLiteDatabase,
    event_bus: EventBus,
) -> None:
    """stop() 成对清理两个物品交付身体事件订阅，停机后再发事件不写库。"""
    recorder = make_recorder()
    await recorder.start()
    await recorder.stop()
    await _emit(
        event_bus,
        CoreEvents.GAME_BODY_OTHERS_THINGS_TOUCHED,
        BodyEventPayload(
            game="sandbox_world",
            kind="others_things_touched",
            summary="停机后存入",
            details={"action": "stored"},
        ),
    )
    await _emit(
        event_bus,
        CoreEvents.GAME_BODY_ITEMS_TOSSED,
        BodyEventPayload(
            game="sandbox_world",
            kind="items_tossed",
            summary="停机后扔出",
        ),
    )
    assert await store.events.list_session_game_events(live_session_id=_FAKE_PK) == []


async def test_provider_task_succeeded_persists_deduped_and_skips_noise(
    recorder: StorageRecorder,
    store: SQLiteDatabase,
    event_bus: EventBus,
) -> None:
    """provider 型 task.changed 终态 succeeded 经去重降噪落库为 task_succeeded，空摘要/失败/告警/非游戏归属不落库。"""
    # 带 purpose + summary 的单步成功（如 use / fish / drop）落库，归属 game=initiator
    await _emit(
        event_bus,
        CoreEvents.TASK_CHANGED,
        TaskChangedPayload(
            task_id="maicraft-goal-1",
            status="succeeded",
            summary="钓到了 1 条鳕鱼",
            initiator="minecraft",
            executor="maicraft",
            source="provider",
            snapshot={"ability": "maicraft:fish", "purpose": "在河边钓鱼", "save_id": "s1", "save_name": "生存档"},
            timestamp_ms=10_000,
        ),
    )
    # 短窗内完全相同的重复成功去重折叠
    await _emit(
        event_bus,
        CoreEvents.TASK_CHANGED,
        TaskChangedPayload(
            task_id="maicraft-goal-2",
            status="succeeded",
            summary="钓到了 1 条鳕鱼",
            initiator="minecraft",
            executor="maicraft",
            source="provider",
            snapshot={"ability": "maicraft:fish", "purpose": "在河边钓鱼", "save_id": "s1", "save_name": "生存档"},
            timestamp_ms=15_000,
        ),
    )
    # 另一个存档同时拿到同样的东西，两条证据要分开保留。
    await _emit(
        event_bus,
        CoreEvents.TASK_CHANGED,
        TaskChangedPayload(
            task_id="maicraft-goal-other",
            status="succeeded",
            summary="钓到了 1 条鳕鱼",
            initiator="minecraft",
            executor="maicraft",
            source="provider",
            snapshot={"ability": "maicraft:fish", "purpose": "在河边钓鱼", "save_id": "s2"},
            timestamp_ms=15_001,
        ),
    )
    # 超过去重窗或不同内容的成功照常落库（仅 summary 无 purpose）
    await _emit(
        event_bus,
        CoreEvents.TASK_CHANGED,
        TaskChangedPayload(
            task_id="maicraft-goal-3",
            status="succeeded",
            summary="对动力合成器使用成功，放入 1 个铁锭",
            initiator="minecraft",
            executor="maicraft",
            source="provider",
            snapshot={"ability": "maicraft:use"},
            timestamp_ms=25_000,
        ),
    )
    # 噪声与非游戏归属过滤：空摘要、TaskRecords 占位文案、非 succeeded、alert=True 与 streamer 归属均不落库
    for noisy in (
        TaskChangedPayload(
            task_id="g-empty",
            status="succeeded",
            summary="",
            snapshot={"purpose": "要做出四件成品"},
            initiator="minecraft",
            executor="maicraft",
            source="provider",
            timestamp_ms=30_000,
        ),
        TaskChangedPayload(
            task_id="g-synth",
            status="succeeded",
            summary="状态变化 running -> succeeded",
            initiator="minecraft",
            executor="maicraft",
            source="provider",
            timestamp_ms=31_000,
        ),
        TaskChangedPayload(
            task_id="g-fail",
            status="failed",
            summary="使用失败",
            initiator="minecraft",
            executor="maicraft",
            source="provider",
            timestamp_ms=32_000,
        ),
        TaskChangedPayload(
            task_id="g-alert",
            status="succeeded",
            summary="告警",
            initiator="minecraft",
            executor="maicraft",
            source="provider",
            alert=True,
            timestamp_ms=33_000,
        ),
        TaskChangedPayload(
            task_id="s-non-game",
            status="succeeded",
            summary="后台整理完成",
            initiator="streamer",
            executor="internal_provider",
            source="provider",
            timestamp_ms=34_000,
        ),
    ):
        await _emit(event_bus, CoreEvents.TASK_CHANGED, noisy)

    rows = await store.events.list_session_game_events(live_session_id=_FAKE_PK)
    assert [(r.game, r.event_type, r.message, r.save_id, r.save_name) for r in rows] == [
        ("minecraft", "task_succeeded", "结果：钓到了 1 条鳕鱼｜目的：在河边钓鱼", "s1", "生存档"),
        ("minecraft", "task_succeeded", "结果：钓到了 1 条鳕鱼｜目的：在河边钓鱼", "s2", ""),
        ("minecraft", "task_succeeded", "结果：对动力合成器使用成功，放入 1 个铁锭", "", ""),
    ]


# -------------------- live.ended 走总线：下播清理与接管 --------------------


async def _masked_speech_rows(store: SQLiteDatabase) -> list[str]:
    return [row["content"] for row in await store.execute("SELECT content FROM live_chat ORDER BY id")]


async def test_live_ended_event_clears_session_masks(event_bus: EventBus, store: SQLiteDatabase, tmp_path) -> None:
    """live.ended 经总线到达：默认下播清遮名，之后的台词里同一昵称不再被遮成"一位观众"。"""
    privacy = PrivacyService(store.manager, db_path=store.db_path, key_path=tmp_path / "secrets" / "forget.key")
    recorder = StorageRecorder(
        event_bus=event_bus,
        chat_repo=store.chat,
        viewer_repo=store.viewers,
        event_repo=store.events,
        session_manager=FakeSessionManager(active_pk=_FAKE_PK),
        privacy=privacy,
    )
    await recorder.start()
    try:
        privacy.add_masked_name("观众甲")
        await _emit(event_bus, CoreEvents.STREAMER_SPEECH, _speech("谢谢观众甲的陪伴"))
        assert await _masked_speech_rows(store) == ["谢谢一位观众的陪伴"]

        await _emit(event_bus, CoreEvents.LIVE_ENDED, LiveEndedPayload(live_session_id=_FAKE_PK))
        await _emit(event_bus, CoreEvents.STREAMER_SPEECH, _speech("下场再见观众甲"))
    finally:
        await recorder.stop()

    assert await _masked_speech_rows(store) == ["谢谢一位观众的陪伴", "下场再见观众甲"]


async def test_live_ended_keeps_masks_when_streamer_agent_takes_over_cleanup(
    event_bus: EventBus, store: SQLiteDatabase, tmp_path
) -> None:
    """主播 Agent 运行时接管（set_cleanup_on_live_ended(False)）：live.ended 只记录，不提前清遮名。"""
    privacy = PrivacyService(store.manager, db_path=store.db_path, key_path=tmp_path / "secrets" / "forget.key")
    recorder = StorageRecorder(
        event_bus=event_bus,
        chat_repo=store.chat,
        viewer_repo=store.viewers,
        event_repo=store.events,
        session_manager=FakeSessionManager(active_pk=_FAKE_PK),
        privacy=privacy,
    )
    recorder.set_cleanup_on_live_ended(False)
    await recorder.start()
    try:
        privacy.add_masked_name("观众甲")
        await _emit(event_bus, CoreEvents.STREAMER_SPEECH, _speech("谢谢观众甲的陪伴"))
        assert await _masked_speech_rows(store) == ["谢谢一位观众的陪伴"]

        await _emit(event_bus, CoreEvents.LIVE_ENDED, LiveEndedPayload(live_session_id=_FAKE_PK))
        await _emit(event_bus, CoreEvents.STREAMER_SPEECH, _speech("下场再见观众甲"))
    finally:
        await recorder.stop()

    # 接管模式下遮名要留到最后一句台词落库之后，由主播 Agent 自己调 finish_stream_end 清
    assert await _masked_speech_rows(store) == ["谢谢一位观众的陪伴", "下场再见一位观众"]
