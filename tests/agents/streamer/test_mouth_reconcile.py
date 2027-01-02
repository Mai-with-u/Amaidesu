"""即时反应与规划器核对（mouth_reconcile）：欢迎去重、口头流水与出声前四态裁决。"""

from __future__ import annotations

import asyncio
import json
from typing import Any, List, Optional
from unittest.mock import MagicMock

import pytest

from src.agents.streamer.mouth import Trigger
from src.agents.streamer.mouth_reconcile import (
    ReconcileVerdict,
    SpokenEntry,
    SpokenLog,
    extract_player_join_name,
    mentions_name,
    reconcile_with_mouth,
    strip_duplicate_greetings,
)
from src.agents.streamer.name_mentions import looks_like_viewer_greeting
from src.agents.streamer.planner import Planner, PlannerConfig, PlannerEnv
from src.agents.streamer.room_state import RoomState
from src.agents.streamer.trigger_cause import TriggerCause, TriggerKind, TriggerSource
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.game import GamePayload
from src.modules.events.payloads.game_chat import GameChatPayload
from src.modules.events.payloads.live import LiveStartedPayload
from src.modules.events.payloads.planner import PlannerDecisionPayload
from src.modules.events.payloads.room import RoomMessagePayload, RoomMessageUser
from src.modules.events.payloads.speech import StreamerSpeechPayload
from src.modules.llm.payload import Response, ToolCall
from src.modules.tools.models import ToolExecutionResult, ToolSpec
from src.modules.tools.provider import make_provider_from_specs
from src.modules.tools.registry import ToolRegistry
from src.modules.utils.time_utils import now_ms
from tests.agents.streamer.helpers import make_streamer_agent
from tests.modules.llm.fakes import FakeLLMManager


@pytest.mark.parametrize(
    ("chat_line", "expected"),
    [
        ("系统消息：玩家甲加入了游戏", "玩家甲"),
        ("Player_abc加入了游戏", "Player_abc"),
        ("系统消息: Player_abc joined the game.", "Player_abc"),
        ("玩家 玩家甲：我也加入了游戏里的队伍", ""),
    ],
)
def test_extract_player_join_name_matches_only_join_notices(chat_line: str, expected: str) -> None:
    assert extract_player_join_name(chat_line) == expected


@pytest.mark.parametrize(
    ("name", "speech", "expected"),
    [
        ("Player_abc", "诶，Player 也进来了？欢迎欢迎！", True),
        ("观众乙Abc", "欢迎观众乙进来坐～", True),
        ("Player_abc", "今天天气真不错，先去砍树吧。", False),
    ],
)
def test_mentions_name_handles_shortened_nicknames(name: str, speech: str, expected: bool) -> None:
    assert mentions_name(name, speech) is expected


@pytest.mark.parametrize(
    ("speech", "welcomed", "unwelcomed", "replying", "expected_text", "expected_stripped"),
    [
        # 整条只有重复欢迎（含孤立前导叹词）：剥空后调用方按重复处理不再发声
        ("诶，欢迎玩家甲上线呀！", {"玩家甲"}, set(), set(), "", True),
        # 逗号切分：前半句重复欢迎、后半句为邀请/进展，只剥前半句欢迎、保留后半句
        ("诶，欢迎玩家甲上线呀，快来一起玩！", {"玩家甲"}, set(), set(), "快来一起玩！", True),
        # 逗号切分：前半句欢迎新人、后半句顺口提到已欢迎者，只剥后半句并保留句末标点不误杀新人欢迎
        ("欢迎新人乙进直播间，欢迎玩家甲也来啦！", {"玩家甲"}, {"新人乙"}, set(), "欢迎新人乙进直播间！", True),
        # 同一分句同时点到未欢迎观众和已欢迎观众：因保护未欢迎名单绝不剥除该分句
        ("欢迎新人乙和玩家甲一起来玩！", {"玩家甲"}, {"新人乙"}, set(), "欢迎新人乙和玩家甲一起来玩！", False),
        # 前半句顺口重复欢迎、后半句是新的游戏进展：只剥前半句欢迎，保留后半句
        (
            "欢迎 Player_abc 来啦！这边橡树苗还差两棵没种完。",
            {"Player_abc"},
            set(),
            set(),
            "这边橡树苗还差两棵没种完。",
            True,
        ),
        # 正常互动里提到名字但不是欢迎招呼：原样保留不误剥
        ("玩家甲刚才递给我的铁镐还挺顺手的。", {"玩家甲"}, set(), set(), "玩家甲刚才递给我的铁镐还挺顺手的。", False),
        # 回礼首句保护：已欢迎观众随后发弹幕问好，日常问候词（好呀/你好/晚上好/哈喽/嗨）绝不被误剥
        (
            "观众甲好呀！正好我这就去整理仓库。",
            {"观众甲"},
            set(),
            {"观众甲"},
            "观众甲好呀！正好我这就去整理仓库。",
            False,
        ),
        ("观众甲晚上好！今天准备把铁路修通。", {"观众甲"}, set(), set(), "观众甲晚上好！今天准备把铁路修通。", False),
        (
            "哈喽观众甲，刚才那块矿石已经挖完啦。",
            {"观众甲"},
            set(),
            {"观众甲"},
            "哈喽观众甲，刚才那块矿石已经挖完啦。",
            False,
        ),
        # 本轮正在回复观众甲弹幕时的顺口呼应（来啦）保留，但显式重复进房欢迎仍剥除
        (
            "观众甲来啦！今天打算去看看新村庄。",
            {"观众甲"},
            set(),
            {"观众甲"},
            "观众甲来啦！今天打算去看看新村庄。",
            False,
        ),
        (
            "欢迎观众甲来到直播间！今天打算去看看新村庄。",
            {"观众甲"},
            set(),
            {"观众甲"},
            "今天打算去看看新村庄。",
            True,
        ),
        # 场107 双迎句形态：口播用昵称的尾字双字简称（「老马」之于「超级邪恶老马」），
        # 简称也要命中已欢迎名单；紧随的无名纯欢迎尾巴（「欢迎欢迎」）随重复欢迎分句一并剥除
        ("哟，老马也来了，欢迎欢迎。", {"超级邪恶老马"}, set(), set(), "", True),
        ("老马也来了，欢迎欢迎。今天接着挖隧道。", {"超级邪恶老马"}, set(), set(), "今天接着挖隧道。", True),
        # 尾巴分句点到了未欢迎新人时不连带剥除：新人欢迎完整保留
        ("老马也来了，欢迎欢迎，新人乙也来啦！", {"超级邪恶老马"}, {"新人乙"}, set(), "新人乙也来啦！", True),
        # 简称提到但不是欢迎招呼（聊别的）：原样保留不误剥
        ("老马刚才在公屏问我合成表。", {"超级邪恶老马"}, set(), set(), "老马刚才在公屏问我合成表。", False),
        # 回礼豁免边界：调用方明确给了回礼豁免（批次里确有这位观众的问候弹幕）时弱词放行；
        # 豁免名单由上游收窄到问候类弹幕发送者（见 decision_loop 的批次提取），此处只钉剥除器自身口径
        ("老马也来了，欢迎欢迎！", {"超级邪恶老马"}, set(), {"超级邪恶老马"}, "老马也来了，欢迎欢迎！", False),
    ],
)
def test_strip_duplicate_greetings_preserves_non_greeting_clauses(
    speech: str,
    welcomed: set[str],
    unwelcomed: set[str],
    replying: set[str],
    expected_text: str,
    expected_stripped: bool,
) -> None:
    assert strip_duplicate_greetings(
        speech,
        welcomed,
        unwelcomed_names=unwelcomed,
        replying_names=replying,
    ) == (
        expected_text,
        expected_stripped,
    )


def test_spoken_log_deduplicates_rapid_same_source_and_attaches_trigger() -> None:
    log = SpokenLog()
    log.record("先在岸边站稳看看。", 1_000, source="mouth")
    log.record("先在岸边站稳看看。", 1_050, source="mouth", trigger="换到了新世界")
    log.record("我去前头砍两棵橡树。", 2_000, source="planner")

    mouth_rows = log.mouth_since(900)
    assert len(mouth_rows) == 1
    assert mouth_rows[0].trigger == "换到了新世界"
    assert log.recent_texts() == ["先在岸边站稳看看。", "我去前头砍两棵橡树。"]


async def test_reconcile_skips_llm_when_mouth_was_silent() -> None:
    """常态快路径：本轮即时反应没开口时零模型调用放行（FakeLLMManager 设 fail=True 若被调用即暴露）。"""
    llm = FakeLLMManager(fail=True, fail_error="即时反应未开口不应调用模型")
    verdict = await reconcile_with_mouth(
        "先把这几块圆石垫在脚下。",
        mouth_entries=[],
        llm_service=llm,
    )
    assert verdict.action == "pass"
    assert verdict.speech == "先把这几块圆石垫在脚下。"
    assert llm.calls == []


async def test_reconcile_blocks_verbatim_against_pending_texts_even_when_mouth_was_silent() -> None:
    """已生成未出口的在途台词并入出声前比对：即时反应没插过话也拦下近逐字重发（场115 盲区）。

    前一句还在等播放空档、没进任何已说流水时，出声前这道闸是最后一道；零模型调用的
    确定性比对不依赖"即时反应开过口"这个前提。
    """
    llm = FakeLLMManager(fail=True, fail_error="在途台词近逐字命中不应调用模型")
    verdict = await reconcile_with_mouth(
        "脚手架先欠着，等木头凑齐了再搭起来。",
        mouth_entries=[],
        pending_texts=["脚手架先欠着，等木头凑齐了再搭起来。"],
        llm_service=llm,
    )
    assert verdict.action == "duplicate"
    assert verdict.speech == ""
    assert llm.calls == []


async def test_reconcile_passes_speech_sharing_only_phrases_with_pending_texts() -> None:
    """反例不误伤：与在途台词只共用短语、语序不同的正常新句照常放行（守卫只拦近逐字）。"""
    llm = FakeLLMManager(fail=True, fail_error="未命中复读不应调用模型")
    verdict = await reconcile_with_mouth(
        "木头还没凑齐，脚手架回头再搭，先把屋顶盖上。",
        mouth_entries=[],
        pending_texts=["脚手架先欠着，等木头凑齐了再搭起来。"],
        llm_service=llm,
    )
    assert verdict.action == "pass"
    assert verdict.speech == "木头还没凑齐，脚手架回头再搭，先把屋顶盖上。"
    assert llm.calls == []


@pytest.mark.parametrize(
    ("model_reply", "candidate", "expected_action", "expected_speech"),
    [
        ("放行", "那我顺路去看看前头的村庄。", "pass", "那我顺路去看看前头的村庄。"),
        ("重复", "刚才那只蜘蛛突然扑过来吓我一跳！", "duplicate", ""),
        (
            "作废：已经切入新世界站在河岸边，不再卡在门外",
            "怎么还卡在服务器门口进不去呀。",
            "contradicted",
            "",
        ),
        # 契约外的输出（旧版"保留"改写、自由发挥）一律保守放行，不采纳改写
        (
            "保留：顺便把旁边的火把也补上。",
            "蜘蛛扑过来吓死我了！顺便把旁边的火把也补上。",
            "pass",
            "蜘蛛扑过来吓死我了！顺便把旁边的火把也补上。",
        ),
    ],
)
async def test_reconcile_parses_three_verdicts_when_mouth_spoke(
    model_reply: str, candidate: str, expected_action: str, expected_speech: str
) -> None:
    llm = FakeLLMManager(responses=[Response(success=True, content=model_reply, request_id="req_rec")])
    mouth_entries = [SpokenEntry(at_ms=1_500, source="mouth", text="诶，换到新世界啦，先在岸边站稳看看周围。")]
    verdict = await reconcile_with_mouth(
        candidate,
        mouth_entries=mouth_entries,
        new_game_lines=["游戏·milestone: 已进入新世界出生点河岸"],
        llm_service=llm,
    )
    assert verdict.action == expected_action
    assert verdict.speech == expected_speech
    assert len(llm.calls) == 1
    assert llm.calls[0]["reasoning_effort"] == "low"


def _reply_tool_call(call_id: str, summary: str) -> ToolCall:
    return ToolCall(
        id=call_id,
        name="streamer_reply",
        arguments={
            "target": "现场",
            "topic_summary": summary,
            "topic_tag": "现场进展",
            "reply_guidance": "对眼前的事接一句",
            "emotion": "happy",
            "emotion_intensity": 0.6,
            "is_novel": True,
        },
    )


@pytest.mark.parametrize(
    ("planner_draft", "expected_planner_speech", "expected_silent"),
    [
        # 纯重复欢迎整句：确定性剥空后静默收尾，不发第二条 streamer.speech
        ("欢迎玩家甲上线呀！", None, "mouth_covered"),
        # 前半句顺口重复欢迎、后半句有新游戏进展：剥掉重复欢迎分句，只播新进展
        ("欢迎玩家甲上线呀！西坡这边还差四棵橡树苗没栽上。", "西坡这边还差四棵橡树苗没栽上。", None),
    ],
)
async def test_session65_game_join_duplicate_welcome_is_suppressed_or_trimmed_end_to_end(
    planner_draft: str, expected_planner_speech: str | None, expected_silent: str | None
) -> None:
    """第 65 场回归：游戏公屏系统消息提示玩家加入游戏，即时反应 3 秒内已开口欢迎后，20 秒后规划器不再重复欢迎。"""
    bus = EventBus()
    spoken_events: List[str] = []

    async def _on_speech(_name: str, payload: StreamerSpeechPayload, _source: str) -> None:
        spoken_events.append(payload.text)

    bus.on(CoreEvents.STREAMER_SPEECH, _on_speech, model_class=StreamerSpeechPayload)
    registry = ToolRegistry()

    llm_responses = [
        # 1) 即时反应当场出声：欢迎刚上线的玩家甲
        Response(success=True, content="happy：诶，玩家甲也进来了？欢迎欢迎，来一起栽树苗呗！", request_id="r_m1"),
        # 2) Planner ReAct 调 streamer_reply
        Response(success=True, content="", tool_calls=[_reply_tool_call("c1", "玩家甲加入游戏并看树苗")]),
        # 3) Replier 生成初稿
        Response(success=True, content=planner_draft, request_id="r_rep1"),
    ]
    if expected_planner_speech is not None:
        # 剥掉欢迎后仍有新内容，若本轮即时反应开口过则会走一次轻量核对放行新内容
        llm_responses.append(Response(success=True, content="放行", request_id="r_rec1"))

    llm = FakeLLMManager(responses=llm_responses)
    agent = make_streamer_agent({"mouth": {"enabled": True}}, llm=llm, event_bus=bus, tool_registry=registry)
    agent._register_tools()
    agent._subscribe_events()
    await bus.emit(CoreEvents.LIVE_STARTED, LiveStartedPayload(live_session_id=1, started_at_ms=1_000), source="test")
    await bus.wait_until_drained()
    await bus.emit(
        CoreEvents.GAME_CHAT_RECEIVED,
        GameChatPayload(game="minecraft", kind="system", content="玩家甲加入了游戏", timestamp_ms=2_000),
        source="mc",
    )
    await bus.wait_until_drained()

    assert agent._mouth is not None
    mouth_text = await agent._mouth.react_once(
        [Trigger(at_ms=now_ms(), key="game:milestone", text="树苗拿到手了", urgent=True, refresh_scene=False)]
    )
    await bus.wait_until_drained()
    assert mouth_text == "诶，玩家甲也进来了？欢迎欢迎，来一起栽树苗呗！"
    assert "玩家甲" in agent.room_state.welcomed_names

    result = await agent._rounds.execute(
        [],
        forced=False,
        trigger_cause=TriggerCause(kind=TriggerKind.GAME, source=TriggerSource.TICK),
        proactive=True,
    )
    await bus.wait_until_drained()

    assert result["speech"] == expected_planner_speech
    assert result["silent_reason"] == expected_silent
    expected_emitted = [mouth_text] if expected_planner_speech is None else [mouth_text, expected_planner_speech]
    assert spoken_events == expected_emitted


async def test_session65_2105_contradiction_bounces_planner_to_rethink_with_fresh_scene() -> None:
    """第 65 场 21:05:50/21:06:05 相邻矛盾回归：构思期间已换入新世界且即时反应先说出"到新世界了"，
    旧台词"还卡在门口进不去"被拦下作废，携带最新现场退回 Planner 重想出与新世界一致的台词。"""
    clock_now = 10_000
    reply_drafts = iter(
        [
            "怎么还卡在服务器门口进不去呀，急死我了。",
            "新世界河岸这边视野真宽敞，我先去砍两棵树做工作台。",
        ]
    )

    async def _fake_reply(_inv: Any) -> ToolExecutionResult:
        nonlocal clock_now
        clock_now += 2_000
        return ToolExecutionResult(
            tool_name="streamer_reply",
            success=True,
            structured_content={
                "speech": next(reply_drafts),
                "emotion": {"name": "happy", "intensity": 0.6},
                "actions": [],
                "metadata": {"target": "现场"},
            },
        )

    reg = ToolRegistry()
    spec = ToolSpec(name="reply", description="主播发言出口", kind="sync", provider="streamer")
    reg.register_provider(make_provider_from_specs("streamer", [(spec, _fake_reply)]))

    reconcile_calls: List[tuple[str, int]] = []

    async def _reconciler(candidate: str, since_ms: int) -> ReconcileVerdict:
        reconcile_calls.append((candidate, since_ms))
        if "卡在服务器门口" in candidate:
            return ReconcileVerdict(action="contradicted", reason="已切入新世界站在河岸边，不再卡在门外")
        return ReconcileVerdict(action="pass", speech=candidate)

    async def _fresh_ctx(_since_ms: int) -> dict[str, Any]:
        return {
            "mouth_just_said": ["诶，换到新世界啦，先在岸边站稳看看周围。"],
            "latest_game_events": ["游戏·milestone: 已进入新世界出生点河岸"],
            "latest_scene": "在新世界的河岸边，白天，晴。",
        }

    llm = FakeLLMManager(
        responses=[
            Response(success=True, content="", tool_calls=[_reply_tool_call("c1", "掉线卡在门外进不去")]),
            Response(success=True, content="", tool_calls=[_reply_tool_call("c2", "刚进新世界河岸准备砍树")]),
        ]
    )
    prompt = MagicMock()
    prompt.render = MagicMock(return_value="SYSTEM")
    planner = Planner(
        config=PlannerConfig(planner_max_steps=4),
        llm_service=llm,
        prompt_service=prompt,
        room_state=RoomState(),
        tool_registry=reg,
        env=PlannerEnv(
            mouth_reconciler=_reconciler,
            fresh_context_since=_fresh_ctx,
            clock=lambda: clock_now,
        ),
    )

    outcome = await planner.plan([], proactive=True)

    assert outcome.replied is True
    assert outcome.speech == "新世界河岸这边视野真宽敞，我先去砍两棵树做工作台。"
    assert "卡在服务器门口" not in (outcome.speech or "")
    assert len(reconcile_calls) == 2
    # 第一步被退回后的 tool 观察（紧跟在第一步 assistant 调用之后）携带即时反应刚说的话与最新现场
    all_msgs = llm.calls[1]["input"]
    bounced_tool_msgs = [m for m in all_msgs if m.get("role") == "tool" and '"ok": false' in m.get("content", "")]
    assert len(bounced_tool_msgs) == 1
    tool_obs = json.loads(bounced_tool_msgs[0]["content"])
    assert tool_obs["ok"] is False
    assert tool_obs["mouth_just_said"] == ["诶，换到新世界啦，先在岸边站稳看看周围。"]
    assert "新世界的河岸边" in tool_obs["latest_scene"]


async def test_playback_slot_before_emit_vetoes_stale_speech_when_mouth_spoke_during_slot_wait() -> None:
    """毫秒时序回归（关口二）：Replier 生成完时尚无即时反应插话，但在等前一句 TTS 播放空档期间即时反应先回应了新事件，
    占住播放槽位后出声前 before_emit 拦下过时台词，记 mouth_superseded 并唤醒下一拍重评。"""
    bus = EventBus()
    spoken_events: List[str] = []
    decisions: List[PlannerDecisionPayload] = []

    async def _on_speech(_name: str, payload: StreamerSpeechPayload, _source: str) -> None:
        spoken_events.append(payload.text)

    async def _on_decision(_name: str, payload: PlannerDecisionPayload, _source: str) -> None:
        decisions.append(payload)

    bus.on(CoreEvents.STREAMER_SPEECH, _on_speech, model_class=StreamerSpeechPayload)
    bus.on(CoreEvents.PLANNER_DECISION, _on_decision, model_class=PlannerDecisionPayload)
    registry = ToolRegistry()

    first_tts_started = asyncio.Event()
    release_first_tts = asyncio.Event()
    replier_generated = asyncio.Event()

    class _GatedTTS:
        async def handle_speech(
            self,
            text: str,
            utterance_id: Optional[str] = None,
            emotion: Optional[str] = None,
            emotion_intensity: Optional[float] = None,
        ) -> None:
            del utterance_id
            if text == "上一句还在播放中。":
                first_tts_started.set()
                await release_first_tts.wait()

    llm = FakeLLMManager(
        responses=[
            # 1) Planner 调 streamer_reply
            Response(success=True, content="", tool_calls=[_reply_tool_call("c1", "门外等重连")]),
            # 2) Replier 生成完毕（此时即时反应尚未说话，关口一零模型调用直接通过）
            Response(success=True, content="怎么还在门外转圈圈进不去呀。", request_id="r_rep"),
            # 3) 等播放槽位后出声前关口二检测到这期间即时反应刚开口，核对判定作废
            Response(success=True, content="作废：已进入新世界出生点，不再在门外转圈", request_id="r_rec_slot"),
        ]
    )
    orig_generate = llm.generate

    async def _tracked_generate(input_data: Any, **kwargs: Any) -> Response:
        resp = await orig_generate(input_data, **kwargs)
        if resp.request_id == "r_rep":
            replier_generated.set()
        return resp

    llm.generate = _tracked_generate  # type: ignore[method-assign]

    agent = make_streamer_agent(
        {"mouth": {"enabled": True}},
        llm=llm,
        event_bus=bus,
        tool_registry=registry,
        tts_engine=_GatedTTS(),
        # max_pending=0（排空闸）：本测试锁的是"等播放槽位期间即时反应插话"的毫秒时序，
        # 排空语义保住这段等待窗；欠一句的放行时序有专属单测
        speech_config={"enabled": True, "wait_playback": True, "max_pending": 0},
    )
    agent._register_tools()
    agent._subscribe_events()
    await agent.speech.start()
    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED, LiveStartedPayload(live_session_id=1, started_at_ms=1_000), source="test"
        )
        await bus.wait_until_drained()
        # 先让前一句占住 TTS 播放队列
        await agent.speech.dispatch({"speech": "上一句还在播放中。", "emotion": {"name": "neutral", "intensity": 0.5}})
        await first_tts_started.wait()

        # 启动本轮决策：Replier 生成完后卡在等前一句 TTS 播完的背压闸上
        round_task = asyncio.create_task(
            agent._rounds.execute(
                [],
                forced=False,
                trigger_cause=TriggerCause(kind=TriggerKind.COLD, source=TriggerSource.TICK),
                proactive=True,
            )
        )
        await replier_generated.wait()
        await asyncio.sleep(0)

        # 等播放槽位期间，新世界里程碑到达且即时反应说出了新世界反应，随后释放前一句播放完毕
        await bus.emit(
            CoreEvents.GAME_MILESTONE,
            GamePayload(game="minecraft", event_type="milestone", message="已进入新世界河岸"),
            source="minecraft",
        )
        await bus.wait_until_drained()
        agent._spoken_log.record("诶，换到新世界啦！", at_ms=9_999_999_999_999, source="mouth", trigger="进入新世界")
        release_first_tts.set()

        result = await round_task
        await bus.wait_until_drained()
    finally:
        await agent.speech.stop()

    assert result["speech"] is None
    assert result["silent_reason"] == "mouth_superseded"
    # 只播出了占槽位的前一句，过时的"还在门外转圈圈"被关口二拦下未发事件
    assert spoken_events == ["上一句还在播放中。"]
    assert decisions[-1].should_reply is False
    assert decisions[-1].silent_reason == "mouth_superseded"
    assert agent._proactive_signals.game_pending is True


async def test_planner_receives_realtime_mouth_speeches_in_speech_history() -> None:
    """即时反应刚说出口的反应实时并入下一轮回复器的已说台词列表（即使尚未落库或无库模式也立即可见）。"""
    captured_attachments: List[Any] = []

    async def _capture_reply(inv: Any) -> ToolExecutionResult:
        captured_attachments.append(inv.attachment)
        return ToolExecutionResult(
            tool_name="streamer_reply",
            success=True,
            structured_content={
                "speech": "那我先把船收进背包。",
                "emotion": {"name": "neutral", "intensity": 0.5},
                "actions": [],
                "metadata": {"target": "现场"},
            },
        )

    reg = ToolRegistry()
    spec = ToolSpec(name="reply", description="主播发言出口", kind="sync", provider="streamer")
    reg.register_provider(make_provider_from_specs("streamer", [(spec, _capture_reply)]))
    llm = FakeLLMManager(
        responses=[Response(success=True, content="", tool_calls=[_reply_tool_call("c1", "收起橡木船")])]
    )
    prompt = MagicMock()
    prompt.render = MagicMock(return_value="SYSTEM")
    planner = Planner(
        config=PlannerConfig(),
        llm_service=llm,
        prompt_service=prompt,
        room_state=RoomState(),
        tool_registry=reg,
        env=PlannerEnv(recent_speeches_provider=lambda: ["哎呀工作台摆水里去了！"]),
    )

    await planner.plan([], history=[], proactive=True)

    assert len(captured_attachments) == 1
    assert "哎呀工作台摆水里去了！" in captured_attachments[0].speech_history


async def test_contradiction_bounce_records_mouth_superseded_when_planner_chooses_silence() -> None:
    """原台词因新现场矛盾被退回后，若 Planner 判断即时反应已交代清楚、第二步不再调用工具，静默原因记为 mouth_superseded。"""

    async def _fake_reply(_inv: Any) -> ToolExecutionResult:
        return ToolExecutionResult(
            tool_name="streamer_reply",
            success=True,
            structured_content={
                "speech": "怎么还卡在服务器门口进不去呀。",
                "emotion": {"name": "sad", "intensity": 0.5},
                "actions": [],
                "metadata": {"target": "现场"},
            },
        )

    reg = ToolRegistry()
    spec = ToolSpec(name="reply", description="主播发言出口", kind="sync", provider="streamer")
    reg.register_provider(make_provider_from_specs("streamer", [(spec, _fake_reply)]))

    async def _reconciler(_candidate: str, _since_ms: int) -> ReconcileVerdict:
        return ReconcileVerdict(action="contradicted", reason="已切入新世界出生点")

    llm = FakeLLMManager(
        responses=[
            Response(success=True, content="", tool_calls=[_reply_tool_call("c1", "卡在门外")]),
            Response(success=True, content="", tool_calls=[]),
        ]
    )
    prompt = MagicMock()
    prompt.render = MagicMock(return_value="SYSTEM")
    planner = Planner(
        config=PlannerConfig(planner_max_steps=4),
        llm_service=llm,
        prompt_service=prompt,
        room_state=RoomState(),
        tool_registry=reg,
        env=PlannerEnv(mouth_reconciler=_reconciler),
    )

    outcome = await planner.plan([], proactive=True)

    assert outcome.replied is False
    assert outcome.silent_reason == "mouth_superseded"


async def test_reconcile_protects_unwelcomed_viewer_in_same_clause_end_to_end() -> None:
    """StreamerAgent 调用 reconcile_with_mouth 时传入未欢迎进房名单，避免同句合迎新人与已欢迎者时误杀新人。"""
    clock_now = 10_000
    agent = make_streamer_agent({}, clock=lambda: clock_now)
    # 观众甲本场已欢迎，新人乙刚进房尚未欢迎
    agent.room_state.mark_welcomed(user_id="u_old", user_name="观众甲")
    agent.room_state.record_enter("u_new", "新人乙", now_ms=clock_now)

    # 同一分句同时点到新人乙与观众甲：因包含未欢迎的新人乙，整句保护放行
    same_clause = await agent._reconcile_with_mouth("欢迎新人乙和观众甲一起来玩！", since_ms=clock_now)
    assert same_clause.action == "pass"
    assert same_clause.speech == "欢迎新人乙和观众甲一起来玩！"

    # 逗号隔开的分句：前半句欢迎新人乙、后半句重复欢迎观众甲 -> 仅剥后半句，完整保留新人欢迎
    split_clause = await agent._reconcile_with_mouth("欢迎新人乙进直播间，欢迎观众甲也来啦！", since_ms=clock_now)
    assert split_clause.action == "trim"
    assert split_clause.speech == "欢迎新人乙进直播间！"


async def test_reply_greeting_to_welcomed_viewer_danmaku_is_not_stripped_end_to_end() -> None:
    """已欢迎观众随后发弹幕「主播你好」，主播正常回礼首句（观众甲好呀 / 观众甲来啦）经完整决策轮不被误剥。"""
    clock_now = 10_000
    bus = EventBus()
    spoken_events: List[str] = []

    async def _on_speech(_name: str, payload: StreamerSpeechPayload, _source: str) -> None:
        spoken_events.append(payload.text)

    bus.on(CoreEvents.STREAMER_SPEECH, _on_speech, model_class=StreamerSpeechPayload)
    registry = ToolRegistry()

    llm = FakeLLMManager(
        responses=[
            Response(
                success=True,
                content="",
                tool_calls=[
                    ToolCall(
                        id="c_greet_1",
                        name="streamer_reply",
                        arguments={
                            "target": "m_hi",
                            "topic_summary": "观众甲发弹幕问好",
                            "topic_tag": "问好互动",
                            "reply_guidance": "自然回礼并说明接下来去整理仓库",
                            "emotion": "happy",
                            "emotion_intensity": 0.6,
                            "is_novel": True,
                        },
                    )
                ],
            ),
            Response(success=True, content="观众甲好呀！正好我这就去整理仓库。", request_id="r_greet_1"),
            Response(
                success=True,
                content="",
                tool_calls=[
                    ToolCall(
                        id="c_greet_2",
                        name="streamer_reply",
                        arguments={
                            "target": "m_here",
                            "topic_summary": "观众甲发弹幕说自己来啦",
                            "topic_tag": "问好互动",
                            "reply_guidance": "自然呼应并继续盖房子",
                            "emotion": "happy",
                            "emotion_intensity": 0.6,
                            "is_novel": True,
                        },
                    )
                ],
            ),
            Response(success=True, content="观众甲来啦！今天接着把木屋封顶。", request_id="r_greet_2"),
        ]
    )
    agent = make_streamer_agent(
        {"mouth": {"enabled": False}},
        llm=llm,
        event_bus=bus,
        tool_registry=registry,
        clock=lambda: clock_now,
    )
    agent._register_tools()
    agent._subscribe_events()
    await bus.emit(
        CoreEvents.LIVE_STARTED,
        LiveStartedPayload(live_session_id=1, started_at_ms=clock_now),
        source="test",
    )
    await bus.wait_until_drained()
    # 模拟 5 秒前轻量进房欢迎已欢迎过观众甲
    agent.room_state.mark_welcomed(user_id="viewer_a", user_name="观众甲")

    res_hi = await agent._execute_round(
        [
            RoomMessagePayload(
                message_type="danmaku",
                message_id="m_hi",
                user=RoomMessageUser(id="viewer_a", name="观众甲"),
                content="主播你好",
                timestamp_ms=clock_now + 5_000,
            )
        ],
        forced=False,
        trigger_cause=TriggerCause(kind=TriggerKind.WINDOW_EXPIRED, source=TriggerSource.TICK),
    )
    res_here = await agent._execute_round(
        [
            RoomMessagePayload(
                message_type="danmaku",
                message_id="m_here",
                user=RoomMessageUser(id="viewer_a", name="观众甲"),
                content="我来啦",
                timestamp_ms=clock_now + 8_000,
            )
        ],
        forced=False,
        trigger_cause=TriggerCause(kind=TriggerKind.WINDOW_EXPIRED, source=TriggerSource.TICK),
    )
    await bus.wait_until_drained()

    assert res_hi["speech"] == "观众甲好呀！正好我这就去整理仓库。"
    assert res_here["speech"] == "观众甲来啦！今天接着把木屋封顶。"
    assert spoken_events == [
        "观众甲好呀！正好我这就去整理仓库。",
        "观众甲来啦！今天接着把木屋封顶。",
    ]


async def test_enter_message_in_batch_does_not_relax_weak_greeting_stripping() -> None:
    """批次内仅含 message_type='enter' 时不把观众放入 replying_names，已欢迎观众的弱迎客词（来啦）仍被剥除。"""
    clock_now = 20_000
    bus = EventBus()
    spoken_events: List[str] = []

    async def _on_speech(_name: str, payload: StreamerSpeechPayload, _source: str) -> None:
        spoken_events.append(payload.text)

    bus.on(CoreEvents.STREAMER_SPEECH, _on_speech, model_class=StreamerSpeechPayload)
    registry = ToolRegistry()

    llm = FakeLLMManager(
        responses=[
            Response(
                success=True,
                content="",
                tool_calls=[
                    ToolCall(
                        id="c_enter_1",
                        name="streamer_reply",
                        arguments={
                            "target": "m_enter_rejoin",
                            "topic_summary": "继续盖房子",
                            "topic_tag": "建筑进度",
                            "reply_guidance": "顺口继续聊盖房子",
                            "emotion": "happy",
                            "emotion_intensity": 0.5,
                            "is_novel": True,
                        },
                    )
                ],
            ),
            Response(success=True, content="观众甲来啦！今天继续把屋顶封上。", request_id="r_enter_1"),
        ]
    )
    agent = make_streamer_agent(
        {"mouth": {"enabled": False}},
        llm=llm,
        event_bus=bus,
        tool_registry=registry,
        clock=lambda: clock_now,
    )
    agent._register_tools()
    agent._subscribe_events()
    await bus.emit(
        CoreEvents.LIVE_STARTED,
        LiveStartedPayload(live_session_id=2, started_at_ms=clock_now),
        source="test",
    )
    await bus.wait_until_drained()
    agent.room_state.mark_welcomed(user_id="viewer_a", user_name="观众甲")

    res = await agent._execute_round(
        [
            RoomMessagePayload(
                message_type="enter",
                message_id="m_enter_rejoin",
                user=RoomMessageUser(id="viewer_a", name="观众甲"),
                content="",
                timestamp_ms=clock_now + 2_000,
            )
        ],
        forced=False,
        trigger_cause=TriggerCause(kind=TriggerKind.WINDOW_EXPIRED, source=TriggerSource.TICK),
    )
    await bus.wait_until_drained()

    assert res["speech"] == "今天继续把屋顶封上。"
    assert spoken_events == ["今天继续把屋顶封上。"]


@pytest.mark.parametrize(
    ("danmaku", "expected"),
    [
        ("主播你好！", True),
        ("我来了~", True),
        ("大家好呀", True),
        ("来报到啦", True),
        ("晚上好呀", True),
        ("哈喽哈喽", True),
        ("期末考考什么", False),
        ("怎么不理我", False),
        ("这个合成表怎么用", False),
        ("", False),
    ],
)
def test_looks_like_viewer_greeting_classifies_arrival_greetings(danmaku: str, expected: bool) -> None:
    """观众弹幕问候判据：问候/报到类内容命中，普通话题弹幕不命中——后者不获回礼豁免。"""
    assert looks_like_viewer_greeting(danmaku) is expected


async def test_session107_short_name_double_welcome_is_stripped_end_to_end() -> None:
    """场107 双迎形态回归：已欢迎观众发普通话题弹幕，规划器口播顺带简称欢迎句在出声前剥除。

    轻量欢迎通道 21:35:07 点名欢迎「超级邪恶老马」，9 秒后规划器在本意回复
    春河晴弹幕的发言里顺带「老马也来了，欢迎欢迎」——他的弹幕（问期末考）
    不是问候类内容，不获回礼豁免；口播的尾字双字简称命中已欢迎名单，
    欢迎分句与无名尾巴一并剥除，只剩回复本意的部分出声。
    """
    clock_now = 10_000
    bus = EventBus()
    spoken_events: List[str] = []

    async def _on_speech(_name: str, payload: StreamerSpeechPayload, _source: str) -> None:
        spoken_events.append(payload.text)

    bus.on(CoreEvents.STREAMER_SPEECH, _on_speech, model_class=StreamerSpeechPayload)
    registry = ToolRegistry()

    llm = FakeLLMManager(
        responses=[
            Response(
                success=True,
                content="",
                tool_calls=[
                    ToolCall(
                        id="c_ma_1",
                        name="streamer_reply",
                        arguments={
                            "target": "m_qing",
                            "topic_summary": "回复春河晴的抱怨",
                            "topic_tag": "弹幕互动",
                            "reply_guidance": "解释刚才被岩浆淹了一下",
                            "emotion": "neutral",
                            "emotion_intensity": 0.4,
                            "is_novel": True,
                        },
                    )
                ],
            ),
            Response(
                success=True,
                content="哟，老马也来了，欢迎欢迎。晴猫你怎么不理我，刚才被岩浆淹了一下人有点懵。",
                request_id="r_ma_1",
            ),
        ]
    )
    agent = make_streamer_agent(
        {"mouth": {"enabled": False}},
        llm=llm,
        event_bus=bus,
        tool_registry=registry,
        clock=lambda: clock_now,
    )
    agent._register_tools()
    agent._subscribe_events()
    await bus.emit(
        CoreEvents.LIVE_STARTED,
        LiveStartedPayload(live_session_id=1, started_at_ms=clock_now),
        source="test",
    )
    await bus.wait_until_drained()
    # 模拟 9 秒前进房欢迎通道已欢迎过超级邪恶老马
    agent.room_state.mark_welcomed(user_id="u_ma", user_name="超级邪恶老马")

    res = await agent._execute_round(
        [
            RoomMessagePayload(
                message_type="danmaku",
                message_id="m_ma",
                user=RoomMessageUser(id="u_ma", name="超级邪恶老马"),
                content="期末考考什么",
                timestamp_ms=clock_now + 1_000,
            ),
            RoomMessagePayload(
                message_type="danmaku",
                message_id="m_qing",
                user=RoomMessageUser(id="u_qing", name="春河晴"),
                content="怎么不理我",
                timestamp_ms=clock_now + 2_000,
            ),
        ],
        forced=False,
        trigger_cause=TriggerCause(kind=TriggerKind.WINDOW_EXPIRED, source=TriggerSource.TICK),
    )
    await bus.wait_until_drained()

    assert res["speech"] == "晴猫你怎么不理我，刚才被岩浆淹了一下人有点懵。"
    assert spoken_events == ["晴猫你怎么不理我，刚才被岩浆淹了一下人有点懵。"]
