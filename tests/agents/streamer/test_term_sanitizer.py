"""注入边界术语脱敏测试：任务号/观测引用/simulated 前缀在进主播上下文前转人类可读。"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agents.streamer.game_timeline import GameTimeline
from src.agents.streamer.planner_render import render_delegation_backlog
from src.agents.streamer.planner import Planner, PlannerConfig, PlannerEnv
from src.agents.streamer.room_state import RoomState
from src.agents.streamer.session_scope import SessionScope
from src.agents.streamer.term_sanitizer import sanitize_internal_terms
from src.modules.agents.delegation_board import Board, BoardItem
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.game import GamePayload
from src.modules.tools.models import ToolExecutionResult, ToolInvocation
from src.modules.tools.tasks import TaskRecord
from tests.agents.streamer.helpers import make_streamer_agent

# 登记（驱动穿透，合并时进存量记录）：planner._read_reference_tools / planner._assemble_reference
# 为既存穿透（范围外测试同以私有名依赖，本线不单方改名）。


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("任务 deleg_1791384781841_1 已交付", "任务 一个游戏任务 已交付"),
        ("证据见 obs_f794817a_fc2e9d31aabbccdd，现场无异常", "证据见 一次现场观察，现场无异常"),
        ("拿到了 simulated:honey_glue", "拿到了 honey_glue"),  # 去前缀但保留物品名
        ("我在 minecraft 里挖到了 19 块圆石，obsidian 还没找到", None),  # 普通文本不动
        ("", ""),
    ],
)
def test_sanitize_internal_terms(text: str, expected) -> None:
    assert sanitize_internal_terms(text) == (text if expected is None else expected)


async def test_game_event_line_sanitized_at_boundary() -> None:
    """game.* 事件行进入待写队列前脱敏：任务号不进主播上下文。"""
    # 场次作用域注入替身：时间线用真件（被测对象），日志用哑件
    bus = EventBus()
    agent = make_streamer_agent(
        session_scope=SessionScope(game_timeline=GameTimeline(), timeline=MagicMock(), logger=MagicMock()),
        planner=MagicMock(),
        event_bus=bus,
    )
    agent._subscribe_events()

    payload = GamePayload(
        game="minecraft",
        event_type="report",
        message="任务 deleg_1791384781841_1 完成，蜂蜜胶已放进 simulated:chest",
        report_kind="delivery",
    )
    await bus.emit(CoreEvents.GAME_REPORT, payload, source="test")
    await bus.wait_until_drained()

    line = agent._scope.game_timeline.pending_lines()[0]
    assert "deleg_" not in line and "simulated:" not in line
    assert "一个游戏任务" in line and "chest" in line


async def test_reference_overview_sanitized() -> None:
    """参考工具的现场速览进参考段前脱敏：观测引用转人类可读。"""

    async def _invoke(invocation: ToolInvocation) -> ToolExecutionResult:
        return ToolExecutionResult(
            tool_name=invocation.tool_name,
            success=True,
            content="现场观察 obs_f794817a_fc2e9d31aabbccdd：站在蜂房旁，血量 20",
        )

    registry = MagicMock()
    registry.list_tools = MagicMock(return_value=[])
    registry.invoke = AsyncMock(side_effect=_invoke)
    planner = Planner(
        config=PlannerConfig(planner_max_steps=1, reference_tools=["minecraft_glance"]),
        llm_service=MagicMock(),
        prompt_service=MagicMock(),
        room_state=RoomState(),
        tool_registry=registry,
        context_enabled=False,
        env=PlannerEnv(reply_provider_factory=lambda: MagicMock()),
    )

    overview = await planner._read_reference_tools("r1")

    assert "obs_" not in overview
    assert "一次现场观察" in overview


async def test_delegation_render_without_task_id() -> None:
    """手头的事一栏不再携带任务号，原话中的标识符同样脱敏。"""
    registry = MagicMock()

    async def _invoke(_invocation: ToolInvocation) -> ToolExecutionResult:
        return ToolExecutionResult(
            tool_name="framework_delegate",
            success=True,
            structured_content={"accepted": True, "executor": "minecraft", "task_id": "deleg_1"},
        )

    registry.invoke = AsyncMock(side_effect=_invoke)
    planner = Planner(
        PlannerConfig(), MagicMock(), MagicMock(), RoomState(), tool_registry=registry, context_enabled=False
    )

    await planner.workbench.handle("framework_delegate", {"agent": "minecraft", "instruction": "挖 deleg_9 石料"})
    text, _ = await planner._assemble_reference([], None, None, False, False, "")

    assert "deleg_" not in text
    assert "开始做一个任务：挖 一个游戏任务 石料" in text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # 第 58 场原样：编号、能力名与图纸编号去掉，结果换成中文留着
        (
            "游戏目标 550（maicraft:design）done：读了 11 层方块，存成图纸 0a58eb9a-aedc-4dab-acd8-cebe2b32d50d",
            "做完了：读了 11 层方块，存成图纸",
        ),
        # 没做成、做了一半、取消了的一步不能读成做成了
        ("游戏目标 568（maicraft:find）failed：这一片没有找到蒲公英", "没做成：这一片没有找到蒲公英"),
        ("游戏目标 570（maicraft:obtain）partial：拿到 3 个，还差 5 个", "做了一半：拿到 3 个，还差 5 个"),
        ("游戏目标 571（maicraft:build）cancelled：主播叫停了", "取消了：主播叫停了"),
        # 游戏那边没写结果时记成"结束"；查不到的目标写"不在了"
        ("游戏目标 572（maicraft:move）结束：到了门口", "结束了：到了门口"),
        ("游戏目标 573 不在了：换了世界", "这一步没了：换了世界"),
        # 步骤括号里打头的能力名去掉，这一步在做什么留着
        ("第 1 步（maicraft:obtain，从床边箱子取烤海带），拿到了", "第 1 步（从床边箱子取烤海带），拿到了"),
        # 物品 ID 不是能力名：物品名留着
        ("拿到了（minecraft:iron_ingot，6 个）", None),
        # 钟点、比分、没有逗号的括号不动
        ("时间 12:30（下午），比分 3:2", None),
        ("拿到了（minecraft:dirt）", None),
    ],
)
def test_sanitize_goal_headers_ability_names_and_uuids(text: str, expected) -> None:
    assert sanitize_internal_terms(text) == (text if expected is None else expected)


def test_backlog_render_sanitized_at_exit() -> None:
    """待办段注入出口脱敏：原话与搁下进展里的标识符不进主播上下文。"""
    record = TaskRecord(
        task_id="deleg_1",
        provider="framework",
        tool="framework_delegate",
        initiator="streamer",
        executor="minecraft",
        status="queued",
        source="agent",
        snapshot={
            "own_words": "去挖 deleg_9 石料",
            "backlog_no": 1,
            "queued_at_ms": 1_000,
            "shelved_at_ms": 2_000,
            "shelved_progress": "观察过 obs_f794817a_fc2e9d31aabbccdd 附近",
        },
    )
    board = Board(backlog=(BoardItem(record=record, in_hand=False),))

    text = render_delegation_backlog({"minecraft": board}, current_ms=3_000)

    assert "deleg_" not in text and "obs_" not in text
    assert "一个游戏任务" in text and "一次现场观察" in text
