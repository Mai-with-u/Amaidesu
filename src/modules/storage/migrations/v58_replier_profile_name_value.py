"""v57 → v58：LLM 请求历史的 profile_name 值改写为规范拼法 replier。

组件正名：replyer 是 replier 的旧式英语拼法，运行期用途 profile 名已统一改为
replier（配置键改名见 model.toml v2.0.49 升级钩子）。存量行的 profile_name 值
若不同步改写，dashboard 的 LLM 用量页与请求明细按 profile_name 分组后，同一
用途会拆成两组、口径断开。

改写范围：``llm_usage`` 与 ``llm_requests`` 两表中 ``profile_name = 'replyer'``
的行原地改为 ``'replier'``。只动这一精确值——历史遗留值域（``llm/llm_fast/``
``llm_summary/vlm`` 等）原样保留，不伪造历史。

幂等保证：UPDATE 带 WHERE 精确匹配旧值，对已迁移数据重复执行零行变更。
"""

from __future__ import annotations

import sqlite3

from src.modules.storage.migrations._common import table_exists

_TABLES = ("llm_usage", "llm_requests")


def migrate(conn: sqlite3.Connection) -> None:
    """把两表存量行的 profile_name='replyer' 原地改写为 'replier'（缺表的极简测试夹具跳过）。"""
    for table in _TABLES:
        if not table_exists(conn, table):
            continue
        with conn:
            conn.execute(
                f"UPDATE {table} SET profile_name = 'replier' WHERE profile_name = 'replyer'"  # noqa: S608 表名与值为代码内常量
            )


__all__ = ["migrate"]
