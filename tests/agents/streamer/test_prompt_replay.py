"""递话事件化与续播重放：受理与送达各发一条事件，重启接回场次时只补上一进程没送出去的递话。

事件全量落盘事实源是诊断事件流文件（``logs/events/<日期>/<小时>.jsonl``）；
本文件手工构造该版式的样本目录驱动重放读取，不经真实落盘链路。续播经公开事件驱动：
真实的 ``core.startup`` 载荷划出本进程启动时刻，``live.started(resumed=True)`` 触发重放，
从接回那一轮决策回合取到的【运营提醒】看补回了哪些递话。未结便条走同一条通道：
``agent.lead.suggestion`` 送达记录与 ``tool.result.maigo_update_note`` 结单回执对账，
没结单的便条补回提醒队列。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import AsyncIterator, Optional

import pytest

from src.agents.streamer.streamer_agent import StreamerAgent
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.core import CoreStartupPayload
from src.modules.events.payloads.live import LiveStartedPayload
from src.modules.events.payloads.streamer import StreamerPromptDeliveredPayload, StreamerPromptReceivedPayload
from src.modules.tools import ToolRegistry
from src.modules.utils.time_utils import now_ms
from tests.agents.streamer.helpers import FakeRoundExecutor, make_streamer_agent
from tests.config.helpers import wait_until

_LONG_PROMPT = "这是一条超过六十个字符的递话全文，用来验证事件载荷不截断——" + "补充内容" * 12
_MINUTE_MS = 60 * 1000


def _write_record(events_dir: Path, *, event_name: str, ts_ms: int, data: dict, record_id: str = "") -> None:
    """按诊断事件流版式把一条记录写进它时刻所在的小时文件（EventRecord 序列化行的必要字段子集）。"""
    dt = datetime.fromtimestamp(ts_ms / 1000)
    day_dir = events_dir / dt.strftime("%Y-%m-%d")
    day_dir.mkdir(parents=True, exist_ok=True)
    row = {
        "id": record_id or f"rec_{event_name}_{ts_ms}",
        "type": event_name,
        "event_name": event_name,
        "timestamp_ms": ts_ms,
        "level": "info",
        "source": "test",
        "summary": event_name,
        "data": data,
    }
    with open(day_dir / f"{dt.strftime('%H')}.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _received(events_dir: Path, ts_ms: int, content: str) -> None:
    _write_record(
        events_dir,
        event_name=CoreEvents.STREAMER_PROMPT_RECEIVED,
        ts_ms=ts_ms,
        data={"content": content, "source": "operator"},
    )


def _delivered(events_dir: Path, ts_ms: int, *contents: str) -> None:
    _write_record(events_dir, event_name=CoreEvents.STREAMER_PROMPT_DELIVERED, ts_ms=ts_ms, data={"contents": contents})


@pytest.fixture
async def resume_bus() -> AsyncIterator[EventBus]:
    bus = EventBus()
    yield bus
    await bus.cleanup()


async def _resume_and_collect_reminders(
    bus: EventBus, events_dir: Path, *, startup: Optional[CoreStartupPayload] = None
) -> str:
    """真实启动事件 → 断线续播：返回续播后各决策回合取到的全部【运营提醒】文本。"""
    executor = FakeRoundExecutor()
    executor.drain_reminders = True  # 与真实执行器一样，开窗即取空提醒队列
    agent: StreamerAgent = make_streamer_agent(
        {"background": {"enabled": False}, "mouth": {"enabled": False}},
        event_bus=bus,
        events_dir=events_dir,
        round_executor=executor,
        tool_registry=ToolRegistry(),
    )
    await agent.start()
    try:
        await bus.emit(
            CoreEvents.CORE_STARTUP,
            startup or CoreStartupPayload(event=CoreEvents.CORE_STARTUP, message="Amaidesu 组件装配完成"),
            source="Main",
        )
        await bus.wait_until_drained()
        await bus.emit(CoreEvents.LIVE_STARTED, LiveStartedPayload(live_session_id=7, resumed=True), source="test")
        await wait_until(lambda: len(executor.calls) >= 1, what="续播接回那一轮执行")
    finally:
        await agent.stop()
    return "\n".join(executor.window_reminders)


async def test_receive_prompt_emits_full_text_event(event_bus: EventBus) -> None:
    """递话受理成功即发 streamer.prompt_received，载荷带全文原文（不截断到 60 字符）。"""
    received: list[StreamerPromptReceivedPayload] = []

    async def _on_prompt(event_name: str, payload: StreamerPromptReceivedPayload, source: str) -> None:
        received.append(payload)

    event_bus.on(CoreEvents.STREAMER_PROMPT_RECEIVED, _on_prompt, model_class=StreamerPromptReceivedPayload)
    agent = make_streamer_agent(event_bus=event_bus)
    assert agent.receive_prompt(content=_LONG_PROMPT, source="operator") is True
    # 派发是同步入口挂出的后台任务，等其落地（wait_until_drained 在任务未启动前会提前返回）
    await wait_until(lambda: len(received) >= 1, what="递话事件送达")

    assert len(received) == 1
    assert received[0].content == _LONG_PROMPT, "载荷是全文原文，不是日志里的 60 字符截断"
    assert received[0].source == "operator"


async def test_drain_emits_delivered_event_with_all_contents(event_bus: EventBus) -> None:
    """决策回合取空提醒队列即发 streamer.prompt_delivered，载荷按入队先后列出这一窗取走的递话。"""
    delivered: list[StreamerPromptDeliveredPayload] = []

    async def _on_delivered(event_name: str, payload: StreamerPromptDeliveredPayload, source: str) -> None:
        delivered.append(payload)

    event_bus.on(CoreEvents.STREAMER_PROMPT_DELIVERED, _on_delivered, model_class=StreamerPromptDeliveredPayload)
    executor = FakeRoundExecutor()
    executor.drain_reminders = True
    agent = make_streamer_agent(event_bus=event_bus, round_executor=executor)
    agent.receive_prompt(content="先说这条", source="operator")
    agent.receive_prompt(content="再说这条", source="operator")
    # 递话必达：没开播、没说过话时这一 tick 直接成轮，执行器开窗取空队列
    await agent._maybe_flush()
    await wait_until(lambda: len(delivered) >= 1, what="送达事件送达")

    assert delivered[0].contents == ["先说这条", "再说这条"]
    assert "先说这条" in executor.window_reminders[0] and "再说这条" in executor.window_reminders[0]


async def test_real_startup_payload_logs_no_error(resume_bus: EventBus, tmp_path: Path, loguru_capture) -> None:
    """真实的 core.startup 载荷（不带时刻字段）：回调按当前时刻记启动，不再打 ERROR。"""
    await _resume_and_collect_reminders(resume_bus, tmp_path / "events")
    errors = [r for r in loguru_capture.records if r["level"] == "ERROR"]
    assert errors == [], f"启动与续播链路不应有 ERROR 日志：{errors}"


async def test_resume_replays_only_undelivered_recent_prompts(resume_bus: EventBus, tmp_path: Path) -> None:
    """只补上一进程结束前 10 分钟内收到、又没送达的递话；已送达的、太旧的、更早进程的都不补。"""
    events_dir = tmp_path / "events"
    t_now = now_ms()
    t_prev_startup = t_now - 60 * _MINUTE_MS
    t_prev_end = t_now - 2 * _MINUTE_MS
    _write_record(events_dir, event_name=CoreEvents.CORE_STARTUP, ts_ms=t_now - 120 * _MINUTE_MS, data={})
    _received(events_dir, t_now - 100 * _MINUTE_MS, "更早进程的递话")
    _write_record(events_dir, event_name=CoreEvents.CORE_STARTUP, ts_ms=t_prev_startup, data={})
    # 上一进程里：早先收到并已送进决策回合的、收到太久没送出的、临崩溃前收到还没送出的
    _received(events_dir, t_prev_end - 30 * _MINUTE_MS, "已送达的旧递话")
    _delivered(events_dir, t_prev_end - 29 * _MINUTE_MS, "已送达的旧递话")
    _received(events_dir, t_prev_end - 15 * _MINUTE_MS, "太旧没送出的递话")
    _received(events_dir, t_prev_end - 5 * _MINUTE_MS, "最近已送达的递话")
    _delivered(events_dir, t_prev_end - 4 * _MINUTE_MS, "最近已送达的递话")
    _received(events_dir, t_prev_end - 1 * _MINUTE_MS, "临崩溃前没送出的递话")
    # 上一进程最后一条记录（她最后一轮决策）：重放窗口按它往前算 10 分钟
    _write_record(events_dir, event_name=CoreEvents.STREAMER_STAGE, ts_ms=t_prev_end, data={"stage": "idle"})
    # 本进程自己的启动记录被记录器抢先落盘、时刻还早于启动回调：按事件 id 排除，不当成上一次启动
    own_startup = CoreStartupPayload(event=CoreEvents.CORE_STARTUP, message="Amaidesu 组件装配完成")
    _write_record(events_dir, event_name=CoreEvents.CORE_STARTUP, ts_ms=t_now - 1, data={}, record_id=own_startup.id)

    text = await _resume_and_collect_reminders(resume_bus, events_dir, startup=own_startup)

    assert "临崩溃前没送出的递话" in text, "收到了还没送进决策回合的递话补回来"
    assert "已送达的旧递话" not in text and "最近已送达的递话" not in text, "已经送达的不重放"
    assert "太旧没送出的递话" not in text, "上一进程结束前 10 分钟以外收到的不重放"
    assert "更早进程的递话" not in text, "更早进程的递话不重放"


async def test_resume_replay_keeps_newest_in_order_when_over_capacity(resume_bus: EventBus, tmp_path: Path) -> None:
    """没送出的超过队列上限（5 条）：留最新的 5 条，按收到先后入队。"""
    events_dir = tmp_path / "events"
    t_now = now_ms()
    _write_record(events_dir, event_name=CoreEvents.CORE_STARTUP, ts_ms=t_now - 30 * _MINUTE_MS, data={})
    for i in range(7):
        _received(events_dir, t_now - (8 - i) * _MINUTE_MS, f"递话{i}")

    text = await _resume_and_collect_reminders(resume_bus, events_dir)

    assert "递话0" not in text and "递话1" not in text, "超过上限时最早的两条不补"
    positions = [text.index(f"递话{i}") for i in range(2, 7)]
    assert positions == sorted(positions), "留下的 5 条按收到先后入队"


async def test_resume_replay_degrades_silently_when_log_dir_missing(resume_bus: EventBus, tmp_path: Path) -> None:
    """诊断流缺席（目录不存在）：降级为不重放，不抛错，接回那一轮照常执行。"""
    text = await _resume_and_collect_reminders(resume_bus, tmp_path / "no_such_dir")
    assert text.strip() == ""


def _suggestion(
    events_dir: Path, ts_ms: int, content: str, *, source: str = "self_note", accepted: bool = True
) -> None:
    """上一进程里主控建议通道的一条送达记录（LeadCoordinator 发 agent.lead.suggestion 的落盘形态）。"""
    _write_record(
        events_dir,
        event_name=CoreEvents.AGENT_LEAD_SUGGESTION,
        ts_ms=ts_ms,
        data={"content": content, "source": source, "accepted": accepted},
    )


def _note_receipt(
    events_dir: Path, ts_ms: int, signal_id: int, status: str, *, ok: bool = True, actual_status: str = ""
) -> None:
    """一条 maigo_update_note 回执（ToolRegistry 发 tool.result.maigo_update_note 的落盘形态）。"""
    _write_record(
        events_dir,
        event_name="tool.result.maigo_update_note",
        ts_ms=ts_ms,
        data={
            "tool_name": "maigo_update_note",
            "status": "success" if ok else "error",
            "arguments": {"signal_id": signal_id, "status": status, "result": "已办好"},
            "result": {"status": actual_status} if actual_status else {},
        },
    )


async def test_resume_replays_only_open_notes(resume_bus: EventBus, tmp_path: Path) -> None:
    """上一进程送达的便条按结单回执对账：已结（done/deferred）不重放，没结的、只报进展的、结单失败的都重放。"""
    events_dir = tmp_path / "events"
    t_now = now_ms()
    t_prev_startup = t_now - 60 * _MINUTE_MS
    t_prev_end = t_now - 2 * _MINUTE_MS
    _write_record(events_dir, event_name=CoreEvents.CORE_STARTUP, ts_ms=t_prev_startup, data={})
    _suggestion(
        events_dir,
        t_prev_end - 50 * _MINUTE_MS,
        "便条 #1（小明拜托）：带一组甜浆果回营地（若记进本场待办，保留编号 #1）",
    )
    _note_receipt(events_dir, t_prev_end - 49 * _MINUTE_MS, signal_id=1, status="done")
    _suggestion(events_dir, t_prev_end - 40 * _MINUTE_MS, "便条 #2（阿杰拜托）：帮忙修一下水车")
    _note_receipt(events_dir, t_prev_end - 39 * _MINUTE_MS, signal_id=2, status="accepted")
    _suggestion(events_dir, t_prev_end - 30 * _MINUTE_MS, "便条 #3：帮我看着点营地的箱子")
    _note_receipt(events_dir, t_prev_end - 29 * _MINUTE_MS, signal_id=3, status="done", ok=False)
    _suggestion(events_dir, t_prev_end - 20 * _MINUTE_MS, "便条 #4（小明拜托）：带点骨头回来", accepted=False)
    _suggestion(events_dir, t_prev_end - 10 * _MINUTE_MS, "便条 #5（阿杰拜托）：搭一个熔炉")
    _note_receipt(events_dir, t_prev_end - 9 * _MINUTE_MS, signal_id=5, status="deferred")
    _suggestion(events_dir, t_prev_end - 8 * _MINUTE_MS, "便条 #6：拍照发回原群")
    _note_receipt(events_dir, t_prev_end - 7 * _MINUTE_MS, signal_id=6, status="done", actual_status="accepted")
    _suggestion(
        events_dir, t_prev_end - 5 * _MINUTE_MS, "群友在群里随口提了个想法：可以去末地转转", source="group_idea"
    )
    # 上一进程最后一条记录：上一进程窗口按它的 core.startup 到最后一条记录划出
    _write_record(events_dir, event_name=CoreEvents.STREAMER_STAGE, ts_ms=t_prev_end, data={"stage": "idle"})
    # 本进程自己的启动记录被记录器抢先落盘、时刻还早于启动回调：按事件 id 排除，不当成上一次启动
    own_startup = CoreStartupPayload(event=CoreEvents.CORE_STARTUP, message="Amaidesu 组件装配完成")
    _write_record(events_dir, event_name=CoreEvents.CORE_STARTUP, ts_ms=t_now - 1, data={}, record_id=own_startup.id)

    text = await _resume_and_collect_reminders(resume_bus, events_dir, startup=own_startup)

    assert "[重启前收到、还没结案的便条]" in text, "未结便条以递话形态补进提醒队列"
    assert "便条 #2" in text and "阿杰拜托" in text and "修一下水车" in text, (
        "只报过进展（accepted）的便条还没结，要重放"
    )
    assert "便条 #6" in text, "模型请求结案但图片仍在投递，应按回执保留未结事项"
    assert "便条 #3" in text, "结单回执执行失败（工具报错）的便条没结成，要重放"
    assert "便条 #1" not in text, "已结单（done）的便条不重放"
    assert "便条 #5" not in text, "已暂缓结单（deferred）的便条不重放"
    assert "便条 #4" not in text, "被拒收的建议当时已回落递话队列，归递话重放管，不重复补"
    assert "末地" not in text, "纯想法类建议（source=group_idea）不属便条，不重放"


async def test_resume_note_replay_not_repeated_after_next_restart(resume_bus: EventBus, tmp_path: Path) -> None:
    """重放过的便条送进决策回合后，再次热重启不把它再补一遍：第二次重启的上一进程窗口已不含原始送达建议。"""
    events_dir = tmp_path / "events"
    t_now = now_ms()
    t_prev_startup = t_now - 60 * _MINUTE_MS
    t_prev_end = t_now - 2 * _MINUTE_MS
    _write_record(events_dir, event_name=CoreEvents.CORE_STARTUP, ts_ms=t_prev_startup, data={})
    _suggestion(events_dir, t_prev_end - 5 * _MINUTE_MS, "便条 #7（小明拜托）：帮忙修一下水车")
    _write_record(events_dir, event_name=CoreEvents.STREAMER_STAGE, ts_ms=t_prev_end, data={"stage": "idle"})

    executor = FakeRoundExecutor()
    executor.drain_reminders = True
    agent = make_streamer_agent(
        {"background": {"enabled": False}, "mouth": {"enabled": False}},
        event_bus=resume_bus,
        events_dir=events_dir,
        round_executor=executor,
        tool_registry=ToolRegistry(),
    )
    await agent.start()
    try:
        first_startup = CoreStartupPayload(event=CoreEvents.CORE_STARTUP, message="第一次启动完成")
        await resume_bus.emit(CoreEvents.CORE_STARTUP, first_startup, source="Main")
        await resume_bus.wait_until_drained()
        # 本进程（第一次重启）的启动记录已落盘：第二次重启据此把它认作"上一次启动"
        _write_record(events_dir, event_name=CoreEvents.CORE_STARTUP, ts_ms=t_now, data={}, record_id=first_startup.id)
        await resume_bus.emit(
            CoreEvents.LIVE_STARTED, LiveStartedPayload(live_session_id=7, resumed=True), source="test"
        )
        await wait_until(lambda: len(executor.calls) >= 1, what="第一次续播接回那一轮执行")
        assert "便条 #7" in executor.window_reminders[0], "第一次重启重放未结便条"
        # 热重启第二次：新 core.startup 划出新进程窗口，更早进程的原始送达建议落在窗口之外
        await resume_bus.emit(
            CoreEvents.CORE_STARTUP,
            CoreStartupPayload(event=CoreEvents.CORE_STARTUP, message="第二次启动完成"),
            source="Main",
        )
        await resume_bus.wait_until_drained()
        await resume_bus.emit(
            CoreEvents.LIVE_STARTED, LiveStartedPayload(live_session_id=7, resumed=True), source="test"
        )
        await wait_until(lambda: len(executor.calls) >= 2, what="第二次续播接回那一轮执行")
    finally:
        await agent.stop()
    assert all("便条 #7" not in text for text in executor.window_reminders[1:]), (
        "再次重启不重复重放已送进决策回合的便条"
    )
