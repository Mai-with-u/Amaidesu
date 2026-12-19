"""桥级主题测试：配置 Schema 校验、协议替身、主程序装配、离线降级、异常告警格式与观测留档。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, List

import pytest

import main as app_main
from src.modules.config.infra_schemas import InfraRootConfig
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.live import LiveStartedPayload
from src.modules.maigo_sync import (
    CheckinSentLog,
    MaiGOClient,
    MaiGOSyncConfigSchema,
    ReceivedItemLog,
)
from src.modules.maigo_sync import bridge as maigo_bridge_mod
from src.modules.maigo_sync import checkout as maigo_checkout_mod
from src.modules.maigo_sync import errors as maigo_errors_mod
from src.modules.maigo_sync import live_signals as maigo_live_signals_mod
from src.modules.maigo_sync.checkin_payload import SessionArtifacts
from src.modules.storage.database import SQLiteDatabase
from src.modules.types.session_kind import SESSION_KIND_LIVE
from tests.modules.maigo_sync.fakes import StubMaiGOClient
from tests.modules.maigo_sync.helpers import make_bridge


def test_stub_client_satisfies_protocol() -> None:
    """测试替身必须实现 MaiGOClient 协议的每个成员：桥接器按协议直调，替身缺方法会在测试期当场暴露。"""
    assert isinstance(StubMaiGOClient(), MaiGOClient)


def test_config_schema_and_infra_section_order() -> None:
    cfg = MaiGOSyncConfigSchema()
    assert cfg.enabled is False and cfg.url == "" and cfg.branch_id == "amaidesu"

    norm = MaiGOSyncConfigSchema(enabled=True, url="http://127.0.0.1:8768/", branch_id="Amaidesu")
    assert norm.url == "http://127.0.0.1:8768" and norm.branch_id == "amaidesu"

    with pytest.raises(ValueError, match="http://"):
        MaiGOSyncConfigSchema(enabled=True, url="ftp://127.0.0.1:8768")

    # 守住 infra.toml 段尾必须仍是 maibot_sync（历史配置迁移锚点依赖）
    field_names = list(InfraRootConfig.model_fields.keys())
    assert field_names[-1] == "maibot_sync"
    assert "maigo_sync" in field_names


def test_group_channel_roster_defaults_empty_and_rejects_duplicates() -> None:
    """未登记频道时名录为空；别名重复或留空必须当场拒收，否则直播端无从判断该发哪个频道。"""
    cfg = MaiGOSyncConfigSchema()
    assert cfg.channels == []

    with pytest.raises(ValueError, match="重复"):
        MaiGOSyncConfigSchema(
            channels=[
                {"id": "dev", "target": "A" * 32, "purpose": "开发"},
                {"id": "dev", "target": "B" * 32},
            ]
        )

    with pytest.raises(ValueError, match="不能为空"):
        MaiGOSyncConfigSchema(channels=[{"id": "dev", "target": "   "}])


async def test_offline_degrades_gracefully_without_exceptions(tmp_path: Path) -> None:
    bus = EventBus()
    client = StubMaiGOClient()
    client.fail_checkout = ConnectionError("connection refused")
    bridge = make_bridge(bus, client)
    bridge.lifecycle.setup()
    try:
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=99, kind=SESSION_KIND_LIVE, started_at_ms=5_000),
            source="test",
        )
        await bus.wait_until_drained()
        assert bridge.agent_view.checkout_id == ""
        assert bridge.agent_view.render_brief_extension() == ""
        assert bridge.agent_view.virtual_cards() == []
        assert bridge.agent_view.lookup_person_cue("bilibili", "20002") is None
        assert await bridge.agent_view.flush_heartbeat() is False
        assert await bridge.lifecycle.push_settled_session(99, artifacts=SessionArtifacts()) is False
    finally:
        await bridge.lifecycle.stop()


async def test_main_wiring_builds_optional_bridge(tmp_path: Path) -> None:
    bus = EventBus()
    assert app_main._build_maigo_bridge(bus, {}) is None

    db = SQLiteDatabase(tmp_path / "w.db")
    await db.initialize()
    try:
        bridge = app_main._build_maigo_bridge(
            bus,
            {"maigo_sync": {"enabled": True, "url": "http://127.0.0.1:8768", "token": "t1"}},
            database=db,
        )
        assert bridge is not None
        await bridge.lifecycle.stop()
    finally:
        await db.close()


@pytest.mark.parametrize(
    ("exc_factory", "expected_suffix"),
    [
        (lambda: TimeoutError(), "TimeoutError"),
        (lambda: TimeoutError("   "), "TimeoutError"),
        (lambda: RuntimeError("连接重置"), "RuntimeError: 连接重置"),
    ],
)
async def test_bridge_exception_warnings_include_class_name_without_trailing_colon(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exc_factory: Any,
    expected_suffix: str,
) -> None:
    """异常消息为空串（如 TimeoutError/httpx.ReadTimeout）时告警日志带出异常类名且不留悬空冒号。"""
    warnings: List[str] = []

    def _capture_warning(msg: str, *args: Any, **kwargs: Any) -> None:
        del args, kwargs
        warnings.append(str(msg))

    # 桥的各方法簇模块各持一份同名 logger 实例，逐个替换才能捕获全部告警
    for module in (maigo_bridge_mod, maigo_checkout_mod, maigo_live_signals_mod, maigo_errors_mod):
        monkeypatch.setattr(module.logger, "warning", _capture_warning)

    bus = EventBus()
    client = StubMaiGOClient()
    pending_path = tmp_path / "pending.jsonl"
    bridge = make_bridge(
        bus,
        client,
        pending_log_path=pending_path,
        clock_ms=lambda: 20_000,
    )
    try:
        # 1) 开播签出失败
        client.fail_checkout = exc_factory()
        assert (
            await bridge.lifecycle.ensure_checked_out(
                LiveStartedPayload(live_session_id=88, kind=SESSION_KIND_LIVE, started_at_ms=10_000)
            )
            is False
        )
        assert any("MaiGO 开播签出失败" in line and line.endswith(f": {expected_suffix}") for line in warnings), (
            warnings
        )

        # 2) 正常签出后验证心跳失败、下播签入失败与离线补推失败日志均携带异常类名且无悬空冒号
        warnings.clear()
        client.fail_checkout = None
        assert (
            await bridge.lifecycle.ensure_checked_out(
                LiveStartedPayload(live_session_id=89, kind=SESSION_KIND_LIVE, started_at_ms=11_000)
            )
            is True
        )

        client.fail_heartbeat = exc_factory()
        assert await bridge.agent_view.flush_heartbeat() is False
        assert any("MaiGO 心跳上报失败" in line and line.endswith(f": {expected_suffix}") for line in warnings), (
            warnings
        )

        warnings.clear()
        client.fail_checkin_times = 1
        client.checkin_error = exc_factory()
        assert await bridge.lifecycle.push_settled_session(89, artifacts=SessionArtifacts()) is False
        assert any(
            "MaiGO 下播签入失败（checkout=chk-101）" in line and line.endswith(f": {expected_suffix}")
            for line in warnings
        ), warnings
        assert pending_path.exists()

        warnings.clear()
        client.fail_checkin_times = 1
        client.checkin_error = exc_factory()
        assert await bridge.lifecycle.replay_pending_checkins() == 0
        assert any("MaiGO 补推签入失败" in line and line.endswith(f": {expected_suffix}") for line in warnings), (
            warnings
        )
    finally:
        await bridge.lifecycle.stop()


async def test_bridge_journals_checkout_signals_topic_used_and_sent_checkin(tmp_path: Path) -> None:
    """桥接器在签出/收便条/选话头/签入成功四个动作点写观测留档；签入失败不写签入留档。"""
    bus = EventBus()
    client = StubMaiGOClient()
    sent_log = CheckinSentLog(tmp_path / "sent.jsonl")
    received_log = ReceivedItemLog(tmp_path / "received.jsonl")
    bridge = make_bridge(
        bus,
        client,
        checkin_sent_log=sent_log,
        received_log=received_log,
    )
    bridge.lifecycle.setup()
    try:
        # 开播签出 → checkout_brief 留档（简报/话头卡/承诺随行）
        await bus.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=91, kind=SESSION_KIND_LIVE, title="留档场", started_at_ms=1_000),
            source="test",
        )
        await bus.wait_until_drained()
        received = received_log.read_all()
        assert received[0]["kind"] == "checkout_brief" and received[0]["live_session_id"] == 91
        assert received[0]["topic_cards"][0]["title"] == "粘土手工甲鱼视频"

        # 选用跨端话头 → topic_used 留档
        bridge.agent_view.mark_card_used(-21)
        received = received_log.read_all()
        assert received[-1]["kind"] == "topic_used" and received[-1]["title"] == "粘土手工甲鱼视频"

        # 心跳拉到跨端便条 → signal 留档
        client.pending_signals = [
            {"id": 12, "kind": "action", "requester": "憧憬少", "content": "帮我带杯水", "status": "pending"}
        ]
        assert await bridge.agent_view.flush_heartbeat() is True
        received = received_log.read_all()
        assert any(r["kind"] == "signal" and r["content"] == "帮我带杯水" for r in received)

        # 签入成功 → 留档当次实际载荷
        assert await bridge.lifecycle.push_settled_session(91, artifacts=SessionArtifacts()) is True
        (sent,) = sent_log.read_all()
        assert sent["live_session_id"] == 91 and sent["payload"]["discarded"] is False
    finally:
        await bridge.lifecycle.stop()

    # 第二座桥：签入持续失败 → 只落待补推队列，不写签入留档
    bus2 = EventBus()
    client2 = StubMaiGOClient()
    client2.fail_checkin_times = 99
    sent_log2 = CheckinSentLog(tmp_path / "sent2.jsonl")
    bridge2 = make_bridge(
        bus2,
        client2,
        checkin_sent_log=sent_log2,
        pending_log_path=tmp_path / "pending.jsonl",
    )
    bridge2.lifecycle.setup()
    try:
        await bus2.emit(
            CoreEvents.LIVE_STARTED,
            LiveStartedPayload(live_session_id=92, kind=SESSION_KIND_LIVE, title="失败场", started_at_ms=2_000),
            source="test",
        )
        await bus2.wait_until_drained()
        assert await bridge2.lifecycle.push_settled_session(92, artifacts=SessionArtifacts()) is False
        assert sent_log2.read_all() == []
        assert (tmp_path / "pending.jsonl").is_file()  # 待补推条目照旧落盘
    finally:
        await bridge2.lifecycle.stop()
