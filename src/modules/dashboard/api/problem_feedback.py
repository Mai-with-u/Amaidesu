"""问题反馈接口：游戏 Agent 遇到问题时自己记下的问题，供管理后台查看与推送处理。

- GET /problem-feedback                  问题反馈列表（新的在前），可按场次、类型与解决状态筛、分页
- GET /problem-feedback/{id}             单条详情（含完整证据列表）
- GET /problem-feedback/{id}/snapshot    这条记录的当场截图（图片字节）
- POST /problem-feedback/{id}/close      标记为已解决（人在页面选关闭原因）
- POST /problem-feedback/{id}/reopen     撤销解决标记
- GET /problem-feedback/{id}/deliveries  这条记录的全部推送结果行（时间正序）
- POST /problem-feedback/{id}/deliveries 手动重发到开发群
- GET /problem-feedback/{id}/issue-draft 生成 GitHub issue 草稿（玩家名已替换）
- POST /problem-feedback/{id}/issue      经本机 gh 命令直接创建 GitHub issue
- POST /problem-feedback/{id}/issue-url  人开完 issue 后贴回地址登记
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Annotated, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from src.agents.minecraft.problem_feedback_issue import build_issue_draft
from src.modules.dashboard.dependencies import database_repo, server_component
from src.modules.dashboard.schemas.problem_feedback import (
    ProblemFeedbackCloseRequest,
    ProblemFeedbackDeliveryListResponse,
    ProblemFeedbackDeliveryResponse,
    ProblemFeedbackDetailResponse,
    ProblemFeedbackIssueCreateRequest,
    ProblemFeedbackIssueDraftResponse,
    ProblemFeedbackIssueUrlRequest,
    ProblemFeedbackListResponse,
    ProblemFeedbackResendRequest,
    ProblemFeedbackSummary,
)
from src.modules.logging import get_logger

if TYPE_CHECKING:
    from src.agents.minecraft.problem_feedback_push import ProblemFeedbackPushService
    from src.modules.storage.models.game_problem_feedback import GameProblemFeedbackRecord
    from src.modules.storage.repos.game_problem_feedback import GameProblemFeedbackRepo
    from src.modules.storage.repos.game_problem_feedback_delivery import GameProblemFeedbackDeliveryRepo
    from src.modules.storage.repos.game_players import GamePlayerRepo

logger = get_logger("ProblemFeedbackApi")

router = APIRouter()

# 组件访问声明：问题反馈仓储未装配（极简启动 / 部分测试）时 503
ProblemFeedbackRepoDep = Annotated[
    "GameProblemFeedbackRepo",
    Depends(database_repo("game_problem_feedback", missing_detail="存储未就绪，问题反馈不可用")),
]

# 推送服务未装配（极简启动 / 部分测试）时 503
PushServiceDep = Annotated[
    "ProblemFeedbackPushService",
    Depends(server_component("problem_feedback_push_service", missing_detail="推送服务未就绪，问题反馈推送不可用")),
]

# 推送结果仓储未装配时 503（deliveries 列表读 game_problem_feedback_delivery 表）
DeliveryRepoDep = Annotated[
    "GameProblemFeedbackDeliveryRepo",
    Depends(database_repo("game_problem_feedback_delivery", missing_detail="存储未就绪，问题反馈不可用")),
]

# 玩家名仓储未装配时 503（issue 草稿需要玩家名清单做名字替换）
GamePlayerRepoDep = Annotated[
    "GamePlayerRepo",
    Depends(database_repo("game_players", missing_detail="存储未就绪，问题反馈不可用")),
]

# 人贴回的 issue 地址只认 github.com 的 https 形态
_ISSUE_URL_PATTERN = re.compile(r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/issues/\d+$")


def _summary(row: "GameProblemFeedbackRecord") -> ProblemFeedbackSummary:
    """记录转摘要行：has_snapshot 按证据里有没有 snapshot 条目判定。"""
    return ProblemFeedbackSummary(
        id=row.id,
        live_session_id=row.live_session_id,
        game=row.game,
        source=row.source,
        kind=row.kind,
        intent=row.intent,
        observed=row.observed,
        save_id=row.save_id,
        save_name=row.save_name,
        has_snapshot=any(item.get("type") == "snapshot" for item in row.evidence),
        created_at_ms=row.created_at_ms,
        status=row.status,
        closed_at_ms=row.closed_at_ms,
        close_reason=row.close_reason,
    )


@router.get("", response_model=ProblemFeedbackListResponse)
async def list_problem_feedback(
    feedback_repo: ProblemFeedbackRepoDep,
    live_session_id: Annotated[Optional[int], Query(description="只看某个场次")] = None,
    kind: Annotated[
        Optional[Literal["blocked", "unexpected"]], Query(description="只看某个类型：blocked / unexpected")
    ] = None,
    status: Annotated[Optional[Literal["open", "closed"]], Query(description="只看某个解决状态：open / closed")] = None,
    limit: Annotated[int, Query(ge=1, le=200, description="本页最多返回多少条")] = 50,
    offset: Annotated[int, Query(ge=0, description="跳过前面多少条")] = 0,
) -> ProblemFeedbackListResponse:
    """问题反馈列表：新的在前，可按场次、类型与解决状态筛，带筛选后的总数。"""
    try:
        rows, total = await feedback_repo.list_feedback(
            live_session_id=live_session_id, kind=kind, status=status, limit=limit, offset=offset
        )
    except Exception:
        logger.exception(f"列出问题反馈失败（场次={live_session_id} 类型={kind} 解决状态={status}）")
        raise HTTPException(status_code=500, detail="读取问题反馈失败") from None
    return ProblemFeedbackListResponse(
        items=[_summary(row) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/{feedback_id}", response_model=ProblemFeedbackDetailResponse)
async def get_problem_feedback(
    feedback_id: int, feedback_repo: ProblemFeedbackRepoDep
) -> ProblemFeedbackDetailResponse:
    """单条问题反馈详情（含完整证据列表）。"""
    try:
        row = await feedback_repo.get_feedback(feedback_id)
    except Exception:
        logger.exception(f"读问题反馈 #{feedback_id} 失败")
        raise HTTPException(status_code=500, detail="读取问题反馈失败") from None
    if row is None:
        raise HTTPException(status_code=404, detail=f"问题反馈不存在: #{feedback_id}")
    return ProblemFeedbackDetailResponse(
        **_summary(row).model_dump(),
        evidence=list(row.evidence),
    )


@router.post("/{feedback_id}/close", response_model=ProblemFeedbackDetailResponse)
async def close_problem_feedback(
    feedback_id: int, request: ProblemFeedbackCloseRequest, feedback_repo: ProblemFeedbackRepoDep
) -> ProblemFeedbackDetailResponse:
    """把这条问题反馈标记为已解决，人在页面选关闭原因；返回更新后的详情。"""
    try:
        row = await feedback_repo.mark_closed(feedback_id, close_reason=request.reason)
    except ValueError as exc:
        # 关闭原因不在三值内：请求本身的问题，带原因返回 422
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except Exception:
        logger.exception(f"问题反馈 #{feedback_id} 标记解决失败")
        raise HTTPException(status_code=500, detail="标记解决失败") from None
    if row is None:
        raise HTTPException(status_code=404, detail=f"问题反馈不存在: #{feedback_id}")
    return ProblemFeedbackDetailResponse(**_summary(row).model_dump(), evidence=list(row.evidence))


@router.post("/{feedback_id}/reopen", response_model=ProblemFeedbackDetailResponse)
async def reopen_problem_feedback(
    feedback_id: int, feedback_repo: ProblemFeedbackRepoDep
) -> ProblemFeedbackDetailResponse:
    """撤销这条问题反馈的解决标记，清掉状态、时刻与原因；返回更新后的详情。"""
    try:
        row = await feedback_repo.reopen(feedback_id)
    except Exception:
        logger.exception(f"问题反馈 #{feedback_id} 撤销解决标记失败")
        raise HTTPException(status_code=500, detail="撤销解决标记失败") from None
    if row is None:
        raise HTTPException(status_code=404, detail=f"问题反馈不存在: #{feedback_id}")
    return ProblemFeedbackDetailResponse(**_summary(row).model_dump(), evidence=list(row.evidence))


@router.get("/{feedback_id}/snapshot")
async def get_problem_feedback_snapshot(feedback_id: int, feedback_repo: ProblemFeedbackRepoDep) -> Response:
    """一条问题反馈的当场截图（图片字节）。"""
    try:
        row = await feedback_repo.get_feedback(feedback_id)
    except Exception:
        logger.exception(f"读问题反馈 #{feedback_id} 失败")
        raise HTTPException(status_code=500, detail="读取问题反馈失败") from None
    if row is None:
        raise HTTPException(status_code=404, detail=f"问题反馈不存在: #{feedback_id}")
    if not any(item.get("type") == "snapshot" for item in row.evidence):
        raise HTTPException(status_code=404, detail="这条问题反馈没有画面")
    try:
        image = await feedback_repo.read_snapshot(row)
    except Exception:
        logger.exception(f"读问题反馈 #{feedback_id} 的截图文件失败")
        raise HTTPException(status_code=500, detail="读取截图失败") from None
    if image is None:
        # 记录说有画面而文件不在，属异常状态（库目录搬动后文件没跟上等），记警告供排查
        logger.warning(f"问题反馈 #{feedback_id} 的截图文件缺失（证据说有画面但文件不在）")
        raise HTTPException(status_code=404, detail=f"截图文件不存在: #{feedback_id}")
    return Response(content=image, media_type="image/jpeg")


# -------------------- 问题反馈推送（开发群重发 / GitHub issue） --------------------


@router.get("/{feedback_id}/deliveries", response_model=ProblemFeedbackDeliveryListResponse)
async def list_problem_feedback_deliveries(
    feedback_id: int, feedback_repo: ProblemFeedbackRepoDep, delivery_repo: DeliveryRepoDep
) -> ProblemFeedbackDeliveryListResponse:
    """一条问题反馈的全部推送结果行（时间正序）。"""
    try:
        record = await feedback_repo.get_feedback(feedback_id)
        if record is None:
            raise HTTPException(status_code=404, detail=f"问题反馈不存在: #{feedback_id}")
        rows = await delivery_repo.list_deliveries(feedback_id)
    except HTTPException:
        raise
    except Exception:
        logger.exception(f"读问题反馈 #{feedback_id} 的推送结果失败")
        raise HTTPException(status_code=500, detail="读取推送结果失败") from None
    return ProblemFeedbackDeliveryListResponse(
        items=[ProblemFeedbackDeliveryResponse(**row.model_dump()) for row in rows]
    )


@router.post("/{feedback_id}/deliveries", response_model=ProblemFeedbackDeliveryResponse)
async def resend_problem_feedback(
    feedback_id: int,
    request: ProblemFeedbackResendRequest,
    feedback_repo: ProblemFeedbackRepoDep,
    push_service: PushServiceDep,
) -> ProblemFeedbackDeliveryResponse:
    """手动把这条问题反馈重发到开发群，返回新写的结果行。"""
    try:
        record = await feedback_repo.get_feedback(feedback_id)
    except Exception:
        logger.exception(f"读问题反馈 #{feedback_id} 失败")
        raise HTTPException(status_code=500, detail="读取问题反馈失败") from None
    if record is None:
        raise HTTPException(status_code=404, detail=f"问题反馈不存在: #{feedback_id}")
    row = await push_service.push_to_group(feedback_id, manual=True)
    if row is None:
        # 记录存在而服务没写行，只有开发群频道未配置一种情况（环境问题不是业务失败）
        logger.warning(f"问题反馈 #{feedback_id} 手动重发未执行（开发群频道未配置）")
        raise HTTPException(status_code=503, detail="开发群频道未配置，推送未执行")
    return ProblemFeedbackDeliveryResponse(**row.model_dump())


@router.get("/{feedback_id}/issue-draft", response_model=ProblemFeedbackIssueDraftResponse)
async def get_problem_feedback_issue_draft(
    feedback_id: int, feedback_repo: ProblemFeedbackRepoDep, player_repo: GamePlayerRepoDep
) -> ProblemFeedbackIssueDraftResponse:
    """按这条问题反馈生成 GitHub issue 草稿；玩家名在草稿里已替换成"某位玩家"。"""
    try:
        record = await feedback_repo.get_feedback(feedback_id)
        if record is None:
            raise HTTPException(status_code=404, detail=f"问题反馈不存在: #{feedback_id}")
        players = await player_repo.list_players()
    except HTTPException:
        raise
    except Exception:
        logger.exception(f"读问题反馈 #{feedback_id} 或玩家清单失败")
        raise HTTPException(status_code=500, detail="读取问题反馈失败") from None
    player_names: List[str] = []
    for player in players:
        player_names.append(player.name)
        player_names.extend(player.aliases)
    draft = build_issue_draft(
        feedback_id=feedback_id,
        kind=record.kind,
        intent=record.intent,
        observed=record.observed,
        evidence_items=list(record.evidence),
        player_names=player_names,
    )
    return ProblemFeedbackIssueDraftResponse(repo="", title=draft.title, body=draft.body)


@router.post("/{feedback_id}/issue", response_model=ProblemFeedbackDeliveryResponse)
async def create_problem_feedback_issue(
    feedback_id: int, request: ProblemFeedbackIssueCreateRequest, push_service: PushServiceDep
) -> ProblemFeedbackDeliveryResponse:
    """经本机 ``gh`` 命令为这条问题反馈直接创建 GitHub issue，返回结果行（成与不成都返回）。"""
    try:
        row = await push_service.create_github_issue(
            feedback_id, repo=request.repo, title=request.title, body=request.body
        )
    except ValueError as exc:
        # repo 不是 owner/repo 形态：请求本身的问题，带原因返回 422
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except Exception:
        logger.exception(f"问题反馈 #{feedback_id} 创建 GitHub issue 失败")
        raise HTTPException(status_code=500, detail="创建 GitHub issue 失败") from None
    if row is None:
        raise HTTPException(status_code=404, detail=f"问题反馈不存在: #{feedback_id}")
    return ProblemFeedbackDeliveryResponse(**row.model_dump())


@router.post("/{feedback_id}/issue-url", response_model=ProblemFeedbackDeliveryResponse)
async def record_problem_feedback_issue_url(
    feedback_id: int, request: ProblemFeedbackIssueUrlRequest, push_service: PushServiceDep
) -> ProblemFeedbackDeliveryResponse:
    """人开完 issue 后把地址贴回来登记，返回新写的结果行。"""
    if _ISSUE_URL_PATTERN.fullmatch(request.issue_url) is None:
        raise HTTPException(
            status_code=422,
            detail="issue 地址须是 https://github.com/owner/repo/issues/编号 形态",
        )
    row = await push_service.record_issue_url(feedback_id, issue_url=request.issue_url)
    if row is None:
        raise HTTPException(status_code=404, detail=f"问题反馈不存在: #{feedback_id}")
    return ProblemFeedbackDeliveryResponse(**row.model_dump())


__all__ = ["router"]
