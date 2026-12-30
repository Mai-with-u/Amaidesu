"""游戏事件时间线单元测试：标签构造、折叠窗口、事实渲染与观察工具回执。

对照集取自旧提取器（``extract_state_facts``，已随反解析链路退役）的既有测试
夹具，事实块的期望文本与其输出逐字节一致（重构时对照锁定）。行形态与时间线
game 条目一致（``[HH:MM 标签] 正文``）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List

import pytest

from src.agents.streamer import canonical
from src.agents.streamer.game_timeline import GameTimeline, sole_chat_player


def _ts(hour: int, minute: int) -> int:
    """本地当天 HH:MM → 毫秒时刻（note_turn 的钟点标记由此渲染）。"""
    return int(datetime(2026, 1, 1, hour, minute).timestamp() * 1000)


# 对照集：与旧提取器测试夹具同一批事件（乱序进入，事实块保持写入顺序）
_FIXTURES: List[Dict[str, Any]] = [
    {"game": "minecraft", "type": "milestone", "msg": "采集完成：8 个橡木原木进了背包", "ts": _ts(20, 1)},
    {"game": "minecraft", "type": "report", "msg": "本次目标交付：蜂蜜胶已做好并收进背包", "ts": _ts(20, 10)},
    {"game": "minecraft", "type": "attention_required", "msg": "附近有苦力怕在游荡", "ts": _ts(20, 5)},
    {"kind": "died", "game": "minecraft", "summary": "角色倒下了：被苦力怕炸死", "resolved": True, "ts": _ts(20, 7)},
    {"kind": "respawned", "game": "minecraft", "summary": "角色在床边重生", "resolved": False, "ts": _ts(20, 8)},
    {
        "kind": "attacked",
        "game": "minecraft",
        "summary": "身体挨了一阵打：骷髅射了两箭",
        "resolved": False,
        "ts": _ts(20, 3),
    },
]

_RECEIPT: Dict[str, Any] = {
    "body": {"dimension": "minecraft:overworld", "health": 20.0, "food": 18, "held": "铁镐"},
    "inventory": ["橡木原木 ×8", "床 ×1", "铁锭 ×3"],
    "work": {"todo": "做一个蜂蜜胶", "status": "running"},
    "entities": [{"type": "creeper", "distance": 12.0}],
}


def _stage_fixture(timeline: GameTimeline) -> None:
    """把对照集事件按序喂给时间线（只写入，不消费）。"""
    for item in _FIXTURES:
        if "kind" in item:
            timeline.record_encounter(item["game"], item["kind"], item["summary"], item["resolved"], item["ts"])
        else:
            timeline.record_event(item["game"], item["type"], item["msg"], item["ts"])
    timeline.record_chat("minecraft", "玩家 Steve：你们服务器几点天亮", _ts(20, 9))


def test_label_construction() -> None:
    """行标签由时间线统一构造，形态固定；标签不带游戏名（恒定单游戏下每行重复只是噪音）。"""
    assert GameTimeline.game_label("minecraft", "died") == "游戏·died"
    assert GameTimeline.encounter_label("minecraft", "attacked") == "遭遇·attacked"
    assert GameTimeline.delegation_label("minecraft") == "我在游戏里开始做"
    assert GameTimeline.delegation_label("") == "我在游戏里开始做"
    assert GameTimeline.self_chat_label("minecraft") == "我在游戏公屏说"


def test_facts_golden_text() -> None:
    """行为不变量：事实块文本与旧提取器在该夹具上的输出逐字节一致（对照锁定）。

    期望文本为重构时旧 ``extract_state_facts`` 对同一批事件的实际输出：保持写入
    顺序（不按钟点排序），只收状态跃迁条目，钟点标记原样保留。
    """
    timeline = GameTimeline()
    _stage_fixture(timeline)
    expected = "\n".join(
        [
            f"[{_ts_label(_ts(20, 1))} 游戏·milestone] 采集完成：8 个橡木原木进了背包",
            f"[{_ts_label(_ts(20, 10))} 游戏·report] 本次目标交付：蜂蜜胶已做好并收进背包",
            f"[{_ts_label(_ts(20, 7))} 遭遇·died] 角色倒下了：被苦力怕炸死（已结束）",
            f"[{_ts_label(_ts(20, 8))} 遭遇·respawned] 角色在床边重生",
        ]
    )
    assert timeline.drain().facts_text == expected


def _ts_label(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000).strftime("%H:%M")


def test_urgent_event_lines_recognized_in_rendered_form() -> None:
    """已渲染行里认得出突发遭遇与急事上报（两段式标签）；进展、聊天行与委派行不算。"""
    lines = (
        f"[{_ts_label(_ts(20, 1))} 遭遇·died] 角色倒下了",
        f"[{_ts_label(_ts(20, 2))} 遭遇·attacked] 被僵尸打了",
        f"[{_ts_label(_ts(20, 3))} 游戏·report] 迷宫尽头有两个门：左或右？",
        f"[{_ts_label(_ts(20, 4))} 游戏·milestone] 采集完成：8 个橡木原木进了背包",
        f"[{_ts_label(_ts(20, 5))} minecraft] 玩家 Alex：来切磋",
        f"[{_ts_label(_ts(20, 6))} 我在游戏里开始做] 做一个蜂蜜胶",
    )
    assert GameTimeline.has_urgent_events(lines) is True
    assert GameTimeline.has_urgent_events(lines[3:]) is False


def test_facts_select_state_lines_and_skip_noise() -> None:
    """事实块只收状态跃迁条目：交付/死亡/重生/关键词行进块；挨打、游荡、聊天行跳过。"""
    timeline = GameTimeline()
    _stage_fixture(timeline)
    batch = timeline.drain()
    lines = batch.facts_text.splitlines()
    assert any("交付：蜂蜜胶已做好" in line for line in lines)
    assert any("角色倒下了" in line and "（已结束）" in line for line in lines)
    assert any("重生" in line for line in lines)
    assert any("采集完成" in line for line in lines)
    assert not any("挨了一阵打" in line for line in lines)
    assert not any("苦力怕在游荡" in line for line in lines)
    assert not any("几点天亮" in line for line in lines)
    assert any(line.startswith("[20:10") for line in lines)


def test_no_state_events_yields_empty_facts() -> None:
    """无状态事件：只有非状态条目时事实块为空串（调用方整段省略）。"""
    timeline = GameTimeline()
    timeline.record_event("minecraft", "attention_required", "附近有苦力怕在游荡", _ts(20, 5))
    timeline.record_encounter("minecraft", "attacked", "身体挨了一阵打", False, _ts(20, 3))
    assert timeline.drain().facts_text == ""


def test_failure_lines_stay_out_of_state_facts() -> None:
    """失败行（正文带"未完成/没有完成"）不因关键词进状态块：失败是事件不是状态快照。

    排除只压关键词路径：种类在册的条目（report 等）正文里带"未完成"仍照常进块。
    """
    timeline = GameTimeline()
    timeline.record_event("minecraft", "milestone", "采集未完成：采集没有完成；要采的那格已经是空的", 1000)
    timeline.record_event("minecraft", "attention_required", "交付未完成：箱子已经满了", 2000)
    timeline.record_event("minecraft", "milestone", "睡觉没有完成：附近没有能睡的床", 3000)
    timeline.record_event("minecraft", "report", "本次目标交付未完成，等主播定夺", 4000)
    batch = timeline.drain()
    assert "采集未完成" not in batch.facts_text
    assert "交付未完成：箱子已经满了" not in batch.facts_text
    assert "睡觉没有完成" not in batch.facts_text
    assert "本次目标交付未完成" in batch.facts_text, "种类在册的条目不受关键词排除影响"


def test_fold_same_summary_within_window() -> None:
    """折叠窗内同摘要连发：并入最近一条只记数（"另 N 次相同"）。"""
    timeline = GameTimeline()
    timeline.record_event("minecraft", "report", "交付 1 号", 1000)
    timeline.record_event("minecraft", "report", "交付 1 号", 2000)
    timeline.record_event("minecraft", "report", "交付 1 号", 3000)
    batch = timeline.drain()
    assert len(batch.events) == 1
    assert "另 2 次相同" in batch.events[0]
    assert batch.facts_text == batch.events[0]


def test_different_summaries_not_folded() -> None:
    """不同摘要不折叠：各成一条。"""
    timeline = GameTimeline()
    timeline.record_event("minecraft", "report", "交付 1 号", 1000)
    timeline.record_event("minecraft", "report", "交付 2 号", 2000)
    assert len(timeline.drain().events) == 2


def test_state_lines_cap_keeps_most_recent() -> None:
    """状态行超上限时只留最近的 8 条。"""
    timeline = GameTimeline()
    for i in range(12):
        timeline.record_event("minecraft", "report", f"交付 {i} 号", _ts(20, i % 60))
    facts = timeline.drain().facts_text
    assert len(facts.splitlines()) == 8
    assert "交付 11 号" in facts and "交付 0 号" not in facts


def test_delegation_turn_not_in_batch() -> None:
    """委派行只构造时间线行（直写时间线用），不进决策回合批次。"""
    timeline = GameTimeline()
    turn = timeline.record_delegation("minecraft", "做一个蜂蜜胶")
    assert "我在游戏里开始做" in turn.content
    assert "做一个蜂蜜胶" in turn.content
    batch = timeline.drain()
    assert batch.events == () and batch.facts_text == ""


def test_throttle_drops_milestone_after_free_count() -> None:
    """同类压制：milestone 前 2 条照常写入，第 3 条起丢弃且返回空串。"""
    timeline = GameTimeline()
    assert timeline.record_event("minecraft", "milestone", "采集完成：8 个橡木原木进了背包", 1000)
    assert timeline.record_event("minecraft", "milestone", "采集完成：4 个圆石进了背包", 2000)
    assert timeline.record_event("minecraft", "milestone", "采集完成：2 个铁矿进了背包", 3000) == ""
    batch = timeline.drain()
    assert len(batch.events) == 2
    assert "铁矿" not in batch.events[0] + batch.events[1]


def test_output_bearing_milestones_have_their_own_quota() -> None:
    """带产出语义的步进行单独额度：纯位移步进的免费条数用完后，"拿到了"这类产出行不被挤出局；
    产出额度自己也封顶，转圈连发几十条产出行同样不会把时间线灌满。"""
    timeline = GameTimeline()
    # 纯位移步进前 2 条免费，第 3 条起丢弃
    assert timeline.record_event("minecraft", "milestone", "第 1 步，走到矿洞口", 1000)
    assert timeline.record_event("minecraft", "milestone", "第 2 步，下到 11 层", 2000)
    assert timeline.record_event("minecraft", "milestone", "第 3 步，沿着矿道往北", 3000) == ""
    # 产出行不占位移步进的水池：单独额度内照常写入
    assert timeline.record_event("minecraft", "milestone", "第 4 步，拿到了 8 个铁矿", 4000)
    # 产出额度（8 条）用完后同样丢弃
    for index in range(5, 12):
        timeline.record_event("minecraft", "milestone", f"第 {index} 步，拿到了 1 个金矿", 4000 + index * 1000)
    assert timeline.record_event("minecraft", "milestone", "第 12 步，拿到了 1 个钻石", 13000) == ""


def test_notable_milestone_never_throttled() -> None:
    """高光里程碑不受同类压制：免费条数用完仍照常写入。"""
    timeline = GameTimeline()
    timeline.record_event("minecraft", "milestone", "采集完成：8 个橡木原木", 1000)
    timeline.record_event("minecraft", "milestone", "采集完成：4 个圆石", 2000)
    assert timeline.record_event("minecraft", "milestone", "开箱发现附魔金苹果", 3000, notable=True)
    assert len(timeline.drain().events) == 3


def test_throttle_exempt_types_not_counted() -> None:
    """压制只及名单内类型：report 连发多条不丢、也不占 milestone 的免费条数。"""
    timeline = GameTimeline()
    for i in range(5):
        assert timeline.record_event("minecraft", "report", f"交付 {i} 号", 1000 + i)
    assert len(timeline.drain().events) == 5


def test_throttle_counts_reset_on_session_boundary() -> None:
    """场次边界清零重计：reset 后同类型重新享有免费条数。"""
    timeline = GameTimeline()
    timeline.record_event("minecraft", "milestone", "采集完成：8 个橡木原木", 1000)
    timeline.record_event("minecraft", "milestone", "采集完成：4 个圆石", 2000)
    assert timeline.record_event("minecraft", "milestone", "采集完成：2 个铁矿", 3000) == ""
    timeline.reset()
    assert timeline.record_event("minecraft", "milestone", "采集完成：6 个煤矿", 4000)
    assert timeline.record_event("minecraft", "milestone", "采集完成：3 个金矿", 5000)
    assert timeline.record_event("minecraft", "milestone", "采集完成：1 个钻石", 6000) == ""


def test_throttle_independent_per_type_and_game() -> None:
    """压制计数按（游戏, 类型）独立：不同类型、不同游戏互不占对方的免费条数（计数键不随标签省游戏名而丢游戏维度）。"""
    timeline = GameTimeline()
    assert timeline.record_event("minecraft", "milestone", "采集完成：8 个橡木原木", 1000)
    assert timeline.record_event("minecraft", "milestone", "采集完成：4 个圆石", 2000)
    assert timeline.record_event("factorio", "milestone", "组装机完工", 3000)
    assert timeline.record_event("minecraft", "milestone", "采集完成：2 个铁矿", 4000) == ""
    assert timeline.record_event("factorio", "milestone", "传送带铺好", 5000)
    batch = timeline.drain()
    assert len(batch.events) == 4
    assert any("铁矿" not in event and "橡木" in event for event in batch.events)
    assert sum("组装机" in event or "传送带" in event for event in batch.events) == 2


def test_fold_still_works_within_free_count() -> None:
    """压制与同摘要折叠共存：免费条数内同摘要连发照旧并入只记数。"""
    timeline = GameTimeline()
    timeline.record_event("minecraft", "milestone", "采集完成：8 个橡木原木进了背包", 1000)
    timeline.record_event("minecraft", "milestone", "采集完成：8 个橡木原木进了背包", 2000)
    batch = timeline.drain()
    assert len(batch.events) == 1
    assert "另 1 次相同" in batch.events[0]


def test_tool_receipt_key_fields_appended() -> None:
    """带工具回执：glance 形态回执的身体/背包/工作要点各成一行；场景列表不进。"""
    facts = GameTimeline.compose_facts("", [("glance", _RECEIPT)])
    assert "[glance回执]" in facts
    assert '身体：dimension="minecraft:overworld"，health=20.0，food=18，held="铁镐"' in facts
    assert "当前背包：橡木原木 ×8、床 ×1、铁锭 ×3" in facts
    assert "手头工作：" in facts and "蜂蜜胶" in facts
    assert "creeper" not in facts


def test_receipt_non_glance_shape_skipped() -> None:
    """非速览形态回执不进块。"""
    assert GameTimeline.compose_facts("", [("streamer_reply", {"ok": True})]) == ""


def test_compose_facts_receipts_follow_event_lines() -> None:
    """完整事实文本 = 事实行在前、回执行在后（与旧提取器的拼接顺序一致）。"""
    timeline = GameTimeline()
    timeline.record_event("minecraft", "report", "交付完成", _ts(20, 10))
    batch = timeline.drain()
    composed = GameTimeline.compose_facts(batch.facts_text, [("glance", _RECEIPT)])
    assert composed.splitlines()[0].startswith("[20:10")
    assert "[glance回执]" in composed.splitlines()[-1]


# ---------------------------------------------------------------------------
# 接线：事实块经批次 facts_text 进参考段与 reply 槽位；空块占位不出现字面变量
# ---------------------------------------------------------------------------


async def _capture_turn_input(state_facts: str) -> str:
    """用固定渲染桩驱动 Replier，返回模板收到的 state_facts 值。"""
    from unittest.mock import MagicMock

    from src.agents.streamer.plan import DecisionPlan
    from src.agents.streamer.replier import Replier
    from tests.helpers import llm_response

    prompt = MagicMock()
    prompt.render = MagicMock(return_value="TURN")
    llm = MagicMock()
    llm.generate = MagicMock()

    async def _generate(*args: Any, **kwargs: Any) -> Any:
        return llm_response(success=True, content="好的")

    llm.generate = _generate
    replier = Replier({}, llm, prompt)
    plan = DecisionPlan(should_reply=True, topic_summary="状态同步")
    await replier.generate(plan, [], state_facts=state_facts)
    return prompt.render.call_args.kwargs["state_facts"]


@pytest.mark.asyncio
async def test_replier_renders_state_facts_or_placeholder() -> None:
    """事实块原样进"当前状态（客观事实）"分节；空块占位为"（无）"。"""
    line = "[20:10 游戏·report] 交付完成"
    assert await _capture_turn_input(line) == line
    assert await _capture_turn_input("") == "（无）"


@pytest.mark.asyncio
async def test_planner_hands_state_facts_to_reply_tool() -> None:
    """批次 facts_text 与回执合成事实块随 reply 交给回复器，调用后槽位清空。"""
    from unittest.mock import AsyncMock, MagicMock

    from src.agents.streamer.planner import Planner, PlannerConfig, PlannerEnv
    from src.agents.streamer.room_state import RoomState
    from src.agents.streamer.tools.reply_tool import ReplyToolProvider
    from src.modules.llm.payload import Response, ToolCall
    from src.modules.tools.models import ToolExecutionResult

    seen: List[str] = []
    replier = MagicMock()

    async def _generate(**kwargs: Any) -> Dict[str, Any]:
        seen.append(kwargs["state_facts"])
        return {"speech": "刚做完一件事", "emotion": {"name": "happy", "intensity": 0.5}, "metadata": {}}

    replier.generate = AsyncMock(side_effect=_generate)
    provider = ReplyToolProvider(replier=replier)
    registry = MagicMock()
    registry.list_tools = MagicMock(return_value=[])

    async def _invoke(invocation: Any) -> ToolExecutionResult:
        if invocation.tool_name == "streamer_reply":
            return await provider.invoke(invocation)
        return ToolExecutionResult(
            tool_name=invocation.tool_name,
            success=True,
            structured_content={"body": {"health": 12.0}},
        )

    registry.invoke = AsyncMock(side_effect=_invoke)
    llm = MagicMock()
    llm.generate = AsyncMock(
        return_value=Response(
            success=True,
            content="",
            tool_calls=[
                ToolCall(id="c1", name="glance", arguments={}),
                ToolCall(id="c2", name="streamer_reply", arguments={"topic_summary": "交付完成", "is_novel": True}),
            ],
        )
    )
    prompt = MagicMock()
    prompt.render = MagicMock(return_value="SYSTEM")
    planner = Planner(
        config=PlannerConfig(planner_max_steps=2),
        llm_service=llm,
        prompt_service=prompt,
        room_state=RoomState(),
        tool_registry=registry,
        env=PlannerEnv(reply_provider_factory=lambda: provider),
    )

    # 批次由时间线真实落出：事实文本随批次携带，planner 不再自己从行提取
    timeline = GameTimeline()
    timeline.record_event("minecraft", "report", "本次目标交付：蜂蜜胶已做好并收进背包", 0)
    batch = timeline.drain()

    outcome = await planner.plan([], proactive=True, game_batch=batch)

    assert outcome.replied is True
    assert len(seen) == 1
    assert "交付：蜂蜜胶已做好并收进背包" in seen[0]
    assert "身体：health=12.0" in seen[0]
    # 事实块随调用单一次性传入：Provider 上不再有跨调用槽位
    assert not hasattr(provider, "_round_state_facts")


def test_addressed_players_are_those_who_spoke_or_did_something_to_her() -> None:
    """本回合找过她的玩家：游戏公屏开口的、冲她做动作的，认得出是谁的才算；按先后去重。"""
    timeline = GameTimeline()
    timeline.record_encounter(
        "minecraft", "player_body_language", "玩家 Steve 看着我蹲起 2 下", True, _ts(20, 1), player="uuid-s"
    )
    timeline.record_chat("minecraft", "玩家 Alex：来切磋", _ts(20, 2), speaker="uuid-a")
    timeline.record_chat("minecraft", "玩家 Server（没有发言人凭据）：重启", _ts(20, 3), speaker="?")
    timeline.record_encounter("minecraft", "attacked", "被僵尸打了 2 下", False, _ts(20, 4))
    timeline.record_chat("minecraft", "玩家 Steve：嗨", _ts(20, 5), speaker="uuid-s")

    batch = timeline.drain()

    assert batch.addressed_players == (("minecraft", "uuid-s"), ("minecraft", "uuid-a"))
    assert batch.chat_speakers == (("minecraft", "uuid-a"), ("minecraft", "?"), ("minecraft", "uuid-s"))


def test_chat_speakers_list_who_spoke_this_batch() -> None:
    """本批游戏公屏是谁说的：按先后去重；系统消息不算，认不出是谁的写 "?"。"""
    timeline = GameTimeline()
    timeline.record_chat("minecraft", "玩家 Alex：来切磋", _ts(20, 1), speaker="uuid-a")
    timeline.record_chat("minecraft", "系统消息：Steve 加入了游戏", _ts(20, 2))
    timeline.record_chat("minecraft", "玩家 Alex：快点", _ts(20, 3), speaker="uuid-a")
    timeline.record_chat("minecraft", "玩家 Server（没有发言人凭据）：重启", _ts(20, 4), speaker="?")

    batch = timeline.drain()

    assert batch.chat_speakers == (("minecraft", "uuid-a"), ("minecraft", "?"))
    assert timeline.drain().chat_speakers == (), "落时间线后清空，下一窗只看新来的"


def test_chat_mention_mark_reaches_decision_view_only() -> None:
    """提及标注挂在规划器看的事件行尾；交给回复器的原话与玩家条目不带标注。"""
    timeline = GameTimeline()
    timeline.record_chat(
        "minecraft", "玩家 Alex：麦麦来看看我", _ts(20, 1), speaker="uuid-a", who="Alex", mention="麦麦"
    )
    timeline.record_chat("minecraft", "玩家 Steve：这谁挖的坑", _ts(20, 2), speaker="uuid-s", who="Steve")

    batch = timeline.drain()

    assert batch.events[0].endswith("麦麦来看看我 [提及麦麦]")
    assert "[提及" not in batch.events[1]
    assert batch.fresh_chat == (
        "[20:01 minecraft] 玩家 Alex：麦麦来看看我",
        "[20:02 minecraft] 玩家 Steve：这谁挖的坑",
    ), "原话不带标注"
    assert all("[提及" not in note.line for note in batch.player_notes)


@pytest.mark.parametrize(
    ("speakers", "expected"),
    [
        ((("minecraft", "uuid-a"),), ("minecraft", "uuid-a")),
        ((("minecraft", "uuid-a"), ("minecraft", "uuid-b")), ("", "")),
        ((("minecraft", "?"),), ("", "")),
        ((), ("", "")),
    ],
)
def test_sole_chat_player_only_when_one_checked_player_spoke(speakers: tuple, expected: tuple) -> None:
    assert sole_chat_player(speakers) == expected


def test_chat_message_id_only_reaches_decision_view() -> None:
    """游戏公屏消息号挂在规划器看的时间线行末尾（折叠行带第一条的号）；交给回复器的原话不带号。"""
    timeline = GameTimeline()
    timeline.record_chat("minecraft", "玩家 Alex：来切磋", _ts(20, 1), speaker="uuid-a", who="Alex", message_id="a1b2")
    timeline.record_chat("minecraft", "玩家 Alex：来切磋", _ts(20, 1), speaker="uuid-a", who="Alex", message_id="c3d4")

    batch = timeline.drain()

    (turn,) = batch.timeline_turns
    assert turn.message_id == "a1b2"
    decision_line = canonical.turn_to_message(turn)["content"]
    assert decision_line.endswith("（另 1 次相同） [id:a1b2]")
    assert batch.events == (decision_line,)
    assert all("[id:" not in line for line in batch.fresh_chat)


def test_chat_mention_mark_follows_the_turn_into_the_timeline() -> None:
    """提及标注记在时间线行上：canonical 规划器行尾（消息号之后）挂 [提及…]，折叠行带第一条的标注；
    事件行与 canonical 决策行同构，交给回复器的原话不带标注。"""
    timeline = GameTimeline()
    timeline.record_chat(
        "minecraft",
        "玩家 Alex：麦麦来看看我",
        _ts(20, 1),
        speaker="uuid-a",
        who="Alex",
        mention="麦麦",
        message_id="a1",
    )
    # 同文在同一折叠窗内再写入一次：并入第一条只记数，标注与消息号都带第一条的
    timeline.record_chat(
        "minecraft",
        "玩家 Alex：麦麦来看看我",
        _ts(20, 1),
        speaker="uuid-a",
        who="Alex",
        mention="麦麦",
        message_id="a2",
    )

    batch = timeline.drain()

    (turn,) = batch.timeline_turns
    assert (turn.message_id, turn.mention) == ("a1", "麦麦")
    decision_line = canonical.turn_to_message(turn)["content"]
    assert decision_line.endswith("（另 1 次相同） [id:a1] [提及麦麦]")
    assert batch.events == (decision_line,)
    assert all("[提及" not in line and "[id:" not in line for line in batch.fresh_chat)
    assert all("[id:" not in note.line for note in batch.player_notes)


def test_replier_dialogue_strips_game_chat_message_id() -> None:
    """回复器聊天记录里的游戏公屏行与弹幕行同一办法剥掉消息号。"""
    from src.agents.streamer.replier import _history_entry, _strip_id_tag

    timeline = GameTimeline()
    timeline.record_chat("minecraft", "玩家 Alex：嗨", _ts(20, 1), speaker="uuid-a", who="Alex", message_id="e5f6")
    (turn,) = timeline.drain().timeline_turns
    entry = _history_entry(turn)
    assert "[id:e5f6]" in entry.content
    assert "[id:" not in _strip_id_tag(entry.content, entry.message_id)
