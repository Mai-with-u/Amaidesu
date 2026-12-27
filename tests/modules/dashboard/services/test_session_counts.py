"""session_counts 服务层测试：场次列表页内条目的计分板计数回填（不经 HTTP 层）。

仓储用真实临时 SQLite 库（聚合口径与 SQL 的正确性由 storage 层测试守护，
这里验证服务编排：页内全部条目回填、历史场次也带计数、仓储未装配保持 null）。
"""

from __future__ import annotations

from typing import Any, List, Optional

import pytest

from src.modules.dashboard.schemas.session import SessionItem
from src.modules.dashboard.services.session_counts import attach_feed_counts
from src.modules.storage.database import SQLiteDatabase
from tests.modules.storage.viewer_seed import seed_viewer

_T0 = 1_700_000_000_000


class _StoreServer:
    """与 DashboardServer 相同的存储门面取用接口，database 指到真实临时库。"""

    def __init__(self, database: Any) -> None:
        self.database = database

    def repo(self, attr: str) -> Optional[Any]:
        return getattr(self.database, attr, None) if self.database is not None else None


class _BareServer:
    """极简启动形态：database 缺省为 None，所有仓储取不到。"""

    database = None

    def repo(self, attr: str) -> Optional[Any]:
        return getattr(self.database, attr, None) if self.database is not None else None


class _LlmOnlyServer:
    """只装配 llm 仓储的形态：验证单仓储缺失不阻断其余回填。"""

    def __init__(self, llm_repo: Any) -> None:
        self._llm_repo = llm_repo

    def repo(self, attr: str) -> Optional[Any]:
        return self._llm_repo if attr == "llm" else None


def _item(live_session_id: int) -> SessionItem:
    return SessionItem(live_session_id=live_session_id, state="active", started_at_ms=_T0)


async def test_attach_feed_counts_backfills_whole_page(store: SQLiteDatabase) -> None:
    """页内全部条目（进行中 + 历史 + 零数据）各自带上该场七计数。"""
    active = await store.sessions.insert_live_session(started_at_ms=_T0)
    historical = await store.sessions.insert_live_session(started_at_ms=_T0 + 3_600_000)

    # LLM 花费与 token 用量：进行中场两笔、历史场一笔；另一笔无场次归属（场间消耗，不计入任何场）
    for sid, cost, tokens in [(active, 0.012, 150), (active, 0.008, 250), (historical, 0.5, 900)]:
        await store.llm.insert_llm_usage(
            model_name="glm-4.7",
            provider_name="zhipu",
            request_type="chat",
            cost=cost,
            total_tokens=tokens,
            live_session_id=sid,
            timestamp_ms=_T0,
        )
    await store.llm.insert_llm_usage(
        model_name="glm-4.7",
        provider_name="zhipu",
        request_type="chat",
        cost=9.99,
        total_tokens=777,
        live_session_id=None,
        timestamp_ms=_T0,
    )

    # 进行中场：发言 2 条 + 真实弹幕 1 条 + 模拟弹幕 1 条（不计）+ 金瓜子礼物
    for ts, role, msg_type, simulated in [
        (_T0 + 100, "assistant", "speak", False),
        (_T0 + 150, "assistant", "speak", False),
        (_T0 + 200, "viewer", "danmaku", False),
        (_T0 + 250, "viewer", "danmaku", True),
    ]:
        await store.chat.insert_live_chat(
            live_session_id=active,
            timestamp_ms=ts,
            sender_role=role,
            content="hi",
            message_type=msg_type,
            simulated=simulated,
        )
    await store.chat.insert_gift(
        live_session_id=active,
        timestamp_ms=_T0 + 300,
        user_id="u1",
        user_name="观众",
        gift_name="小星星",
        quantity=1,
        total_price=1_000,
        currency="bilibili_gold_coin",
    )
    v1 = await seed_viewer(store.viewers, platform="bilibili", user_id="v1", user_name="观众甲", timestamp_ms=_T0)
    v2 = await seed_viewer(store.viewers, platform="bilibili", user_id="v2", user_name="观众乙", timestamp_ms=_T0)
    await store.viewers.record_visit(viewer_id=v1, timestamp_ms=_T0 + 1, live_session_id=active)
    await store.viewers.record_visit(viewer_id=v2, timestamp_ms=_T0 + 2, live_session_id=active)
    await store.viewers.record_visit(viewer_id=v1, timestamp_ms=_T0 + 3, live_session_id=active)  # 重复进房去重
    await store.viewers.record_like(viewer_id=v1, like_num=3, timestamp_ms=_T0 + 4, live_session_id=active)
    await store.viewers.record_like(viewer_id=v2, like_num=5, timestamp_ms=_T0 + 5, live_session_id=active)

    # 历史场：只有观众互动明细（点赞含模拟推送 99 次，不计）
    sim = await seed_viewer(
        store.viewers, platform="bilibili", user_id="v3", user_name="假观众", timestamp_ms=_T0, simulated=True
    )
    await store.viewers.record_visit(viewer_id=v1, timestamp_ms=_T0 + 10, live_session_id=historical)
    await store.viewers.record_like(viewer_id=v1, like_num=2, timestamp_ms=_T0 + 11, live_session_id=historical)
    await store.viewers.record_like(
        viewer_id=sim, like_num=99, timestamp_ms=_T0 + 12, live_session_id=historical, simulated=True
    )

    # 第三场完全无数据，也参与回填（各项为 0，礼物无可折算为 null）
    empty = await store.sessions.insert_live_session(started_at_ms=_T0 + 7_200_000)

    items = [_item(active), _item(historical), _item(empty)]
    await attach_feed_counts(_StoreServer(store), items)  # type: ignore[arg-type]

    first, second, third = items
    assert (first.speech_count, first.danmaku_count, first.gift_cny) == (2, 1, 1.0)
    assert (first.visitor_count, first.like_total) == (2, 8)
    assert first.llm_cost == pytest.approx(0.02)
    assert first.llm_total_tokens == 400
    assert (second.speech_count, second.danmaku_count, second.gift_cny) == (0, 0, None)
    assert (second.visitor_count, second.like_total) == (1, 2)
    assert second.llm_cost == pytest.approx(0.5)
    assert second.llm_total_tokens == 900
    assert (third.speech_count, third.danmaku_count, third.gift_cny) == (0, 0, None)
    assert (third.visitor_count, third.like_total) == (0, 0)
    assert third.llm_cost == 0.0
    assert third.llm_total_tokens == 0


async def test_attach_feed_counts_without_repos_keeps_null(store: SQLiteDatabase) -> None:
    """仓储未装配（极简启动）时不动条目，七个字段保持 null。"""
    items: List[SessionItem] = [_item(1)]
    await attach_feed_counts(_BareServer(), items)  # type: ignore[arg-type]
    item = items[0]
    assert item.speech_count is None
    assert item.danmaku_count is None
    assert item.gift_cny is None
    assert item.visitor_count is None
    assert item.like_total is None
    assert item.llm_cost is None
    assert item.llm_total_tokens is None


async def test_attach_feed_counts_with_partial_repos_fills_available_fields(store: SQLiteDatabase) -> None:
    """只装配 llm 仓储时花费照常回填，缺失仓储的字段保持 null（单仓储缺失不互相阻断）。"""
    sid = await store.sessions.insert_live_session(started_at_ms=_T0)
    await store.llm.insert_llm_usage(
        model_name="glm-4.7",
        provider_name="zhipu",
        request_type="chat",
        cost=1.5,
        total_tokens=450,
        live_session_id=sid,
        timestamp_ms=_T0,
    )
    items: List[SessionItem] = [_item(sid)]
    await attach_feed_counts(_LlmOnlyServer(store.llm), items)  # type: ignore[arg-type]
    item = items[0]
    assert item.llm_cost == pytest.approx(1.5)
    assert item.llm_total_tokens == 450
    assert item.speech_count is None
    assert item.visitor_count is None


async def test_attach_feed_counts_with_empty_page_is_noop(store: SQLiteDatabase) -> None:
    """空页不触发任何仓储查询。"""
    await attach_feed_counts(_StoreServer(store), [])  # type: ignore[arg-type]
