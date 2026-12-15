"""逐簇实例化冒烟测试：三个协作者构造齐显式依赖即可独立实例化并执行只读方法。

证明协作者不依赖宿主类（MaiGOBridge）即可成立——这是拆掉 mixin 继承后显式接口的直接验收。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from src.modules.maigo_sync.checkout import CheckoutCoordinator, LiveRuntimeState
from src.modules.maigo_sync.errors import ThrottledWarningLogger
from src.modules.maigo_sync.live_signals import LiveSignalsCoordinator
from src.modules.maigo_sync.observability import ObservabilityCoordinator
from src.modules.maigo_sync.pending_log import PendingCheckinLog
from src.modules.maigo_sync.photo_buffer import SharedPhotoBuffer
from tests.modules.maigo_sync.fakes import StubMaiGOClient


async def test_checkout_coordinator_standalone_instantiation() -> None:
    """签出协作者不依赖桥即可实例化，并执行只读的启动回填路径（未配置时返回 0）。"""
    coordinator = CheckoutCoordinator(
        client=StubMaiGOClient(),
        branch_id="amaidesu",
        live=LiveRuntimeState(),
        clock_ms=lambda: 1_000,
        retry_delays_ms=(),
        pending_log=PendingCheckinLog(None),
        checkin_sent_log=None,
        received_log=None,
        backfiller=None,
        checkout_lock=asyncio.Lock(),
        file_lock=asyncio.Lock(),
        background_tasks=set(),
        photo_buffer=SharedPhotoBuffer(clock_ms=lambda: 1_000),
        warn=ThrottledWarningLogger(),
        start_heartbeat=lambda: None,
        start_sse=lambda: None,
    )
    assert await coordinator.run_startup_backfill() == 0


def test_live_signals_coordinator_standalone_instantiation() -> None:
    """实时信令协作者不依赖桥即可实例化，未签出时只读查询返回空便条清单。"""
    coordinator = LiveSignalsCoordinator(
        client=StubMaiGOClient(),
        branch_id="amaidesu",
        live=LiveRuntimeState(),
        clock_ms=lambda: 1_000,
        photo_buffer=SharedPhotoBuffer(clock_ms=lambda: 1_000),
        received_log=None,
        sse_enabled=False,
        warn=ThrottledWarningLogger(),
    )
    assert coordinator.open_live_signals() == []


def test_observability_coordinator_standalone_instantiation() -> None:
    """只读观测协作者不依赖桥即可实例化，未签出时的快照为离线形态。"""
    coordinator = ObservabilityCoordinator(
        client=StubMaiGOClient(),
        branch_id="amaidesu",
        live=LiveRuntimeState(),
        heartbeat_interval_ms=20_000,
        pending_log=PendingCheckinLog(None),
        file_lock=asyncio.Lock(),
        backfiller=None,
        warn=ThrottledWarningLogger(),
        heartbeat_loop_alive=lambda: False,
        sse_loop_alive=lambda: False,
        open_live_signals=lambda: [],
    )
    snap = coordinator.snapshot()
    assert snap["live"] is False
    assert snap["open_signals"] == []


async def test_pending_checkins_summary_cache_hit_and_invalidation(tmp_path: Path, monkeypatch: Any) -> None:
    """待补推摘要派生缓存：同 (mtime_ns, size) 键命中不重派生；落盘追加后失效见新条目。"""
    pending_path = tmp_path / "pending_checkins.jsonl"
    pending_log = PendingCheckinLog(pending_path)
    coordinator = ObservabilityCoordinator(
        client=StubMaiGOClient(),
        branch_id="amaidesu",
        live=LiveRuntimeState(),
        heartbeat_interval_ms=20_000,
        pending_log=pending_log,
        file_lock=asyncio.Lock(),
        backfiller=None,
        warn=ThrottledWarningLogger(),
        heartbeat_loop_alive=lambda: False,
        sse_loop_alive=lambda: False,
        open_live_signals=lambda: [],
    )
    pending_log.append("chk-1", {"overview": "第一场"}, live_session_id=1, title="早场", error_text="超时")

    calls = {"n": 0}
    original_read_text = Path.read_text

    def counting_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == pending_path:
            calls["n"] += 1
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting_read_text)

    first = await coordinator.pending_checkins()
    assert [item["checkout_id"] for item in first] == ["chk-1"]
    reads_after_first = calls["n"]
    second = await coordinator.pending_checkins()
    assert calls["n"] == reads_after_first  # 同键命中：不读文件也不重派生
    assert second == first

    pending_log.append("chk-2", {"overview": "第二场"}, live_session_id=2, title="晚场", error_text="离线")
    refreshed = await coordinator.pending_checkins()
    assert calls["n"] > reads_after_first
    assert [item["checkout_id"] for item in refreshed] == ["chk-1", "chk-2"]
