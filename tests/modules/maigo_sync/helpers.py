"""maigo_sync 测试共享装配工厂。"""

from __future__ import annotations

from typing import Any

from src.modules.events.event_bus import EventBus
from src.modules.maigo_sync import MaiGOBridge, MaiGOClient


def make_bridge(
    bus: EventBus,
    client: MaiGOClient,
    *,
    setup: bool = False,
    **overrides: Any,
) -> MaiGOBridge:
    """构造测试用桥接器：无落盘留档、签入退避为空、心跳间隔拉满避免真实定时器驱动。

    setup=True 时顺带调用 bridge.lifecycle.setup() 挂载事件订阅；其余关键字参数
    原样透传给 MaiGOBridge，用于覆写待补推路径、留档文件、注入时钟等；
    retry_delays_ms 与 heartbeat_interval_ms 也可覆写以替换工厂默认值。
    """
    retry_delays_ms = overrides.pop("retry_delays_ms", ())
    heartbeat_interval_ms = overrides.pop("heartbeat_interval_ms", 60_000)
    bridge = MaiGOBridge(
        event_bus=bus,
        client=client,
        retry_delays_ms=retry_delays_ms,
        heartbeat_interval_ms=heartbeat_interval_ms,
        **overrides,
    )
    if setup:
        bridge.lifecycle.setup()
    return bridge
