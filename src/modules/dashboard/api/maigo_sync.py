"""MaiGO 同步观测端点（``/api/v1/maigo-sync``）。

「Maigo 同步」页的数据源：桥接器运行态快照、历史回填进度、待补推队列、MaiGO
服务端各分支在线态，以及同步内容页签的推发/签入/接收留档明细。
``[maigo_sync]`` 未启用时桥接器不装配——这是配置选择不是故障，全部端点一律按
``assembled=false`` / ``available=false`` / 空数据降级，不返回 503（区别于
``required=True`` 的业务组件端点）。
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Optional, TYPE_CHECKING

from fastapi import APIRouter, Depends

from src.modules.dashboard.dependencies import server_component
from src.modules.dashboard.schemas.maigo_sync import (
    MaigoBackfillResponse,
    MaigoCheckinDetailResponse,
    MaigoCheckinsResponse,
    MaigoL0RecordsResponse,
    MaigoL0SessionsResponse,
    MaigoL2Response,
    MaigoPendingCheckinItem,
    MaigoPendingCheckinResponse,
    MaigoPushedL1Response,
    MaigoReceivedResponse,
    MaigoRemoteOverviewResponse,
    MaigoSyncStatusResponse,
)

if TYPE_CHECKING:
    from src.modules.maigo_sync.sync_status import MaiGOSyncStatus
    from src.modules.maigo_sync.synced_content import MaigoSyncContentService

router = APIRouter()

# 同步观测面按可选组件注入：未启用时为 None，端点各自降级（见模块 docstring）
MaigoSyncStatusDep = Annotated[
    Optional["MaiGOSyncStatus"],
    Depends(server_component("maigo_sync_status", required=False)),
]
MaigoContentDep = Annotated[
    Optional["MaigoSyncContentService"],
    Depends(server_component("maigo_content", required=False)),
]

_CONTENT_PAGE_LIMIT_MAX = 200


def _page_args(limit: int, offset: int) -> tuple[int, int]:
    return max(1, min(int(limit), _CONTENT_PAGE_LIMIT_MAX)), max(0, int(offset))


@router.get("/status", response_model=MaigoSyncStatusResponse, summary="同步桥接器运行态快照")
async def get_sync_status(status_facet: MaigoSyncStatusDep) -> MaigoSyncStatusResponse:
    """本场签出状态、心跳健康、话头与便条计数；未启用时只回 assembled=false。"""
    if status_facet is None:
        return MaigoSyncStatusResponse(assembled=False)
    return MaigoSyncStatusResponse(assembled=True, **status_facet.snapshot())


@router.get("/backfill", response_model=MaigoBackfillResponse, summary="历史回填运行态与断点计数")
async def get_backfill_status(status_facet: MaigoSyncStatusDep) -> MaigoBackfillResponse:
    """本轮回填跑到哪、断点推进到哪；回填器未装配时 available=false。"""
    if status_facet is None:
        return MaigoBackfillResponse(available=False)
    return MaigoBackfillResponse(**await status_facet.backfill_status())


@router.get("/pending", response_model=MaigoPendingCheckinResponse, summary="待补推签入条目清单")
async def list_pending_checkins(status_facet: MaigoSyncStatusDep) -> MaigoPendingCheckinResponse:
    """签入重试用尽后落盘的待补推条目（就地 JSONL 队列镜像）；未启用或队列为空时回空列表。"""
    if status_facet is None:
        return MaigoPendingCheckinResponse(items=[])
    rows = await status_facet.pending_checkins()
    return MaigoPendingCheckinResponse(items=[MaigoPendingCheckinItem(**row) for row in rows])


@router.get("/remote-overview", response_model=MaigoRemoteOverviewResponse, summary="MaiGO 各分支在线态")
async def get_remote_overview(status_facet: MaigoSyncStatusDep) -> MaigoRemoteOverviewResponse:
    """MaiGO 服务端视角的各接入分支在线态与近期签出场次；查询失败按 ok=false 降级。"""
    if status_facet is None:
        return MaigoRemoteOverviewResponse(ok=False, error="MaiGO 同步未启用")
    return MaigoRemoteOverviewResponse(**await status_facet.remote_overview())


@router.get("/content/backfill/l1", response_model=MaigoPushedL1Response, summary="已回填 L1 主线事件清单")
async def list_pushed_l1(service: MaigoContentDep, limit: int = 50, offset: int = 0) -> MaigoPushedL1Response:
    """按回填断点枚举已推的档案行/承诺/旧库实录并回查本地原文；服务未装配时 available=false。"""
    if service is None:
        return MaigoPushedL1Response(available=False)
    page_limit, page_offset = _page_args(limit, offset)
    result = await asyncio.to_thread(service.reader.list_l1_entries, limit=page_limit, offset=page_offset)
    return MaigoPushedL1Response(**result)


@router.get("/content/backfill/l0", response_model=MaigoL0SessionsResponse, summary="已回填 L0 场次清单")
async def list_pushed_l0_sessions(
    service: MaigoContentDep, limit: int = 50, offset: int = 0
) -> MaigoL0SessionsResponse:
    """已进 L0 原件书库的场次列表；点开单场拉取原件明细。"""
    if service is None:
        return MaigoL0SessionsResponse(available=False)
    page_limit, page_offset = _page_args(limit, offset)
    result = await asyncio.to_thread(service.reader.list_l0_sessions, limit=page_limit, offset=page_offset)
    return MaigoL0SessionsResponse(**result)


@router.get("/content/backfill/l0/{live_session_id}", response_model=MaigoL0RecordsResponse, summary="单场 L0 原件明细")
async def list_pushed_l0_records(service: MaigoContentDep, live_session_id: int) -> MaigoL0RecordsResponse:
    """按回填同一套选材规则展示单场原件（档案行/游戏事件/分段实录/遮名台词）。"""
    if service is None:
        return MaigoL0RecordsResponse(available=False)
    result = await asyncio.to_thread(service.reader.list_l0_records, int(live_session_id))
    return MaigoL0RecordsResponse(**result)


@router.get("/content/backfill/l2", response_model=MaigoL2Response, summary="已回填 L2 内容清单")
async def list_pushed_l2(service: MaigoContentDep, limit: int = 50, offset: int = 0) -> MaigoL2Response:
    """玩家互动 / 社交事实 / 世界笔记与同伴名册三桶，各自按 limit/offset 分页。"""
    if service is None:
        return MaigoL2Response(available=False)
    page_limit, page_offset = _page_args(limit, offset)
    result = await asyncio.to_thread(service.reader.list_l2_entries, limit=page_limit, offset=page_offset)
    interactions = result["interactions"]
    social_facts = result["social_facts"]
    world = result["world"]
    return MaigoL2Response(
        interactions=interactions["items"],
        interactions_total=int(interactions["total"]),
        social_facts=social_facts["items"],
        social_facts_total=int(social_facts["total"]),
        world=world["items"],
        world_total=int(world["total"]),
    )


@router.get("/content/checkins", response_model=MaigoCheckinsResponse, summary="签入留档清单")
async def list_checkin_records(service: MaigoContentDep, limit: int = 20, offset: int = 0) -> MaigoCheckinsResponse:
    """签入成功时留档的实际载荷摘要；只覆盖留档上线之后的场次。"""
    if service is None:
        return MaigoCheckinsResponse(available=False)
    page_limit, page_offset = _page_args(limit, offset)
    result = await asyncio.to_thread(service.list_checkins, limit=page_limit, offset=page_offset)
    return MaigoCheckinsResponse(**result)


@router.get(
    "/content/checkins/{live_session_id}", response_model=MaigoCheckinDetailResponse, summary="单场签入留档详情"
)
async def get_checkin_record(service: MaigoContentDep, live_session_id: int) -> MaigoCheckinDetailResponse:
    """返回该场签入成功时实际提交给 MaiGO 的请求体原文。"""
    if service is None:
        return MaigoCheckinDetailResponse(available=False)
    record = await asyncio.to_thread(service.get_checkin, int(live_session_id))
    if record is None:
        return MaigoCheckinDetailResponse(live_session_id=int(live_session_id))
    return MaigoCheckinDetailResponse(
        found=True,
        live_session_id=int(record.get("live_session_id") or 0),
        title=str(record.get("title") or ""),
        checkout_id=str(record.get("checkout_id") or ""),
        sent_at_ms=int(record.get("sent_at_ms") or 0),
        discarded=bool(record.get("discarded")),
        payload=record.get("payload") if isinstance(record.get("payload"), dict) else {},
    )


@router.get("/content/received", response_model=MaigoReceivedResponse, summary="接收内容留档清单")
async def list_received_records(
    service: MaigoContentDep, limit: int = 50, offset: int = 0, kind: str = ""
) -> MaigoReceivedResponse:
    """直播期从 MaiGO 收到的内容留档（开播简报/跨端便条/话头选用），可按 kind 过滤。"""
    if service is None:
        return MaigoReceivedResponse(available=False)
    page_limit, page_offset = _page_args(limit, offset)
    result = await asyncio.to_thread(service.list_received, limit=page_limit, offset=page_offset, kind=kind.strip())
    return MaigoReceivedResponse(**result)


__all__ = ["router"]
