"""场次机械计数聚合服务

单场记录页的机械计数（弹幕/礼物/SC 与金额、发言条数、档案行、承诺、
切片段、LLM 调用与花费）从各仓储逐一读取聚合。仓储编排 + 计数拼装，
不含 HTTP 语义；各仓储未装配（极简启动）时对应计数为 0。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.modules.dashboard.schemas.session import SessionRecordCounts
from src.modules.dashboard.services.session_review import cny_total
from src.modules.storage.models.sessions import LiveSession

if TYPE_CHECKING:
    from src.modules.dashboard.server import DashboardServer


async def record_counts(server: "DashboardServer", session_id: int, row: LiveSession) -> SessionRecordCounts:
    """单场记录的机械计数（各仓储未装配时该计数为 0）。"""
    counts = SessionRecordCounts()
    chat_repo = server.chat_repo
    if chat_repo is not None:
        summary = await chat_repo.summarize_sessions(live_session_ids=[session_id])
        counts.danmaku = int(summary.get("danmaku_count") or 0)
        counts.gift = int(summary.get("gift_count") or 0)
        counts.super_chat = int(summary.get("super_chat_count") or 0)
        counts.gift_total_cny = cny_total(dict(summary.get("gift_total_by_currency") or {}))
        moments = await chat_repo.list_assistant_speech_by_session(live_session_ids=[session_id])
        counts.speech = len(moments)
    archive_repo = server.archive_repo
    if archive_repo is not None:
        counts.archive_lines = len(await archive_repo.list_lines(live_session_id=session_id))
    commitments_repo = server.commitments_repo
    if commitments_repo is not None:
        counts.commitments = await commitments_repo.count_by_created_session(live_session_id=session_id)
    clipping = server.clipping_service
    if clipping is not None:
        by_status = await clipping.clips_repo.count_by_status_by_session()
        per_session = by_status.get(session_id, {})
        counts.clip_segments = sum(int(n) for n in per_session.values())
        counts.clip_done = int(per_session.get("done", 0))
    llm_repo = server.llm_repo
    if llm_repo is not None:
        usage = await llm_repo.summarize_usage_by_session(live_session_id=session_id)
        counts.llm_calls = int(usage.get("calls") or 0)
        counts.llm_cost = float(usage.get("cost") or 0.0)
        # 失败请求只在明细表有行（无 usage 行），笔数从 llm_requests 数
        counts.llm_failed = await llm_repo.count_failed_requests_by_session(live_session_id=session_id)
    return counts
