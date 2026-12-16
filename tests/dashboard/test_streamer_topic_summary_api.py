"""观众话题摘要端点（GET /api/v1/streamer/audience-topic-summary）

空态语义与场次解析：无进行中场次、该场没有摘要时返回 has_summary=false
而非 404；仓储未装配返回 503。查询走真实 TopicRepo + 临时 SQLite 库。
"""

from __future__ import annotations

from typing import Any, Optional

from src.modules.storage.repos.topics import TopicRepo

from tests.dashboard.fakes import database_stub


class _FakeSessionManager:
    """场次主键解析替身：返回预设主键或 None（无进行中场次）。"""

    def __init__(self, pk: Optional[int]) -> None:
        self._pk = pk

    async def resolve_pk(self) -> Optional[int]:
        return self._pk


async def _seed_summary(store: Any, *, live_session_id: int, summary: str, end_ms: int) -> None:
    repo: TopicRepo = store.topics
    await repo.insert_timeline_summary(
        live_session_id=live_session_id, start_ms=end_ms - 60_000, end_ms=end_ms, summary=summary
    )


async def test_returns_latest_summary_of_active_session(api, store, initialized_config) -> None:
    await _seed_summary(store, live_session_id=7, summary="观众在聊下周的考试", end_ms=1_700_000)
    await _seed_summary(store, live_session_id=7, summary="观众在聊新皮肤", end_ms=1_800_000)
    client = await api(
        config_service=initialized_config,
        database=database_stub(topics=store.topics),
        session_manager=_FakeSessionManager(7),
    )

    res = await client.get("/api/v1/streamer/audience-topic-summary")

    assert res.status_code == 200
    body = res.json()
    assert body["has_summary"] is True
    assert body["live_session_id"] == 7
    # 同场两条摘要取 end_ms 最新的那条
    assert body["summary"] == "观众在聊新皮肤"
    assert body["updated_ms"] == 1_800_000


async def test_explicit_session_id_overrides_active_resolution(api, store, initialized_config) -> None:
    await _seed_summary(store, live_session_id=3, summary="历史场的摘要", end_ms=1_000_000)
    client = await api(
        config_service=initialized_config,
        database=database_stub(topics=store.topics),
        session_manager=_FakeSessionManager(None),
    )

    res = await client.get("/api/v1/streamer/audience-topic-summary?live_session_id=3")

    assert res.status_code == 200
    body = res.json()
    assert body == {
        "has_summary": True,
        "live_session_id": 3,
        "summary": "历史场的摘要",
        "updated_ms": 1_000_000,
    }


async def test_no_active_session_returns_empty_state(api, store, initialized_config) -> None:
    client = await api(
        config_service=initialized_config,
        database=database_stub(topics=store.topics),
        session_manager=_FakeSessionManager(None),
    )

    res = await client.get("/api/v1/streamer/audience-topic-summary")

    assert res.status_code == 200
    assert res.json() == {
        "has_summary": False,
        "live_session_id": None,
        "summary": None,
        "updated_ms": None,
    }


async def test_session_without_summary_returns_empty_state(api, store, initialized_config) -> None:
    """进行中场次还没有任何摘要历史：场次 id 带回、has_summary=false。"""
    client = await api(
        config_service=initialized_config,
        database=database_stub(topics=store.topics),
        session_manager=_FakeSessionManager(9),
    )

    res = await client.get("/api/v1/streamer/audience-topic-summary")

    assert res.status_code == 200
    body = res.json()
    assert body["has_summary"] is False
    assert body["live_session_id"] == 9


async def test_missing_topic_repo_returns_503(api, initialized_config) -> None:
    """话题仓储未装配（极简启动）是环境缺失：503，前端可读 detail。"""
    client = await api(config_service=initialized_config, session_manager=_FakeSessionManager(1))

    res = await client.get("/api/v1/streamer/audience-topic-summary")

    assert res.status_code == 503
