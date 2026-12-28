"""核对工作表迁移、旧记录导入和通知消费。"""

import sqlite3

from src.modules.storage.migrations.v63_game_work import migrate


async def test_migrate_work_only_once(store, tmp_path):
    legacy = tmp_path / "work.sqlite3"
    with sqlite3.connect(legacy) as conn:
        migrate(conn)
        conn.execute("INSERT INTO game_work VALUES('notice','visit/7','{}')")
        migrate(conn)
    conn.close()
    repo = store.game_work
    assert (await repo.restore(legacy))["notice"] == {"visit/7": {}}
    await repo.save({("notice", "visit/7"): None})
    assert "notice" not in await repo.restore(legacy)
