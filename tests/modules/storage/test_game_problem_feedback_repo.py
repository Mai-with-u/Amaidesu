"""GameProblemFeedbackRepo（游戏问题反馈仓储）、v54 → v57 迁移与隐私擦除。

覆盖：创建后按编号取回、各字段往返一致（含场次为空）、列表的场次/类型/解决状态筛选与分页倒序、
证据整体替换、六种证据 type 加未知 type 的往返、旧库升级与迁移幂等、
解决标记的成对写/清与幂等（mark_closed / reopen）、
截图的存与读（attach_snapshot / read_snapshot），
以及观众遗忘与玩家删除两条流程里 intent / observed / evidence 三列的昵称替换（含没有场次的记录）。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

import pytest

from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.migrations.v55_game_problem_feedback import migrate as v55_migrate
from src.modules.storage.migrations.v57_game_problem_feedback_resolution import migrate as v57_migrate
from src.modules.storage.privacy import PrivacyService
from src.modules.storage.schema import SCHEMA_VERSION
from tests.modules.storage.helpers import make_jpeg_bytes

_MINECRAFT_EVIDENCE: List[Dict[str, Any]] = [
    {"type": "tool_receipt", "tool": "mine_block", "ok": False, "detail": {"block": "iron_ore", "error": "权限不足"}},
    {"type": "task_instruction", "text": "去挖一组铁", "from": "viewer"},
    {"type": "goal_purpose", "goal": "做一副铁甲", "reason": {"why": "下矿更安全"}},
    {"type": "self_state", "hp": 6, "position": {"x": 12, "y": 64, "z": -3}},
    {"type": "snapshot", "path": "shots/2024/a.png", "meta": {"width": 800}},
    {"type": "environment", "biome": "forest", "time": "night"},
    {"type": "something_new", "note": "未知类型也原样保留"},
]


def _evidence_samples() -> List[Dict[str, Any]]:
    """六种已知 type 各一条带嵌套字典的样例，外加一条未知 type。"""
    return [dict(item) for item in _MINECRAFT_EVIDENCE]


# -------------------- 迁移 --------------------


async def test_fresh_db_has_game_problem_feedback_with_all_columns(db_path: Path) -> None:
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        assert await db.get_schema_version() == SCHEMA_VERSION
        columns = {row["name"] for row in await db.execute("PRAGMA table_info(game_problem_feedback)")}
        assert columns == {
            "id",
            "live_session_id",
            "game",
            "save_id",
            "save_name",
            "source",
            "kind",
            "intent",
            "observed",
            "evidence",
            "created_at_ms",
            "status",
            "closed_at_ms",
            "close_reason",
        }
    finally:
        await db.close()


async def test_v54_database_upgrades_to_v55_and_stays_writable(db_path: Path) -> None:
    """v54 旧库缺 game_problem_feedback 表：重开升级后表存在且可正常读写。"""
    db = SQLiteDatabase(db_path)
    await db.initialize()
    await db.close()

    conn = sqlite3.connect(db_path)
    conn.execute("DROP TABLE game_problem_feedback")
    conn.execute("DELETE FROM schema_migrations WHERE version >= 55")
    conn.commit()
    conn.close()

    upgraded = SQLiteDatabase(db_path)
    await upgraded.initialize()
    try:
        assert await upgraded.get_schema_version() == SCHEMA_VERSION
        feedback_id = await upgraded.game_problem_feedback.create_feedback(
            game="minecraft",
            source="minecraft",
            kind="blocked",
            intent="打开合成台",
            observed="右键没有反应",
        )
        assert feedback_id > 0
    finally:
        await upgraded.close()


def test_v55_migrate_is_idempotent(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "idem.db")
    try:
        conn.execute("CREATE TABLE live_sessions (id INTEGER PRIMARY KEY)")
        v55_migrate(conn)
        v55_migrate(conn)  # 第二次执行不报错、表仍在
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "game_problem_feedback" in tables
    finally:
        conn.close()


def test_v57_migrate_adds_resolution_columns_to_existing_table(tmp_path: Path) -> None:
    """v56 旧库升级：三次 ALTER TABLE 落齐三列，存量行落默认 open / NULL / 空串。"""
    conn = sqlite3.connect(tmp_path / "upgrade.db")
    try:
        conn.execute("CREATE TABLE live_sessions (id INTEGER PRIMARY KEY)")
        v55_migrate(conn)
        conn.execute(
            "INSERT INTO game_problem_feedback(game, source, kind, intent, observed, created_at_ms)"
            " VALUES ('minecraft', 'minecraft', 'blocked', '想', '实际', 1000)"
        )
        v57_migrate(conn)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(game_problem_feedback)")}
        assert {"status", "closed_at_ms", "close_reason"} <= columns
        row = conn.execute("SELECT status, closed_at_ms, close_reason FROM game_problem_feedback").fetchone()
        assert row == ("open", None, "")
    finally:
        conn.close()


def test_v57_migrate_is_idempotent(tmp_path: Path) -> None:
    """重复执行跳过已有列，不报错；再跑一轮值不丢。"""
    conn = sqlite3.connect(tmp_path / "idem.db")
    try:
        conn.execute("CREATE TABLE live_sessions (id INTEGER PRIMARY KEY)")
        v55_migrate(conn)
        v57_migrate(conn)
        v57_migrate(conn)  # 第二次执行不报错
        conn.execute(
            "INSERT INTO game_problem_feedback(game, source, kind, intent, observed, created_at_ms)"
            " VALUES ('minecraft', 'minecraft', 'blocked', '想', '实际', 1000)"
        )
        conn.execute(
            "UPDATE game_problem_feedback SET status = 'closed', closed_at_ms = 123, close_reason = 'resolved'"
        )
        v57_migrate(conn)  # 第三次执行不覆盖已写的值
        row = conn.execute("SELECT status, closed_at_ms, close_reason FROM game_problem_feedback").fetchone()
        assert row == ("closed", 123, "resolved")
    finally:
        conn.close()


# -------------------- 仓储 --------------------


async def _feedback(db: SQLiteDatabase, **overrides: Any) -> int:
    kwargs: Dict[str, Any] = dict(
        game="minecraft",
        source="minecraft",
        kind="blocked",
        intent="想做一副铁甲",
        observed="熔炉点不开，提示权限不足",
        evidence=_evidence_samples(),
    )
    kwargs.update(overrides)
    return await db.game_problem_feedback.create_feedback(**kwargs)


async def test_create_and_get_roundtrip_with_and_without_session(db_path: Path) -> None:
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        session_id = await db.sessions.insert_live_session(stream_id="room-1", platform="bilibili", started_at_ms=1_000)
        evidence = _evidence_samples()
        with_session = await db.game_problem_feedback.create_feedback(
            game="minecraft",
            save_id="world-1",
            save_name="麦窝存档",
            source="minecraft",
            kind="blocked",
            intent="想做一副铁甲",
            observed="熔炉点不开",
            evidence=evidence,
            live_session_id=session_id,
        )
        loaded = await db.game_problem_feedback.get_feedback(with_session)
        assert loaded is not None
        assert loaded.id == with_session
        assert loaded.live_session_id == session_id
        assert loaded.game == "minecraft"
        assert loaded.save_id == "world-1"
        assert loaded.save_name == "麦窝存档"
        assert loaded.source == "minecraft"
        assert loaded.kind == "blocked"
        assert loaded.intent == "想做一副铁甲"
        assert loaded.observed == "熔炉点不开"
        assert loaded.evidence == evidence
        assert loaded.created_at_ms > 0

        without_session = await db.game_problem_feedback.create_feedback(
            game="minecraft", source="minecraft", kind="unexpected", intent="想骑马", observed="马消失了"
        )
        bare = await db.game_problem_feedback.get_feedback(without_session)
        assert bare is not None
        assert bare.live_session_id is None
        assert bare.save_id == "" and bare.save_name == "" and bare.evidence == []

        assert await db.game_problem_feedback.get_feedback(99999) is None

        assert loaded.status == "open", "新记录默认未解决"
        assert loaded.closed_at_ms is None and loaded.close_reason == ""
    finally:
        await db.close()


async def test_list_filters_pagination_total_and_desc_order(db_path: Path) -> None:
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        session_a = await db.sessions.insert_live_session(stream_id="a", platform="bilibili", started_at_ms=1_000)
        session_b = await db.sessions.insert_live_session(stream_id="b", platform="bilibili", started_at_ms=2_000)
        id_a1 = await _feedback(db, kind="blocked", live_session_id=session_a)
        id_a2 = await _feedback(db, kind="unexpected", live_session_id=session_a)
        id_b1 = await _feedback(db, kind="blocked", live_session_id=session_b)
        id_none = await _feedback(db, kind="blocked")

        items, total = await db.game_problem_feedback.list_feedback()
        assert total == 4
        assert [item.id for item in items] == [id_none, id_b1, id_a2, id_a1], "按创建时刻倒序（同毫秒按编号倒序）"

        items, total = await db.game_problem_feedback.list_feedback(live_session_id=session_a)
        assert total == 2
        assert [item.id for item in items] == [id_a2, id_a1]

        items, total = await db.game_problem_feedback.list_feedback(kind="blocked")
        assert total == 3
        assert {item.id for item in items} == {id_a1, id_b1, id_none}

        items, total = await db.game_problem_feedback.list_feedback(status="open")
        assert total == 4
        items, total = await db.game_problem_feedback.list_feedback(status="closed")
        assert total == 0

        items, total = await db.game_problem_feedback.list_feedback(limit=2, offset=1)
        assert total == 4
        assert [item.id for item in items] == [id_b1, id_a2], "分页取第 2、3 条"
    finally:
        await db.close()


async def test_replace_evidence_overwrites_whole_list(db_path: Path) -> None:
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        feedback_id = await _feedback(db)
        new_evidence = [{"type": "snapshot", "path": "shots/late.png"}]
        assert await db.game_problem_feedback.replace_evidence(feedback_id, new_evidence) is True
        loaded = await db.game_problem_feedback.get_feedback(feedback_id)
        assert loaded is not None and loaded.evidence == new_evidence

        assert await db.game_problem_feedback.replace_evidence(99999, []) is False
    finally:
        await db.close()


async def test_create_with_injected_created_at_ms_uses_given_value(db_path: Path) -> None:
    """传入 created_at_ms 时落库用传入值（调用方注入时钟、与事件载荷对齐），缺省才取当前时刻。"""
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        feedback_id = await _feedback(db, created_at_ms=1_729_612_345_678)
        loaded = await db.game_problem_feedback.get_feedback(feedback_id)
        assert loaded is not None
        assert loaded.created_at_ms == 1_729_612_345_678

        default_id = await _feedback(db)
        default_row = await db.game_problem_feedback.get_feedback(default_id)
        assert default_row is not None and default_row.created_at_ms > 0
    finally:
        await db.close()


# -------------------- 解决标记（mark_closed / reopen） --------------------


async def test_mark_closed_writes_status_time_reason_pair(db_path: Path) -> None:
    """标记解决成对写三值：closed + 时刻 + 原因；注入时刻时用传入值。"""
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        feedback_id = await _feedback(db)
        closed = await db.game_problem_feedback.mark_closed(
            feedback_id, close_reason="resolved", closed_at_ms=1_760_000_100_000
        )
        assert closed is not None
        assert closed.status == "closed"
        assert closed.closed_at_ms == 1_760_000_100_000
        assert closed.close_reason == "resolved"

        default_closed = await _feedback(db)
        row = await db.game_problem_feedback.mark_closed(default_closed, close_reason="not_planned")
        assert row is not None
        assert row.status == "closed" and row.close_reason == "not_planned" and row.closed_at_ms is not None
    finally:
        await db.close()


async def test_mark_closed_is_idempotent_and_keeps_first_time(db_path: Path) -> None:
    """重复标记不刷新关闭时刻，返回现状。"""
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        feedback_id = await _feedback(db)
        first = await db.game_problem_feedback.mark_closed(feedback_id, close_reason="duplicate", closed_at_ms=1_000)
        assert first is not None and first.closed_at_ms == 1_000
        again = await db.game_problem_feedback.mark_closed(feedback_id, close_reason="resolved", closed_at_ms=2_000)
        assert again is not None
        assert again.status == "closed"
        assert again.closed_at_ms == 1_000, "已关闭的记录幂等返回，不刷新时刻"
        assert again.close_reason == "duplicate"
    finally:
        await db.close()


async def test_mark_closed_rejects_unknown_reason(db_path: Path) -> None:
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        feedback_id = await _feedback(db)
        with pytest.raises(ValueError):
            await db.game_problem_feedback.mark_closed(feedback_id, close_reason="whatever")
        row = await db.game_problem_feedback.get_feedback(feedback_id)
        assert row is not None and row.status == "open", "非法原因不落任何值"
    finally:
        await db.close()


async def test_mark_closed_missing_record_returns_none(db_path: Path) -> None:
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        assert await db.game_problem_feedback.mark_closed(99999, close_reason="resolved") is None
    finally:
        await db.close()


async def test_reopen_clears_status_time_reason_pair(db_path: Path) -> None:
    """撤销成对清三值：open + 时刻 NULL + 原因空串；未解决的记录幂等返回现状。"""
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        feedback_id = await _feedback(db)
        closed = await db.game_problem_feedback.mark_closed(feedback_id, close_reason="resolved", closed_at_ms=1_000)
        assert closed is not None
        reopened = await db.game_problem_feedback.reopen(feedback_id)
        assert reopened is not None
        assert reopened.status == "open"
        assert reopened.closed_at_ms is None
        assert reopened.close_reason == ""

        assert await db.game_problem_feedback.reopen(feedback_id) == reopened, "重复撤销幂等返回现状"
    finally:
        await db.close()


async def test_reopen_missing_record_returns_none(db_path: Path) -> None:
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        assert await db.game_problem_feedback.reopen(99999) is None
    finally:
        await db.close()


async def test_list_feedback_filters_by_status(db_path: Path) -> None:
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        open_id = await _feedback(db)
        closed_id = await _feedback(db)
        await db.game_problem_feedback.mark_closed(closed_id, close_reason="resolved", closed_at_ms=1_000)

        items, total = await db.game_problem_feedback.list_feedback(status="open")
        assert total == 1 and [item.id for item in items] == [open_id]
        items, total = await db.game_problem_feedback.list_feedback(status="closed")
        assert total == 1 and [item.id for item in items] == [closed_id]
    finally:
        await db.close()


# -------------------- 隐私擦除 --------------------


async def _wired_privacy(tmp_path: Path, name: str) -> Any:
    """建库与隐私服务（key 文件落在 tmp_path 下，避免碰真实密钥）。"""
    db = SQLiteDatabase(tmp_path / f"{name}.db")
    await db.initialize()
    privacy = PrivacyService(db.manager, db_path=db.db_path, key_path=tmp_path / f"{name}.key")
    await privacy.initialize()
    return db, privacy


async def test_delete_viewer_scrubs_problem_feedback_including_sessionless_rows(tmp_path: Path) -> None:
    db, privacy = await _wired_privacy(tmp_path, "viewer-fb")
    try:
        session_id = await db.sessions.insert_live_session(stream_id="v", platform="bilibili", started_at_ms=1_000)
        with db.manager.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO viewers(platform, account_id, user_name, name_seen_ms, last_active_ms)"
                " VALUES ('bilibili', 'uid-1', '小星星', 900, 2000)"
            )
            viewer_id = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO viewer_names(viewer_id, user_name, first_seen_ms, last_seen_ms)"
                " VALUES (?, '小星星', 900, 2000)",
                (viewer_id,),
            )
        nested = [{"type": "tool_receipt", "detail": {"error": "小星星 挡住了熔炉"}}]
        in_session = await db.game_problem_feedback.create_feedback(
            game="minecraft",
            source="minecraft",
            kind="blocked",
            intent="把熔炉让给 小星星",
            observed="被 小星星 占着",
            evidence=nested,
            live_session_id=session_id,
        )
        sessionless = await db.game_problem_feedback.create_feedback(
            game="minecraft",
            source="minecraft",
            kind="unexpected",
            intent="和小星星 交换物资",
            observed="小星星 没来",
            evidence=[{"type": "self_state", "note": "等 小星星 中"}],
        )

        assert await privacy.delete_viewer(viewer_id=viewer_id, add_to_forget_list=True) is True

        for feedback_id in (in_session, sessionless):
            row = await db.execute(
                "SELECT intent, observed, evidence FROM game_problem_feedback WHERE id = ?", (feedback_id,)
            )
            record = row[0]
            assert "小星星" not in record["intent"] and "一位观众" in record["intent"]
            assert "小星星" not in record["observed"] and "一位观众" in record["observed"]
            assert "小星星" not in record["evidence"]
            parsed = json.loads(record["evidence"])
            assert isinstance(parsed, list), "替换后 evidence 仍是合法 JSON"
            if feedback_id == in_session:
                assert parsed[0]["detail"]["error"] == "一位观众 挡住了熔炉", "JSON 里嵌套两层的字符串值也被替换"
            else:
                assert parsed[0]["note"] == "等 一位观众 中"
    finally:
        await privacy.close()
        await db.close()


async def test_delete_player_scrubs_problem_feedback_including_sessionless_rows(tmp_path: Path) -> None:
    db, privacy = await _wired_privacy(tmp_path, "player-fb")
    try:
        session_id = await db.sessions.insert_live_session(stream_id="p", platform="bilibili", started_at_ms=1_000)
        player = await db.game_players.meet_player(
            game="minecraft", uuid="uuid-alex", name="Alex", live_session_id=session_id, at_ms=1_010
        )
        in_session = await db.game_problem_feedback.create_feedback(
            game="minecraft",
            source="minecraft",
            kind="blocked",
            intent="跟 Alex 换绿宝石",
            observed="Alex 一直不接单",
            evidence=[{"type": "environment", "players": {"nearby": "Alex"}}],
            live_session_id=session_id,
        )
        sessionless = await db.game_problem_feedback.create_feedback(
            game="minecraft",
            source="minecraft",
            kind="unexpected",
            intent="请 Alex 帮忙开权限",
            observed="Alex 不在",
        )

        assert await privacy.delete_player(player_id=player.id) is True

        for feedback_id in (in_session, sessionless):
            row = await db.execute(
                "SELECT intent, observed, evidence FROM game_problem_feedback WHERE id = ?", (feedback_id,)
            )
            record = row[0]
            assert "Alex" not in record["intent"] and "一位玩家" in record["intent"]
            assert "Alex" not in record["observed"] and "一位玩家" in record["observed"]
            assert "Alex" not in record["evidence"]
            assert isinstance(json.loads(record["evidence"]), list)
    finally:
        await privacy.close()
        await db.close()


# -------------------- 截图（attach_snapshot / read_snapshot） --------------------


async def test_attach_snapshot_writes_file_and_appends_evidence(store: Any, db_path: Path) -> None:
    """附画面：文件落在根目录/<创建日期>/<记录编号>.jpg，证据末尾多一条 snapshot（相对路径、宽高、时刻）。"""
    repo = store.game_problem_feedback
    image = make_jpeg_bytes(width=4, height=3)
    feedback_id = await repo.create_feedback(
        game="minecraft", source="minecraft", kind="blocked", intent="想挖到铁矿", observed="附近没有"
    )
    created_at_ms = 1_760_000_000_000

    entry = await repo.attach_snapshot(feedback_id, created_at_ms, image)

    date_dir = datetime.fromtimestamp(created_at_ms / 1000).strftime("%Y-%m-%d")
    file_path = db_path.parent / "problem_feedback" / date_dir / f"{feedback_id}.jpg"
    assert file_path.is_file()
    assert file_path.read_bytes() == image
    assert entry == {
        "type": "snapshot",
        "path": f"problem_feedback/{date_dir}/{feedback_id}.jpg",
        "width": 4,
        "height": 3,
        "at_ms": created_at_ms,
    }
    row = await repo.get_feedback(feedback_id)
    assert row is not None
    assert row.evidence[-1] == entry


async def test_read_snapshot_roundtrip_and_missing_cases(store: Any, db_path: Path) -> None:
    """读画面：字节与写入一致；没有 snapshot 条目返回 None；文件删掉返回 None。"""
    repo = store.game_problem_feedback
    image = make_jpeg_bytes()
    created_at_ms = 1_760_000_000_000
    with_snapshot = await repo.create_feedback(
        game="minecraft",
        source="minecraft",
        kind="blocked",
        intent="i",
        observed="o",
        created_at_ms=created_at_ms,
    )
    await repo.attach_snapshot(with_snapshot, created_at_ms, image)
    without_snapshot = await repo.create_feedback(
        game="minecraft",
        source="minecraft",
        kind="blocked",
        intent="i",
        observed="o",
        created_at_ms=created_at_ms,
    )

    record = await repo.get_feedback(with_snapshot)
    assert record is not None
    assert await repo.read_snapshot(record) == image

    bare = await repo.get_feedback(without_snapshot)
    assert bare is not None
    assert await repo.read_snapshot(bare) is None

    date_dir = datetime.fromtimestamp(created_at_ms / 1000).strftime("%Y-%m-%d")
    (db_path.parent / "problem_feedback" / date_dir / f"{with_snapshot}.jpg").unlink()
    assert await repo.read_snapshot(record) is None


async def test_attach_snapshot_rejects_non_image_bytes(store: Any) -> None:
    repo = store.game_problem_feedback
    feedback_id = await repo.create_feedback(
        game="minecraft", source="minecraft", kind="blocked", intent="i", observed="o"
    )
    with pytest.raises(ValueError):
        await repo.attach_snapshot(feedback_id, 1_760_000_000_000, b"\xff\xd8\xffnot-a-real-jpeg")


async def test_attach_snapshot_rejects_missing_record(store: Any) -> None:
    with pytest.raises(ValueError):
        await store.game_problem_feedback.attach_snapshot(9999, 1_760_000_000_000, make_jpeg_bytes())


async def test_read_snapshot_ignores_tampered_path_in_evidence(store: Any, db_path: Path) -> None:
    """读取按根目录 + 创建日期 + 记录编号重拼路径，不采信证据里的 path 字符串。"""
    repo = store.game_problem_feedback
    image = make_jpeg_bytes()
    created_at_ms = 1_760_000_000_000
    feedback_id = await repo.create_feedback(
        game="minecraft",
        source="minecraft",
        kind="blocked",
        intent="i",
        observed="o",
        created_at_ms=created_at_ms,
    )
    await repo.attach_snapshot(feedback_id, created_at_ms, image)

    row = await repo.get_feedback(feedback_id)
    assert row is not None
    tampered = [dict(item, path="../../somewhere/evil.jpg") for item in row.evidence]
    assert await repo.replace_evidence(feedback_id, tampered) is True
    record = await repo.get_feedback(feedback_id)
    assert record is not None
    assert await repo.read_snapshot(record) == image
