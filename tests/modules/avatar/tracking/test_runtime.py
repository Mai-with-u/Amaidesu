"""面捕合成器运行时：表情跟着播放时刻走、播放失败作废、无语音即时上脸、驱动挂载与收尾、口型接线、思考与读弹幕、直播间与游戏反应"""

from __future__ import annotations

import random
from typing import Callable

import pytest

from src.modules.avatar.lipsync import MouthSignal
from src.modules.avatar.tracking.body import GESTURE, STANCE, BodyCue
from src.modules.avatar.tracking.channels import GAZE_X, GAZE_Y, HEAD_PITCH, brow_height, eye_openness, smile
from src.modules.avatar.tracking.config import TrackingConfig
from src.modules.avatar.tracking.runtime import BodyDriver, TrackingDriver, TrackingRuntime
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.game import GamePayload
from src.modules.events.payloads.planner import PlannerDecisionPayload, StreamerStagePayload
from src.modules.events.payloads.speech import StreamerSpeechPayload
from src.modules.events.payloads.utterance import (
    UtteranceFailedPayload,
    UtteranceFinishedPayload,
    UtteranceStartedPayload,
)
from tests.config.helpers import wait_until
from tests.helpers import FakeClock
from tests.modules.avatar.tracking.fakes import FakeLipsyncAnalyzer, RecordingBodyDriver, RecordingDriver
from tests.modules.storage.helpers import make_room_message

LINGER_MS = 1500


def _runtime(
    bus: EventBus, clock: FakeClock, *, tts_enabled: bool = True, analyzer: object = None, run_loop: bool = False
) -> TrackingRuntime:
    config = TrackingConfig(blink_enabled=False, gaze_enabled=False, head_wander_enabled=False)
    return TrackingRuntime(
        config,
        event_bus=bus,
        lipsync_analyzer=analyzer,
        tts_enabled=tts_enabled,
        clock=clock.now_ms,
        rng=random.Random(0),
        run_loop=run_loop,
    )


async def _emit(bus: EventBus, name: str, payload: object) -> None:
    await bus.emit(name, payload, source="test")
    await bus.wait_until_drained()


def _speech(uid: str, emotion: str = "happy") -> StreamerSpeechPayload:
    return StreamerSpeechPayload(utterance_id=uid, text="今天也很开心", emotion=emotion, emotion_intensity=0.8)


async def test_expression_waits_for_playback_and_lingers_after_it_ends(
    event_bus: EventBus, fake_clock: FakeClock
) -> None:
    runtime = _runtime(event_bus, fake_clock)
    await runtime.start()
    await _emit(event_bus, CoreEvents.STREAMER_SPEECH, _speech("u1"))
    assert runtime.current_emotion() == "neutral"  # 还在合成语音：表情不提前上脸

    fake_clock.tick(1200)
    started = UtteranceStartedPayload(utterance_id="u1", speech_text="今天也很开心", engine="fake", duration_ms=1500)
    await _emit(event_bus, CoreEvents.TTS_UTTERANCE_STARTED, started)
    assert runtime.current_emotion() == "happy"

    fake_clock.tick(1500)
    finished = UtteranceFinishedPayload(utterance_id="u1", engine="fake", duration_ms=1500)
    await _emit(event_bus, CoreEvents.TTS_UTTERANCE_FINISHED, finished)
    fake_clock.tick(LINGER_MS - 100)
    assert runtime.current_emotion() == "happy"  # 句末再停留一会儿
    fake_clock.tick(200)
    assert runtime.current_emotion() == "neutral"
    await runtime.stop()


async def test_failed_utterance_drops_its_emotion(event_bus: EventBus, fake_clock: FakeClock) -> None:
    runtime = _runtime(event_bus, fake_clock)
    await runtime.start()
    await _emit(event_bus, CoreEvents.STREAMER_SPEECH, _speech("u1", "angry"))
    failed = UtteranceFailedPayload(utterance_id="u1", speech_text="x", engine="fake", error_message="合成失败")
    await _emit(event_bus, CoreEvents.TTS_UTTERANCE_FAILED, failed)
    started = UtteranceStartedPayload(utterance_id="u1", speech_text="x", engine="fake")
    await _emit(event_bus, CoreEvents.TTS_UTTERANCE_STARTED, started)
    assert runtime.current_emotion() == "neutral"
    await runtime.stop()


async def test_without_tts_expression_shows_at_once_and_ends_by_text_length(
    event_bus: EventBus, fake_clock: FakeClock
) -> None:
    runtime = _runtime(event_bus, fake_clock, tts_enabled=False)
    await runtime.start()
    await _emit(event_bus, CoreEvents.STREAMER_SPEECH, _speech("u1"))
    assert runtime.current_emotion() == "happy"
    fake_clock.tick(1500 + LINGER_MS + 100)  # 6 个字按 220 毫秒/字不足 1.5 秒，按 1.5 秒算
    assert runtime.current_emotion() == "neutral"
    await runtime.stop()


async def test_tool_expression_holds_then_releases(event_bus: EventBus, fake_clock: FakeClock) -> None:
    runtime = _runtime(event_bus, fake_clock)
    assert runtime.express("smug", 0.7) == "started"
    fake_clock.tick(5900)
    assert runtime.current_emotion() == "smug"
    fake_clock.tick(200)
    assert runtime.current_emotion() == "neutral"


async def test_frames_go_to_ready_drivers_and_rest_pose_is_sent_on_detach_and_stop(
    event_bus: EventBus, fake_clock: FakeClock
) -> None:
    runtime = _runtime(event_bus, fake_clock)
    await runtime.start()
    ok, offline, broken = (
        RecordingDriver("ok"),
        RecordingDriver("offline", ready=False),
        RecordingDriver("x", fail=True),
    )
    assert isinstance(ok, TrackingDriver)
    for driver in (ok, offline, broken):
        await runtime.attach(driver)
    runtime.express("tired", 1.0)
    for _ in range(30):
        fake_clock.tick(33)
        await runtime.tick_once()
    assert len(ok.frames) >= 30 and offline.frames == []  # 未就绪的跳过；写失败的不拖累别人
    assert eye_openness(ok.frames[-1], "Left") < 0.9

    await runtime.detach(ok)
    assert eye_openness(ok.frames[-1], "Left") == 1.0  # 摘下前发静止姿态，形象不会停在半闭眼上
    offline.is_ready = True
    await runtime.stop()
    assert eye_openness(offline.frames[-1], "Left") == 1.0 and runtime.driver_names == []


async def test_synthesizer_error_sends_rest_pose_and_continues_with_a_fresh_one(
    event_bus: EventBus, fake_clock: FakeClock
) -> None:
    # 平台停止注入后保持最后的值：合成器出错若就此停住，脸会定在半截表情上直到下播
    runtime = _runtime(event_bus, fake_clock)
    await runtime.start()
    driver = RecordingDriver()
    await runtime.attach(driver)
    await _emit(event_bus, CoreEvents.STREAMER_SPEECH, _speech("u1", "tired"))
    started = UtteranceStartedPayload(utterance_id="u1", speech_text="今天也很开心", engine="fake", duration_ms=5000)
    await _emit(event_bus, CoreEvents.TTS_UTTERANCE_STARTED, started)
    for _ in range(20):
        fake_clock.tick(33)
        await runtime.tick_once()
    assert eye_openness(driver.frames[-1], "Left") < 0.9
    broken = runtime.synthesizer

    def boom(now_ms: int) -> dict:
        raise RuntimeError("合成器内部状态坏了")

    broken.step = boom
    fake_clock.tick(33)
    await runtime.tick_once()
    assert eye_openness(driver.frames[-1], "Left") == 1.0  # 这一帧发静止姿态
    assert runtime.synthesizer is not broken and runtime.synthesizer.speaking  # 那句话还在播

    fake_clock.tick(33)
    await runtime.tick_once()  # 新的一台照常推进
    assert len(driver.frames) == 22
    await runtime.stop()


class _FlakyReadyDriver(RecordingDriver):
    """问"就绪了吗"的前几次直接抛异常：模拟帧循环里合成器以外的环节出错。"""

    def __init__(self, failures: int) -> None:
        super().__init__("flaky")
        self.failures = failures

    def ready(self) -> bool:
        if self.failures > 0:
            self.failures -= 1
            raise RuntimeError("驱动状态查询出错（测试注入）")
        return True


async def test_frame_loop_skips_a_failing_tick_instead_of_stopping(event_bus: EventBus, fake_clock: FakeClock) -> None:
    runtime = _runtime(event_bus, fake_clock, run_loop=True)
    driver = _FlakyReadyDriver(failures=3)
    await runtime.attach(driver)
    await runtime.start()
    await wait_until(lambda: len(driver.frames) >= 3, what="出错三拍后帧循环仍在推帧")
    assert driver.failures == 0 and runtime.snapshot()["running"]
    await runtime.stop()


@pytest.mark.parametrize("attach_first", [True, False])
async def test_frame_loop_runs_once_started_with_a_driver_regardless_of_order(
    event_bus: EventBus, fake_clock: FakeClock, attach_first: bool
) -> None:
    runtime = _runtime(event_bus, fake_clock, run_loop=True)
    driver = RecordingDriver()
    if attach_first:
        await runtime.attach(driver)
        await runtime.start()
    else:
        await runtime.start()
        await runtime.attach(driver)
    await wait_until(lambda: len(driver.frames) >= 2, what="帧循环自己推出至少两帧")
    await runtime.stop()


async def test_lipsync_signal_reaches_mouth_while_speaking(event_bus: EventBus, fake_clock: FakeClock) -> None:
    analyzer = FakeLipsyncAnalyzer()
    runtime = _runtime(event_bus, fake_clock, analyzer=analyzer)
    await runtime.start()
    assert len(analyzer.renderers) == 1
    started = UtteranceStartedPayload(utterance_id="u1", speech_text="啊", engine="fake")
    await _emit(event_bus, CoreEvents.TTS_UTTERANCE_STARTED, started)
    await runtime.tick_once()
    for _ in range(10):
        fake_clock.tick(33)
        await analyzer.renderers[0].on_mouth_signal(MouthSignal(mouth_open=0.5))
        frame = await runtime.tick_once()
    assert frame["jawOpen"] == pytest.approx(0.5)
    await runtime.stop()
    assert analyzer.renderers == []


async def _advance(runtime: TrackingRuntime, clock: FakeClock, ms: int) -> dict[str, float]:
    frame: dict[str, float] = {}
    for _ in range(max(1, ms // 33)):
        clock.tick(33)
        frame = await runtime.tick_once()
    return frame


def _stage(stage: str) -> StreamerStagePayload:
    return StreamerStagePayload(stage=stage)


async def test_danmaku_glance_then_thinking_reads_it_and_idle_looks_back(
    event_bus: EventBus, fake_clock: FakeClock
) -> None:
    runtime = _runtime(event_bus, fake_clock)
    await runtime.start()
    await runtime.tick_once()
    await _emit(event_bus, CoreEvents.ROOM_MESSAGE_DANMAKU, make_room_message(content="主播好"))
    assert (await _advance(runtime, fake_clock, 400))[GAZE_X] == pytest.approx(0.45)  # 有弹幕来：瞥一眼弹幕区
    assert abs((await _advance(runtime, fake_clock, 1200))[GAZE_X]) < 0.05  # 瞥完回来

    await _emit(event_bus, CoreEvents.STREAMER_STAGE, _stage("planning"))  # 弹幕后不久开始想
    reading = await _advance(runtime, fake_clock, 1500)
    assert (reading[GAZE_X], reading[GAZE_Y]) == (pytest.approx(0.45), pytest.approx(-0.35))  # 先读弹幕
    away = await _advance(runtime, fake_clock, 1500)
    assert away[GAZE_Y] > 0.1  # 读完望向别处想
    await _emit(event_bus, CoreEvents.STREAMER_STAGE, _stage("idle"))
    assert abs((await _advance(runtime, fake_clock, 800))[GAZE_Y]) < 0.05
    await runtime.stop()


async def test_proactive_thinking_looks_away_and_playback_ends_it(event_bus: EventBus, fake_clock: FakeClock) -> None:
    runtime = _runtime(event_bus, fake_clock)
    await runtime.start()
    await _emit(event_bus, CoreEvents.STREAMER_STAGE, _stage("planning"))  # 没有弹幕：主动开口前的思考
    assert (await _advance(runtime, fake_clock, 600))[GAZE_Y] > 0.1
    started = UtteranceStartedPayload(utterance_id="u1", speech_text="嗯", engine="fake")
    await _emit(event_bus, CoreEvents.TTS_UTTERANCE_STARTED, started)
    assert abs((await _advance(runtime, fake_clock, 800))[GAZE_Y]) < 0.05  # 开口即看回镜头
    await runtime.stop()


async def test_gift_glances_and_brightens_even_while_speaking_but_danmaku_does_not(
    event_bus: EventBus, fake_clock: FakeClock
) -> None:
    runtime = _runtime(event_bus, fake_clock)
    await runtime.start()
    started = UtteranceStartedPayload(utterance_id="u1", speech_text="说着话", engine="fake")
    await _emit(event_bus, CoreEvents.TTS_UTTERANCE_STARTED, started)
    rest = await _advance(runtime, fake_clock, 300)
    await _emit(event_bus, CoreEvents.ROOM_MESSAGE_DANMAKU, make_room_message(content="hi"))
    assert abs((await _advance(runtime, fake_clock, 300))[GAZE_X]) < 0.05  # 说话时弹幕不让她左顾右盼
    await _emit(event_bus, CoreEvents.ROOM_MESSAGE_GIFT, make_room_message(message_type="gift"))
    frame = await _advance(runtime, fake_clock, 400)
    assert frame[GAZE_X] == pytest.approx(0.45) and smile(frame) > smile(rest) + 0.1  # 看一眼礼物、眼睛一亮
    await runtime.stop()


@pytest.mark.parametrize(
    ("event_type", "read", "direction"),
    [
        ("milestone", smile, 1),
        ("attention_required", lambda f: brow_height(f, "Left"), 1),
        ("error", lambda f: brow_height(f, "Left"), -1),
    ],
)
async def test_game_events_trigger_wordless_reactions(
    event_bus: EventBus, fake_clock: FakeClock, event_type: str, read: Callable[[dict], float], direction: int
) -> None:
    runtime = _runtime(event_bus, fake_clock)
    await runtime.start()
    rest = await runtime.tick_once()
    payload = GamePayload(game="minecraft", event_type=event_type, message="游戏里发生了事")
    await _emit(event_bus, f"game.{event_type}", payload)
    frame = await _advance(runtime, fake_clock, 350)
    assert (read(frame) - read(rest)) * direction > 0.1
    await runtime.stop()


async def _max_nod(runtime: TrackingRuntime, clock: FakeClock, ms: int) -> float:
    """这段时间里头最低点到多少度（主动点头 -8°，远大于说话时随节奏的轻点）。"""
    lowest = 0.0
    for _ in range(ms // 33):
        clock.tick(33)
        lowest = min(lowest, (await runtime.tick_once())[HEAD_PITCH])
    return lowest


async def test_gesture_sent_while_thinking_waits_for_its_sentence_to_start(
    event_bus: EventBus, fake_clock: FakeClock
) -> None:
    runtime = _runtime(event_bus, fake_clock)
    await runtime.start()
    await runtime.tick_once()
    await _emit(event_bus, CoreEvents.STREAMER_STAGE, _stage("planning"))
    assert await runtime.act("点头", with_next_utterance=True) is True  # 和 reply 同一步发来：先记下
    await _emit(
        event_bus,
        CoreEvents.PLANNER_DECISION,
        PlannerDecisionPayload(round_id="r1", should_reply=True, utterance_id="u1"),
    )
    assert await _max_nod(runtime, fake_clock, 3000) > -3.0  # 语音还在合成：不抢拍
    started = UtteranceStartedPayload(utterance_id="u1", speech_text="对呀", engine="fake", duration_ms=1500)
    await _emit(event_bus, CoreEvents.TTS_UTTERANCE_STARTED, started)
    assert await _max_nod(runtime, fake_clock, 1200) < -3.0  # 开口时点头
    await runtime.stop()


async def test_gesture_without_speech_or_waiting_too_long_is_done_right_away(
    event_bus: EventBus, fake_clock: FakeClock
) -> None:
    runtime = _runtime(event_bus, fake_clock)
    await runtime.start()
    await runtime.tick_once()
    await _emit(event_bus, CoreEvents.STREAMER_STAGE, _stage("planning"))
    await runtime.act("点头", with_next_utterance=True)
    await _emit(event_bus, CoreEvents.PLANNER_DECISION, PlannerDecisionPayload(round_id="r1", should_reply=False))
    assert await _max_nod(runtime, fake_clock, 1200) < -3.0  # 这一轮不说话：立刻做

    await _emit(event_bus, CoreEvents.STREAMER_STAGE, _stage("planning"))
    await runtime.act("点头", with_next_utterance=True)
    await _emit(
        event_bus,
        CoreEvents.PLANNER_DECISION,
        PlannerDecisionPayload(round_id="r2", should_reply=True, utterance_id="u9"),
    )
    fake_clock.tick(TrackingRuntime.DEFERRED_ACT_MAX_WAIT_MS)
    assert await _max_nod(runtime, fake_clock, 1200) < -3.0  # 那句迟迟不开口：等太久就直接做
    assert await runtime.act("后空翻", with_next_utterance=True) is None  # 未知动作照样当场报错
    await runtime.stop()


async def test_body_cues_reach_only_drivers_that_can_do_them_and_stop_returns_to_standing(
    event_bus: EventBus, fake_clock: FakeClock
) -> None:
    runtime = _runtime(event_bus, fake_clock)
    await runtime.start()
    body = RecordingBodyDriver(supported={"gesture:wave", "gesture:cheer", "stance:standing"})
    plain = RecordingDriver("plain")
    assert isinstance(body, BodyDriver) and not isinstance(plain, BodyDriver)
    await runtime.attach(body)
    await runtime.attach(plain)
    await _emit(event_bus, CoreEvents.ROOM_MESSAGE_GIFT, make_room_message(message_type="gift"))
    await _emit(event_bus, CoreEvents.ROOM_MESSAGE_GUARD, make_room_message(message_type="guard"))
    milestone = GamePayload(game="minecraft", event_type="milestone", message="造好了房子")
    await _emit(event_bus, CoreEvents.GAME_MILESTONE, milestone)
    await runtime.tick_once()
    # 送礼挥手、游戏进展举拳；上舰的双手挥这个平台做不了，跳过
    assert body.cues == [BodyCue(GESTURE, "wave"), BodyCue(GESTURE, "cheer")]
    await runtime.stop()
    assert body.cues[-1] == BodyCue(STANCE, "standing")  # 退出前回普通站姿，不停在哭、抱头上


async def test_streamer_can_request_body_gestures_only_where_a_platform_can_do_them(
    event_bus: EventBus, fake_clock: FakeClock
) -> None:
    runtime = _runtime(event_bus, fake_clock)
    await runtime.start()
    await runtime.attach(RecordingDriver("plain"))
    assert "挥手" not in {entry["name"] for entry in runtime.action_catalog()}
    assert await runtime.act("挥手") is None  # 没有平台能做：按未知动作处理

    body = RecordingBodyDriver(supported={"gesture:wave"})
    await runtime.attach(body)
    names = {entry["name"] for entry in runtime.action_catalog()}
    assert "挥手" in names and "双手挥" not in names
    assert await runtime.act("挥手") and await runtime.act("挥手")  # 主播点名不受最短间隔限制
    await runtime.tick_once()
    assert body.cues == [BodyCue(GESTURE, "wave"), BodyCue(GESTURE, "wave")]
    await runtime.stop()


async def test_mouth_signal_energy_flows_through_to_expression_amplitude(
    event_bus: EventBus, fake_clock: FakeClock
) -> None:
    """口型信号里的语气能量经渲染器透传给合成器：满能量放足表情幅度，平静能量压低。"""
    analyzers = [FakeLipsyncAnalyzer(), FakeLipsyncAnalyzer()]
    runtimes = [_runtime(event_bus, fake_clock, analyzer=a) for a in analyzers]
    for runtime in runtimes:
        await runtime.start()
    await _emit(event_bus, CoreEvents.STREAMER_SPEECH, _speech("u1"))
    fake_clock.tick(1200)
    started = UtteranceStartedPayload(utterance_id="u1", speech_text="今天也很开心", engine="fake", duration_ms=30_000)
    await _emit(event_bus, CoreEvents.TTS_UTTERANCE_STARTED, started)

    energies = (0.0, 1.0)
    last: list[dict[str, float]] = []
    for _ in range(90):  # 3 秒：等表情包络与调制系数落定
        fake_clock.tick(33)
        for analyzer, energy in zip(analyzers, energies, strict=True):
            await analyzer.renderers[0].on_mouth_signal(MouthSignal(mouth_open=0.3, energy=energy))
        last = [await runtime.tick_once() for runtime in runtimes]
    calm, lively = (smile(frame) for frame in last)
    assert lively > calm * 1.5  # 满能量放足、平静能量明显压低（默认深度 0.5）
    for runtime in runtimes:
        await runtime.stop()
