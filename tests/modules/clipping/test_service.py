"""下播事件触发自动 AI 选段。

事件总线统一按 (事件名, 载荷, 事件源) 三参调用订阅者；本文件走真实事件总线
发出 ``live.ended``，断言切片流程真的启动（AI 选段任务登记完成、选段落库）。
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from typing import List

import pytest

from src.modules.background.registry import BackgroundTaskRegistry
from src.modules.clipping.config_schema import ClippingConfigSchema
from src.modules.clipping.overrides import RecordingOverrideStore
from src.modules.clipping.service import ClippingService
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.background import BackgroundTaskChangedPayload
from src.modules.events.payloads.live import LiveEndedPayload
from src.modules.llm.payload import Response
from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.models.clipping import NewClipSegment
from tests.modules.llm.fakes import FakeLLMManager

# 模型给出的选段：用合并记录里的行号指起止，从第 1 行到第 3 行
_SELECTION_JSON = '[{"first_line": 1, "last_line": 3, "title": "开场寒暄", "reason": "弹幕互动"}]'

# 录播文件名里的时刻（本地时区），与录播目录扫描用的是同一套解析
_RECORDING_NAME = "2026-11-08 20-00-05.mkv"
_RECORDING_START_MS = int(datetime(2026, 11, 8, 20, 0, 5).timestamp() * 1000)


async def _seed_speech(store: SQLiteDatabase, live_session_id: int) -> None:
    """给场次塞三句相隔一分钟的台词，选段器才有带行号的记录可依。"""
    for offset_second in (60, 120, 180):
        await store.chat.insert_live_chat(
            live_session_id=live_session_id,
            timestamp_ms=_RECORDING_START_MS + offset_second * 1000,
            sender_role="assistant",
            content=f"第 {offset_second} 秒说的话",
            message_type="text",
        )


async def test_live_ended_starts_auto_selection(
    store: SQLiteDatabase,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    """下播事件经事件总线发出后，自动 AI 选段启动并把选段落库。"""
    recording_dir = tmp_path / "recordings"
    recording_dir.mkdir()
    (recording_dir / _RECORDING_NAME).write_bytes(b"x")

    session_id = await store.sessions.insert_live_session(started_at_ms=_RECORDING_START_MS, source="manual")
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=_RECORDING_START_MS + 3600_000)
    await _seed_speech(store, session_id)

    registry = BackgroundTaskRegistry(event_bus)
    service = ClippingService(
        event_bus=event_bus,
        database=store,
        llm_manager=FakeLLMManager(response=Response(success=True, content=_SELECTION_JSON)),
        config=ClippingConfigSchema(enabled=True, recording_dir=str(recording_dir)),
        task_registry=registry,
        override_store=RecordingOverrideStore(tmp_path / "overrides.json"),
    )
    service.start()

    terminal: List[BackgroundTaskChangedPayload] = []
    finished = asyncio.Event()

    async def _on_task_changed(event_name: str, payload: BackgroundTaskChangedPayload, source: str) -> None:
        if payload.task_id != f"clip-select-{session_id}":
            return
        if payload.state in ("finished", "failed"):
            terminal.append(payload)
            finished.set()

    event_bus.on(CoreEvents.BACKGROUND_TASK_CHANGED, _on_task_changed, model_class=BackgroundTaskChangedPayload)

    await event_bus.emit(
        CoreEvents.LIVE_ENDED,
        LiveEndedPayload(live_session_id=session_id, reason="手动结束"),
        source="test",
    )

    try:
        await asyncio.wait_for(finished.wait(), timeout=10.0)
    except asyncio.TimeoutError:
        pytest.fail("下播后没有出现 AI 选段任务：下播回调可能未被事件总线正确调用")

    assert terminal[0].state == "finished", f"AI 选段任务未成功：{terminal[0].failure_reason}"
    segments = await store.clips.list_session_segments(live_session_id=session_id)
    assert [segment.title for segment in segments] == ["开场寒暄"]
    assert [segment.origin for segment in segments] == ["ai"]


async def test_custom_filename_patterns_flow_into_scan(
    store: SQLiteDatabase,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    """配置里的自定义文件名模板真的流到录播目录解析：手工命名文件被归到场次。"""
    recording_dir = tmp_path / "recordings"
    recording_dir.mkdir()
    manual_name = "Maicraft直播-20261123-21时44分至23时08分.mp4"
    (recording_dir / manual_name).write_bytes(b"x")
    start_ms = int(datetime(2026, 11, 23, 21, 44).timestamp() * 1000)

    session_id = await store.sessions.insert_live_session(started_at_ms=start_ms, source="manual")
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=start_ms + 2 * 3600_000)

    registry = BackgroundTaskRegistry(event_bus)
    service = ClippingService(
        event_bus=event_bus,
        database=store,
        llm_manager=FakeLLMManager(response=Response(success=True, content=_SELECTION_JSON)),
        config=ClippingConfigSchema(
            enabled=True,
            recording_dir=str(recording_dir),
            custom_filename_patterns=["Maicraft直播-%Y%m%d-%H时%M分"],
        ),
        task_registry=registry,
        override_store=RecordingOverrideStore(tmp_path / "overrides.json"),
    )

    infos = await service.list_recorded_sessions()
    counts = {info.live_session_id: info.file_count for info in infos}
    assert counts[session_id] == 1


async def test_live_ended_skips_discarded_session(
    store: SQLiteDatabase,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    """空场次被丢弃时下播回调不启动选段（场次行已删，无从选起）。"""
    recording_dir = tmp_path / "recordings"
    recording_dir.mkdir()
    (recording_dir / _RECORDING_NAME).write_bytes(b"x")

    registry = BackgroundTaskRegistry(event_bus)
    service = ClippingService(
        event_bus=event_bus,
        database=store,
        llm_manager=FakeLLMManager(response=Response(success=True, content=_SELECTION_JSON)),
        config=ClippingConfigSchema(enabled=True, recording_dir=str(recording_dir)),
        task_registry=registry,
        override_store=RecordingOverrideStore(tmp_path / "overrides.json"),
    )
    service.start()

    tasks: List[BackgroundTaskChangedPayload] = []

    async def _on_task_changed(event_name: str, payload: BackgroundTaskChangedPayload, source: str) -> None:
        tasks.append(payload)

    event_bus.on(CoreEvents.BACKGROUND_TASK_CHANGED, _on_task_changed, model_class=BackgroundTaskChangedPayload)

    await event_bus.emit(
        CoreEvents.LIVE_ENDED,
        LiveEndedPayload(live_session_id=999, reason="手动结束", empty_discarded=True),
        source="test",
    )
    await event_bus.wait_until_drained()

    assert [payload.task_id for payload in tasks] == []


async def test_list_recorded_sessions_counts_pending_and_done(
    store: SQLiteDatabase,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    """场次列表装配待切数（suggested+confirmed）与已出数（done），无段场次按 0。"""
    recording_dir = tmp_path / "recordings"
    recording_dir.mkdir()
    (recording_dir / _RECORDING_NAME).write_bytes(b"x")

    session_id = await store.sessions.insert_live_session(started_at_ms=_RECORDING_START_MS, source="manual")
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=_RECORDING_START_MS + 3600_000)

    await store.clips.add_segment(
        segment=NewClipSegment(live_session_id=session_id, start_ms=60_000, end_ms=120_000, title="待切段")
    )
    await store.clips.add_segment(
        segment=NewClipSegment(
            live_session_id=session_id, start_ms=120_000, end_ms=180_000, title="已确认段", status="confirmed"
        )
    )
    await store.clips.add_segment(
        segment=NewClipSegment(
            live_session_id=session_id, start_ms=180_000, end_ms=240_000, title="已出段", status="done"
        )
    )
    # dismissed 不计入任何一侧
    await store.clips.add_segment(
        segment=NewClipSegment(
            live_session_id=session_id, start_ms=240_000, end_ms=300_000, title="已弃段", status="dismissed"
        )
    )

    service = ClippingService(
        event_bus=event_bus,
        database=store,
        llm_manager=FakeLLMManager(),
        config=ClippingConfigSchema(enabled=True, recording_dir=str(recording_dir)),
        override_store=RecordingOverrideStore(tmp_path / "overrides.json"),
    )
    infos = await service.list_recorded_sessions()

    assert len(infos) == 1
    info = infos[0]
    assert info.live_session_id == session_id
    assert info.pending_count == 2
    assert info.done_count == 1


async def test_list_recorded_sessions_includes_overview(
    store: SQLiteDatabase,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    """场次列表带模型写的场次概览；未生成为 None。"""
    recording_dir = tmp_path / "recordings"
    recording_dir.mkdir()
    (recording_dir / _RECORDING_NAME).write_bytes(b"x")

    session_id = await store.sessions.insert_live_session(started_at_ms=_RECORDING_START_MS, source="manual")
    await store.sessions.update_live_session_overview(
        live_session_id=session_id, overview="这场刷了石英机、守了村庄", updated_at_ms=_RECORDING_START_MS
    )

    service = ClippingService(
        event_bus=event_bus,
        database=store,
        llm_manager=FakeLLMManager(),
        config=ClippingConfigSchema(enabled=True, recording_dir=str(recording_dir)),
        override_store=RecordingOverrideStore(tmp_path / "overrides.json"),
    )
    infos = await service.list_recorded_sessions()

    assert len(infos) == 1
    assert infos[0].overview == "这场刷了石英机、守了村庄"


async def test_list_recorded_sessions_includes_notes(
    store: SQLiteDatabase,
    event_bus: EventBus,
    tmp_path: Path,
) -> None:
    """场次列表带运营者手写的备注；未写为 None。"""
    recording_dir = tmp_path / "recordings"
    recording_dir.mkdir()
    (recording_dir / _RECORDING_NAME).write_bytes(b"x")

    session_id = await store.sessions.insert_live_session(started_at_ms=_RECORDING_START_MS, source="manual")
    await store.sessions.update_live_session_notes(
        live_session_id=session_id, notes="这场是测试场次，仅验证备注透传", updated_at_ms=_RECORDING_START_MS
    )

    service = ClippingService(
        event_bus=event_bus,
        database=store,
        llm_manager=FakeLLMManager(),
        config=ClippingConfigSchema(enabled=True, recording_dir=str(recording_dir)),
        override_store=RecordingOverrideStore(tmp_path / "overrides.json"),
    )
    infos = await service.list_recorded_sessions()

    assert len(infos) == 1
    assert infos[0].notes == "这场是测试场次，仅验证备注透传"
