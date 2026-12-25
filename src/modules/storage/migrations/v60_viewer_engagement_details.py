"""v59 → v60：新增观众交往明细表 ``viewer_visits`` / ``viewer_likes``，``viewers`` 加 ``like_count`` 列。

进房与点赞此前只留事件日志（运维清理对象，超期消失），“到场”这条交往线在库里
零痕迹：迎宾的“上次来访”只数发过言的观众，沉默到场者在数据里是隐形人。本次补建
两张明细表作为事实源（进房每次一行不去重；点赞每次聚合推送一行），``viewers``
上的来访场次等累计数字降级为派生缓存；``like_count`` 列承接点赞的累计计数。

纯新增：两张新表 + 一列新默认值，无数据搬移。幂等保证：``CREATE TABLE IF NOT
EXISTS`` + 索引 ``IF NOT EXISTS`` + ``column_exists`` 后才 ``ALTER TABLE``，重复
执行零变更；表与列已存在（新建库由建表汇总建好）时本回调无操作。
"""

from __future__ import annotations

import sqlite3

from src.modules.storage.migrations._common import column_exists, table_exists
from src.modules.storage.schema import _VIEWER_LIKES_SQL, _VIEWER_VISITS_SQL


def migrate(conn: sqlite3.Connection) -> None:
    """补建两张交往明细表并给 ``viewers`` 补 ``like_count`` 列（旧库升级路径；缺才执行）。"""
    if not table_exists(conn, "viewer_visits"):
        conn.executescript(_VIEWER_VISITS_SQL)
    if not table_exists(conn, "viewer_likes"):
        conn.executescript(_VIEWER_LIKES_SQL)
    if not column_exists(conn, "viewers", "like_count"):
        conn.execute("ALTER TABLE viewers ADD COLUMN like_count INTEGER NOT NULL DEFAULT 0")


__all__ = ["migrate"]
