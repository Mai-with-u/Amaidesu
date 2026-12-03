"""准备下播轮：进入/取消各触发一轮强制决策、情境文案区分两段、常规轮持续注入提示行、
结束工具在准备下播中可用且本轮收场后才结束场次、in_wrapup 的场次不再跑道别轮。

链路用真实的场次管理器与事件总线串起来：运营经 ``start_wrapup`` 进入准备下播，
主播 Agent 收到 ``live.wrapup.started`` 触发进入轮，Planner 在这一轮里调用
``streamer_end_session`` 与发言工具，本轮台词派发与补记完成后 Agent 才调场次
管理器结束场次——``live.ended`` 带 ``in_wrapup=True``，道别轮不再跑。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, List
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agents.streamer.planner import RoundOutcome
from src.agents.streamer.streamer_agent import StreamerAgent
from src.agents.streamer.trigger_cause import TriggerCause, TriggerKind, TriggerSource, TriggerWrapupPhase
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.live import LiveEndedPayload
from src.modules.events.payloads.planner import PlannerDecisionPayload
from src.modules.events.payloads.speech import StreamerSpeechPayload
from src.modules.llm.payload import Response, ToolCall
from src.modules.session.manager import LiveSessionManager
from src.modules.storage.database import SQLiteDatabase
from src.modules.tools import ToolRegistry
from tests.agents.streamer.helpers import make_streamer_agent, stub_prompt
from tests.config.helpers import wait_until

FAREWELL = "今天就播到这儿啦，大家早点休息！"

# 直接驱动 live.ended 回调的登记：与 test_signoff_round 同款——被测回调是私有的，
# 但其事实源（live.ended 事件）已由场次管理器测试覆盖，这里只验证载荷分支


def _planner_step(*calls: ToolCall) -> Response:
    return Response(success=True, content="", tool_calls=list(calls))


def _reply_call(topic: str = "准备下播", guidance: str = "把收尾的话说出来") -> ToolCall:
    args = {"topic_summary": topic, "reply_guidance": guidance, "is_novel": True}
    return ToolCall(id="call_reply", name="streamer_reply", arguments=args)


def _end_session_call() -> ToolCall:
    return ToolCall(id="call_end", name="streamer_end_session", arguments={})


def _routed_llm(planner_steps: List[Response]) -> MagicMock:
    """按档位分流：Planner 依次取预置步骤，回复器固定回收尾的话。"""
    llm = MagicMock()

    async def _generate(*args: Any, **kwargs: Any) -> Response:
        if kwargs.get("profile") == "planner":
            return planner_steps.pop(0)
        return Response(success=True, content=FAREWELL)

    llm.generate = AsyncMock(side_effect=_generate)
    return llm


def _planner_requests(llm: MagicMock) -> List[str]:
    return [str(call.args[0]) for call in llm.generate.await_args_list if call.kwargs.get("profile") == "planner"]


@dataclass
class _WrapupStack:
    store: SQLiteDatabase
    bus: EventBus
    manager: LiveSessionManager
    ended: List[LiveEndedPayload] = field(default_factory=list)
    speeches: List[StreamerSpeechPayload] = field(default_factory=list)
    decided: asyncio.Event = field(default_factory=asyncio.Event)


@pytest.fixture
async def wrapup_stack(store: SQLiteDatabase) -> AsyncIterator[_WrapupStack]:
    bus = EventBus()
    manager = LiveSessionManager(store.sessions, store.chat, bus, platform="bilibili", room_id="room")
    await manager.start()
    stack = _WrapupStack(store=store, bus=bus, manager=manager)

    async def _on_ended(event_name: str, payload: LiveEndedPayload, source: str) -> None:
        del event_name, source
        stack.ended.append(payload)

    async def _on_speech(event_name: str, payload: StreamerSpeechPayload, source: str) -> None:
        del event_name, source
        stack.speeches.append(payload)

    async def _on_decision(event_name: str, payload: PlannerDecisionPayload, source: str) -> None:
        del event_name, payload, source
        stack.decided.set()

    bus.on(CoreEvents.LIVE_ENDED, _on_ended, model_class=LiveEndedPayload)
    bus.on(CoreEvents.STREAMER_SPEECH, _on_speech, model_class=StreamerSpeechPayload)
    bus.on(CoreEvents.PLANNER_DECISION, _on_decision, model_class=PlannerDecisionPayload)
    try:
        yield stack
    finally:
        await bus.cleanup()


async def _started_agent(stack: _WrapupStack, llm: MagicMock) -> StreamerAgent:
    agent = make_streamer_agent(
        {"background": {"enabled": False}, "mouth": {"enabled": False}},
        llm=llm,
        prompt=stub_prompt(),
        event_bus=stack.bus,
        tool_registry=ToolRegistry(),
        chat_repo=stack.store.chat,
        session_manager=stack.manager,
    )
    await agent.start()
    return agent


async def test_wrapup_started_round_can_end_session_after_dispatch(wrapup_stack: _WrapupStack) -> None:
    """进入轮：情境为进入收尾；她在这一轮调用结束工具与发言，本轮收场后场次才结束，
    live.ended 带 in_wrapup=True 且不再跑道别轮（Planner 只被这一轮调用）。"""
    stack = wrapup_stack
    llm = _routed_llm(
        [
            _planner_step(_end_session_call()),
            _planner_step(_reply_call()),
        ]
    )
    agent = await _started_agent(stack, llm)
    try:
        pk = await stack.manager.open_session(kind="live", title="准备下播")
        await wait_until(agent.is_live_active, what="开播回调跑完")

        ok, detail = await stack.manager.start_wrapup()
        assert ok is True
        # 等进入轮的决策收场（结束请求在本轮收场时才落），再等场次真的结束
        await asyncio.wait_for(stack.decided.wait(), timeout=10)
        await wait_until(lambda: stack.manager.active_pk is None, what="收场后场次结束")
        await wait_until(lambda: len(stack.ended) == 1, what="live.ended 送达")
        await wait_until(lambda: len(stack.speeches) == 1, what="收尾句派发")
    finally:
        await agent.stop()

    first, second = _planner_requests(llm)
    assert "本场进入收尾阶段" in first, "进入轮带进入收尾情境"
    assert "streamer_end_session" in first or "streamer_end_session" in second
    assert [speech.text for speech in stack.speeches] == [FAREWELL], "同一轮的收尾句照常派发"
    ended = stack.ended[0]
    assert ended.live_session_id == pk
    assert ended.in_wrapup is True, "结束那一刻处于准备下播中"
    assert ended.reason == "主播收尾后结束"
    assert len(_planner_requests(llm)) == 2, "in_wrapup 的场次不再跑道别轮：只有进入轮的两次 Planner 调用"


async def test_wrapup_cancel_round_and_persistent_line_in_regular_rounds(wrapup_stack: _WrapupStack) -> None:
    """取消轮情境与进入轮不同；准备下播期间的常规轮持续注入提示行；取消后场次照常进行。"""
    stack = wrapup_stack
    llm = _routed_llm(
        [
            _planner_step(_reply_call(topic="进入收尾", guidance="说收尾的话")),
            _planner_step(_reply_call(topic="常规回合", guidance="接着聊")),
            _planner_step(_reply_call(topic="取消收尾", guidance="说直播继续")),
        ]
    )
    agent = await _started_agent(stack, llm)
    try:
        pk = await stack.manager.open_session(kind="live", title="准备下播")
        await wait_until(agent.is_live_active, what="开播回调跑完")

        ok, _ = await stack.manager.start_wrapup()
        assert ok is True
        await asyncio.wait_for(stack.decided.wait(), timeout=10)
        stack.decided.clear()

        # 准备下播期间的常规轮：持续注入提示行
        await agent.debug_test_decision(batch=[{"nickname": "阿杰", "text": "还播多久呀"}])
        await asyncio.wait_for(stack.decided.wait(), timeout=10)
        stack.decided.clear()

        ok, _ = await stack.manager.cancel_wrapup()
        assert ok is True
        await asyncio.wait_for(stack.decided.wait(), timeout=10)
        await wait_until(lambda: stack.manager.wrapup_active_pk is None, what="取消后状态位清零")
    finally:
        await agent.stop()

    reqs = _planner_requests(llm)
    assert any("本场进入收尾阶段" in r for r in reqs), "进入轮带进入收尾情境"
    assert any("【准备下播】本场正处于准备下播阶段" in r for r in reqs), "常规轮持续注入准备下播提示行"
    assert any("已取消" in r for r in reqs), "取消轮带取消情境"
    # 三段情境互不混入同一次请求（每回合只按当前相位注入一段）
    assert not any("本场进入收尾阶段" in r and "已取消" in r for r in reqs)
    assert not any("【准备下播】本场正处于准备下播阶段" in r and "已取消" in r for r in reqs)
    assert stack.manager.active_pk == pk, "取消后场次照常进行"
    assert stack.ended == [], "取消不结束场次"


async def test_live_ended_in_wrapup_skips_signoff_round(store: SQLiteDatabase) -> None:
    """in_wrapup=True 的 live.ended：不触发道别轮（她已在收尾轮说过收场的话），清场照常。"""
    bus = EventBus()
    planner = MagicMock()
    planner.plan = AsyncMock(
        return_value=RoundOutcome(
            replied=True,
            topic_summary="收播道别",
            reply_guidance="说再见",
            reply_payload={"speech": FAREWELL, "emotion": {"name": "happy", "intensity": 0.6}},
        )
    )
    agent = make_streamer_agent(
        {"background": {"enabled": False}, "mouth": {"enabled": False}},
        llm=MagicMock(),
        planner=planner,
        event_bus=bus,
    )
    await agent.start()
    try:
        await agent._on_live_ended(
            "live.ended",
            LiveEndedPayload(live_session_id=9, in_wrapup=True, ended_at_ms=9_000, duration_ms=8_000),
            "test",
        )
        await bus.wait_until_drained()
    finally:
        await agent.stop()
        await bus.cleanup()

    planner.plan.assert_not_awaited(), "in_wrapup=True 不跑道别轮"


async def test_end_request_is_round_scoped_concurrent_regular_round_cannot_consume(
    wrapup_stack: _WrapupStack,
) -> None:
    """结束请求是轮内私有的回归测试：收尾轮登记结束请求后，在飞并发的常规轮完成
    不得消费它结束场次；只有登记它的收尾轮自己的轮尾消费。

    旧实现把结束请求记在实例属性上：收尾轮的工具回调置位后，若并发常规轮先跑完
    轮尾，会抢先把请求消费掉——常规轮收场触发结束、收尾句反被作废。改轮内上下文
    变量后，常规轮读到的恒为 False。
    """
    stack = wrapup_stack
    # 收尾轮停在第二个决策步（已登记结束请求、尚未跑完轮尾），闸门攥在测试手里
    gate = asyncio.Event()
    wrapup_end_step = _planner_step(_end_session_call())
    wrapup_reply_step: Any = (_planner_step(_reply_call(topic="收尾的话", guidance="说收尾的话")), gate)
    regular_step = _planner_step(_reply_call(topic="常规回合", guidance="接着聊"))
    planner_queue: List[Any] = [wrapup_end_step, wrapup_reply_step]
    llm = MagicMock()

    async def _generate(*args: Any, **kwargs: Any) -> Response:
        if kwargs.get("profile") != "planner":
            return Response(success=True, content=FAREWELL)
        if not planner_queue:
            raise AssertionError("Planner 被调用的次数超出预置步骤数")
        step = planner_queue.pop(0)
        if isinstance(step, tuple):
            await step[1].wait()
            return step[0]
        return step

    llm.generate = AsyncMock(side_effect=_generate)
    agent = await _started_agent(stack, llm)
    try:
        await stack.manager.open_session(kind="live", title="准备下播")
        await wait_until(agent.is_live_active, what="开播回调跑完")

        ok, _ = await stack.manager.start_wrapup()
        assert ok is True
        # 进入轮给普通发言步骤
        planner_queue.insert(0, _planner_step(_reply_call(topic="进入收尾", guidance="说收尾的话")))
        await asyncio.wait_for(stack.decided.wait(), timeout=10)
        stack.decided.clear()

        # 收尾轮在后台任务里跑：先调结束工具登记请求，再卡在闸门前
        wrapup_round = asyncio.create_task(
            agent._execute_round(
                [],
                forced=True,
                trigger_cause=TriggerCause(
                    kind=TriggerKind.WRAPUP,
                    source=TriggerSource.LIVE_WRAPUP,
                    wrapup_phase=TriggerWrapupPhase.STARTED,
                ),
                proactive=True,
            )
        )
        await wait_until(lambda: len(planner_queue) == 0, what="收尾轮已登记结束请求并停在闸门前")
        # 并发的常规轮完整跑完：不得消费收尾轮登记的结束请求
        planner_queue.append(regular_step)
        await agent.debug_test_decision(batch=[{"nickname": "阿杰", "text": "还播多久呀"}])
        assert stack.manager.active_pk is not None, "常规轮完成不得结束场次"
        assert stack.ended == [], "常规轮完成不得触发 live.ended"

        gate.set()
        await asyncio.wait_for(wrapup_round, timeout=10)
        await wait_until(lambda: stack.manager.active_pk is None, what="收尾轮自己的轮尾消费请求结束场次")
        await wait_until(lambda: len(stack.ended) == 1, what="live.ended 送达")
    finally:
        gate.set()
        await agent.stop()

    ended = stack.ended[0]
    assert ended.in_wrapup is True
    assert ended.reason == "主播收尾后结束"
