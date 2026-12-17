"""MaiGO 同步观测面：观测页轮询同步健康状态的对外接口（快照、回填、待补推、远端概览）。

与生命周期入口（MaiGOLifecycle）和播中视图（MaiGOAgentView）按消费角色分开：
本类只承载 Dashboard「Maigo 同步」页与健康墙会用到的四个只读/查询成员，
具体实现在 ``ObservabilityCoordinator``，本面按原语义委托。
"""

from __future__ import annotations

from typing import Any, Dict, List

from src.modules.maigo_sync.observability import ObservabilityCoordinator

__all__ = ["MaiGOSyncStatus"]


class MaiGOSyncStatus:
    """观测面：Dashboard 消费的同步状态查询入口，快照与远端查询按原语义委托观测协作者。"""

    def __init__(self, *, observability: ObservabilityCoordinator) -> None:
        self._observability = observability

    def snapshot(self) -> Dict[str, Any]:
        """只读快照：本场签出状态、心跳健康、话头与便条计数（观测页轮询读，不做网络 I/O）。"""
        return self._observability.snapshot()

    async def backfill_status(self) -> Dict[str, Any]:
        """历史回填观测：运行态（本轮回填跑到哪）+ 落盘断点计数；回填器未装配时按缺席降级。"""
        return await self._observability.backfill_status()

    async def pending_checkins(self) -> List[Dict[str, Any]]:
        """读取待补推队列（签入重试用尽后落盘的待补推条目），返回带失败上下文的摘要行。"""
        return await self._observability.pending_checkins()

    async def remote_overview(self) -> Dict[str, Any]:
        """查询 MaiGO 服务端各接入分支在线态与近期签出场次；查询失败按 unreachable 降级。"""
        return await self._observability.remote_overview()
