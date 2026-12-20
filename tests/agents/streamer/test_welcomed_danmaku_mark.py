"""本场已欢迎标注：已欢迎过的观众再发弹幕，其弹幕行带「[本场已欢迎过]」标注。

覆盖：命中已欢迎名单（带标注）/ 未命中（不带）/ 非弹幕类型（不带）/
非规划器通路 mark_paid=False（不带，如委派来源原话与回复器聊天记录）。
判定经 room_state.is_welcomed 公有只读查询。
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

from src.agents.streamer.canonical import WELCOMED_NOTE, batch_item_to_message
from src.agents.streamer.planner import Planner
from src.agents.streamer.room_state import RoomState


def _payload(text: str = "主播好", message_type: str = "danmaku", user_id: str = "u1", name: str = "观众甲") -> Any:
    msg = MagicMock()
    msg.content, msg.message_id, msg.message_type, msg.platform = text, "m1", message_type, "bilibili"
    msg.user.name, msg.user.id = name, user_id
    return msg


def _make_planner() -> Planner:
    """最小 Planner 实例：真 RoomState + 其余依赖占位（只测对话行渲染，不跑决策）。"""
    return Planner(
        config=None,
        llm_service=MagicMock(),
        prompt_service=MagicMock(),
        room_state=RoomState(),
        tool_registry=MagicMock(),
    )


def test_welcomed_sender_danmaku_row_is_marked() -> None:
    """本场已欢迎过的观众再发弹幕：弹幕行昵称后带「[本场已欢迎过]」。"""
    planner = _make_planner()
    planner._room_state.mark_welcomed(user_id="u1", user_name="观众甲")

    messages = planner._build_dialogue_messages([_payload()], [], mark_paid=True)

    assert WELCOMED_NOTE in messages[0]["content"]
    assert f"观众甲{WELCOMED_NOTE}: 主播好" == messages[0]["content"].split(" [id:")[0]


def test_unwelcomed_sender_danmaku_row_is_not_marked() -> None:
    """未进已欢迎名单的观众：弹幕行不带标注。"""
    planner = _make_planner()

    messages = planner._build_dialogue_messages([_payload()], [], mark_paid=True)

    assert WELCOMED_NOTE not in messages[0]["content"]


def test_non_danmaku_batch_item_is_not_marked() -> None:
    """进房等结构化消息走各自通道：已欢迎观众的非弹幕批成员不加标注。"""
    planner = _make_planner()
    planner._room_state.mark_welcomed(user_id="u1", user_name="观众甲")

    messages = planner._build_dialogue_messages([_payload(message_type="enter")], [], mark_paid=True)

    assert WELCOMED_NOTE not in messages[0]["content"]


def test_non_planner_channel_is_not_marked() -> None:
    """委派来源原话等 mark_paid=False 通路：即使观众已欢迎也不带标注。"""
    planner = _make_planner()
    planner._room_state.mark_welcomed(user_id="u1", user_name="观众甲")

    messages = planner._build_dialogue_messages([_payload()], [])

    assert WELCOMED_NOTE not in messages[0]["content"]


def test_canonical_marks_only_when_flagged() -> None:
    """canonical 映射本身：welcomed=True 才带标注，缺省（回复器/文本视图通路）不带。"""
    msg = _payload()
    assert WELCOMED_NOTE in batch_item_to_message(msg, welcomed=True)["content"]
    assert WELCOMED_NOTE not in batch_item_to_message(msg)["content"]
