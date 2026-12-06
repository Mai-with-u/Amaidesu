"""GameProblemFeedbackDeliveryRepo（游戏问题反馈推送结果仓储）与 v55 → v56 迁移。

覆盖：建表与迁移幂等、同一记录同一渠道追加多行后的正序读取、
list_latest_deliveries 的逐记录逐渠道取最新、渠道互不影响、
没有行的记录编号不返回键、行到模型的 success 布尔转换。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.migrations.v56_game_problem_feedback_delivery import migrate as v56_migrate
from src.modules.storage.schema import SCHEMA_VERSION


async def test_fresh_db_has_game_problem_feedback_delivery_with_all_columns(db_path: Path) -> None:
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        assert await db.get_schema_version() == SCHEMA_VERSION
        columns = {row["name"] for row in await db.execute("PRAGMA table_info(game_problem_feedback_delivery)")}
        assert columns == {
            "id",
            "feedback_id",
            "channel",
            "success",
            "error",
            "issue_url",
            "created_at_ms",
        }
    finally:
        await db.close()


def test_v56_migrate_is_idempotent(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "idem.db")
    try:
        conn.execute("CREATE TABLE game_problem_feedback (id INTEGER PRIMARY KEY)")
        v56_migrate(conn)
        v56_migrate(conn)  # 第二次执行不报错、表仍在
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "game_problem_feedback_delivery" in tables
    finally:
        conn.close()


async def _feedback(db: SQLiteDatabase) -> int:
    return await db.game_problem_feedback.create_feedback(
        game="minecraft", source="minecraft", kind="blocked", intent="想做一副铁甲", observed="熔炉点不开"
    )


async def test_append_two_rows_same_channel_and_list_order(db_path: Path) -> None:
    """同一记录同一渠道追加两行：两行都在，list_deliveries 时间正序、同刻按编号正序，
    list_latest_deliveries 取到后写的那行。"""
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        feedback_id = await _feedback(db)
        repo = db.game_problem_feedback_delivery
        first_id = await repo.create_delivery(
            feedback_id=feedback_id,
            channel="maigo_group",
            success=False,
            error="频道未配置",
            created_at_ms=1_000,
        )
        second_id = await repo.create_delivery(
            feedback_id=feedback_id,
            channel="maigo_group",
            success=True,
            created_at_ms=1_000,
        )

        rows = await repo.list_deliveries(feedback_id)
        assert [row.id for row in rows] == [first_id, second_id], "同一时刻按编号正序"
        assert rows[0].success is False and rows[0].error == "频道未配置"
        assert rows[1].success is True and rows[1].error == ""

        latest = await repo.list_latest_deliveries([feedback_id])
        assert latest[feedback_id]["maigo_group"].id == second_id, "并列时刻取编号大的（后写的那行）"
    finally:
        await db.close()


async def test_channels_are_independent_and_latest_is_per_channel(db_path: Path) -> None:
    """两个渠道各取各的最新行；行到模型的 success 是布尔、时刻是传入值。"""
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        feedback_id = await _feedback(db)
        repo = db.game_problem_feedback_delivery
        maigo_old = await repo.create_delivery(
            feedback_id=feedback_id, channel="maigo_group", success=True, created_at_ms=2_000
        )
        issue = await repo.create_delivery(
            feedback_id=feedback_id,
            channel="github_issue",
            success=True,
            issue_url="https://github.com/example/repo/issues/7",
            created_at_ms=3_000,
        )
        maigo_new = await repo.create_delivery(
            feedback_id=feedback_id, channel="maigo_group", success=False, error="bot 未登录", created_at_ms=3_000
        )

        rows = await repo.list_deliveries(feedback_id)
        assert [(row.id, row.channel) for row in rows] == [
            (maigo_old, "maigo_group"),
            (issue, "github_issue"),
            (maigo_new, "maigo_group"),
        ], "时间正序（同刻按编号正序）"
        assert rows[1].issue_url == "https://github.com/example/repo/issues/7"
        assert rows[1].created_at_ms == 3_000
        assert rows[2].issue_url == ""

        latest = await repo.list_latest_deliveries([feedback_id])
        assert set(latest[feedback_id]) == {"maigo_group", "github_issue"}
        assert latest[feedback_id]["maigo_group"].id == maigo_new, "开发群渠道取后写的那行"
        assert latest[feedback_id]["github_issue"].id == issue, "GitHub 渠道不受开发群渠道追加影响"
        assert isinstance(latest[feedback_id]["github_issue"].success, bool)
        assert latest[feedback_id]["github_issue"].success is True
    finally:
        await db.close()


async def test_list_latest_deliveries_skips_feedback_without_rows(db_path: Path) -> None:
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        with_rows = await _feedback(db)
        without_rows = await _feedback(db)
        repo = db.game_problem_feedback_delivery
        await repo.create_delivery(feedback_id=with_rows, channel="maigo_group", success=True, created_at_ms=1_000)

        latest = await repo.list_latest_deliveries([with_rows, without_rows])
        assert set(latest) == {with_rows}, "没有行的记录编号不出现在返回里"

        assert await repo.list_latest_deliveries([]) == {}
    finally:
        await db.close()


async def test_create_delivery_defaults_timestamp_to_now(db_path: Path) -> None:
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        feedback_id = await _feedback(db)
        delivery_id = await db.game_problem_feedback_delivery.create_delivery(
            feedback_id=feedback_id, channel="maigo_group", success=True
        )
        rows = await db.game_problem_feedback_delivery.list_deliveries(feedback_id)
        assert rows[0].id == delivery_id
        assert rows[0].created_at_ms > 0
    finally:
        await db.close()
