"""Replier（纯文本台词契约）：正文即台词、人设与本轮数据分模板渲染、system 稳定以保缓存、
聊天记录只带最近几条原文、静默降级、敏感词净化

自训练模型适配后 Replier 不接收工具、不解析情绪：模型以正文直接输出台词，
情绪与强度由 Planner 经 reply 工具参数决定，由 reply_tool 组装发声数据。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agents.streamer.game_timeline import PlayerNote
from src.agents.streamer.plan import DecisionPlan, ReplyRoundAttachment
from src.agents.streamer.replier import Replier
from src.agents.streamer.speech_guard import WordFilter
from src.agents.streamer.timeline import CHAPTER_MESSAGE_TYPE, TimelineTurn, note_turn
from src.agents.streamer.tools.reply_tool import ReplyToolProvider
from src.modules.events.payloads.room import RoomMessageUser
from src.modules.llm.payload import Response
from src.modules.tools.models import ToolInvocation
from tests.modules.storage.helpers import make_room_message


@dataclass(frozen=True)
class FakeTurn:
    """live_chat 行的历史视图（鸭子类型替身）。"""

    role: str
    content: str
    sender_name: str = ""
    message_type: str = "danmaku"
    message_id: str = ""


def _plan(should_reply: bool = True, target: str = "m1", topic_summary: str = "打游戏") -> DecisionPlan:
    return DecisionPlan(
        should_reply=should_reply,
        target=target,
        topic_summary=topic_summary,
        reply_guidance="回应夸奖，带点得意",
    )


def _replier(
    content: str = "好耶！",
    *,
    response: Response | None = None,
    responses: List[Response] | None = None,
    error: Exception | None = None,
    **kwargs,
):
    """构造 Replier 与 mock LLM / 提示词服务；返回 (replier, llm, prompt)。

    ``responses`` 传应答序列时按调用次序逐个返回（断网重试等多轮场景）；
    调用次数超出序列长度会抛 StopIteration，测试须给足全部应答。
    """
    llm = MagicMock()
    if responses is not None:
        llm.generate = AsyncMock(side_effect=responses)
    elif error is not None:
        llm.generate = AsyncMock(side_effect=error)
    else:
        llm.generate = AsyncMock(return_value=response or Response(success=True, content=content, request_id=""))
    prompt = MagicMock()
    prompt.render = MagicMock(return_value="PROMPT")
    config = {"replier_llm": "llm", **kwargs.pop("config", {})}
    return Replier(config=config, llm_service=llm, prompt_service=prompt, **kwargs), llm, prompt


async def test_generate_returns_speech_with_request_id_and_binds_the_replier_profile() -> None:
    replier, llm, _ = _replier(response=Response(success=True, content="好耶！", request_id="req_1"))
    on_delta = MagicMock()
    result = await replier.generate(_plan(), [], on_delta=on_delta)

    assert result["speech"] == "好耶！" and result["llm_request_id"] == "req_1"
    kwargs = llm.generate.await_args.kwargs
    assert kwargs["profile"] == "replier"  # 代码显式常量，与 Planner 的 planner 分离
    assert kwargs["system"] == "PROMPT" and "tools" not in kwargs  # 稳定段走 system，回复器不发工具清单
    assert kwargs["on_delta"] is on_delta  # 流式回调透传


async def test_persona_goes_into_system_template_and_turn_data_into_the_turn_template() -> None:
    """人设整块进 system（说话风格从 user 挪回来、口吻示例一行一句、边界栏一行），user 只放本轮数据。"""
    replier, _, prompt = _replier(
        config={
            "bot_name": "麦麦",
            "personality": "活泼开朗，有些调皮",
            "style_constraints": "口语化、简短",
            # 运营者可能写成列表、夹着空行：去掉记号与空行后统一一行一句
            "voice_examples": "诶等一下\n\n- 行吧行吧\n",
            "boundaries": "线下见面",
        }
    )
    await replier.generate(_plan(), [])

    by_template = {call.args[0]: call.kwargs for call in prompt.render.call_args_list}
    assert by_template["amaidesu_replier_system"] == {  # 全程稳定的人设块与规矩块可选段
        "bot_name": "麦麦",
        "personality": "活泼开朗，有些调皮",
        "style_section": "\n\n说话风格：口语化、简短",
        "voice_examples_section": "\n\n下面几句只学口吻，不照搬句子：\n- 诶等一下\n- 行吧行吧",
        "boundaries_rule": "\n- 不答应的事：线下见面",
        # 没配设定档案：档案段为空串；默认边玩边说档、启用游戏：说话方式与游戏第一人称两条照旧
        "persona_profile_section": "",
        "speech_style_rule": (
            "随口说话，不像写稿：一次只说一件事，说完就停。"
            "回答问话把回答讲完整；形容照着它说，指代说清楚。"
            "打招呼、捧场或随口一问的，答完就停，手头的计划和进度最多一句带过。"
            "台词是当场说出口的话，停顿只用逗号和句号。"
        ),
        "game_rule_line": (
            "- 干活的是自己，用第一人称；同伴听不见直播，提他们用第三人称。"
            "观众看到的世界里只有自己一个人：游戏里的行动和处境都是自己的经历，"
            "说出来都是自己的动作或打算，不能让人听出还有第二个行动者。\n"
        ),
    }

    turn = by_template["amaidesu_replier"]  # 每轮变化的决策与弹幕；风格与备忘录都不在这里
    assert turn["plan"] is not None and turn["bot_name"] == "麦麦"
    assert turn["rundown"] == "（当前无流程单）"
    assert {"personality", "style_constraints", "notebook_section"}.isdisjoint(turn)


@pytest.mark.parametrize("blank", ["", "  \n "])
async def test_unset_persona_parts_leave_no_section(blank: str) -> None:
    """说话风格、口吻示例、边界栏没写时对应段为空串：模板里整段（整行）省略，不留空行。"""
    replier, _, prompt = _replier(config={"style_constraints": blank, "voice_examples": blank, "boundaries": blank})
    await replier.generate(_plan(), [])

    system = {call.args[0]: call.kwargs for call in prompt.render.call_args_list}["amaidesu_replier_system"]
    assert (system["style_section"], system["voice_examples_section"], system["boundaries_rule"]) == ("", "", "")


async def test_history_is_merged_into_one_user_turn_and_system_stays_byte_identical() -> None:
    replier, llm, prompt = _replier()
    prompt.render = MagicMock(
        side_effect=lambda name, **kwargs: "SYSTEM-STABLE"
        if name.endswith("_system")
        else f"{kwargs.get('dialogue_prompt', '')}|{kwargs.get('plan')}"
    )
    history = [
        FakeTurn(role="user", content="大家好呀", sender_name="小明", message_id="m1"),
        FakeTurn(role="assistant", content="晚上好", message_type="speak", message_id="m2"),
    ]
    await replier.generate(_plan(topic_summary="聊吉他"), [], history=history)
    await replier.generate(_plan(target="m9", topic_summary="聊晚饭"), [], history=history)

    first, second = llm.generate.await_args_list
    assert [m["role"] for m in first.args[0]] == ["user"]  # 历史与本轮要求合并进单条 user
    dialogue = first.args[0][0]["content"]
    assert (
        "小明说：大家好呀" in dialogue and "麦麦(你)说：[直播间] 晚上好" in dialogue
    )  # 观众行去"昵称: "前缀，主播行标注(你)与直播间通道
    assert "[id:" not in dialogue  # 消息 ID 只给 Planner 指定目标用，回复器看到只是噪声
    assert (
        first.kwargs["system"] == second.kwargs["system"] == "SYSTEM-STABLE"
    )  # 缓存契约：前缀缓存命中靠 system 全程稳定
    assert first.args[0][0]["content"] != second.args[0][0]["content"]


# 聊天记录窗口：只带最近几条原文，整份输入不随场长增长


def _danmaku(index: int) -> TimelineTurn:
    return TimelineTurn(role="user", content=f"第{index}条", sender_name="观众", message_id=f"m{index}")


async def _turn_kwargs(replier: Replier, prompt: MagicMock, **generate_kwargs: Any) -> Dict[str, Any]:
    """跑一轮生成，取本轮 user 模板收到的渲染参数。"""
    batch = generate_kwargs.pop("batch", [])
    await replier.generate(_plan(), batch, **generate_kwargs)
    return {call.args[0]: call.kwargs for call in prompt.render.call_args_list}["amaidesu_replier"]


_CHAPTER = TimelineTurn(role="user", content="[前情提要·第 1 章]\n开场聊了梦", message_type=CHAPTER_MESSAGE_TYPE)


@pytest.mark.parametrize(
    ("history_items", "expected"),
    [
        # 默认：前情提要这类章节层条目不算原文，弹幕、她的话、游戏记录合计只取最近几条
        (3, ["观众说：第7条", "观众说：第8条", "观众说：第9条"]),
        # 回退开关：整份历史（含章节层）原样带上
        (0, ["[前情提要·第 1 章]\n开场聊了梦", *[f"观众说：第{i}条" for i in range(10)]]),
    ],
    ids=["latest-originals", "fallback-whole-history"],
)
async def test_dialogue_keeps_only_the_latest_originals(history_items: int, expected: List[str]) -> None:
    replier, _, prompt = _replier(config={"history_items": history_items})
    turn = await _turn_kwargs(replier, prompt, history=[_CHAPTER, *[_danmaku(i) for i in range(10)]])
    assert turn["dialogue_prompt"] == "\n".join(expected)


async def test_game_reports_are_clipped_and_kept_verbatim() -> None:
    """游戏长汇报只留 80 字正文（行首的时刻与标签保留），短的原样成行，不拆成"某人说"。"""
    report = "交付：" + "木" * 120
    history = [note_turn("游戏·report", report, 0), note_turn("游戏·里程碑", "做好了床", 0)]
    replier, _, prompt = _replier()
    turn = await _turn_kwargs(replier, prompt, history=history)
    assert turn["dialogue_prompt"] == (f"[游戏·report] {report[:80]}…\n[游戏·里程碑] 做好了床")


async def test_mention_annotation_stays_out_of_the_expression_side() -> None:
    """回复器聊天记录与回应原话都不带提及标注：标注只给决策判据用（与消息号同不进回复器）。"""
    history = [
        TimelineTurn(
            role="user",
            content="[21:28 minecraft] 玩家 ChangingSelf：麦麦，你现在准备做啥",
            message_type="game",
            message_id="g1",
            mention="麦麦",
            timestamp_ms=1_000,
        )
    ]
    replier, llm, prompt = _replier()
    prompt.render = MagicMock(
        side_effect=lambda name, **kwargs: f"{kwargs.get('dialogue_prompt', '')}|{kwargs.get('target_text', '')}"
    )
    # Planner 按消息号指认这句游戏公屏发言：聊天记录行与回应原话两处都不得带标注
    await replier.generate(_plan(target="g1"), [], history=history)

    content = llm.generate.await_args.args[0][0]["content"]
    assert "麦麦，你现在准备做啥" in content
    assert "[提及" not in content
    assert "[id:" not in content


@pytest.mark.parametrize(
    ("batch_ids", "expected"),
    [
        # 本批只有已在最近几条里的：照常截最近 3 条，本批不重复补
        (["m9"], ["第7条", "第8条", "第9条"]),
        # 本批有一条滑出了窗口（m2）、一条还没落库（n1）：两条补进来占用名额，
        # 记录总行数不超过 max(3, 本批 3 条) = 3，窗口相应只剩最近 1 条；滑出的放最前，没落库的追加在末尾
        (["m2", "m9", "n1"], ["第2条", "第9条", "刚到的n1"]),
        # 窗口截短时本批里原本看得到的 m7 也滑了出去：它改为补在最前面，仍然看得到
        (["m7", "n1", "n2", "n3"], ["第7条", "刚到的n1", "刚到的n2", "刚到的n3"]),
        # 本批多于 history_items：总行数以本批条数为上限，本批一条不丢，窗口让出全部名额
        (["n1", "n2", "n3", "n4", "n5"], [f"刚到的n{i}" for i in range(1, 6)]),
    ],
    ids=["already-visible", "slid-out-and-unstored", "shrink-pushes-batch-out", "batch-larger-than-window"],
)
async def test_batch_messages_take_window_slots_and_stay_visible_in_order(
    batch_ids: List[str], expected: List[str]
) -> None:
    """本轮触发她开口的弹幕必须看得到，且占用记录名额：一批弹幕刷屏时窗口变短，整份输入不超预算。"""
    viewer = RoomMessageUser(id="u1", name="观众")
    stored = {f"m{i}": f"第{i}条" for i in range(10)}
    batch = [
        make_room_message(message_id=message_id, content=stored.get(message_id, f"刚到的{message_id}"), user=viewer)
        for message_id in batch_ids
    ]
    replier, _, prompt = _replier(config={"history_items": 3})
    turn = await _turn_kwargs(replier, prompt, batch=batch, history=[_danmaku(i) for i in range(10)])
    assert turn["dialogue_prompt"].splitlines() == [f"观众说：{text}" for text in expected]


#: 单列她更早说过的话那一段的小标题：这几句都滑出了聊天记录，标题点明它们比记录早
_EARLIER_SPEECH = "\n\n## 更早一点你说过的话（比下面的聊天记录早）\n\n"


@pytest.mark.parametrize(
    ("recent", "expected"),
    [
        # 聊天记录里看得到的两句不再重复列，只列滑出窗口的那几句；段尾留一个换行，和下面的记录隔开一行
        (["更早一句", "开场说的", "刚说的", "最新一句"], _EARLIER_SPEECH + "- 更早一句\n- 开场说的\n"),
        # 只看最近 6 句（与发言闸同一份语料）
        ([f"第{i}句" for i in range(9)], _EARLIER_SPEECH + "".join(f"- 第{i}句\n" for i in range(3, 9))),
        # 全都看得到、或没有语料：整段省略
        (["刚说的", "最新一句"], ""),
        (None, ""),
    ],
    ids=["skip-visible", "last-six", "all-visible", "none"],
)
async def test_recent_speeches_list_what_the_window_does_not_show(recent: Optional[List[str]], expected: str) -> None:
    replier, _, prompt = _replier()
    history = [TimelineTurn(role="assistant", content="刚说的"), TimelineTurn(role="assistant", content="最新一句")]
    turn = await _turn_kwargs(replier, prompt, history=history, recent_speeches=recent)
    assert turn["recent_speech_section"] == expected


@pytest.mark.asyncio
async def test_recent_speeches_keep_a_floor_when_people_notes_squeeze_the_budget() -> None:
    """玩家条目把"更早说过的话"的预算挤光时，她的原话保底留两句：防逐字复读的原料在最忙的窗口也不能归零。"""
    replier, _, prompt = _replier()
    notes = (
        PlayerNote(who="玩家甲", said=True, line="[22:44 minecraft 游戏公屏] 玩家 玩家甲：那你有皮革吗"),
        PlayerNote(who="玩家甲", said=True, line="[22:44 minecraft 游戏公屏] 玩家 玩家甲：要做书"),
        PlayerNote(who="玩家乙", said=False, line="[22:44 minecraft 动作] 玩家 玩家乙 看着我蹲起 2 下"),
    )
    turn = await _turn_kwargs(
        replier,
        prompt,
        history=[],
        recent_speeches=["更早一句", "再早一句", "更早的第三句"],
        game_people=notes,
    )
    section = turn["recent_speech_section"]
    assert section.startswith(_EARLIER_SPEECH)
    assert "- 更早一句" not in section  # 只取最近的几句，更早的让给保底之外
    assert "- 再早一句\n- 更早的第三句\n" in section


@pytest.mark.parametrize(
    ("content", "speech"),
    [
        ("  到了到了，机器就在面前～马上开整！  ", "到了到了，机器就在面前～马上开整！"),  # 首尾空白剔除
        ("<think>观众在等，接一句</think>我回来啦", "我回来啦"),  # 闭合的思考段不能念
        (
            '{"speech": "蜂蜜胶还在弄", "emotion": "happy"}',
            '{"speech": "蜂蜜胶还在弄", "emotion": "happy"}',
        ),  # 纯文本契约：不做 JSON 解析
        ("<think>The user is asking me to continue the opening", None),  # 只有没闭合的思考：静默
        ("  ", None),
    ],
)
async def test_content_becomes_speech_verbatim_or_silence(content: str, speech: str | None) -> None:
    replier, _, _ = _replier(content)
    result = await replier.generate(_plan(), [])
    assert (result["speech"] if result else None) == speech


@pytest.mark.parametrize(
    "kwargs",
    [
        {"error": RuntimeError("LLM 挂了")},
        {"response": Response(success=False, content="", error="upstream error")},
    ],
    ids=["exception", "unsuccessful-response"],
)
async def test_llm_failures_degrade_to_silence(kwargs: dict) -> None:
    replier, _, _ = _replier(**kwargs)
    assert await replier.generate(_plan(), []) is None


# 断网类失败（全部端点连不上）判死前先熬短抖动：间隔与轮数走构造参数，测试传 0 免真实等待


def _unreachable() -> Response:
    return Response(success=False, error="全部模型失败 [replier]: 连接超时", fault_kind="unreachable")


async def test_unreachable_failures_retry_then_succeed(loguru_capture: Any) -> None:
    """断网类失败不立即放弃：隔间隔重试整轮调用，网络自愈后台词照常出口。"""
    replier, llm, _ = _replier(
        responses=[_unreachable(), _unreachable(), Response(success=True, content="好耶！", request_id="req_ok")],
        unreachable_retry_interval_s=0.0,
    )
    result = await replier.generate(_plan(), [])

    assert result == {"speech": "好耶！", "llm_request_id": "req_ok"}
    assert llm.generate.await_count == 3  # 首轮 + 2 轮重试
    retry_logs = [
        record["message"]
        for record in loguru_capture.records
        if record["level"] == "WARNING" and "全模型连不上" in record["message"]
    ]
    assert len(retry_logs) == 2 and "重试 1/6" in retry_logs[0] and "重试 2/6" in retry_logs[1]


async def test_unreachable_retries_exhausted_degrade_to_silence(loguru_capture: Any) -> None:
    """断网类失败熬满轮数仍连不上：走既有 silent 降级返回 None，不做更多重试。"""
    replier, llm, _ = _replier(
        responses=[_unreachable() for _ in range(5)],
        unreachable_retry_interval_s=0.0,
        unreachable_max_retries=2,
    )
    result = await replier.generate(_plan(), [])

    assert result is None
    assert llm.generate.await_count == 3  # 首轮 + 2 轮重试，耗尽即止
    warnings = [record["message"] for record in loguru_capture.records if record["level"] == "WARNING"]
    assert sum("全模型连不上" in message for message in warnings) == 2
    assert any("silent 降级" in message for message in warnings)


@pytest.mark.parametrize("fault_kind", ["balance", "auth"], ids=["balance", "auth"])
async def test_fatal_account_faults_degrade_without_retry(fault_kind: str, loguru_capture: Any) -> None:
    """余额/鉴权类失败重试无意义：不进断网重试，立即 silent 降级。"""
    replier, llm, _ = _replier(
        response=Response(success=False, error="需要运营处理", fault_kind=fault_kind),
        unreachable_retry_interval_s=0.0,
    )
    result = await replier.generate(_plan(), [])

    assert result is None
    assert llm.generate.await_count == 1
    assert not any("全模型连不上" in record["message"] for record in loguru_capture.records)


# 重说路径（近逐字复读打回的第二次 LLM 调用）复用同一组断网重试参数：
# 断网恰好落在重说这次时不再整句丢弃，余额/鉴权仍立即放弃


#: 初稿与更早台词逐字相同以命中复读打回；重说台词字面不同以通过复读复检
_REPEAT_EARLIER = "嘴上说不坐船，手倒是很诚实，橡木船都快拼一半了，我这不是打自己脸嘛。"
_REPEAT_FRESH = "这工作台怎么在水边死活摆不下去，看来船还真没那么好搓。"


def _verbatim_replier(responses: List[Response], **kwargs: Any) -> Tuple[Replier, MagicMock, MagicMock]:
    """初稿=更早台词原样、出口语料也是它的重说场景替身。"""
    return _replier(
        responses=[Response(success=True, content=_REPEAT_EARLIER, request_id="req_draft"), *responses], **kwargs
    )


async def test_unreachable_on_rephrase_retries_then_delivers_the_rephrased_speech(loguru_capture: Any) -> None:
    """断网落在重说这次调用上：同款重试等到网络自愈，出口台词是重说结果而非整句丢弃。"""
    replier, llm, _ = _verbatim_replier(
        [_unreachable(), Response(success=True, content=_REPEAT_FRESH, request_id="req_rephrase")],
        unreachable_retry_interval_s=0.0,
    )
    result = await replier.generate(_plan(), [], recent_speeches=[_REPEAT_EARLIER])

    assert result == {"speech": _REPEAT_FRESH, "llm_request_id": "req_rephrase"}
    assert llm.generate.await_count == 3  # 初稿 + 重说首轮 + 重说重试 1 轮
    retry_logs = [
        record["message"]
        for record in loguru_capture.records
        if record["level"] == "WARNING" and "重说重试" in record["message"]
    ]
    assert len(retry_logs) == 1 and "重说重试 1/6" in retry_logs[0]


async def test_unreachable_on_rephrase_exhausted_abandons_the_speech(loguru_capture: Any) -> None:
    """重说这次断网熬满轮数仍连不上：放弃本句返回 None，不做更多重试。"""
    replier, llm, _ = _verbatim_replier(
        [_unreachable() for _ in range(3)],
        unreachable_retry_interval_s=0.0,
        unreachable_max_retries=2,
    )
    result = await replier.generate(_plan(), [], recent_speeches=[_REPEAT_EARLIER])

    assert result is None
    assert llm.generate.await_count == 4  # 初稿 + 重说首轮 + 2 轮重试，耗尽即止
    warnings = [record["message"] for record in loguru_capture.records if record["level"] == "WARNING"]
    assert sum("重说重试" in message for message in warnings) == 2
    assert any("近逐字重说失败，放弃本句" in message for message in warnings)


@pytest.mark.parametrize("fault_kind", ["balance", "auth"], ids=["balance", "auth"])
async def test_fatal_account_fault_on_rephrase_abandons_without_retry(fault_kind: str, loguru_capture: Any) -> None:
    """重说这次遇到余额/鉴权类失败：重试无意义，不进断网重试立即放弃本句。"""
    replier, llm, _ = _verbatim_replier(
        [Response(success=False, error="需要运营处理", fault_kind=fault_kind)],
        unreachable_retry_interval_s=0.0,
    )
    result = await replier.generate(_plan(), [], recent_speeches=[_REPEAT_EARLIER])

    assert result is None
    assert llm.generate.await_count == 2  # 初稿 + 重说首轮，失败即止
    assert not any("全模型连不上" in record["message"] for record in loguru_capture.records)
    assert any("近逐字重说失败，放弃本句" in record["message"] for record in loguru_capture.records)


async def test_should_reply_false_never_calls_the_llm() -> None:
    replier, llm, _ = _replier()
    assert await replier.generate(_plan(should_reply=False), []) is None
    llm.generate.assert_not_called()


def test_word_filter_replaces_drops_and_ignores_case() -> None:
    assert WordFilter(words=["bad"], enabled=False).filter("hello bad world") == (
        "hello bad world",
        False,
    )  # 关闭时不过滤
    assert WordFilter(words=["脏话"], replacement="***").filter("这是脏话测试") == ("这是***测试", True)
    cleaned, dropped = WordFilter(words=["BAD"], replacement="*").filter("hello bad BAD BaD")  # 默认大小写不敏感
    assert dropped is True and "bad" not in cleaned.lower()


@pytest.mark.parametrize(("drop_on_match", "speech"), [(True, None), (False, "这是***测试")])
async def test_word_filter_inside_the_replier_drops_the_whole_line_or_keeps_the_cleaned_one(
    drop_on_match, speech
) -> None:
    word_filter = WordFilter(words=["脏话"], replacement="***", drop_on_match=drop_on_match)
    replier, _, _ = _replier("这是脏话测试", word_filter=word_filter)
    result = await replier.generate(_plan(), [])
    assert (result["speech"] if result else None) == speech


async def test_memory_numbers_in_speech_are_removed_with_a_warning(loguru_capture: Any) -> None:
    """发言要点洗过以后她仍写出 档#N、约#N：台词里去掉再出声，并记一条警告方便追查漏口。"""
    replier, _, _ = _replier("上次说好的倒立洗头[档#12]，还有约#3那个猫窝")
    result = await replier.generate(_plan(), [])
    assert result["speech"] == "上次说好的倒立洗头，还有那个猫窝"
    assert any("记忆编号" in record["message"] for record in loguru_capture.records if record["level"] == "WARNING")


async def test_speech_that_is_only_a_memory_number_becomes_silence() -> None:
    replier, _, _ = _replier("[档#12]")
    assert await replier.generate(_plan(), []) is None


async def test_replier_verbatim_repeat_rephrases_once_and_delivers_new_wording() -> None:
    """第 63 场 23:44:08 回归：初稿与更早台词近逐字重合时，打回让回复器重说一次，不丢整句。"""
    earlier = "嘴上说不坐船，手倒是很诚实，橡木船都快拼一半了，我这不是打自己脸嘛。"
    fresh = "这工作台怎么在水边死活摆不下去，看来船还真没那么好搓。"
    llm = MagicMock()
    llm.generate = AsyncMock(
        side_effect=[
            Response(success=True, content=earlier, request_id="req_draft"),
            Response(success=True, content=fresh, request_id="req_rephrase"),
        ]
    )
    prompt = MagicMock()
    prompt.render = MagicMock(return_value="PROMPT")
    replier = Replier(config={"speech_max_chars": 60}, llm_service=llm, prompt_service=prompt)

    result = await replier.generate(_plan(), [], recent_speeches=[earlier])

    assert result == {"speech": fresh, "llm_request_id": "req_rephrase"}
    assert llm.generate.await_count == 2


async def test_pending_speeches_join_the_verbatim_baseline_and_trigger_rephrase() -> None:
    """已生成未出口的在途台词并入复读守卫基线：前一句还在排队未出声时，初稿照抄它也打回重说（场115 盲区）。"""
    pending = "脚手架先欠着，等木头凑齐了再搭起来。"
    fresh = "木头还没凑齐，脚手架只能先记在账上，回头再搭。"
    llm = MagicMock()
    llm.generate = AsyncMock(
        side_effect=[
            Response(success=True, content=pending, request_id="req_draft"),
            Response(success=True, content=fresh, request_id="req_rephrase"),
        ]
    )
    prompt = MagicMock()
    prompt.render = MagicMock(return_value="PROMPT")
    replier = Replier(config={"speech_max_chars": 60}, llm_service=llm, prompt_service=prompt)

    result = await replier.generate(_plan(), [], recent_speeches=[], pending_speeches=[pending])

    assert result == {"speech": fresh, "llm_request_id": "req_rephrase"}
    assert llm.generate.await_count == 2
    # 在途台词不渲染进提示词：她还没说出口的话不能当"更早一点你说过的话"给她看
    assert "脚手架先欠着" not in str(prompt.render.call_args.kwargs.get("recent_speech_section", ""))


async def test_speech_sharing_only_phrases_with_pending_text_is_not_blocked() -> None:
    """反例不误伤：与在途台词只共用短语、语序不同的正常新句照常放行，零额外重说调用。"""
    pending = "脚手架先欠着，等木头凑齐了再搭起来。"
    draft = "先把屋顶盖起来，脚手架回头再搭，工期不能拖。"
    llm = MagicMock()
    llm.generate = AsyncMock(return_value=Response(success=True, content=draft, request_id="req_ok"))
    prompt = MagicMock()
    prompt.render = MagicMock(return_value="PROMPT")
    replier = Replier(config={"speech_max_chars": 60}, llm_service=llm, prompt_service=prompt)

    result = await replier.generate(_plan(), [], recent_speeches=[], pending_speeches=[pending])

    assert result == {"speech": draft, "llm_request_id": "req_ok"}
    assert llm.generate.await_count == 1


@pytest.mark.parametrize(
    ("tier", "expected_snippet"),
    [
        ("close", "发言人关系: 常来的老熟人（"),
        ("regular", "发言人关系: 眼熟的老观众（"),
        ("", None),
    ],
    ids=["close", "regular", "unfamiliar"],
)
async def test_reply_tool_passes_target_familiarity_into_replier_plan_text(
    tier: str, expected_snippet: Optional[str]
) -> None:
    """ReplyToolProvider 按 target 解析出消息 ID 并把老观众档位透传给 Replier，紧跟 target 原文渲染发言人关系。"""
    replier, _, prompt = _replier("来啦来啦")
    msg = make_room_message(
        message_id="m_ajie",
        content="今天还继续搭桥吗",
        user=RoomMessageUser(id="u_ajie", name="阿杰"),
    )
    provider = ReplyToolProvider(replier=replier, history_provider=lambda: [], rundown_text_provider=lambda: "")
    attachment = ReplyRoundAttachment(
        round_batch=[msg],
        familiarity_by_message_id={"m_ajie": tier} if tier else {},
    )
    invocation = ToolInvocation(
        tool_name="streamer_reply",
        arguments={
            "topic_summary": "阿杰问今天是否继续搭桥",
            "reply_guidance": "顺口回应",
            "target": "[id:m_ajie]",
            "emotion": "neutral",
            "intensity": 0.4,
            "is_novel": True,
        },
        round_id="r_fam",
        attachment=attachment,
    )

    exec_result = await provider.invoke(invocation)
    assert exec_result.success is True

    turn_kwargs = {call.args[0]: call.kwargs for call in prompt.render.call_args_list}["amaidesu_replier"]
    plan_text = str(turn_kwargs["plan"])
    assert "target 原文: 阿杰: 今天还继续搭桥吗\n" in plan_text
    if expected_snippet is None:
        assert "发言人关系:" not in plan_text
    else:
        assert f"target 原文: 阿杰: 今天还继续搭桥吗\n{expected_snippet}" in plan_text
