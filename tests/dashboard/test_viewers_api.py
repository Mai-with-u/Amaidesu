"""Viewers API 契约 smoke：路由、状态码与 JSON 形状（真实临时库经完整 HTTP 层）。

装配逻辑的取值断言在 ``tests/modules/dashboard/services/test_viewer_profiles.py``
（内存假仓储直测服务层）；这里只守住 HTTP 契约——路由可达、状态码映射
（200 / 400 / 404 / 503）与响应键集。
"""

from __future__ import annotations

import time

import pytest

from src.modules.storage.database import SQLiteDatabase
from tests.modules.storage.viewer_seed import seed_gift, seed_message

from tests.dashboard.fakes import database_stub

BASE = 1_700_000_000_000

LIST_ITEM_KEYS = {
    "viewer_id", "platform", "user_id", "user_name", "avatar_url", "link_status", "simulated", "message_count",
    "gift_count", "replied_count", "interaction_count", "paid_count", "paid_amount", "last_active_ms",
    "sessions_count", "forget_requested_at_ms",
}  # fmt: skip


@pytest.fixture
async def viewers_client(api, store: SQLiteDatabase, event_bus):
    return await api(
        event_bus=event_bus,
        database=database_stub(viewers=store.viewers, chat=store.chat),
    )


async def _message(store: SQLiteDatabase, user_id: str, name: str, ts: int) -> int:
    return await seed_message(store.viewers, platform="bilibili", user_id=user_id, user_name=name, timestamp_ms=ts)


async def test_list_contract_keys_filter_and_paging(viewers_client, store) -> None:
    empty = (await viewers_client.get("/api/v1/viewers")).json()
    assert (empty["total"], empty["items"]) == (0, [])

    vid = await _message(store, "u0", "观众0", BASE)
    await seed_gift(store.viewers, platform="bilibili", user_id="u0", user_name="观众0", timestamp_ms=BASE + 1_000)

    body = (await viewers_client.get("/api/v1/viewers")).json()
    assert body["total"] == 1
    assert set(body["items"][0]) == LIST_ITEM_KEYS
    assert (body["items"][0]["viewer_id"], body["items"][0]["gift_count"]) == (vid, 1)
    # 行上带正式场来访计数与待删除标记（无请求时为 None，前端据此渲染"待删除"）
    assert (body["items"][0]["sessions_count"], body["items"][0]["forget_requested_at_ms"]) == (0, None)
    paged = (await viewers_client.get("/api/v1/viewers", params={"limit": 1, "offset": 1})).json()
    assert (paged["total"], paged["items"]) == (1, [])  # total 不随分页变


async def test_list_rejects_illegal_order_by_with_400(viewers_client) -> None:
    bad = await viewers_client.get("/api/v1/viewers", params={"order_by": "user_id; DROP TABLE viewers"})
    assert bad.status_code == 400


async def test_list_active_within_filter_and_illegal_values(viewers_client, store) -> None:
    await _message(store, "u0", "观众0", BASE)  # 2023 年锚点，必落在今日 / 近 7 天窗口外

    filtered = (await viewers_client.get("/api/v1/viewers", params={"active_within": "week"})).json()
    assert filtered["total"] == 0

    # 取值合法性由存储层白名单兜底，经 HTTP 映射为 400（语义断言在仓储层）
    for params in ({"active_within": "month"}, {"order_dir": "sideways"}):
        bad = await viewers_client.get("/api/v1/viewers", params=params)
        assert bad.status_code == 400


async def test_list_simulated_field_and_exclude_filter(viewers_client, store) -> None:
    """列表行带 simulated 标记；exclude_simulated=true 过滤模拟观众，默认不过滤。"""
    real_id = await _message(store, "u0", "观众0", BASE)
    await seed_message(
        store.viewers, platform="bilibili", user_id="sim-1", user_name="测试观众", timestamp_ms=BASE, simulated=True
    )

    default = (await viewers_client.get("/api/v1/viewers")).json()
    assert default["total"] == 2
    real_row = next(item for item in default["items"] if item["viewer_id"] == real_id)
    assert real_row["simulated"] is False
    simulated_rows = [item for item in default["items"] if item["simulated"]]
    assert len(simulated_rows) == 1
    assert (simulated_rows[0]["user_id"], simulated_rows[0]["user_name"]) == ("sim-1", "测试观众")

    excluded = (await viewers_client.get("/api/v1/viewers", params={"exclude_simulated": True})).json()
    assert excluded["total"] == 1
    assert [item["viewer_id"] for item in excluded["items"]] == [real_id]
    assert excluded["items"][0]["simulated"] is False


async def test_detail_contract_and_404(viewers_client, store) -> None:
    vid = await _message(store, "u0", "观众0", BASE)
    body = (await viewers_client.get(f"/api/v1/viewers/{vid}")).json()
    assert (body["viewer_id"], body["user_id"], body["link_status"]) == (vid, "u0", "confirmed")
    # 未采集到头像的观众回空串，前端据此回退首字圆徽
    assert body["avatar_url"] == ""
    assert (await viewers_client.get("/api/v1/viewers/99999")).status_code == 404


async def test_read_subresource_routes_are_reachable(viewers_client, store) -> None:
    """对话 / 贡献 / 场次 / 分析四个只读子路由的形状 smoke（取值断言在服务层单测）。"""
    vid = await _message(store, "u0", "观众0", BASE)
    messages = (await viewers_client.get(f"/api/v1/viewers/{vid}/messages")).json()
    assert set(messages) == {"items", "next_before"}
    contributions = (await viewers_client.get(f"/api/v1/viewers/{vid}/contributions")).json()
    assert set(contributions) == {"gift_total_count", "sc_total_amount", "sc_total_count", "gifts", "super_chats"}
    sessions = (await viewers_client.get(f"/api/v1/viewers/{vid}/sessions")).json()
    assert set(sessions) == {"items"}
    insights = (await viewers_client.get("/api/v1/viewers/insights", params={"days": 7})).json()
    assert set(insights) == {
        "total_viewers", "active_today", "active_week", "active_month", "active_older",
        "never_replied", "gift_viewers", "daily_danmaku",
    }  # fmt: skip


async def test_activity_days_contract_counts_and_limit(viewers_client, store) -> None:
    """逐日发言计数：今天计数正确、越界天数被拒、窗口外观众返回全 0 连续序列。"""
    vid = await _message(store, "u0", "观众0", BASE)  # 2023 年锚点，在 90 天窗口外
    now_ms = int(time.time() * 1000)
    for offset in (0, 1_000):
        await store.chat.insert_live_chat(
            live_session_id=0,
            timestamp_ms=now_ms + offset,
            sender_role="viewer",
            content=f"今天的第 {offset} 条",
            message_type="danmaku",
            viewer_id=vid,
        )

    body = (await viewers_client.get(f"/api/v1/viewers/{vid}/activity-days")).json()
    assert body["days"] == 90
    assert len(body["items"]) == 90
    today = time.strftime("%Y-%m-%d")
    today_rows = [item for item in body["items"] if item["day"] == today]
    assert len(today_rows) == 1
    assert today_rows[0]["count"] == 2
    assert sum(item["count"] for item in body["items"]) == 2  # 2023 锚点不进窗口

    # 越界天数：FastAPI ge/le 校验拒绝（422，与 insights 的 days 参数同机制）
    for params in ({"days": 6}, {"days": 366}):
        bad = await viewers_client.get(f"/api/v1/viewers/{vid}/activity-days", params=params)
        assert bad.status_code == 422

    # 窗口外才有消息的观众：仍返回全 0 连续序列（len == days）
    other_vid = await _message(store, "u1", "观众1", BASE)
    empty = (await viewers_client.get(f"/api/v1/viewers/{other_vid}/activity-days", params={"days": 7})).json()
    assert empty["days"] == 7
    assert len(empty["items"]) == 7
    assert all(item["count"] == 0 for item in empty["items"])


async def test_endpoints_require_repos(api, event_bus) -> None:
    """观众仓储未装配（server 极简启动形态）→ 503。"""
    client = await api(event_bus=event_bus)
    assert (await client.get("/api/v1/viewers")).status_code == 503
    assert (await client.get("/api/v1/viewers/insights")).status_code == 503
