"""主控态无主目标待办提醒与挂起/短休眠唤醒文案带待办的单元测试及端到端回归测试。"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from src.agents.minecraft.config import MinecraftConfig, MinecraftIdleTodoNudgeConfig
from src.agents.minecraft.lead_mode import (
    IDLE_TODO_NUDGE_PREFIX,
    MAX_IDLE_TODO_NUDGE_ITEMS,
    SILENCE_NUDGE_PREFIX,
    format_idle_todo_nudge_notice,
    format_lead_idle_wakeup_notice,
)
from src.agents.minecraft.wait_progress import watchdog_wakeup_notice
from src.modules.agents.lead import LeadHandoverContext
from src.modules.events.event_bus import EventBus
from src.modules.llm.payload import Response
from tests.agents.minecraft_v1_fakes import (
    OFFLINE_MCP_CONFIG,
    FakeMaicraft,
    ManualClock,
    _call,
    _resp,
    _wait_until,
    history_messages,
    make_minecraft_agent,
)


def _user_texts(messages: List[Dict[str, Any]]) -> str:
    """仅拼接历史里的 user 消息正文（排除 system 提示词里的规则说明，避免误命中）。"""
    return "\n".join(
        str(msg.get("content") or "")
        for msg in history_messages(messages)
        if msg.get("role") == "user" and isinstance(msg.get("content"), str)
    )


def _idle_todo_nudge_messages(messages: List[Dict[str, Any]]) -> List[str]:
    """提取历史里已注入的 [待办提醒] user 消息列表。"""
    return [
        str(msg.get("content") or "")
        for msg in history_messages(messages)
        if msg.get("role") == "user"
        and isinstance(msg.get("content"), str)
        and msg["content"].startswith(IDLE_TODO_NUDGE_PREFIX)
    ]


def _nudge_config(
    *,
    events_wait_ms: int = 1000,
    threshold_ms: int = 180_000,
    cooldown_ms: int = 300_000,
    lead_idle_wakeup_s: float = 0.0,
) -> tuple[MinecraftConfig, float]:
    """构造离线测试用 MinecraftConfig（自定义待办提醒阈值与冷却）及短休眠秒数。"""
    cfg = MinecraftConfig(
        mcp=OFFLINE_MCP_CONFIG,
        events_wait_ms=events_wait_ms,
        commentary_guard_window_ms=0,
        idle_todo_nudge=MinecraftIdleTodoNudgeConfig(
            threshold_ms=threshold_ms,
            cooldown_ms=cooldown_ms,
        ),
    )
    return cfg, lead_idle_wakeup_s


# ======================================================================
# 1. 纯格式化函数测试（待办提醒 / 短休眠唤醒 / 挂起无进展核对唤醒）
# ======================================================================


@pytest.mark.parametrize(
    ("idle_ms", "expected_duration"),
    [
        (45_000, "约 45 秒"),
        (180_000, "约 3 分钟"),
        (210_000, "约 3 分 30 秒"),
    ],
    ids=["seconds", "exact-minutes", "minutes-and-seconds"],
)
def test_format_idle_todo_nudge_notice_is_neutral_and_preserves_autonomy(idle_ms: int, expected_duration: str) -> None:
    """中性待办提醒只陈述持续时长与未完成项，明确不指定顺序、不自动转成执行目标。"""
    notice = format_idle_todo_nudge_notice(
        idle_ms=idle_ms,
        open_todos=["补甲鱼画墙最后一格", "给 Zune 重画黑耳小怪（缺材料）"],
    )
    assert notice.startswith(IDLE_TODO_NUDGE_PREFIX)
    assert expected_duration in notice
    assert "2 项未完成" in notice
    assert "- 补甲鱼画墙最后一格" in notice
    assert "- 给 Zune 重画黑耳小怪（缺材料）" in notice
    assert "不指定先做哪一项" in notice
    assert "不会自动转成执行目标" in notice
    assert "由你自己决定" in notice


def test_format_idle_todo_nudge_notice_caps_items_and_returns_empty_when_none() -> None:
    """无未完成待办返回空串；条目过多时按上限截断并注明剩余条数。"""
    assert format_idle_todo_nudge_notice(idle_ms=180_000, open_todos=[]) == ""
    assert format_idle_todo_nudge_notice(idle_ms=180_000, open_todos=["", "   "]) == ""

    many = [f"待办事项 {idx}" for idx in range(1, MAX_IDLE_TODO_NUDGE_ITEMS + 4)]
    notice = format_idle_todo_nudge_notice(idle_ms=180_000, open_todos=many)
    assert f"{len(many)} 项未完成" in notice
    assert f"- 待办事项 {MAX_IDLE_TODO_NUDGE_ITEMS}" in notice
    assert f"- 待办事项 {MAX_IDLE_TODO_NUDGE_ITEMS + 1}" not in notice
    assert "其余 3 项未展开" in notice


def test_format_lead_idle_wakeup_notice_appends_open_todos_only_when_present() -> None:
    """短休眠唤醒文案：无未完成待办保持原样，有未完成待办时附在末尾且不指定顺序。"""
    plain = format_lead_idle_wakeup_notice(open_todos=())
    assert plain.startswith("[系统] 短暂休整结束")
    assert "当前未完成待办" not in plain

    with_todos = format_lead_idle_wakeup_notice(open_todos=["补甲鱼画墙最后一格", "给 Zune 重画黑耳小怪"])
    assert with_todos.startswith("[系统] 短暂休整结束")
    assert "当前未完成待办：补甲鱼画墙最后一格；给 Zune 重画黑耳小怪。" in with_todos


def test_watchdog_wakeup_notice_carries_open_todos_and_keeps_empty_clean() -> None:
    """挂起无进展核对唤醒文案：无待办时不附加待办句，有待办时附上未完成待办清单并保持中性。"""
    plain = watchdog_wakeup_notice([11], 32.0, doings={11: "第 2 步：游向海面"})
    assert "当前未完成待办" not in plain

    with_todos = watchdog_wakeup_notice(
        [11],
        32.0,
        doings={11: "第 2 步：游向海面"},
        open_todos=["补甲鱼画墙最后一格", "凑齐重画材料"],
    )
    assert "请核对现场进展" in with_todos
    assert "可直接结束本轮继续等待" in with_todos
    assert "当前未完成待办：补甲鱼画墙最后一格；凑齐重画材料。" in with_todos
    assert "卡住了就取消它" not in with_todos

    combined = watchdog_wakeup_notice(
        [11],
        125.0,
        doings={11: "第 1 步：搜寻"},
        stop_loss_hint=" 提示：搜寻/获取类目标已超时。",
        open_todos=["补甲鱼画墙最后一格"],
    )
    assert "提示：搜寻/获取类目标已超时。" in combined
    assert "当前未完成待办：补甲鱼画墙最后一格。" in combined


# ======================================================================
# 2. 端到端集成测试：无主目标待办提醒触发、冷却、跨静默提醒保计时与反例
# ======================================================================


async def test_lead_idle_with_open_todos_injects_neutral_nudge_after_threshold_and_respects_cooldown() -> None:
    """主控态无在跑主目标+有未完成待办达阈值注入中性 [待办提醒]；不含已完成项；中途静默提醒不重置计时；冷却期内不重复；不自动发起目标。"""
    clock = ManualClock(1000.0)
    server = FakeMaicraft()
    bus = EventBus(enable_stats=False)
    turn = [0]

    def script(messages: List[Dict[str, Any]]) -> Response:
        turn[0] += 1
        if turn[0] == 1:
            return _resp(
                "整理本场待办",
                calls=[
                    _call(
                        "minecraft_todo",
                        {
                            "action": "write",
                            "todos": [
                                {"content": "小猪彩蛋粉羊毛", "status": "done"},
                                {"content": "补甲鱼画墙最后一格", "status": "pending"},
                                {"content": "给 Zune 重画黑耳小怪", "status": "in_progress"},
                            ],
                        },
                        "c-todo",
                    )
                ],
            )
        return _resp("先继续观望一下现场")

    cfg, wakeup_s = _nudge_config(events_wait_ms=1000, threshold_ms=180_000, cooldown_ms=300_000)
    agent, llm, _ = await make_minecraft_agent(
        server,
        script,
        bus=bus,
        live=True,
        clock=clock,
        lead_idle_wakeup_s=wakeup_s,
        config=cfg,
    )
    try:
        assert (
            await agent.enter_lead(
                LeadHandoverContext(segment_id="seg-idle", segment_title="自由推进", segment_goal="推进存档待办")
            )
            is True
        )
        # 开局写待办 + 防空转两次提醒后挂起
        await _wait_until(lambda: agent.observation()["lead_idle_waiting"] and not agent.batch_active)
        # 触发一页事件巡检建立无主目标起始时刻
        server.body_event("sky_changed", "微风拂过")
        await _wait_until(lambda: len(server.calls_to("events")) >= 3)
        calls_before_threshold = len(llm.seen)

        # 推进 120 秒（未满 180 秒阈值）并触发巡检：不得注入 [待办提醒]
        clock.advance(120.0)
        events_before_under = len(server.calls_to("events"))
        server.body_event("sky_changed", "云层飘过")
        await _wait_until(lambda: len(server.calls_to("events")) > events_before_under)
        assert len(llm.seen) == calls_before_threshold
        assert _idle_todo_nudge_messages(llm.seen[-1]) == []

        # 中途插入一次周期性静默提醒唤醒（非主目标活动）：不得重置无主目标累计计时
        clock.advance(10.0)
        calls_before_silence = len(llm.seen)
        agent.receive_silence_nudge(silent_ms=75_000)
        await _wait_until(lambda: len(llm.seen) > calls_before_silence and not agent.batch_active)
        assert SILENCE_NUDGE_PREFIX in _user_texts(llm.seen[-1])
        assert _idle_todo_nudge_messages(llm.seen[-1]) == []

        # 补足剩余 50 秒（累计 180 秒 >= 阈值）：触发巡检后注入中性 [待办提醒]
        calls_before_nudge = len(llm.seen)
        clock.advance(50.0)
        server.body_event("sky_changed", "夕阳西下")
        await _wait_until(
            lambda: len(llm.seen) > calls_before_nudge
            and bool(_idle_todo_nudge_messages(llm.seen[-1]))
            and not agent.batch_active
        )
        nudge_msgs = _idle_todo_nudge_messages(llm.seen[-1])
        assert len(nudge_msgs) == 1, "模型上下文必须收到 1 条 [待办提醒]"
        latest_nudge = nudge_msgs[-1]
        assert "约 3 分钟" in latest_nudge
        assert "补甲鱼画墙最后一格" in latest_nudge
        assert "给 Zune 重画黑耳小怪" in latest_nudge
        assert "小猪彩蛋粉羊毛" not in latest_nudge
        assert "不指定先做哪一项" in latest_nudge
        assert "不会自动转成执行目标" in latest_nudge
        # 绝不自动把待办转成执行目标
        assert agent.tracked_goal_ids == []
        assert server.calls_to("maicraft_execute") == []

        # 冷却期内（推进 200 秒 < 300 秒冷却）：不得重复注入第二条 [待办提醒]
        baseline_count = len(nudge_msgs)
        calls_during_cooldown = len(llm.seen)
        clock.advance(200.0)
        events_before_cd = len(server.calls_to("events"))
        server.body_event("sky_changed", "夜幕降临")
        await _wait_until(lambda: len(server.calls_to("events")) > events_before_cd)
        assert len(llm.seen) == calls_during_cooldown

        # 补足 100 秒（满 300 秒冷却）且仍无在跑主目标：触发第二次中性 [待办提醒]
        clock.advance(100.0)
        server.body_event("sky_changed", "星光出现")
        await _wait_until(
            lambda: len(llm.seen) > calls_during_cooldown
            and len(_idle_todo_nudge_messages(llm.seen[-1])) == baseline_count + 1
            and not agent.batch_active
        )
        second_nudges = _idle_todo_nudge_messages(llm.seen[-1])
        assert "约 8 分钟" in second_nudges[-1]
        assert agent.tracked_goal_ids == []
    finally:
        await agent.stop()
        await bus.cleanup()


async def test_lead_idle_todo_nudge_suppressed_while_main_goal_running_and_resets_after_finish() -> None:
    """反例：有在跑主目标时持续超阈值也不触发 [待办提醒]；目标结束后重新起算完整阈值才会触发。"""
    clock = ManualClock(2000.0)
    server = FakeMaicraft()
    bus = EventBus(enable_stats=False)
    turn = [0]

    def script(messages: List[Dict[str, Any]]) -> Response:
        turn[0] += 1
        if turn[0] == 1:
            return _resp(
                "记待办并开工收集木材",
                calls=[
                    _call(
                        "minecraft_todo",
                        {
                            "action": "write",
                            "todos": [
                                {"content": "收集橡木原木", "status": "in_progress"},
                                {"content": "补甲鱼画墙最后一格", "status": "pending"},
                            ],
                        },
                        "c-todo",
                    ),
                    _call(
                        "maicraft_execute",
                        {"goal": {"ability": "gather", "purpose": "砍橡木"}},
                        "c-gather",
                    ),
                ],
            )
        if turn[0] == 2:
            return _resp("目标在后台跑，先让出等待")
        return _resp("先看看情况")

    cfg, wakeup_s = _nudge_config(events_wait_ms=1000, threshold_ms=120_000, cooldown_ms=300_000)
    agent, llm, _ = await make_minecraft_agent(
        server,
        script,
        bus=bus,
        live=True,
        clock=clock,
        lead_idle_wakeup_s=wakeup_s,
        config=cfg,
    )
    try:
        assert (
            await agent.enter_lead(
                LeadHandoverContext(segment_id="seg-work", segment_title="施工", segment_goal="推进建造")
            )
            is True
        )
        await _wait_until(lambda: agent.tracked_goal_ids == [1] and not agent.batch_active)

        # 目标在跑期间推进 200 秒（远超 120 秒阈值），并制造普通事件页巡检：不触发 [待办提醒]
        clock.advance(100.0)
        server.body_event("sky_changed", "晴空万里")
        await _wait_until(lambda: len(server.calls_to("events")) >= 3)
        clock.advance(100.0)
        events_before = len(server.calls_to("events"))
        server.body_event("sky_changed", "微风轻吹")
        await _wait_until(lambda: len(server.calls_to("events")) > events_before)
        assert all(_idle_todo_nudge_messages(seen) == [] for seen in llm.seen)

        # 结束后台目标：目标结束后回到无主目标态，计时须从此刻重新起算
        calls_before_finish = len(llm.seen)
        server.finish(1, status="done", summary="收集到 5 块橡木原木")
        await _wait_until(
            lambda: agent.tracked_goal_ids == [] and len(llm.seen) > calls_before_finish and not agent.batch_active
        )

        # 触发巡检锚定新的无主目标起点，随后推进 90 秒（< 120 秒）：不提前触发
        events_anchor = len(server.calls_to("events"))
        server.body_event("sky_changed", "薄云飘过")
        await _wait_until(lambda: len(server.calls_to("events")) > events_anchor)
        calls_before_early = len(llm.seen)
        clock.advance(90.0)
        events_early = len(server.calls_to("events"))
        server.body_event("sky_changed", "微风阵阵")
        await _wait_until(lambda: len(server.calls_to("events")) > events_early)
        assert len(llm.seen) == calls_before_early

        # 再推进 35 秒（总计 125 秒 >= 120 秒）：如期触发 [待办提醒]，且已完成项不列出
        clock.advance(35.0)
        server.body_event("sky_changed", "天色转暗")
        await _wait_until(
            lambda: len(llm.seen) > calls_before_early
            and bool(_idle_todo_nudge_messages(llm.seen[-1]))
            and not agent.batch_active
        )
        nudges = _idle_todo_nudge_messages(llm.seen[-1])
        assert nudges
        assert "补甲鱼画墙最后一格" in nudges[-1]
        assert "收集橡木原木" in nudges[-1]  # 仍为 in_progress 未标 done
    finally:
        await agent.stop()
        await bus.cleanup()


async def test_lead_idle_todo_nudge_does_not_trigger_without_open_todos_and_starts_fresh_when_added() -> None:
    """反例：无待办或全部待办已完成时不触发；后续新写待办后从写入时刻重新起算阈值。"""
    clock = ManualClock(3000.0)
    server = FakeMaicraft()
    bus = EventBus(enable_stats=False)
    wrote_new_todo = [False]

    def script(messages: List[Dict[str, Any]]) -> Response:
        if wrote_new_todo[0]:
            wrote_new_todo[0] = False
            return _resp(
                "记一条新待办",
                calls=[
                    _call(
                        "minecraft_todo",
                        {"action": "write", "todos": [{"content": "补甲鱼画墙最后一格", "status": "pending"}]},
                        "c-todo-late",
                    )
                ],
            )
        return _resp("眼下没有待办，继续等事件")

    cfg, wakeup_s = _nudge_config(events_wait_ms=1000, threshold_ms=120_000, cooldown_ms=300_000)
    agent, llm, _ = await make_minecraft_agent(
        server,
        script,
        bus=bus,
        live=True,
        clock=clock,
        lead_idle_wakeup_s=wakeup_s,
        config=cfg,
    )
    try:
        assert (
            await agent.enter_lead(
                LeadHandoverContext(segment_id="seg-empty", segment_title="空闲", segment_goal="自由安排")
            )
            is True
        )
        await _wait_until(lambda: len(llm.seen) >= 1 and not agent.batch_active)

        # 无待办推进 300 秒（远超 120 秒阈值）：绝不触发 [待办提醒]
        clock.advance(150.0)
        server.body_event("sky_changed", "微风")
        await _wait_until(lambda: len(server.calls_to("events")) >= 3)
        clock.advance(150.0)
        events_before = len(server.calls_to("events"))
        server.body_event("sky_changed", "晴朗")
        await _wait_until(lambda: len(server.calls_to("events")) > events_before)
        assert all(_idle_todo_nudge_messages(seen) == [] for seen in llm.seen)

        # 通过公开递话触发模型写入一条新待办，之后仍不启动目标
        calls_before_add = len(llm.seen)
        wrote_new_todo[0] = True
        assert agent.receive_prompt(content="先记一下待补甲鱼画墙最后一格", source="运营") is True
        await _wait_until(lambda: len(llm.seen) > calls_before_add and not agent.batch_active)

        # 锚定起点后推进 60 秒（< 120 秒）：不得把此前无待办期算进去提前触发
        events_anchor = len(server.calls_to("events"))
        server.body_event("sky_changed", "薄雾")
        await _wait_until(lambda: len(server.calls_to("events")) > events_anchor)
        calls_before_early = len(llm.seen)
        clock.advance(60.0)
        events_early = len(server.calls_to("events"))
        server.body_event("sky_changed", "微风起")
        await _wait_until(lambda: len(server.calls_to("events")) > events_early)
        assert len(llm.seen) == calls_before_early

        # 再推进 65 秒（总计 125 秒 >= 120 秒）：正常触发
        clock.advance(65.0)
        server.body_event("sky_changed", "云散")
        await _wait_until(
            lambda: len(llm.seen) > calls_before_early
            and bool(_idle_todo_nudge_messages(llm.seen[-1]))
            and not agent.batch_active
        )
    finally:
        await agent.stop()
        await bus.cleanup()


@pytest.mark.parametrize(
    ("in_lead", "threshold_ms"),
    [
        (True, 0),
        (False, 180_000),
    ],
    ids=["disabled-by-zero-threshold", "outside-lead-mode"],
)
async def test_idle_todo_nudge_disabled_or_outside_lead_mode_never_fires(in_lead: bool, threshold_ms: int) -> None:
    """反例：阈值设为 0 关闭提醒，或非主控态（委派态）下均绝不触发 [待办提醒]。"""
    clock = ManualClock(4000.0)
    server = FakeMaicraft()
    bus = EventBus(enable_stats=False)
    wrote = [False]

    def script(messages: List[Dict[str, Any]]) -> Response:
        if in_lead and not wrote[0]:
            wrote[0] = True
            return _resp(
                "记录待办",
                calls=[
                    _call(
                        "minecraft_todo",
                        {"action": "write", "todos": [{"content": "补甲鱼画墙最后一格", "status": "pending"}]},
                        "c-todo",
                    )
                ],
            )
        return _resp("收到，等待下一步指令")

    cfg, wakeup_s = _nudge_config(events_wait_ms=1000, threshold_ms=threshold_ms, cooldown_ms=60_000)
    agent, llm, _ = await make_minecraft_agent(
        server,
        script,
        bus=bus,
        live=True,
        clock=clock,
        lead_idle_wakeup_s=wakeup_s,
        config=cfg,
    )
    try:
        if in_lead:
            assert (
                await agent.enter_lead(
                    LeadHandoverContext(segment_id="seg-off", segment_title="测试", segment_goal="测试")
                )
                is True
            )
            await _wait_until(lambda: len(llm.seen) >= 2 and not agent.batch_active)
        else:
            agent.receive_delegation(instruction="先看看周边情况", task_id="d-no-nudge")
            await _wait_until(lambda: len(llm.seen) >= 1 and not agent.batch_active)

        clock.advance(300.0)
        events_before = len(server.calls_to("events"))
        server.body_event("sky_changed", "微风")
        await _wait_until(lambda: len(server.calls_to("events")) > events_before)

        clock.advance(300.0)
        events_mid = len(server.calls_to("events"))
        server.body_event("sky_changed", "天晴")
        await _wait_until(lambda: len(server.calls_to("events")) > events_mid)
        assert all(_idle_todo_nudge_messages(seen) == [] for seen in llm.seen)
    finally:
        await agent.stop()
        await bus.cleanup()


async def test_yield_and_reenter_lead_clears_idle_todo_nudge_timer_and_cooldown() -> None:
    """退主控再重进主控时，周期复位清理待办提醒计时与冷却：旧主控的累计时长与冷却不带入新一段主控。"""
    clock = ManualClock(6000.0)
    server = FakeMaicraft()
    bus = EventBus(enable_stats=False)
    seeded = [False]

    def script(messages: List[Dict[str, Any]]) -> Response:
        if not seeded[0]:
            seeded[0] = True
            return _resp(
                "建立待办",
                calls=[
                    _call(
                        "minecraft_todo",
                        {"action": "write", "todos": [{"content": "补甲鱼画墙最后一格", "status": "pending"}]},
                        "c-todo",
                    )
                ],
            )
        return _resp("先等等看")

    cfg, wakeup_s = _nudge_config(events_wait_ms=1000, threshold_ms=120_000, cooldown_ms=300_000)
    agent, llm, _ = await make_minecraft_agent(
        server,
        script,
        bus=bus,
        live=True,
        clock=clock,
        lead_idle_wakeup_s=wakeup_s,
        config=cfg,
    )
    try:
        assert (
            await agent.enter_lead(LeadHandoverContext(segment_id="seg-1", segment_title="第一段", segment_goal="测试"))
            is True
        )
        await _wait_until(lambda: agent.observation()["lead_idle_waiting"] and not agent.batch_active)

        # 第一段主控推进满阈值并触发首次提醒（同时写入 300s 冷却）
        server.body_event("sky_changed", "微风")
        await _wait_until(lambda: len(server.calls_to("events")) >= 3)
        calls_before_first = len(llm.seen)
        clock.advance(120.0)
        server.body_event("sky_changed", "晴朗")
        await _wait_until(
            lambda: len(llm.seen) > calls_before_first
            and len(_idle_todo_nudge_messages(llm.seen[-1])) == 1
            and not agent.batch_active
        )

        # 退主控后重新接主控（仍在 300s 冷却窗口内）：计时起点与冷却都应清空
        calls_before_reenter = len(llm.seen)
        await agent.yield_lead(reason="switch_segment")
        assert (
            await agent.enter_lead(LeadHandoverContext(segment_id="seg-2", segment_title="第二段", segment_goal="测试"))
            is True
        )
        await _wait_until(
            lambda: len(llm.seen) > calls_before_reenter
            and agent.observation()["lead_idle_waiting"]
            and not agent.batch_active
        )
        baseline = len(_idle_todo_nudge_messages(llm.seen[-1]))
        assert baseline == 0

        # 新一段主控锚定起点后仅推进 60s（< 120s）：不得沿用上一段计时立即触发
        events_anchor = len(server.calls_to("events"))
        server.body_event("sky_changed", "薄云")
        await _wait_until(lambda: len(server.calls_to("events")) > events_anchor)
        calls_before_early = len(llm.seen)
        clock.advance(60.0)
        events_early = len(server.calls_to("events"))
        server.body_event("sky_changed", "微风起")
        await _wait_until(lambda: len(server.calls_to("events")) > events_early)
        assert len(llm.seen) == calls_before_early

        # 再推进 65s（满 120s）：旧冷却已被清，正常触发第二段主控的新提醒
        clock.advance(65.0)
        server.body_event("sky_changed", "云开")
        await _wait_until(
            lambda: len(llm.seen) > calls_before_early
            and len(_idle_todo_nudge_messages(llm.seen[-1])) == baseline + 1
            and not agent.batch_active
        )
    finally:
        await agent.stop()
        await bus.cleanup()


# ======================================================================
# 3. 端到端集成测试：挂起无进展唤醒文案携带未完成待办（及无待办反例）
# ======================================================================


@pytest.mark.parametrize(
    ("todos", "expect_present", "expected_open", "forbidden_done"),
    [
        (
            [
                {"content": "补甲鱼画墙最后一格", "status": "pending"},
                {"content": "给 Zune 重画黑耳小怪", "status": "in_progress"},
                {"content": "已完成的粉羊毛彩蛋", "status": "done"},
            ],
            True,
            ("补甲鱼画墙最后一格", "给 Zune 重画黑耳小怪"),
            "已完成的粉羊毛彩蛋",
        ),
        (
            [{"content": "已经办完的事", "status": "done"}],
            False,
            (),
            "已经办完的事",
        ),
    ],
    ids=["with-open-todos", "without-open-todos"],
)
async def test_suspension_stall_watchdog_wakeup_carries_open_todos_only(
    todos: List[Dict[str, Any]],
    expect_present: bool,
    expected_open: tuple[str, ...],
    forbidden_done: str,
) -> None:
    """挂起无进展唤醒叫醒核对现场时：未完成待办一并带进唤醒文案（排除 done 项）；无未完成待办时不附待办句。"""
    clock = ManualClock(5000.0)
    server = FakeMaicraft()
    bus = EventBus(enable_stats=False)
    rounds = iter(
        [
            _resp(
                "记录待办并开始采集",
                calls=[
                    _call("minecraft_todo", {"action": "write", "todos": todos}, "c-todo"),
                    _call("maicraft_execute", {"goal": {"ability": "gather", "purpose": "砍树"}}, "c-gather"),
                ],
            ),
            _resp("目标在后台跑，结束本轮等通知"),
        ]
    )

    def script(messages: List[Dict[str, Any]]) -> Response:
        text = str(history_messages(messages)[-1].get("content") or "")
        if "[系统] 挂起的目标" in text and "核对现场进展" in text:
            return _resp("收到核对提示，先继续观察")
        try:
            return next(rounds)
        except StopIteration:
            return _resp("继续等")

    cfg = MinecraftConfig(
        mcp=OFFLINE_MCP_CONFIG,
        events_wait_ms=1000,
        commentary_guard_window_ms=0,
        idle_todo_nudge=MinecraftIdleTodoNudgeConfig(threshold_ms=0, cooldown_ms=300_000),
    )
    agent, llm, _ = await make_minecraft_agent(
        server,
        script,
        bus=bus,
        live=True,
        clock=clock,
        lead_idle_wakeup_s=0.0,
        config=cfg,
    )
    try:
        agent.receive_delegation(instruction="砍点木头", task_id="d-watchdog-todo")
        await _wait_until(lambda: agent.tracked_goal_ids == [1] and not agent.batch_active)

        calls_before_wake = len(llm.seen)
        clock.advance(31.0)
        server.wake_events()
        await _wait_until(
            lambda: len(llm.seen) > calls_before_wake
            and "请核对现场进展" in _user_texts(llm.seen[-1])
            and not agent.batch_active
        )
        wakeup_msgs = [
            str(msg.get("content") or "")
            for msg in history_messages(llm.seen[-1])
            if isinstance(msg.get("content"), str) and "请核对现场进展" in msg["content"]
        ]
        assert wakeup_msgs
        wakeup_text = wakeup_msgs[-1]
        if expect_present:
            assert "当前未完成待办：" in wakeup_text
            for item in expected_open:
                assert item in wakeup_text
            assert forbidden_done not in wakeup_text
        else:
            assert "当前未完成待办" not in wakeup_text
            assert forbidden_done not in wakeup_text
    finally:
        await agent.stop()
        await bus.cleanup()
