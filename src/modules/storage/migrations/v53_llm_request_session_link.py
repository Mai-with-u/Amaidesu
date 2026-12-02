"""v52 → v53：``llm_requests`` 请求明细关联直播场次（加列 + 索引 + 精确回填）。

- ``llm_requests`` 增加 ``live_session_id``（INTEGER 可空）：归属直播场次
  主键，与 ``llm_usage.live_session_id`` 同口径（调用完成时刻的活跃场次；
  NULL = 场间消耗）。新行由写侧在落库时解析写入，失败请求自此也有归属。
- 建索引 ``idx_llm_requests_session_ts (live_session_id, timestamp_ms)``：
  历史页按场次筛选走时间倒序分页。索引只在本迁移里建（给既有表加的列，
  建表汇总执行那一刻还不存在，索引进建表汇总会在旧库上炸"no such column"）。
- 存量精确回填：能经 ``request_id`` 连接 ``llm_usage`` 取到场次主键的存量行
  （成功且带用量的请求）补写归属；失败请求无 usage 行可连，保持 NULL——
  时间窗近似归属会错归场后收尾调用，不做。

幂等：加列与索引走存在性检查；回填带 ``live_session_id IS NULL`` 守卫且
仅在 ``llm_usage`` 侧确有非空场次可取时才写（EXISTS），重复执行零变更。
"""

from __future__ import annotations

import sqlite3

from src.modules.storage.migrations._common import column_exists, table_exists

_BACKFILL_SQL = """
UPDATE llm_requests
SET live_session_id = (
    SELECT u.live_session_id
    FROM llm_usage u
    WHERE u.request_id = llm_requests.request_id
      AND u.live_session_id IS NOT NULL
    LIMIT 1
)
WHERE live_session_id IS NULL
  AND EXISTS (
    SELECT 1
    FROM llm_usage u2
    WHERE u2.request_id = llm_requests.request_id
      AND u2.live_session_id IS NOT NULL
  )
""".strip()


def migrate(conn: sqlite3.Connection) -> None:
    """原地修改、幂等：表与列存在性检查保证对新建库与已迁移库安全。"""
    if not table_exists(conn, "llm_requests"):
        return
    if not column_exists(conn, "llm_requests", "live_session_id"):
        conn.execute("ALTER TABLE llm_requests ADD COLUMN live_session_id INTEGER")
    # IF NOT EXISTS 自带幂等，无需存在性检查
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_llm_requests_session_ts ON llm_requests(live_session_id, timestamp_ms)"
    )
    conn.execute(_BACKFILL_SQL)


__all__ = ["migrate"]
