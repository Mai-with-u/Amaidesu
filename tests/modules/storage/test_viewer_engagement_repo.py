"""观众交往明细与来访记账：进房/点赞落明细、来访链同场去重、到场人数与隐私擦除"""

from __future__ import annotations

from typing import AsyncIterator

import pytest

from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.privacy import PrivacyService
from tests.modules.storage.viewer_seed import seed_viewer

PLATFORM = "bilibili"
_T0 = 1_700_000_000_000


@pytest.fixture
async def store(tmp_path) -> AsyncIterator[SQLiteDatabase]:
    db = SQLiteDatabase(tmp_path / "engagement.db")
    await db.initialize()
    yield db
    await db.close()


async def _seed_live_session(store: SQLiteDatabase, session_id: int, *, kind: str = "live") -> None:
    await store.execute(
        "INSERT INTO live_sessions(id, stream_id, platform, started_at_ms, kind, updated_at_ms)"
        " VALUES (?, '', ?, ?, ?, ?)",
        (session_id, PLATFORM, _T0, kind, _T0),
    )


async def test_visit_per_row_without_dedup_and_session_counted_once(store: SQLiteDatabase) -> None:
    """每次进房一行不去重；同场两次进房来访只计一次，跨场再进房才计第二场。"""
    await _seed_live_session(store, 1)
    await _seed_live_session(store, 2)
    viewer_id = await seed_viewer(store.viewers, platform=PLATFORM, user_id="v1", user_name="观众甲", timestamp_ms=_T0)
    await store.viewers.record_visit(viewer_id=viewer_id, timestamp_ms=_T0 + 1, live_session_id=1)
    await store.viewers.record_visit(viewer_id=viewer_id, timestamp_ms=_T0 + 2, live_session_id=1)
    rows = await store.execute("SELECT live_session_id, timestamp_ms FROM viewer_visits ORDER BY id")
    assert [(r["live_session_id"], r["timestamp_ms"]) for r in rows] == [(1, _T0 + 1), (1, _T0 + 2)]
    (row,) = await store.execute("SELECT sessions_count, last_session_id FROM viewers")
    assert (row["sessions_count"], row["last_session_id"]) == (1, 1)
    # 换一场：来访计第二场
    await store.viewers.record_visit(viewer_id=viewer_id, timestamp_ms=_T0 + 3, live_session_id=2)
    (row,) = await store.execute("SELECT sessions_count, last_session_id FROM viewers")
    assert (row["sessions_count"], row["last_session_id"]) == (2, 2)


async def test_visit_then_message_same_session_counts_session_once(store: SQLiteDatabase) -> None:
    """同场先进房后发言：来访只计一次（enter 触发的来访链靠 last_session_id 去重），发言数照加。"""
    await _seed_live_session(store, 1)
    viewer_id = await seed_viewer(store.viewers, platform=PLATFORM, user_id="v1", user_name="观众甲", timestamp_ms=_T0)
    await store.viewers.record_visit(viewer_id=viewer_id, timestamp_ms=_T0 + 1, live_session_id=1)
    await store.viewers.record_message(viewer_id=viewer_id, timestamp_ms=_T0 + 2, live_session_id=1)
    (row,) = await store.execute(
        "SELECT sessions_count, last_session_id, message_count, interaction_count FROM viewers"
    )
    assert (row["sessions_count"], row["last_session_id"], row["message_count"], row["interaction_count"]) == (
        1,
        1,
        1,
        1,
    )


async def test_visit_copies_prev_seen_on_cross_session(store: SQLiteDatabase) -> None:
    """跨场进房把上一场的活跃时刻抄进 prev_seen_ms（"上次来访"链），首场建档同毫秒保持 None。"""
    await _seed_live_session(store, 1)
    await _seed_live_session(store, 2)
    viewer_id = await seed_viewer(store.viewers, platform=PLATFORM, user_id="v1", user_name="观众甲", timestamp_ms=_T0)
    await store.viewers.record_visit(viewer_id=viewer_id, timestamp_ms=_T0, live_session_id=1)
    (row,) = await store.execute("SELECT prev_seen_ms, sessions_count FROM viewers")
    assert (row["prev_seen_ms"], row["sessions_count"]) == (None, 1)  # 建档与首笔同毫秒：上次来访未知
    await store.viewers.record_visit(viewer_id=viewer_id, timestamp_ms=_T0 + 10, live_session_id=2)
    (row,) = await store.execute("SELECT prev_seen_ms FROM viewers")
    assert row["prev_seen_ms"] == _T0  # 上一场的进房时刻成为"上次来访"


async def test_visit_rehearsal_session_not_counted(store: SQLiteDatabase) -> None:
    """彩排场进房只落明细、刷新活跃，不计来访场次。"""
    await _seed_live_session(store, 1, kind="rehearsal")
    viewer_id = await seed_viewer(store.viewers, platform=PLATFORM, user_id="v1", user_name="观众甲", timestamp_ms=_T0)
    await store.viewers.record_visit(viewer_id=viewer_id, timestamp_ms=_T0 + 1, live_session_id=1)
    (row,) = await store.execute("SELECT sessions_count, last_session_id, last_active_ms FROM viewers")
    assert (row["sessions_count"], row["last_session_id"], row["last_active_ms"]) == (0, None, _T0 + 1)


async def test_like_persists_row_and_accumulates_count(store: SQLiteDatabase) -> None:
    """点赞每次聚合推送一行，like_count 按推送次数累加；正式场首笔计入来访。"""
    await _seed_live_session(store, 1)
    viewer_id = await seed_viewer(store.viewers, platform=PLATFORM, user_id="v1", user_name="观众甲", timestamp_ms=_T0)
    await store.viewers.record_like(viewer_id=viewer_id, like_num=3, timestamp_ms=_T0 + 1, live_session_id=1)
    await store.viewers.record_like(viewer_id=viewer_id, like_num=5, timestamp_ms=_T0 + 4, live_session_id=1)
    rows = await store.execute("SELECT like_num, timestamp_ms FROM viewer_likes ORDER BY id")
    assert [(r["like_num"], r["timestamp_ms"]) for r in rows] == [(3, _T0 + 1), (5, _T0 + 4)]
    (row,) = await store.execute("SELECT like_count, sessions_count, last_session_id, message_count FROM viewers")
    assert (row["like_count"], row["sessions_count"], row["last_session_id"], row["message_count"]) == (8, 1, 1, 0)


async def test_resolve_presence_stats_counts_visit_only_sessions(store: SQLiteDatabase) -> None:
    """只进房不发言的观众：resolve 统计经进房明细 UNION 后 earlier_sessions 变准（此前纯进房者恒 0）。"""
    await _seed_live_session(store, 1)
    await _seed_live_session(store, 2)
    viewer_id = await seed_viewer(store.viewers, platform=PLATFORM, user_id="v1", user_name="观众甲", timestamp_ms=_T0)
    # 上一场只进过房（无任何发言/付费明细），本场又进房
    await store.viewers.record_visit(viewer_id=viewer_id, timestamp_ms=_T0 + 1, live_session_id=1)
    stats = await store.viewers.resolve_presence_stats(viewer_id=viewer_id, current_session_id=2)
    assert stats is not None
    assert stats.earlier_sessions == 1
    assert stats.prev_seen_ms == _T0 + 1


async def test_count_session_visitors_deduplicates_by_viewer(store: SQLiteDatabase) -> None:
    """到场人数按场去重观众；同场多次进房算一人，模拟明细不计。"""
    await _seed_live_session(store, 1)
    await _seed_live_session(store, 2)
    v1 = await seed_viewer(store.viewers, platform=PLATFORM, user_id="v1", user_name="观众甲", timestamp_ms=_T0)
    v2 = await seed_viewer(store.viewers, platform=PLATFORM, user_id="v2", user_name="观众乙", timestamp_ms=_T0)
    await store.viewers.record_visit(viewer_id=v1, timestamp_ms=_T0 + 1, live_session_id=1)
    await store.viewers.record_visit(viewer_id=v1, timestamp_ms=_T0 + 2, live_session_id=1)
    await store.viewers.record_visit(viewer_id=v2, timestamp_ms=_T0 + 3, live_session_id=1)
    await store.viewers.record_visit(viewer_id=v1, timestamp_ms=_T0 + 4, live_session_id=2)
    # 模拟明细不进到场数
    sim = await seed_viewer(
        store.viewers, platform=PLATFORM, user_id="v3", user_name="假观众", timestamp_ms=_T0, simulated=True
    )
    await store.viewers.record_visit(viewer_id=sim, timestamp_ms=_T0 + 5, live_session_id=1, simulated=True)

    counts = await store.viewers.count_session_visitors(live_session_ids=[1, 2])
    assert counts == {1: 2, 2: 1}


async def test_sum_session_likes_accumulates_push_counts(store: SQLiteDatabase) -> None:
    """逐场点赞总数按推送携带次数求和；模拟明细不计；无明细的场次缺席。"""
    await _seed_live_session(store, 1)
    await _seed_live_session(store, 2)
    v1 = await seed_viewer(store.viewers, platform=PLATFORM, user_id="v1", user_name="观众甲", timestamp_ms=_T0)
    await store.viewers.record_like(viewer_id=v1, like_num=3, timestamp_ms=_T0 + 1, live_session_id=1)
    await store.viewers.record_like(viewer_id=v1, like_num=5, timestamp_ms=_T0 + 2, live_session_id=1)
    await store.viewers.record_like(viewer_id=v1, like_num=2, timestamp_ms=_T0 + 3, live_session_id=2)
    # 模拟注入的点赞推送不进总数
    sim = await seed_viewer(
        store.viewers, platform=PLATFORM, user_id="v3", user_name="假观众", timestamp_ms=_T0, simulated=True
    )
    await store.viewers.record_like(viewer_id=sim, like_num=99, timestamp_ms=_T0 + 4, live_session_id=1, simulated=True)

    totals = await store.viewers.sum_session_likes(live_session_ids=[1, 2])
    assert totals == {1: 8, 2: 2}
    # 没有点赞明细的场次不出现在返回里
    assert await store.viewers.sum_session_likes(live_session_ids=[1, 999]) == {1: 8}
    assert await store.viewers.sum_session_likes(live_session_ids=[]) == {}


async def test_delete_viewer_removes_engagement_rows(store: SQLiteDatabase, tmp_path) -> None:
    """删观众（隐私删除唯一入口）连带清掉其进房与点赞明细，别人的行不动。"""
    privacy = PrivacyService(store.manager, db_path=store.db_path, key_path=tmp_path / "forget.key", bot_name="麦麦")
    await privacy.initialize()
    try:
        await _seed_live_session(store, 1)
        gone = await seed_viewer(store.viewers, platform=PLATFORM, user_id="v1", user_name="观众甲", timestamp_ms=_T0)
        kept = await seed_viewer(store.viewers, platform=PLATFORM, user_id="v2", user_name="观众乙", timestamp_ms=_T0)
        await store.viewers.record_visit(viewer_id=gone, timestamp_ms=_T0 + 1, live_session_id=1)
        await store.viewers.record_like(viewer_id=gone, like_num=2, timestamp_ms=_T0 + 2, live_session_id=1)
        await store.viewers.record_visit(viewer_id=kept, timestamp_ms=_T0 + 3, live_session_id=1)

        assert await privacy.delete_viewer(viewer_id=gone) is True
        rows = await store.execute("SELECT viewer_id FROM viewer_visits")
        assert [r["viewer_id"] for r in rows] == [kept]
        assert (await store.execute("SELECT COUNT(*) AS n FROM viewer_likes"))[0]["n"] == 0
    finally:
        await privacy.close()
