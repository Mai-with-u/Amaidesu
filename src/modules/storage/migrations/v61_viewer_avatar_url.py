"""v60 → v61：``viewers`` 加 ``avatar_url`` 列，存观众头像图床 URL。

B 站直播开放平台的消息携带用户头像图床链接（``uface``），此前在采集器装配
事件载荷时被丢弃。现在事件载荷带上该链接，记录器随身份解析写入 ``viewers``，
WebUI 直接热链平台图床显示头像；拿不到头像的来源（模拟观众、控制台注入等）
该列为空串，展示层回退首字彩色圆徽。

纯新增：一列新默认值，无数据搬移。幂等保证：``column_exists`` 检查后才
``ALTER TABLE``，重复执行零变更；列已存在（新建库由建表汇总建好）时本回调
无操作。
"""

from __future__ import annotations

import sqlite3

from src.modules.storage.migrations._common import column_exists


def migrate(conn: sqlite3.Connection) -> None:
    """给 ``viewers`` 补 ``avatar_url`` 列（旧库升级路径；缺才执行）。"""
    if not column_exists(conn, "viewers", "avatar_url"):
        conn.execute("ALTER TABLE viewers ADD COLUMN avatar_url TEXT NOT NULL DEFAULT ''")


__all__ = ["migrate"]
