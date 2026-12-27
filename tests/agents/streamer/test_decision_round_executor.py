"""DecisionRoundExecutor：决策结果视图、可观测事件顺序、失败与沉默分支的记录，以及原因码中文文案"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agents.streamer.config import StreamerProactiveConfig
from src.agents.streamer.decision_executor import (
    DecisionRoundExecutor,
    _silent_reason_text,
    trigger_cause_text,
)
from src.agents.streamer.planner import RoundOutcome
from src.agents.streamer.proactive_trigger import ProactiveTrigger
from src.agents.streamer.session_scope import ClosingSession, WindowMaterials
from src.agents.streamer.stats import StreamerStats
from src.agents.streamer.timeline import GameEventBatch
from src.agents.streamer.trigger_cause import TriggerCause, TriggerKind
from src.modules.events.names import CoreEvents
from src.modules.utils.time_utils import now_ms

_OKAY_OUTCOME = RoundOutcome(
    replied=True,
    target="m1",
    reply_to="m1",
    topic_summary="闲聊",
    reply_guidance="热情一点",
    silent_reason=None,
    reply_duration_ms=12,
    reply_payload={"speech": "你好呀", "emotion": {"name": "happy", "intensity": 0.5}, "actions": []},
)


def _make_event_bus() -> tuple[MagicMock, list]:
    """emit 记录式 stub：(调用参数列表, bus)。"""
    emissions: list = []
    bus = MagicMock()

    async def _emit(event_name, payload, source=None):
        emissions.append((event_name, payload, source))

    bus.emit = AsyncMock(side_effect=_emit)
    return bus, emissions


def _make_executor(outcome, *, planner_error: bool = False) -> tuple[DecisionRoundExecutor, dict]:
    """构造 executor + 依赖桩；返回 (executor, deps) 便于断言。"""
    planner = MagicMock()
    if planner_error:
        planner.plan = AsyncMock(side_effect=RuntimeError("boom"))
    else:
        # 原始输出与请求指针随 outcome 带回（plan() 的返回值契约）
        planner.plan = AsyncMock(return_value=replace(outcome, raw_content="RAW", llm_request_id="req_1"))

    speech = MagicMock()
    # dispatch 现为 async（发言事件同步发出契约）；返回值三元组不变
    speech.dispatch = AsyncMock(return_value=("你好呀", "happy", "utt_1_1"))

    room_state = MagicMock()
    proactive_trigger = MagicMock()
    # 发言放行限速的判定桩：默认不限速（限速行为有专属单测，见 test_paced_proactive_round_*）
    proactive_trigger.should_pace_speech = MagicMock(return_value=False)
    proactive_trigger.speech_release_wait_ms = MagicMock(return_value=0)
    stats = StreamerStats()
    bus, emissions = _make_event_bus()
    window_opener = AsyncMock(return_value=WindowMaterials(history=[], game_batch=GameEventBatch()))

    executor = DecisionRoundExecutor(
        planner=planner,
        speech=speech,
        event_bus=bus,
        room_state=room_state,
        proactive_trigger=proactive_trigger,
        stats=stats,
        thinking_sink=None,
        thinking_enabled=False,
        window_opener=window_opener,
        rundown_text_provider=MagicMock(return_value=None),
    )
    deps = {
        "planner": planner,
        "speech": speech,
        "window_opener": window_opener,
        "room_state": room_state,
        "proactive_trigger": proactive_trigger,
        "stats": stats,
        "emissions": emissions,
    }
    return executor, deps


async def test_window_opener_runs_once_per_round():
    """开窗器每轮恰好调用一次（落时间线先于读取的顺序不变量由 SessionScope.open_window 内化，在此只锁 executor 侧调用纪律）。"""
    window_opener = AsyncMock(return_value=WindowMaterials(history=[], game_batch=GameEventBatch()))

    planner = MagicMock()
    planner.plan = AsyncMock(return_value=replace(_OKAY_OUTCOME, raw_content="RAW"))
    speech = MagicMock()
    speech.dispatch = AsyncMock(return_value=None)
    executor = DecisionRoundExecutor(
        planner=planner,
        speech=speech,
        event_bus=None,
        room_state=MagicMock(),
        proactive_trigger=MagicMock(),
        stats=StreamerStats(),
        thinking_sink=None,
        thinking_enabled=False,
        window_opener=window_opener,
        rundown_text_provider=MagicMock(return_value=None),
    )

    await executor.execute([], forced=False, trigger_cause=TriggerCause(kind=TriggerKind.BATCH_FULL))

    window_opener.assert_awaited_once()


@pytest.mark.parametrize(
    ("closing", "scope_pk", "stamped_pk"),
    [
        (None, None, 0),
        (ClosingSession(live_session_id=42, kind="rehearsal", started_at_ms=1_000), 42, 42),
    ],
    ids=["regular_round", "signoff_round"],
)
async def test_closing_session_scopes_window_and_speech(closing, scope_pk, stamped_pk):
    """收播道别那一轮：按正在结束的场次开窗、道别句带这一场的编号；其余轮次交给场次解析与盖章。"""
    executor, deps = _make_executor(_OKAY_OUTCOME)

    await executor.execute(
        [],
        forced=True,
        trigger_cause=TriggerCause(kind=TriggerKind.SIGNOFF),
        proactive=True,
        closing_session=closing,
    )

    deps["window_opener"].assert_awaited_once_with(scope_pk=scope_pk)
    assert deps["speech"].dispatch.await_args.kwargs["live_session_id"] == stamped_pk


# happy：一轮决策的完整产出


async def test_execute_full_round_emits_stage_and_decision():
    executor, deps = _make_executor(_OKAY_OUTCOME)
    batch = [MagicMock(message_id="m1", content="主播好", user=MagicMock(id="u1", name="观众"))]

    result = await executor.execute(batch, forced=False, trigger_cause=TriggerCause(kind=TriggerKind.BATCH_FULL))

    # 结果视图键完整（外部契约）
    assert set(result.keys()) == {
        "round_id",
        "trigger_reason",
        "proactive",
        "forced",
        "plan",
        "speech",
        "emotion",
        "utterance_id",
        "reply_to_message_id",
        "silent_reason",
        "error",
        "planner_raw",
        "llm_request_id",
        "planner_duration_ms",
        "reply_duration_ms",
        "total_duration_ms",
    }
    assert (result["speech"], result["emotion"], result["utterance_id"]) == ("你好呀", "happy", "utt_1_1")
    assert result["plan"]["should_reply"] is True and result["error"] is None
    assert result["round_id"].startswith("rnd_")

    # planning → decision → idle，各自带来源标识
    assert [(name, source) for name, _, source in deps["emissions"]] == [
        (CoreEvents.STREAMER_STAGE, "streamer_agent.stage"),
        (CoreEvents.PLANNER_DECISION, "streamer_agent.decision"),
        (CoreEvents.STREAMER_STAGE, "streamer_agent.stage"),
    ]

    # 发言管线与记录
    deps["speech"].dispatch.assert_called_once()
    deps["room_state"].record_speech.assert_called_once()
    assert deps["stats"].total_replies == 1
    assert deps["stats"].total_no_action == 0

    # 非 proactive 不记录触发
    deps["proactive_trigger"].record_trigger.assert_not_called()


async def test_execute_proactive_records_trigger_with_reason_body():
    outcome = replace(_OKAY_OUTCOME, reply_payload={"speech": "大家好", "emotion": "", "actions": []})
    executor, deps = _make_executor(outcome)

    await executor.execute([], forced=False, trigger_cause=TriggerCause(kind=TriggerKind.COLD), proactive=True)

    deps["proactive_trigger"].record_trigger.assert_called_once()
    kind = deps["proactive_trigger"].record_trigger.call_args.args[0]
    assert kind is TriggerKind.COLD
    assert deps["stats"].total_proactive == 0  # total_proactive 由调度半记，执行半不碰


# 边界：planner 失败路径（早返回语义逐字锁定）


async def test_planner_exception_short_circuits_with_error_prefix():
    executor, deps = _make_executor(None, planner_error=True)

    result = await executor.execute([], forced=False, trigger_cause=TriggerCause(kind=TriggerKind.BATCH_FULL))

    assert result["error"].startswith("planner_failed:")
    assert result["plan"] is None and result["speech"] is None
    stats = deps["stats"]
    assert (stats.planner_failures, stats.total_no_action, stats.total_replies) == (1, 1, 0)
    # 失败也走完全程：planning → decision → idle 三事件齐全
    order = [name for name, _, _ in deps["emissions"]]
    assert order == [CoreEvents.STREAMER_STAGE, CoreEvents.PLANNER_DECISION, CoreEvents.STREAMER_STAGE]
    deps["speech"].dispatch.assert_not_called()


@pytest.mark.parametrize(
    ("outcome", "error", "planner_failures", "replier_failures"),
    [
        (RoundOutcome(silent_reason="max_steps", reply_failures=2), None, 0, 2),
        (
            RoundOutcome(error="reply tool exploded"),
            "planner_failed: reply tool exploded",
            1,
            0,
        ),
    ],
    ids=["silent", "silent_with_error"],
)
async def test_no_reply_outcomes_count_no_action(outcome, error, planner_failures, replier_failures):
    executor, deps = _make_executor(outcome)
    result = await executor.execute([], forced=False, trigger_cause=TriggerCause(kind=TriggerKind.BATCH_FULL))

    assert result["plan"]["should_reply"] is False and result["error"] == error
    assert result["silent_reason"] == outcome.silent_reason
    stats = deps["stats"]
    assert (stats.total_no_action, stats.planner_failures, stats.replier_failures) == (
        1,
        planner_failures,
        replier_failures,
    )
    deps["speech"].dispatch.assert_not_called()


# 阶段补充文案：原因码 → 可读中文（面板 detail 不裸奔英文单词）


@pytest.mark.parametrize(
    ("cause", "proactive", "expected"),
    [
        (TriggerCause(kind=TriggerKind.FORCED), False, "付费触发（SC / 礼物 / 上舰）"),
        (TriggerCause(kind=TriggerKind.BATCH_FULL), False, "弹幕攒满一批"),
        (TriggerCause(kind=TriggerKind.WINDOW_EXPIRED), False, "聚合窗口到期"),
        (TriggerCause(kind=TriggerKind.IDLE_COMPENSATION), False, "冷场补足一批"),
        (TriggerCause(kind=TriggerKind.COLD), True, "冷场主动开麦"),
        (TriggerCause(kind=TriggerKind.RUNDOWN), True, "流程单推进"),
        (TriggerCause(kind=TriggerKind.DASHBOARD_DEBUG), True, "控制台手动触发"),
        (TriggerCause(kind=TriggerKind.DASHBOARD_DEBUG), False, "控制台决策测试"),
    ],
)
def test_trigger_cause_text_maps_known_kinds(cause: TriggerCause, proactive: bool, expected: str):
    assert trigger_cause_text(cause, proactive=proactive) == expected


def test_silent_reason_text_maps_known_codes():
    texts = [_silent_reason_text(r) for r in ("natural", "max_steps", "brand_new_reason")]
    assert texts == ["自然终止", "超出步数上限", "brand_new_reason"]


async def test_execute_emits_human_readable_stage_detail():
    executor, deps = _make_executor(_OKAY_OUTCOME)

    await executor.execute([], forced=False, trigger_cause=TriggerCause(kind=TriggerKind.WINDOW_EXPIRED))

    stage_details = [p.detail for name, p, _ in deps["emissions"] if name == CoreEvents.STREAMER_STAGE]
    assert stage_details == ["聚合窗口到期", "决策轮结束：发言已出"]


async def test_silent_proactive_round_records_silent_cooldown_only_when_proactive() -> None:
    """主动轮走完未开口时通知触发器进入主动沉默冷却；普通弹幕批沉默不触碰主动冷却。"""
    executor, deps = _make_executor(RoundOutcome(silent_reason="natural"))

    await executor.execute([], forced=False, trigger_cause=TriggerCause(kind=TriggerKind.BATCH_FULL), proactive=False)
    deps["proactive_trigger"].record_silent_round.assert_not_called()

    await executor.execute([], forced=False, trigger_cause=TriggerCause(kind=TriggerKind.RUNDOWN), proactive=True)
    deps["proactive_trigger"].record_silent_round.assert_called_once()


# 发言放行限速：距上次开口不足 rundown_ready_interval_ms 时，这句在放行前要等满差值；间隔只约束放行，不约束开窗


class _FakeClock:
    """可手拨的假时钟：sleep 即拨钟，等待不依赖真实时间流逝。"""

    def __init__(self) -> None:
        self.now_ms = 10_000_000
        self.sleeps: list[float] = []

    def __call__(self) -> int:
        return self.now_ms

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now_ms += int(seconds * 1000)


async def test_paced_proactive_round_waits_out_the_release_interval():
    """距上次开口 5 秒、间隔 15 秒：放行前等满差的 10 秒（假时钟验证），开口时刻刷新后再归零。"""
    from src.agents.streamer.proactive_trigger import ProactiveTrigger
    from src.agents.streamer.config import StreamerProactiveConfig

    clock = _FakeClock()
    trigger = ProactiveTrigger(StreamerProactiveConfig(enabled=True, rundown_ready_interval_ms=15_000))
    trigger.should_trigger(MagicMock(last_speech_ms=9_995_000), now_ms=clock.now_ms, rundown_ready=True)

    outcome = replace(_OKAY_OUTCOME, reply_payload={"speech": "大家好", "emotion": "", "actions": []})
    planner = MagicMock()
    planner.plan = AsyncMock(return_value=replace(outcome, raw_content="RAW", llm_request_id="req_1"))
    speech = MagicMock()
    speech.dispatch = AsyncMock(return_value=("大家好", "happy", "utt_1_1"))
    room_state = MagicMock()
    room_state.last_speech_ms = 9_995_000
    bus, _emissions = _make_event_bus()

    executor = DecisionRoundExecutor(
        planner=planner,
        speech=speech,
        event_bus=bus,
        room_state=room_state,
        proactive_trigger=trigger,
        stats=StreamerStats(),
        thinking_sink=None,
        thinking_enabled=False,
        window_opener=AsyncMock(return_value=WindowMaterials(history=[], game_batch=GameEventBatch())),
        rundown_text_provider=MagicMock(return_value=None),
        clock=clock,
        sleep=clock.sleep,
    )

    result = await executor.execute(
        [], forced=False, trigger_cause=TriggerCause(kind=TriggerKind.RUNDOWN), proactive=True
    )

    assert clock.sleeps == [10.0]  # 只等一次、等的就是差值
    assert result["speech"] == "大家好"
    speech.dispatch.assert_awaited_once()
    room_state.record_speech.assert_called_once_with(clock.now_ms)


async def test_pacing_skipped_when_release_gate_disallows():
    """should_pace_speech 判 False（如环节切换即时窗）：不等间隔，直接放行。"""
    from src.agents.streamer.proactive_trigger import ProactiveTrigger
    from src.agents.streamer.config import StreamerProactiveConfig

    clock = _FakeClock()
    trigger = ProactiveTrigger(StreamerProactiveConfig(enabled=True, rundown_ready_interval_ms=15_000))
    trigger.should_trigger(MagicMock(last_speech_ms=None), now_ms=clock.now_ms, rundown_pending=True)
    assert trigger.should_pace_speech(TriggerKind.RUNDOWN) is False

    outcome = replace(_OKAY_OUTCOME, reply_payload={"speech": "新环节开场", "emotion": "", "actions": []})
    planner = MagicMock()
    planner.plan = AsyncMock(return_value=replace(outcome, raw_content="RAW", llm_request_id="req_1"))
    speech = MagicMock()
    speech.dispatch = AsyncMock(return_value=("新环节开场", "happy", "utt_1_1"))
    room_state = MagicMock()
    room_state.last_speech_ms = clock.now_ms  # 刚开口：若误判限速会等满 15 秒
    executor = DecisionRoundExecutor(
        planner=planner,
        speech=speech,
        event_bus=None,
        room_state=room_state,
        proactive_trigger=trigger,
        stats=StreamerStats(),
        thinking_sink=None,
        thinking_enabled=False,
        window_opener=AsyncMock(return_value=WindowMaterials(history=[], game_batch=GameEventBatch())),
        rundown_text_provider=MagicMock(return_value=None),
        clock=clock,
        sleep=clock.sleep,
    )

    result = await executor.execute(
        [], forced=False, trigger_cause=TriggerCause(kind=TriggerKind.RUNDOWN), proactive=True
    )

    assert clock.sleeps == []  # 即时信号不等
    assert result["speech"] == "新环节开场"


async def test_paced_proactive_round_aborts_and_supersedes_on_fresh_input() -> None:
    """等待放行超出短容忍（>1s）且期间到达新输入：立即中止并撤回旧自主独白（pace_superseded），不计沉默冷却。"""
    clock = _FakeClock()
    trigger = ProactiveTrigger(
        StreamerProactiveConfig(enabled=True, rundown_ready_interval_ms=15_000, rundown_think_lead_ms=10_000)
    )
    trigger.should_trigger(MagicMock(last_speech_ms=9_995_000), now_ms=clock.now_ms, rundown_ready=True)

    version = 1
    kicked = 0

    async def _sleep_with_incoming(seconds: float) -> None:
        nonlocal version
        clock.sleeps.append(seconds)
        # 模拟等待期间来了新弹幕或玩家游戏聊天，版本号递增
        version += 1

    outcome = replace(_OKAY_OUTCOME, reply_payload={"speech": "旧自主独白", "emotion": "", "actions": []})
    planner = MagicMock()
    planner.plan = AsyncMock(return_value=replace(outcome, raw_content="RAW", llm_request_id="req_1"))
    speech = MagicMock()
    speech.dispatch = AsyncMock(return_value=("旧自主独白", "happy", "utt_1_1"))
    room_state = MagicMock()
    room_state.last_speech_ms = 9_995_000
    stats = StreamerStats()

    executor = DecisionRoundExecutor(
        planner=planner,
        speech=speech,
        event_bus=None,
        room_state=room_state,
        proactive_trigger=trigger,
        stats=stats,
        thinking_sink=None,
        thinking_enabled=False,
        window_opener=AsyncMock(return_value=WindowMaterials(history=[], game_batch=GameEventBatch())),
        rundown_text_provider=MagicMock(return_value=None),
        input_version_provider=lambda: version,
        on_pace_superseded=lambda: _inc_kick(),
        clock=clock,
        sleep=_sleep_with_incoming,
    )

    def _inc_kick() -> None:
        nonlocal kicked
        kicked += 1

    result = await executor.execute(
        [], forced=False, trigger_cause=TriggerCause(kind=TriggerKind.RUNDOWN), proactive=True
    )

    assert result["speech"] is None
    assert result["silent_reason"] == "pace_superseded"
    assert result["plan"]["should_reply"] is False
    speech.dispatch.assert_not_awaited()
    room_state.record_speech.assert_not_called()
    assert trigger.has_silent_cooldown is False  # 被新输入打断不是主动沉默，下一 tick 立即响应新输入
    assert kicked == 1
    assert stats.total_no_action == 1


async def test_paced_proactive_round_finishes_within_short_tolerance_despite_fresh_input() -> None:
    """剩余等待在短容忍（≤1s）内时，即使收到新输入也不撤回刚生成好的台词，平滑放行收尾。"""
    clock = _FakeClock()
    trigger = ProactiveTrigger(
        StreamerProactiveConfig(enabled=True, rundown_ready_interval_ms=15_000, rundown_think_lead_ms=10_000)
    )
    # 距离满 15s 只差 800ms（<= 1000ms 短容忍）
    trigger.should_trigger(MagicMock(last_speech_ms=9_985_800), now_ms=clock.now_ms, rundown_ready=True)

    version = 1

    async def _sleep_with_incoming(seconds: float) -> None:
        nonlocal version
        await clock.sleep(seconds)
        version += 1

    outcome = replace(_OKAY_OUTCOME, reply_payload={"speech": "马上就播的一句", "emotion": "", "actions": []})
    planner = MagicMock()
    planner.plan = AsyncMock(return_value=replace(outcome, raw_content="RAW", llm_request_id="req_1"))
    speech = MagicMock()
    speech.dispatch = AsyncMock(return_value=("马上就播的一句", "happy", "utt_1_1"))
    room_state = MagicMock()
    room_state.last_speech_ms = 9_985_800

    executor = DecisionRoundExecutor(
        planner=planner,
        speech=speech,
        event_bus=None,
        room_state=room_state,
        proactive_trigger=trigger,
        stats=StreamerStats(),
        thinking_sink=None,
        thinking_enabled=False,
        window_opener=AsyncMock(return_value=WindowMaterials(history=[], game_batch=GameEventBatch())),
        rundown_text_provider=MagicMock(return_value=None),
        input_version_provider=lambda: version,
        clock=clock,
        sleep=_sleep_with_incoming,
    )

    result = await executor.execute(
        [], forced=False, trigger_cause=TriggerCause(kind=TriggerKind.RUNDOWN), proactive=True
    )

    assert clock.sleeps == [0.8]
    assert result["speech"] == "马上就播的一句"
    speech.dispatch.assert_awaited_once()


async def test_paced_proactive_round_wakes_immediately_on_event() -> None:
    """使用默认可中断等待时，pace_wakeup 一置位立即醒来撤回旧独白，不空睡完整间隔。"""
    clock = _FakeClock()
    trigger = ProactiveTrigger(
        StreamerProactiveConfig(enabled=True, rundown_ready_interval_ms=15_000, rundown_think_lead_ms=10_000)
    )
    trigger.should_trigger(MagicMock(last_speech_ms=9_995_000), now_ms=clock.now_ms, rundown_ready=True)

    wakeup = asyncio.Event()
    version = 1

    async def _plan_and_schedule_wakeup(*_args, **_kwargs) -> RoundOutcome:
        loop = asyncio.get_running_loop()

        def _trigger_input() -> None:
            nonlocal version
            version += 1
            wakeup.set()

        loop.call_soon(_trigger_input)
        return replace(
            _OKAY_OUTCOME,
            reply_payload={"speech": "要被中断的旧台词", "emotion": "", "actions": []},
            raw_content="RAW",
            llm_request_id="req_1",
        )

    planner = MagicMock()
    planner.plan = AsyncMock(side_effect=_plan_and_schedule_wakeup)
    speech = MagicMock()
    speech.dispatch = AsyncMock(return_value=("要被中断的旧台词", "happy", "utt_1_1"))
    room_state = MagicMock()
    room_state.last_speech_ms = 9_995_000

    executor = DecisionRoundExecutor(
        planner=planner,
        speech=speech,
        event_bus=None,
        room_state=room_state,
        proactive_trigger=trigger,
        stats=StreamerStats(),
        thinking_sink=None,
        thinking_enabled=False,
        window_opener=AsyncMock(return_value=WindowMaterials(history=[], game_batch=GameEventBatch())),
        rundown_text_provider=MagicMock(return_value=None),
        input_version_provider=lambda: version,
        pace_wakeup=wakeup,
        clock=clock,
    )

    result = await asyncio.wait_for(
        executor.execute([], forced=False, trigger_cause=TriggerCause(kind=TriggerKind.RUNDOWN), proactive=True),
        timeout=1.0,
    )

    assert result["silent_reason"] == "pace_superseded"
    assert result["speech"] is None
    speech.dispatch.assert_not_awaited()


async def test_paced_short_non_interruptible_wait_does_not_spin_on_new_input() -> None:
    """不可中断短等待窗（0 < wait_ms <= tolerance）使用真实 asyncio.sleep + pace_wakeup 遇新输入时不忙等、正常放行。"""
    trigger = ProactiveTrigger(
        StreamerProactiveConfig(enabled=True, rundown_ready_interval_ms=5_000, rundown_think_lead_ms=5_000)
    )
    # 设上次开口在 4950ms 前，剩余等待约 50ms（落在 1000ms 不可中断短容忍内）
    last_spoken = now_ms() - 4_950
    trigger.should_trigger(MagicMock(last_speech_ms=last_spoken), now_ms=now_ms(), rundown_ready=True)

    wakeup = asyncio.Event()
    version = 1

    async def _plan_with_incoming_input(*_args, **_kwargs) -> RoundOutcome:
        # 思考阶段即到达新输入并置位 pace_wakeup：旧缺陷会在此触发 0-await 死循环
        nonlocal version
        version += 1
        wakeup.set()
        loop = asyncio.get_running_loop()
        loop.call_later(0.015, wakeup.set)
        return replace(
            _OKAY_OUTCOME,
            reply_payload={"speech": "短窗顺滑放行的一句", "emotion": "", "actions": []},
            raw_content="RAW",
            llm_request_id="req_short",
        )

    planner = MagicMock()
    planner.plan = AsyncMock(side_effect=_plan_with_incoming_input)
    speech = MagicMock()
    speech.dispatch = AsyncMock(return_value=("短窗顺滑放行的一句", "happy", "utt_short"))
    room_state = MagicMock()
    room_state.last_speech_ms = last_spoken

    # 统计 _pace_speech_release 里查剩余时间的次数：正常应远小于忙等死循环的数百/数千次
    wait_calls = 0
    orig_wait = trigger.speech_release_wait_ms

    def _counting_wait(last_ms: int | None, cur_ms: int) -> int:
        nonlocal wait_calls
        wait_calls += 1
        return orig_wait(last_ms, cur_ms)

    trigger.speech_release_wait_ms = _counting_wait  # type: ignore[method-assign]

    executor = DecisionRoundExecutor(
        planner=planner,
        speech=speech,
        event_bus=None,
        room_state=room_state,
        proactive_trigger=trigger,
        stats=StreamerStats(),
        thinking_sink=None,
        thinking_enabled=False,
        window_opener=AsyncMock(return_value=WindowMaterials(history=[], game_batch=GameEventBatch())),
        rundown_text_provider=MagicMock(return_value=None),
        input_version_provider=lambda: version,
        pace_wakeup=wakeup,
        clock=now_ms,
        pace_interrupt_tolerance_ms=1_000,
    )

    result = await asyncio.wait_for(
        executor.execute([], forced=False, trigger_cause=TriggerCause(kind=TriggerKind.RUNDOWN), proactive=True),
        timeout=1.0,
    )

    assert result["speech"] == "短窗顺滑放行的一句"
    assert result["silent_reason"] is None
    speech.dispatch.assert_awaited_once()
    # 不可中断短等待不进入 0-await 忙等：查剩余时间次数应在个位数以内
    assert wait_calls <= 6, f"疑似陷入忙等循环，speech_release_wait_ms 被调用 {wait_calls} 次"
