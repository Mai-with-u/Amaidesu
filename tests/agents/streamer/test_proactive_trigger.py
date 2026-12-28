"""ProactiveTrigger：主播主动发言的纯规则判定器（总开关、各触发源的优先级与限流豁免、统计规则）"""

from __future__ import annotations

import pytest

from src.agents.streamer.config import StreamerProactiveConfig
from src.agents.streamer.proactive_trigger import ProactiveTrigger
from src.agents.streamer.trigger_cause import TriggerKind


class _Room:
    """房间状态替身：last_message_ms 为 None 视为一直冷场。"""

    def __init__(self, last_speech_ms, last_message_ms=None, topic: str = "topic"):
        self.last_speech_ms = last_speech_ms
        self.last_message_ms = last_message_ms
        self._snapshot = {"topic_summary": topic}

    def is_cold(self, cold_timeout_ms, *, now_ms):
        return True if self.last_message_ms is None else (now_ms - self.last_message_ms) > cold_timeout_ms

    def get_snapshot(self, *, now_ms):
        return self._snapshot


def _trigger(**config) -> ProactiveTrigger:
    return ProactiveTrigger(StreamerProactiveConfig(enabled=True, **config))


def test_disabled_never_fires_except_for_reminders() -> None:
    disabled = ProactiveTrigger(StreamerProactiveConfig(enabled=False))
    room = _Room(last_speech_ms=None)
    for flag in ("rundown_pending", "game_pending", "rundown_overdue"):
        assert disabled.should_trigger(room, now_ms=10_000, **{flag: True}) is None
    assert disabled.should_trigger(room, now_ms=10_000) is None
    # 运营递话催醒必达：总开关关闭 + hourly 上限已满 + 无话题，三道闸全部豁免
    gated = ProactiveTrigger(StreamerProactiveConfig(enabled=False, max_per_hour=6, topic_required=True))
    silent_topic = _Room(last_speech_ms=5_000_000, topic="")
    assert gated.should_trigger(silent_topic, now_ms=10_000_000, reminder_pending=True) is TriggerKind.REMINDER


@pytest.mark.parametrize(
    ("flag", "reason"),
    [("rundown_pending", TriggerKind.RUNDOWN), ("game_pending", TriggerKind.GAME)],
)
def test_pending_sources_fire_immediately_and_bypass_the_three_rate_gates(flag: str, reason: str) -> None:
    trigger = _trigger(min_interval_ms=120_000, max_per_hour=6, topic_required=True)
    for i in range(6):
        trigger.record_trigger(TriggerKind.COLD, now_ms=9_000_000 + i)  # hourly 上限已满
    room = _Room(last_speech_ms=9_999_000, topic="")  # 刚说完话 + 无话题：三个拦截条件同时在场
    assert trigger.should_trigger(room, now_ms=10_000_000, **{flag: True}) == reason
    assert (
        trigger.should_trigger(room, now_ms=10_000_000, rundown_pending=True, rundown_overdue=True)
        is TriggerKind.RUNDOWN
    )
    assert trigger._last_overdue_ms is None  # pending 先行返回，不消费 overdue 冷却


@pytest.mark.parametrize(
    ("config", "speech_ms", "now_ms", "topic", "expected"),
    [
        ({"min_interval_ms": 120_000}, 5_000_000, 5_030_000, "topic", None),  # 刚说完 30 秒，未达 120 秒间隔
        ({"min_interval_ms": 120_000, "topic_required": False}, 5_000_000, 5_200_000, "topic", TriggerKind.EXTERNAL),
        ({"min_interval_ms": 0, "topic_required": True}, None, 10_000_000, "", None),  # 要求话题却没有话题
    ],
    ids=["too-soon", "after-min-interval", "no-topic"],
)
def test_external_is_highest_priority_but_obeys_interval_and_topic(config, speech_ms, now_ms, topic, expected) -> None:
    room = _Room(last_speech_ms=speech_ms, topic=topic)
    assert _trigger(**config).should_trigger(room, now_ms=now_ms, external_pending=True) == expected

    crowded = _trigger(min_interval_ms=0, cold_timeout_ms=1, topic_required=False)
    assert (
        crowded.should_trigger(_Room(None, None), now_ms=10_000_000, external_pending=True) is TriggerKind.EXTERNAL
    )  # 优先于冷场


def test_overdue_alarm_defaults_to_five_minute_cooldown() -> None:
    """默认冷却 5 分钟：60 秒时不重复提醒，到 5 分钟才再响。"""
    trigger = _trigger()
    room = _Room(last_speech_ms=None)
    assert trigger.should_trigger(room, now_ms=10_000_000, rundown_overdue=True) is TriggerKind.RUNDOWN
    assert trigger.should_trigger(room, now_ms=10_060_000, rundown_overdue=True) is None
    assert trigger.should_trigger(room, now_ms=10_299_999, rundown_overdue=True) is None
    assert trigger.should_trigger(room, now_ms=10_300_000, rundown_overdue=True) is TriggerKind.RUNDOWN


def test_overdue_alarm_has_double_cooldown_and_speech_debounce() -> None:
    trigger = _trigger(rundown_overdue_interval_ms=60_000)
    room = _Room(last_speech_ms=None)
    assert trigger.should_trigger(room, now_ms=10_000_000, rundown_overdue=True) is TriggerKind.RUNDOWN
    assert trigger.should_trigger(room, now_ms=10_030_000, rundown_overdue=True) is None  # 冷却期内不重复提醒
    assert trigger.should_trigger(room, now_ms=10_061_000, rundown_overdue=True) is TriggerKind.RUNDOWN

    debounced = _trigger(rundown_speech_interval_ms=3_000)
    recent = _Room(last_speech_ms=10_000_000)
    assert (
        debounced.should_trigger(recent, now_ms=10_001_000, rundown_overdue=True) is None
    )  # 刚发过言，即使超时也不提醒
    assert debounced.should_trigger(recent, now_ms=10_004_000, rundown_overdue=True) is TriggerKind.RUNDOWN


def test_ready_uses_think_lead_window_instead_of_refiring_immediately() -> None:
    """前瞻开窗（修复刚出口 0.3s 空转）：距下次放行大于前瞻窗口时不开窗，进入前瞻窗口后提前思考；从未开口立即开窗。"""
    trigger = _trigger(rundown_ready_interval_ms=30_000, rundown_think_lead_ms=10_000)
    just_spoke = _Room(last_speech_ms=10_000_000)
    # 刚说完 1ms / 19.999s（剩余 > 10s）：仍在冷却外，不空转开窗
    assert trigger.should_trigger(just_spoke, now_ms=10_000_001, rundown_ready=True) is None
    assert trigger.should_trigger(just_spoke, now_ms=10_019_999, rundown_ready=True) is None
    # 距下次可发言还剩 10s（进入前瞻窗口，此时上一句 TTS 可能仍在播）：允许提前开窗思考
    assert trigger.should_trigger(just_spoke, now_ms=10_020_000, rundown_ready=True) is TriggerKind.RUNDOWN
    # 即时信号（环节切换 / 游戏待定夺）不受前瞻窗口限制，刚说完也立刻触发
    assert trigger.should_trigger(just_spoke, now_ms=10_000_001, rundown_pending=True) is TriggerKind.RUNDOWN
    assert trigger.should_trigger(just_spoke, now_ms=10_000_001, game_pending=True) is TriggerKind.GAME

    silent = _Room(last_speech_ms=None)
    assert trigger.should_trigger(silent, now_ms=10_000_000, rundown_ready=True) is TriggerKind.RUNDOWN


def test_speech_pacing_waits_for_the_ready_interval() -> None:
    """发言放行侧节拍：发言防抖执行在放行时刻——距上次开口不足 rundown_ready_interval_ms 时，放行要等满差值。"""
    trigger = _trigger(rundown_ready_interval_ms=15_000)
    assert trigger.speech_release_wait_ms(None, now_ms=10_000_000) == 0  # 从未发言恒可放行
    assert trigger.speech_release_wait_ms(10_000_000, now_ms=10_015_000) == 0  # 刚好满间隔
    assert trigger.speech_release_wait_ms(10_000_000, now_ms=10_005_000) == 10_000


def test_speech_pacing_applies_to_autonomous_sources_only() -> None:
    """限速适用范围：环节内持续产出 / 定时 / 冷场限速；即时信号（环节切换、超时提醒、递话、弹幕回应）不限。"""
    trigger = _trigger()
    trigger.should_trigger(_Room(last_speech_ms=None), now_ms=10_000_000, rundown_ready=True)
    assert trigger.should_pace_speech(TriggerKind.RUNDOWN) is True  # 最近一次 RUNDOWN 来自持续产出
    trigger.should_trigger(_Room(last_speech_ms=None), now_ms=11_000_000, rundown_pending=True)
    assert trigger.should_pace_speech(TriggerKind.RUNDOWN) is False  # 最近一次来自环节切换
    trigger.should_trigger(_Room(last_speech_ms=None), now_ms=12_000_000, rundown_overdue=True)
    assert trigger.should_pace_speech(TriggerKind.RUNDOWN) is False  # 超时提醒同属即时信号
    assert trigger.should_pace_speech(TriggerKind.SCHEDULE) is True
    assert trigger.should_pace_speech(TriggerKind.COLD) is True
    assert trigger.should_pace_speech(TriggerKind.REMINDER) is False
    assert trigger.should_pace_speech(TriggerKind.GAME) is False
    assert trigger.should_pace_speech(TriggerKind.SIGNOFF) is False


def test_ready_needs_no_topic_and_ignores_the_anti_chain_interval() -> None:
    """环节任务描述即话题：空话题快照照样触发；30 秒节奏不受 120 秒防接龙约束。"""
    trigger = _trigger(min_interval_ms=120_000, topic_required=True)
    room = _Room(last_speech_ms=10_000_000, topic="")
    assert trigger.should_trigger(room, now_ms=10_030_000, rundown_ready=True) is TriggerKind.RUNDOWN


@pytest.mark.parametrize(
    ("config", "room", "now_ms", "expected"),
    [
        (  # 冷场触发：last_message 已过 1 分钟
            {"cold_timeout_ms": 45_000, "min_interval_ms": 120_000, "topic_required": False, "schedule_interval_ms": 0},
            _Room(8_000_000, 8_000_000),
            9_000_000,
            TriggerKind.COLD,
        ),
        ({"cold_timeout_ms": 45_000, "topic_required": True}, _Room(8_000_000, 8_000_000, topic=""), 9_000_000, None),
        (  # 定时到点且当前冷场
            {
                "schedule_interval_ms": 300_000,
                "schedule_only_cold": True,
                "topic_required": False,
                "min_interval_ms": 0,
            },
            _Room(10_000_000, 10_000_000),
            10_400_000,
            TriggerKind.SCHEDULE,
        ),
        (  # 定时到点但房间不冷（last_message 刚到）
            {
                "schedule_interval_ms": 300_000,
                "schedule_only_cold": True,
                "topic_required": False,
                "min_interval_ms": 0,
            },
            _Room(10_000_000, 10_390_000),
            10_400_000,
            None,
        ),
    ],
    ids=["cold", "cold-without-topic", "schedule", "schedule-room-not-cold"],
)
def test_cold_and_schedule_triggers(config, room, now_ms, expected) -> None:
    assert _trigger(**config).should_trigger(room, now_ms=now_ms) == expected


def test_reminder_is_blocked_only_by_the_anti_chain_interval() -> None:
    trigger = _trigger(min_interval_ms=120_000)
    assert trigger.should_trigger(_Room(9_999_000), now_ms=10_000_000, reminder_pending=True) is None  # 防接龙窗口内
    assert trigger.should_trigger(_Room(5_000_000), now_ms=10_000_000, reminder_pending=True) is TriggerKind.REMINDER
    assert (
        trigger.should_trigger(_Room(None), now_ms=10_000, reminder_pending=True) is TriggerKind.REMINDER
    )  # 从未发言恒通过


def test_content_driven_sources_do_not_use_up_the_hourly_budget() -> None:
    """rundown/game/reminder 本就绕过 max_per_hour；照常统计的话，话痨期几十个流程单窗会把额度记满，冷场/定时此后一小时内全被扣死。"""
    for reason in (TriggerKind.RUNDOWN, TriggerKind.GAME, TriggerKind.REMINDER):
        trigger = _trigger(max_per_hour=6)
        for i in range(5):
            trigger.record_trigger(reason, now_ms=10_000_000 + i * 1000)
        assert (
            len(trigger._trigger_history) == 0 and trigger._last_trigger_ms == 10_004_000
        )  # 上次触发时刻仍要更新（schedule 依赖它）
    for reason in (TriggerKind.EXTERNAL, TriggerKind.SCHEDULE, TriggerKind.COLD):
        trigger = _trigger(max_per_hour=6)
        trigger.record_trigger(reason, now_ms=10_000_000)
        assert len(trigger._trigger_history) == 1  # 受限源照旧统计

    busy = _trigger(
        cold_timeout_ms=45_000, min_interval_ms=120_000, max_per_hour=6, topic_required=False, schedule_interval_ms=0
    )
    for i in range(6):
        busy.record_trigger(TriggerKind.RUNDOWN, now_ms=10_000_000 + i * 60_000)
    room = _Room(last_speech_ms=10_300_000, last_message_ms=10_300_000)
    assert (
        busy.should_trigger(room, now_ms=10_500_000) is TriggerKind.COLD
    )  # 若 rundown 照旧统计，hourly 上限已满，这里会是 None（场次 21 教训）


def test_silent_round_cools_down_rundown_ready_instead_of_refiring_every_tick() -> None:
    """主动轮选择沉默后：冷却期内 rundown_ready 不再触发，避免沉默期每个 tick 空跑大模型。"""
    trigger = _trigger(rundown_ready_interval_ms=30_000, rundown_silent_cooldown_ms=25_000)
    room = _Room(last_speech_ms=1_000_000)  # 上次开口很久以前：只看间隔的话每个 tick 都会触发
    assert trigger.should_trigger(room, now_ms=2_000_000, rundown_ready=True) is TriggerKind.RUNDOWN

    trigger.record_silent_round(2_000_000)
    for now in (2_000_300, 2_010_000, 2_024_999):  # 连续多个 tick 都不再连调
        assert trigger.should_trigger(room, now_ms=now, rundown_ready=True) is None
    assert trigger.should_trigger(room, now_ms=2_025_000, rundown_ready=True) is TriggerKind.RUNDOWN

    # 沉默冷却只辖 rundown_ready：环节切换与游戏待定夺照常立即触发
    trigger.record_silent_round(3_000_000)
    assert trigger.should_trigger(room, now_ms=3_000_100, rundown_pending=True) is TriggerKind.RUNDOWN
    assert trigger.should_trigger(room, now_ms=3_000_100, game_pending=True) is TriggerKind.GAME


def test_talk_mode_uses_shorter_silent_cooldown_and_speaking_clears_it() -> None:
    trigger = _trigger(
        rundown_ready_interval_ms=10_000, rundown_silent_cooldown_ms=25_000, rundown_silent_cooldown_talk_ms=12_000
    )
    room = _Room(last_speech_ms=1_000_000)
    trigger.record_silent_round(2_000_000)
    assert trigger.should_trigger(room, now_ms=2_012_000, rundown_ready=True) is None  # play 档仍在冷却
    assert trigger.should_trigger(room, now_ms=2_012_000, rundown_ready=True, talk_mode=True) is TriggerKind.RUNDOWN

    # 开过口就退出沉默冷却，之后只按开口时刻计节奏
    trigger.record_silent_round(3_000_000)
    trigger.record_trigger(TriggerKind.RUNDOWN, now_ms=3_001_000)
    spoke = _Room(last_speech_ms=3_001_000)
    assert trigger.should_trigger(spoke, now_ms=3_011_000, rundown_ready=True) is TriggerKind.RUNDOWN


def test_rundown_ready_yields_to_waiting_viewer_batch_up_to_a_cap() -> None:
    """观众弹幕在攒批等放行时 rundown_ready 先让路，最多让到上限，防缓冲滞留饿死主动发言。"""
    trigger = _trigger(rundown_ready_interval_ms=30_000, rundown_ready_yield_max_ms=15_000)
    room = _Room(last_speech_ms=1_000_000)
    waiting_since = 2_000_000
    assert (
        trigger.should_trigger(room, now_ms=2_005_000, rundown_ready=True, viewer_waiting_since_ms=waiting_since)
        is None
    )
    assert (
        trigger.should_trigger(room, now_ms=2_015_000, rundown_ready=True, viewer_waiting_since_ms=waiting_since)
        is TriggerKind.RUNDOWN
    )
    # 让路只针对环节节奏机会：环节切换不等弹幕批
    assert (
        trigger.should_trigger(room, now_ms=2_001_000, rundown_pending=True, viewer_waiting_since_ms=waiting_since)
        is TriggerKind.RUNDOWN
    )


def test_rundown_pending_follows_segment_type_not_runtime_lead() -> None:
    """rundown_pending 按段类型归当场主控：游戏段不唤醒主播（含主控切换未完成的竞态窗口同样适用），杂谈段照常立即触发。"""
    trigger = ProactiveTrigger(StreamerProactiveConfig(enabled=True), game_lead_self_wake_ms=0)
    room = _Room(last_speech_ms=1_000_000)

    # 游戏段：无论运行时主控是否已切到游戏侧（开播瞬间主控切换未完成的竞态窗口同样适用），都不唤醒主播
    assert (
        trigger.should_trigger(
            room, now_ms=1_010_000, rundown_pending=True, rundown_segment_talk=False, in_game_lead=False
        )
        is None
    )
    assert (
        trigger.should_trigger(
            room, now_ms=1_010_000, rundown_pending=True, rundown_segment_talk=False, in_game_lead=True
        )
        is None
    )
    # 杂谈段：立即唤醒主播说杂谈开场白
    assert (
        trigger.should_trigger(
            room, now_ms=1_010_000, rundown_pending=True, rundown_segment_talk=True, in_game_lead=True, talk_mode=True
        )
        is TriggerKind.RUNDOWN
    )
    # 主播主控态 + 杂谈段：保持原行为立即触发
    assert (
        trigger.should_trigger(
            room, now_ms=1_010_000, rundown_pending=True, rundown_segment_talk=True, in_game_lead=False
        )
        is TriggerKind.RUNDOWN
    )


def test_rundown_ready_follows_segment_type_gate_like_rundown_pending() -> None:
    """rundown_ready 与 rundown_pending 同口径检查段类型门禁：动态游戏游玩段即使未切完主控也不抢跑唤醒主播。"""
    trigger = _trigger(rundown_ready_interval_ms=30_000, rundown_think_lead_ms=10_000)
    room = _Room(last_speech_ms=None, last_message_ms=9_999_000)

    # 非杂谈游玩段（rundown_segment_talk=False）且主控尚未完成切换（in_game_lead=False）：拦截 rundown_ready 防止抢跑双开场白
    assert (
        trigger.should_trigger(
            room,
            now_ms=10_000_000,
            rundown_ready=True,
            rundown_segment_talk=False,
            in_game_lead=False,
        )
        is None
    )
    # 杂谈段或主播常驻主控（rundown_segment_talk=True）：照常放行 rundown_ready
    assert (
        trigger.should_trigger(
            room,
            now_ms=10_000_000,
            rundown_ready=True,
            rundown_segment_talk=True,
            in_game_lead=False,
        )
        is TriggerKind.RUNDOWN
    )


def test_overdue_alarm_does_not_wake_streamer_in_game_lead_non_talk() -> None:
    """环节超时闹钟归当场主控：游戏主控态非杂谈段不唤醒主播 Planner，杂谈段与主播主控态照常触发。"""
    trigger = ProactiveTrigger(StreamerProactiveConfig(enabled=True), game_lead_self_wake_ms=0)
    room = _Room(last_speech_ms=1_000_000)
    # 游戏主控态（非杂谈段）：闹钟不唤醒主播，环节推进归游戏侧；被拦下的 tick 不消耗冷却时刻
    assert (
        trigger.should_trigger(room, now_ms=1_010_000, rundown_overdue=True, in_game_lead=True, talk_mode=False) is None
    )
    # 收回主控后同一时刻闹钟照常生效（证明冷却未被游戏主控态的拦截消耗）
    assert (
        trigger.should_trigger(room, now_ms=1_010_000, rundown_overdue=True, in_game_lead=False, talk_mode=False)
        is TriggerKind.RUNDOWN
    )
    # 游戏主控态但处于杂谈段：杂谈归主播，照常触发（独立实例避免前一步的冷却时刻干扰）
    assert (
        _trigger().should_trigger(room, now_ms=1_010_000, rundown_overdue=True, in_game_lead=True, talk_mode=True)
        is TriggerKind.RUNDOWN
    )


def test_game_lead_idle_fallback_defaults_to_disabled_and_guards_game_pending() -> None:
    """ProactiveTrigger 游戏主控冷场兜底默认关闭（0），且游戏主控态纵深拦截 game_pending 不唤醒主播。"""
    trigger = ProactiveTrigger(StreamerProactiveConfig(enabled=True), game_lead_self_wake_ms=0)
    room = _Room(last_speech_ms=1_000_000)
    # 默认关闭主播侧冷场兜底（移交前线游戏侧承接静默暖场）；自醒关掉后主控期整段无触发
    assert trigger.should_trigger(room, now_ms=2_000_000, in_game_lead=True) is None
    # 游戏主控态下 game_pending 被纵深守卫拦截；主播主控态照常立即触发
    assert trigger.should_trigger(room, now_ms=1_010_000, game_pending=True, in_game_lead=True) is None
    assert trigger.should_trigger(room, now_ms=1_010_000, game_pending=True, in_game_lead=False) is TriggerKind.GAME


def test_game_lead_self_wake_fires_every_interval_regardless_of_recent_speech() -> None:
    """游戏主控自醒每到间隔就起一轮，与是否刚开过口无关；沉默轮占掉一个间隔不连跑。"""
    trigger = _trigger()
    room = _Room(last_speech_ms=None)
    lead_start = 1_000_000
    # 刚开播 5 秒（< 默认 5 分钟）：不开窗
    assert trigger.should_trigger(room, lead_start + 5_000, in_game_lead=True, lead_since_ms=lead_start) is None
    # 进主控满 5 分钟到点开窗——即使她 1 分钟前刚解说出过声（冷场兜底等不到这个场景）
    trigger.record_trigger(TriggerKind.EXTERNAL, lead_start + 240_000)
    room_spoke = _Room(last_speech_ms=lead_start + 240_000)
    assert (
        trigger.should_trigger(room_spoke, lead_start + 300_000, in_game_lead=True, lead_since_ms=lead_start)
        is TriggerKind.GAME_LEAD_SELF_WAKE
    )
    # 该轮沉默收尾后（record_silent_round 不影响自醒计时），下一 tick 不立刻再开
    trigger.record_silent_round(lead_start + 300_000)
    assert trigger.should_trigger(room_spoke, lead_start + 300_001, in_game_lead=True, lead_since_ms=lead_start) is None
    # 满下一个间隔再开一轮
    assert (
        trigger.should_trigger(room_spoke, lead_start + 600_000, in_game_lead=True, lead_since_ms=lead_start)
        is TriggerKind.GAME_LEAD_SELF_WAKE
    )
    # 主控退出再进入：基线取本次进主控起算，换主控瞬间不起轮，满一个间隔才开
    reenter_ms = lead_start + 1_000_000
    assert trigger.should_trigger(room_spoke, reenter_ms + 60_000, in_game_lead=True, lead_since_ms=reenter_ms) is None
    assert (
        trigger.should_trigger(room_spoke, reenter_ms + 300_000, in_game_lead=True, lead_since_ms=reenter_ms)
        is TriggerKind.GAME_LEAD_SELF_WAKE
    )


def test_game_lead_self_wake_disabled_at_zero_and_yields_to_batched_danmaku() -> None:
    """自醒间隔配 0 关闭；攒批观众弹幕在场时让路等下一个 tick。"""
    disabled = ProactiveTrigger(StreamerProactiveConfig(enabled=True), game_lead_self_wake_ms=0)
    room = _Room(last_speech_ms=None)
    assert disabled.should_trigger(room, 1_000_000, in_game_lead=True, lead_since_ms=700_000) is None

    trigger = _trigger()
    lead_start = 1_000_000
    # 到点但观众弹幕正在攒批：让弹幕批先走
    assert (
        trigger.should_trigger(
            room,
            lead_start + 300_000,
            in_game_lead=True,
            lead_since_ms=lead_start,
            viewer_waiting_since_ms=lead_start + 299_000,
        )
        is None
    )
    # 让路上限一过，自醒照常开窗
    assert (
        trigger.should_trigger(
            room,
            lead_start + 300_000,
            in_game_lead=True,
            lead_since_ms=lead_start,
            viewer_waiting_since_ms=lead_start + 100_000,
        )
        is TriggerKind.GAME_LEAD_SELF_WAKE
    )


def test_game_lead_idle_fallback_and_self_wake_share_the_wake_baseline() -> None:
    """冷场兜底轮同样推进自醒基线：间隔边界不会背靠背连开两轮。"""
    trigger = ProactiveTrigger(
        StreamerProactiveConfig(enabled=True),
        game_lead_idle_fallback_ms=50_000,
        game_lead_self_wake_ms=300_000,
    )
    lead_start = 1_000_000
    # 连续无声满 50s：冷场兜底先行
    assert (
        trigger.should_trigger(_Room(None), lead_start + 50_000, in_game_lead=True, lead_since_ms=lead_start)
        is TriggerKind.GAME_LEAD_IDLE_FALLBACK
    )
    # 兜底轮开口（基线推进 + 出声刷新）：下一个 tick 两源都不再开窗
    trigger.record_trigger(TriggerKind.GAME_LEAD_IDLE_FALLBACK, lead_start + 50_000)
    spoke_room = _Room(last_speech_ms=lead_start + 50_000)
    assert trigger.should_trigger(spoke_room, lead_start + 50_001, in_game_lead=True, lead_since_ms=lead_start) is None
    # 自醒与兜底共用同一基线：距兜底轮满一个自醒间隔、且因刚解说出声兜底够不到连续无声阈值时，
    # 由自醒起轮——这正是冷场兜底等不到、自醒补上的场景
    spoke_room = _Room(last_speech_ms=lead_start + 344_000)
    assert (
        trigger.should_trigger(spoke_room, lead_start + 350_000, in_game_lead=True, lead_since_ms=lead_start)
        is TriggerKind.GAME_LEAD_SELF_WAKE
    )
