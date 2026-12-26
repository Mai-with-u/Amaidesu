"""本场已欢迎标注：已欢迎过的观众的弹幕行与进房行带「[本场已欢迎过]」标注。

覆盖：弹幕行命中名单（带标注）/ 未命中（不带）/ 礼物等致谢类结构化消息（不带）/
非规划器通路 mark_paid=False（不带，如委派来源原话与回复器聊天记录）/
历史进房行命中名单（带标注）与未命中（不带）。
进房行本身是欢迎素材：进房欢迎出口的注入通道（活跃度行进房段）已把已欢迎者
滤掉，进房行不带标注会让规划器隔几十秒把历史进房当首轮迎新（场106 双迎形态）。
判定经 room_state.is_welcomed 公有只读查询。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from src.agents.streamer.canonical import WELCOMED_NOTE, batch_item_to_message, turn_to_message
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


def test_welcomed_sender_enter_row_is_marked() -> None:
    """已欢迎观众的进房行带标注：进房行是欢迎素材本体，不再当首次进房迎新（场106 双迎形态）。"""
    planner = _make_planner()
    planner._room_state.mark_welcomed(user_id="u1", user_name="观众甲")

    messages = planner._build_dialogue_messages([_payload(message_type="enter")], [], mark_paid=True)

    assert f"[入场] 观众甲{WELCOMED_NOTE}" in messages[0]["content"]


def test_unwelcomed_sender_enter_row_is_not_marked() -> None:
    """未欢迎观众的进房行不带标注：首次进房照常作为迎新素材。"""
    planner = _make_planner()

    messages = planner._build_dialogue_messages([_payload(message_type="enter")], [], mark_paid=True)

    assert WELCOMED_NOTE not in messages[0]["content"]


def test_thanked_structured_rows_are_not_marked() -> None:
    """礼物/上舰/醒目留言走致谢链路：即使观众已欢迎也不带标注。"""
    planner = _make_planner()
    planner._room_state.mark_welcomed(user_id="u1", user_name="观众甲")

    messages = planner._build_dialogue_messages(
        [_payload(message_type="gift"), _payload(message_type="guard"), _payload(message_type="super_chat")],
        [],
        mark_paid=True,
    )

    assert all(WELCOMED_NOTE not in message["content"] for message in messages)


def test_non_planner_channel_is_not_marked() -> None:
    """委派来源原话等 mark_paid=False 通路：即使观众已欢迎也不带标注。"""
    planner = _make_planner()
    planner._room_state.mark_welcomed(user_id="u1", user_name="观众甲")

    messages = planner._build_dialogue_messages([_payload()], [])

    assert WELCOMED_NOTE not in messages[0]["content"]


def test_history_enter_row_of_welcomed_viewer_is_marked() -> None:
    """历史进房行：已欢迎观众的进房行带标注，规划器不再把几十秒前的进房当首轮迎新。"""
    planner = _make_planner()
    planner._room_state.mark_welcomed(user_id="u1", user_name="观众甲")
    turn = SimpleNamespace(
        role="user",
        content="进入直播间",
        sender_name="观众甲",
        message_type="enter",
        message_id="m_enter",
    )

    messages = planner._build_dialogue_messages([], [turn], mark_paid=True)

    assert f"[入场] 观众甲{WELCOMED_NOTE}" in messages[0]["content"]


def test_history_rows_of_unwelcomed_viewer_or_danmaku_are_not_marked() -> None:
    """历史行不带标注的形态：未欢迎观众的进房行，与已欢迎观众的普通弹幕历史行。"""
    planner = _make_planner()
    planner._room_state.mark_welcomed(user_id="u1", user_name="观众甲")
    enter_turn = SimpleNamespace(
        role="user", content="进入直播间", sender_name="路人乙", message_type="enter", message_id="m_e"
    )
    danmaku_turn = SimpleNamespace(
        role="user", content="主播好", sender_name="观众甲", message_type="danmaku", message_id="m_d"
    )

    messages = planner._build_dialogue_messages([], [enter_turn, danmaku_turn], mark_paid=True)

    assert all(WELCOMED_NOTE not in message["content"] for message in messages)


def test_canonical_marks_only_when_flagged() -> None:
    """canonical 映射本身：批成员与历史 turn 均为 welcomed=True 才带标注，缺省（回复器/文本视图通路）不带。"""
    msg = _payload()
    assert WELCOMED_NOTE in batch_item_to_message(msg, welcomed=True)["content"]
    assert WELCOMED_NOTE not in batch_item_to_message(msg)["content"]
    turn = SimpleNamespace(role="user", content="", sender_name="观众甲", message_type="enter", message_id="m")
    assert WELCOMED_NOTE in turn_to_message(turn, welcomed=True)["content"]
    assert WELCOMED_NOTE not in turn_to_message(turn)["content"]
