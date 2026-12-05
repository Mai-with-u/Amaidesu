"""storage/bootstrap.py 单元测试

覆盖 ``build_database``：
- 读 ``[sqlite]`` 段构造库并完成建表（启动闸门表全部就位）
- 重复调用幂等（同一路径再次初始化不报错）
- 缺 sqlite 段走默认路径（默认路径被替换成临时目录，真实默认库绝不触碰）
- config 非 dict 抛 TypeError
- 测试环境打开项目真实库会直接失败（根 conftest 的防护）
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

import src.modules.storage.bootstrap as bootstrap_module
from src.modules.storage._default_path import DEFAULT_DB_PATH
from src.modules.storage.bootstrap import build_database
from src.modules.storage.schema import SCHEMA_VERSION, list_expected_tables
from tests.modules.storage.helpers import make_jpeg_bytes


@pytest.fixture
def tmp_db_dir(tmp_path: Path) -> Path:
    db_dir = tmp_path / "storage_bootstrap"
    db_dir.mkdir(parents=True, exist_ok=True)
    return db_dir


@pytest.mark.asyncio
async def test_build_database_creates_tables(tmp_db_dir: Path) -> None:
    config = {"sqlite": {"db_path": str(tmp_db_dir / "test.db"), "busy_timeout_ms": 5000}}
    database = await build_database(config)
    try:
        assert database.db_path == tmp_db_dir / "test.db"
        for table in list_expected_tables():
            assert await database.table_exists(table), f"缺表 {table}"
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_build_database_idempotent(tmp_db_dir: Path) -> None:
    config = {"sqlite": {"db_path": str(tmp_db_dir / "twice.db")}}
    first = await build_database(config)
    await first.close()
    second = await build_database(config)
    try:
        assert await second.get_schema_version() == SCHEMA_VERSION
        assert await second.table_exists("commitments")
    finally:
        await second.close()


@pytest.mark.asyncio
async def test_build_database_defaults_without_sqlite_section(
    tmp_db_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_default = tmp_db_dir / "default.db"
    monkeypatch.setattr(bootstrap_module, "DEFAULT_DB_PATH", fake_default)
    database = await build_database({})
    try:
        assert database.db_path == fake_default
        assert fake_default.exists()
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_build_database_rejects_non_dict() -> None:
    with pytest.raises(TypeError):
        await build_database(None)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_build_database_forwards_snapshot_root_to_problem_feedback_repo(tmp_db_dir: Path, tmp_path: Path) -> None:
    """传入的截图根目录落到问题反馈仓储：附画面写进该目录，读取按同一根目录重拼路径。"""
    snapshot_root = tmp_path / "snapshots"
    database = await build_database({"sqlite": {"db_path": str(tmp_db_dir / "snap.db")}}, snapshot_root=snapshot_root)
    try:
        repo = database.game_problem_feedback
        feedback_id = await repo.create_feedback(
            game="minecraft",
            source="minecraft",
            kind="blocked",
            intent="想挖到铁矿",
            observed="附近没有",
            created_at_ms=1_760_000_000_000,
        )
        image = make_jpeg_bytes(width=4, height=3)
        await repo.attach_snapshot(feedback_id, 1_760_000_000_000, image)
        date_dir = datetime.fromtimestamp(1_760_000_000_000 / 1000).strftime("%Y-%m-%d")
        assert (snapshot_root / date_dir / f"{feedback_id}.jpg").is_file()

        record = await repo.get_feedback(feedback_id)
        assert record is not None
        assert await repo.read_snapshot(record) == image
    finally:
        await database.close()


def test_main_wires_problem_feedback_snapshot_root_from_diagnostics_base_dir() -> None:
    """组合根装配契约：main.py 构造 SQLiteDatabase 时传 snapshot_root，且由诊断落盘根目录常量拼出。

    截图是诊断产物，落盘根目录的唯一事实源在诊断模块；本断言防止重构挪动后
    组合根静默丢掉这根接线（丢掉后截图功能退化为不可用）。
    """
    main_source = (Path(__file__).parents[3] / "main.py").read_text(encoding="utf-8")
    assert 'build_database(config, snapshot_root=DEFAULT_BASE_DIR / "problem_feedback")' in main_source
    # 从包入口或其子模块导入都可，不绑定具体导入写法
    assert re.search(r"from src\.modules\.diagnostics(\.\w+)? import [^\n]*\bDEFAULT_BASE_DIR\b", main_source)


@pytest.mark.parametrize("target", [DEFAULT_DB_PATH, f"file:{DEFAULT_DB_PATH}?mode=ro"], ids=["path", "uri"])
def test_tests_cannot_open_the_project_database(target: str | Path) -> None:
    """组合根配置漏写 db_path 会回退到项目真实库；测试里任何打开它的尝试都在连接前被拦下。"""
    with pytest.raises(pytest.fail.Exception, match="项目真实库"):
        sqlite3.connect(target)
