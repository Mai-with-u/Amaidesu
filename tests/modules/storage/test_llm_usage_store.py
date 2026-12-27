"""llm_usage / llm_requests 落库链路：仓储往返、LLMManager 旁路落库与降级、上下文解剖出库"""

from __future__ import annotations

import json
from pathlib import Path
import pytest

from src.modules.llm.readers import read_latest_breakdowns
from src.modules.diagnostics.writer import DiagnosticsWriter
from src.modules.llm.payload import Response, Usage
from src.modules.storage.database import SQLiteDatabase
from tests.modules.storage.helpers import make_llm_manager

_SECTION_KEYS = {"messages", "mcp_tools", "system_tools", "skills", "system"}


class _FakeUsageClient:
    async def generate(self, request, **kwargs) -> Response:
        usage = Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15)
        return Response(success=True, content="回复", model="glm-4.7", usage=usage)


async def test_insert_llm_usage_roundtrip(store: SQLiteDatabase) -> None:
    rowid = await store.llm.insert_llm_usage(
        model_name="glm-4.7",
        provider_name="zhipu",
        request_type="chat",
        prompt_tokens=100,
        completion_tokens=50,
        total_tokens=150,
        cache_hit_tokens=80,
        cache_miss_tokens=20,
        cost=0.0123,
        duration_ms=850,
        profile_name="llm",
        timestamp_ms=1_700_000_000_000,
    )
    row = (await store.execute("SELECT * FROM llm_usage WHERE id=?", (rowid,)))[0]
    expected = {
        "model_name": "glm-4.7",
        "provider_name": "zhipu",
        "profile_name": "llm",
        "request_type": "chat",
        "prompt_tokens": 100,
        "total_tokens": 150,
        "cache_hit_tokens": 80,
        "cache_miss_tokens": 20,
        "duration_ms": 850,
        "timestamp_ms": 1_700_000_000_000,
        "assign_name": None,
        "live_session_id": None,
    }
    assert {k: row[k] for k in expected} == expected
    assert row["cost"] == pytest.approx(0.0123)


async def test_successful_call_persists_llm_usage(store: SQLiteDatabase) -> None:
    manager = await make_llm_manager(_FakeUsageClient(), llm_repo=store.llm)
    assert (await manager.generate("你好", profile="planner")).success

    (row,) = await store.execute("SELECT * FROM llm_usage")
    assert (row["model_name"], row["provider_name"], row["profile_name"]) == ("glm-4.7", "fake", "planner")
    assert (row["prompt_tokens"], row["total_tokens"]) == (10, 15) and row["duration_ms"] >= 0


async def test_missing_or_failing_repo_does_not_break_call(store: SQLiteDatabase, monkeypatch) -> None:
    manager = await make_llm_manager(_FakeUsageClient())
    assert (await manager.generate("你好", profile="planner")).success

    async def _boom(**kwargs):
        raise RuntimeError("db locked")

    manager = await make_llm_manager(_FakeUsageClient(), llm_repo=store.llm)
    monkeypatch.setattr(manager._observer._llm_repo, "insert_llm_usage", _boom)
    assert (await manager.generate("你好", profile="planner")).success


async def test_breakdown_goes_to_diagnostics(store: SQLiteDatabase, tmp_path: Path) -> None:
    """breakdown 不落库（列为 NULL），正文与分段占用走诊断小时流与 latest 快照。"""
    writer = DiagnosticsWriter(base_dir=tmp_path, retention_days=0)
    manager = await make_llm_manager(_FakeUsageClient(), llm_repo=store.llm, diagnostics_writer=writer)
    result = await manager.generate("你好", profile="planner")
    assert result.success
    writer.stop()

    cols = {row["name"] for row in await store.execute("PRAGMA table_info(llm_requests)")}
    assert "breakdown_json" not in cols  # v17 起死列退役，分段占用只走诊断文件
    (stream,) = list((tmp_path / "llm_requests").rglob("*.jsonl"))
    record = json.loads(stream.read_text(encoding="utf-8").strip())
    breakdown = record["breakdown"]
    assert record["request_id"] == breakdown["request_id"] == result.request_id
    assert (breakdown["api_prompt_tokens"], breakdown["calibrated"]) == (10, True)
    assert {section["key"] for section in breakdown["sections"]} == _SECTION_KEYS
    assert isinstance(record["timestamp_ms"], int)
    assert read_latest_breakdowns(writer)["glm-4.7"]["request_id"] == result.request_id


async def test_breakdown_not_persisted_diagnostics_is_authoritative(store: SQLiteDatabase, tmp_path: Path) -> None:
    """分段占用不落库（列已随 v17 退役）：诊断小时流与 latest 快照是唯一数据源。"""
    writer = DiagnosticsWriter(base_dir=tmp_path, retention_days=0)
    manager = await make_llm_manager(_FakeUsageClient(), llm_repo=store.llm, diagnostics_writer=writer)
    result = await manager.generate("你好", profile="planner")
    writer.stop()

    cols = {row["name"] for row in await store.execute("PRAGMA table_info(llm_requests)")}
    assert "breakdown_json" not in cols
    (stream,) = list((tmp_path / "llm_requests").rglob("*.jsonl"))
    record = json.loads(stream.read_text(encoding="utf-8").strip())
    assert record["breakdown"]["request_id"] == result.request_id
    assert read_latest_breakdowns(writer)["glm-4.7"]["request_id"] == result.request_id


async def test_peak_prompt_tokens_per_model(store: SQLiteDatabase) -> None:
    """每模型各自取 prompt_tokens 最大那行的值与请求 ID（"单笔峰值占用"分子）。

    峰值行可以不是最新一笔；峰值行未关联请求（request_id 为 NULL）不炸、返回 None。
    """
    insert = store.llm.insert_llm_usage
    await insert(
        model_name="glm-4.7",
        provider_name="zhipu",
        request_type="chat",
        prompt_tokens=100,
        request_id="g-small",
        timestamp_ms=1_000,
    )
    await insert(
        model_name="glm-4.7",
        provider_name="zhipu",
        request_type="chat",
        prompt_tokens=700,
        request_id="g-peak",
        timestamp_ms=3_000,
    )
    await insert(
        model_name="glm-4.7",
        provider_name="zhipu",
        request_type="chat",
        prompt_tokens=500,
        request_id="g-latest-not-peak",
        timestamp_ms=6_000,
    )
    await insert(
        model_name="deepseek-flash",
        provider_name="deepseek",
        request_type="chat",
        prompt_tokens=300,
        request_id="d-small",
        timestamp_ms=2_000,
    )
    await insert(
        model_name="deepseek-flash",
        provider_name="deepseek",
        request_type="chat",
        prompt_tokens=900,  # 峰值行无 request_id（旁路聚合可能不关联请求）
        timestamp_ms=5_000,
    )

    rows = {row["model_name"]: row for row in await store.llm.llm_usage_by_model()}
    assert rows["glm-4.7"]["peak_prompt_tokens"] == 700
    assert rows["glm-4.7"]["peak_request_id"] == "g-peak"
    assert (rows["deepseek-flash"]["peak_prompt_tokens"], rows["deepseek-flash"]["peak_request_id"]) == (900, None)


async def test_usage_by_model_empty_table_returns_empty(store: SQLiteDatabase) -> None:
    assert await store.llm.llm_usage_by_model() == []


async def test_summarize_usage_cost_by_sessions_covers_all_requested(store: SQLiteDatabase) -> None:
    """逐场花费批量聚合：同场多笔求和，请求的每个场次都在返回里（无 usage 行为 0）。

    花费口径与单场版 ``summarize_usage_by_session`` 一致（同场对照相等）；
    无场次归属的场间消耗行不计入任何一场；空请求返回空映射。
    """
    s1 = await store.sessions.insert_live_session(started_at_ms=1_700_000_000_000)
    s2 = await store.sessions.insert_live_session(started_at_ms=1_700_003_600_000)
    insert = store.llm.insert_llm_usage
    for sid, cost in [(s1, 0.012), (s1, 0.008), (s2, 0.5)]:
        await insert(
            model_name="glm-4.7",
            provider_name="zhipu",
            request_type="chat",
            cost=cost,
            live_session_id=sid,
            timestamp_ms=1_700_000_000_000,
        )
    await insert(
        model_name="glm-4.7",
        provider_name="zhipu",
        request_type="chat",
        cost=9.99,
        live_session_id=None,  # 场间消耗
        timestamp_ms=1_700_000_000_000,
    )

    costs = await store.llm.summarize_usage_cost_by_sessions(live_session_ids=[s1, s2, 999])

    assert set(costs) == {s1, s2, 999}
    assert costs[s1] == pytest.approx(0.02)
    assert costs[s2] == pytest.approx(0.5)
    assert costs[999] == 0.0
    single = await store.llm.summarize_usage_by_session(live_session_id=s1)
    assert costs[s1] == pytest.approx(single["cost"])

    assert await store.llm.summarize_usage_cost_by_sessions(live_session_ids=[]) == {}


async def test_summarize_usage_tokens_by_sessions_covers_all_requested(store: SQLiteDatabase) -> None:
    """逐场 token 用量批量聚合：同场多笔求和，请求的每个场次都在返回里（无 usage 行为 0）。

    口径为 llm_usage.total_tokens 按场求和（输入+输出）；无场次归属的
    场间消耗行不计入任何一场；空请求返回空映射。
    """
    s1 = await store.sessions.insert_live_session(started_at_ms=1_700_000_000_000)
    s2 = await store.sessions.insert_live_session(started_at_ms=1_700_003_600_000)
    insert = store.llm.insert_llm_usage
    for sid, total_tokens in [(s1, 150), (s1, 250), (s2, 900)]:
        await insert(
            model_name="glm-4.7",
            provider_name="zhipu",
            request_type="chat",
            total_tokens=total_tokens,
            live_session_id=sid,
            timestamp_ms=1_700_000_000_000,
        )
    await insert(
        model_name="glm-4.7",
        provider_name="zhipu",
        request_type="chat",
        total_tokens=777,
        live_session_id=None,  # 场间消耗
        timestamp_ms=1_700_000_000_000,
    )

    tokens = await store.llm.summarize_usage_tokens_by_sessions(live_session_ids=[s1, s2, 999])

    assert set(tokens) == {s1, s2, 999}
    assert tokens[s1] == 400
    assert tokens[s2] == 900
    assert tokens[999] == 0

    assert await store.llm.summarize_usage_tokens_by_sessions(live_session_ids=[]) == {}


async def test_llm_usage_model_ts_index_exists(store: SQLiteDatabase) -> None:
    """``(model_name, timestamp_ms)`` 索引在库：按模型的聚合与时间定位查询依赖它走索引查找。"""
    names = {row["name"] for row in await store.execute("PRAGMA index_list('llm_usage')")}
    assert "idx_llm_usage_model_ts" in names
