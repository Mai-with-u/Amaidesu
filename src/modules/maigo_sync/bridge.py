"""MaiGO 跨端记忆同步桥组装器：装配共享状态与三个协作者，并按消费角色组装三个对外接口。

三个接口面（facet）按消费角色拆分，成员分布：
- ``MaiGOLifecycle``（lifecycle.py）：组合根与场次编排用——事件接线、启停、候场预签出、
  开播签出、下播签入回推、信令回调绑定；
- ``MaiGOAgentView``（agent_view.py）：主播 Agent 与跨端工具用——签出内容读取、播中心跳、
  联邦回忆、发群/便条/留言板操作、留言板名册；
- ``MaiGOSyncStatus``（sync_status.py）：Dashboard 观测页用——快照、回填观测、待补推清单、远端概览。
桥本体只做装配：共享的播中可变状态经 ``LiveRuntimeState`` 单实例注入三个协作者与各接口面保持一致。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Callable, Optional, Sequence, Set, Tuple

from src.modules.events.event_bus import EventBus
from src.modules.logging import get_logger
from src.modules.maigo_sync.agent_view import MaiGOAgentView
from src.modules.maigo_sync.backfill import StartupHistoryBackfiller
from src.modules.maigo_sync.checkout import CheckoutCoordinator, LiveRuntimeState
from src.modules.maigo_sync.client import MaiGOClient
from src.modules.maigo_sync.config_schema import GroupChannelConfig
from src.modules.maigo_sync.errors import ThrottledWarningLogger
from src.modules.maigo_sync.lifecycle import MaiGOLifecycle
from src.modules.maigo_sync.live_signals import LiveSignalsCoordinator
from src.modules.maigo_sync.observability import ObservabilityCoordinator
from src.modules.maigo_sync.pending_log import PendingCheckinLog
from src.modules.maigo_sync.photo_buffer import SharedPhotoBuffer
from src.modules.maigo_sync.sync_log import CheckinSentLog, ReceivedItemLog
from src.modules.maigo_sync.sync_status import MaiGOSyncStatus
from src.modules.utils.time_utils import now_ms

__all__ = ["MaiGOBridge"]

logger = get_logger("MaiGOBridge")

_DEFAULT_RETRY_DELAYS_MS: Tuple[int, ...] = (5_000, 30_000)


class MaiGOBridge:
    """Amaidesu 与 MaiGO 之间同步桥的组装器。

    触发条件：由组合根或测试构建，随后直播期间各消费方经三个接口面访问：
    ``lifecycle``（接线与签出/签入）、``agent_view``（Agent 播中读侧）、
    ``sync_status``（观测查询）。执行顺序：正式场开播签出冻结简报 -> 播中只读消费
    并随心跳回传 -> 下播整理完成后回推，失败落盘待补推并全路径降级不阻断直播。
    """

    def __init__(
        self,
        *,
        event_bus: EventBus,
        client: MaiGOClient,
        branch_id: str = "amaidesu",
        heartbeat_interval_ms: int = 20_000,
        sse_enabled: bool = True,
        expose_tools: bool = True,
        inject_topic_cards: bool = True,
        inject_person_cues: bool = True,
        pending_log_path: Optional[Path] = None,
        checkin_sent_log: Optional[CheckinSentLog] = None,
        received_log: Optional[ReceivedItemLog] = None,
        backfill_db_path: Optional[Path] = None,
        backfill_state_path: Optional[Path] = None,
        backfill_on_startup: bool = False,
        backfill_days: int = 30,
        backfill_batch_interval_ms: int = 500,
        retry_delays_ms: Sequence[int] = _DEFAULT_RETRY_DELAYS_MS,
        clock_ms: Callable[[], int] = now_ms,
        photo_buffer: Optional[SharedPhotoBuffer] = None,
        group_channels: Sequence[GroupChannelConfig] = (),
    ) -> None:
        normalized_branch_id = (branch_id or "amaidesu").strip().lower() or "amaidesu"
        normalized_heartbeat_interval_ms = max(5_000, int(heartbeat_interval_ms))
        self._pending_log = PendingCheckinLog(pending_log_path)
        # 观测留档：签入成功载荷由签入协作者写，直播期收到内容由播中视图写（None = 不留档，零 I/O）
        self._warn = ThrottledWarningLogger()
        self._live = LiveRuntimeState()
        self._checkout_lock = asyncio.Lock()
        self._file_lock = asyncio.Lock()
        self._background_tasks: Set[asyncio.Task] = set()
        # 播中待分享的干净游戏截图内存缓冲池：与游戏 Agent 共享实例，随新场次开播自动清空
        shared_photo_buffer = photo_buffer if photo_buffer is not None else SharedPhotoBuffer(clock_ms=clock_ms)
        backfiller: Optional[StartupHistoryBackfiller] = (
            StartupHistoryBackfiller(
                db_path=backfill_db_path,
                state_path=backfill_state_path or Path(backfill_db_path).with_name("maigo_backfill_state.json"),
                client=client,
                branch_id=normalized_branch_id,
                since_days=backfill_days,
                batch_interval_ms=backfill_batch_interval_ms,
                clock_ms=clock_ms,
            )
            if backfill_on_startup and backfill_db_path is not None
            else None
        )

        self._signals = LiveSignalsCoordinator(
            client=client,
            branch_id=normalized_branch_id,
            live=self._live,
            clock_ms=clock_ms,
            photo_buffer=shared_photo_buffer,
            received_log=received_log,
            sse_enabled=sse_enabled,
            warn=self._warn,
        )
        self.agent_view = MaiGOAgentView(
            client=client,
            branch_id=normalized_branch_id,
            live=self._live,
            signals=self._signals,
            clock_ms=clock_ms,
            warn=self._warn,
            expose_tools=expose_tools,
            inject_topic_cards=inject_topic_cards,
            inject_person_cues=inject_person_cues,
            group_channels=group_channels,
            photo_buffer=shared_photo_buffer,
            received_log=received_log,
            heartbeat_interval_ms=normalized_heartbeat_interval_ms,
            background_tasks=self._background_tasks,
        )
        self._checkout = CheckoutCoordinator(
            client=client,
            branch_id=normalized_branch_id,
            live=self._live,
            clock_ms=clock_ms,
            retry_delays_ms=tuple(max(0, int(d)) for d in retry_delays_ms),
            pending_log=self._pending_log,
            checkin_sent_log=checkin_sent_log,
            received_log=received_log,
            backfiller=backfiller,
            checkout_lock=self._checkout_lock,
            file_lock=self._file_lock,
            background_tasks=self._background_tasks,
            photo_buffer=shared_photo_buffer,
            warn=self._warn,
            start_heartbeat=self.agent_view._start_heartbeat,
            start_sse=self._signals._start_sse,
            stop_heartbeat=self.agent_view._stop_heartbeat,
        )
        self.sync_status = MaiGOSyncStatus(
            observability=ObservabilityCoordinator(
                client=client,
                branch_id=normalized_branch_id,
                live=self._live,
                heartbeat_interval_ms=normalized_heartbeat_interval_ms,
                pending_log=self._pending_log,
                file_lock=self._file_lock,
                backfiller=backfiller,
                warn=self._warn,
                heartbeat_loop_alive=self.agent_view._heartbeat_loop_alive,
                sse_loop_alive=self.agent_view._sse_loop_alive,
                open_live_signals=self._signals.open_live_signals,
            )
        )
        self.lifecycle = MaiGOLifecycle(
            event_bus=event_bus,
            client=client,
            live=self._live,
            checkout=self._checkout,
            signals=self._signals,
            view=self.agent_view,
            clock_ms=clock_ms,
            background_tasks=self._background_tasks,
        )
