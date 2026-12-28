"""对话连贯性：主播记得自己刚说过什么、看得到观众原话，并以第一人称理解游戏里正在做的事。

覆盖内存对话轮与落库行合并、reply 工具拿到本批弹幕、同步工具顺序、历史去重、叙事时间标注、
参考段（付费情境 / 手头的事 / 游戏聊天）与提示词守则。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agents.streamer import canonical
from src.agents.streamer.planner import Planner, PlannerConfig, PlannerEnv
from src.agents.streamer.planner_render import (
    Delegation,
    Intent,
    Relay,
    render_delegations,
    superseded_by_game_report,
)
from src.agents.streamer.timeline import GameEventBatch, PlayerNote
from src.agents.streamer.room_state import RoomState
from src.agents.streamer.tools.reply_tool import ReplyToolProvider, build_reply_tool_spec
from src.agents.streamer.trigger_cause import TriggerCause, TriggerKind, TriggerSource
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.live import LiveEndedPayload, LiveStartedPayload
from src.modules.events.payloads.room import RoomMessagePayload, RoomMessageUser
from src.modules.llm.payload import Response, ToolCall
from src.modules.storage.models.chat import LiveChatMessage
from src.modules.prompts import get_prompt_manager, reset_prompt_manager
from src.modules.tools.models import ToolExecutionResult, ToolInvocation, ToolSpec
from src.modules.tools.provider import make_provider_from_specs
from src.modules.tools.registry import ToolRegistry
from src.modules.tools.tasks import TaskRecords
from src.modules.utils.time_utils import now_ms
from src.modules.types.game_save import GameSave
from tests.agents.streamer.helpers import FakeRoundExecutor, make_streamer_agent
from tests.modules.tools.fakes import SavedGameProvider

# 登记（只读/驱动穿透，合并时进存量记录）：planner 段的替身是测试自建的真实 Planner
# 实例，个别用例直接驱动其内部组装件（planner._invoke_registry_tool）；公开接缝
# 补齐后清除。


@dataclass(frozen=True)
class FakeTurn:
    role: str
    content: str
    sender_name: str = ""
    message_type: str = "danmaku"
    message_id: str = ""


class _FakeSessionManager:
    def __init__(self, pk: Optional[int]) -> None:
        self.pk = pk

    async def resolve_pk(self) -> Optional[int]:
        return self.pk


class _FakeChatRepo:
    def __init__(self, rows: List[Dict[str, Any]]) -> None:
        self.rows = rows

    async def list_recent_live_chat(
        self, *, live_session_id: int, limit: Optional[int] = None
    ) -> List[LiveChatMessage]:
        return list(self.rows)


def _msg(text: str, mid: str, *, ts: int = 0, **kwargs: Any) -> RoomMessagePayload:
    extra: Dict[str, Any] = {"timestamp_ms": ts} if ts else {}
    kwargs.setdefault("message_type", "danmaku")
    kwargs.setdefault("user", RoomMessageUser(id="debug_调试观众", name="调试观众"))
    return RoomMessagePayload(content=text, message_id=mid, **kwargs, **extra)


def _agent(rows: List[LiveChatMessage], pk: Optional[int], speech: str):
    rounds = FakeRoundExecutor({"speech": speech})
    bus = EventBus()
    agent = make_streamer_agent(
        chat_repo=_FakeChatRepo(rows), session_manager=_FakeSessionManager(pk), round_executor=rounds, event_bus=bus
    )
    agent._subscribe_events()
    return agent, bus


async def _history(agent) -> list[tuple[str, str]]:
    return [(turn.role, turn.content) for turn in await agent._read_history()]


async def test_unopened_session_keeps_memory_turns_until_live_starts() -> None:
    """没开场次：主播问"要不要拉一下"，观众回"拉"时历史里有上一问一答；开播即清空。"""
    agent, bus = _agent([], None, "要不要现场拉一下给大家看？")
    result = await agent.debug_test_decision(batch=[{"nickname": "调试观众", "text": "麦麦会操作这个机器吗"}])
    assert result["success"] is True

    assert await _history(agent) == [("viewer", "麦麦会操作这个机器吗"), ("assistant", "要不要现场拉一下给大家看？")]
    first = (await agent._read_history())[0]
    assert canonical.turn_to_message(first)["content"].startswith("调试观众: 麦麦会操作这个机器吗")

    started = LiveStartedPayload(live_session_id=1, source="manual", started_at_ms=1)
    await bus.emit(CoreEvents.LIVE_STARTED, started, source="test")
    await bus.wait_until_drained()
    assert await _history(agent) == [], "开播清场：调试注入的未落库轮不再进历史"


async def test_live_start_keeps_delegations_the_records_still_runs() -> None:
    """开播前调试派的、上一场没走下播留下的委派，记录上还在做（含等定夺）就留着连同补充要求；
    已结算、查不到的清掉。已聊话题照旧清空。"""
    records = TaskRecords()
    records.register(
        task_id="d1", provider="minecraft", tool="delegate", initiator="streamer", executor="minecraft", source="agent"
    )
    records.register(
        task_id="d2",
        provider="text_adv",
        tool="delegate",
        initiator="streamer",
        executor="text_adv",
        status="waiting_for_decision",
        source="agent",
    )
    bus = EventBus()
    agent = make_streamer_agent(task_records=records, round_executor=FakeRoundExecutor({"speech": "好"}), event_bus=bus)
    agent._subscribe_events()
    workbench = agent._planner.workbench
    workbench.delegations["minecraft"] = Delegation(agent="minecraft", instruction="把屋顶封上", task_id="d1", at_ms=1)
    workbench.delegations["text_adv"] = Delegation(agent="text_adv", instruction="去塔顶", task_id="d2", at_ms=1)
    workbench.delegations["game_2048"] = Delegation(agent="game_2048", instruction="合到 512", task_id="d3", at_ms=1)
    workbench.recent_relays.append(Relay(at_ms=1, agent="minecraft", content="先补屋顶"))
    workbench.recent_relays.append(Relay(at_ms=1, agent="game_2048", content="往左合"))
    workbench.note_intent(Intent(at_ms=1, topic_summary="屋顶漏风", reply_guidance=""))

    started = LiveStartedPayload(live_session_id=1, source="manual", started_at_ms=1)
    await bus.emit(CoreEvents.LIVE_STARTED, started, source="test")
    await bus.wait_until_drained()

    assert set(workbench.delegations) == {"minecraft", "text_adv"}
    assert [relay.agent for relay in workbench.recent_relays] == ["minecraft"]
    assert list(workbench.recent_intents) == []


async def test_live_start_clears_previous_session_workbench() -> None:
    """上一场留下的手头的事、补充要求与已聊话题，新一场开播即清空，不当成刚发生的事。"""
    agent, bus = _agent([], None, "好")
    workbench = agent._planner.workbench
    workbench.delegations["minecraft"] = Delegation(
        agent="minecraft", instruction="把屋顶封上", task_id="deleg_1", at_ms=1, report_kind="escalation"
    )
    workbench.note_intent(Intent(at_ms=1, topic_summary="屋顶漏风", reply_guidance=""))
    workbench.recent_relays.append(Relay(at_ms=1, agent="minecraft", content="先补屋顶"))
    workbench.note_receipt("minecraft_glance", {"body": {}})

    started = LiveStartedPayload(live_session_id=1, source="manual", started_at_ms=1)
    await bus.emit(CoreEvents.LIVE_STARTED, started, source="test")
    await bus.wait_until_drained()

    assert workbench.delegations == {}
    assert list(workbench.recent_intents) == []
    assert list(workbench.recent_relays) == []
    assert workbench.round_receipts == []


async def test_live_start_and_end_clear_player_notes_left_over() -> None:
    """上一场末尾游戏里找她的玩家条目还在保留期内：新一场开播清掉，下播也清掉——不在新场次开头接
    上一场玩家的话、谢上一场送的礼。"""
    agent, bus = _agent([], None, "好")
    note = PlayerNote(
        who="玩家甲", said=False, line="[00:10 minecraft 动作] 玩家 玩家甲 朝我扔了 3 个钻石", timestamp_ms=now_ms()
    )
    planner = agent._planner

    await planner.plan([], game_batch=GameEventBatch(player_notes=(note,)))
    assert planner.recent_player_notes == (note,)
    await bus.emit(
        CoreEvents.LIVE_STARTED, LiveStartedPayload(live_session_id=1, source="manual", started_at_ms=1), "test"
    )
    await bus.wait_until_drained()
    assert planner.recent_player_notes == ()

    await planner.plan([], game_batch=GameEventBatch(player_notes=(note,)))
    assert planner.recent_player_notes == (note,)
    await bus.emit(CoreEvents.LIVE_ENDED, LiveEndedPayload(live_session_id=1, reason="手动结束"), source="test")
    await bus.wait_until_drained()
    assert planner.recent_player_notes == ()


async def test_switching_save_forgets_only_that_games_work() -> None:
    """MC 从老档经主菜单换到新档：MC 手头的事与补充要求清掉，别的游戏的、已聊话题保留；
    回主菜单再进同一个存档不算换。"""
    registry = ToolRegistry()
    game = SavedGameProvider("minecraft", GameSave(id="a", name="老档"))
    registry.register_provider(game)
    agent = make_streamer_agent(tool_registry=registry, round_executor=FakeRoundExecutor({"speech": "好"}))
    workbench = agent._planner.workbench
    agent._sync_current_saves()
    workbench.delegations["minecraft"] = Delegation(agent="minecraft", instruction="把屋顶封上", task_id="d1", at_ms=1)
    workbench.delegations["text_adv"] = Delegation(agent="text_adv", instruction="去塔顶", task_id="d2", at_ms=1)
    workbench.recent_relays.append(Relay(at_ms=1, agent="minecraft", content="先补屋顶"))
    workbench.recent_relays.append(Relay(at_ms=1, agent="text_adv", content="带上灯"))
    workbench.note_intent(Intent(at_ms=1, topic_summary="屋顶漏风", reply_guidance=""))

    game.save = GameSave()
    agent._sync_current_saves()
    game.save = GameSave(id="a", name="老档")
    agent._sync_current_saves()
    assert set(workbench.delegations) == {"minecraft", "text_adv"}

    game.save = GameSave()
    agent._sync_current_saves()
    game.save = GameSave(id="b", name="新档")
    agent._sync_current_saves()

    assert set(workbench.delegations) == {"text_adv"}
    assert [relay.agent for relay in workbench.recent_relays] == ["text_adv"]
    assert len(workbench.recent_intents) == 1


@pytest.mark.parametrize(
    ("records_status", "kept"),
    [("running", True), ("waiting_for_decision", True), ("succeeded", False)],
)
async def test_switching_save_keeps_only_the_task_the_game_is_still_on(records_status: str, kept: bool) -> None:
    """换存档时先问委派记录：MC 的委派还在做（含等定夺）就连同补充要求留着——游戏 Agent 会自己看
    眼前再决定接着做还是上报；已结算（终态从委派记录移除）的清掉。"""
    records = TaskRecords()
    records.register(
        task_id="d1", provider="minecraft", tool="delegate", initiator="streamer", executor="minecraft", source="agent"
    )
    records.update("d1", records_status)
    registry = ToolRegistry()
    game = SavedGameProvider("minecraft", GameSave(id="a", name="老档"))
    registry.register_provider(game)
    agent = make_streamer_agent(
        tool_registry=registry, task_records=records, round_executor=FakeRoundExecutor({"speech": "好"})
    )
    workbench = agent._planner.workbench
    agent._sync_current_saves()
    workbench.delegations["minecraft"] = Delegation(agent="minecraft", instruction="把屋顶封上", task_id="d1", at_ms=1)
    workbench.recent_relays.append(Relay(at_ms=1, agent="minecraft", content="先补屋顶"))

    game.save = GameSave(id="b", name="新档")
    agent._sync_current_saves()

    assert ("minecraft" in workbench.delegations) is kept
    assert [relay.agent for relay in workbench.recent_relays] == (["minecraft"] if kept else [])


async def test_open_session_merges_only_unpersisted_turns_by_time() -> None:
    """开着场次：调试注入的观众消息按时刻并入 live_chat 行；已落库的发言与正常弹幕不重复记。"""
    row = LiveChatMessage(
        id=1,
        live_session_id=7,
        timestamp_ms=2000,
        sender_role="assistant",
        content="要不要现场拉一下？",
        sender_name="主播",
        message_type="speak",
        message_id=None,
    )
    agent, _ = _agent([row], 7, "要不要现场拉一下？")
    debug = [_msg("麦麦会操作这个机器吗", "d1", ts=1000)]
    await agent._execute_round(
        debug,
        forced=True,
        trigger_cause=TriggerCause(kind=TriggerKind.DASHBOARD_DEBUG, source=TriggerSource.DASHBOARD),
        batch_persisted=False,
    )
    assert await _history(agent) == [("viewer", "麦麦会操作这个机器吗"), ("assistant", "要不要现场拉一下？")]

    agent, _ = _agent([], 7, "好嘞")
    await agent._execute_round(
        [_msg("拉", "m1", ts=1000)],
        forced=False,
        trigger_cause=TriggerCause(kind=TriggerKind.WINDOW_EXPIRED),
    )
    # 正常弹幕经 room.message 落库链路（批次持久），不重复补记进未落库轮
    assert await _history(agent) == []


def test_trim_batch_echo_drops_only_tail_copy_of_batch() -> None:
    history = [
        FakeTurn(role="viewer", content="拉", message_id="old"),
        FakeTurn(role="assistant", content="要不要拉一下？"),
        FakeTurn(role="viewer", content="拉", message_id="m1"),
    ]
    trimmed = canonical.trim_batch_echo(history, [_msg("拉", "m1")])
    assert [turn.content for turn in trimmed] == ["拉", "要不要拉一下？"]


@pytest.mark.parametrize(
    ("history", "batch", "expected_contents"),
    [
        # 弹幕落库后 115ms 穿插 enter_welcome（assistant 行）：保留 assistant 且精准剔除同 message_id 弹幕
        (
            [
                FakeTurn(role="viewer", content="早安呀", sender_name="观众甲", message_id="m0"),
                FakeTurn(role="viewer", content="主播你好", sender_name="观众甲", message_id="m1"),
                FakeTurn(role="assistant", content="欢迎观众甲来直播间呀！", message_type="speak"),
            ],
            [_msg("主播你好", "m1", user=RoomMessageUser(id="viewer_a", name="观众甲"))],
            ["早安呀", "欢迎观众甲来直播间呀！"],
        ),
        # 无 message_id 时穿插 assistant 行：按同角色用户文本匹配剔除，且不误伤更早一轮同文历史
        (
            [
                FakeTurn(role="viewer", content="666", sender_name="观众甲", message_id=""),
                FakeTurn(role="assistant", content="谢谢夸奖", message_type="speak"),
                FakeTurn(role="viewer", content="666", sender_name="观众甲", message_id=""),
                FakeTurn(role="assistant", content="欢迎观众乙进来坐！", message_type="speak"),
            ],
            [_msg("666", "", user=RoomMessageUser(id="viewer_a", name="观众甲"))],
            ["666", "谢谢夸奖", "欢迎观众乙进来坐！"],
        ),
        # 无 message_id 且不同观众发同文：仅剔同昵称回显，保留另一位观众的原话
        (
            [
                FakeTurn(role="viewer", content="冲呀", sender_name="观众甲", message_id=""),
                FakeTurn(role="assistant", content="欢迎观众乙！", message_type="speak"),
            ],
            [_msg("冲呀", "", user=RoomMessageUser(id="viewer_b", name="观众乙"))],
            ["冲呀", "欢迎观众乙！"],
        ),
        # 超出末尾 8 条短窗口的更早同文无 ID 历史不被误删
        (
            [
                FakeTurn(role="viewer", content="你好", sender_name="观众甲", message_id=""),
                *(FakeTurn(role="assistant", content=f"填充发言{i}", message_type="speak") for i in range(8)),
            ],
            [_msg("你好", "", user=RoomMessageUser(id="viewer_a", name="观众甲"))],
            ["你好", *(f"填充发言{i}" for i in range(8))],
        ),
    ],
)
def test_trim_batch_echo_handles_interleaved_assistant_and_tail_window(
    history: List[FakeTurn],
    batch: List[RoomMessagePayload],
    expected_contents: List[str],
) -> None:
    """历史末尾短窗口内穿插 assistant 消息不阻断去重，且只精准剔除本批重复观众消息。"""
    trimmed = canonical.trim_batch_echo(history, batch)
    assert [turn.content for turn in trimmed] == expected_contents


# Planner


def _planner(
    registry: Any = None, reply_provider: Any = None, responses: Optional[List[Response]] = None, llm: Any = None
) -> Planner:
    llm = llm or MagicMock()
    llm.generate = AsyncMock(side_effect=responses or [])
    prompt = MagicMock()
    prompt.render = MagicMock(return_value="SYSTEM")
    if registry is None:
        registry = MagicMock()
        registry.list_tools = MagicMock(return_value=[])
    return Planner(
        config=PlannerConfig(planner_max_steps=3),
        llm_service=llm,
        prompt_service=prompt,
        room_state=RoomState(),
        tool_registry=registry,
        env=PlannerEnv(reply_provider_factory=lambda: reply_provider or MagicMock()),
    )


def _delegation_registry(result: ToolExecutionResult) -> ToolRegistry:
    """真注册表 + framework_delegate 桩：委派状态迁移经工作台公开动词直测，不绕行 mock。"""
    registry = ToolRegistry()

    async def _invoke(_invocation: ToolInvocation) -> ToolExecutionResult:
        return result

    # provider 留空（匿名工具）：全名即工具名，与生产里 framework_delegate 的调用名一致
    spec = ToolSpec(name="framework_delegate", description="", kind="sync", provider="")
    registry.register_provider(make_provider_from_specs("", [(spec, _invoke)]))
    return registry


def _capture_references(planner: Planner, llm: Any) -> List[str]:
    """把每次推理请求的最后一条消息（参考段）记下来，模型一律不说话。"""
    references: List[str] = []

    async def _generate(messages: List[dict], **_: Any) -> Response:
        references.append(messages[-1]["content"])
        # 协议约定：不想开口时直接空响应结束本轮；纯文本不代表发言出口
        return Response(success=True, content="")

    llm.generate = AsyncMock(side_effect=_generate)
    return references


async def test_reply_runs_last_and_holds_round_batch() -> None:
    """模型把 reply 写在环节切换前面：环节切换先执行；本批弹幕随 attachment
    交给 reply 调用（材料生命周期 = 调用生命周期，Provider 无槽位残留）。"""
    invoked: List[str] = []
    seen_batches: List[List[str]] = []

    async def _generate_reply(*, plan: Any, batch: List[Any], **_: Any) -> Dict[str, Any]:
        seen_batches.append([m.content for m in batch])
        return {"speech": "下一个环节！", "emotion": {"name": "happy", "intensity": 0.5}, "metadata": {}}

    replier = MagicMock()
    replier.generate = AsyncMock(side_effect=_generate_reply)
    provider = ReplyToolProvider(replier=replier)

    async def _invoke(invocation: ToolInvocation) -> ToolExecutionResult:
        invoked.append(invocation.tool_name)
        if invocation.tool_name == "streamer_reply":
            return await provider.invoke(invocation)
        return ToolExecutionResult(tool_name=invocation.tool_name, success=True, structured_content={"ok": True})

    registry = MagicMock()
    registry.list_tools = MagicMock(return_value=[])
    registry.invoke = AsyncMock(side_effect=_invoke)
    step = Response(
        success=True,
        content="",
        tool_calls=[
            ToolCall(id="c1", name="streamer_reply", arguments={"topic_summary": "切环节", "is_novel": True}),
            ToolCall(id="c2", name="rundown_control", arguments={"action": "next"}),
        ],
    )
    outcome = await _planner(registry, provider, [step]).plan([_msg("拉", "m1")])

    assert outcome.replied is True
    assert invoked == ["rundown_control", "streamer_reply"]
    assert seen_batches == [["拉"]]
    # 弹幕批随调用单一次性传入：Provider 上不再有跨调用槽位
    assert not hasattr(provider, "_round_batch")


async def test_forced_debug_batch_is_not_labeled_as_paid() -> None:
    """控制台点名必答但没人付费：情境不说 SC，也不能写成"运营"（否则会被降级成仅供参考的建议）。"""
    llm = MagicMock()
    planner = _planner(llm=llm)
    references = _capture_references(planner, llm)
    await planner.plan([_msg("拉", "m1")], forced=True)
    await planner.plan([_msg("冲", "m2", message_type="super_chat")], forced=True)

    debug_ref, paid_ref = references
    assert "控制台以观众身份点名" in debug_ref and "当成观众的要求认真对待" in debug_ref
    assert "运营" not in debug_ref and "付费点名" not in debug_ref
    assert "含付费消息：SC" in paid_ref


async def test_registry_observation_keeps_one_copy_of_duplicated_json_body() -> None:
    # 登记（驱动穿透）：registry 替身由测试持有并直接改写 invoke 行为；
    # _invoke_registry_tool 是 Planner 的内部组装件，公开接缝补齐后清除。
    structured = {"health": 20.0, "position": {"x": -86, "y": 105, "z": 27}}
    registry = MagicMock()
    registry.list_tools = MagicMock(return_value=[])
    planner = _planner(registry=registry)

    async def _observe(content: str) -> dict:
        registry.invoke = AsyncMock(
            return_value=ToolExecutionResult(
                tool_name="x", success=True, structured_content=structured, content=content
            )
        )
        return json.loads(await planner._invoke_registry_tool("x_tool", {}))

    duplicated = await _observe(json.dumps(structured))
    assert "content" not in duplicated and duplicated["health"] == 20.0
    assert (await _observe("附近有一块写着蜂房的牌子"))["content"] == "附近有一块写着蜂房的牌子"


async def test_planner_sees_what_it_is_doing_in_game_until_reported() -> None:
    """开始做事后每轮都看得到手上的原话与进展，做完或卡住后随之改变，且全程第一人称。

    实测主播看不到自己正在做什么，就把每条弹幕都改派成新目标；写成"交给谁"又会对观众说"活已经派下去了"。
    状态迁移经工作台公开动词直测：委派受理走 handle，游戏上报走 note_game_report。
    """
    llm = MagicMock()
    planner = _planner(
        registry=_delegation_registry(
            ToolExecutionResult(
                tool_name="framework_delegate",
                success=True,
                structured_content={"accepted": True, "task_id": "deleg_1", "executor": "minecraft"},
            )
        ),
        llm=llm,
    )
    references = _capture_references(planner, llm)
    instruction = "从 AE 请求一块铁板放到置物台上，用机器做一个蜂蜜胶"

    observation = await planner.workbench.handle(
        "framework_delegate",
        {"agent": "minecraft", "instruction": instruction},
        source_dialogue=[{"role": "user", "content": "调试观众: 铁板！放到置物台上！"}],
    )
    assert json.loads(observation)["accepted"] is True
    await planner.plan([_msg("快点呀", "m1")])
    work = references[-1].split("【我手头在游戏里做的事】\n", 1)[1].split("\n\n", 1)[0]
    # 任务号是游戏侧内部标识，注入前转成"一个任务"，原话保留
    assert f"在 minecraft 里开始做一个任务：{instruction}" in work and "还在做，还没做完" in work
    assert "[来源对话" not in references[-1]
    assert not any(word in work for word in ("交给", "身体", "委派"))

    for kind, phrase in (
        ("undelivered", "游戏那边在刚刚停了，没交付结果，做没做完不确定"),
        ("escalation", "卡住了，正等我和观众一起定夺"),
        ("delivery", "做完，结果见游戏记录"),
    ):
        planner.workbench.note_game_report("minecraft", kind, ["deleg_1"])
        await planner.plan([_msg("怎么样了", "m2")])
        assert phrase in references[-1]


async def test_game_report_only_settles_the_delegation_it_names() -> None:
    """游戏上报按任务号对上手头那件：上一件的迟到上报不改写新派的这件；停了没交付只认点名到这件的，
    已经交付的不降级成"做没做完不确定"（交付后被计时叫醒的新任务停下，不能把做完的活改写掉）。"""
    accepted = ToolExecutionResult(
        tool_name="framework_delegate",
        success=True,
        structured_content={"accepted": True, "task_id": "deleg_2", "executor": "minecraft"},
    )
    planner = _planner(registry=_delegation_registry(accepted))
    await planner.workbench.handle(
        "framework_delegate", {"agent": "minecraft", "instruction": "把门装好"}, source_dialogue=[]
    )
    workbench = planner.workbench
    current = workbench.delegations["minecraft"]
    assert current.task_id == "deleg_2"

    workbench.note_game_report("minecraft", "delivery", ["deleg_1"])
    workbench.note_game_report("minecraft", "undelivered")
    assert current.report_kind == "", "上一件的迟到交付、没点名哪件的停了没交付都不改写手头这件"

    workbench.note_game_report("minecraft", "delivery", ["deleg_2"])
    workbench.note_game_report("minecraft", "undelivered", ["deleg_2"])
    assert current.report_kind == "delivery"


async def test_my_answer_clears_the_stuck_mark_so_later_reports_update_it() -> None:
    """卡住等定夺后我递话回答了：卡住的标记清掉、回到还在做；游戏接着做又没交付就停，照常记成停了没交付，
    不会一直显示"正等我和观众一起定夺"。卡住之前说的进展仍算被那次上报覆盖。"""
    results = {
        "framework_delegate": ToolExecutionResult(
            tool_name="framework_delegate",
            success=True,
            structured_content={"accepted": True, "task_id": "deleg_1", "executor": "minecraft"},
        ),
        "framework_prompt": ToolExecutionResult(
            tool_name="framework_prompt",
            success=True,
            structured_content={"delivered": True, "executor": "minecraft"},
        ),
    }
    registry = ToolRegistry()

    async def _invoke(invocation: ToolInvocation) -> ToolExecutionResult:
        return results[invocation.tool_name]

    specs = [ToolSpec(name=name, description="", kind="sync", provider="") for name in results]
    registry.register_provider(make_provider_from_specs("", [(spec, _invoke) for spec in specs]))
    planner = _planner(registry=registry)
    workbench = planner.workbench
    await workbench.handle("framework_delegate", {"agent": "minecraft", "instruction": "烧点铁锭"}, source_dialogue=[])
    current = workbench.delegations["minecraft"]
    workbench.note_game_report("minecraft", "escalation", ["deleg_1"])
    stuck_ms = current.reported_ms
    said_before = Intent(at_ms=stuck_ms, topic_summary="在烧铁锭", reply_guidance="")

    await workbench.handle("framework_prompt", {"agent": "minecraft", "content": "去砍树吧"}, source_dialogue=[])
    assert current.report_kind == "", "我答过了，不再是卡着等定夺"
    assert superseded_by_game_report(said_before, workbench.delegations), "卡住之前说的进展仍算被覆盖"

    workbench.note_game_report("minecraft", "undelivered", ["deleg_1"])
    assert current.report_kind == "undelivered"


def test_planner_prompt_hands_over_objective_brief_not_draft() -> None:
    """发言交接契约：topic_summary/reply_guidance 是任务书不是台词草稿——客观状态 + 方向与她的态度；示例不在场。

    实测虚构剧情根因：planner 以主播身份写出带腔调的台词草稿，replier 退化为扩写草稿——所以事实部分
    仍须客观、两段都禁第一人称与台词草稿。线上回放里有人味的台词又几乎都来自指引里写的态度
    （"带点疲惫的自嘲"），所以态度与语气正式归回复指引，但只针对已有事实、不夹带新事实。
    去原文示例（2026-11-05 拍板）：正误对照保留形态描述，成品句不进场——实测成品句会被逐字
    复读：场次 54 有 48/162 条指导语复读示范的"对 X 这件事"框架、31% 默认自嘲。
    成品句示例不在场由 tests/agents/test_prompt_rules.py 守护。
    """
    # 工具参数描述与提示词契约对齐：reply_guidance 是方向 + 可选场景说明，不再要 Planner 替她定态度
    props = build_reply_tool_spec().parameters_schema["properties"]
    guidance_desc = props["reply_guidance"]["description"]
    assert "方向 +（需要时）一句场景说明" in guidance_desc
    assert "一个态度" not in guidance_desc and "不替她定态度" in guidance_desc
    # is_novel 工具描述保留【冷场】行的素材例外：提示词的素材门放宽（不只冷场可用）后，
    # 这条仍是其真子集，不逼模型在冷场轮对素材发言自填 is_novel=false
    novel_desc = props["is_novel"]["description"]
    assert "【冷场】" in novel_desc and "冷场可聊素材" in novel_desc


def test_planner_prompt_names_the_reply_tool_as_registered() -> None:
    """提示词里写的说话工具名就是工具列表里的名字：写成短名 `reply`，模型会照抄去调、找不到工具，
    白跑一轮决策（真实场次里一场出过 4 次）。"""
    reset_prompt_manager()
    try:
        prompt = get_prompt_manager().render(
            "amaidesu_planner_react",
            bot_name="麦麦",
            personality="活泼",
            behavior_style="积极互动",
            boundaries_rule="",
            inside_jokes="",
            game_rules="",
            social_fact_step="",
        )
    finally:
        reset_prompt_manager()
    full_name = build_reply_tool_spec().full_name
    assert f"`{full_name}`" in prompt
    assert "`reply`" not in prompt


@pytest.mark.asyncio
async def test_planner_reference_shows_private_game_chat_block() -> None:
    """私聊随本回合批次单独成段进参考块（不进对话历史），主动窗情境说明不再只写冷场/定时。"""
    llm = MagicMock()
    planner = _planner(llm=llm)
    references = _capture_references(planner, llm)
    await planner.plan(
        [],
        proactive=True,
        game_batch=GameEventBatch(
            events=("[20:01 minecraft] 玩家 Steve：麦麦你在干嘛呀",),
            fresh_chat=("[20:01 minecraft] 玩家 Steve：麦麦你在干嘛呀",),
            private_chat=("[minecraft] 玩家 Steve（私聊，只发给我）：悄悄跟你说个事",),
        ),
    )
    assert "【私密游戏聊天】" in references[-1] and "悄悄跟你说个事" in references[-1]
    assert "游戏里有新动静" in references[-1]


@pytest.mark.asyncio
async def test_planner_reference_names_players_waiting_for_an_in_game_reply() -> None:
    """本回合有玩家在游戏公屏跟她说话：参考段点出是谁、提醒在游戏里回（第 58 场玩家问"你有皮革吗"，她只在直播里说）。
    只冲她做动作、没开口的玩家不算；同一位玩家说了几句只点一次名。"""
    llm = MagicMock()
    planner = _planner(llm=llm)
    references = _capture_references(planner, llm)
    notes = (
        PlayerNote(who="玩家甲", said=True, line="[22:44 minecraft 游戏公屏] 玩家 玩家甲：那你有皮革吗"),
        PlayerNote(who="玩家甲", said=True, line="[22:44 minecraft 游戏公屏] 玩家 玩家甲：要做书"),
        PlayerNote(who="玩家乙", said=False, line="[22:44 minecraft 动作] 玩家 玩家乙 看着我蹲起 2 下"),
    )

    await planner.plan([], proactive=True, game_batch=GameEventBatch(player_notes=notes))
    await planner.plan([], proactive=True, game_batch=GameEventBatch(player_notes=notes[2:]))

    assert "【游戏公屏近期发言】玩家 玩家甲（在游戏里，听不到直播）" in references[0]
    assert "在游戏里回一句" in references[0] and "玩家乙" not in references[0]
    assert "【游戏公屏近期发言】" not in references[1]


@pytest.fixture
def prompts():
    reset_prompt_manager()
    yield get_prompt_manager()
    reset_prompt_manager()


def test_delegation_rendering_merges_machine_status_and_stall_age() -> None:
    """委派状态行合并机器记录：在途按记录时间戳提示没有新进展，停滞打标直说，交付语仍在。"""
    now = now_ms()
    delegations = {
        "minecraft": Delegation(agent="minecraft", instruction="挖石料", task_id="deleg_1", at_ms=now - 60_000)
    }

    def render(record: Optional[Dict[str, Any]], *, bind: bool = True) -> str:
        provider = (lambda task_id: record) if bind else None
        return render_delegations(delegations, provider, now)

    # 记录已终态移除（撤单或下播结算后、交付语未到）：保底说已了结
    assert "记录上已了结" in render(None)

    # 记录在途、刚刷新：普通"还在做"
    assert "还在做，还没做完" in render({"status": "running", "updated_at_ms": now - 30_000, "snapshot": {}})

    # 记录 5 分钟没刷新：提示没有新进展（数据来自记录时间戳）
    assert "没有新进展" in render({"status": "running", "updated_at_ms": now - 5 * 60_000, "snapshot": {}})

    # 游戏侧停滞打标：直说停着没动静
    stalled = render(
        {"status": "running", "updated_at_ms": now - 30_000, "snapshot": {"stalled_goals": {"1": "maicraft:gather"}}}
    )
    assert "停着没动静" in stalled and "maicraft:gather" in stalled

    # 游戏侧进展备注（批内某目标收尾一步）：委派还在途，只说有一步收尾
    noted = render(
        {
            "status": "running",
            "updated_at_ms": now - 30_000,
            "snapshot": {"game_progress_notes": ["游戏目标 41（maicraft:design）done：读了小屋成层图"]},
        }
    )
    assert "还在做，游戏那边有一步有结果了" in noted and "读了小屋成层图" in noted
    # 备注抬头的目标编号与能力名不进主播上下文
    assert "游戏目标" not in noted and "maicraft:design" not in noted

    # 记录等定夺：渲染停着等主意
    assert "停着等我和观众拿主意" in render(
        {"status": "waiting_for_decision", "updated_at_ms": now - 60_000, "snapshot": {}}
    )

    # LLM 交付语后到：仍以交付语显示（终态条目已从委派记录移除，机器记录查不到）
    delegations["minecraft"].report_kind = "delivery"
    delegations["minecraft"].reported_ms = now - 10_000
    assert "做完" in render(None)

    # 未绑定状态查询（缺 task_records）：降级回只有交付语的渲染
    assert "做完" in render(None, bind=False)
