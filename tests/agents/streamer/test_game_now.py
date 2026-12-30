"""【游戏那边此刻】：每回合重建一块游戏里此刻的读数，放在 Planner 参考段最后，只给 Planner。

第 58 场她把楼上有平台的房子说成"就一层"、说"花一直在包里"：新读的现场夹在参考段中间，后面几十行
已聊话题各带一份十几二十分钟前的状态快照，新读数被埋住。这里钉住这一块的内容、先后、封顶与读数来处。
"""

from __future__ import annotations

from typing import Any, List
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agents.streamer.game_now import (
    AgentNow,
    GameNow,
    GameSideLog,
    GoalResultLine,
    render_game_now,
    scrub_game_readings,
)
from src.agents.streamer.planner import Planner, PlannerConfig, PlannerEnv
from src.agents.streamer.planner_render import Delegation
from src.agents.streamer.room_state import RoomState
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.game_chat import GameSelfChattedPayload
from src.modules.events.payloads.live import LiveStartedPayload
from src.modules.llm.context_meter import get_encoding
from src.modules.llm.payload import Response
from src.modules.tools.models import ToolExecutionResult, ToolInvocation
from src.modules.tools.tasks import TaskRecords
from src.modules.utils.time_utils import now_ms
from tests.agents.streamer.helpers import FakeRoundExecutor, make_streamer_agent

_MINUTE = 60_000
_NOW = 100 * _MINUTE


def _delegation(**overrides: Any) -> Delegation:
    fields: dict = {
        "agent": "minecraft",
        "instruction": "把营地的门装好",
        "task_id": "deleg_1",
        "at_ms": _NOW - 10 * _MINUTE,
    }
    fields.update(overrides)
    return Delegation(**fields)


def _record(notes: List[str], status: str = "running", **snapshot: Any) -> Any:
    """委派在委派记录里的机器状态：快照带游戏侧进展备注（另可带停滞标记等）。"""
    data = {"game_progress_notes": notes, **snapshot}
    return lambda _task_id: {"status": status, "updated_at_ms": _NOW, "snapshot": data}


def test_block_lists_task_step_results_judgement_chat_then_overview() -> None:
    """一件手上的事的几行读数在前，她近 5 分钟的游戏公屏话随后，现场速览放在最后；结果换成中文、内部编号脱掉。
    委派原话只在前段写一遍，这里不重复；状态里那一步结果下面另有一行，不写两遍。"""
    reading = AgentNow(
        step="去营地门口把门装上",
        step_at_ms=_NOW - 2 * _MINUTE,
        judgement="门框左边差一格木板\n先补木板再装门",
        judgement_at_ms=_NOW - 30_000,
    )
    notes = [
        "游戏目标 568（maicraft:find）failed：这一片没有找到蒲公英",
        "游戏目标 570（maicraft:obtain）partial：拿到 3 个，还差 5 个",
    ]
    now = GameNow(agents={"minecraft": reading}, self_chat=((_NOW - _MINUTE, "minecraft", "门马上就好"),))

    text = render_game_now({"minecraft": _delegation()}, _record(notes), now, '{"position": "营地平台"}', _NOW)

    assert text.splitlines() == [
        "【游戏那边此刻】（每轮重读；游戏里做到哪、背包里有什么、房子什么样，以这一块为准）",
        "- 在 minecraft 里手上那件事（原话见前面）：还在做，游戏那边有一步有结果了（见下面最近几步结果）。",
        "  此刻那一步：去营地门口把门装上（2 分钟前开始）",
        "  最近几步结果：没做成：这一片没有找到蒲公英；做了一半：拿到 3 个，还差 5 个",
        "  游戏那边的判断（不一定对）：门框左边差一格木板（刚刚）",
        "- 我近 5 分钟在游戏公屏说过：「门马上就好」（1 分钟前）",
        "【现场速览（本轮决策前自动读取）】",
        '{"position": "营地平台"}',
    ]


def test_step_and_judgement_from_before_this_task_are_left_out() -> None:
    """这件事开始之前的那一步和判断是上一件事的，不列；事做完了也不再列此刻那一步。"""
    stale = AgentNow(
        step="挖石头", step_at_ms=_NOW - 20 * _MINUTE, judgement="石头够了", judgement_at_ms=_NOW - 20 * _MINUTE
    )
    text = render_game_now({"minecraft": _delegation()}, None, GameNow(agents={"minecraft": stale}), "", _NOW)
    assert "此刻那一步" not in text and "游戏那边的判断" not in text

    fresh = AgentNow(step="装门", step_at_ms=_NOW - _MINUTE)
    done = _delegation(report_kind="delivery", reported_ms=_NOW)
    text = render_game_now({"minecraft": done}, None, GameNow(agents={"minecraft": fresh}), "", _NOW)
    assert "做完，结果见游戏记录" in text and "此刻那一步" not in text

    # 游戏那边没交付就停了：不说成做完了，此刻那一步也不再列
    stopped = _delegation(report_kind="undelivered", reported_ms=_NOW)
    text = render_game_now({"minecraft": stopped}, None, GameNow(agents={"minecraft": fresh}), "", _NOW)
    assert "停了，没交付结果，做没做完不确定" in text and "做完了" not in text and "此刻那一步" not in text

    # 续播认领的：重启前被打断，做到哪不确定（和前段委派状态同一句）；
    # 嘴的事实快照保留"还没重新委派"的语义，但工具名照本层约定脱敏（规划器参考段才带工具名）
    cut = _delegation(report_kind="interrupted", reported_ms=_NOW)
    text = render_game_now({"minecraft": cut}, None, GameNow(agents={"minecraft": fresh}), "", _NOW)
    assert "重启前在做这件事，被打断了，做到哪不确定" in text and "此刻那一步" not in text
    assert "重启后还没重新委派" in text and "framework_task_settle" not in text

    # 第 65 场回归：长单跑了 80 分钟，1 小时 20 分钟前（旧存档）留下的判断超过 15 分钟保鲜期不再展示；5 分钟内的新判断保留
    long_delegation = _delegation(at_ms=_NOW - 80 * _MINUTE)
    ancient_judgement = AgentNow(judgement="岩浆池已记成地点。", judgement_at_ms=_NOW - 79 * _MINUTE)
    text_ancient = render_game_now(
        {"minecraft": long_delegation}, None, GameNow(agents={"minecraft": ancient_judgement}), "", _NOW
    )
    assert "游戏那边的判断" not in text_ancient
    recent_judgement = AgentNow(judgement="树苗还差两棵栽完。", judgement_at_ms=_NOW - 5 * _MINUTE)
    text_recent = render_game_now(
        {"minecraft": long_delegation}, None, GameNow(agents={"minecraft": recent_judgement}), "", _NOW
    )
    assert "游戏那边的判断（不一定对）：树苗还差两棵栽完。（5 分钟前）" in text_recent


def test_progress_note_purpose_tail_survives_scrub_and_clip() -> None:
    """备注里的"这一步"尾巴要活过脱敏和截短：摘要"找到 8 个"不带宾语，尾巴是主播知道这一步在干嘛的唯一凭据。"""
    reading = AgentNow(step="找树苗", step_at_ms=_NOW - _MINUTE)
    notes = ["游戏目标 550（maicraft:find）done：找到 8 个（这一步：看看身边最近的橡树叶子在哪，好直…）"]

    text = render_game_now(
        {"minecraft": _delegation()}, _record(notes), GameNow(agents={"minecraft": reading}), "", _NOW
    )

    assert "最近几步结果：做完了：找到 8 个（这一步：看看身边最近的橡树叶子在哪，好直…）" in text
    assert "还在做，游戏那边有一步有结果了（见下面最近几步结果）。" in text


def test_state_matches_the_delegation_line_when_stuck_or_idle() -> None:
    """卡住的活不写成"还在做"了事：停着没动静、记录多久没进展，和前段委派状态同一句，她才会去拿主意。"""
    stalled = _record([], stalled_goals={"g1": "找蒲公英"})
    text = render_game_now({"minecraft": _delegation()}, stalled, GameNow(), "", _NOW)
    assert "：还在做，但游戏说有的目标停着没动静（找蒲公英）。" in text
    assert "把营地的门装好" not in text, "委派原话留在前段，不再写第二遍"

    idle = lambda _task_id: {"status": "running", "updated_at_ms": _NOW - 12 * _MINUTE, "snapshot": {}}  # noqa: E731
    text = render_game_now({"minecraft": _delegation()}, idle, GameNow(), "", _NOW)
    assert "：还在做，记录已 12 分钟前没有新进展。" in text
    waiting = render_game_now(
        {"minecraft": _delegation()}, _record([], status="waiting_for_decision"), GameNow(), "", _NOW
    )
    assert "停着等我和观众拿主意" in waiting


def test_readings_drop_coordinates_ids_and_tool_names() -> None:
    """游戏那一面的读数带坐标、编号、工具名（第 58 场的目的与判断句式）：坐标换成"那里"或去掉，其余去掉。"""
    cases = {
        "贴着 (-354,71,57) 的北面补上屋面缺格 (-354,71,56)": "贴着那里的北面补上屋面缺格",
        "在棚底正中地板 (-352,68,55) 上插一支火把": "在棚底正中地板上插一支火把",
        "挖掉 (-349,70,56) 多的一层土": "挖掉那里多的一层土",
        "苦力怕在 (-363, 65, 60)。先走到它附近再动手。": "苦力怕在那里。先走到它附近再动手。",
        "就差屋面中间 2 格（(-354,71,56)、(-352,71,56)）。": "就差屋面中间 2 格。",
        "床在 (-352,56~57)、箱子在 (-353,56/57) 和 (-350,57)，都坐在 y=68 的平台上": (
            "床在那里、箱子在那里和那里，都坐在那里的平台上"
        ),
        "把花放到东窗内侧地板上（留 z=56 给蒲公英）": "把花放到东窗内侧地板上（留那里给蒲公英）",
        "游戏目标 456（maicraft:travel）done：走到了目的地，实测位置 (-334, 64, 58)": "做完了：走到了目的地，实测位置",
        "读了 3 层方块，存成图纸 325B3760-3717-4A91-9449-8C8BE7034C0D": "读了 3 层方块，存成图纸",
        '先 maicraft_goal(action="cancel", goal_id=568) 再去打 e12（b5）': "先再去打 e12",
        "goal_id=568 已取消，用 minecraft_glance 看一眼": "已取消，用看一眼",
        "拿到 6 个 minecraft:oak_log": "拿到 6 个 minecraft:oak_log",
        # 数量、物品名、版本号照留：只认游戏那一面的工具前缀，括号里只去观察编号的形状
        "放了 oak_planks (12 个)": "放了 oak_planks (12 个)",
        "先拿 oak_log (16)": "先拿 oak_log (16)",
        "铁锭(x3)": "铁锭(x3)",
        "v2 版": "v2 版",
    }
    assert {raw: scrub_game_readings(raw) for raw in cases} == cases

    reading = AgentNow(
        step="贴着 (-354,71,57) 的北面补上屋面缺格",
        step_at_ms=_NOW - _MINUTE,
        judgement="苦力怕在 (-363, 65, 60)。先走到它附近再动手。",
        judgement_at_ms=_NOW - _MINUTE,
    )
    notes = ["游戏目标 456（maicraft:travel）done：实测位置 (-334, 64, 58)"]
    text = render_game_now({"minecraft": _delegation()}, _record(notes), GameNow({"minecraft": reading}), "", _NOW)
    assert "(" not in text.split("【现场速览", 1)[0] and "maicraft" not in text


def test_block_is_empty_without_anything_and_overview_alone_still_shows() -> None:
    assert render_game_now({}, None, GameNow(), "", _NOW) == ""
    text = render_game_now({}, None, GameNow(), "看一眼的结果", _NOW)
    assert text.endswith("【现场速览（本轮决策前自动读取）】\n看一眼的结果")


def test_block_besides_overview_stays_within_600_tokens() -> None:
    """除现场速览外整块约 600 token 以内（cl100k 口径）：每项截短，游戏公屏话至多 3 句。"""
    encoding = get_encoding()
    if encoding is None:
        pytest.skip("cl100k 词表不可用（离线且没有本地缓存），无法按 cl100k 口径计数")
    long = "把营地东边那片空地整平然后在中间盖一座两层的小木屋屋顶用深色橡木台阶门朝南还要留窗户" * 3
    reading = AgentNow(step=long, step_at_ms=_NOW - _MINUTE, judgement=long, judgement_at_ms=_NOW - _MINUTE)
    chat = tuple((_NOW - index * 1000, "minecraft", long) for index in range(10))
    notes = [f"游戏目标 {index}（maicraft:build）partial：{long}" for index in range(5)]

    text = render_game_now(
        {"minecraft": _delegation(instruction=long)}, _record(notes), GameNow({"minecraft": reading}, chat), "", _NOW
    )

    assert len(encoding.encode(text)) <= 600
    assert text.count("「") == 3

    # 带满近期目标成败记录（单条上限放宽至 56 字以保留部分失败的方位与原因）时守住 720 token 上限
    goals = tuple(
        GoalResultLine(at_ms=_NOW - idx * 5000, game="minecraft", outcome="没成", purpose=long, summary=long)
        for idx in range(6)
    )
    text_with_goals = render_game_now(
        {"minecraft": _delegation(instruction=long)},
        _record(notes),
        GameNow({"minecraft": reading}, chat, goals),
        "",
        _NOW,
    )
    assert len(encoding.encode(text_with_goals)) <= 720
    assert "近期目标成败（只认成了算做完）" in text_with_goals


def test_side_log_keeps_five_minutes_of_self_chat() -> None:
    log = GameSideLog()
    log.note_self_chat("minecraft", "老早说的", _NOW - 6 * _MINUTE)
    log.note_self_chat("minecraft", "门马上就好", _NOW - _MINUTE)

    assert [text for _at, _game, text in log.recent_self_chat(_NOW)] == ["门马上就好"]
    log.reset()
    assert log.recent_self_chat(_NOW) == ()


async def test_planner_puts_the_block_last_with_the_overview_inside() -> None:
    """Planner 参考段最后一块是【游戏那边此刻】，现场速览在这一块里、不再夹在中间。"""
    captured: List[List[dict]] = []

    async def _generate(messages: List[dict], **_: Any) -> Response:
        captured.append([dict(message) for message in messages])
        return Response(success=True, content="不说")

    async def _invoke(invocation: ToolInvocation) -> ToolExecutionResult:
        return ToolExecutionResult(
            tool_name=invocation.tool_name, success=True, structured_content={"position": "营地平台"}
        )

    registry = MagicMock()
    registry.list_tools = MagicMock(return_value=[])
    registry.invoke = AsyncMock(side_effect=_invoke)
    llm = MagicMock()
    llm.generate = AsyncMock(side_effect=_generate)
    prompt = MagicMock()
    prompt.render = MagicMock(return_value="SYSTEM")
    asked: List[List[str]] = []

    def _game_now(agents: Any) -> GameNow:
        asked.append(list(agents))
        return GameNow(agents={"minecraft": AgentNow(step="装门", step_at_ms=now_ms())})

    planner = Planner(
        config=PlannerConfig(planner_max_steps=1, reference_tools=["minecraft_glance"]),
        llm_service=llm,
        prompt_service=prompt,
        room_state=RoomState(),
        tool_registry=registry,
        env=PlannerEnv(reply_provider_factory=lambda: MagicMock(), game_now_provider=_game_now),
    )
    planner.workbench.delegations["minecraft"] = Delegation(
        agent="minecraft", instruction="把营地的门装好", task_id="", at_ms=now_ms() - _MINUTE
    )

    await planner.plan([], proactive=True)

    reference = captured[0][-1]["content"]
    head, block = reference.split("【游戏那边此刻】", 1)
    assert "现场速览" not in head
    assert "此刻那一步：装门" in block and block.rstrip().endswith('"营地平台"}')
    assert asked == [["minecraft"]]


async def test_agent_feeds_step_judgement_and_self_chat_and_clears_them_at_live_start() -> None:
    """主播 Agent 的读数：委派记录里游戏 Agent 自己发起、还在跑的最近一步的目的，它名下委派快照旁注里的
    最近一句判断（每回合读记录，不订阅回复事件），她近 5 分钟的游戏公屏话；开播清掉上一场的游戏公屏话。"""
    records = TaskRecords()
    for task_id, purpose in (("goal_1", "挖石头"), ("goal_2", "去营地门口把门装上")):
        records.register(
            task_id=task_id,
            provider="maicraft",
            tool="maicraft_execute",
            initiator="minecraft",
            executor="maicraft",
            source="provider",
            snapshot={"purpose": purpose},
        )
    # 它接下的委派不是"一步"
    records.register(
        task_id="deleg_1",
        provider="minecraft",
        tool="delegate",
        initiator="streamer",
        executor="minecraft",
        source="agent",
    )
    # 别的游戏 Agent 名下的委派旁注不算它的
    records.register(
        task_id="deleg_2",
        provider="other",
        tool="delegate",
        initiator="streamer",
        executor="other_game",
        source="agent",
    )
    records.annotate("deleg_1", {"latest_reply": "门框差一格木板", "latest_reply_at_ms": 20})
    records.annotate("deleg_2", {"latest_reply": "别的游戏的话", "latest_reply_at_ms": 30})
    bus = EventBus()
    agent = make_streamer_agent(task_records=records, round_executor=FakeRoundExecutor({"speech": "好"}), event_bus=bus)
    agent._subscribe_events()

    await bus.emit(
        CoreEvents.GAME_SELF_CHATTED, GameSelfChattedPayload(game="minecraft", message="门马上就好"), source="test"
    )
    await bus.wait_until_drained()
    now = agent._game_now(["minecraft"])

    reading = now.agents["minecraft"]
    assert reading.step == "去营地门口把门装上" and (reading.judgement, reading.judgement_at_ms) == (
        "门框差一格木板",
        20,
    )
    assert [text for _at, _game, text in now.self_chat] == ["门马上就好"]

    started = LiveStartedPayload(live_session_id=1, source="manual", started_at_ms=1)
    await bus.emit(CoreEvents.LIVE_STARTED, started, source="test")
    await bus.wait_until_drained()
    after = agent._game_now(["minecraft"])
    # 判断挂在那件委派上：委派还在记录里就还在，渲染时只认这件事开始之后说的
    assert after.self_chat == ()


async def test_agent_records_provider_goal_outcomes_across_delegations() -> None:
    """A4 近期目标成败清单：provider 目标终态（成了/做了一半/没成）记入记录缓冲，委派终态移除后仍可供每回合查询核对。"""
    records = TaskRecords()
    records.register(
        task_id="maicraft-goal-11",
        provider="maicraft",
        tool="maicraft_execute",
        initiator="minecraft",
        executor="maicraft",
        source="provider",
        snapshot={"purpose": "平地取土"},
    )
    records.update(
        "maicraft-goal-11",
        "succeeded",
        snapshot={"purpose": "平地取土", "result_status": "done"},
        summary="在营地旁挖了 12 块泥土",
    )
    records.register(
        task_id="maicraft-goal-12",
        provider="maicraft",
        tool="maicraft_execute",
        initiator="minecraft",
        executor="maicraft",
        source="provider",
        snapshot={"purpose": "前往树场"},
    )
    records.update(
        "maicraft-goal-12",
        "failed",
        snapshot={"purpose": "前往树场", "result_status": "failed"},
        summary="走不到目标 (-350, 64, 58)",
    )
    records.register(
        task_id="maicraft-goal-13",
        provider="maicraft",
        tool="maicraft_execute",
        initiator="minecraft",
        executor="maicraft",
        source="provider",
        snapshot={"purpose": "让灌注机出钢粉"},
    )
    records.update(
        "maicraft-goal-13",
        "succeeded",
        snapshot={"purpose": "让灌注机出钢粉", "result_status": "done"},
        summary="冶金灌注机出口观察到新增 0 / 10 件 mekanism:dust_steel，实际产量未知，可能已被转运",
    )

    agent_bus = EventBus()
    agent = make_streamer_agent(
        task_records=records, round_executor=FakeRoundExecutor({"speech": "好"}), event_bus=agent_bus
    )
    agent._subscribe_events()
    t0 = now_ms()
    now = agent._game_now([])
    rendered = render_game_now({}, None, now, "", t0)
    assert "近期目标成败（只认成了算做完）" in rendered
    assert "成了：平地取土→在营地旁挖了 12 块泥土" in rendered
    assert "没成：前往树场→走不到目标" in rendered
    # 用途不再截丢：总长超限时砍的是摘要尾段，用途完整在前（旧形态把用途整段丢掉，规划器对不上是哪件事）
    assert "只完成动作/未确认产出：让灌注机出钢粉→冶金灌注机出口观察到新增 0 / 10 件" in rendered
    assert "-350" not in rendered

    started = LiveStartedPayload(live_session_id=2, source="manual", started_at_ms=t0 + 1)
    await agent_bus.emit(CoreEvents.LIVE_STARTED, started, source="test")
    await agent_bus.wait_until_drained()
    assert agent._game_now([]).goal_results == ()


async def test_agent_goal_results_surface_last_step_output() -> None:
    """终态快照 ``result.changes`` 的产出明细经任务记录带进成败行（记录→``goal_results_from_tasks``→渲染全链）。"""
    records = TaskRecords()
    records.register(
        task_id="maicraft-goal-21",
        provider="maicraft",
        tool="maicraft_execute",
        initiator="minecraft",
        executor="maicraft",
        source="provider",
        snapshot={"purpose": "收集橡木"},
    )
    records.update(
        "maicraft-goal-21",
        "succeeded",
        snapshot={
            "purpose": "收集橡木",
            "result_status": "done",
            "result": {
                "status": "done",
                "summary": "按顺序做完了全部 2 步",
                "changes": [{"kind": "item_gained", "what": "minecraft:oak_log", "count": 5}],
            },
        },
        summary="按顺序做完了全部 2 步",
    )
    agent = make_streamer_agent(task_records=records, round_executor=FakeRoundExecutor({"speech": "好"}))
    rendered = render_game_now({}, None, agent._game_now([]), "", now_ms())
    assert "成了：收集橡木→按顺序做完了全部 2 步，产出 minecraft:oak_log×5" in rendered


async def test_fresh_context_for_rethink_carries_latest_goal_results() -> None:
    """开口前发现台词与刚到的信息矛盾、退回重想时，附带最新的近期目标成败行：
    刚落地的终态就在眼前，不按旧印象把做成的目标说成还在等。"""
    records = TaskRecords()
    records.register(
        task_id="maicraft-goal-31",
        provider="maicraft",
        tool="maicraft_execute",
        initiator="minecraft",
        executor="maicraft",
        source="provider",
        snapshot={"purpose": "把营地的门装好"},
    )
    records.update(
        "maicraft-goal-31",
        "succeeded",
        snapshot={"purpose": "把营地的门装好", "result_status": "done"},
        summary="把营地的门装好了",
    )
    agent = make_streamer_agent(task_records=records, round_executor=FakeRoundExecutor({"speech": "好"}))
    ctx = await agent._fresh_context_since_open(now_ms() - _MINUTE)
    assert "近期目标成败（只认成了算做完）" in ctx["latest_goal_results"]
    # 摘要里已含用途原文时只留摘要（既有去重口径），"成了"的判定与去向都在行里
    assert "成了：把营地的门装好了（刚刚）" in ctx["latest_goal_results"]

    # 没有目标记录时不塞空行：该键整个省略
    empty_agent = make_streamer_agent(task_records=TaskRecords(), round_executor=FakeRoundExecutor({"speech": "好"}))
    empty_ctx = await empty_agent._fresh_context_since_open(now_ms() - _MINUTE)
    assert "latest_goal_results" not in empty_ctx


def test_goal_results_preserve_inventory_reading_before_location() -> None:
    goal = GoalResultLine(
        at_ms=_NOW,
        game="minecraft",
        outcome="成了",
        purpose="查看熔炉中的铁锭",
        summary="观察编号 b99 minecraft:furnace -354, 65, 47：确认生效了 1 次（里面有：minecraft:iron_ingot ×7）",
    )
    rendered = render_game_now({}, None, GameNow(goal_results=(goal,)), "", _NOW)
    assert "minecraft:iron_ingot ×7" in rendered


def test_goal_results_keep_up_to_56_chars_so_partial_failure_details_survive() -> None:
    """目标成败截断上限放宽至 56 字：部分失败的方位与原因完整保留，超 56 字才截断补省略号。"""
    partial_summary = "按图建了一部分：3 处北侧屋檐被木板挡住，另有 2 处缺橡木台阶"
    assert 18 < len(partial_summary) <= 56
    over_limit_summary = (
        "按图建了一部分：北侧屋檐三处被阻挡、南侧楼梯缺两组深色橡木台阶、"
        "东侧窗户缺玻璃板且地面仍有三格待平整需要马上继续补齐收尾"
    )
    assert len(over_limit_summary) > 56

    goals = (
        GoalResultLine(at_ms=_NOW - 5_000, game="minecraft", outcome="做了一半", purpose="", summary=partial_summary),
        GoalResultLine(
            at_ms=_NOW - 2_000, game="minecraft", outcome="做了一半", purpose="", summary=over_limit_summary
        ),
    )
    rendered = render_game_now({}, None, GameNow(goal_results=goals), "", _NOW)

    assert f"做了一半：{partial_summary}（刚刚）" in rendered
    assert f"做了一半：{over_limit_summary[:56]}…（刚刚）" in rendered


def test_goal_results_keep_full_purpose_and_cut_summary_tail_first() -> None:
    """用途是规划器把"成了/没成"对上哪件事的凭据：不再截成 6 字丢掉去向；总长超限时
    被砍的是排在后面的摘要尾段，用途完整在前；用途本身超长时保尾段（去向、对象多在尾部）。"""
    goal = GoalResultLine(
        at_ms=_NOW - 4_000, game="minecraft", outcome="成了", purpose="把楼上的平台补好", summary="装好了 3 块台阶"
    )
    rendered = render_game_now({}, None, GameNow(goal_results=(goal,)), "", _NOW)
    assert "成了：把楼上的平台补好→装好了 3 块台阶（刚刚）" in rendered

    long_purpose = "把营地东侧围墙的缺口补好并加高"  # 15 字，在上限内
    long_summary = "在营地北侧把三处缺口都补上了木板，还顺手清掉了旁边的蜘蛛网和枯草，材料从公共箱子里取的"
    tight = GoalResultLine(
        at_ms=_NOW - 2_000, game="minecraft", outcome="成了", purpose=long_purpose, summary=long_summary
    )
    rendered_tight = render_game_now({}, None, GameNow(goal_results=(tight,)), "", _NOW)
    assert f"成了：{long_purpose}→{long_summary[:40]}…" in rendered_tight, "总长超限时用途完整保留，砍摘要尾段"
    assert long_summary not in rendered_tight

    very_long = "把营地东边那片空地整平然后在中间盖一座两层的小木屋屋顶用深色橡木台阶"
    tail = GoalResultLine(
        at_ms=_NOW - 1_000, game="minecraft", outcome="做了一半", purpose=very_long, summary="东半侧还差两行"
    )
    rendered_tail = render_game_now({}, None, GameNow(goal_results=(tail,)), "", _NOW)
    assert f"做了一半：…{very_long[-20:]}→东半侧还差两行（刚刚）" in rendered_tail
    assert very_long[:10] not in rendered_tail


def test_goal_results_carry_last_step_output_beyond_generic_summary() -> None:
    """泛化摘要（"按顺序做完了全部 N 步"）不带产出：行里补上最后一步产出了什么，不再只靠步骤计数。"""
    goal = GoalResultLine(
        at_ms=_NOW - 3_000,
        game="minecraft",
        outcome="成了",
        purpose="收集橡木",
        summary="按顺序做完了全部 2 步",
        last_output="minecraft:oak_log×5",
    )
    rendered = render_game_now({}, None, GameNow(goal_results=(goal,)), "", _NOW)
    assert "成了：收集橡木→按顺序做完了全部 2 步，产出 minecraft:oak_log×5（刚刚）" in rendered
