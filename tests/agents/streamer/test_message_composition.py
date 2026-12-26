"""对话原生化的消息序列契约：canonical 映射、[system] → 历史 → 本批 → 参考段（尾）、跨窗逐字稳定"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, List
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agents.streamer import canonical
from src.agents.streamer.planner import Planner, PlannerConfig, PlannerEnv
from src.agents.streamer.room_state import RoomState
from src.modules.events.payloads.room import (
    GiftInfo,
    GuardInfo,
    RoomMessagePayload,
    RoomMessageUser,
    SuperChatInfo,
)
from src.modules.llm.payload import Response, ToolCall
from src.modules.tools.models import ToolExecutionResult


@dataclass(frozen=True)
class FakeTurn:
    """live_chat 行的历史视图（同 session_scope.LiveChatTurn 全字段）。"""

    role: str
    content: str
    sender_name: str = ""
    message_type: str = "danmaku"
    message_id: str = ""
    mention: str = ""


def _batch_msg(text: str, mid: str, *, nickname: str = "小明", message_type: str = "danmaku") -> RoomMessagePayload:
    return RoomMessagePayload(
        message_type=message_type,
        user=RoomMessageUser(id="u1", name=nickname),
        content=text,
        message_id=mid,
    )


def _make_planner() -> tuple[Planner, MagicMock, List[List[dict]]]:
    """构造测试 Planner；返回 (planner, llm, captured)——captured 为每次 LLM 调用时的消息快照
    （planner 原地追加消息，必须复制）。"""
    captured: List[List[dict]] = []
    llm = MagicMock()

    async def _generate(
        messages: List[dict], *, tools: Any = None, profile: str = "", on_delta: Any = None
    ) -> Response:
        captured.append([dict(m) for m in messages])
        # 协议约定：本轮不开口时返回空响应，不写纯文本代替 streamer_reply
        return Response(success=True, content="")

    llm.generate = AsyncMock(side_effect=_generate)
    prompt = MagicMock()
    prompt.render = MagicMock(return_value="SYSTEM")
    registry = MagicMock()
    registry.list_tools = MagicMock(return_value=[])

    planner = Planner(
        config=PlannerConfig(planner_max_steps=2),
        llm_service=llm,
        prompt_service=prompt,
        room_state=RoomState(),
        tool_registry=registry,
        context_enabled=True,
        env=PlannerEnv(reply_provider_factory=lambda: MagicMock()),
    )
    return planner, llm, captured


# canonical 映射


def test_canonical_mapping() -> None:
    """批与历史同形；类型前缀按登记表渲染；assistant 行带 [直播间] 标注、不加 id；文本视图主播行加前缀。"""
    batch_msg = canonical.batch_item_to_message(_batch_msg("来个落地水", "m9", nickname="小明"))
    history_msg = canonical.turn_to_message(
        FakeTurn(role="user", content="来个落地水", sender_name="小明", message_id="m9")
    )
    assert batch_msg == history_msg == {"role": "user", "content": "小明: 来个落地水 [id:m9]"}

    gift = canonical.batch_item_to_message(_batch_msg("送出 小花花 x1", "m2", nickname="小红", message_type="gift"))
    assert gift == {"role": "user", "content": "[礼物] 小红: 送出 小花花 x1 [id:m2]"}
    speak = canonical.turn_to_message(
        FakeTurn(role="assistant", content="晚上好", message_type="speak", message_id="m3")
    )
    assert speak == {"role": "assistant", "content": "[直播间] 晚上好"}
    assert canonical.to_text_view([history_msg, speak]) == "小明: 来个落地水 [id:m9]\n主播: [直播间] 晚上好"


@pytest.mark.parametrize(
    ("msg", "expected_content"),
    [
        # B 站付费礼物（content 为空串）：渲染为简洁中文礼物名 × 数量与金额，绝不回退 RoomMessagePayload repr
        (
            RoomMessagePayload(
                message_type="gift",
                message_id="g1",
                user=RoomMessageUser(id="viewer_a", name="观众甲"),
                content="",
                gift=GiftInfo(name="小星星", count=2, total_price=2000, currency="bilibili_gold_coin"),
            ),
            "[礼物] 观众甲: 送出 小星星 ×2（¥2） [id:g1]",
        ),
        # 免费银瓜子礼物：不附人民币金额
        (
            RoomMessagePayload(
                message_type="gift",
                message_id="g2",
                user=RoomMessageUser(id="viewer_a", name="观众甲"),
                content="",
                gift=GiftInfo(name="辣条", count=5, total_price=500, currency="bilibili_silver_coin"),
            ),
            "[礼物] 观众甲: 送出 辣条 ×5 [id:g2]",
        ),
        # 礼物子结构缺失：干净兜底文案
        (
            RoomMessagePayload(
                message_type="gift",
                message_id="g3",
                user=RoomMessageUser(id="viewer_a", name="观众甲"),
                content="",
                gift=None,
            ),
            "[礼物] 观众甲: 送出了一份礼物 [id:g3]",
        ),
        # 醒目留言空正文 + 金额：渲染金额兜底
        (
            RoomMessagePayload(
                message_type="super_chat",
                message_id="sc1",
                user=RoomMessageUser(id="viewer_a", name="观众甲"),
                content="",
                sc=SuperChatInfo(total_price=50000, currency="bilibili_gold_coin"),
            ),
            "[醒目留言] 观众甲: 发送了醒目留言（¥50） [id:sc1]",
        ),
        # 醒目留言带正文 + 金额：正文后附金额
        (
            RoomMessagePayload(
                message_type="super_chat",
                message_id="sc2",
                user=RoomMessageUser(id="viewer_a", name="观众甲"),
                content="主播加油呀",
                sc=SuperChatInfo(total_price=30000, currency="bilibili_gold_coin"),
            ),
            "[醒目留言] 观众甲: 主播加油呀（¥30） [id:sc2]",
        ),
        # 上舰（content 为空串）：按等级与周期格式化
        (
            RoomMessagePayload(
                message_type="guard",
                message_id="gd1",
                user=RoomMessageUser(id="viewer_a", name="观众甲"),
                content="",
                guard=GuardInfo(guard_level=3, guard_num=1, guard_unit="月", total_price=138000),
            ),
            "[上舰] 观众甲: 开通了 1月舰长 [id:gd1]",
        ),
        # 上舰子结构缺失：干净兜底文案
        (
            RoomMessagePayload(
                message_type="guard",
                message_id="gd2",
                user=RoomMessageUser(id="viewer_a", name="观众甲"),
                content="",
                guard=None,
            ),
            "[上舰] 观众甲: 开通了大航海 [id:gd2]",
        ),
        # 进房（content 为空串）：简洁中文文案
        (
            RoomMessagePayload(
                message_type="enter",
                message_id="e1",
                user=RoomMessageUser(id="viewer_a", name="观众甲"),
                content="",
            ),
            "[入场] 观众甲: 进入直播间 [id:e1]",
        ),
        # 空弹幕：不回退 str(msg) 裸对象串
        (
            RoomMessagePayload(
                message_type="danmaku",
                message_id="d1",
                user=RoomMessageUser(id="viewer_a", name="观众甲"),
                content="",
            ),
            "观众甲:  [id:d1]",
        ),
    ],
)
def test_batch_item_to_message_formats_structured_payloads_without_repr_fallback(
    msg: RoomMessagePayload,
    expected_content: str,
) -> None:
    """礼物/SC/上舰/进房等结构化消息在 content 为空时渲染简洁中文，绝不泄露 RoomMessagePayload repr。"""
    rendered = canonical.batch_item_to_message(msg)
    assert rendered == {"role": "user", "content": expected_content}
    assert "RoomMessagePayload" not in rendered["content"]


# 提及标注：规划器行尾挂 [提及…]（采集器判定的点名事实，提示词判据锚它），回复器剥掉


def test_mention_annotation_renders_at_decision_line_end() -> None:
    """游戏聊天行带 mention 时，规划器行尾（消息号之后）拼 [提及…]；无消息号时同样挂行尾。"""
    with_id = canonical.turn_to_message(
        FakeTurn(
            role="user",
            content="[21:28 minecraft] 玩家 ChangingSelf：麦麦，你现在准备做啥",
            message_type="game",
            message_id="g1",
            mention="麦麦",
        )
    )
    assert with_id == {
        "role": "user",
        "content": "[21:28 minecraft] 玩家 ChangingSelf：麦麦，你现在准备做啥 [id:g1] [提及麦麦]",
    }
    without_id = canonical.turn_to_message(
        FakeTurn(role="user", content="[21:29 minecraft] 玩家 Steve：麦麦来看看", message_type="game", mention="麦麦")
    )
    assert without_id == {"role": "user", "content": "[21:29 minecraft] 玩家 Steve：麦麦来看看 [提及麦麦]"}


def test_no_mention_keeps_decision_line_byte_identical() -> None:
    """没有 mention 的行渲染逐字节与原先一致：行尾只有消息号，不多空格、不挂空标注。"""
    line = canonical.turn_to_message(
        FakeTurn(
            role="user",
            content="[21:28 minecraft] 玩家 Alex：上大分",
            message_type="game",
            message_id="g2",
        )
    )
    assert line == {"role": "user", "content": "[21:28 minecraft] 玩家 Alex：上大分 [id:g2]"}
    assert "[提及" not in line["content"]


# 消息构成


async def test_message_composition_roles_and_order() -> None:
    """[system] → 历史（user/assistant）→ 本批（user）→ 参考段（user，序列尾）。

    自然终止时循环会先追加本轮 assistant 再返回——参考段取"最后一条 user 消息"。
    """
    planner, llm, captured = _make_planner()
    history = [
        FakeTurn(role="user", content="大家好呀", sender_name="小明", message_id="m1"),
        FakeTurn(role="assistant", content="晚上好", sender_name="主播", message_type="speak", message_id="m2"),
    ]

    await planner.plan([_batch_msg("主播好", "m9")], history=history, rundown_text="## 开场\n闲聊")

    messages = captured[0]
    assert messages[0]["role"] == "system"
    assert [m["role"] for m in messages[1:4]] == ["user", "assistant", "user"]
    ref = next(m for m in reversed(messages) if m["role"] == "user")
    assert "## 环节描述" in ref["content"]  # 参考段在尾，且只含元数据段（无直播流）


async def test_react_messages_appended_after_reference() -> None:
    """ReAct 循环的 assistant/tool 消息追加在参考段之后（append-only，不插中间）。"""
    # 快照捕获：planner 原地追加消息，必须复制每次调用时的列表
    captured: List[List[dict]] = []
    responses = [
        Response(success=True, content="", tool_calls=[ToolCall(id="c1", name="tool_x", arguments={})]),
        Response(success=True, content=""),
    ]

    async def _generate(messages, tools=None, profile="", on_delta=None):  # type: ignore[no-untyped-def]
        captured.append([dict(m) for m in messages])
        return responses.pop(0)

    llm = MagicMock()
    llm.generate = AsyncMock(side_effect=_generate)
    prompt = MagicMock()
    prompt.render = MagicMock(return_value="SYSTEM")
    registry = MagicMock()
    registry.list_tools = MagicMock(
        return_value=[MagicMock(full_name="x_tool", description="x", parameters_schema=None, provider="x")]
    )
    registry.invoke = AsyncMock(
        return_value=ToolExecutionResult(tool_name="x_tool", success=True, structured_content={"ok": True})
    )
    planner = Planner(
        config=PlannerConfig(planner_max_steps=3),
        llm_service=llm,
        prompt_service=prompt,
        room_state=RoomState(),
        tool_registry=registry,
        env=PlannerEnv(reply_provider_factory=lambda: MagicMock()),
    )

    await planner.plan(
        [_batch_msg("hi", "m1")], history=[FakeTurn(role="user", content="大家好", sender_name="小明", message_id="m0")]
    )

    first, second = captured[0], captured[1]
    ref_content = first[-1]["content"]
    # 第二轮 = 第一轮前缀逐字保留 + 循环追加（assistant/tool 在参考段之后，参考段不重复出现）
    assert second[: len(first)] == first
    assert second[len(first)]["role"] == "assistant"
    assert second[len(first) + 1]["role"] == "tool"
    assert sum(1 for m in second if m.get("content") == ref_content) == 1


async def test_dedup_text_fallback_without_message_id() -> None:
    """message_id 为空的行靠文本兜底去重：历史尾部同文行剔除，弹幕只注入一次。

    落库副本可能缺 message_id（采集器对空平台 ID 落空串）——此时按 message_id
    匹配不中，须退回原始文本匹配，否则该弹幕在历史尾部与本批各出现一次。
    """
    planner, llm, captured = _make_planner()
    # 尾部两条与批同源：一条有 id（id 匹配剔除），一条无 id（文本兜底剔除）
    history = [
        FakeTurn(role="user", content="大家好", sender_name="小明", message_id="m1"),
        FakeTurn(role="user", content="来个落地水", sender_name="小明", message_id="m2"),
        FakeTurn(role="user", content="上大分", sender_name="小明", message_id=""),
    ]
    batch = [_batch_msg("来个落地水", "m2"), _batch_msg("上大分", "")]

    await planner.plan(batch, history=history)

    user_contents = [m["content"] for m in captured[0] if m["role"] == "user" and "## " not in m["content"]]
    # 历史只留 m1 一条；本批两条各出现一次（无重复）
    assert user_contents == ["小明: 大家好 [id:m1]", "小明: 来个落地水 [id:m2]", "小明: 上大分"]


# 跨窗逐字稳定（缓存硬要求）


async def test_cross_window_byte_stability() -> None:
    """相邻两窗：旧消息（历史 + 上一窗本批）在新窗中逐字一致，只追加不重排。"""
    planner, llm, captured = _make_planner()
    batch_w1 = [_batch_msg("第一句", "m2"), _batch_msg("第二句", "m3")]
    history_w1: List[FakeTurn] = [FakeTurn(role="user", content="大家好", sender_name="小明", message_id="m1")]

    # 窗 1：批 [m2, m3]
    await planner.plan(batch_w1, history=history_w1)
    window1 = captured[0]

    # 窗 2：窗 1 的批已落库成为历史，新批 [m4]
    history_w2 = history_w1 + [
        FakeTurn(role="user", content="第一句", sender_name="小明", message_id="m2"),
        FakeTurn(role="user", content="第二句", sender_name="小明", message_id="m3"),
    ]
    await planner.plan([_batch_msg("第三句", "m4")], history=history_w2)
    window2 = captured[1]

    # 旧消息的期望形态（canonical 唯一映射的产物，与窗口无关）
    old_msgs = [
        canonical.turn_to_message(history_w1[0]),
        canonical.batch_item_to_message(batch_w1[0]),
        canonical.batch_item_to_message(batch_w1[1]),
    ]
    # 两窗中旧消息段逐字节一致（跨窗稳定），且其后才出现各自的新内容
    assert window1[1 : 1 + len(old_msgs)] == old_msgs
    assert window2[1 : 1 + len(old_msgs)] == old_msgs
    assert window2[1 + len(old_msgs)]["content"] == "小明: 第三句 [id:m4]"
