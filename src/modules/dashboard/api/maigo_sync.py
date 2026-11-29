"""MaiGO 同步观测端点（``/api/v1/maigo-sync``）。

「Maigo 同步」页的数据源：桥接器运行态快照、历史回填进度、待补推欠账与
MaiGO 服务端各分支在线态。``[maigo_sync]`` 未启用时桥接器不装配——这是
配置选择不是故障，四个端点一律按 ``assembled=false`` / 空数据降级，
不返回 503（区别于 ``required=True`` 的业务组件端点）。
"""

from __future__ import annotations

from typing import Annotated, Optional, TYPE_CHECKING

from fastapi import APIRouter, Depends

from src.modules.dashboard.dependencies import server_component
from src.modules.dashboard.schemas.maigo_sync import (
    MaigoBackfillResponse,
    MaigoPendingCheckinItem,
    MaigoPendingCheckinResponse,
    MaigoRemoteOverviewResponse,
    MaigoSyncStatusResponse,
)

if TYPE_CHECKING:
    from src.modules.maigo_sync.bridge import MaiGOBridge

router = APIRouter()

# 桥接器按可选组件注入：未启用时为 None，端点各自降级（见模块 docstring）
MaigoBridgeDep = Annotated[
    Optional["MaiGOBridge"],
    Depends(server_component("maigo_bridge", required=False)),
]


@router.get("/status", response_model=MaigoSyncStatusResponse, summary="同步桥接器运行态快照")
async def get_sync_status(bridge: MaigoBridgeDep) -> MaigoSyncStatusResponse:
    """本场签出状态、心跳健康、话头与便条计数；未启用时只回 assembled=false。"""
    if bridge is None:
        return MaigoSyncStatusResponse(assembled=False)
    return MaigoSyncStatusResponse(assembled=True, **bridge.snapshot())


@router.get("/backfill", response_model=MaigoBackfillResponse, summary="历史回填运行态与断点计数")
async def get_backfill_status(bridge: MaigoBridgeDep) -> MaigoBackfillResponse:
    """本轮回填跑到哪、断点推进到哪；回填器未装配时 available=false。"""
    if bridge is None:
        return MaigoBackfillResponse(available=False)
    return MaigoBackfillResponse(**await bridge.backfill_status())


@router.get("/pending", response_model=MaigoPendingCheckinResponse, summary="待补推签入欠账清单")
async def list_pending_checkins(bridge: MaigoBridgeDep) -> MaigoPendingCheckinResponse:
    """签入重试用尽后落盘的欠账（就地 JSONL 队列镜像）；未启用或队列为空时回空列表。"""
    if bridge is None:
        return MaigoPendingCheckinResponse(items=[])
    rows = await bridge.pending_checkins()
    return MaigoPendingCheckinResponse(items=[MaigoPendingCheckinItem(**row) for row in rows])


@router.get("/remote-overview", response_model=MaigoRemoteOverviewResponse, summary="MaiGO 各分支在线态")
async def get_remote_overview(bridge: MaigoBridgeDep) -> MaigoRemoteOverviewResponse:
    """MaiGO 服务端视角的各接入分支在线态与近期签出场次；查询失败按 ok=false 降级。"""
    if bridge is None:
        return MaigoRemoteOverviewResponse(ok=False, error="MaiGO 同步未启用")
    return MaigoRemoteOverviewResponse(**await bridge.remote_overview())


__all__ = ["router"]
