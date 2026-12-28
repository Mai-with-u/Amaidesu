"""谁说的话、谁做的事交到回复器：玩家找她的条目从时间线落出，Planner 留最近几分钟的随 reply 交给 Replier。

复现的是第 58 场两处错：玩家扔来铁锭在上一窗写入、下一窗发言要点写成"凭空到手"，她说成天上掉的；
玩家在游戏公屏说"我勒个"，她冲上一句刚点过名的女仆说。这里核对结构化的人和回应对象一路交到了回复器，
模型会不会照着说由 scripts/replier_eval/attribution.py 真调模型评测。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agents.streamer.game_timeline import GameTimeline, keep_recent_notes, sole_speaker_name
from src.agents.streamer.plan import DecisionPlan
from src.agents.streamer.planner import Planner, PlannerConfig, PlannerEnv
from src.agents.streamer.replier import Replier
from src.agents.streamer.room_state import RoomState
from src.agents.streamer.timeline import GameEventBatch, PlayerNote, TimelineTurn
from src.agents.streamer.tools.reply_tool import ReplyToolProvider
from src.modules.events.payloads.room import RoomMessagePayload, RoomMessageUser
from src.modules.llm.payload import Response, ToolCall
from src.modules.prompts import get_prompt_manager, reset_prompt_manager
from src.modules.utils.time_utils import now_ms
from tests.modules.llm.fakes import FakeLLMManager

_HINT = "玩家之间蹲起多半是打招呼、扔过来的多半是送我的：开心地俏皮接一句，不提血量"
_GIFT = f"玩家 玩家甲 朝我扔了 1 个铁锭，落在我脚边，朝我扔了 1 个铁锭，落在我脚边。{_HINT}"


def _ts(hour: int, minute: int) -> int:
    return int(datetime(2026, 1, 1, hour, minute).timestamp() * 1000)


# 时间线：玩家找她的条目


def test_timeline_lists_player_chat_and_actions_with_names() -> None:
    """玩家的游戏公屏话与冲她做的动作列进本批的玩家条目；动作只留事实，不带后面怎么接的口径；系统消息不列。"""
    timeline = GameTimeline()
    timeline.record_encounter(
        "minecraft", "player_body_language", _GIFT, True, _ts(23, 19), player="uuid-甲", who="玩家甲"
    )
    timeline.record_chat("minecraft", "系统消息：玩家甲被杀死了", _ts(23, 20))
    timeline.record_chat("minecraft", "玩家 玩家甲：我勒个", _ts(23, 21), speaker="uuid-甲", who="玩家甲")
    timeline.record_encounter("minecraft", "attacked", "被僵尸打了一下", True, _ts(23, 22))

    notes = timeline.drain().player_notes

    assert [note.line for note in notes] == [
        "[23:19 minecraft 动作] 玩家 玩家甲 朝我扔了 1 个铁锭，落在我脚边，朝我扔了 1 个铁锭，落在我脚边",
        "[23:21 minecraft 游戏公屏] 玩家 玩家甲：我勒个",
    ]
    assert [(note.who, note.said) for note in notes] == [("玩家甲", False), ("玩家甲", True)]
    # 带着他是谁：她点名回应他时据此落库
    assert {(note.game, note.uuid) for note in notes} == {("minecraft", "uuid-甲")}


def test_player_note_without_a_verified_uuid_carries_no_identity() -> None:
    """认不出是谁的玩家（UUID 写 "?"）：条目照列，但不带身份，落库不记成在回应谁。"""
    timeline = GameTimeline()
    timeline.record_chat("minecraft", "玩家 玩家丙：hi", _ts(20, 1), speaker="?", who="玩家丙")

    (note,) = timeline.drain().player_notes

    assert (note.who, note.game, note.uuid) == ("玩家丙", "", "")


def test_repeated_player_chat_folds_into_one_note_with_count() -> None:
    """同一句连发折叠成一条时，玩家条目也带计数，不占好几个位置。"""
    timeline = GameTimeline()
    for _ in range(3):
        timeline.record_chat("minecraft", "玩家 玩家乙：在吗", _ts(20, 1), speaker="uuid-乙", who="玩家乙")

    (note,) = timeline.drain().player_notes
    assert note.line == "[20:01 minecraft 游戏公屏] 玩家 玩家乙：在吗（另 2 次相同）"


def _note(who: str, said: bool, at_ms: int) -> PlayerNote:
    return PlayerNote(who=who, said=said, line=f"{who}-{at_ms}", timestamp_ms=at_ms)


def test_recent_notes_keep_last_ten_minutes_and_at_most_six() -> None:
    """上一窗留下的与本回合新到的合在一起：十分钟以前的去掉，最多留六条，旧的先出。"""
    now = _ts(21, 0)
    stale = _note("玩家甲", False, _ts(20, 49))
    kept = (stale, _note("玩家甲", False, _ts(20, 51)))
    fresh = tuple(_note("玩家乙", True, _ts(20, 59)) for _ in range(6))

    assert keep_recent_notes(kept, (), now) == kept[1:]
    assert keep_recent_notes(kept, fresh, now) == fresh


@pytest.mark.parametrize(
    ("notes", "expected"),
    [
        ((_note("玩家甲", True, 1), _note("玩家甲", True, 2)), "玩家甲"),
        # 冲她做动作的不算开口：回应对象只看游戏公屏说话的人
        ((_note("玩家甲", True, 1), _note("玩家乙", False, 2)), "玩家甲"),
        # 两位玩家都开口了：不猜在回谁
        ((_note("玩家甲", True, 1), _note("玩家乙", True, 2)), ""),
        ((_note("玩家甲", False, 1),), ""),
        ((), ""),
    ],
    ids=["one-speaker", "action-is-not-speaking", "two-speakers", "only-action", "none"],
)
def test_sole_speaker_name(notes: Tuple[PlayerNote, ...], expected: str) -> None:
    assert sole_speaker_name(notes) == expected


# Replier：发言要点里的回应对象与玩家条目段


def _replier() -> Tuple[Replier, MagicMock]:
    llm = MagicMock()
    llm.generate = AsyncMock(return_value=Response(success=True, content="好"))
    prompt = MagicMock()
    prompt.render = MagicMock(return_value="PROMPT")
    return Replier(config={}, llm_service=llm, prompt_service=prompt), prompt


def _turn_kwargs(prompt: MagicMock) -> Dict[str, Any]:
    return {call.args[0]: call.kwargs for call in prompt.render.call_args_list}["amaidesu_replier"]


async def test_reply_to_player_replaces_the_no_target_line() -> None:
    """没在回弹幕、有回应对象时，target 一行换成是哪位玩家；玩家条目逐行给出，较早的长条目只截名字之后的那件事。"""
    replier, prompt = _replier()
    gift = PlayerNote(
        who="玩家甲",
        said=False,
        line="[23:19 minecraft 动作] 玩家 玩家甲 看着我空出手，朝我扔了 8 个卷心菜，落在我脚边，朝我扔了 17 个卷心菜种子",
    )
    chat = PlayerNote(who="玩家甲", said=True, line="[00:08 minecraft 游戏公屏] 玩家 玩家甲：我勒个")
    plan = DecisionPlan(should_reply=True, topic_summary="玩家甲在游戏公屏发了一句「我勒个」")

    await replier.generate(plan, [], game_people=[gift, chat], reply_to="玩家甲")

    turn = _turn_kwargs(prompt)
    assert turn["plan"].startswith(
        "提及的游戏同伴: 玩家甲（刚在游戏公屏发言；他听不见口播，向观众提他用第三人称，不喊「你」）\n"
    )
    assert "target" not in turn["plan"]
    section = turn["game_people_section"]
    assert section.startswith("\n\n## 游戏里最近找你的人（谁说的、谁做的以此为准）\n\n")
    clipped = "[23:19 minecraft 动作] 玩家 玩家甲 看着我空出手，朝我扔了 8 个卷心菜…"
    assert f"{clipped}\n{chat.line}\n" in section and "别说成来路不明" in section


async def test_own_first_person_is_anchored_while_talking_about_a_game_player() -> None:
    """第 95 场回归：要点写“我房子旁边”、对象是玩家 ChangingSelf 时，玩家原话完整保留、解说批守住现场要点范围。

    「我」锚定为第一人称的规矩由 amaidesu_replier 模板承载（tests/agents/prompt_rules.py 的
    replier-first-person-anchor 驻守），输入侧不再另附同义的人称行。
    """
    replier, prompt = _replier()
    original = "你的烧烤摊可以搬到你房子旁边，不要在机器区域占空间"
    note = PlayerNote(
        who="ChangingSelf",
        said=True,
        line=f"[20:45 minecraft 游戏公屏] 玩家 ChangingSelf：{original}",
    )
    plan = DecisionPlan(
        should_reply=True,
        topic_summary="ChangingSelf建议把烧烤摊搬到我房子旁边，不要占机器区",
        reply_guidance="自然回应玩家建议",
    )

    await replier.generate(
        plan, [], game_chat=[f"[minecraft] 玩家 ChangingSelf：{original}"], game_people=[note], reply_to="ChangingSelf"
    )
    turn = _turn_kwargs(prompt)
    assert original in turn["game_people_section"]
    assert "ChangingSelf建议把烧烤摊搬到我房子旁边" in turn["plan"]

    await replier.generate(plan, [], reply_to="ChangingSelf", commentary=True)
    commentary_turn = _turn_kwargs(prompt)
    assert "只按这条现场要点用自然口语讲给观众听，不额外发挥" in commentary_turn["game_turn_rules"]


async def test_people_section_keeps_the_latest_three_and_moves_fresh_chat_out_of_game_chat() -> None:
    """玩家条目只留最近 3 条：本回合刚在游戏公屏说的那句全文照给，游戏聊天一段不再重复（整段挪走时写"见下一段"，
    不写"无"）；更早的长游戏公屏话截到名字之后 18 个字。"""
    replier, prompt = _replier()
    said = "我刚在你家门口放了一箱子东西你记得去拿啊里面有铁锭有面包"
    older = [
        PlayerNote(who=name, said=True, line=f"[00:0{index} minecraft 游戏公屏] 玩家 {name}：{said}")
        for index, name in enumerate(("玩家甲", "玩家乙", "玩家丙", "玩家丁"))
    ]
    fresh = PlayerNote(who="玩家戊", said=True, line=f"[00:09 minecraft 游戏公屏] 玩家 玩家戊：{said}")
    plan = DecisionPlan(should_reply=True, topic_summary="接玩家戊在游戏公屏说的话")

    await replier.generate(
        plan, [], game_chat=[f"[minecraft] 玩家 玩家戊：{said}"], game_people=[*older, fresh], reply_to="玩家戊"
    )

    turn = _turn_kwargs(prompt)
    lines = turn["game_people_section"].strip().splitlines()[2:-1]
    assert lines == [
        f"[00:02 minecraft 游戏公屏] 玩家 玩家丙：{said[:18]}…",
        f"[00:03 minecraft 游戏公屏] 玩家 玩家丁：{said[:18]}…",
        fresh.line,
    ]
    assert turn["game_chat"] == "（见下一段）"


async def test_answered_notes_are_marked_and_get_one_more_rule() -> None:
    """她已经回应过的条目截得更短、行尾标"已接过"，规矩多一句别再说一遍；没有已接过的条目时不多这一句。"""
    replier, prompt = _replier()
    gift = PlayerNote(
        who="玩家乙", said=False, line="[00:10 minecraft 动作] 玩家 玩家乙 朝我扔了 3 个钻石，落在我脚边", answered=True
    )
    hello = PlayerNote(who="玩家甲", said=True, line="[00:11 minecraft 游戏公屏] 玩家 玩家甲：晚上好")
    plan = DecisionPlan(should_reply=True, topic_summary="聊挖矿")

    await replier.generate(plan, [], game_people=[gift, hello])
    section = _turn_kwargs(prompt)["game_people_section"]
    assert "[00:10 minecraft 动作] 玩家 玩家乙 朝我扔了 3 个钻石…（已接过）\n" in section
    assert f"{hello.line}\n" in section and "标着已接过的你回过了" in section

    await replier.generate(plan, [], game_people=[hello])
    assert "已接过" not in _turn_kwargs(prompt)["game_people_section"]


async def test_reply_to_keeps_the_planner_target_and_says_how_he_found_her() -> None:
    """回应对象写在前面，Planner 另填的 target（游戏公屏原话片段）照旧跟着；只冲她做了事、没开口的玩家
    不说成"在游戏公屏跟你说话"。"""
    replier, prompt = _replier()
    gift = PlayerNote(who="玩家乙", said=False, line="[00:10 minecraft 动作] 玩家 玩家乙 朝我扔了 3 个钻石")
    plan = DecisionPlan(should_reply=True, target="钻石那事", topic_summary="谢玩家乙扔来的钻石")

    await replier.generate(plan, [], game_people=[gift], reply_to="玩家乙")

    turn = _turn_kwargs(prompt)
    assert turn["plan"].startswith(
        "提及的游戏同伴: 玩家乙（刚在游戏里找过她；他听不见口播，向观众提他用第三人称，不喊「你」）\ntarget: 钻石那事\n"
    )


async def test_danmaku_target_wins_over_reply_to_and_people_section_omitted() -> None:
    """要回应的弹幕查到了：照旧给弹幕原文；没有玩家条目时整段省略，平常的决策回合不多占输入。"""
    replier, prompt = _replier()
    batch = [
        RoomMessagePayload(
            message_type="danmaku", user=RoomMessageUser(id="u1", name="观众甲"), content="几点下播", message_id="m1"
        )
    ]
    plan = DecisionPlan(should_reply=True, target="[id:m1]", topic_summary="观众问下播时间")

    await replier.generate(plan, batch, reply_to="玩家甲")

    turn = _turn_kwargs(prompt)
    assert turn["plan"].startswith("target 原文: 观众甲: 几点下播\n")
    assert "提及的游戏同伴" not in turn["plan"]
    assert turn["game_people_section"] == ""


# Planner：玩家条目跨窗留着，随 reply 交到回复器


class _CaptureReplier:
    """回复器桩：记下每次交来的玩家条目与回应对象。"""

    def __init__(self) -> None:
        self.calls: List[Tuple[List[str], str]] = []

    async def generate(self, *, game_people: List[PlayerNote], reply_to: str, **_: Any) -> Dict[str, Any]:
        self.calls.append(([note.line for note in game_people], reply_to))
        return {"speech": "收到啦", "emotion": {"name": "happy", "intensity": 0.5}, "metadata": {}}


def _planner(replier: _CaptureReplier, responses: List[Response]) -> Planner:
    provider = ReplyToolProvider(replier=replier)  # type: ignore[arg-type]
    registry = MagicMock()
    registry.list_tools = MagicMock(return_value=[])
    registry.invoke = AsyncMock(side_effect=provider.invoke)
    llm = MagicMock()
    llm.generate = AsyncMock(side_effect=responses)
    prompt = MagicMock()
    prompt.render = MagicMock(return_value="SYSTEM")
    return Planner(
        config=PlannerConfig(planner_max_steps=2),
        llm_service=llm,
        prompt_service=prompt,
        room_state=RoomState(),
        tool_registry=registry,
        env=PlannerEnv(reply_provider_factory=lambda: provider),
    )


def _reply(target: Optional[str] = None, topic_summary: str = "接话") -> Response:
    arguments: Dict[str, Any] = {"topic_summary": topic_summary, "is_novel": True}
    if target:
        arguments["target"] = target
    return Response(
        success=True, content="", tool_calls=[ToolCall(id="c1", name="streamer_reply", arguments=arguments)]
    )


async def test_gift_from_the_previous_window_reaches_the_replier() -> None:
    """第 58 场原样：铁锭在上一窗写入、那一窗没接；下一窗冷场开口时，回复器仍看得到是玩家甲扔来的。"""
    replier = _CaptureReplier()
    planner = _planner(replier, [Response(success=True, content="先不说"), _reply()])
    gift = PlayerNote(
        who="玩家甲", said=False, line="[23:19 minecraft 动作] 玩家 玩家甲 朝我扔了铁锭", timestamp_ms=now_ms()
    )

    await planner.plan([], proactive=True, game_batch=GameEventBatch(player_notes=(gift,)))
    outcome = await planner.plan([], proactive=True, game_batch=GameEventBatch())

    assert outcome.replied is True
    # 下一窗没有人开口：没有回应对象，但扔铁锭的那条还在
    assert replier.calls == [([gift.line], "")]


@pytest.mark.parametrize(
    ("target", "expected_reply_to"),
    [
        # 第 58 场原样：玩家在游戏公屏感叹、Planner 没填目标，回应对象是他
        (None, "玩家甲"),
        # 回应的是本回合那条弹幕：对象是观众，不是玩家
        ("m1", ""),
    ],
    ids=["game-chat", "answers-danmaku"],
)
async def test_sole_game_speaker_becomes_reply_to_unless_answering_danmaku(
    target: Optional[str], expected_reply_to: str
) -> None:
    replier = _CaptureReplier()
    planner = _planner(replier, [_reply(target, topic_summary="玩家甲在游戏公屏感叹了一句")])
    chat = PlayerNote(
        who="玩家甲", said=True, line="[00:08 minecraft 游戏公屏] 玩家 玩家甲：我勒个", timestamp_ms=now_ms()
    )
    batch = [
        RoomMessagePayload(
            message_type="danmaku", user=RoomMessageUser(id="u1", name="观众甲"), content="主播好", message_id="m1"
        )
    ]

    await planner.plan(batch, game_batch=GameEventBatch(player_notes=(chat,)))

    assert replier.calls == [([chat.line], expected_reply_to)]


# 第 58 场 00:08:56 那次回复器请求原样：时间线 → Planner → 真实提示词渲染，名字换成占位

# 发言要点照抄当晚 Planner 写的（只换了名字）：话题摘要里的"她"指主播自己
_S58_SUMMARY = (
    "玩家 玩家甲 在游戏公屏上发了一句「我勒个」，没说明是在惊叹什么；她此刻站在营地棚子南面自己砌的那道墙边，"
    "手里拿着一扇做好的橡木门，墙上那格门洞还没凿开。"
)
_S58_GUIDANCE = "让她被这句没头没尾的感叹勾住，带着好奇去追问对方到底看见什么了，语气俏皮、有点被吊胃口的不服气。"
# 游戏公屏那句之后、Planner 开口之前，她刚冲女仆说过的一句：当晚回复器把"我勒个"安到了女仆头上
_S58_MAID_LINE = "哎小白你可算挪开了，画面终于清爽了……不过你走远了我还怪不习惯的，回来点？"


class _NoteCapture(_CaptureReplier):
    """回复器桩：留下 Planner 交来的玩家条目原件，再交给真实的回复器渲染。"""

    def __init__(self) -> None:
        super().__init__()
        self.notes: List[PlayerNote] = []

    async def generate(self, *, game_people: List[PlayerNote], reply_to: str, **kwargs: Any) -> Dict[str, Any]:
        self.notes = list(game_people)
        return await super().generate(game_people=game_people, reply_to=reply_to, **kwargs)


@pytest.fixture
def prompts() -> Any:
    reset_prompt_manager()
    yield get_prompt_manager()
    reset_prompt_manager()


async def test_s58_wolege_request_names_the_player_and_the_reply_target(prompts: Any) -> None:
    """当晚：玩家在游戏公屏说"我勒个"，发言要点写"她此刻站在墙边"，回复器把"她"当成上一句刚点名的女仆，说成
    "小白你'我勒个'啥呀"。这一层不靠模型：改动后回复器的输入里，这句话明确记在玩家甲名下、来自游戏公屏，
    回应对象写明是玩家甲；刚点过名的女仆既不是说话人，也不是回应对象。
    """
    now = now_ms()
    timeline = GameTimeline()
    timeline.record_encounter(
        "minecraft",
        "player_body_language",
        "玩家 玩家甲 看着我空出手，朝我扔了 8 个卷心菜，落在我脚边，朝我扔了 17 个卷心菜种子，落在我脚边。" + _HINT,
        True,
        now - 120_000,
        player="uuid-甲",
        who="玩家甲",
    )
    timeline.record_encounter(
        "minecraft",
        "player_body_language",
        f"玩家 玩家甲 看着我原地跳了 2 下。{_HINT}",
        True,
        now - 30_000,
        player="uuid-甲",
        who="玩家甲",
    )
    timeline.record_chat("minecraft", "玩家 玩家甲：我勒个", now - 20_000, speaker="uuid-甲", who="玩家甲")
    batch = timeline.drain()

    # Planner 当晚没填 target（面向全体）：本回合只有玩家甲在游戏公屏开口，回应对象就是他
    capture = _NoteCapture()
    planner = _planner(capture, [_reply(topic_summary=_S58_SUMMARY)])
    await planner.plan([], game_batch=batch)
    assert capture.calls and capture.calls[-1][1] == "玩家甲"

    llm = FakeLLMManager(Response(success=True, content="好耶", request_id="r"))
    replier = Replier(config={"bot_name": "麦麦"}, llm_service=llm, prompt_service=prompts)
    history = [
        TimelineTurn(role="assistant", content="门都做了三扇了，墙上一格没凿开，木板倒攒了一大堆，我这毛病真是。"),
        *batch.timeline_turns,
        TimelineTurn(role="assistant", content=_S58_MAID_LINE),
    ]
    plan = DecisionPlan(should_reply=True, topic_summary=_S58_SUMMARY, reply_guidance=_S58_GUIDANCE)
    await replier.generate(
        plan,
        [],
        history=history,
        game_chat=list(batch.fresh_chat),
        game_people=capture.notes,
        reply_to=capture.calls[-1][1],
    )
    text = llm.calls[-1]["input"][0]["content"]

    # 说话人：玩家甲，在游戏公屏；点明向观众转述用第三人称、不要对着麦喊他“你”，原来的"无特定目标"一行换掉
    people = text.split("## 游戏里最近找你的人（谁说的、谁做的以此为准）", 1)[1]
    assert re.search(r"\[\d\d:\d\d minecraft 游戏公屏\] 玩家 玩家甲：我勒个", people)
    assert re.search(r"\[\d\d:\d\d minecraft 动作\] 玩家 玩家甲 看着我空出手，朝我扔了 8 个卷心菜", people)
    assert ("提及的游戏同伴: 玩家甲（刚在游戏公屏发言；他听不见口播，向观众提他用第三人称，不喊「你」）") in text
    assert "无特定目标" not in text
    assert '发言要点的"她"就是你' in text and "别安到女仆、宠物或观众头上" in text
    # 输入里每一处"我勒个"都记在玩家甲名下，没有一处和女仆连在一起
    wolege = [line for line in text.splitlines() if "我勒个" in line and "「我勒个」" not in line]
    assert wolege and all("玩家甲" in line and "小白" not in line for line in wolege)
    # 女仆只出现在她自己那句台词里，不在玩家条目和提及同伴一行里
    assert (
        "小白" not in people.split("\n## ", 1)[0]
        and "小白" not in text.split("提及的游戏同伴:", 1)[1].split("\n", 1)[0]
    )
    # 第 66 场回归：回复器归属规矩不再默认"玩家游戏公屏说的事多半在说你"，明确游戏公屏全服可见、不在身边别往自己脚下套
    assert "玩家游戏公屏说的事多半在说你" not in people
    assert "游戏公屏全服可见" in people and "没说在你身边就别往自己脚下套" in people


@pytest.mark.parametrize("message_type", ["gift", "super_chat", "guard"])
async def test_paid_event_without_message_id_answers_viewer_never_binds_game_player(
    prompts: Any, message_type: str
) -> None:
    """付费事件（gift/super_chat/guard）即便无 message_id 且摘要提及游戏玩家，也必判回应观众、不绑玩家 UUID 并保观众昵称。"""
    long_thanks = (
        "哇非常感谢刚刚送来的支持呀，顺便提一句今天咱们在矿洞里和旁边工坊忙活了半天，"
        "把齿轮、传送带、漏斗和水车都重新调顺手了呢，大家快坐下来一起看吧！"
    )
    llm_reply = FakeLLMManager(
        responses=[
            Response(success=True, content=long_thanks, request_id="r_orig"),
            Response(success=True, content="非常感谢大家的支持呀，继续修水车！", request_id="r_short"),
        ]
    )
    real_replier = Replier(
        config={"bot_name": "麦麦", "speech_max_chars": 25},
        llm_service=llm_reply,
        prompt_service=prompts,
    )
    planner = _planner(
        real_replier,
        [_reply(target=None, topic_summary="感谢ViewerGift送的礼物，顺便提一下刚跟PlayerAlpha在矿洞挖矿")],
    )
    player_chat = PlayerNote(
        who="PlayerAlpha",
        said=True,
        line="[00:10 minecraft 游戏公屏] 玩家 PlayerAlpha：矿洞这边铁矿很多",
        game="minecraft",
        uuid="uuid-alpha",
        timestamp_ms=now_ms(),
    )
    game_batch = GameEventBatch(
        chat_speakers=(("minecraft", "uuid-alpha"),),
        player_notes=(player_chat,),
    )
    paid_batch = [
        RoomMessagePayload(
            message_type=message_type,
            message_id="",
            user=RoomMessageUser(id="viewer-paid-1", name="ViewerGift"),
            content="送出礼物支持主播",
        )
    ]

    outcome = await planner.plan(paid_batch, forced=True, game_batch=game_batch)

    assert outcome.replied is True
    # 绝不回退绑定游戏玩家 UUID
    assert outcome.reply_player == ("", "")
    # Replier 输入不得出现游戏同伴归因行，且缩句后必须保留送礼观众昵称、不硬插游戏玩家名
    initial_user_text = llm_reply.calls[0]["input"][0]["content"]
    assert "提及的游戏同伴: PlayerAlpha" not in initial_user_text
    assert outcome.speech is not None
    assert "ViewerGift" in outcome.speech
    assert "PlayerAlpha" not in outcome.speech
