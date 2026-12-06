# SPDX-License-Identifier: GPL-3.0-only
"""下播整理测试共享夹具（自 test_session_settle.py 迁入；store 只覆盖本子目录，不影响根 conftest 对其他测试的注入）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.modules.prompts import PromptManager
from src.modules.storage.database import SQLiteDatabase


@pytest.fixture(scope="module")
def prompt_manager() -> PromptManager:
    manager = PromptManager(auto_scan_src=True)
    manager.load_all()
    return manager


@pytest.fixture()
async def store(tmp_path: Path):
    db = SQLiteDatabase(tmp_path / "settle.db")
    await db.initialize()
    try:
        yield db
    finally:
        await db.close()
