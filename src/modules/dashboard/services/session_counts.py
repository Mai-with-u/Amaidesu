"""场次机械计数聚合服务

单场记录页的机械计数（弹幕/礼物/SC 与金额、发言条数、档案行、承诺、
切片段、LLM 调用与花费）从各仓储逐一读取聚合。仓储编排 + 计数拼装，
不含 HTTP 语义；各仓储未装配（极简启动）时对应计数为 0。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, List

from src.modules.dashboard.schemas.session import SessionItem, SessionRecordCounts
from src.modules.dashboard.services.session_review import cny_total
from src.modules.storage.models.sessions import LiveSession

if TYPE_CHECKING:
    from src.modules.dashboard.server import DashboardServer


async def record_counts(server: "DashboardServer", session_id: int, row: LiveSession) -> SessionRecordCounts:
    """单场记录的机械计数（各仓储未装配时该计数为 0）。"""
    counts = SessionRecordCounts()
    chat_repo = server.repo("chat")
    if chat_repo is not None:
        summary = await chat_repo.summarize_sessions(live_session_ids=[session_id])
        counts.danmaku = int(summary.get("danmaku_count") or 0)
        counts.gift = int(summary.get("gift_count") or 0)
        counts.super_chat = int(summary.get("super_chat_count") or 0)
        counts.gift_total_cny = cny_total(dict(summary.get("gift_total_by_currency") or {}))
        moments = await chat_repo.list_assistant_speech_by_session(live_session_ids=[session_id])
        counts.speech = len(moments)
    archive_repo = server.repo("archive")
    if archive_repo is not None:
        counts.archive_lines = len(await archive_repo.list_lines(live_session_id=session_id))
    commitments_repo = server.repo("commitments")
    if commitments_repo is not None:
        counts.commitments = await commitments_repo.count_by_created_session(live_session_id=session_id)
    clipping = server.clipping_service
    if clipping is not None:
        by_status = await clipping.clips_repo.count_by_status_by_session()
        per_session = by_status.get(session_id, {})
        counts.clip_segments = sum(int(n) for n in per_session.values())
        counts.clip_done = int(per_session.get("done", 0))
    llm_repo = server.repo("llm")
    if llm_repo is not None:
        usage = await llm_repo.summarize_usage_by_session(live_session_id=session_id)
        counts.llm_calls = int(usage.get("calls") or 0)
        counts.llm_cost = float(usage.get("cost") or 0.0)
        # 失败请求只在明细表有行（无 usage 行），笔数从 llm_requests 数
        counts.llm_failed = await llm_repo.count_failed_requests_by_session(live_session_id=session_id)
    return counts


async def attach_feed_counts(server: "DashboardServer", items: List[SessionItem]) -> None:
    """给场次列表响应页内全部条目回填计分板七计数（发言/弹幕/礼物折算/进场/点赞/LLM 花费/LLM token 用量）。

    数据源为权威统计表：三计数来自 live_chat / gifts / super_chats 按场次
    聚合（``ChatRepo.session_feed_totals_batch``）；进场人数与点赞总数来自
    viewer_visits / viewer_likes（模拟注入不计）；LLM 花费与 token 用量
    （total_tokens 输入+输出）来自 llm_usage 按场求和。历史场次条目同样
    回填——控制台计分板的回看态直接读所选场次条目，不再为回看单独发请求。
    任一仓储未装配（极简启动）时对应字段不动、保持 null。``gift_cny`` 经
    ``to_cny`` 折算——银瓜子等免费币种不计入，全部不可折算时为 null
    （与"0 元"区分）。
    """
    if not items:
        return
    chat_repo = server.repo("chat")
    if chat_repo is not None:
        totals_by_session = await chat_repo.session_feed_totals_batch(
            live_session_ids=[item.live_session_id for item in items]
        )
        for item in items:
            totals = totals_by_session.get(item.live_session_id)
            if totals is None:
                continue
            item.speech_count = int(totals.get("speech_count") or 0)
            item.danmaku_count = int(totals.get("danmaku_count") or 0)
            item.gift_cny = cny_total(dict(totals.get("paid_total_by_currency") or {}))
    llm_repo = server.repo("llm")
    if llm_repo is not None:
        costs_by_session = await llm_repo.summarize_usage_cost_by_sessions(
            live_session_ids=[item.live_session_id for item in items]
        )
        tokens_by_session = await llm_repo.summarize_usage_tokens_by_sessions(
            live_session_ids=[item.live_session_id for item in items]
        )
        for item in items:
            item.llm_cost = costs_by_session.get(item.live_session_id, 0.0)
            item.llm_total_tokens = tokens_by_session.get(item.live_session_id, 0)
    viewers_repo = server.repo("viewers")
    if viewers_repo is not None:
        session_ids = [item.live_session_id for item in items]
        visitors = await viewers_repo.count_session_visitors(live_session_ids=session_ids)
        likes = await viewers_repo.sum_session_likes(live_session_ids=session_ids)
        for item in items:
            item.visitor_count = visitors.get(item.live_session_id, 0)
            item.like_total = likes.get(item.live_session_id, 0)
