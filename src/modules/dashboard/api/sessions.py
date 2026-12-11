"""直播场次 API

提供场次的查询与生命周期控制（``/api/v1/live-sessions/*``；
与弹幕消息流 live_chat 无关，仅管理场次生命周期）：
- ``GET  /sessions``           场次列表（倒序 + 消息数 + 状态判定；分页、关键字与区间筛选，
  供控制台场次侧边栏与场次管理页）
- ``POST /sessions/open``      开启新场次（进行中场次先自动结束；可带组件期望运行全集做意图对齐）
- ``POST /sessions/wrapup``          进入准备下播（主播自行收尾后自己结束场次；幂等）
- ``POST /sessions/wrapup/cancel``   取消准备下播（恢复正常直播；幂等）
- ``GET /sessions/residual``  待决残留场次列表（上次进程未正常退出留下的未结账场次）
- ``GET  /sessions/summary``   场次清单汇总（与列表同一套筛选算全集：场次数、时长、
  消息合计、类型来源分布、按开播日分布；清单页汇总行与日历的取数面）
- ``GET  /sessions/{id}/record``      单场记录（条目 + 机械计数 + 整理报告一份齐）
- ``POST /sessions/batch/set-kind``   批量更正场次类型（逐场执行、逐场给结果）
- ``POST /sessions/batch/delete``     批量删除场次（逐场执行、逐场给结果）
- ``POST /sessions/{id}/resume``   续播待决残留场次（断线续播；已有进行中场次时 409）
- ``POST /sessions/{id}/discard``  收尾待决残留场次（补结束时间为最后活动时刻）
- ``POST /sessions/{id}/close`` 结束指定场次（须为当前进行中场次）
- ``PATCH /sessions/{id}``     更新场次资料（标题与备注各改各的；空串=清除该字段）
- ``PATCH /sessions/{id}/kind`` 更正已结束场次的类型（正式 / 彩排；进行中的场次 409）
- ``DELETE /sessions/{id}``    删除场次（级联清除明细）
- ``GET  /sessions/{id}/timeline``          单场时间线回看（明细行 + 事件侧）
- ``GET  /sessions/{id}/search``            单场内容检索（整场：明细行 + 事件侧按关键词命中）
- ``GET  /sessions/{id}/rundown-execution``  单场流程单执行回看（实际 vs 预计）

场次归属由 ``LiveSessionManager`` 负责（唯一事实源）；本层只做参数校验与
结果序列化，不含场次语义。无显式场次期间消息不落库，因此列表只含历史
显式场次。开启请求带 ``component_plan`` 时，组件意图对齐委托
``component_runtime.apply_component_plan``（实例层逐项启停 + enabled 名单
经 ``config_adapter.sync_enabled_lists`` 收尾写盘），逐项结果随响应回传。
"""

import asyncio
from typing import TYPE_CHECKING, Annotated, Any, List, Optional, Set

from fastapi import APIRouter, Depends, HTTPException, Query

from src.modules.dashboard.api.common import resolve_streamer_agent
from src.modules.dashboard.dependencies import get_dashboard_server, server_component
from src.modules.dashboard.schemas.session import (
    ComponentPlanItem,
    ComponentPlanReport,
    MaintenanceToggleRequest,
    PreliveExtendRequest,
    PreliveGoLiveResponse,
    PreliveSetRemainingRequest,
    PreliveStartRequest,
    PreliveStartResponse,
    PreliveStateResponse,
    RundownPlannedSegment,
    SessionActionResponse,
    SessionBatchDeleteRequest,
    SessionBatchOpResponse,
    SessionBatchOpResult,
    SessionBatchSetKindRequest,
    SessionDailyBucket,
    SessionItem,
    SessionKindRequest,
    SessionListResponse,
    SessionOpenRequest,
    SessionOpenResponse,
    SessionOverviewRegenerateResponse,
    SessionRecordResponse,
    SessionResidualResponse,
    SessionRundownExecutionResponse,
    SessionSearchResponse,
    SessionSummaryResponse,
    SessionTimelineResponse,
    SessionUpdateRequest,
)
from src.modules.dashboard.services.component_runtime import (
    ComponentRuntimeContext,
    apply_component_plan,
)
from src.modules.dashboard.services.config_adapter import sync_enabled_lists
from src.modules.dashboard.services.event_query import events_dir_of
from src.modules.dashboard.services.session_details import list_session_details, search_session_details
from src.modules.dashboard.services.session_events import SessionEventReader, record_matches_keyword
from src.modules.dashboard.services.session_manager import (
    SessionQuery,
    SessionReadModel,
    build_session_item,
    parse_settle_report,
)
from src.modules.dashboard.services.session_counts import attach_active_feed_counts, record_counts
from src.modules.dashboard.services.session_rundown import build_rundown_execution
from src.modules.dashboard.services.session_timeline import build_timeline_items
from src.modules.dashboard.utils.component_helper import config_dir
from src.modules.logging import get_logger
from src.modules.session.prelive import PreliveError
from src.modules.types.session_kind import SESSION_KIND_LIVE, SessionKind
from src.modules.types.session_state import MAX_SETTLE_ATTEMPTS, SessionState, parse_session_state_filter
from src.modules.utils.time_utils import now_ms as server_now_ms
from src.modules.storage.models.sessions import LiveSession, LiveSessionListItem

if TYPE_CHECKING:
    from src.modules.session.manager import LiveSessionManager
    from src.modules.session.prelive import PreliveCoordinator
    from src.modules.dashboard.server import DashboardServer

router = APIRouter()
logger = get_logger("SessionsAPI")

# 类型别名，用于依赖注入
ServerDep = Annotated["DashboardServer", Depends(get_dashboard_server)]


# 组件访问声明：场次管理器未装配（极简启动/测试）时统一 503
SessionManagerDep = Annotated[
    "LiveSessionManager", Depends(server_component("session_manager", missing_detail="LiveSessionManager 未装配"))
]

# 候场/维护协调器：未装配（极简启动/测试）时相关端点 503
PreliveDep = Annotated[
    "PreliveCoordinator", Depends(server_component("prelive_manager", missing_detail="PreliveCoordinator 未装配"))
]


async def _fetch_session_row(server: "DashboardServer", session_id: int) -> LiveSession:
    """直查 live_sessions 行；场次行仓储未装配 503，行不存在 404。"""
    session_repo = server.session_repo
    if session_repo is None:
        raise HTTPException(status_code=503, detail="SessionRepo 未装配")
    row = await session_repo.get_live_session(live_session_id=session_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"场次不存在: {session_id}")
    return row


async def _planned_segments_of(server: "DashboardServer", session_id: int) -> List[RundownPlannedSegment]:
    """该场次的计划环节全量（含尚未到达的）——取实例快照。

    实例快照是一场直播一份的环节全量，模板后来被改写也不回溯影响该场口径；
    仓储未装配或该场没有实例行时返回空列表（不影响执行视图本身）。
    """
    repo = server.rundown_instance_repo
    if repo is None:
        return []
    instance = await repo.get_by_session(session_id)
    if instance is None:
        return []
    return [
        RundownPlannedSegment(
            seq=seg.seq,
            seg_id=seg.seg_id,
            title=seg.title,
            task_description=seg.task_description,
            expected_ms=seg.expected_ms,
            min_duration_ms=seg.min_duration_ms,
            notes=seg.notes,
            mode=seg.mode,
            beats=list(seg.beats),
        )
        for seg in instance.segments
    ]


def _read_model(server: "DashboardServer", manager: "LiveSessionManager") -> SessionReadModel:
    """场次读取模型：行仓储 + 进行中归属（管理器是场次归属的唯一事实源）。"""
    session_repo = server.session_repo
    if session_repo is None:
        raise HTTPException(status_code=503, detail="SessionRepo 未装配")
    return SessionReadModel(session_repo, lambda: manager.active_pk)


def _parse_state_filter(state: Optional[str]) -> Optional[Set[SessionState]]:
    """``state`` 查询参数解析成状态集合；未知取值 400。"""
    try:
        return parse_session_state_filter(state)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# 来源筛选白名单（防脏值进 SQL 语义层）
_SESSION_SOURCE_FILTERS = frozenset({"manual", "replay", "generate", "legacy"})


def _ensure_session_filters(source: Optional[str]) -> None:
    """来源筛选取值校验（列表与汇总两个端点共用同一份白名单）。"""
    if source is not None and source != "" and source not in _SESSION_SOURCE_FILTERS:
        raise HTTPException(status_code=400, detail=f"非法来源筛选: {source}")


@router.get("", response_model=SessionListResponse)
async def list_sessions(
    server: ServerDep,
    manager: SessionManagerDep,  # noqa: B008
    limit: Annotated[int, Query(ge=1, le=200, description="最多返回条数")] = 50,
    offset: Annotated[int, Query(ge=0, description="跳过前多少场（分页用）")] = 0,
    source: Annotated[Optional[str], Query(description="来源筛选：manual / replay / generate / legacy")] = None,
    kind: Annotated[Optional[SessionKind], Query(description="类型筛选：live=正式 / rehearsal=彩排")] = None,
    q: Annotated[Optional[str], Query(description="关键字筛选：标题 / 概览 / 备注任一包含即命中")] = None,
    started_after_ms: Annotated[Optional[int], Query(description="开播时刻下界（含，Unix 毫秒）")] = None,
    started_before_ms: Annotated[Optional[int], Query(description="开播时刻上界（含，Unix 毫秒）")] = None,
    state: Annotated[
        Optional[str],
        Query(
            description=(
                "状态筛选：active / residual / rehearsal / settling / retries_exhausted /"
                " settled / migration_marked / reviewed，或 needs_attention（重试用尽 ∪ 残留未结账）"
            )
        ),
    ] = None,
) -> SessionListResponse:
    """列出直播场次（按开始时间倒序，附消息数），支持来源、类型、关键字、开播区间与状态筛选。"""
    _ensure_session_filters(source)
    state_set = _parse_state_filter(state)
    query = SessionQuery(
        q=q,
        kind=kind,
        source=source or None,
        started_after_ms=started_after_ms,
        started_before_ms=started_before_ms,
        state=state_set,
        limit=limit,
        offset=offset,
    )
    page = await _read_model(server, manager).list_page(query)
    active_pk = manager.active_pk
    # 计分板本场累计三计数只对进行中场次条目回填（历史条目该三字段为 null）
    await attach_active_feed_counts(server, page.items, active_pk)
    return SessionListResponse(
        items=page.items,
        active_session_id=active_pk,
        wrapup_active_session_id=manager.wrapup_active_pk,
        total=page.total,
        max_settle_attempts=MAX_SETTLE_ATTEMPTS,
    )


def _ensure_tts_assembled(server: "DashboardServer") -> None:
    """开播前 TTS 装配校验：配置已启用但引擎未装配 → 409 拦下。

    TTS 开关属 infra 段（进程启动时装配引擎，不走组件对齐），开播引导里
    新打开开关后引擎仍在缺席态——此时开播"以为开了声其实没声"，必须重启
    进程后才放行。
    """
    svc = server.config_service
    if svc is None:
        return  # 极简启动无配置服务，TTS 语义缺席，不拦
    # 读拍平视图（get_section）而非 get_file_section：后者走 _file_sections
    # 缓存（仅 initialize 时填充，热更新后不刷新），守卫会把刚关掉的开关
    # 当成还开着；get_section 读的 _main_config 在每次写盘后随 reload 刷新。
    tts_cfg = svc.get_section("tts", {})
    if isinstance(tts_cfg, dict) and bool(tts_cfg.get("enabled", True)) and server.tts_engine is None:
        raise HTTPException(
            status_code=409,
            detail="TTS 已在配置中启用，但语音引擎未装配（TTS 开关属基础设施段，需重启进程才生效）；请重启后再开播",
        )


@router.post("/open", response_model=SessionOpenResponse)
async def open_session(
    request: SessionOpenRequest,
    server: ServerDep,
    manager: SessionManagerDep,  # noqa: B008
) -> SessionOpenResponse:
    """开启新直播场次（已有场次进行中时先自动结束）。

    请求必须声明场次类型（正式 / 彩排）：主播记忆按类型分两条线，对外同步
    只认正式场。
    请求带 ``component_plan`` 时，场次开启后把组件运行态与配置态对齐到该
    期望运行全集（开播引导弹窗的意图应用）；对齐失败不回滚场次，逐项
    结果随响应 ``plan_report`` 回传。
    开场前做 TTS 装配校验（``_ensure_tts_assembled``）：配置启用而引擎缺席
    的场次开出来就是无声直播，直接 409。
    """
    _ensure_tts_assembled(server)
    pk = await manager.open_session(
        kind=request.kind,
        title=request.title,
        room_id=request.room_id,
        platform=request.platform,
        source="manual",
    )
    plan_report: Optional[ComponentPlanReport] = await _apply_plan(server, request.component_plan)
    return SessionOpenResponse(live_session_id=pk, plan_report=plan_report)


def _default_room_id(server: "DashboardServer", manager: "LiveSessionManager") -> str:
    """默认直播间房号：B 站弹幕采集器配置优先，其次回落场次管理器装配默认房号。"""
    svc = server.config_service
    if svc is not None:
        try:
            for name in ("bili_danmaku", "bili_danmaku_official", "bili_danmaku_laplace"):
                section = svc.get_section(name, {})
                if isinstance(section, dict):
                    room = str(section.get("room_id") or "").strip()
                    if room:
                        return room
        except Exception:  # noqa: BLE001 - 配置读不到就继续回落
            logger.warning("读取采集器房间号配置失败，回落管理器默认房号", exc=True)
    return str(getattr(manager, "room_id", "") or "").strip()


def _default_stream_url(server: "DashboardServer", manager: Optional["LiveSessionManager"] = None) -> str:
    """默认直播间地址：配置 [prelive].stream_url 优先，否则按 B 站采集器房间号拼接。"""
    svc = server.config_service
    if svc is not None:
        try:
            prelive_cfg = svc.get_section("prelive", {})
            configured = (
                str((prelive_cfg or {}).get("stream_url") or "").strip() if isinstance(prelive_cfg, dict) else ""
            )
            if configured:
                return configured
        except Exception:  # noqa: BLE001 - 配置读不到就按无链接降级
            logger.warning("读取直播间地址配置失败，按无链接降级", exc=True)
            return ""
    if manager is not None:
        room = _default_room_id(server, manager)
        if room:
            return f"https://live.bilibili.com/{room}"
    elif svc is not None:
        try:
            for name in ("bili_danmaku", "bili_danmaku_official", "bili_danmaku_laplace"):
                section = svc.get_section(name, {})
                if isinstance(section, dict):
                    room = str(section.get("room_id") or "").strip()
                    if room:
                        return f"https://live.bilibili.com/{room}"
        except Exception:  # noqa: BLE001
            logger.warning("读取采集器房间号配置失败，按无链接降级", exc=True)
    return ""


async def _apply_plan(server: "DashboardServer", plan: Optional[List[Any]]) -> Optional[ComponentPlanReport]:
    """把组件期望运行全集对齐到当前运行态（与直接开播同一条装配逻辑）。"""
    if plan is None:
        return None
    service_report = await apply_component_plan(
        ComponentRuntimeContext.from_server(server),
        server.config_service,
        config_dir(server),
        [(ref.group, ref.name) for ref in plan],
        sync_enabled=sync_enabled_lists,
    )
    return ComponentPlanReport(
        items=[
            ComponentPlanItem(
                group=item.group,
                name=item.name,
                action=item.action,
                result=item.result,
                detail=item.detail,
            )
            for item in service_report.items
        ],
        config_error=service_report.config_error,
    )


@router.get("/prelive", response_model=PreliveStateResponse)
async def get_prelive_state(prelive: PreliveDep) -> PreliveStateResponse:  # noqa: B008
    """当前候场/维护状态（控制台状态条与倒计时小部件轮询）。"""
    return PreliveStateResponse(**prelive.status())


@router.post("/prelive/start", response_model=PreliveStartResponse)
async def start_prelive(
    request: PreliveStartRequest,
    server: ServerDep,
    manager: SessionManagerDep,  # noqa: B008
    prelive: PreliveDep,  # noqa: B008
) -> PreliveStartResponse:
    """进入开播前候场：校验前置、先置归属阻断再对齐组件、切倒计时场景并启动倒计时。"""
    _ensure_tts_assembled(server)
    if manager.active_pk is not None:
        raise HTTPException(
            status_code=409,
            detail=f"已有进行中场次 {manager.active_pk}，先结束后再进入候场",
        )
    validate = getattr(prelive, "validate_start", None)
    if callable(validate):
        try:
            validate(kind=request.kind, duration_ms=request.duration_ms)
        except PreliveError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    # 先置位归属阻断再启动弹幕采集器，堵住组件刚启动到 prelive.start 之间早到弹幕写进上一场的窗口
    pre_blocked = False
    if not getattr(manager, "prelive_active", False) and hasattr(manager, "set_prelive_active"):
        manager.set_prelive_active(True)
        pre_blocked = True

    try:
        plan_report = await _apply_plan(server, request.component_plan)
        room_id = (request.room_id or "").strip() or _default_room_id(server, manager)
        stream_url = (request.stream_url or "").strip() or _default_stream_url(server, manager)
        platform = (request.platform or "").strip() or manager.platform
        status = await prelive.start(
            kind=request.kind,
            title=request.title or "",
            stream_url=stream_url,
            platform=platform,
            room_id=room_id,
            duration_ms=request.duration_ms,
        )
    except PreliveError as exc:
        if pre_blocked:
            manager.set_prelive_active(False)
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception:
        if pre_blocked:
            manager.set_prelive_active(False)
        raise
    return PreliveStartResponse(**status, plan_report=plan_report)


@router.post("/prelive/extend", response_model=PreliveStateResponse)
async def extend_prelive(request: PreliveExtendRequest, prelive: PreliveDep) -> PreliveStateResponse:  # noqa: B008
    """延长或缩短候场倒计时（维护中调整的是暂停的剩余时长）。"""
    try:
        status = await prelive.extend(request.delta_ms)
    except PreliveError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return PreliveStateResponse(**status)


@router.post("/prelive/set-remaining", response_model=PreliveStateResponse)
async def set_prelive_remaining(
    request: PreliveSetRemainingRequest,
    prelive: PreliveDep,  # noqa: B008
) -> PreliveStateResponse:
    """直接改写剩余倒计时；设为 0 等价于立即开播。"""
    try:
        status = await prelive.set_remaining(request.duration_ms)
    except PreliveError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return PreliveStateResponse(**status)


@router.post("/prelive/go-live", response_model=PreliveGoLiveResponse)
async def prelive_go_live(prelive: PreliveDep) -> PreliveGoLiveResponse:  # noqa: B008
    """候场立即转正式开播。"""
    try:
        pk = await prelive.go_live_now()
    except PreliveError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return PreliveGoLiveResponse(live_session_id=pk, detail="候场结束，已正式开播")


@router.post("/prelive/cancel", response_model=PreliveStateResponse)
async def cancel_prelive(prelive: PreliveDep) -> PreliveStateResponse:  # noqa: B008
    """取消候场：作废 MaiGO 预签出，不建场次。"""
    return PreliveStateResponse(**await prelive.cancel())


@router.post("/maintenance", response_model=SessionActionResponse)
async def toggle_maintenance(
    request: MaintenanceToggleRequest,
    prelive: PreliveDep,  # noqa: B008
) -> SessionActionResponse:
    """进入/结束临时维护：候场中暂停倒计时，直播中暂停主播决策并切维护场景。"""
    try:
        await (prelive.enter_maintenance() if request.on else prelive.exit_maintenance())
    except PreliveError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return SessionActionResponse(success=True, detail="已进入维护" if request.on else "已结束维护")


@router.post("/wrapup", response_model=SessionActionResponse)
async def start_wrapup(
    manager: SessionManagerDep,  # noqa: B008
) -> SessionActionResponse:
    """进入准备下播：本场交给主播自行收尾，她自己收好后结束场次。

    重复进入幂等成功（不重发事件）；无进行中场次时 ``success=false``。
    迟迟不收完时由运营手动调既有结束接口收场。
    """
    ok, detail = await manager.start_wrapup()
    return SessionActionResponse(success=ok, detail=detail)


@router.post("/wrapup/cancel", response_model=SessionActionResponse)
async def cancel_wrapup(
    manager: SessionManagerDep,  # noqa: B008
) -> SessionActionResponse:
    """取消准备下播：恢复正常直播。

    重复取消幂等成功（不重发事件）；无进行中场次时 ``success=false``。
    """
    ok, detail = await manager.cancel_wrapup()
    return SessionActionResponse(success=ok, detail=detail)


@router.get("/residual", response_model=SessionResidualResponse)
async def list_residual_sessions(
    server: ServerDep,
    manager: SessionManagerDep,  # noqa: B008
) -> SessionResidualResponse:
    """待决残留场次列表：上次进程未正常退出留下的未结账场次，等用户续播或收尾。

    行详情（标题/开始时刻/消息数）随条目回传，供续播弹窗展示"要接回的是哪一场"。
    """
    session_repo = server.session_repo
    if session_repo is None:
        raise HTTPException(status_code=503, detail="SessionRepo 未装配")
    chat_repo = server.chat_repo
    items: List[SessionItem] = []
    for pk in manager.pending_residual_pks:
        row = await session_repo.get_live_session(live_session_id=pk)
        if row is None:
            # 行已被并发删除：待决标记在删除路径同步移除，这里跳过防脏
            continue
        details = await chat_repo.count_session_details(live_session_id=pk) if chat_repo is not None else 0
        # 单行查询没有列表读模型那条消息数聚合列，转成读模型行时补上
        list_row = LiveSessionListItem(**row.model_dump(), message_count=details)
        items.append(build_session_item(list_row, None))
    return SessionResidualResponse(items=items)


@router.get("/summary", response_model=SessionSummaryResponse)
async def summarize_sessions(
    server: ServerDep,
    manager: SessionManagerDep,  # noqa: B008
    source: Annotated[Optional[str], Query(description="来源筛选：manual / replay / generate / legacy")] = None,
    kind: Annotated[Optional[SessionKind], Query(description="类型筛选：live=正式 / rehearsal=彩排")] = None,
    q: Annotated[Optional[str], Query(description="关键字筛选：标题 / 概览 / 备注任一包含即命中")] = None,
    started_after_ms: Annotated[Optional[int], Query(description="开播时刻下界（含，Unix 毫秒）")] = None,
    started_before_ms: Annotated[Optional[int], Query(description="开播时刻上界（含，Unix 毫秒）")] = None,
    state: Annotated[
        Optional[str],
        Query(
            description=(
                "状态筛选：active / residual / rehearsal / settling / retries_exhausted /"
                " settled / migration_marked / reviewed，或 needs_attention（重试用尽 ∪ 残留未结账）"
            )
        ),
    ] = None,
    now_ms: Annotated[
        Optional[int], Query(description="进行中场次计时的当前时刻（Unix 毫秒）；缺省用服务器当前时刻")
    ] = None,
) -> SessionSummaryResponse:
    """场次清单汇总：与列表同一套筛选条件算筛选全集（不随分页）。

    清单页的汇总行与场次日历由此取数；进行中场次的时长按 ``now_ms`` 截算，
    前端把请求时刻带过来以对齐"已播"口径。
    """
    _ensure_session_filters(source)
    query = SessionQuery(
        q=q,
        kind=kind,
        source=source or None,
        started_after_ms=started_after_ms,
        started_before_ms=started_before_ms,
        state=_parse_state_filter(state),
    )
    ledger = await _read_model(server, manager).summarize(
        query, now_ms=now_ms if now_ms is not None else server_now_ms()
    )
    stats = ledger.stats
    return SessionSummaryResponse(
        total=stats.total,
        total_duration_ms=stats.total_duration_ms,
        average_duration_ms=ledger.average_duration_ms,
        longest_duration_ms=stats.longest_duration_ms,
        message_total=stats.message_total,
        kind_counts=stats.kind_counts,
        source_counts=stats.source_counts,
        daily=[SessionDailyBucket(date=day.date, count=day.count, duration_ms=day.duration_ms) for day in stats.daily],
    )


@router.post("/{session_id}/resume", response_model=SessionActionResponse)
async def resume_session(
    session_id: int,
    server: ServerDep,
    manager: SessionManagerDep,  # noqa: B008
) -> SessionActionResponse:
    """续播待决残留场次（断线续播）：接回为进行中场次并广播 live.started(resumed=True)。"""
    if session_id not in manager.pending_residual_pks:
        raise HTTPException(status_code=404, detail=f"场次 {session_id} 不是待决残留场次")
    if manager.active_pk is not None:
        raise HTTPException(
            status_code=409,
            detail=f"已有进行中场次 {manager.active_pk}，先结束它才能续播残留场次 {session_id}",
        )
    resumed = await manager.resume_session(session_id)
    if not resumed:
        raise HTTPException(status_code=409, detail=f"场次 {session_id} 续播失败（行已被删除或收口）")
    return SessionActionResponse(success=True, detail="场次已续播，直播从中断处继续")


@router.post("/{session_id}/discard", response_model=SessionActionResponse)
async def discard_residual_session(
    session_id: int,
    server: ServerDep,
    manager: SessionManagerDep,  # noqa: B008
) -> SessionActionResponse:
    """收尾待决残留场次：补结束时间为最后活动时刻（等价于旧版启动自动收口）。"""
    discarded = await manager.discard_residual(session_id)
    if not discarded:
        raise HTTPException(status_code=404, detail=f"场次 {session_id} 不是待决残留场次")
    return SessionActionResponse(success=True, detail="残留场次已收尾")


@router.post("/{session_id}/close", response_model=SessionActionResponse)
async def close_session(
    session_id: int,
    server: ServerDep,
    manager: SessionManagerDep,  # noqa: B008
) -> SessionActionResponse:
    """结束当前进行中的场次（指定 id 必须与进行中场次一致）。"""
    if manager.active_pk is None:
        return SessionActionResponse(success=False, detail="无进行中的显式场次")
    if manager.active_pk != session_id:
        raise HTTPException(
            status_code=409,
            detail=f"指定场次 {session_id} 不是当前进行中场次（当前：{manager.active_pk}）",
        )
    closed = await manager.close_session(reason="API 手动结束")
    return SessionActionResponse(success=closed, detail="场次已结束" if closed else "结束失败")


@router.patch("/{session_id}", response_model=SessionActionResponse)
async def update_session(
    session_id: int,
    request: SessionUpdateRequest,
    server: ServerDep,
    manager: SessionManagerDep,  # noqa: B008
) -> SessionActionResponse:
    """改场次资料（标题与备注各改各的；进行中/历史场次均可）。

    请求里带了哪个字段就改哪个：``title`` 空串规范化为 None=清除标题，
    ``notes`` 空串规范化为 None=清除备注；两个都没带即 400。
    """
    fields_set = request.model_fields_set
    if not fields_set:
        raise HTTPException(status_code=400, detail="没有要修改的内容")
    changed: List[str] = []
    if "title" in fields_set:
        title = (request.title or "").strip() or None
        if not await manager.rename_session(session_id, title):
            raise HTTPException(status_code=404, detail=f"场次不存在: {session_id}")
        changed.append("场次已重命名" if title else "场次标题已清除")
    if "notes" in fields_set:
        notes = (request.notes or "").strip() or None
        if not await manager.set_session_notes(session_id, notes):
            raise HTTPException(status_code=404, detail=f"场次不存在: {session_id}")
        changed.append("场次备注已更新" if notes else "场次备注已清除")
    return SessionActionResponse(success=True, detail="；".join(changed))


@router.post("/{session_id}/overview", response_model=SessionOverviewRegenerateResponse)
async def regenerate_session_overview(
    session_id: int,
    server: ServerDep,
    manager: SessionManagerDep,  # noqa: B008
) -> SessionOverviewRegenerateResponse:
    """手动触发重新生成这一场的概览与标题（与下播收尾链同一条生成路径，覆盖旧值）。

    进行中场次不允许（这一场的素材还没长全）；同步长请求——内部是一次概览模型
    调用加一次标题模型调用，典型十几秒到一分钟。
    """
    await _fetch_session_row(server, session_id)  # 场次不存在 404
    if manager.active_pk == session_id:
        raise HTTPException(status_code=409, detail="这场正在直播中，等下播收尾时自动生成")
    agent = resolve_streamer_agent(server)
    regenerate = getattr(agent, "regenerate_session_overview", None) if agent is not None else None
    if not callable(regenerate):
        raise HTTPException(status_code=503, detail="主播代理未运行，无法生成概览")
    try:
        written = await regenerate(live_session_id=session_id)
    except Exception as exc:  # noqa: BLE001 - 生成失败原因原样回给操作者
        raise HTTPException(status_code=502, detail=f"概览生成失败: {exc}") from exc
    if not written:
        raise HTTPException(status_code=409, detail="这场没有留下可概括的记录（话题摘要、游戏事件与委派记录均为空）")
    fresh = await server.session_repo.get_live_session(live_session_id=session_id)
    if fresh is None:
        raise HTTPException(status_code=404, detail=f"场次不存在: {session_id}")
    return SessionOverviewRegenerateResponse(overview=str(fresh.overview or ""), title=fresh.title)


@router.patch("/{session_id}/kind", response_model=SessionActionResponse)
async def set_session_kind(
    session_id: int,
    request: SessionKindRequest,
    server: ServerDep,
    manager: SessionManagerDep,  # noqa: B008
) -> SessionActionResponse:
    """更正已结束场次的类型（存量回填判错时人手改）。

    进行中的场次 409：开播时主播已按类型读了上场回顾、对外同步也已按类型
    决定推不推，中途改会让一场前后分到两条记忆线。目标类型与当前类型相同
    时不动任何数据（尤其不触发账本联动），按成功返回并说明"本来就是"。
    """
    await _fetch_session_row(server, session_id)
    if manager.active_pk == session_id:
        raise HTTPException(status_code=409, detail="进行中的场次不能改类型，下播后再改")
    outcome = await manager.set_session_kind(session_id, request.kind)
    label = "正式" if request.kind == SESSION_KIND_LIVE else "彩排"
    if outcome == "unchanged":
        return SessionActionResponse(success=True, detail=f"类型本来就是{label}")
    if outcome == "blocked":
        raise HTTPException(status_code=409, detail=f"场次 {session_id} 尚未结束，不能改类型")
    return SessionActionResponse(success=True, detail=f"场次已改为{label}")


@router.post("/batch/set-kind", response_model=SessionBatchOpResponse)
async def batch_set_session_kind(
    request: SessionBatchSetKindRequest,
    server: ServerDep,
    manager: SessionManagerDep,  # noqa: B008
) -> SessionBatchOpResponse:
    """批量更正场次类型：逐场执行、逐场给结果，一场失败不影响其它场。

    目标类型与当前类型相同（unchanged）时不动任何数据，尤其不触发账本
    联动；进行中或不存在的场次该场记 failed。
    """
    label = "正式" if request.kind == SESSION_KIND_LIVE else "彩排"
    results: List[SessionBatchOpResult] = []
    for session_id in request.ids:
        try:
            await _fetch_session_row(server, session_id)
            if manager.active_pk == session_id:
                results.append(
                    SessionBatchOpResult(
                        live_session_id=session_id, outcome="failed", detail="进行中的场次不能改类型，下播后再改"
                    )
                )
                continue
            outcome = await manager.set_session_kind(session_id, request.kind)
            if outcome == "changed":
                results.append(
                    SessionBatchOpResult(live_session_id=session_id, outcome="changed", detail=f"场次已改为{label}")
                )
            elif outcome == "unchanged":
                results.append(
                    SessionBatchOpResult(live_session_id=session_id, outcome="unchanged", detail=f"类型本来就是{label}")
                )
            else:
                results.append(
                    SessionBatchOpResult(
                        live_session_id=session_id, outcome="failed", detail=f"场次 {session_id} 尚未结束，不能改类型"
                    )
                )
        except HTTPException as exc:
            logger.warning(f"批量改类型第 {session_id} 场失败: {exc.detail}")
            results.append(SessionBatchOpResult(live_session_id=session_id, outcome="failed", detail=str(exc.detail)))
        except Exception as exc:  # noqa: BLE001 - 单场失败不停批，原因随该场回执回传
            logger.exception(f"批量改类型场次 {session_id} 失败")
            results.append(
                SessionBatchOpResult(live_session_id=session_id, outcome="failed", detail=f"改类型失败: {exc}")
            )
    return SessionBatchOpResponse(results=results)


@router.post("/batch/delete", response_model=SessionBatchOpResponse)
async def batch_delete_sessions(
    request: SessionBatchDeleteRequest,
    server: ServerDep,
    manager: SessionManagerDep,  # noqa: B008
) -> SessionBatchOpResponse:
    """批量删除场次：逐场执行、逐场给结果（与单个删除同一条路径，级联清明细）。"""
    results: List[SessionBatchOpResult] = []
    for session_id in request.ids:
        try:
            deleted = await manager.delete_session(session_id)
        except Exception as exc:  # noqa: BLE001 - 单场失败不停批，原因随该场回执回传
            logger.exception(f"批量删除场次 {session_id} 失败")
            results.append(
                SessionBatchOpResult(live_session_id=session_id, outcome="failed", detail=f"删除失败: {exc}")
            )
            continue
        if deleted:
            results.append(
                SessionBatchOpResult(
                    live_session_id=session_id, outcome="changed", detail=f"场次 {session_id} 已删除（明细级联清除）"
                )
            )
        else:
            results.append(
                SessionBatchOpResult(live_session_id=session_id, outcome="failed", detail=f"场次不存在: {session_id}")
            )
    return SessionBatchOpResponse(results=results)


@router.get("/{session_id}/record", response_model=SessionRecordResponse)
async def session_record(
    session_id: int,
    server: ServerDep,
    manager: SessionManagerDep,  # noqa: B008
) -> SessionRecordResponse:
    """单场记录：场次条目（含状态）、机械计数与整理报告一份齐。

    计数口径与复盘聚合一致：弹幕/礼物/SC 与金额复用同一仓储聚合（金额按
    币种折算，全部不可折算或没有礼物时 null）；发言条数按场内主播台词行数；
    档案行、承诺、切片段、LLM 用量按各自仓储读取。档案 / 承诺 / LLM / 切片
    仓储未装配（极简启动）时对应计数给 0，不阻断条目本身。
    """
    row = await _fetch_session_row(server, session_id)
    list_row = await _with_message_count(server, row)
    item = build_session_item(list_row, manager.active_pk)
    report = parse_settle_report(row.settle_report)
    return SessionRecordResponse(
        item=item,
        max_settle_attempts=MAX_SETTLE_ATTEMPTS,
        counts=await record_counts(server, session_id, row),
        settle_report=report,
    )


async def _with_message_count(server: "DashboardServer", row: LiveSession) -> LiveSessionListItem:
    """补上单行的消息数聚合列（列表读模型行才有这一列，单行查询要自己补）。"""
    chat_repo = server.chat_repo
    details = await chat_repo.count_session_details(live_session_id=row.id) if chat_repo is not None else 0
    return LiveSessionListItem(**row.model_dump(), message_count=details)


@router.get("/{session_id}/timeline", response_model=SessionTimelineResponse)
async def session_timeline(
    session_id: int,
    server: ServerDep,
    manager: SessionManagerDep,  # noqa: B008
    limit: Annotated[int, Query(ge=1, le=2000, description="最多返回条数")] = 500,
    before_timestamp_ms: Annotated[
        Optional[int], Query(description="游标：只返回严格早于该时刻的条目（加载更早一页）")
    ] = None,
    after_timestamp_ms: Annotated[
        Optional[int],
        Query(description="下界：只返回严格晚于该时刻的条目（范围查询，选段补窗用）"),
    ] = None,
) -> SessionTimelineResponse:
    """单场时间线回看：明细行（消息/发言/礼物/SC）+ 事件侧按时间合并。

    事件侧事实源为诊断事件流文件（logs/events，覆盖重启前完整场次）∪ 内存
    环形缓冲，白名单与实时 WS 卡面对齐（工具/决策/裁决/阶段/游戏/递话/响应）。
    游标 ``before_timestamp_ms`` 供"加载更早"翻页；``after_timestamp_ms``
    与之组成时间范围；``has_more`` 指示范围内/外还有更多条目；诊断天目录被
    清理时 ``events_pruned`` 如实回报，事件侧相应降级。条目装配见
    ``services.session_timeline``，事件收集见 ``services.session_events``。
    """
    row = await _fetch_session_row(server, session_id)

    chat_repo = server.chat_repo
    if chat_repo is None:
        raise HTTPException(status_code=503, detail="ChatRepo 未装配")
    detail_rows = await list_session_details(
        chat_repo,
        session_id,
        limit=limit,
        before_timestamp_ms=before_timestamp_ms,
        after_timestamp_ms=after_timestamp_ms,
    )
    reader = SessionEventReader(
        event_history=server.event_history,
        events_dir=events_dir_of(server),
    )
    # 文件扫描是同步 IO，放线程池避免阻塞事件循环（回看是低频操作，无缓存）
    window = await asyncio.to_thread(
        reader.collect,
        live_session_id=session_id,
        started_at_ms=int(row.started_at_ms),
        ended_at_ms=row.ended_at_ms,
        before_timestamp_ms=before_timestamp_ms,
        after_timestamp_ms=after_timestamp_ms,
    )
    items, has_more = build_timeline_items(
        detail_rows,
        window.records,
        limit,
        before_timestamp_ms=before_timestamp_ms,
        after_timestamp_ms=after_timestamp_ms,
    )
    return SessionTimelineResponse(
        live_session_id=session_id,
        items=items,
        has_more=has_more,
        events_pruned=window.days_pruned,
    )


@router.get("/{session_id}/search", response_model=SessionSearchResponse)
async def session_search(
    session_id: int,
    server: ServerDep,
    manager: SessionManagerDep,  # noqa: B008
    q: Annotated[str, Query(min_length=1, max_length=200, description="关键词")],
    limit: Annotated[int, Query(ge=1, le=500, description="最多返回条数")] = 200,
) -> SessionSearchResponse:
    """单场内容检索：整场范围内按关键词找内容。

    检索范围不限当前加载窗口：明细行（弹幕 / 发言 / 上舰 / SC / 礼物）走
    SQLite 的包含匹配，事件侧收齐本场事件（诊断文件 ∪ 内存环形缓冲）后按
    事件名、摘要与载荷内容匹配——工具调用的入参与结果因此可被搜到。

    事件侧收集是整场扫描，成本与回看时间线端点同量级（每次检索一次）；
    诊断天目录被清理时事件侧降级，``events_pruned`` 如实回报。
    """
    keyword = q.strip()
    if not keyword:
        raise HTTPException(status_code=422, detail="关键词不能为空")
    row = await _fetch_session_row(server, session_id)

    chat_repo = server.chat_repo
    if chat_repo is None:
        raise HTTPException(status_code=503, detail="ChatRepo 未装配")
    detail_rows = await search_session_details(chat_repo, session_id, keyword=keyword, limit=limit)
    reader = SessionEventReader(
        event_history=server.event_history,
        events_dir=events_dir_of(server),
    )
    # 文件扫描是同步 IO，放线程池避免阻塞事件循环（检索是低频操作，无缓存）
    window = await asyncio.to_thread(
        reader.collect,
        live_session_id=session_id,
        started_at_ms=int(row.started_at_ms),
        ended_at_ms=row.ended_at_ms,
    )
    matched = [record for record in window.records if record_matches_keyword(record, keyword)]
    items, has_more = build_timeline_items(detail_rows, matched, limit)
    return SessionSearchResponse(
        live_session_id=session_id,
        items=items,
        has_more=has_more,
        events_pruned=window.days_pruned,
    )


@router.get("/{session_id}/rundown-execution", response_model=SessionRundownExecutionResponse)
async def session_rundown_execution(
    session_id: int,
    server: ServerDep,
    manager: SessionManagerDep,  # noqa: B008
) -> SessionRundownExecutionResponse:
    """单场流程单执行回看：变更事实行重放为"各环节实际停留 vs 预计时长"。

    附上该场实例快照里的计划环节全量（含尚未到达的），执行视图与计划列表
    合起来才是这场直播的完整流程单。
    """
    repo = server.rundown_transition_repo
    if repo is None:
        raise HTTPException(status_code=503, detail="RundownTransitionRepo 未装配")
    row = await _fetch_session_row(server, session_id)
    transitions = await repo.list_by_session(session_id)
    planned = await _planned_segments_of(server, session_id)
    return build_rundown_execution(
        session_id,
        transitions,
        ended_at_ms=row.ended_at_ms,
        planned_segments=planned,
    )


@router.delete("/{session_id}", response_model=SessionActionResponse)
async def delete_session(
    session_id: int,
    server: ServerDep,
    manager: SessionManagerDep,  # noqa: B008
) -> SessionActionResponse:
    """删除场次（级联清除明细数据；进行中场次先自动结束）。"""
    deleted = await manager.delete_session(session_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"场次不存在: {session_id}")
    return SessionActionResponse(success=True, detail=f"场次 {session_id} 已删除（明细级联清除）")


__all__ = ["router"]
