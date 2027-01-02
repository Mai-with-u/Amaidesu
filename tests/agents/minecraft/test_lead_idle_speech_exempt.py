"""主控态防空转的发言豁免：上次空轮计数后有对外发言的轮不计空转。

场 107 定案（说话不算空转）：防空转计数口径从"本轮没调工具"扩为"既没调工具也没有
对外发言"——直播间口播回执到达或游戏公屏发言发出后，陪聊/解说间隙不再被 [自主推进]
催促、也不再触发防空转挂起；真卡死（无发言无工具）照旧计满提醒后挂起。
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from src.agents.minecraft.batch_termination import LeadBatchTermination
from src.modules.agents.lead import LeadHandoverContext, SELF_CHAT_ECHO_SOURCE
from src.modules.events.event_bus import EventBus
from src.modules.llm.payload import Response
from tests.agents.minecraft_v1_fakes import (
    FakeMaicraft,
    ManualClock,
    _call,
    _resp,
    _texts,
    _wait_until,
    assemble_minecraft_agent,
    make_minecraft_agent,
)

_TODO = {"content": "见到 UnCLAS 补交 107 个硅", "status": "pending"}


def _lead_agent(clock: ManualClock) -> Any:
    """未启动的主控态 agent：带一条未完成待办，防空转上限取生产值 2。"""
    agent = assemble_minecraft_agent(live=True, clock=clock, lead_max_empty_turns=2)
    agent._in_lead_mode = True
    agent._mc_state.set_todos([dict(_TODO)])
    return agent


async def test_speech_between_counts_exempts_idle_round() -> None:
    """上次计数后主播口播回执到达：该轮不计空转、不催不挂起，计数清零静默让出。"""
    clock = ManualClock(2000.0)
    agent = _lead_agent(clock)
    term = agent._batch_termination()
    assert isinstance(term, LeadBatchTermination)
    messages: List[Dict[str, Any]] = []

    # 轮 1：无产出 → 照旧计数并给 [自主推进] 提醒
    assert await term.end_without_tool_calls(agent, messages, "", 3, False) is True
    assert "[自主推进]" in _texts(messages)
    assert agent.observation()["lead_empty_turns"] == 1

    # 两次空轮计数之间主播播出一句话（口播回执到达）
    clock.advance(1.0)
    agent.receive_spoken_echo("欢迎新来的观众", source="planner", timestamp_ms=0)

    # 轮 2：有过发言 → 不计空转，静默让出，不追加提醒
    reminder_count = len(messages)
    assert await term.end_without_tool_calls(agent, messages, "", 4, False) is False
    assert len(messages) == reminder_count
    obs = agent.observation()
    assert obs["lead_empty_turns"] == 0
    assert obs["lead_idle_waiting"] is False


async def test_self_chat_between_counts_exempts_idle_round() -> None:
    """上次计数后游戏公屏发出一句话：该轮同样不计空转，静默让出。"""
    clock = ManualClock(2000.0)
    agent = _lead_agent(clock)
    term = agent._batch_termination()
    messages: List[Dict[str, Any]] = []

    assert await term.end_without_tool_calls(agent, messages, "", 3, False) is True
    clock.advance(1.0)
    await agent._send_self_chat("箱子放在家仓库门口了")
    assert await term.end_without_tool_calls(agent, messages, "", 4, False) is False
    assert agent.observation()["lead_empty_turns"] == 0
    assert agent.observation()["lead_idle_waiting"] is False


async def test_self_chat_echo_does_not_exempt_idle_round() -> None:
    """她自己的公屏话回灌不算直播间发声：不豁免空转计数（发言豁免在发送时刻已记过，回灌不重复记）。"""
    clock = ManualClock(2000.0)
    agent = _lead_agent(clock)
    term = agent._batch_termination()
    messages: List[Dict[str, Any]] = []

    assert await term.end_without_tool_calls(agent, messages, "", 3, False) is True
    clock.advance(1.0)
    agent.receive_spoken_echo("刚忙完一轮，有活要我搭把手吗", source=SELF_CHAT_ECHO_SOURCE, timestamp_ms=0)

    # 照旧计空转并给提醒：回灌不是口播，不按"有过发言"处理
    assert await term.end_without_tool_calls(agent, messages, "", 4, False) is True
    assert agent.observation()["lead_empty_turns"] == 2
    assert "[自主推进]" in _texts(messages)


async def test_silence_after_exempt_resumes_counting() -> None:
    """豁免轮之后发言停止：计数从零重新起算，计满上限照旧挂起。"""
    clock = ManualClock(2000.0)
    agent = _lead_agent(clock)
    term = agent._batch_termination()
    messages: List[Dict[str, Any]] = []

    # 轮 1 计数给提醒 → 口播回执到达 → 轮 2 豁免静默让出
    assert await term.end_without_tool_calls(agent, messages, "", 3, False) is True
    clock.advance(1.0)
    agent.receive_spoken_echo("聊两句", source="planner", timestamp_ms=0)
    assert await term.end_without_tool_calls(agent, messages, "", 4, False) is False
    assert agent.observation()["lead_empty_turns"] == 0

    # 之后发言停止：重新计数给提醒，计满 2 次后挂起（真卡死口径不放宽）
    assert await term.end_without_tool_calls(agent, messages, "", 5, False) is True
    assert agent.observation()["lead_empty_turns"] == 1
    assert await term.end_without_tool_calls(agent, messages, "", 6, False) is True
    assert agent.observation()["lead_empty_turns"] == 2
    assert await term.end_without_tool_calls(agent, messages, "", 7, False) is False
    assert agent.observation()["lead_idle_waiting"] is True


async def test_no_output_between_counts_still_suspends() -> None:
    """无产出对照：连续空轮照旧两次提醒后挂起，防空转保护保持原样。"""
    clock = ManualClock(2000.0)
    agent = _lead_agent(clock)
    term = agent._batch_termination()
    messages: List[Dict[str, Any]] = []

    assert await term.end_without_tool_calls(agent, messages, "", 3, False) is True
    assert await term.end_without_tool_calls(agent, messages, "", 4, False) is True
    assert await term.end_without_tool_calls(agent, messages, "", 5, False) is False
    obs = agent.observation()
    assert obs["lead_idle_waiting"] is True
    assert len(messages) == 2


async def test_lead_loop_quiet_round_after_speech_ends_batch_without_second_nudge() -> None:
    """整循环回归：写完待办后被催一次，下一轮推理前口播回执到达 → 静默让出，不再第二轮催促或挂起。"""
    clock = ManualClock(3000.0)
    bus = EventBus(enable_stats=False)
    server = FakeMaicraft()
    turn = 0
    agent_box: List[Any] = []

    def script(messages: List[Dict[str, Any]]) -> Response:
        nonlocal turn
        turn += 1
        if turn == 1:
            return _resp(calls=[_call("minecraft_todo", {"action": "write", "todos": [dict(_TODO)]}, "c1")])
        if turn == 2:
            # 第 2 步不调工具：吃到第一次 [自主推进] 提醒
            return _resp("先把背包收拾一下再说")
        # 第 3 步推理时主播正播着一句话：口播回执先到（时钟推进 1 秒确保晚于上次计数）
        clock.advance(1.0)
        agent_box[0].receive_spoken_echo("各位观众我们接着看", source="planner", timestamp_ms=0)
        return _resp("先看看现场情况")

    agent, llm, _ = await make_minecraft_agent(server, script, bus=bus, live=True, clock=clock, lead_max_empty_turns=2)
    agent_box.append(agent)
    try:
        assert (
            await agent.enter_lead(
                LeadHandoverContext(segment_id="seg-idle", segment_title="收工陪聊", segment_goal="自由闲聊")
            )
            is True
        )
        # 第 1 步写待办、第 2 步吃提醒、第 3 步前口播回执到达 → 豁免静默让出，没有第 4 步
        await _wait_until(lambda: len(llm.seen) >= 3 and not agent.batch_active)
        assert len(llm.seen) == 3
        assert "[自主推进]" in _texts(llm.seen[2])
        obs = agent.observation()
        assert obs["lead_empty_turns"] == 0
        assert obs["lead_idle_waiting"] is False
    finally:
        await agent.stop()
        await bus.cleanup()


@pytest.mark.parametrize(
    ("spoke_source", "speech"),
    [
        ("planner", "主动话题说给观众"),
        ("mouth", "即时反应说给观众"),
        ("game_commentary", "游戏解说口播"),
    ],
)
async def test_spoken_echo_sources_all_exempt_idle_round(spoke_source: str, speech: str) -> None:
    """口播回执不分出口渠道（主动话题/即时反应/游戏解说），都算对外发言豁免空转。"""
    clock = ManualClock(2000.0)
    agent = _lead_agent(clock)
    term = agent._batch_termination()
    messages: List[Dict[str, Any]] = []

    assert await term.end_without_tool_calls(agent, messages, "", 3, False) is True
    clock.advance(1.0)
    agent.receive_spoken_echo(speech, source=spoke_source, timestamp_ms=0)
    assert await term.end_without_tool_calls(agent, messages, "", 4, False) is False
    assert agent.observation()["lead_empty_turns"] == 0
