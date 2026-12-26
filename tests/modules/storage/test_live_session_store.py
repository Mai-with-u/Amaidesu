"""live_sessions 写链（一行 = 一场直播）：开行、心跳、结算、重命名、级联删除、列表筛选与后台心跳落库"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

from src.agents.streamer.background import BackgroundMaintainer
from src.agents.streamer.room_state import RoomState
from src.modules.storage.database import SQLiteDatabase
from src.agents.streamer.config import StreamerBackgroundConfig


class _FakeSessionManager:
    def __init__(self, pk: int) -> None:
        self._pk = pk

    async def resolve_pk(self) -> int:
        return self._pk


async def _chat(store: SQLiteDatabase, live_session_id: int, ts: int, content: str = "hi") -> None:
    await store.chat.insert_live_chat(
        live_session_id=live_session_id, timestamp_ms=ts, sender_role="viewer", content=content, message_type="danmaku"
    )


async def test_session_row_lifecycle(store: SQLiteDatabase) -> None:
    sessions = store.sessions
    pk = await sessions.insert_live_session(
        stream_id="room-1", platform="bilibili", started_at_ms=1_000, title="晚间场", source="manual"
    )
    row = await sessions.get_live_session(live_session_id=pk)
    assert (row.stream_id, row.platform, row.title, row.source) == (
        "room-1",
        "bilibili",
        "晚间场",
        "manual",
    )
    assert (row.started_at_ms, row.ended_at_ms) == (1_000, None)  # NULL = 进行中

    # 心跳只更新已存在行，不覆盖开行字段；行不存在返回 False 且不建行
    stats = {"heat": 3, "viewer_count": 42, "audience_total": 500, "updated_at_ms": 6_000}
    assert await sessions.update_live_session_stats(live_session_id=pk, **stats) is True
    row = await sessions.get_live_session(live_session_id=pk)
    assert (row.heat, row.viewer_count, row.audience_total, row.updated_at_ms) == (3, 42, 500, 6_000)
    assert row.started_at_ms == 1_000
    assert await sessions.update_live_session_stats(live_session_id=999_999, **stats) is False
    assert len(await store.execute("SELECT * FROM live_sessions")) == 1

    # 结算幂等：重复结算不覆盖首次结束时间
    assert await sessions.close_live_session(live_session_id=pk, ended_at_ms=9_000) is True
    assert await sessions.close_live_session(live_session_id=pk, ended_at_ms=12_000) is False
    assert (await sessions.get_live_session(live_session_id=pk)).ended_at_ms == 9_000
    assert await sessions.close_live_session(live_session_id=424_242, ended_at_ms=9_000) is False


async def test_rename_session_title(store: SQLiteDatabase) -> None:
    sessions = store.sessions
    pk = await sessions.insert_live_session(started_at_ms=1_000, title="旧标题")
    assert await sessions.update_live_session_title(live_session_id=pk, title="新标题", updated_at_ms=2_000) is True
    row = await sessions.get_live_session(live_session_id=pk)
    assert (row.title, row.updated_at_ms) == ("新标题", 2_000)

    # None 清除标题；行不存在返回 False 且不建行
    assert await sessions.update_live_session_title(live_session_id=pk, title=None, updated_at_ms=3_000) is True
    assert (await sessions.get_live_session(live_session_id=pk)).title is None
    assert await sessions.update_live_session_title(live_session_id=999_999, title="x", updated_at_ms=4_000) is False
    assert len(await store.execute("SELECT * FROM live_sessions")) == 1


async def test_count_details_and_cascade_delete(store: SQLiteDatabase) -> None:
    pk = await store.sessions.insert_live_session(started_at_ms=1_000)
    await _chat(store, pk, 1_100)
    await store.chat.insert_gift(
        live_session_id=pk, timestamp_ms=1_200, user_id="u1", user_name="观众", gift_name="小星星", quantity=1
    )
    assert await store.chat.count_session_details(live_session_id=pk) == 2

    other = await store.sessions.insert_live_session(started_at_ms=2_000)
    await _chat(store, other, 2_100, "keep")
    assert await store.sessions.delete_live_session(live_session_id=pk) is True
    assert await store.sessions.get_live_session(live_session_id=pk) is None
    assert [r["content"] for r in await store.execute("SELECT content FROM live_chat")] == ["keep"]


async def test_session_feed_totals(store: SQLiteDatabase) -> None:
    """本场累计三计数：发言=assistant 行；弹幕排除模拟注入；金额按币种合并 gifts 与 SC。"""
    pk = await store.sessions.insert_live_session(started_at_ms=1_000)
    other = await store.sessions.insert_live_session(started_at_ms=2_000)

    # 发言 2 条（assistant）+ 真实弹幕 1 条 + 模拟弹幕 1 条（不计）
    for ts, role, msg_type, simulated in [
        (1_100, "assistant", "speak", False),
        (1_150, "assistant", "speak", False),
        (1_200, "viewer", "danmaku", False),
        (1_250, "viewer", "danmaku", True),
    ]:
        await store.chat.insert_live_chat(
            live_session_id=pk,
            timestamp_ms=ts,
            sender_role=role,
            content="hi",
            message_type=msg_type,
            simulated=simulated,
        )
    # 礼物：金瓜子 1000；另一场礼物 500 不串场
    await store.chat.insert_gift(
        live_session_id=pk,
        timestamp_ms=1_300,
        user_id="u1",
        user_name="观众",
        gift_name="小星星",
        quantity=1,
        total_price=1_000,
        currency="bilibili_gold_coin",
    )
    await store.chat.insert_gift(
        live_session_id=other,
        timestamp_ms=2_100,
        user_id="u2",
        user_name="路人",
        gift_name="辣条",
        quantity=1,
        total_price=500,
        currency="bilibili_gold_coin",
    )
    # SC：金瓜子 30_000（=30 元）；银瓜子免费礼物计入金额分组但不进人民币折算
    await store.chat.insert_super_chat(
        live_session_id=pk,
        timestamp_ms=1_400,
        user_id="u1",
        user_name="观众",
        message="冲",
        total_price=30_000,
        currency="bilibili_gold_coin",
    )
    await store.chat.insert_gift(
        live_session_id=pk,
        timestamp_ms=1_500,
        user_id="u1",
        user_name="观众",
        gift_name="辣条",
        quantity=1,
        total_price=100,
        currency="bilibili_silver_coin",
    )

    totals = await store.chat.session_feed_totals(live_session_id=pk)
    assert totals["speech_count"] == 2
    assert totals["danmaku_count"] == 1
    assert totals["paid_total_by_currency"] == {"bilibili_gold_coin": 31_000, "bilibili_silver_coin": 100}
    # 场次隔离：另一场只有自己的礼物
    assert (await store.chat.session_feed_totals(live_session_id=other))["paid_total_by_currency"] == {
        "bilibili_gold_coin": 500
    }

    # 不存在的场次：全零空金额
    assert await store.chat.session_feed_totals(live_session_id=999_999) == {
        "speech_count": 0,
        "danmaku_count": 0,
        "paid_total_by_currency": {},
    }


async def test_session_feed_totals_batch_matches_single_totals(store: SQLiteDatabase) -> None:
    """批量版与单场版同口径逐场返回；无明细行的场次三项为零/空；空入参返回空表。"""
    pk = await store.sessions.insert_live_session(started_at_ms=1_000)
    other = await store.sessions.insert_live_session(started_at_ms=2_000)
    empty = await store.sessions.insert_live_session(started_at_ms=3_000)

    # 发言 1 条 + 真实弹幕 1 条 + 模拟弹幕 1 条（不计）；另一场只发弹幕
    for sid, ts, role, msg_type, simulated in [
        (pk, 1_100, "assistant", "speak", False),
        (pk, 1_200, "viewer", "danmaku", False),
        (pk, 1_250, "viewer", "danmaku", True),
        (other, 2_100, "viewer", "danmaku", False),
    ]:
        await store.chat.insert_live_chat(
            live_session_id=sid,
            timestamp_ms=ts,
            sender_role=role,
            content="hi",
            message_type=msg_type,
            simulated=simulated,
        )
    # 礼物与 SC 各计入金额分组：金瓜子可折算，银瓜子只入分组不进人民币
    await store.chat.insert_gift(
        live_session_id=pk,
        timestamp_ms=1_300,
        user_id="u1",
        user_name="观众",
        gift_name="小星星",
        quantity=1,
        total_price=1_000,
        currency="bilibili_gold_coin",
    )
    await store.chat.insert_super_chat(
        live_session_id=pk,
        timestamp_ms=1_400,
        user_id="u1",
        user_name="观众",
        message="冲",
        total_price=30_000,
        currency="bilibili_gold_coin",
    )
    await store.chat.insert_gift(
        live_session_id=pk,
        timestamp_ms=1_500,
        user_id="u1",
        user_name="观众",
        gift_name="辣条",
        quantity=1,
        total_price=100,
        currency="bilibili_silver_coin",
    )
    await store.chat.insert_gift(
        live_session_id=other,
        timestamp_ms=2_200,
        user_id="u2",
        user_name="路人",
        gift_name="辣条",
        quantity=1,
        total_price=500,
        currency="bilibili_gold_coin",
    )

    totals = await store.chat.session_feed_totals_batch(live_session_ids=[pk, other, empty])
    assert totals[pk] == {
        "speech_count": 1,
        "danmaku_count": 1,
        "paid_total_by_currency": {"bilibili_gold_coin": 31_000, "bilibili_silver_coin": 100},
    }
    assert totals[other] == {
        "speech_count": 0,
        "danmaku_count": 1,
        "paid_total_by_currency": {"bilibili_gold_coin": 500},
    }
    assert totals[empty] == {"speech_count": 0, "danmaku_count": 0, "paid_total_by_currency": {}}
    assert await store.chat.session_feed_totals_batch(live_session_ids=[]) == {}


async def test_list_dangling_live_sessions_returns_unclosed(store: SQLiteDatabase) -> None:
    await store.sessions.insert_live_session(started_at_ms=1_000, source="manual")
    ended = await store.sessions.insert_live_session(started_at_ms=2_000, source="legacy")
    await store.sessions.close_live_session(live_session_id=ended, ended_at_ms=3_000)
    assert [r.source for r in await store.sessions.list_dangling_live_sessions()] == ["manual"]


async def test_list_sessions_order_counts_and_filters(store: SQLiteDatabase) -> None:
    sessions = store.sessions
    early = await sessions.insert_live_session(started_at_ms=1_000, source="manual", title="周五晚间场")
    await sessions.insert_live_session(started_at_ms=2_000, source="replay", title="回放 2026-09-01")
    latest = await sessions.insert_live_session(started_at_ms=3_000, source="manual", title="周末午间场")
    await _chat(store, latest, 3_100)

    rows = await sessions.list_live_sessions()
    assert rows[0].id == latest and rows[-1].id == early  # 开始时间倒序
    assert {r.id: r.message_count for r in rows}[latest] == 1

    def titles(rows) -> list[str]:
        return [r.title for r in rows]

    assert titles(await sessions.list_live_sessions(source="manual")) == ["周末午间场", "周五晚间场"]
    assert titles(await sessions.list_live_sessions(keyword="晚间")) == ["周五晚间场"]
    assert await sessions.list_live_sessions(source="replay", keyword="不存在的标题") == []


async def test_update_session_notes(store: SQLiteDatabase) -> None:
    """备注写入 / 清除 / 行不存在返回 False（不建行）。"""
    sessions = store.sessions
    pk = await sessions.insert_live_session(started_at_ms=1_000, title="带备注的场")
    assert (
        await sessions.update_live_session_notes(live_session_id=pk, notes="这场水车翻车了", updated_at_ms=2_000)
        is True
    )
    row = await sessions.get_live_session(live_session_id=pk)
    assert (row.notes, row.updated_at_ms) == ("这场水车翻车了", 2_000)

    assert await sessions.update_live_session_notes(live_session_id=pk, notes=None, updated_at_ms=3_000) is True
    assert (await sessions.get_live_session(live_session_id=pk)).notes is None
    assert await sessions.update_live_session_notes(live_session_id=999_999, notes="x", updated_at_ms=4_000) is False
    assert len(await store.execute("SELECT * FROM live_sessions")) == 1


async def test_list_sessions_paging_and_time_range(store: SQLiteDatabase) -> None:
    """分页与开播区间筛选：页与页不重不漏。"""
    sessions = store.sessions
    for seq in range(1, 4):
        await sessions.insert_live_session(started_at_ms=1_000 * seq, title=f"第{seq}场")

    first = await sessions.list_live_sessions(limit=2)
    second = await sessions.list_live_sessions(limit=2, offset=2)
    assert [r.title for r in first] == ["第3场", "第2场"]
    assert [r.title for r in second] == ["第1场"]

    ranged = await sessions.list_live_sessions(started_after=2_000, started_before=2_000)
    assert [r.title for r in ranged] == ["第2场"]


async def test_keyword_searches_title_overview_notes_and_escapes_wildcards(store: SQLiteDatabase) -> None:
    """关键字三列命中（标题 / 概览 / 备注）；LIKE 通配符按字面匹配不展开。"""
    sessions = store.sessions
    hit_title = await sessions.insert_live_session(started_at_ms=1_000, title="水车之夜")
    hit_overview = await sessions.insert_live_session(started_at_ms=2_000, title="普通场")
    await sessions.update_live_session_overview(
        live_session_id=hit_overview, overview="这场的梗是水车", updated_at_ms=2_000
    )
    hit_notes = await sessions.insert_live_session(started_at_ms=3_000, title="普通场二")
    await sessions.update_live_session_notes(live_session_id=hit_notes, notes="备注里写了水车", updated_at_ms=3_000)
    miss = await sessions.insert_live_session(started_at_ms=4_000, title="无关场")

    def ids(rows) -> list[int]:
        return [r.id for r in rows]

    assert set(ids(await sessions.list_live_sessions(keyword="水车"))) == {hit_title, hit_overview, hit_notes}
    assert miss not in ids(await sessions.list_live_sessions(keyword="水车"))

    # % 与 _ 是通配符：按字面匹配，"100%" 不等于"100"后接任意字符
    literal = await sessions.insert_live_session(started_at_ms=5_000, title="完成度100%达成")
    assert ids(await sessions.list_live_sessions(keyword="100%")) == [literal]
    assert ids(await sessions.list_live_sessions(keyword="1_0")) == []  # 下划线按字面，不匹配任意单字符


def _maintainer(store: SQLiteDatabase, session_manager: Any = None) -> BackgroundMaintainer:
    # 轻 tick 不走摘要渲染：满足 render() -> str 的最小替身即可
    prompt_manager = MagicMock()
    prompt_manager.render = MagicMock(return_value="PROMPT")
    return BackgroundMaintainer(
        StreamerBackgroundConfig(),
        room_state=RoomState(),
        sessions_repo=store.sessions,
        session_manager=session_manager,
        prompt_manager=prompt_manager,
    )


async def test_background_light_tick_persists_stats_via_session_manager(store: SQLiteDatabase) -> None:
    pk = await store.sessions.insert_live_session(started_at_ms=1_000)
    maintainer = _maintainer(store, _FakeSessionManager(pk))
    await maintainer._light_tick(now_ms=5_000)
    await maintainer._light_tick(now_ms=10_000)

    row = await store.sessions.get_live_session(live_session_id=pk)
    assert (row.updated_at_ms, row.heat) == (10_000, 1)  # 冷场默认热度 low → 1


async def test_background_tick_without_session_manager_creates_nothing(store: SQLiteDatabase) -> None:
    """心跳不建行：场次行归 LiveSessionManager 管。"""
    await _maintainer(store)._light_tick(now_ms=5_000)
    assert await store.execute("SELECT * FROM live_sessions") == []


async def test_set_kind_same_value_does_nothing(store: SQLiteDatabase) -> None:
    """同值改类型守卫：目标类型与当前类型相同时不 UPDATE、不进记忆表联动分支。"""
    sessions = store.sessions
    pk = await sessions.insert_live_session(started_at_ms=1_000, kind="live")
    await sessions.close_live_session(live_session_id=pk, ended_at_ms=61_000)
    await sessions.mark_settle_done(live_session_id=pk, settled_at_ms=6_000, settle_report='{"failure_reason":null}')
    await store.archive.insert_line(live_session_id=pk, text="档案行", quote="档案行", evidence_chat_id=1)

    result = await sessions.set_live_session_kind_with_memory_sync(live_session_id=pk, kind="live", updated_at_ms=9_000)
    assert result["unchanged"] == 1 and result["changed"] == 0

    # 零联动：整理进度原样保留（未清空）、档案行未删、updated_at_ms 未动
    row = await sessions.get_live_session(live_session_id=pk)
    assert row.settled_at_ms == 6_000 and row.settle_report is not None
    assert row.updated_at_ms != 9_000
    assert len(await store.archive.list_lines(live_session_id=pk)) == 1


async def test_settle_scheduler_predicates_agree_with_derived_state(store: SQLiteDatabase) -> None:
    """契约：整理调度谓词与状态单点判定对同一行一致。

    settling ⇔ 待整理谓词（已结束未整理、重试未用尽）；retries_exhausted ⇔
    用尽谓词（已结束未整理、重试用尽）。彩排与已整理场两边都不认。
    """
    sessions = store.sessions
    made: dict[int, str] = {}
    plan = {
        "settling": (2, "live"),
        "retries_exhausted": (3, "live"),
        "settled": (0, "live"),
    }
    started = 1_000
    for seq, (expected_state, (attempts, kind)) in enumerate(plan.items(), start=1):
        pk = await sessions.insert_live_session(started_at_ms=started + seq, kind=kind)
        await sessions.close_live_session(live_session_id=pk, ended_at_ms=started + seq + 60_000)
        for _ in range(attempts):
            await sessions.record_settle_failure(live_session_id=pk, settle_report='{"failure_reason":"模型超时"}')
        if expected_state == "settled":
            await sessions.mark_settle_done(live_session_id=pk, settled_at_ms=started + seq + 120_000)
        made[pk] = expected_state
    # 彩排 + 未整理：两边都不认
    rehearsal = await sessions.insert_live_session(started_at_ms=started + 99, kind="rehearsal")
    await sessions.close_live_session(live_session_id=rehearsal, ended_at_ms=started + 99 + 60_000)
    made[rehearsal] = "rehearsal"

    from src.modules.types.session_state import derive_session_state

    pending = {r.id for r in await sessions.list_sessions_pending_settle(max_attempts=3)}
    failed = await sessions.count_sessions_failed_settle(max_attempts=3)
    for pk, expected_state in made.items():
        row = await sessions.get_live_session(live_session_id=pk)
        derived = derive_session_state(
            kind=row.kind,
            ended_at_ms=row.ended_at_ms,
            is_active=False,
            reviewed_at_ms=row.reviewed_at_ms,
            settled_at_ms=row.settled_at_ms,
            settle_attempts=row.settle_attempts,
        )
        assert derived == expected_state, f"场次 {pk} 判定为 {derived}，期望 {expected_state}"
        assert (pk in pending) == (derived == "settling"), f"场次 {pk} 待整理谓词与判定不一致"
    assert failed == sum(1 for s in made.values() if s == "retries_exhausted")
