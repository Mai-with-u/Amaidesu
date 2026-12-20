"""ToolCallRepo：工具调用记录的插入、error_message 截断与按工具聚合"""

from __future__ import annotations

from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.models.tool_calls import (
    TOOL_CALL_ERROR_MESSAGE_MAX_LEN,
    NewToolCall,
)
from src.modules.storage.repos.tool_calls import ToolCallRepo
from src.modules.tools.models import (
    TOOL_CALL_OUTCOME_CIRCUIT_TRIPPED,
    TOOL_CALL_OUTCOME_DISABLED,
    TOOL_CALL_OUTCOME_ERROR,
    TOOL_CALL_OUTCOME_SUCCESS,
    TOOL_CALL_OUTCOME_UNKNOWN_TOOL,
)


def _record(**overrides: object) -> NewToolCall:
    base: dict[str, object] = {
        "live_session_id": 1,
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
    return NewToolCall.model_validate(base)


async def test_insert_and_aggregate_by_tool(store: SQLiteDatabase) -> None:
    repo = ToolCallRepo(store.manager)
    await store.execute(
        "INSERT INTO live_sessions (platform, started_at_ms, updated_at_ms) VALUES ('bilibili', 900, 900)"
    )
    await repo.insert(_record(outcome=TOOL_CALL_OUTCOME_SUCCESS, duration_ms=500))
    await repo.insert(_record(outcome=TOOL_CALL_OUTCOME_SUCCESS, duration_ms=1500))
    await repo.insert(_record(outcome=TOOL_CALL_OUTCOME_ERROR, duration_ms=2000, error_message="超时"))
    await repo.insert(_record(outcome=TOOL_CALL_OUTCOME_UNKNOWN_TOOL, tool_name="web_serch", duration_ms=0))
    await repo.insert(_record(outcome=TOOL_CALL_OUTCOME_DISABLED, duration_ms=0))
    await repo.insert(_record(outcome=TOOL_CALL_OUTCOME_CIRCUIT_TRIPPED, duration_ms=0))
    await repo.insert(_record(tool_name="obs_take_screenshot", outcome=TOOL_CALL_OUTCOME_SUCCESS, duration_ms=100))

    stats = await repo.aggregate_by_tool(live_session_id=1)
    # 按调用数降序，同数按名升序；未知工具按请求里的名字单列一组
    assert [s.tool_name for s in stats] == ["web_search", "obs_take_screenshot", "web_serch"]
    web = stats[0]
    assert (web.total, web.success_count, web.error_count, web.rejected_count) == (5, 2, 1, 2)
    assert web.slowest_duration_ms == 2000
    assert abs(web.avg_duration_ms - 800.0) < 1e-6
    shot = stats[1]
    assert (shot.total, shot.success_count, shot.error_count, shot.rejected_count) == (1, 1, 0, 0)


async def test_aggregate_empty_session_returns_empty_list(store: SQLiteDatabase) -> None:
    repo = ToolCallRepo(store.manager)
    await store.execute(
        "INSERT INTO live_sessions (platform, started_at_ms, updated_at_ms) VALUES ('bilibili', 900, 900)"
    )
    assert await repo.aggregate_by_tool(live_session_id=1) == []


async def test_insert_truncates_long_error_message(store: SQLiteDatabase) -> None:
    repo = ToolCallRepo(store.manager)
    await store.execute(
        "INSERT INTO live_sessions (platform, started_at_ms, updated_at_ms) VALUES ('bilibili', 900, 900)"
    )
    long_message = "x" * (TOOL_CALL_ERROR_MESSAGE_MAX_LEN + 100)
    await repo.insert(_record(outcome=TOOL_CALL_OUTCOME_ERROR, error_message=long_message))
    rows = await store.execute("SELECT error_message FROM tool_calls")
    assert len(str(rows[0]["error_message"])) == TOOL_CALL_ERROR_MESSAGE_MAX_LEN
