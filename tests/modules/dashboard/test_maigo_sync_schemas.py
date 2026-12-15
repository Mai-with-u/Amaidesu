"""同步内容端点 JSON 契约测试：typed entry 经响应模型序列化后对外形状保持不变。

SyncedContentReader 的条目改为 typed model 后，这里逐端点校验 ``model_dump()``
的字段全集与缺省值填充——前端依赖的 JSON 键不增不减、缺失占位仍按旧口径填充。
"""

from __future__ import annotations

from src.modules.dashboard.schemas.maigo_sync import (
    MaigoL0RecordsResponse,
    MaigoL0SessionsResponse,
    MaigoL2Response,
    MaigoPushedL1Response,
)
from src.modules.maigo_sync.synced_content import (
    MaigoL0SessionItem,
    MaigoL2InteractionItem,
    MaigoL2SocialFactItem,
    MaigoPushedL1Item,
    MaigoWorldRecordItem,
)


def test_pushed_l1_response_serializes_full_contract_with_defaults() -> None:
    """L1 清单：缺失占位条目序列化时非占位字段按缺省值补齐（promise_action=null 等）。"""
    entry = MaigoPushedL1Item(
        idempotency_key="backfill-amaidesu-archive-7",
        source="archive_line",
        kind="milestone",
        occurred_at_ms=1000,
        summary="在海边建成高炉仓库",
        verbatim="高炉亮了",
        save_id="s1",
        live_session_id=3,
        highlight=True,
    )
    payload = MaigoPushedL1Response(items=[entry], total=1).model_dump()
    assert payload == {
        "available": True,
        "total": 1,
        "items": [
            {
                "idempotency_key": "backfill-amaidesu-archive-7",
                "source": "archive_line",
                "kind": "milestone",
                "occurred_at_ms": 1000,
                "summary": "在海边建成高炉仓库",
                "verbatim": "高炉亮了",
                "save_id": "s1",
                "live_session_id": 3,
                "highlight": True,
                "promise_action": None,
                "missing": False,
            }
        ],
    }


def test_missing_placeholders_serialize_as_legacy_shapes() -> None:
    """三类缺失占位（L1 行 / L0 场次 / 世界记录 / 社交事实）的序列化形状。"""
    l1 = MaigoPushedL1Item.missing_placeholder(
        key="backfill-amaidesu-summary-8888", kind="milestone", source="timeline_summary"
    )
    assert l1.model_dump() == {
        "idempotency_key": "backfill-amaidesu-summary-8888",
        "source": "timeline_summary",
        "kind": "milestone",
        "occurred_at_ms": 0,
        "summary": "本地记录已不在，无法展示推送时的原文",
        "verbatim": "",
        "save_id": None,
        "live_session_id": None,
        "highlight": False,
        "promise_action": None,
        "missing": True,
    }

    session = MaigoL0SessionItem.missing_placeholder(424242)
    session.record_count = 0
    assert session.model_dump() == {
        "id": 424242,
        "title": "场次 424242（本地记录已不在）",
        "platform": "",
        "started_at_ms": 0,
        "ended_at_ms": None,
        "record_count": 0,
    }

    world = MaigoWorldRecordItem.missing_placeholder("creature", "minecraft", "uuid:cat-9", 1795000600000)
    assert world.model_dump() == {
        "idempotency_key": "backfill-creature:minecraft:uuid:cat-9:1795000600000",
        "record_type": "creature",
        "occurred_at_ms": 1795000600000,
        "title": "同伴名册（已更新）",
        "content": "本地记录已不在，无法展示推送时的原文",
        "save_id": None,
        "metadata": {"game": "minecraft"},
        "missing": True,
    }

    fact = MaigoL2SocialFactItem.missing_placeholder(55)
    assert fact.model_dump() == {
        "fact_id": 55,
        "game": "",
        "save_id": None,
        "save_name": "",
        "kind": "",
        "text": "本地记录已不在，无法展示推送时的原文",
        "quote": "",
        "status": "",
        "occurred_at_ms": 0,
        "missing": True,
    }


def test_l0_and_l2_responses_serialize_full_contract_with_defaults() -> None:
    """L0 场次/明细头与 L2 三桶：typed entry 直接进响应模型，字段全集与缺省值固定。"""
    sessions_payload = MaigoL0SessionsResponse(
        items=[MaigoL0SessionItem(id=7, title="主线建家", started_at_ms=1000)], total=1
    ).model_dump()
    assert sessions_payload == {
        "available": True,
        "items": [
            {
                "id": 7,
                "title": "主线建家",
                "platform": "",
                "started_at_ms": 1000,
                "ended_at_ms": None,
                "record_count": 0,
            }
        ],
        "total": 1,
    }

    records_payload = MaigoL0RecordsResponse(
        session=MaigoL0SessionItem(id=7, title="主线建家"), records=[], total=0
    ).model_dump()
    assert records_payload == {
        "available": True,
        "in_backfill": True,
        "session": {
            "id": 7,
            "title": "主线建家",
            "platform": "",
            "started_at_ms": 0,
            "ended_at_ms": None,
            "record_count": 0,
        },
        "records": [],
        "total": 0,
    }

    l2_payload = MaigoL2Response(
        interactions=[
            MaigoL2InteractionItem(interaction_id=1, live_session_id=7, player_name="好友甲", fact_text="送面包")
        ],
        interactions_total=1,
        social_facts=[MaigoL2SocialFactItem(fact_id=2, text="好友甲负责照看海岸农场")],
        social_facts_total=1,
        world=[MaigoWorldRecordItem(record_type="creature", title="同伴名册：小花")],
        world_total=1,
    ).model_dump()
    assert l2_payload == {
        "available": True,
        "interactions": [
            {
                "interaction_id": 1,
                "live_session_id": 7,
                "player_name": "好友甲",
                "game": "",
                "kind": "",
                "fact_text": "送面包",
                "occurred_at_ms": 0,
                "save_id": None,
                "missing": False,
            }
        ],
        "interactions_total": 1,
        "social_facts": [
            {
                "fact_id": 2,
                "game": "",
                "save_id": None,
                "save_name": "",
                "kind": "",
                "text": "好友甲负责照看海岸农场",
                "quote": "",
                "status": "",
                "occurred_at_ms": 0,
                "missing": False,
            }
        ],
        "social_facts_total": 1,
        "world": [
            {
                "idempotency_key": "",
                "record_type": "creature",
                "occurred_at_ms": 0,
                "title": "同伴名册：小花",
                "content": "",
                "save_id": None,
                "metadata": {},
                "missing": False,
            }
        ],
        "world_total": 1,
    }
