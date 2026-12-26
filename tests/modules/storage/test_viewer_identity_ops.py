"""观众身份的人工处理：待确认列表、保持新建、合并（ID / 计数 / 昵称 / 明细 / 并入建议）、取消关联（明细改指与计数重算）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.privacy import PrivacyService
from src.modules.storage.repos.viewer_identity import ViewerIdentityError

DAY = 86_400_000
WINDOW = 90 * DAY
OPEN_ID = "39b8fedb-60a5-4e29-ac75-b16955f7e632"


async def _says(
    store: SQLiteDatabase, external_id: str, name: str, ts: int, *, kind: str = "account", **kw: Any
) -> int:
    """模拟记录器收到一条弹幕：解析观众 → 落带观众 ID 的明细 → 计数，返回观众 ID。"""
    result = await store.viewers.resolve_viewer(
        platform="bilibili",
        id_kind=kind,  # type: ignore[arg-type]
        external_id=external_id,
        user_name=name,
        timestamp_ms=ts,
        name_match_window_ms=WINDOW,
        open_app_id="app1" if kind == "open" else "",
    )
    await store.chat.insert_live_chat(
        live_session_id=1,
        timestamp_ms=ts,
        platform="bilibili",
        sender_role="viewer",
        sender_id=external_id,
        sender_name=name,
        content="话",
        message_type="danmaku",
        message_id=kw.get("message_id"),
        viewer_id=result.viewer_id,
        id_kind=kind,
    )
    await store.viewers.record_message(viewer_id=result.viewer_id, timestamp_ms=ts)
    return result.viewer_id


async def _row(store: SQLiteDatabase, viewer_id: int) -> Any:
    rows = await store.execute("SELECT * FROM viewers WHERE id=?", (viewer_id,))
    return rows[0] if rows else None


async def _pending_pair(store: SQLiteDatabase) -> tuple[int, int]:
    """老观众（账号 ID）+ 超出时限后同名出现的开放平台 ID → 待确认观众。返回 (老, 待确认)。"""
    old = await _says(store, "1001", "甲", 1_000)
    pending = await _says(store, OPEN_ID, "甲", 1_000 + WINDOW + 1, kind="open")
    assert old != pending
    return old, pending


async def test_list_pending_and_keep_separate(store: SQLiteDatabase) -> None:
    identity = store.viewer_identity
    old, pending = await _pending_pair(store)
    total, rows = await identity.list_pending()
    assert total == 1
    assert (rows[0].viewer_id, rows[0].candidate_id, rows[0].candidate_account_id) == (pending, old, "1001")

    assert await identity.keep_separate(viewer_id=pending) is True
    assert (await _row(store, pending))["link_status"] == "confirmed"
    assert await identity.keep_separate(viewer_id=pending) is False  # 已不在待确认
    assert (await identity.list_pending())[0] == 0


async def test_merge_pending_into_candidate(store: SQLiteDatabase) -> None:
    old, pending = await _pending_pair(store)
    await store.execute("UPDATE viewers SET replied_count=2 WHERE id=?", (pending,))

    await store.viewer_identity.merge(source_id=pending, target_id=old)

    assert await _row(store, pending) is None
    row = await _row(store, old)
    assert (row["account_id"], row["open_id"], row["open_app_id"]) == ("1001", OPEN_ID, "app1")
    assert (row["message_count"], row["replied_count"], row["name_seen_ms"]) == (2, 2, 1_000 + WINDOW + 1)
    chat = await store.execute("SELECT DISTINCT viewer_id FROM live_chat")
    assert [r["viewer_id"] for r in chat] == [old]  # 明细全部改指老观众
    names = await store.execute("SELECT user_name FROM viewer_names WHERE viewer_id=?", (old,))
    assert [r["user_name"] for r in names] == ["甲"]
    assert (await store.viewer_identity.list_pending())[0] == 0


async def test_merge_keeps_target_avatar_and_takes_source_when_missing(store: SQLiteDatabase) -> None:
    """合并的头像口径：目标行已有头像就保留自己的；目标为空且来源有值才承接（合并不丢头像）。"""
    url = "https://i1.hdslb.com/bfs/face/pending.jpg"
    url_old = "https://i1.hdslb.com/bfs/face/old.jpg"
    open_id_b = "0aa2c803-1111-4e29-ac75-b16955f7e999"

    # 第一对：目标行没有头像，来源行有 → 合并后承接
    old = await _says(store, "1001", "甲", 1_000)
    pending = await _says(store, OPEN_ID, "甲", 1_000 + WINDOW + 1, kind="open")
    await store.execute("UPDATE viewers SET avatar_url=? WHERE id=?", (url, pending))
    await store.viewer_identity.merge(source_id=pending, target_id=old)
    assert (await _row(store, old))["avatar_url"] == url

    # 第二对（不同观众、不同外部 ID）：目标行有自己的头像，来源行的值不覆盖
    old2 = await _says(store, "2001", "乙", 2_000)
    pending2 = await _says(store, open_id_b, "乙", 2_000 + WINDOW + 1, kind="open")
    await store.execute("UPDATE viewers SET avatar_url=? WHERE id=?", (url_old, old2))
    await store.execute("UPDATE viewers SET avatar_url=? WHERE id=?", (url, pending2))
    await store.viewer_identity.merge(source_id=pending2, target_id=old2)
    assert (await _row(store, old2))["avatar_url"] == url_old


async def test_merge_rewires_other_suggestions(store: SQLiteDatabase) -> None:
    a = await _says(store, "2001", "乙", 1_000)
    b = await _says(store, "2002", "丙", 2_000)
    # 第三位待确认观众建议并入 b；人工把 b 并入 a 之后，建议改指 a
    c = await _says(store, OPEN_ID, "丙", 2_000 + WINDOW + 1, kind="open")
    with pytest.raises(ViewerIdentityError, match="两个不同账号"):
        await store.viewer_identity.merge(source_id=b, target_id=a)  # 两个不同账号 ID 不能合并

    await store.execute("UPDATE viewers SET account_id=NULL WHERE id=?", (b,))  # 构造：b 没有账号 ID
    await store.viewer_identity.merge(source_id=b, target_id=a)
    assert (await _row(store, c))["link_candidate_id"] == a
    # 昵称取最近出现的一方，两边昵称记录合并
    assert (await _row(store, a))["user_name"] == "丙"
    names = await store.execute("SELECT user_name FROM viewer_names WHERE viewer_id=? ORDER BY user_name", (a,))
    assert {r["user_name"] for r in names} == {"乙", "丙"}


@pytest.mark.parametrize(
    ("source_kwargs", "message"),
    [
        ({"platform": "console"}, "不同平台"),
        ({"simulated": 1}, "模拟观众"),
    ],
    ids=["cross-platform", "simulated"],
)
async def test_merge_refuses_mismatched_viewers(store: SQLiteDatabase, source_kwargs, message) -> None:
    a = await _says(store, "3001", "丁", 1_000)
    b = await _says(store, OPEN_ID, "戊", 2_000, kind="open")
    for column, value in source_kwargs.items():
        await store.execute(f"UPDATE viewers SET {column}=? WHERE id=?", (value, b))
    with pytest.raises(ViewerIdentityError, match=message):
        await store.viewer_identity.merge(source_id=b, target_id=a)
    with pytest.raises(ViewerIdentityError, match="自己"):
        await store.viewer_identity.merge(source_id=a, target_id=a)
    with pytest.raises(ViewerIdentityError, match="不存在"):
        await store.viewer_identity.merge(source_id=a, target_id=9999)


async def test_unlink_moves_details_and_recounts(store: SQLiteDatabase) -> None:
    # 自动关联错了：老观众"甲"（账号 ID）被关联上了一个拿了同名的开放平台 ID
    vid = await _says(store, "1001", "甲", 1_000, message_id="m1")
    assert await _says(store, OPEN_ID, "甲", 2_000, kind="open", message_id="m2") == vid
    await _says(store, OPEN_ID, "甲二号", 3_000, kind="open", message_id="m3")
    await store.chat.insert_live_chat(
        live_session_id=1, timestamp_ms=3_500, sender_role="assistant", content="回你", message_type="speak",
        reply_to_message_id="m3",
    )  # fmt: skip
    await store.viewers.record_replied(viewer_id=vid, timestamp_ms=3_500)

    new_id = await store.viewer_identity.unlink(viewer_id=vid, id_kind="open")

    orig, new = await _row(store, vid), await _row(store, new_id)
    assert (orig["account_id"], orig["open_id"]) == ("1001", None)
    assert (new["account_id"], new["open_id"], new["open_app_id"]) == (None, OPEN_ID, "app1")
    # 新观众计数按改指的明细重算（两条弹幕 + 一次被回复），原观众减去同样的数
    assert (new["message_count"], new["replied_count"], new["interaction_count"]) == (2, 1, 3)
    assert (orig["message_count"], orig["replied_count"], orig["interaction_count"]) == (1, 0, 1)
    assert (new["user_name"], new["name_seen_ms"], new["last_active_ms"]) == ("甲二号", 3_000, 3_000)
    # 原观众的当前昵称"甲二号"只来自被拆走的明细：改回剩余明细里最近的昵称
    assert orig["user_name"] == "甲"
    moved = await store.execute("SELECT message_id FROM live_chat WHERE viewer_id=? ORDER BY id", (new_id,))
    assert [r["message_id"] for r in moved] == ["m2", "m3"]
    names = await store.execute("SELECT user_name FROM viewer_names WHERE viewer_id=? ORDER BY user_name", (vid,))
    assert [r["user_name"] for r in names] == ["甲"]


async def test_merge_keeps_pending_forget_request_and_deletion_still_runs(
    store: SQLiteDatabase, tmp_path: Path
) -> None:
    """来源行有待删请求：合并后目标行保留标记，名单摘要按外部 ID 仍然有效、删除照常执行。"""
    old, pending = await _pending_pair(store)
    privacy = PrivacyService(store.manager, db_path=store.db_path, key_path=tmp_path / "forget.key")
    await privacy.initialize()
    try:
        disposition = await privacy.process_incoming_viewer_message(
            platform="bilibili",
            id_kind="open",
            external_id=OPEN_ID,
            open_app_id="app1",
            user_name="甲",
            message_type="danmaku",
            content="忘了我",
            timestamp_ms=1_000 + WINDOW + 2,
        )
        assert disposition == "forget_command"
        requested = (await _row(store, pending))["forget_requested_at_ms"]
        assert requested is not None

        await store.viewer_identity.merge(source_id=pending, target_id=old)

        assert (await _row(store, old))["forget_requested_at_ms"] == requested, "合并不能丢掉待删标记"
        # 下播后清理会执行删除（force 表示"本次下播后立即执行"，不必等满 24h）
        assert await privacy.execute_due_forget_deletions(force_after_stream_end=True) == 1
        assert await _row(store, old) is None
    finally:
        await privacy.close()


async def test_merge_repoints_commitments_and_sums_session_counts(store: SQLiteDatabase) -> None:
    """合并后承诺改指目标；来访场次求和，目标在"最近一场"再发言时不多计一次。"""
    old, pending = await _pending_pair(store)
    await store.execute(
        "INSERT INTO live_sessions(id, started_at_ms, ended_at_ms, updated_at_ms, kind)"
        " VALUES (1, 1000, 2000, 2000, 'live')"
    )
    await store.execute(
        "INSERT INTO live_sessions(id, started_at_ms, ended_at_ms, updated_at_ms, kind)"
        " VALUES (2, 3000, 4000, 4000, 'live')"
    )
    await store.viewers.record_message(viewer_id=old, timestamp_ms=1100, live_session_id=1)
    # 待确认观众在场次 2 有一条明细（_says 固定写场次 1，这里补记真实所在场）
    await store.chat.insert_live_chat(
        live_session_id=2,
        timestamp_ms=3100,
        sender_role="viewer",
        sender_id=OPEN_ID,
        sender_name="甲",
        content="场次二的弹幕",
        message_type="danmaku",
        viewer_id=pending,
        id_kind="open",
    )
    await store.viewers.record_message(viewer_id=pending, timestamp_ms=3100, live_session_id=2)
    await store.commitments.insert_commitment(
        what="给待确认观众画头像", quote="答应画头像", viewer_id=pending, created_session_id=2
    )

    await store.viewer_identity.merge(source_id=pending, target_id=old)

    rows = await store.execute("SELECT viewer_id FROM commitments")
    assert [row["viewer_id"] for row in rows] == [old], "合并后承诺应改指目标观众"
    merged = await _row(store, old)
    assert merged["sessions_count"] == 2
    assert merged["last_session_id"] == 2, "最近计入的场次应取两行里更晚的那一场"

    # 目标在最近一场（场次 2）再发言：这一场已经计过，不再 +1
    await store.viewers.record_message(viewer_id=old, timestamp_ms=3200, live_session_id=2)
    assert (await _row(store, old))["sessions_count"] == 2


async def test_unlink_sets_last_session_so_same_session_is_not_double_counted(store: SQLiteDatabase) -> None:
    """拆出的新观众：sessions_count 与 last_session_id 一致，同场再发言不会多计一次。"""
    await store.execute(
        "INSERT INTO live_sessions(id, started_at_ms, ended_at_ms, updated_at_ms, kind)"
        " VALUES (1, 1000, 2000, 2000, 'live')"
    )
    viewer_id = await _says(store, "1001", "甲", 1_000, message_id="m1")
    assert await _says(store, OPEN_ID, "甲", 1_200, kind="open", message_id="m2") == viewer_id
    await store.viewers.record_message(viewer_id=viewer_id, timestamp_ms=1_100, live_session_id=1)
    await store.viewers.record_message(viewer_id=viewer_id, timestamp_ms=1_300, live_session_id=1)
    assert (await _row(store, viewer_id))["sessions_count"] == 1

    new_id = await store.viewer_identity.unlink(viewer_id=viewer_id, id_kind="open")

    new = await _row(store, new_id)
    assert new["sessions_count"] == 1
    assert new["last_session_id"] == 1, "拆出的新观众要记下已计入的那一场"
    # 同一场再发言：已经计过，不再 +1
    await store.viewers.record_message(viewer_id=new_id, timestamp_ms=1_400, live_session_id=1)
    assert (await _row(store, new_id))["sessions_count"] == 1
    # 新的一场才 +1
    await store.execute(
        "INSERT INTO live_sessions(id, started_at_ms, ended_at_ms, updated_at_ms, kind)"
        " VALUES (2, 3000, 4000, 4000, 'live')"
    )
    await store.viewers.record_message(viewer_id=new_id, timestamp_ms=3_100, live_session_id=2)
    assert (await _row(store, new_id))["sessions_count"] == 2

    # 原观众这边：拆完已没有"计入过的场次"，同场再发言能重新计一次
    await store.viewers.record_message(viewer_id=viewer_id, timestamp_ms=1_500, live_session_id=1)
    assert (await _row(store, viewer_id))["sessions_count"] == 1


async def test_unlink_refuses_last_or_missing_id(store: SQLiteDatabase) -> None:
    vid = await _says(store, "1001", "甲", 1_000)
    with pytest.raises(ViewerIdentityError, match="没有开放平台 ID"):
        await store.viewer_identity.unlink(viewer_id=vid, id_kind="open")
    with pytest.raises(ViewerIdentityError, match="只剩这一个 ID"):
        await store.viewer_identity.unlink(viewer_id=vid, id_kind="account")
    with pytest.raises(ViewerIdentityError, match="不存在"):
        await store.viewer_identity.unlink(viewer_id=9999, id_kind="account")
