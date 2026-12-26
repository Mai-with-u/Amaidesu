"""Sessions API：场次列表 / 开启 / 结束 / 重命名 / 删除，以及回看时间线（明细与事件历史按时间合并、发言去重、游标翻页）"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

import pytest
import tomllib

from src.modules.config.infra_schemas import PreliveConfigSchema
from src.modules.events.event_history import EventHistoryService, EventRecord
from src.modules.session import LiveSessionManager
from src.modules.session.prelive import PreliveCoordinator

from tests.dashboard.fakes import database_stub

BASE = 1_700_000_000_000


@pytest.fixture
def event_history() -> EventHistoryService:
    return EventHistoryService(max_events=100)


@pytest.fixture
async def sessions_client(api, event_bus, session_manager, event_history, store):
    return await api(
        event_bus=event_bus,
        session_manager=session_manager,
        event_history=event_history,
        database=database_stub(sessions=store.sessions, chat=store.chat, viewers=store.viewers),
    )


async def _open(client, title: str = "", kind: str = "live") -> int:
    body = {"kind": kind, **({"title": title} if title else {})}
    return (await client.post("/api/v1/live-sessions/open", json=body)).json()["live_session_id"]


def _decision(pk: int, seq: int, ts: int, **data) -> EventRecord:
    return EventRecord(
        id=f"evt-{seq}",
        type="planner.decision",
        level="info",
        source=str(pk),
        summary=f"决策{seq}",
        data={"live_session_id": pk, "round_id": f"rnd_{seq}", **data},
        timestamp_ms=ts,
    )


async def test_residual_resume_discard_and_conflict(api, event_bus, event_history, store) -> None:
    """待决残留三端点：列表 / 续播（resumed 场次变为进行中）/ 收尾；已有进行中场次时续播 409。"""
    # 先插两行残留再启动管理器：启动期检出待决
    first = await store.sessions.insert_live_session(started_at_ms=BASE, source="manual")
    second = await store.sessions.insert_live_session(started_at_ms=BASE + 1, source="manual")
    manager = LiveSessionManager(store.sessions, store.chat, event_bus)
    await manager.start()
    client = await api(
        event_bus=event_bus,
        session_manager=manager,
        event_history=event_history,
        database=database_stub(sessions=store.sessions, chat=store.chat),
    )

    async def residual_ids() -> list:
        body = (await client.get("/api/v1/live-sessions/residual")).json()
        return [i["live_session_id"] for i in body["items"]]

    assert await residual_ids() == [first, second]

    # 非残留场次 404
    assert (await client.post(f"/api/v1/live-sessions/{first + 999}/resume")).status_code == 404

    # 续播第一场：变为进行中场次，从待决列表消失
    resumed = await client.post(f"/api/v1/live-sessions/{first}/resume")
    assert (resumed.status_code, resumed.json()["success"]) == (200, True)
    assert (await client.get("/api/v1/live-sessions")).json()["active_session_id"] == first
    assert await residual_ids() == [second]

    # 已有进行中场次时续播第二场 409
    conflict = await client.post(f"/api/v1/live-sessions/{second}/resume")
    assert (conflict.status_code, conflict.json()["detail"]) == (
        409,
        f"已有进行中场次 {first}，先结束它才能续播残留场次 {second}",
    )

    # 收尾第二场：补结束时间归档，待决清空
    discarded = await client.post(f"/api/v1/live-sessions/{second}/discard")
    assert (discarded.status_code, discarded.json()["success"]) == (200, True)
    assert await residual_ids() == []
    row = await store.sessions.get_live_session(live_session_id=second)
    assert row is not None and row.ended_at_ms is not None

    # 收口：结束续播中的场次，避免 fixture 收尾告警
    await client.post(f"/api/v1/live-sessions/{first}/close")


async def test_open_list_close_flow(sessions_client) -> None:
    client = sessions_client
    # 启动不自动开新场次
    body = (await client.get("/api/v1/live-sessions")).json()
    assert (body["active_session_id"], body["items"]) == (None, [])

    pk = await _open(client, "晚间场")
    body = (await client.get("/api/v1/live-sessions")).json()
    assert body["active_session_id"] == pk
    (active,) = [item for item in body["items"] if item["is_active"]]
    assert (active["title"], active["ended_at_ms"], active["kind"]) == ("晚间场", None, "live")

    # 空场次结束 → 整行丢弃（防膨胀）
    assert (await client.post(f"/api/v1/live-sessions/{pk}/close")).json()["success"] is True
    body = (await client.get("/api/v1/live-sessions")).json()
    assert body["active_session_id"] is None and all(i["live_session_id"] != pk for i in body["items"])


async def test_list_feed_counts_attached_to_active_session(
    api, event_bus, session_manager, event_history, store
) -> None:
    """列表接口给响应页内全部条目回填本场累计三计数（回看态读历史条目用）；观众仓储未装配时进场/点赞为 null。"""
    client = await api(
        event_bus=event_bus,
        session_manager=session_manager,
        event_history=event_history,
        database=database_stub(sessions=store.sessions, chat=store.chat),
    )
    pk = await _open(client, "计分场")
    # 造数据：主播发言 2 条、真实弹幕 1 条、模拟弹幕 1 条（不计）、金瓜子礼物 1000 + SC 30000（共 31 元）
    await store.chat.insert_live_chat(
        live_session_id=pk, timestamp_ms=BASE, sender_role="assistant", content="开场", message_type="speak"
    )
    await store.chat.insert_live_chat(
        live_session_id=pk, timestamp_ms=BASE + 1, sender_role="assistant", content="互动", message_type="speak"
    )
    await store.chat.insert_live_chat(
        live_session_id=pk, timestamp_ms=BASE + 2, sender_role="viewer", content="666", message_type="danmaku"
    )
    await store.chat.insert_live_chat(
        live_session_id=pk,
        timestamp_ms=BASE + 3,
        sender_role="viewer",
        content="自动消息",
        message_type="danmaku",
        simulated=True,
    )
    await store.chat.insert_gift(
        live_session_id=pk,
        timestamp_ms=BASE + 4,
        user_id="u1",
        user_name="观众",
        gift_name="小星星",
        quantity=1,
        total_price=1_000,
        currency="bilibili_gold_coin",
    )
    await store.chat.insert_super_chat(
        live_session_id=pk,
        timestamp_ms=BASE + 5,
        user_id="u1",
        user_name="观众",
        message="冲",
        total_price=30_000,
        currency="bilibili_gold_coin",
    )

    item = next(i for i in (await client.get("/api/v1/live-sessions")).json()["items"] if i["live_session_id"] == pk)
    assert (item["speech_count"], item["danmaku_count"], item["gift_cny"]) == (2, 1, 31.0)

    # 开新场后旧场变历史条目：回填扩为页内全部条目，历史条目计数保留（回看态的数据源）
    second = await _open(client, "第二场")
    items = {i["live_session_id"]: i for i in (await client.get("/api/v1/live-sessions")).json()["items"]}
    assert (items[pk]["speech_count"], items[pk]["danmaku_count"], items[pk]["gift_cny"]) == (2, 1, 31.0)
    assert (items[second]["speech_count"], items[second]["danmaku_count"], items[second]["gift_cny"]) == (0, 0, None)
    # 本夹具只装配了 chat 仓储：观众侧两字段保持 null（仓储未装配不动条目）
    assert items[pk]["visitor_count"] is None and items[pk]["like_total"] is None


async def test_open_without_title_stores_default_time_title(sessions_client) -> None:
    """没给标题时存的是开播时刻的默认时间名，但接口读模型把它置空（默认名不是真名字，一律当未命名）。"""
    client = sessions_client
    pk = await _open(client)
    item = next(i for i in (await client.get("/api/v1/live-sessions")).json()["items"] if i["live_session_id"] == pk)
    assert item["title"] is None


async def test_close_mismatched_and_delete_missing(sessions_client) -> None:
    client = sessions_client
    await _open(client)
    await _open(client)  # 开第二场时第一场已被自动结束
    active = (await client.get("/api/v1/live-sessions")).json()["active_session_id"]
    assert (await client.post(f"/api/v1/live-sessions/{active + 100000}/close")).status_code == 409

    pk = await _open(client, "待删")
    deleted = await client.delete(f"/api/v1/live-sessions/{pk}")
    assert (deleted.status_code, deleted.json()["success"]) == (200, True)
    assert (await client.delete(f"/api/v1/live-sessions/{pk}")).status_code == 404


async def test_rename_session(sessions_client) -> None:
    """重命名：进行中场次可直接改名；空串规范化为清除标题；不存在的场次 404。"""
    client = sessions_client
    pk = await _open(client, "旧标题")

    renamed = await client.patch(f"/api/v1/live-sessions/{pk}", json={"title": "  新标题  "})
    assert (renamed.status_code, renamed.json()["success"]) == (200, True)

    async def titles() -> dict:
        return {i["live_session_id"]: i["title"] for i in (await client.get("/api/v1/live-sessions")).json()["items"]}

    assert (await titles())[pk] == "新标题"  # 改名后的真名字原样下发
    cleared = await client.patch(f"/api/v1/live-sessions/{pk}", json={"title": "   "})
    assert (cleared.status_code, cleared.json()["detail"]) == (200, "场次标题已清除")
    assert (await titles())[pk] is None
    assert (await client.patch(f"/api/v1/live-sessions/{pk + 99999}", json={"title": "x"})).status_code == 404


async def test_update_session_notes(sessions_client) -> None:
    """备注单独改：只带 notes 不动标题；只带 title 不动备注；空串=清除；两个都没带 400。"""
    client = sessions_client
    pk = await _open(client, "备注场")

    written = await client.patch(f"/api/v1/live-sessions/{pk}", json={"notes": "  这场水车翻车了  "})
    assert (written.status_code, written.json()["detail"]) == (200, "场次备注已更新")

    async def fields() -> tuple:
        item = next(
            i for i in (await client.get("/api/v1/live-sessions")).json()["items"] if i["live_session_id"] == pk
        )
        return item["title"], item["notes"]

    assert await fields() == ("备注场", "这场水车翻车了")

    # 只改标题：备注原样留着
    await client.patch(f"/api/v1/live-sessions/{pk}", json={"title": "改过的标题"})
    assert await fields() == ("改过的标题", "这场水车翻车了")

    cleared = await client.patch(f"/api/v1/live-sessions/{pk}", json={"notes": "  "})
    assert (cleared.status_code, cleared.json()["detail"]) == (200, "场次备注已清除")
    assert await fields() == ("改过的标题", None)

    assert (await client.patch(f"/api/v1/live-sessions/{pk}", json={})).status_code == 400
    assert (await client.patch(f"/api/v1/live-sessions/{pk + 99999}", json={"notes": "x"})).status_code == 404


async def test_session_list_carries_memory_columns(sessions_client, store) -> None:
    """清单页要的列：分页总数、开播区间筛选、话题标签与整理状态列。"""
    client = sessions_client
    # 直接造两场已结束场次（走 API 开场是"现在"开播，开播时刻与空场次丢弃都不便断言）
    first = await store.sessions.insert_live_session(started_at_ms=1_000, title="第一场")
    await store.sessions.close_live_session(live_session_id=first, ended_at_ms=61_000)
    second = await store.sessions.insert_live_session(started_at_ms=121_000, title="第二场")
    await store.sessions.close_live_session(live_session_id=second, ended_at_ms=241_000)

    # 概览列：模型写的这场发生了什么（与人写的备注各管各的）
    await store.sessions.update_live_session_overview(
        live_session_id=first, overview="这场在造水车", updated_at_ms=241_000
    )

    body = (await client.get("/api/v1/live-sessions")).json()
    assert body["total"] == 2
    item = next(i for i in body["items"] if i["live_session_id"] == first)
    assert item["overview"] == "这场在造水车"
    # 整理状态三列：没整理过 = 未标已审
    assert (item["settled_at_ms"], item["settle_attempts"], item["reviewed_at_ms"]) == (None, 0, None)

    # 分页：第二页只剩一场，总数不变
    page = (await client.get("/api/v1/live-sessions", params={"limit": 1, "offset": 1})).json()
    assert len(page["items"]) == 1 and page["total"] == 2

    # 开播区间筛选：夹住第二场
    ranged = (
        await client.get(
            "/api/v1/live-sessions",
            params={"started_after_ms": 121_000, "started_before_ms": 121_000},
        )
    ).json()
    assert [i["live_session_id"] for i in ranged["items"]] == [second]
    assert ranged["total"] == 1


async def test_summary_aggregates_full_filtered_set(sessions_client, store) -> None:
    """汇总端点：与列表同一套筛选算全集（不随分页），含类型来源分布与按日分布。

    进行中场次（ended_at_ms 为 NULL）的时长截到请求给的 now_ms。
    """
    client = sessions_client
    # 三场已结束：两场正式一天播、一场彩排次日播；另一天零场
    first = await store.sessions.insert_live_session(started_at_ms=1_000, title="第一场", kind="live")
    await store.sessions.close_live_session(live_session_id=first, ended_at_ms=61_000)
    second = await store.sessions.insert_live_session(started_at_ms=2_000, title="第二场", kind="live")
    await store.sessions.close_live_session(live_session_id=second, ended_at_ms=122_000)
    third = await store.sessions.insert_live_session(started_at_ms=86_400_000 + 1_000, kind="rehearsal")
    await store.sessions.close_live_session(live_session_id=third, ended_at_ms=86_400_000 + 61_000)
    await store.chat.insert_live_chat(
        live_session_id=first, timestamp_ms=1_500, sender_role="viewer", content="早", message_type="danmaku"
    )
    await store.chat.insert_live_chat(
        live_session_id=first, timestamp_ms=1_600, sender_role="viewer", content="又来", message_type="danmaku"
    )
    await store.chat.insert_live_chat(
        live_session_id=second, timestamp_ms=2_500, sender_role="viewer", content="在吗", message_type="danmaku"
    )

    body = (await client.get("/api/v1/live-sessions/summary", params={"now_ms": 1_000_000})).json()
    assert body["total"] == 3
    assert body["total_duration_ms"] == (60_000 + 120_000 + 60_000)
    assert body["average_duration_ms"] == round(240_000 / 3)
    assert body["longest_duration_ms"] == 120_000
    assert body["message_total"] == 3
    assert body["kind_counts"] == {"live": 2, "rehearsal": 1}
    assert body["source_counts"] == {"manual": 3}
    # 按开播日（本地时区）分桶，日期升序
    assert [(d["count"], d["duration_ms"]) for d in body["daily"]] == [(2, 180_000), (1, 60_000)]

    # 筛选透传：只看彩排场
    rehearsal_only = (
        await client.get("/api/v1/live-sessions/summary", params={"kind": "rehearsal", "now_ms": 1_000_000})
    ).json()
    assert rehearsal_only["total"] == 1 and rehearsal_only["kind_counts"] == {"rehearsal": 1}

    # 空全集给零值，daily 为空
    empty = (await client.get("/api/v1/live-sessions/summary", params={"q": "不存在的标题"})).json()
    assert (empty["total"], empty["total_duration_ms"], empty["daily"]) == (0, 0, [])

    # 进行中场次：时长截到 now_ms
    active = await store.sessions.insert_live_session(started_at_ms=500_000, title="正在播")
    running = (await client.get("/api/v1/live-sessions/summary", params={"now_ms": 620_000, "kind": "live"})).json()
    assert running["total"] == 3 and running["longest_duration_ms"] == 120_000
    assert running["total_duration_ms"] == 60_000 + 120_000 + 120_000  # 进行中场截到 120s
    assert (await store.sessions.get_live_session(live_session_id=active)) is not None


async def test_summary_validates_filters(sessions_client) -> None:
    """汇总端点与列表共用同一份筛选校验：非法来源 / 非法状态 400。"""
    client = sessions_client
    assert (await client.get("/api/v1/live-sessions/summary", params={"source": "hacker"})).status_code == 400
    assert (await client.get("/api/v1/live-sessions/summary", params={"state": "nope"})).status_code == 400
    assert (await client.get("/api/v1/live-sessions", params={"state": "nope"})).status_code == 400


async def test_list_filters_by_source_and_title(sessions_client, session_manager, store) -> None:
    """前两个显式场次都需有明细，否则自动结束时会被整行丢弃。"""
    client = sessions_client
    first = await _open(client, "筛选测试场")
    await store.chat.insert_live_chat(
        live_session_id=first, timestamp_ms=BASE, sender_role="viewer", content="让这场不被丢弃", message_type="danmaku"
    )
    second = await _open(client, "另一个场次")
    await client.post(f"/api/v1/live-sessions/{second}/close")

    manual = (await client.get("/api/v1/live-sessions", params={"source": "manual"})).json()
    assert [i["title"] for i in manual["items"]] == ["筛选测试场"]
    keyword = (await client.get("/api/v1/live-sessions", params={"q": "筛选测试"})).json()
    assert [i["title"] for i in keyword["items"]] == ["筛选测试场"]
    assert (await client.get("/api/v1/live-sessions", params={"source": "hacker"})).status_code == 400


async def test_open_requires_kind_and_kind_filter_and_correction(sessions_client, store) -> None:
    """开场必须声明类型；列表可按类型筛；进行中的场次不能改类型，下播后可改。"""
    client = sessions_client
    missing = await client.post("/api/v1/live-sessions/open", json={"title": "没说类型"})
    assert missing.status_code == 422

    pk = await _open(client, "彩排场", kind="rehearsal")
    await store.chat.insert_live_chat(
        live_session_id=pk, timestamp_ms=BASE, sender_role="viewer", content="留住这场", message_type="danmaku"
    )
    rehearsals = (await client.get("/api/v1/live-sessions", params={"kind": "rehearsal"})).json()
    assert [(i["live_session_id"], i["kind"]) for i in rehearsals["items"]] == [(pk, "rehearsal")]
    assert (await client.get("/api/v1/live-sessions", params={"kind": "live"})).json()["items"] == []
    assert (await client.get("/api/v1/live-sessions", params={"kind": "fake"})).status_code == 422

    busy = await client.patch(f"/api/v1/live-sessions/{pk}/kind", json={"kind": "live"})
    assert busy.status_code == 409
    await client.post(f"/api/v1/live-sessions/{pk}/close")
    fixed = await client.patch(f"/api/v1/live-sessions/{pk}/kind", json={"kind": "live"})
    assert (fixed.status_code, fixed.json()["detail"]) == (200, "场次已改为正式")
    assert (await store.sessions.get_live_session(live_session_id=pk)).kind == "live"
    same = await client.patch(f"/api/v1/live-sessions/{pk}/kind", json={"kind": "live"})
    # 同值守卫：不触发记忆表联动，按成功返回并说明"本来就是"
    assert (same.status_code, same.json()) == (200, {"success": True, "detail": "类型本来就是正式"})
    missing_row = await client.patch(f"/api/v1/live-sessions/{pk + 999}/kind", json={"kind": "live"})
    assert missing_row.status_code == 404


async def test_list_searches_title_overview_notes_and_state_filter(sessions_client, store) -> None:
    """q 三列任一命中（含通配符按字面）；state 参数按后端判定筛，needs_attention 合并两档。"""
    client = sessions_client
    # 三场已结束正式场：分别靠标题 / 概览 / 备注命中"水车"
    by_title = await store.sessions.insert_live_session(started_at_ms=1_000, title="水车之夜")
    await store.sessions.close_live_session(live_session_id=by_title, ended_at_ms=61_000)
    by_overview = await store.sessions.insert_live_session(started_at_ms=2_000, title="普通场")
    await store.sessions.update_live_session_overview(
        live_session_id=by_overview, overview="这场修了水车", updated_at_ms=2_100
    )
    await store.sessions.close_live_session(live_session_id=by_overview, ended_at_ms=62_000)
    by_notes = await store.sessions.insert_live_session(started_at_ms=3_000, title="普通场二")
    await store.sessions.update_live_session_notes(live_session_id=by_notes, notes="水车翻车实录", updated_at_ms=3_100)
    await store.sessions.close_live_session(live_session_id=by_notes, ended_at_ms=63_000)

    def ids(body) -> list[int]:
        return sorted(i["live_session_id"] for i in body["items"])

    body = (await client.get("/api/v1/live-sessions", params={"q": "水车"})).json()
    assert ids(body) == [by_title, by_overview, by_notes]
    literal = (await client.get("/api/v1/live-sessions", params={"q": "1_0"})).json()
    assert literal["items"] == []

    # 状态：三场都没整理过、重试 0 次 → settling；把第二场重试用尽 → retries_exhausted
    for _ in range(3):
        await store.sessions.record_settle_failure(
            live_session_id=by_overview, settle_report='{"failure_reason":"超时"}'
        )
    states = (await client.get("/api/v1/live-sessions", params={"state": "settling"})).json()
    assert ids(states) == [by_title, by_notes]
    assert all(i["state"] == "settling" for i in states["items"])

    exhausted = (await client.get("/api/v1/live-sessions", params={"state": "retries_exhausted"})).json()
    assert ids(exhausted) == [by_overview]
    assert exhausted["items"][0]["settle_failure"] == "超时"

    attention = (await client.get("/api/v1/live-sessions", params={"state": "needs_attention"})).json()
    assert ids(attention) == [by_overview]
    assert attention["max_settle_attempts"] == 3

    # 汇总端点同口径：state 筛选也算全集
    summary = (await client.get("/api/v1/live-sessions/summary", params={"state": "needs_attention"})).json()
    assert summary["total"] == 1


async def test_record_endpoint_counts_and_404(api, event_bus, session_manager, store) -> None:
    """单场记录：各机械计数、整理报告与状态；不存在的场次 404。"""
    client = await api(
        event_bus=event_bus,
        session_manager=session_manager,
        database=database_stub(
            sessions=store.sessions,
            chat=store.chat,
            archive=store.archive,
            commitments=store.commitments,
            llm=store.llm,
        ),
    )
    pk = await store.sessions.insert_live_session(started_at_ms=1_000, title="记录场")
    await store.sessions.close_live_session(live_session_id=pk, ended_at_ms=61_000)
    await store.chat.insert_live_chat(
        live_session_id=pk, timestamp_ms=1_100, sender_role="viewer", content="弹幕", message_type="danmaku"
    )
    await store.chat.insert_live_chat(
        live_session_id=pk, timestamp_ms=1_200, sender_role="assistant", content="发言", message_type="speak"
    )
    await store.chat.insert_gift(
        live_session_id=pk,
        timestamp_ms=1_300,
        user_id="u1",
        user_name="观众",
        gift_name="小花",
        quantity=1,
        total_price=1000,
    )
    await store.chat.insert_super_chat(
        live_session_id=pk, timestamp_ms=1_400, user_id="u1", user_name="观众", message="SC", total_price=3000
    )
    await store.archive.insert_line(live_session_id=pk, text="档案", quote="档案", evidence_chat_id=1)
    await store.commitments.insert_commitment(what="承诺", created_session_id=pk)
    await store.llm.insert_llm_usage(
        live_session_id=pk,
        model_name="m",
        profile_name="llm",
        provider_name="p",
        request_type="chat",
        cost=0.5,
        timestamp_ms=1_500,
    )
    await store.llm.insert_llm_request(
        request_id=f"req-fail-{pk}",
        timestamp_ms=1_600,
        profile_name="replier",
        model_name="m",
        success=False,
        error="upstream 500",
        live_session_id=pk,
    )
    await store.sessions.record_settle_failure(live_session_id=pk, settle_report='{"failure_reason": "模型超时"}')

    body = (await client.get(f"/api/v1/live-sessions/{pk}/record")).json()
    assert (body["item"]["live_session_id"], body["item"]["state"]) == (pk, "settling")
    assert body["max_settle_attempts"] == 3
    counts = body["counts"]
    assert (counts["danmaku"], counts["speech"], counts["gift"], counts["super_chat"]) == (1, 1, 1, 1)
    assert counts["gift_total_cny"] is not None and counts["gift_total_cny"] > 0
    assert (counts["archive_lines"], counts["commitments"]) == (1, 1)
    assert (counts["clip_segments"], counts["clip_done"]) == (0, 0)
    assert (counts["llm_calls"], counts["llm_cost"]) == (1, 0.5)
    assert counts["llm_failed"] == 1  # 失败请求只写明细表，笔数从 llm_requests 数
    assert body["settle_report"]["failure_reason"] == "模型超时"

    assert (await client.get("/api/v1/live-sessions/99999/record")).status_code == 404


async def test_batch_set_kind_mixed_outcomes(api, event_bus, session_manager, store) -> None:
    """批量改类型：changed / unchanged / failed 并存，逐场给结果。"""
    client = await api(
        event_bus=event_bus,
        session_manager=session_manager,
        database=database_stub(sessions=store.sessions, chat=store.chat),
    )
    ended_live = await store.sessions.insert_live_session(started_at_ms=1_000, title="正式场", kind="live")
    await store.chat.insert_live_chat(
        live_session_id=ended_live, timestamp_ms=1_100, sender_role="viewer", content="hi", message_type="danmaku"
    )
    await store.sessions.close_live_session(live_session_id=ended_live, ended_at_ms=61_000)
    rehearsal = await store.sessions.insert_live_session(started_at_ms=2_000, title="彩排场", kind="rehearsal")
    await store.chat.insert_live_chat(
        live_session_id=rehearsal, timestamp_ms=2_100, sender_role="viewer", content="hi", message_type="danmaku"
    )
    await store.sessions.close_live_session(live_session_id=rehearsal, ended_at_ms=62_000)
    active = await client.post("/api/v1/live-sessions/open", json={"kind": "live", "title": "进行中"})
    active_pk = active.json()["live_session_id"]
    await store.chat.insert_live_chat(
        live_session_id=active_pk, timestamp_ms=2_200, sender_role="viewer", content="hi", message_type="danmaku"
    )

    resp = await client.post(
        "/api/v1/live-sessions/batch/set-kind",
        json={"ids": [ended_live, rehearsal, active_pk, 999_999], "kind": "rehearsal"},
    )
    assert resp.status_code == 200
    by_id = {r["live_session_id"]: r for r in resp.json()["results"]}
    assert by_id[ended_live]["outcome"] == "changed"
    assert by_id[rehearsal]["outcome"] == "unchanged"
    assert by_id[active_pk]["outcome"] == "failed"
    assert by_id[999_999]["outcome"] == "failed"
    assert [r["live_session_id"] for r in resp.json()["results"]] == [ended_live, rehearsal, active_pk, 999_999]

    # 同值批量：全部 unchanged，记忆表零联动（正式场整理进度不被清掉）
    await store.sessions.mark_settle_done(live_session_id=ended_live, settled_at_ms=5_000)
    resp2 = await client.post("/api/v1/live-sessions/batch/set-kind", json={"ids": [rehearsal], "kind": "rehearsal"})
    assert all(r["outcome"] == "unchanged" for r in resp2.json()["results"])
    await client.post(f"/api/v1/live-sessions/{active_pk}/close")


async def test_batch_delete_mixed_outcomes(api, event_bus, session_manager, store) -> None:
    """批量删除：存在的 changed、不存在的 failed，互不影响。"""
    client = await api(
        event_bus=event_bus,
        session_manager=session_manager,
        database=database_stub(sessions=store.sessions, chat=store.chat),
    )
    first = await store.sessions.insert_live_session(started_at_ms=1_000)
    await store.chat.insert_live_chat(
        live_session_id=first, timestamp_ms=1_100, sender_role="viewer", content="hi", message_type="danmaku"
    )
    await store.sessions.close_live_session(live_session_id=first, ended_at_ms=61_000)
    second = await store.sessions.insert_live_session(started_at_ms=2_000)
    await store.chat.insert_live_chat(
        live_session_id=second, timestamp_ms=2_100, sender_role="viewer", content="hi", message_type="danmaku"
    )
    await store.sessions.close_live_session(live_session_id=second, ended_at_ms=62_000)

    resp = await client.post("/api/v1/live-sessions/batch/delete", json={"ids": [first, 999_999, second]})
    assert resp.status_code == 200
    results = resp.json()["results"]
    assert [(r["live_session_id"], r["outcome"]) for r in results] == [
        (first, "changed"),
        (999_999, "failed"),
        (second, "changed"),
    ]
    assert await store.sessions.get_live_session(live_session_id=first) is None
    assert await store.sessions.get_live_session(live_session_id=second) is None


async def test_batch_endpoints_keep_going_when_one_session_raises(
    api, event_bus, session_manager, store, monkeypatch
) -> None:
    """批量端点：某一场执行时抛出非 HTTP 异常，只把这一场记成 failed，其余照常，整批仍是 200。"""
    client = await api(
        event_bus=event_bus,
        session_manager=session_manager,
        database=database_stub(sessions=store.sessions, chat=store.chat),
    )
    first = await store.sessions.insert_live_session(started_at_ms=1_000)
    await store.sessions.close_live_session(live_session_id=first, ended_at_ms=61_000)
    second = await store.sessions.insert_live_session(started_at_ms=2_000)
    await store.sessions.close_live_session(live_session_id=second, ended_at_ms=62_000)

    original_delete = session_manager.delete_session
    original_set_kind = session_manager.set_session_kind

    async def flaky_delete(live_session_id: int) -> bool:
        if live_session_id == first:
            raise RuntimeError("模拟存储层故障")
        return await original_delete(live_session_id)

    async def flaky_set_kind(live_session_id: int, kind: str) -> str:
        if live_session_id == first:
            raise RuntimeError("模拟存储层故障")
        return await original_set_kind(live_session_id, kind)

    monkeypatch.setattr(session_manager, "delete_session", flaky_delete)
    monkeypatch.setattr(session_manager, "set_session_kind", flaky_set_kind)

    resp = await client.post("/api/v1/live-sessions/batch/set-kind", json={"ids": [first, second], "kind": "rehearsal"})
    assert resp.status_code == 200
    results = resp.json()["results"]
    assert [(r["live_session_id"], r["outcome"]) for r in results] == [(first, "failed"), (second, "changed")]
    assert "模拟存储层故障" in results[0]["detail"]

    resp = await client.post("/api/v1/live-sessions/batch/delete", json={"ids": [first, second]})
    assert resp.status_code == 200
    results = resp.json()["results"]
    assert [(r["live_session_id"], r["outcome"]) for r in results] == [(first, "failed"), (second, "changed")]
    assert "模拟存储层故障" in results[0]["detail"]
    assert await store.sessions.get_live_session(live_session_id=first) is not None
    assert await store.sessions.get_live_session(live_session_id=second) is None


async def test_timeline_merges_details_and_events_and_dedupes_speech(
    sessions_client, session_manager, event_history, store
) -> None:
    client = sessions_client
    pk = await _open(client, "回看测试")
    chat = store.chat
    await chat.insert_live_chat(
        live_session_id=pk, timestamp_ms=BASE, sender_role="viewer", sender_id="u1", sender_name="观众A",
        content="主播玩什么？", message_type="danmaku", message_id="msg_seed_1",
    )  # fmt: skip
    await chat.insert_live_chat(
        live_session_id=pk, timestamp_ms=BASE + 5_000, sender_role="assistant", sender_name="主播",
        content="今天玩《双人成行》！", message_type="speak", reply_to_message_id="msg_seed_1",
    )  # fmt: skip
    # 礼物行带 total_price：响应模型 extra=forbid 下漏声明该字段曾使整响应 500
    await chat.insert_gift(
        live_session_id=pk, timestamp_ms=BASE + 6_000, user_id="u2", user_name="土豪B",
        gift_name="小花花", quantity=3, total_price=3000,
    )  # fmt: skip
    event_history.record(_decision(pk, 1, BASE + 4_000, reply_to_message_id="msg_seed_1"))
    # 发言双源去重：与 streamer.speech 事件同文本同时刻的明细行让位（事件侧是富卡）；无事件对应的明细行保留兜底
    await chat.insert_live_chat(
        live_session_id=pk, timestamp_ms=BASE + 10_000, sender_role="assistant", sender_name="主播",
        content="有事件对应的发言", message_type="speak",
    )  # fmt: skip
    event_history.record(
        EventRecord(
            id="evt-speech-1", type="streamer.speech", level="info", source=str(pk), summary="发言",
            data={"live_session_id": pk, "text": "有事件对应的发言", "utterance_id": "utt_1"},
            timestamp_ms=BASE + 10_000,
        )
    )  # fmt: skip
    await chat.insert_live_chat(
        live_session_id=pk, timestamp_ms=BASE + 11_000, sender_role="assistant", sender_name="主播",
        content="只有明细行的发言", message_type="speak",
    )  # fmt: skip

    body = (await client.get(f"/api/v1/live-sessions/{pk}/timeline")).json()
    items = body["items"]
    gift = next(i for i in items if i["kind"] == "gift")
    assert (gift["gift_name"], gift["total_price"]) == ("小花花", 3000)
    decision = next(i for i in items if i["kind"] == "event" and i["event_type"] == "planner.decision")
    assert decision["data"]["round_id"] == "rnd_1"
    speech_rows = [i for i in items if i["kind"] == "speech"]
    assert {r["reply_to_message_id"] for r in speech_rows if r.get("reply_to_message_id")} == {"msg_seed_1"}
    assert "有事件对应的发言" not in [r["text"] for r in speech_rows]
    assert "只有明细行的发言" in [r["text"] for r in speech_rows]
    assert len([i for i in items if i["kind"] == "event" and i["event_type"] == "streamer.speech"]) == 1
    # 诊断未装配时不报裁剪
    assert (body["has_more"], body["events_pruned"]) == (False, False)


async def test_timeline_detail_rows_carry_viewer_avatar_url(sessions_client, store) -> None:
    """回看明细行（诊断流被清理时的兜底）补头像：按 viewer_id 关联 viewers.avatar_url 透传前端。

    事件侧条目自带头像（事件记录存完整载荷），本用例只验明细行兜底路径。
    """
    client = sessions_client
    pk = await _open(client, "回看头像")
    avatar_url = "https://i1.hdslb.com/bfs/face/abc.jpg"
    viewer_id = (
        await store.viewers.resolve_viewer(
            platform="bilibili",
            id_kind="account",
            external_id="u1",
            user_name="观众A",
            timestamp_ms=BASE,
            name_match_window_ms=0,
            avatar_url=avatar_url,
        )
    ).viewer_id
    chat = store.chat
    await chat.insert_live_chat(
        live_session_id=pk, timestamp_ms=BASE, sender_role="viewer", sender_id="u1", sender_name="观众A",
        content="有头像的弹幕", message_type="danmaku", message_id="msg_av_1", viewer_id=viewer_id,
    )  # fmt: skip
    # 未建档观众（viewer_id=None）的礼物行：不带 avatar_url 键
    await chat.insert_gift(
        live_session_id=pk, timestamp_ms=BASE + 1_000, user_id="u2", user_name="路人B",
        gift_name="小花花", quantity=1, total_price=1000,
    )  # fmt: skip

    body = (await client.get(f"/api/v1/live-sessions/{pk}/timeline")).json()
    danmaku = next(i for i in body["items"] if i["kind"] == "danmaku")
    assert danmaku["avatar_url"] == avatar_url
    # 未建档观众的礼物行头像为空串（响应模型声明的缺省值，前端按空值回退圆徽）
    gift = next(i for i in body["items"] if i["kind"] == "gift")
    assert gift["avatar_url"] == ""


async def test_timeline_cursor_pagination(sessions_client, event_history) -> None:
    client = sessions_client
    pk = await _open(client, "游标翻页")
    for seq in range(1, 4):
        event_history.record(_decision(pk, seq, BASE + seq * 1_000))

    url = f"/api/v1/live-sessions/{pk}/timeline"
    page1 = (await client.get(url, params={"limit": 2})).json()
    assert [i["data"]["round_id"] for i in page1["items"]] == ["rnd_2", "rnd_3"] and page1["has_more"] is True
    page2 = (await client.get(url, params={"limit": 2, "before_timestamp_ms": page1["items"][0]["ts_ms"]})).json()
    assert [i["data"]["round_id"] for i in page2["items"]] == ["rnd_1"] and page2["has_more"] is False


async def test_search_matches_details_and_events(sessions_client, event_history, store) -> None:
    """内容检索：明细行按正文与昵称命中、事件侧按载荷内容命中；未命中为空；空关键词 422。"""
    client = sessions_client
    pk = await _open(client, "检索测试")
    chat = store.chat
    await chat.insert_live_chat(
        live_session_id=pk, timestamp_ms=BASE, sender_role="viewer", sender_id="u1", sender_name="观众A",
        content="今天天气不错", message_type="danmaku", message_id="msg_1",
    )  # fmt: skip
    await chat.insert_live_chat(
        live_session_id=pk, timestamp_ms=BASE + 1_000, sender_role="assistant", sender_name="主播",
        content="我们开始吧", message_type="speak",
    )  # fmt: skip
    await chat.insert_gift(
        live_session_id=pk, timestamp_ms=BASE + 2_000, user_id="u2", user_name="土豪B",
        gift_name="小花花", quantity=1, total_price=100,
    )  # fmt: skip
    event_history.record(_decision(pk, 1, BASE + 3_000, topic_summary="破防话题"))

    url = f"/api/v1/live-sessions/{pk}/search"

    # 明细行按正文命中
    body = (await client.get(url, params={"q": "天气"})).json()
    assert [(i["kind"], i["content"]) for i in body["items"]] == [("danmaku", "今天天气不错")]

    # 送礼者昵称命中礼物行
    body = (await client.get(url, params={"q": "土豪B"})).json()
    assert [i["kind"] for i in body["items"]] == ["gift"]

    # 事件侧按载荷内容命中（工具调用的入参与结果就在载荷里）
    body = (await client.get(url, params={"q": "破防"})).json()
    assert [i["event_type"] for i in body["items"]] == ["planner.decision"]

    # 没有命中时返回空列表而不是报错
    body = (await client.get(url, params={"q": "不存在的词"})).json()
    assert body["items"] == []

    # 关键词只含空白视为未给关键词
    assert (await client.get(url, params={"q": "   "})).status_code == 422


# -------------------- 开场次带组件意图对齐 --------------------


class _PlanStubCollectors:
    """意图对齐用的最小采集器管理器替身（记录启停调用）。"""

    def __init__(self) -> None:
        self.running: set[str] = set()
        self.started: list[str] = []
        self.stopped: list[str] = []

    def list_running(self) -> list[str]:
        return sorted(self.running)

    def get_collector_by_name(self, name: str) -> Optional[object]:
        return object() if name in self.running else None

    def register(self, collector: Any, description: str = "") -> bool:
        # 注册即视为在运行：附属采集器经 Agent 启动连带登记后应可启动
        self.running.add(collector.name)
        return True

    async def enable_collector(self, name: str, config: Optional[dict], event_bus: Any = None) -> bool:
        self.running.add(name)
        self.started.append(name)
        return True

    async def disable_collector(self, name: str) -> bool:
        self.running.discard(name)
        self.stopped.append(name)
        return True

    async def start_collector(self, name: str) -> bool:
        return name in self.running


class _PlanStubAgents:
    """意图对齐用的最小 Agent 管理器替身（初始运行名单可指定）。"""

    def __init__(self, running: set[str]) -> None:
        self.running = set(running)
        self.enabled: list[str] = []
        self.disabled: list[str] = []

    def list_running(self) -> list[str]:
        return sorted(self.running)

    def get_agent_by_name(self, name: str) -> Optional[object]:
        return object() if name in self.running else None

    async def enable_agent(self, name: str, config: Optional[dict] = None, *, deps: Any = None, **_kw: Any) -> bool:
        self.running.add(name)
        self.enabled.append(name)
        return True

    async def disable_agent(self, name: str) -> bool:
        self.running.discard(name)
        self.disabled.append(name)
        return True

    async def start_agent(self, name: str) -> bool:
        return name in self.running


async def test_open_with_component_plan_aligns_components(
    api, event_bus, session_manager, event_history, initialized_config
) -> None:
    """带 component_plan 开场：启动期望组件、跳过附属采集器、常驻主播不受影响、名单写为意图全集。"""
    collectors = _PlanStubCollectors()
    agents = _PlanStubAgents({"streamer"})
    client = await api(
        event_bus=event_bus,
        session_manager=session_manager,
        event_history=event_history,
        config_service=initialized_config,
        collector_manager=collectors,
        agent_manager=agents,
    )

    # 本测试与 TTS 无关：默认基线 tts.enabled=true 而测试服务器无语音引擎，
    # 会触发开播守卫（配置启用但引擎未装配 → 409）。经公开配置端点关掉开关，
    # 与真实用户"配置里没开 TTS 就开播"的路径一致。
    saved = await client.patch(
        "/api/v1/config",
        json={"key": "infra.tts.enabled", "value": False},
    )
    assert saved.status_code == 200, saved.text

    body = (
        await client.post(
            "/api/v1/live-sessions/open",
            json={
                "kind": "live",
                "title": "意图对齐场",
                "component_plan": [
                    {"group": "collectors", "name": "console_input"},
                    {"group": "collectors", "name": "maicraft_attention"},
                    {"group": "agents", "name": "minecraft"},
                ],
            },
        )
    ).json()

    assert "live_session_id" in body, body
    report = body["plan_report"]
    assert report is not None and report["config_error"] == ""
    by_ref = {(i["group"], i["name"]): (i["action"], i["result"]) for i in report["items"]}
    assert by_ref[("collectors", "console_input")] == ("start", "started")
    assert by_ref[("collectors", "maicraft_attention")] == ("skip", "skipped")
    assert by_ref[("agents", "minecraft")] == ("start", "started")
    # 主播 Agent 常驻：不在意图集也不被停止
    assert ("agents", "streamer") not in by_ref and agents.disabled == []
    # enabled 名单落盘为意图全集（重启后按此装配）：主播是常驻 Agent，
    # 开播勾选清单按设计不含它，但写盘必须保留，否则重启后不再装配
    assert sorted(initialized_config.main_config["agents"]["enabled"]) == ["minecraft", "streamer"]
    collectors_doc = tomllib.loads(
        (Path(initialized_config.base_dir) / "config" / "collectors.toml").read_text(encoding="utf-8-sig")
    )
    assert collectors_doc["enabled"] == ["console_input"]


async def test_open_without_plan_keeps_components_untouched(sessions_client) -> None:
    """不带 component_plan 的开场完全不碰组件（向后兼容，plan_report 为 None）。"""
    client = sessions_client
    body = (await client.post("/api/v1/live-sessions/open", json={"kind": "live", "title": "无清单场"})).json()
    assert body["live_session_id"] is not None and body["plan_report"] is None


@pytest.fixture
async def rundown_client(api, event_bus, session_manager, store):
    return await api(
        event_bus=event_bus,
        session_manager=session_manager,
        database=database_stub(
            sessions=store.sessions,
            rundown_transitions=store.rundown_transitions,
            rundown_instances=store.rundown_instances,
        ),
    )


async def test_rundown_execution_endpoint(rundown_client, store) -> None:
    from src.modules.storage.models.rundown import RundownTransition

    # 直接造已结束场次行（走 API 开场会是"现在"开播且空场次结算被整行丢弃）
    pk = await store.sessions.insert_live_session(started_at_ms=BASE, title="执行回看场")
    started = BASE
    ended = BASE + 600_000
    await store.sessions.close_live_session(live_session_id=pk, ended_at_ms=ended)
    for seq, (action, seg, at, expected) in enumerate(
        [
            ("load", "s1", started, 300_000),
            ("next", "s2", started + 300_000, 300_000),
            ("finish", "", ended, None),
        ],
        start=1,
    ):
        await store.rundown_transitions.insert(
            RundownTransition(
                live_session_id=pk,
                rundown_id="rd-1",
                action=action,
                seg_id=seg,
                seg_index=seq,
                by="agent",
                at_ms=at,
                expected_ms=expected,
                updated_at_ms=at,
            )
        )

    body = (await rundown_client.get(f"/api/v1/live-sessions/{pk}/rundown-execution")).json()
    assert body["live_session_id"] == pk and body["rundown_id"] == "rd-1"
    assert [(s["seg_id"], s["dwell_ms"]) for s in body["segments"]] == [("s1", 300_000), ("s2", 300_000)]
    # 每段带"谁切的/什么动作进的"
    assert [(s["by"], s["action"]) for s in body["segments"]] == [("agent", "load"), ("agent", "next")]
    assert body["transitions_count"] == 3
    # 未装配事实仓储 → 503；不存在的场次 → 404
    assert (await rundown_client.get("/api/v1/live-sessions/99999/rundown-execution")).status_code == 404


async def test_rundown_execution_includes_planned_segments(rundown_client, store) -> None:
    """实例快照里的计划环节（含未到达的）随执行视图一并返回。"""
    from src.modules.storage.models.rundown import RundownInstance, RundownInstanceSegment

    pk = await store.sessions.insert_live_session(started_at_ms=BASE, title="计划环节场")
    await store.sessions.close_live_session(live_session_id=pk, ended_at_ms=BASE + 60_000)
    await store.rundown_instances.upsert(
        RundownInstance(
            live_session_id=pk,
            template_id="rd-1",
            seg_index=0,
            segment_started_at_ms=BASE,
            rundown_started_at_ms=BASE,
            updated_at_ms=BASE,
            segments=[
                RundownInstanceSegment(
                    seq=0,
                    seg_id="s1",
                    title="开场",
                    task_description="交代目标",
                    expected_ms=300_000,
                    beats=["说清今天的玩法"],
                ),
                RundownInstanceSegment(seq=1, seg_id="s2", title="正题", expected_ms=900_000),
            ],
        )
    )

    body = (await rundown_client.get(f"/api/v1/live-sessions/{pk}/rundown-execution")).json()
    assert [(p["seg_id"], p["title"], p["expected_ms"]) for p in body["planned_segments"]] == [
        ("s1", "开场", 300_000),
        ("s2", "正题", 900_000),
    ]
    assert body["planned_segments"][0]["beats"] == ["说清今天的玩法"]
    assert body["planned_segments"][0]["task_description"] == "交代目标"


async def test_wrapup_endpoints_and_list_field(sessions_client, session_manager, event_bus) -> None:
    """准备下播两端点：无场次拒绝；进入/取消各发一条事件且列表带 wrapup_active_session_id；重复操作幂等。"""
    started: list = []
    cancelled: list = []

    from src.modules.events.names import CoreEvents as CE
    from src.modules.events.payloads.live import WrapupStatePayload as WPayload

    async def _on_any(name: str, payload: WPayload, source: str) -> None:
        del source
        (started if payload.action == "started" else cancelled).append(payload)

    event_bus.on(CE.LIVE_WRAPUP_STARTED, _on_any, model_class=WPayload)
    event_bus.on(CE.LIVE_WRAPUP_CANCELLED, _on_any, model_class=WPayload)

    # 无进行中场次：success=false
    r = await sessions_client.post("/api/v1/live-sessions/wrapup")
    assert r.json()["success"] is False and "无进行中的直播场次" in r.json()["detail"]
    r = await sessions_client.post("/api/v1/live-sessions/wrapup/cancel")
    assert r.json()["success"] is False

    pk = await _open(sessions_client, "正式场")
    r = await sessions_client.post("/api/v1/live-sessions/wrapup")
    assert r.status_code == 200 and r.json()["success"] is True
    body = (await sessions_client.get("/api/v1/live-sessions")).json()
    assert body["wrapup_active_session_id"] == pk
    # 重复进入：幂等成功、不重发事件
    r = await sessions_client.post("/api/v1/live-sessions/wrapup")
    assert r.json()["success"] is True
    await event_bus.wait_until_drained()
    assert len(started) == 1

    r = await sessions_client.post("/api/v1/live-sessions/wrapup/cancel")
    assert r.status_code == 200 and r.json()["success"] is True
    body = (await sessions_client.get("/api/v1/live-sessions")).json()
    assert body["wrapup_active_session_id"] is None
    # 重复取消：幂等成功、不重发事件
    r = await sessions_client.post("/api/v1/live-sessions/wrapup/cancel")
    assert r.json()["success"] is True
    await event_bus.wait_until_drained()
    assert len(cancelled) == 1

    # 结束场次后 wrapup 位随场次清零（此时已取消，保持 None）
    await sessions_client.post(f"/api/v1/live-sessions/{pk}/close")
    body = (await sessions_client.get("/api/v1/live-sessions")).json()
    assert body["wrapup_active_session_id"] is None


class _StubRegenerateAgent:
    """``regenerate_session_overview`` 契约替身：记录调用，行为由用例给的 handler 决定。"""

    def __init__(self, handler: Any) -> None:
        self.calls: list[int] = []
        self._handler = handler

    async def regenerate_session_overview(self, live_session_id: int) -> bool:
        self.calls.append(live_session_id)
        return await self._handler(live_session_id)


class _StubAgentManager:
    """agent_manager 最小替身：只认 streamer 一个名字。"""

    def __init__(self, agent: Any) -> None:
        self._agent = agent

    def get_agent_by_name(self, name: str) -> Any:
        return self._agent if name == "streamer" else None


async def test_regenerate_overview_rejects_active_and_missing_agent(
    api, event_bus, session_manager, event_history, store
) -> None:
    """进行中场次 409（下播收尾链会自动生成）；主播代理未运行 503；场次不存在 404。"""

    async def succeed(_sid: int) -> bool:
        return True

    agent = _StubRegenerateAgent(succeed)
    client = await api(
        event_bus=event_bus,
        session_manager=session_manager,
        event_history=event_history,
        database=database_stub(sessions=store.sessions, chat=store.chat),
        agent_manager=_StubAgentManager(agent),
    )
    pk = await _open(client, "进行中")
    r = await client.post(f"/api/v1/live-sessions/{pk}/overview")
    assert r.status_code == 409 and "正在直播中" in r.json()["detail"]
    assert agent.calls == []

    # 没有主播代理（agent_manager 未装配 / streamer 缺席）：503
    # 塞一条明细再下播：空场次 close 时会被整行丢弃，这里要保住行
    await store.chat.insert_live_chat(
        live_session_id=pk, timestamp_ms=BASE + 1_000, sender_role="viewer", content="早", message_type="danmaku"
    )
    bare = await api(
        event_bus=event_bus,
        session_manager=session_manager,
        event_history=event_history,
        database=database_stub(sessions=store.sessions, chat=store.chat),
    )
    await bare.post(f"/api/v1/live-sessions/{pk}/close")
    r = await bare.post(f"/api/v1/live-sessions/{pk}/overview")
    assert r.status_code == 503 and "主播代理未运行" in r.json()["detail"]

    r = await client.post("/api/v1/live-sessions/9999/overview")
    assert r.status_code == 404


async def test_regenerate_overview_success_no_material_and_failure(
    api, event_bus, session_manager, event_history, store
) -> None:
    """成功回新概览与标题；没料 409；生成异常 502 带原因。"""
    writes: dict[int, tuple[str, Optional[str]]] = {}

    async def succeed(sid: int) -> bool:
        await store.sessions.update_live_session_overview(live_session_id=sid, overview="造了水车", updated_at_ms=1)
        await store.sessions.update_live_session_title(live_session_id=sid, title="搭水车", updated_at_ms=1)
        writes[sid] = ("造了水车", "搭水车")
        return True

    agent = _StubRegenerateAgent(succeed)
    client = await api(
        event_bus=event_bus,
        session_manager=session_manager,
        event_history=event_history,
        database=database_stub(sessions=store.sessions, chat=store.chat),
        agent_manager=_StubAgentManager(agent),
    )
    pk = await _open(client, "晚间场")
    # 塞一条明细再下播：空场次 close 时会被整行丢弃，这里要保住行
    await store.chat.insert_live_chat(
        live_session_id=pk, timestamp_ms=BASE + 1_000, sender_role="viewer", content="开播了", message_type="danmaku"
    )
    await client.post(f"/api/v1/live-sessions/{pk}/close")

    r = await client.post(f"/api/v1/live-sessions/{pk}/overview")
    assert r.status_code == 200
    assert r.json() == {"overview": "造了水车", "title": "搭水车"}
    assert agent.calls == [pk]

    # 没有可概括记录（write_overview 返回 False）：409
    async def no_material(_sid: int) -> bool:
        return False

    empty = _StubRegenerateAgent(no_material)
    empty_client = await api(
        event_bus=event_bus,
        session_manager=session_manager,
        event_history=event_history,
        database=database_stub(sessions=store.sessions, chat=store.chat),
        agent_manager=_StubAgentManager(empty),
    )
    r = await empty_client.post(f"/api/v1/live-sessions/{pk}/overview")
    assert r.status_code == 409 and "没有留下可概括的记录" in r.json()["detail"]

    # 生成异常：502，原因原样带给操作者
    async def boom(_sid: int) -> bool:
        raise RuntimeError("模型调用失败")

    failing = _StubRegenerateAgent(boom)
    failing_client = await api(
        event_bus=event_bus,
        session_manager=session_manager,
        event_history=event_history,
        database=database_stub(sessions=store.sessions, chat=store.chat),
        agent_manager=_StubAgentManager(failing),
    )
    r = await failing_client.post(f"/api/v1/live-sessions/{pk}/overview")
    assert r.status_code == 502 and "模型调用失败" in r.json()["detail"]


async def test_prelive_and_maintenance_api_lifecycle(api, event_bus, store, initialized_config) -> None:
    """候场与临时维护 7 个控制端点：查询 / 开始（含彩排 409）/ 延长 / 改时 / 维护切换 / 立即开播 / 取消。"""
    now_val = 2_000_000
    # 候场归属阻断谓词按生产装配方式接入：manager 只读协调器
    manager = LiveSessionManager(
        store.sessions,
        store.chat,
        event_bus,
        attribution_blocked_provider=lambda: prelive.attribution_blocked,
    )
    await manager.start()
    prelive = PreliveCoordinator(
        event_bus=event_bus,
        session_manager=manager,
        config=PreliveConfigSchema(enabled=True, default_duration_ms=300_000),
        clock=lambda: now_val,
        start_background=False,
    )
    prelive.bind_events()
    client = await api(
        event_bus=event_bus,
        session_manager=manager,
        prelive_manager=prelive,
        database=database_stub(sessions=store.sessions, chat=store.chat),
        config_service=initialized_config,
        tts_engine=object(),
    )

    try:
        # 1. 初始状态未激活
        s0 = await client.get("/api/v1/live-sessions/prelive")
        assert s0.status_code == 200 and s0.json()["active"] is False

        # 2. 彩排不允许走候场：409（控制器先封堵归属，校验失败由协调器 start 自行解除）
        bad = await client.post("/api/v1/live-sessions/prelive/start", json={"kind": "rehearsal"})
        assert bad.status_code == 409
        assert manager.prelive_active is False

        # 3. 正常进入候场 -> 延长 -> 改时间 -> 切维护 -> 恢复 -> 取消
        started = await client.post(
            "/api/v1/live-sessions/prelive/start",
            json={
                "kind": "live",
                "title": "  测试候场  ",
                "duration_ms": 180_000,
                "stream_url": "  https://live.bilibili.com/1  ",
            },
        )
        assert started.status_code == 200
        assert started.json()["active"] is True
        assert started.json()["remaining_ms"] == 180_000
        # 候场状态的 title / stream_url 与其他字段一样剥首尾空白
        assert started.json()["title"] == "测试候场"
        assert started.json()["stream_url"] == "https://live.bilibili.com/1"
        assert manager.prelive_active is True

        ext = await client.post("/api/v1/live-sessions/prelive/extend", json={"delta_ms": 60_000})
        assert ext.status_code == 200 and ext.json()["remaining_ms"] == 240_000

        set_rem = await client.post("/api/v1/live-sessions/prelive/set-remaining", json={"duration_ms": 120_000})
        assert set_rem.status_code == 200 and set_rem.json()["remaining_ms"] == 120_000

        m_on = await client.post("/api/v1/live-sessions/maintenance", json={"on": True})
        assert m_on.status_code == 200 and m_on.json()["success"] is True
        assert (await client.get("/api/v1/live-sessions/prelive")).json()["maintenance"] is True

        m_off = await client.post("/api/v1/live-sessions/maintenance", json={"on": False})
        assert m_off.status_code == 200 and m_off.json()["success"] is True
        assert (await client.get("/api/v1/live-sessions/prelive")).json()["maintenance"] is False

        cancelled = await client.post("/api/v1/live-sessions/prelive/cancel")
        assert cancelled.status_code == 200 and cancelled.json()["active"] is False
        assert manager.active_pk is None

        # 4. 再次候场后立即开播 -> 播中切维护 / 结束维护
        await client.post("/api/v1/live-sessions/prelive/start", json={"kind": "live", "duration_ms": 120_000})
        live_res = await client.post("/api/v1/live-sessions/prelive/go-live")
        assert live_res.status_code == 200
        pk = live_res.json()["live_session_id"]
        assert manager.active_pk == pk

        live_m_on = await client.post("/api/v1/live-sessions/maintenance", json={"on": True})
        assert live_m_on.status_code == 200
        snap = (await client.get("/api/v1/live-sessions/prelive")).json()
        assert snap["active"] is False and snap["maintenance"] is True and snap["maintenance_live_pk"] == pk

        live_m_off = await client.post("/api/v1/live-sessions/maintenance", json={"on": False})
        assert live_m_off.status_code == 200
        assert (await client.get("/api/v1/live-sessions/prelive")).json()["maintenance"] is False
    finally:
        if manager.active_pk is not None:
            await manager.close_session()
        await prelive.stop()
