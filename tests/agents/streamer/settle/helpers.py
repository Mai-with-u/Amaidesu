"""下播整理测试共享的数据工厂（夹具在同级 conftest.py；自 test_session_settle.py 迁入）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, List, Optional

import pytest

from src.agents.streamer.memory.settle import (
    SessionSettler,
)
from src.modules.background import BackgroundTaskRegistry
from src.modules.llm.payload import Response
from src.modules.prompts import PromptManager
from src.modules.storage.database import SQLiteDatabase
from tests.modules.llm.fakes import FakeLLMManager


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


def make_settler(
    store: SQLiteDatabase,
    llm: Any,
    prompt_manager: PromptManager,
    *,
    games: Optional[List[str]] = None,
    cue_log_repo: Any = None,
    task_registry: Optional[BackgroundTaskRegistry] = None,
) -> SessionSettler:
    return SessionSettler(
        sessions_repo=store.sessions,
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        event_repo=store.events,
        archive_repo=store.archive,
        llm_service=llm,
        prompt_manager=prompt_manager,
        game_names_provider=lambda: ["Minecraft"] if games is None else games,
        task_registry=task_registry,
        clock=lambda: 7_777,
        cue_log_repo=cue_log_repo,
    )


async def ended_session(store: SQLiteDatabase, *, kind: str = "live", started_at_ms: int = 1_000) -> int:
    session_id = await store.sessions.insert_live_session(started_at_ms=started_at_ms, kind=kind)
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=started_at_ms + 1_800_000)
    return session_id


async def speech(
    store: SQLiteDatabase,
    session_id: int,
    content: str,
    *,
    timestamp_ms: int = 1_100,
    dropped_at_ms: Optional[int] = None,
    reply_to_message_id: Optional[str] = None,
    message_id: Optional[str] = None,
    viewer_id: Optional[int] = None,
    simulated: bool = False,
    memory_refs: Optional[str] = None,
) -> int:
    return await store.chat.insert_live_chat(
        live_session_id=session_id,
        timestamp_ms=timestamp_ms,
        sender_role="assistant",
        content=content,
        message_type="speech",
        message_id=message_id,
        reply_to_message_id=reply_to_message_id,
        dropped_at_ms=dropped_at_ms,
        viewer_id=viewer_id,
        simulated=simulated,
        memory_refs=memory_refs,
    )


async def viewer_message(
    store: SQLiteDatabase, session_id: int, *, content: str, message_id: str, simulated: bool = False
) -> int:
    return await store.chat.insert_live_chat(
        live_session_id=session_id,
        timestamp_ms=1_050,
        sender_role="viewer",
        content=content,
        message_type="danmaku",
        message_id=message_id,
        sender_id="u1",
        sender_name="阿杰",
        viewer_id=9,
        simulated=simulated,
    )


def reply(*contents: str) -> FakeLLMManager:
    return FakeLLMManager(responses=[Response(success=True, content=content) for content in contents])
