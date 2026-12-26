"""单场明细行打平（回看时间线与内容检索的数据来源）。

把 live_chat + gifts + super_chats 三张明细表拉平为带 kind 的条目流：
消息行带 message_id / reply_to_message_id 关联键；``before_timestamp_ms``
游标只保留严格早于该时刻的行（回看"加载更早"翻页），``after_timestamp_ms``
只保留严格晚于该时刻的行（范围查询下界），三张明细表各取游标内最近
``limit`` 行后合并截断。

内容检索（``search_session_details``）走同一套映射，只是取行方式换成按
关键词匹配——两条入口产出同形条目，回看与检索共用一套渲染。
"""

from __future__ import annotations

from typing import List, Optional

from src.modules.storage.models.chat import GiftRecord, LiveChatMessage, SuperChatRecord
from src.modules.storage.repos import ChatRepo
from src.modules.types.currency import to_cny


def _chat_items(rows: List[LiveChatMessage]) -> List[dict]:
    """live_chat 行 → 明细条目（主播发言行 / 观众消息行）。"""
    items: List[dict] = []
    for row in rows:
        ts = row.timestamp_ms
        if row.sender_role == "assistant":
            items.append(
                {
                    "kind": "speech",
                    "ts_ms": ts,
                    "text": row.content,
                    "reply_to_message_id": row.reply_to_message_id,
                    "simulated": False,
                }
            )
        else:
            items.append(
                {
                    "kind": row.message_type,
                    "ts_ms": ts,
                    "user_name": row.sender_name or "",
                    "user_id": row.sender_id or "",
                    "content": row.content,
                    "message_id": row.message_id,
                    # 观众行的归档键：装配层按它关联 viewers.avatar_url（诊断流被清理时的兜底头像来源）
                    "viewer_id": row.viewer_id,
                    "simulated": bool(row.simulated),
                }
            )
    return items


def _gift_items(rows: List[GiftRecord]) -> List[dict]:
    """礼物明细行 → 明细条目。"""
    return [
        {
            "kind": "gift_row",
            "ts_ms": row.timestamp_ms,
            "user_name": row.user_name,
            "user_id": row.user_id,
            "viewer_id": row.viewer_id,
            "gift_name": row.gift_name,
            "gift_count": row.quantity,
            "total_price": row.total_price or 0,
            "simulated": bool(row.simulated),
        }
        for row in rows
    ]


def _super_chat_items(rows: List[SuperChatRecord]) -> List[dict]:
    """SC 明细行 → 明细条目。"""
    return [
        {
            "kind": "super_chat_row",
            "ts_ms": row.timestamp_ms,
            "user_name": row.user_name,
            "user_id": row.user_id,
            "viewer_id": row.viewer_id,
            "content": row.message,
            "amount": to_cny(row.total_price or 0, row.currency or "") or 0.0,
            "simulated": bool(row.simulated),
        }
        for row in rows
    ]


async def list_session_details(
    chat_repo: ChatRepo,
    live_session_id: int,
    *,
    limit: int = 300,
    before_timestamp_ms: Optional[int] = None,
    after_timestamp_ms: Optional[int] = None,
) -> List[dict]:
    """单场明细行（live_chat + gifts + super_chats 合并，时间正序）。

    ``after_timestamp_ms`` 只保留严格晚于该时刻的行（范围查询下界，选段
    补窗用）；范围超限时各表取靠窗口侧（新）的 ``limit`` 行。
    """
    chat_rows = await chat_repo.list_recent_live_chat(
        live_session_id=live_session_id,
        limit=limit,
        before_timestamp_ms=before_timestamp_ms,
        after_timestamp_ms=after_timestamp_ms,
    )
    gift_rows = await chat_repo.list_session_gifts(
        live_session_id=live_session_id,
        limit=limit,
        before_timestamp_ms=before_timestamp_ms,
        after_timestamp_ms=after_timestamp_ms,
    )
    sc_rows = await chat_repo.list_session_super_chats(
        live_session_id=live_session_id,
        limit=limit,
        before_timestamp_ms=before_timestamp_ms,
        after_timestamp_ms=after_timestamp_ms,
    )
    items = _chat_items(chat_rows) + _gift_items(gift_rows) + _super_chat_items(sc_rows)
    items.sort(key=lambda item: item["ts_ms"])
    return items[-limit:]


async def search_session_details(
    chat_repo: ChatRepo,
    live_session_id: int,
    *,
    keyword: str,
    limit: int = 200,
) -> List[dict]:
    """单场内容检索：明细行按关键词匹配（弹幕与发言正文、SC 正文、礼物名、发送者昵称）。

    输出与 ``list_session_details`` 同形，按时间正序、保留最近 ``limit`` 条。
    """
    chat_rows = await chat_repo.search_session_live_chat(
        live_session_id=live_session_id,
        keyword=keyword,
        limit=limit,
    )
    gift_rows = await chat_repo.search_session_gifts(
        live_session_id=live_session_id,
        keyword=keyword,
        limit=limit,
    )
    sc_rows = await chat_repo.search_session_super_chats(
        live_session_id=live_session_id,
        keyword=keyword,
        limit=limit,
    )
    items = _chat_items(chat_rows) + _gift_items(gift_rows) + _super_chat_items(sc_rows)
    items.sort(key=lambda item: item["ts_ms"])
    return items[-limit:]


__all__ = ["list_session_details", "search_session_details"]
