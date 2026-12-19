"""v58 → v59：新增工具调用记录表 ``tool_calls``。

ToolRegistry.invoke 出口埋点的统计落点：每次工具调用一行，五种结局
（success / error / unknown_tool / disabled / circuit_tripped）。未知、停用、
熔断三条短路路径此前不广播 tool.result 事件，本表是它们唯一的统计落点。

纯建表，无数据搬移。幂等保证：``CREATE TABLE IF NOT EXISTS`` + 索引
``IF NOT EXISTS``，重复执行零变更；表已存在（新建库由建表汇总建好）时本
回调无操作。
"""

from __future__ import annotations

import sqlite3

from src.modules.storage.migrations._common import table_exists
from src.modules.storage.schema import _TOOL_CALLS_SQL


def migrate(conn: sqlite3.Connection) -> None:
    """补建 ``tool_calls`` 表与会话索引（旧库升级路径；缺表才执行）。"""
    if table_exists(conn, "tool_calls"):
        return
    conn.executescript(_TOOL_CALLS_SQL)


__all__ = ["migrate"]
