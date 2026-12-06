"""问题反馈读接口 API（/api/v1/problem-feedback*）：列表筛选分页、详情与降级。

用真实 SQLite 仓储（临时库），断言落库结果而不是替身调用记录。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest

from src.modules.storage.database import SQLiteDatabase


@pytest.fixture
async def database(tmp_path: Path):
    db = SQLiteDatabase(tmp_path / "data" / "feedback.db", snapshot_root=tmp_path / "problem_feedback")
    await db.initialize()
    try:
        yield db
    finally:
        await db.close()


async def _seed(db: SQLiteDatabase) -> List[int]:
    """落两场场次加四条记录，返回 (记录编号按落库先后, 场次一编号, 场次二编号)。

    ``live_session_id`` 外键指向 live_sessions，先建真实场次行再引用；
    created_at_ms 注入控制新旧顺序（新的在前 = 时刻大的在前）。
    """
    evidence_full: List[Dict[str, Any]] = [
        {
            "type": "tool_receipt",
            "tool": "maicraft_execute",
            "arguments": '{"command": "goto -320 64 120"}',
            "result": '{"ok": false, "error": "寻路失败：被河水挡住"}',
            "at_ms": 900,
        },
        {"type": "task_instruction", "text": "去村口造个房子", "task_id": None},
        {"type": "snapshot", "path": "logs/snapshots/x.png", "width": 1280, "height": 720, "at_ms": 950},
    ]
    ids = []
    session_11 = await db.sessions.insert_live_session(started_at_ms=100, title="场次一")
    session_22 = await db.sessions.insert_live_session(started_at_ms=200, title="场次二")
    ids.append(
        await db.game_problem_feedback.create_feedback(
            game="minecraft",
            source="minecraft",
            kind="blocked",
            intent="造个房子",
            observed="被河水挡住过不去",
            evidence=evidence_full,
            save_id="save-1",
            save_name="生存档一",
            live_session_id=session_11,
            created_at_ms=1_000,
        )
    )
    ids.append(
        await db.game_problem_feedback.create_feedback(
            game="minecraft",
            source="minecraft",
            kind="unexpected",
            intent="挖到钻石",
            observed="挖到的其实是青金石",
            evidence=[
                {
                    "type": "tool_receipt",
                    "tool": "maicraft_execute",
                    "arguments": '{"command": "mine diamond_ore"}',
                    "result": '{"ok": true, "mined": "lapis_ore"}',
                    "at_ms": 1_900,
                }
            ],
            save_id="save-1",
            save_name="生存档一",
            live_session_id=session_11,
            created_at_ms=2_000,
        )
    )
    ids.append(
        await db.game_problem_feedback.create_feedback(
            game="minecraft",
            source="minecraft",
            kind="blocked",
            intent="回家",
            observed="找不到回家的路",
            live_session_id=session_22,
            created_at_ms=3_000,
        )
    )
    ids.append(
        await db.game_problem_feedback.create_feedback(
            game="minecraft",
            source="minecraft",
            kind="unexpected",
            intent="喂狼",
            observed="狼反而攻击我",
            created_at_ms=4_000,
        )
    )
    return ids, session_11, session_22


async def test_list_newest_first_and_total(api, database: SQLiteDatabase) -> None:
    client = await api(problem_feedback_repo=database.game_problem_feedback)
    ids, session_11, _ = await _seed(database)
    body = (await client.get("/api/v1/problem-feedback")).json()
    assert body["total"] == 4
    assert [item["id"] for item in body["items"]] == [ids[3], ids[2], ids[1], ids[0]]
    assert body["limit"] == 50 and body["offset"] == 0
    first = body["items"][0]
    assert first["live_session_id"] is None
    assert first["kind"] == "unexpected" and first["intent"] == "喂狼"
    assert first["has_snapshot"] is False


async def test_list_filters(api, database: SQLiteDatabase) -> None:
    client = await api(problem_feedback_repo=database.game_problem_feedback)
    ids, session_11, _ = await _seed(database)

    by_session = (await client.get("/api/v1/problem-feedback", params={"live_session_id": session_11})).json()
    assert by_session["total"] == 2
    assert [item["id"] for item in by_session["items"]] == [ids[1], ids[0]]

    by_kind = (await client.get("/api/v1/problem-feedback", params={"kind": "blocked"})).json()
    assert by_kind["total"] == 2
    assert [item["id"] for item in by_kind["items"]] == [ids[2], ids[0]]

    both = (
        await client.get("/api/v1/problem-feedback", params={"live_session_id": session_11, "kind": "blocked"})
    ).json()
    assert both["total"] == 1
    assert [item["id"] for item in both["items"]] == [ids[0]]

    empty = (await client.get("/api/v1/problem-feedback", params={"live_session_id": 99999})).json()
    assert empty["total"] == 0 and empty["items"] == []


async def test_list_pagination(api, database: SQLiteDatabase) -> None:
    client = await api(problem_feedback_repo=database.game_problem_feedback)
    ids, session_11, _ = await _seed(database)
    page = (await client.get("/api/v1/problem-feedback", params={"limit": 2, "offset": 1})).json()
    assert page["total"] == 4
    assert page["limit"] == 2 and page["offset"] == 1
    assert [item["id"] for item in page["items"]] == [ids[2], ids[1]]

    filtered = (
        await client.get("/api/v1/problem-feedback", params={"live_session_id": session_11, "limit": 1, "offset": 1})
    ).json()
    assert filtered["total"] == 2
    assert [item["id"] for item in filtered["items"]] == [ids[0]]


async def test_detail_includes_evidence(api, database: SQLiteDatabase) -> None:
    client = await api(problem_feedback_repo=database.game_problem_feedback)
    ids, session_11, _ = await _seed(database)
    body = (await client.get(f"/api/v1/problem-feedback/{ids[0]}")).json()
    assert body["id"] == ids[0]
    assert body["has_snapshot"] is True
    assert body["save_id"] == "save-1" and body["save_name"] == "生存档一"
    assert body["evidence"] == [
        {
            "type": "tool_receipt",
            "tool": "maicraft_execute",
            "arguments": '{"command": "goto -320 64 120"}',
            "result": '{"ok": false, "error": "寻路失败：被河水挡住"}',
            "at_ms": 900,
        },
        {"type": "task_instruction", "text": "去村口造个房子", "task_id": None},
        {"type": "snapshot", "path": "logs/snapshots/x.png", "width": 1280, "height": 720, "at_ms": 950},
    ]


async def test_detail_404_when_missing(api, database: SQLiteDatabase) -> None:
    client = await api(problem_feedback_repo=database.game_problem_feedback)
    resp = await client.get("/api/v1/problem-feedback/9999")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "问题反馈不存在: #9999"


async def test_503_when_repo_not_wired(api) -> None:
    client = await api()
    resp = await client.get("/api/v1/problem-feedback")
    assert resp.status_code == 503
    assert resp.json()["detail"] == "存储未就绪，问题反馈不可用"
    assert (await client.get("/api/v1/problem-feedback/1")).status_code == 503


@pytest.mark.parametrize(
    ("params", "field"),
    [
        pytest.param({"kind": "other"}, "kind", id="kind 越界"),
        pytest.param({"limit": 0}, "limit", id="limit 下界"),
        pytest.param({"limit": 201}, "limit", id="limit 上界"),
        pytest.param({"offset": -1}, "offset", id="offset 负数"),
    ],
)
async def test_query_validation_422(api, database: SQLiteDatabase, params: dict, field: str) -> None:
    client = await api(problem_feedback_repo=database.game_problem_feedback)
    resp = await client.get("/api/v1/problem-feedback", params=params)
    assert resp.status_code == 422
    assert field in resp.json()["detail"][0]["loc"]


async def test_has_snapshot_true_only_with_snapshot_entry(api, database: SQLiteDatabase) -> None:
    client = await api(problem_feedback_repo=database.game_problem_feedback)
    ids, session_11, _ = await _seed(database)
    listed = (await client.get("/api/v1/problem-feedback")).json()
    flags = {item["id"]: item["has_snapshot"] for item in listed["items"]}
    assert flags[ids[0]] is True
    assert [flags[ids[1]], flags[ids[2]], flags[ids[3]]] == [False, False, False]


# -------------------- 当场截图读取（GET /{id}/snapshot） --------------------


async def test_snapshot_endpoint_returns_jpeg_bytes(api, database: SQLiteDatabase) -> None:
    """有画面：200、content-type image/jpeg、字节与文件一致。"""
    from tests.modules.storage.helpers import make_jpeg_bytes

    client = await api(problem_feedback_repo=database.game_problem_feedback)
    image = make_jpeg_bytes(width=5, height=3)
    feedback_id = await database.game_problem_feedback.create_feedback(
        game="minecraft",
        source="minecraft",
        kind="blocked",
        intent="想挖到铁矿",
        observed="附近没有",
        created_at_ms=1_000,
    )
    await database.game_problem_feedback.attach_snapshot(feedback_id, 1_000, image)

    resp = await client.get(f"/api/v1/problem-feedback/{feedback_id}/snapshot")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/jpeg"
    assert resp.content == image


@pytest.mark.parametrize(
    ("feedback_id", "detail"),
    [
        pytest.param(9999, "问题反馈不存在: #9999", id="记录不存在"),
        pytest.param("no-snapshot", "这条问题反馈没有画面", id="没有画面条目"),
        pytest.param("file-missing", "截图文件不存在: #1", id="截图文件缺失"),
    ],
)
async def test_snapshot_endpoint_404_cases(api, database: SQLiteDatabase, feedback_id: Any, detail: str) -> None:
    client = await api(problem_feedback_repo=database.game_problem_feedback)
    ids, _session_11, _session_22 = await _seed(database)
    target = ids[1] if feedback_id == "no-snapshot" else (ids[0] if feedback_id == "file-missing" else feedback_id)
    # ids[0] 的证据带 snapshot 条目但文件从未落盘（种子数据不写文件），ids[1] 的证据没有 snapshot 条目
    resp = await client.get(f"/api/v1/problem-feedback/{target}/snapshot")
    assert resp.status_code == 404
    assert resp.json()["detail"] == detail


def test_dashboard_server_carries_problem_feedback_push_service() -> None:
    """组合根冒烟：DashboardServer 能带问题反馈推送服务构造，组件属性按名可取。

    ``server_component("problem_feedback_push_service")`` 就是按这个属性名读组件；
    属性为 None（未注入）时相关端点按缺组件语义降级。
    """
    from src.modules.config.core_schemas import DashboardConfig
    from src.modules.dashboard.server import DashboardServer

    service = object()  # 只核对属性装配的存在性，不需要真实服务
    server = DashboardServer(
        event_bus=None,
        config_service=None,  # type: ignore[arg-type]
        dashboard_config=DashboardConfig(host="127.0.0.1", port=60214),
        problem_feedback_push_service=service,
    )
    assert server.problem_feedback_push_service is service
