"""问题反馈接口 API（/api/v1/problem-feedback*）：列表筛选分页、详情与降级、推送处理。

读接口用真实 SQLite 仓储（临时库），断言落库结果；推送接口用假推送服务，
断言调用落到服务与错误码。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.models.game_problem_feedback_delivery import GameProblemFeedbackDeliveryRecord

from tests.dashboard.fakes import database_stub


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
    client = await api(database=database_stub(game_problem_feedback=database.game_problem_feedback))
    ids, session_11, _ = await _seed(database)
    body = (await client.get("/api/v1/problem-feedback")).json()
    assert body["total"] == 4
    assert [item["id"] for item in body["items"]] == [ids[3], ids[2], ids[1], ids[0]]
    assert body["limit"] == 50 and body["offset"] == 0
    first = body["items"][0]
    assert first["live_session_id"] is None
    assert first["kind"] == "unexpected" and first["intent"] == "喂狼"
    assert first["has_snapshot"] is False
    assert first["status"] == "open" and first["closed_at_ms"] is None and first["close_reason"] == ""


async def test_list_filters(api, database: SQLiteDatabase) -> None:
    client = await api(database=database_stub(game_problem_feedback=database.game_problem_feedback))
    ids, session_11, _ = await _seed(database)

    by_session = (await client.get("/api/v1/problem-feedback", params={"live_session_id": session_11})).json()
    assert by_session["total"] == 2
    assert [item["id"] for item in by_session["items"]] == [ids[1], ids[0]]

    by_kind = (await client.get("/api/v1/problem-feedback", params={"kind": "blocked"})).json()
    assert by_kind["total"] == 2
    assert [item["id"] for item in by_kind["items"]] == [ids[2], ids[0]]

    by_status = (await client.get("/api/v1/problem-feedback", params={"status": "open"})).json()
    assert by_status["total"] == 4
    closed_id = ids[1]
    await database.game_problem_feedback.mark_closed(closed_id, close_reason="resolved", closed_at_ms=9_000)
    by_status_open = (await client.get("/api/v1/problem-feedback", params={"status": "open"})).json()
    assert by_status_open["total"] == 3 and closed_id not in [item["id"] for item in by_status_open["items"]]
    by_status_closed = (await client.get("/api/v1/problem-feedback", params={"status": "closed"})).json()
    assert by_status_closed["total"] == 1 and by_status_closed["items"][0]["id"] == closed_id

    both = (
        await client.get("/api/v1/problem-feedback", params={"live_session_id": session_11, "kind": "blocked"})
    ).json()
    assert both["total"] == 1
    assert [item["id"] for item in both["items"]] == [ids[0]]

    empty = (await client.get("/api/v1/problem-feedback", params={"live_session_id": 99999})).json()
    assert empty["total"] == 0 and empty["items"] == []


async def test_list_pagination(api, database: SQLiteDatabase) -> None:
    client = await api(database=database_stub(game_problem_feedback=database.game_problem_feedback))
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
    client = await api(database=database_stub(game_problem_feedback=database.game_problem_feedback))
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
    client = await api(database=database_stub(game_problem_feedback=database.game_problem_feedback))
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
    client = await api(database=database_stub(game_problem_feedback=database.game_problem_feedback))
    resp = await client.get("/api/v1/problem-feedback", params=params)
    assert resp.status_code == 422
    assert field in resp.json()["detail"][0]["loc"]


async def test_has_snapshot_true_only_with_snapshot_entry(api, database: SQLiteDatabase) -> None:
    client = await api(database=database_stub(game_problem_feedback=database.game_problem_feedback))
    ids, session_11, _ = await _seed(database)
    listed = (await client.get("/api/v1/problem-feedback")).json()
    flags = {item["id"]: item["has_snapshot"] for item in listed["items"]}
    assert flags[ids[0]] is True
    assert [flags[ids[1]], flags[ids[2]], flags[ids[3]]] == [False, False, False]


# -------------------- 当场截图读取（GET /{id}/snapshot） --------------------


async def test_snapshot_endpoint_returns_jpeg_bytes(api, database: SQLiteDatabase) -> None:
    """有画面：200、content-type image/jpeg、字节与文件一致。"""
    from tests.modules.storage.helpers import make_jpeg_bytes

    client = await api(database=database_stub(game_problem_feedback=database.game_problem_feedback))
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
    client = await api(database=database_stub(game_problem_feedback=database.game_problem_feedback))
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


# -------------------- 问题反馈推送（deliveries / issue 草稿 / issue 创建与贴址） --------------------


class FakePushService:
    """假问题反馈推送服务：记录调用，按预设抛错；返回固定形态的结果行。"""

    def __init__(self, *, issue_error: Optional[Exception] = None) -> None:
        self.resend_calls: List[Dict[str, Any]] = []
        self.issue_calls: List[Dict[str, Any]] = []
        self.url_calls: List[Dict[str, Any]] = []
        self._issue_error = issue_error

    async def push_to_group(self, feedback_id: int, *, manual: bool = False) -> GameProblemFeedbackDeliveryRecord:
        self.resend_calls.append({"feedback_id": feedback_id, "manual": manual})
        return _delivery_row(feedback_id)

    async def create_github_issue(
        self, feedback_id: int, *, repo: str, title: str, body: str
    ) -> GameProblemFeedbackDeliveryRecord:
        self.issue_calls.append({"feedback_id": feedback_id, "repo": repo, "title": title, "body": body})
        if self._issue_error is not None:
            raise self._issue_error
        return _delivery_row(feedback_id, success=True, issue_url="https://github.com/owner/repo/issues/3")

    async def record_issue_url(self, feedback_id: int, *, issue_url: str) -> GameProblemFeedbackDeliveryRecord:
        self.url_calls.append({"feedback_id": feedback_id, "issue_url": issue_url})
        return _delivery_row(feedback_id, success=True, issue_url=issue_url)


def _delivery_row(feedback_id: int, *, success: bool = False, issue_url: str = "") -> GameProblemFeedbackDeliveryRecord:
    return GameProblemFeedbackDeliveryRecord(
        id=1,
        feedback_id=feedback_id,
        channel="github_issue" if issue_url else "maigo_group",
        success=success,
        error="" if success else "没推成",
        issue_url=issue_url,
        created_at_ms=1_000,
    )


class FakePlayerRepo:
    """假玩家名仓储：返回固定一位玩家（名字与别名）。"""

    def __init__(self, names: List[SimpleNamespace]) -> None:
        self._names = names

    async def list_players(self, *, game: Optional[str] = None, limit: int = 200) -> List[SimpleNamespace]:
        del game, limit
        return self._names


async def test_deliveries_list_shape_and_404(api, database: SQLiteDatabase) -> None:
    client = await api(
        database=database_stub(
            game_problem_feedback=database.game_problem_feedback,
            game_problem_feedback_delivery=database.game_problem_feedback_delivery,
        ),
    )
    ids, _session_11, _session_22 = await _seed(database)
    target = ids[0]
    await database.game_problem_feedback_delivery.create_delivery(
        feedback_id=target, channel="maigo_group", success=True, error="", issue_url="", created_at_ms=100
    )
    await database.game_problem_feedback_delivery.create_delivery(
        feedback_id=target,
        channel="github_issue",
        success=True,
        error="",
        issue_url="https://github.com/owner/repo/issues/2",
        created_at_ms=200,
    )

    body = (await client.get(f"/api/v1/problem-feedback/{target}/deliveries")).json()
    assert [item["id"] for item in body["items"]] == [1, 2]
    assert [item["created_at_ms"] for item in body["items"]] == [100, 200]
    assert body["items"][0]["channel"] == "maigo_group"
    assert body["items"][1]["issue_url"] == "https://github.com/owner/repo/issues/2"

    missing = await client.get("/api/v1/problem-feedback/9999/deliveries")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "问题反馈不存在: #9999"


async def test_resend_endpoint_calls_service_with_manual_and_503(api, database: SQLiteDatabase) -> None:
    ids, _session_11, _session_22 = await _seed(database)
    service = FakePushService()
    client = await api(
        database=database_stub(game_problem_feedback=database.game_problem_feedback),
        problem_feedback_push_service=service,
    )

    resp = await client.post(f"/api/v1/problem-feedback/{ids[0]}/deliveries", json={"channel": "maigo_group"})
    assert resp.status_code == 200
    assert service.resend_calls == [{"feedback_id": ids[0], "manual": True}]
    row = resp.json()
    assert row["feedback_id"] == ids[0] and row["issue_url"] == "" and row["created_at_ms"] == 1_000

    # 渠道值封闭：别的值 422
    bad = await client.post(f"/api/v1/problem-feedback/{ids[0]}/deliveries", json={"channel": "github_issue"})
    assert bad.status_code == 422


async def test_resend_endpoint_503_when_service_missing(api, database: SQLiteDatabase) -> None:
    client = await api(database=database_stub(game_problem_feedback=database.game_problem_feedback))
    resp = await client.post("/api/v1/problem-feedback/1/deliveries", json={"channel": "maigo_group"})
    assert resp.status_code == 503
    assert resp.json()["detail"] == "推送服务未就绪，问题反馈推送不可用"


async def test_issue_draft_masks_player_names(api, database: SQLiteDatabase) -> None:
    feedback_id = await database.game_problem_feedback.create_feedback(
        game="minecraft",
        source="minecraft",
        kind="blocked",
        intent="帮 Steve 造个房子",
        observed="Steve 被河水挡住过不去",
        created_at_ms=1_000,
    )
    players = [SimpleNamespace(name="Steve", aliases=["斯蒂夫"])]
    client = await api(
        database=database_stub(
            game_problem_feedback=database.game_problem_feedback, game_players=FakePlayerRepo(players)
        ),
    )

    resp = await client.get(f"/api/v1/problem-feedback/{feedback_id}/issue-draft")
    assert resp.status_code == 200
    body = resp.json()
    assert body["repo"] == ""
    assert "Steve" not in body["title"] and "Steve" not in body["body"]
    assert body["title"].startswith("[游戏Agent] ")
    assert "某位玩家" in body["body"] and "帮 某位玩家 造个房子" in body["body"]


async def test_issue_endpoint_422_and_success(api, database: SQLiteDatabase) -> None:
    ids, _session_11, _session_22 = await _seed(database)
    service = FakePushService(issue_error=ValueError("repo 必须是 owner/repo 形态，收到 'just-name'"))
    client = await api(
        database=database_stub(game_problem_feedback=database.game_problem_feedback),
        problem_feedback_push_service=service,
    )

    bad = await client.post(
        f"/api/v1/problem-feedback/{ids[0]}/issue", json={"repo": "just-name", "title": "标题", "body": "正文"}
    )
    assert bad.status_code == 422
    assert "owner/repo" in bad.json()["detail"]

    good_client = await api(
        database=database_stub(game_problem_feedback=database.game_problem_feedback),
        problem_feedback_push_service=FakePushService(),
    )
    good = await good_client.post(
        f"/api/v1/problem-feedback/{ids[0]}/issue",
        json={"repo": "owner/repo", "title": "标题", "body": "正文"},
    )
    assert good.status_code == 200
    row = good.json()
    assert row["channel"] == "github_issue" and row["success"] is True
    assert row["issue_url"] == "https://github.com/owner/repo/issues/3"


async def test_issue_url_endpoint_422_and_success(api, database: SQLiteDatabase) -> None:
    ids, _session_11, _session_22 = await _seed(database)
    service = FakePushService()
    client = await api(
        database=database_stub(game_problem_feedback=database.game_problem_feedback),
        problem_feedback_push_service=service,
    )

    bad = await client.post(
        f"/api/v1/problem-feedback/{ids[0]}/issue-url", json={"issue_url": "http://github.com/owner/repo/issues/1"}
    )
    assert bad.status_code == 422
    assert service.url_calls == []

    good = await client.post(
        f"/api/v1/problem-feedback/{ids[0]}/issue-url",
        json={"issue_url": "https://github.com/owner/repo/issues/12"},
    )
    assert good.status_code == 200
    assert service.url_calls == [{"feedback_id": ids[0], "issue_url": "https://github.com/owner/repo/issues/12"}]
    assert good.json()["issue_url"] == "https://github.com/owner/repo/issues/12"


# -------------------- 解决标记（close / reopen） --------------------


async def test_close_endpoint_returns_updated_detail(api, database: SQLiteDatabase) -> None:
    client = await api(database=database_stub(game_problem_feedback=database.game_problem_feedback))
    ids, _session_11, _session_22 = await _seed(database)
    resp = await client.post(f"/api/v1/problem-feedback/{ids[0]}/close", json={"reason": "resolved"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "closed"
    assert body["close_reason"] == "resolved"
    assert body["closed_at_ms"] is not None and body["closed_at_ms"] > 0
    assert isinstance(body["evidence"], list), "返回形状与详情端点一致（含证据列表）"

    listed = (await client.get("/api/v1/problem-feedback", params={"status": "closed"})).json()
    assert listed["total"] == 1 and listed["items"][0]["id"] == ids[0]


async def test_close_endpoint_422_on_invalid_reason(api, database: SQLiteDatabase) -> None:
    ids, _session_11, _session_22 = await _seed(database)
    client = await api(database=database_stub(game_problem_feedback=database.game_problem_feedback))
    resp = await client.post(f"/api/v1/problem-feedback/{ids[0]}/close", json={"reason": "whatever"})
    assert resp.status_code == 422
    # 请求模型的 Literal 挡下的：detail 是 pydantic 校验错误列表
    assert any(item["loc"] == ["body", "reason"] for item in resp.json()["detail"])
    listed = (await client.get(f"/api/v1/problem-feedback/{ids[0]}")).json()
    assert listed["status"] == "open", "非法原因不落任何值"


async def test_close_endpoint_404_on_missing_record(api, database: SQLiteDatabase) -> None:
    client = await api(database=database_stub(game_problem_feedback=database.game_problem_feedback))
    resp = await client.post("/api/v1/problem-feedback/9999/close", json={"reason": "duplicate"})
    assert resp.status_code == 404
    assert resp.json()["detail"] == "问题反馈不存在: #9999"


async def test_reopen_endpoint_clears_resolution(api, database: SQLiteDatabase) -> None:
    client = await api(database=database_stub(game_problem_feedback=database.game_problem_feedback))
    ids, _session_11, _session_22 = await _seed(database)
    await database.game_problem_feedback.mark_closed(ids[0], close_reason="not_planned", closed_at_ms=1_000)

    resp = await client.post(f"/api/v1/problem-feedback/{ids[0]}/reopen")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "open" and body["closed_at_ms"] is None and body["close_reason"] == ""

    missing = await client.post("/api/v1/problem-feedback/9999/reopen")
    assert missing.status_code == 404
