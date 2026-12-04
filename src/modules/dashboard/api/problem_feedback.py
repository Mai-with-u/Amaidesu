"""问题反馈读接口：游戏 Agent 遇到问题时自己记下的问题，供管理后台查看。

- GET /problem-feedback            问题反馈列表（新的在前），可按场次与类型筛、分页
- GET /problem-feedback/{id}       单条详情（含完整证据列表）
- GET /problem-feedback/{id}/snapshot   这条记录的当场截图（图片字节）
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from src.modules.dashboard.dependencies import server_component
from src.modules.dashboard.schemas.problem_feedback import (
    ProblemFeedbackDetailResponse,
    ProblemFeedbackListResponse,
    ProblemFeedbackSummary,
)
from src.modules.logging import get_logger

if TYPE_CHECKING:
    from src.modules.storage.models.game_problem_feedback import GameProblemFeedbackRecord
    from src.modules.storage.repos.game_problem_feedback import GameProblemFeedbackRepo

logger = get_logger("ProblemFeedbackApi")

router = APIRouter()

# 组件访问声明：问题反馈仓储未装配（极简启动 / 部分测试）时 503
ProblemFeedbackRepoDep = Annotated[
    "GameProblemFeedbackRepo",
    Depends(server_component("problem_feedback_repo", missing_detail="存储未就绪，问题反馈不可用")),
]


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
    )


@router.get("", response_model=ProblemFeedbackListResponse)
async def list_problem_feedback(
    feedback_repo: ProblemFeedbackRepoDep,
    live_session_id: Annotated[Optional[int], Query(description="只看某个场次")] = None,
    kind: Annotated[
        Optional[Literal["blocked", "unexpected"]], Query(description="只看某个类型：blocked / unexpected")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=200, description="本页最多返回多少条")] = 50,
    offset: Annotated[int, Query(ge=0, description="跳过前面多少条")] = 0,
) -> ProblemFeedbackListResponse:
    """问题反馈列表：新的在前，可按场次与类型筛，带筛选后的总数。"""
    try:
        rows, total = await feedback_repo.list_feedback(
            live_session_id=live_session_id, kind=kind, limit=limit, offset=offset
        )
    except Exception:
        logger.exception(f"列出问题反馈失败（场次={live_session_id} 类型={kind}）")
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


__all__ = ["router"]
