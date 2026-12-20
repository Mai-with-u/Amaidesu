"""ToolCallRecorder：场次归属解析与 tool_calls 落库；归属失败跳过并记 debug"""

from __future__ import annotations

from typing import List, Optional

from loguru import logger

from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.repos.tool_calls import ToolCallRepo
from src.modules.storage.tool_call_recorder import ToolCallRecorder
from src.modules.tools.models import TOOL_CALL_OUTCOME_SUCCESS, ToolCallObservation


class _FakeSessionManager:
    """resolve_attribution_pk 可编排的场次管理替身。"""

    def __init__(self, result: Optional[int] = None, error: Optional[Exception] = None) -> None:
        self._result = result
        self._error = error

    async def resolve_attribution_pk(self) -> Optional[int]:
        if self._error is not None:
            raise self._error
        return self._result


def _observation(**overrides: object) -> ToolCallObservation:
    base: dict[str, object] = {
        "tool_name": "web_search",
        "outcome": TOOL_CALL_OUTCOME_SUCCESS,
        "caller_source": "planner-react",
        "invoking_agent": "streamer",
        "round_id": "r1",
        "started_ms": 1000,
        "ended_ms": 1500,
        "duration_ms": 500,
        "error_message": "",
    }
    base.update(overrides)
    return ToolCallObservation(**base)  # type: ignore[arg-type]


async def _recorded_rows(store: SQLiteDatabase) -> List[object]:
    return await store.execute("SELECT * FROM tool_calls")


async def test_record_resolves_session_and_inserts(store: SQLiteDatabase) -> None:
    await store.execute(
        "INSERT INTO live_sessions (platform, started_at_ms, updated_at_ms) VALUES ('bilibili', 900, 900)"
    )
    repo = ToolCallRepo(store.manager)
    recorder = ToolCallRecorder(repo=repo, session_manager=_FakeSessionManager(result=1))
    await recorder.record(_observation())
    rows = await _recorded_rows(store)
    assert len(rows) == 1
    row = dict(rows[0])  # type: ignore[arg-type]
    assert row["live_session_id"] == 1
    assert row["tool_name"] == "web_search" and row["outcome"] == TOOL_CALL_OUTCOME_SUCCESS
    assert row["caller_source"] == "planner-react" and row["invoking_agent"] == "streamer" and row["round_id"] == "r1"
    assert row["started_ms"] == 1000 and row["duration_ms"] == 500


async def test_record_skips_without_session_with_debug_log(store: SQLiteDatabase) -> None:
    repo = ToolCallRepo(store.manager)
    recorder = ToolCallRecorder(repo=repo, session_manager=_FakeSessionManager(result=None))
    messages: List[str] = []
    handler_id = logger.add(lambda m: messages.append(str(m)), level="DEBUG")
    try:
        await recorder.record(_observation())
    finally:
        logger.remove(handler_id)
    assert await _recorded_rows(store) == []
    assert any("无归属场次" in m for m in messages)


async def test_record_skips_on_resolution_failure_with_debug_log(store: SQLiteDatabase) -> None:
    repo = ToolCallRepo(store.manager)
    recorder = ToolCallRecorder(
        repo=repo, session_manager=_FakeSessionManager(error=RuntimeError("session manager down"))
    )
    messages: List[str] = []
    handler_id = logger.add(lambda m: messages.append(str(m)), level="DEBUG")
    try:
        await recorder.record(_observation())
    finally:
        logger.remove(handler_id)
    assert await _recorded_rows(store) == []
    assert any("场次归属解析失败" in m for m in messages)
