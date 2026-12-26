"""PreliveCoordinator 单测：候场倒计时、加时、维护暂停与恢复、转正式、取消。"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

from src.modules.config.infra_schemas import PreliveConfigSchema
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.live import (
    LiveEndedPayload,
    LiveStartedPayload,
    MaintenanceStatePayload,
    PreliveStatePayload,
)
from src.modules.session.prelive import PreliveCoordinator, PreliveError
from src.modules.types.session_kind import SESSION_KIND_REHEARSAL


class _Clock:
    def __init__(self, start_ms: int = 1_000_000) -> None:
        self.now = start_ms

    def __call__(self) -> int:
        return self.now

    def advance(self, delta_ms: int) -> None:
        self.now += delta_ms


class _FakeSessionManager:
    """模拟生产装配：manager 经 attribution_blocked_provider 只读协调器谓词。"""

    def __init__(self, coordinator_ref: Optional[Dict[str, Any]] = None) -> None:
        self.active_pk: Optional[int] = None
        # coordinator_ref["coordinator"] 装配后指向 PreliveCoordinator；未装配视为不阻断
        self._coordinator_ref = coordinator_ref if coordinator_ref is not None else {}
        self.opened: List[Dict[str, Any]] = []
        self._next_pk = 100

    @property
    def prelive_active(self) -> bool:
        coordinator = self._coordinator_ref.get("coordinator")
        return bool(getattr(coordinator, "attribution_blocked", False)) if coordinator else False

    async def open_session(self, *, kind: str, title=None, room_id=None, platform=None, source="manual") -> int:
        pk = self._next_pk
        self._next_pk += 1
        self.active_pk = pk
        self.opened.append({"kind": kind, "title": title, "room_id": room_id, "platform": platform, "source": source})
        return pk


class _FakeMaigo:
    def __init__(self) -> None:
        self.began: List[Dict[str, Any]] = []
        self.synced: List[Dict[str, Any]] = []
        self.aborted = 0

    async def begin_prelive(self, **kwargs: Any) -> bool:
        self.began.append(dict(kwargs))
        return True

    async def sync_phase(self, **kwargs: Any) -> bool:
        self.synced.append(dict(kwargs))
        return True

    async def abort_prelive(self) -> bool:
        self.aborted += 1
        return True


class _Obs:
    def __init__(self) -> None:
        self.switched: List[str] = []
        self.names = {"countdown": "候场场景", "live": "正式场景", "maintenance": "维护场景"}

    async def switch(self, scene_name: str) -> bool:
        self.switched.append(scene_name)
        return True

    def scene_names(self) -> Dict[str, str]:
        return dict(self.names)


def _make(
    bus: EventBus,
    clock: _Clock,
    manager: _FakeSessionManager,
    *,
    maigo: Optional[_FakeMaigo] = None,
    obs: Optional[_Obs] = None,
    config: Optional[PreliveConfigSchema] = None,
    coordinator_ref: Optional[Dict[str, Any]] = None,
) -> PreliveCoordinator:
    obs = obs or _Obs()
    prelive = PreliveCoordinator(
        event_bus=bus,
        session_manager=manager,  # type: ignore[arg-type]
        config=config or PreliveConfigSchema(),
        clock=clock,
        obs_switch_scene=obs.switch,
        obs_scene_names=obs.scene_names,
        maigo_lifecycle=maigo,
        start_background=False,
    )
    # 模拟生产装配：manager 的归属阻断谓词接到协调器
    if coordinator_ref is not None:
        coordinator_ref["coordinator"] = prelive
        manager._coordinator_ref = coordinator_ref  # noqa: SLF001 - 测试装配注入
    return prelive


async def test_start_extend_and_go_live() -> None:
    bus = EventBus()
    clock = _Clock()
    ref: Dict[str, Any] = {}
    manager = _FakeSessionManager(coordinator_ref=ref)
    maigo = _FakeMaigo()
    obs = _Obs()
    prelive = _make(bus, clock, manager, maigo=maigo, obs=obs, coordinator_ref=ref)
    events: List[PreliveStatePayload] = []

    async def _on_changed(name: str, payload: PreliveStatePayload, source: str) -> None:
        events.append(payload)

    bus.on(CoreEvents.LIVE_PRELIVE_CHANGED, _on_changed, model_class=PreliveStatePayload)

    status = await prelive.start(
        kind="live",
        title="周五晚间杂谈",
        stream_url="https://live.bilibili.com/123",
        platform="bilibili",
        room_id="123",
        duration_ms=300_000,
    )
    assert status["active"] is True and status["remaining_ms"] == 300_000
    assert manager.prelive_active is True
    assert obs.switched == ["候场场景"]
    assert maigo.began and maigo.began[0]["countdown_ends_at_ms"] == clock.now + 300_000
    await bus.wait_until_drained()
    assert events[-1].action == "started"

    clock.advance(60_000)
    status = await prelive.extend(120_000)
    assert status["remaining_ms"] == 360_000
    await bus.wait_until_drained()
    assert events[-1].action == "extended"

    clock.advance(360_000)
    pk = await prelive.go_live_now()
    assert pk == 100
    assert manager.opened[0]["kind"] == "live"
    assert manager.prelive_active is False
    assert obs.switched[-1] == "正式场景"
    assert prelive.status()["active"] is False
    await bus.wait_until_drained()
    assert events[-1].action == "finished"

    await bus.cleanup()


async def test_maintenance_pauses_and_resumes_countdown() -> None:
    bus = EventBus()
    clock = _Clock()
    manager = _FakeSessionManager()
    obs = _Obs()
    prelive = _make(bus, clock, manager, obs=obs)

    await prelive.start(kind="live", duration_ms=300_000)
    clock.advance(60_000)
    status = await prelive.enter_maintenance()
    assert status["maintenance"] is True
    assert status["remaining_ms"] == 240_000
    assert status["ends_at_ms"] == 0
    assert obs.switched[-1] == "维护场景"

    # 维护中倒计时不流逝，到原来的点也不会自动开播
    clock.advance(600_000)
    assert await prelive.tick() is False

    status = await prelive.exit_maintenance()
    assert status["maintenance"] is False
    assert status["remaining_ms"] == 240_000
    assert status["ends_at_ms"] == clock.now + 240_000
    assert obs.switched[-1] == "候场场景"

    await prelive.cancel()
    await bus.cleanup()


async def test_cancel_aborts_prelive_checkout_without_opening_session() -> None:
    bus = EventBus()
    clock = _Clock()
    ref: Dict[str, Any] = {}
    manager = _FakeSessionManager(coordinator_ref=ref)
    maigo = _FakeMaigo()
    prelive = _make(bus, clock, manager, maigo=maigo, coordinator_ref=ref)

    await prelive.start(kind="live", duration_ms=300_000)
    await prelive.cancel()

    assert manager.prelive_active is False
    assert manager.opened == []
    assert maigo.aborted == 1
    assert prelive.status()["active"] is False
    await bus.cleanup()


async def test_tick_fires_go_live_at_deadline() -> None:
    bus = EventBus()
    clock = _Clock()
    manager = _FakeSessionManager()
    prelive = _make(bus, clock, manager)

    await prelive.start(kind="live", duration_ms=30_000)
    clock.advance(30_000)
    assert await prelive.tick() is True
    assert manager.opened and manager.active_pk == 100
    await bus.cleanup()


async def test_zero_duration_enters_prelive_and_ticks_to_live_immediately() -> None:
    """duration_ms=0 合法：候场照常落地，到点检查即刻触发转正式开播。"""
    bus = EventBus()
    clock = _Clock()
    manager = _FakeSessionManager()
    prelive = _make(bus, clock, manager)

    status = await prelive.start(kind="live", duration_ms=0)
    assert status["active"] is True
    assert status["ends_at_ms"] == clock.now
    assert status["remaining_ms"] == 0

    assert await prelive.tick() is True
    assert prelive.status()["active"] is False
    assert manager.opened and manager.active_pk == 100
    await bus.cleanup()


async def test_live_maintenance_emits_events_and_switches_scenes() -> None:
    bus = EventBus()
    clock = _Clock()
    manager = _FakeSessionManager()
    manager.active_pk = 7
    obs = _Obs()
    prelive = _make(bus, clock, manager, obs=obs)
    actions: List[str] = []

    async def _on_maint(name: str, payload: MaintenanceStatePayload, source: str) -> None:
        actions.append(payload.action)

    bus.on(CoreEvents.LIVE_MAINTENANCE_STARTED, _on_maint, model_class=MaintenanceStatePayload)
    bus.on(CoreEvents.LIVE_MAINTENANCE_ENDED, _on_maint, model_class=MaintenanceStatePayload)

    status = await prelive.enter_maintenance()
    assert status["maintenance"] is True and status["maintenance_live_pk"] == 7
    assert obs.switched[-1] == "维护场景"
    await bus.wait_until_drained()
    assert actions == ["started"]

    status = await prelive.exit_maintenance()
    assert status["maintenance"] is False and status["maintenance_live_pk"] is None
    assert obs.switched[-1] == "正式场景"
    await bus.wait_until_drained()
    assert actions == ["started", "ended"]
    await bus.cleanup()


async def test_start_rejects_conflicts() -> None:
    bus = EventBus()
    clock = _Clock()

    manager = _FakeSessionManager()
    prelive = _make(bus, clock, manager)
    try:
        await prelive.start(kind=SESSION_KIND_REHEARSAL, duration_ms=30_000)
        raise AssertionError("彩排场不应进入候场")
    except PreliveError:
        pass

    manager.active_pk = 9
    try:
        await prelive.start(kind="live", duration_ms=30_000)
        raise AssertionError("已有进行中场次时不应进入候场")
    except PreliveError:
        pass
    await bus.cleanup()


async def test_sync_phase_external_open_and_live_ended_cleanup() -> None:
    """加时与维护同步 MaiGO 阶段；外部直接开播收口候场；维护中直接下播清维护态。"""
    bus = EventBus()
    clock = _Clock()
    manager = _FakeSessionManager()
    maigo = _FakeMaigo()
    prelive = _make(bus, clock, manager, maigo=maigo)

    await prelive.start(kind="live", title="联动测试", duration_ms=120_000)
    await prelive.extend(60_000)
    assert maigo.synced[-1] == {"phase": "prelive", "countdown_ends_at_ms": clock() + 180_000}

    await prelive.enter_maintenance()
    assert maigo.synced[-1] == {"phase": "maintenance", "countdown_ends_at_ms": 0}
    await prelive.exit_maintenance()
    assert maigo.synced[-1]["phase"] == "prelive"

    # 外部绕过候场直接发 live.started：候场自动作废并退还预签出
    await bus.emit(
        CoreEvents.LIVE_STARTED,
        LiveStartedPayload(live_session_id=77, kind="live", title="外部场", started_at_ms=clock()),
        source="external",
    )
    await bus.wait_until_drained()
    assert prelive.status()["active"] is False
    assert maigo.aborted == 1

    # 播中切维护后直接下播（不点结束维护）：维护态必须自动归零
    manager.active_pk = 77
    await prelive.enter_maintenance()
    assert prelive.status()["maintenance"] is True
    assert maigo.synced[-1]["phase"] == "maintenance"

    manager.active_pk = None
    await bus.emit(
        CoreEvents.LIVE_ENDED,
        LiveEndedPayload(live_session_id=77, kind="live", ended_at_ms=clock() + 1_000),
        source="external",
    )
    await bus.wait_until_drained()
    assert prelive.status()["maintenance"] is False
    assert prelive.status()["maintenance_live_pk"] is None

    # 下一场可正常再次进入维护
    manager.active_pk = 78
    await prelive.enter_maintenance()
    assert prelive.status()["maintenance_live_pk"] == 78

    await prelive.stop()
    await bus.cleanup()


async def test_go_live_resets_prelive_state_before_live_started_fires() -> None:
    """go_live_now 触发 live.started 时，订阅者读取 prelive.status() 已看到 active=False。"""
    bus = EventBus()
    clock = _Clock()
    manager = _FakeSessionManager()
    prelive = _make(bus, clock, manager)

    observed_during_started: List[bool] = []

    async def _on_started(name: str, payload: LiveStartedPayload, source: str) -> None:
        del name, payload, source
        observed_during_started.append(prelive.status()["active"])

    orig_open = manager.open_session

    async def _open_with_event(**kwargs: Any) -> int:
        pk = await orig_open(**kwargs)
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=pk, kind="live", title="开播", started_at_ms=clock()),
            source="test",
        )
        return pk

    manager.open_session = _open_with_event  # type: ignore[method-assign]
    bus.on(CoreEvents.LIVE_STARTED, _on_started, model_class=LiveStartedPayload)

    await prelive.start(kind="live", title="顺序测试", duration_ms=60_000)
    await prelive.go_live_now()
    await bus.wait_until_drained()
    assert observed_during_started == [False]
    assert prelive.status()["active"] is False
    await prelive.stop()
    await bus.cleanup()


async def test_attribution_block_lifecycle_is_coordinator_owned() -> None:
    """归属阻断由协调器独家持有：提前封堵、校验失败自解、候场中保持、取消解除。"""
    bus = EventBus()
    clock = _Clock()
    ref: Dict[str, Any] = {}
    manager = _FakeSessionManager(coordinator_ref=ref)
    prelive = _make(bus, clock, manager, coordinator_ref=ref)

    # 提前封堵（模拟控制器在启动弹幕组件之前先封窗口），此时未进入候场
    prelive.block_attribution()
    assert manager.prelive_active is True

    # start 校验失败由协调器自己解除封堵，控制器无须回滚
    with pytest.raises(PreliveError):
        await prelive.start(kind=SESSION_KIND_REHEARSAL, duration_ms=30_000)
    assert manager.prelive_active is False

    # 候场激活期间封堵保持，取消后解除
    await prelive.start(kind="live", duration_ms=300_000)
    assert manager.prelive_active is True
    await prelive.cancel()
    assert manager.prelive_active is False
    await bus.cleanup()


async def test_start_runs_component_alignment_under_block() -> None:
    """组件对齐在归属封堵窗口内执行；对齐抛错时封堵解除、候场状态不落地。"""
    bus = EventBus()
    clock = _Clock()
    ref: Dict[str, Any] = {}
    manager = _FakeSessionManager(coordinator_ref=ref)
    maigo = _FakeMaigo()
    prelive = _make(bus, clock, manager, maigo=maigo, coordinator_ref=ref)
    observed: List[bool] = []

    async def align() -> None:
        observed.append(prelive.attribution_blocked)
        raise RuntimeError("组件对齐失败")

    with pytest.raises(RuntimeError):
        await prelive.start(kind="live", duration_ms=300_000, align_components=align)
    assert observed == [True]
    assert prelive.attribution_blocked is False
    assert prelive.status()["active"] is False
    assert manager.opened == []

    # 对齐成功的路径：封堵在窗口内已生效，候场照常落地
    aligned: List[bool] = []

    async def align_ok() -> None:
        aligned.append(prelive.attribution_blocked)

    status = await prelive.start(kind="live", duration_ms=300_000, align_components=align_ok)
    assert aligned == [True]
    assert status["active"] is True and manager.prelive_active is True
    await prelive.stop()
    await bus.cleanup()
