"""问题反馈推送（开发群渠道）：记录落库后自动往开发群发一条消息。

订阅 ``game.problem_feedback.recorded``：每来一条新记录就拼一句单行消息，
经 MaiGO 同步桥发往配置的开发群频道；成与不成都往
``game_problem_feedback_delivery`` 表追加一行结果，并随后发一条
``game.problem_feedback.delivery_finished`` 事件（先写行、再发事件）。
配置里频道别名为空串时不推、不写行、不发事件。

分工：本模块只认发群入口协议 :class:`ProblemFeedbackGroupPoster` 与两个仓储，
不持有 Minecraft Agent 的任何对象、不 import agent.py。
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Protocol

from src.agents.minecraft.problem_feedback import PROBLEM_FEEDBACK_KIND_LABELS
from src.agents.minecraft.problem_feedback_issue import GitHubCliIssueCreator
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.game import (
    GameProblemFeedbackDeliveryPayload,
    GameProblemFeedbackPayload,
)
from src.modules.logging import get_logger
from src.modules.storage.models.game_problem_feedback_delivery import (
    DELIVERY_CHANNEL_GITHUB_ISSUE,
    DELIVERY_CHANNEL_MAIGO_GROUP,
    GameProblemFeedbackDeliveryRecord,
)
from src.modules.utils.time_utils import now_ms

logger = get_logger("ProblemFeedbackPush")

# 写进结果行 error 列的异常摘要上限：error 列不做隐私擦除，只放简短摘要
_ERROR_SUMMARY_MAX_CHARS = 200


class ProblemFeedbackGroupPoster(Protocol):
    """发群入口协议：换频道别名、发群消息（MaiGO 同步桥结构上满足它）。"""

    def resolve_group_target(self, channel_id: str) -> Optional[str]:
        """把频道别名换成真实群标识；名录里没有这个别名时返回 None。"""
        ...

    async def post_to_group(
        self,
        *,
        content: str,
        group_target: str = "",
    ) -> Dict[str, Any]:
        """往指定群发一条文字消息，返回 ``{"ok": bool, ...}``（失败带 ``error`` 短语）。"""
        ...


def build_group_message(*, feedback_id: int, kind: str, intent: str, observed: str) -> str:
    """拼开发群消息：三段固定顺序的单行文字，不自截长度（发群通路在 600 字截断）。"""
    kind_label = PROBLEM_FEEDBACK_KIND_LABELS.get(kind, kind)
    return f'【问题反馈 #{feedback_id}｜{kind_label}｜完整证据在管理后台"问题反馈"页】想做成：{intent} 实际：{observed}'


class ProblemFeedbackPushService:
    """问题反馈推送服务：收记录事件 → 发群消息 → 写结果行 → 发结束事件。

    自动路径只管开发群渠道；GitHub issue 的创建与地址贴回（
    :meth:`create_github_issue` / :meth:`record_issue_url`）由管理后台接口手动触发，
    结果落同一张表。构造即订阅 ``game.problem_feedback.recorded``，无 start/stop；
    ``maigo_group_channel`` 为空串表示未配置开发群（不推、不写行、不发事件）。
    未启用 MaiGO 同步时 ``poster`` 为 None：配了别名会记一行没推成（原因写明同步未启用）。
    """

    def __init__(
        self,
        *,
        event_bus: EventBus,
        delivery_repo: Any,
        feedback_repo: Any,
        poster: Optional[ProblemFeedbackGroupPoster] = None,
        issue_creator: Optional[GitHubCliIssueCreator] = None,
        maigo_group_channel: str,
    ) -> None:
        self._event_bus = event_bus
        self._delivery_repo = delivery_repo
        self._feedback_repo = feedback_repo
        self._poster = poster
        self._issue_creator = issue_creator if issue_creator is not None else GitHubCliIssueCreator()
        self._maigo_group_channel = (maigo_group_channel or "").strip()
        event_bus.on(
            CoreEvents.GAME_PROBLEM_FEEDBACK_RECORDED,
            self._on_recorded,
            GameProblemFeedbackPayload,
        )
        logger.debug(
            "问题反馈推送服务已订阅记录事件（开发群频道已配置）"
            if self._maigo_group_channel
            else "问题反馈推送服务已订阅记录事件（开发群频道未配置，自动推送关闭）"
        )

    async def _on_recorded(self, event_name: str, payload: GameProblemFeedbackPayload, source: str) -> None:
        """记录事件到达即推一次；未配置频道时直接返回（不推、不写行、不发事件）。"""
        del event_name, source
        if not self._maigo_group_channel:
            return
        await self.push_to_group(payload.feedback_id)

    async def push_to_group(
        self, feedback_id: int, *, manual: bool = False
    ) -> Optional[GameProblemFeedbackDeliveryRecord]:
        """把一条问题反馈推到开发群，返回新写的结果行；未配置频道或记录不存在时返回 None。

        ``manual`` 表示人点的重发（与自动推送走同一路径，本服务不做额外去重）。
        """
        del manual
        if not self._maigo_group_channel:
            logger.info(
                "问题反馈推送未配置开发群频道（agents.minecraft.problem_feedback.push.maigo_group 为空），不推送"
            )
            return None

        record = await self._feedback_repo.get_feedback(feedback_id)
        if record is None:
            logger.warning(f"问题反馈 #{feedback_id} 不存在，不推送")
            return None

        ts = now_ms()
        content = build_group_message(
            feedback_id=feedback_id,
            kind=record.kind,
            intent=record.intent,
            observed=record.observed,
        )

        if self._poster is None:
            return await self._write_result(
                feedback_id=feedback_id,
                channel=DELIVERY_CHANNEL_MAIGO_GROUP,
                success=False,
                error="MaiGO 同步未启用，无法往群里推送",
                issue_url="",
                ts=ts,
            )

        group_target = self._poster.resolve_group_target(self._maigo_group_channel)
        if group_target is None:
            return await self._write_result(
                feedback_id=feedback_id,
                channel=DELIVERY_CHANNEL_MAIGO_GROUP,
                success=False,
                error=f"频道别名未登记：{self._maigo_group_channel}",
                issue_url="",
                ts=ts,
            )

        try:
            result = await self._poster.post_to_group(content=content, group_target=group_target)
        except Exception as exc:
            logger.exception(f"问题反馈 #{feedback_id} 推送开发群时出错")
            return await self._write_result(
                feedback_id=feedback_id,
                channel=DELIVERY_CHANNEL_MAIGO_GROUP,
                success=False,
                error=f"推送时出错：{f'{type(exc).__name__}: {exc}'[:_ERROR_SUMMARY_MAX_CHARS]}",
                issue_url="",
                ts=ts,
            )

        if result.get("ok"):
            return await self._write_result(
                feedback_id=feedback_id,
                channel=DELIVERY_CHANNEL_MAIGO_GROUP,
                success=True,
                error="",
                issue_url="",
                ts=ts,
            )
        return await self._write_result(
            feedback_id=feedback_id,
            channel=DELIVERY_CHANNEL_MAIGO_GROUP,
            success=False,
            error=str(result.get("error") or ""),
            issue_url="",
            ts=ts,
        )

    async def create_github_issue(
        self, feedback_id: int, *, repo: str, title: str, body: str
    ) -> Optional[GameProblemFeedbackDeliveryRecord]:
        """经本机 ``gh`` 命令为一条问题反馈创建 GitHub issue，返回新写的结果行；记录不存在时返回 None。

        ``repo`` 形态非法时 :meth:`GitHubCliIssueCreator.create_issue` 抛 ``ValueError``，
        本方法不捕获、向上传（接口层转 422）。
        """
        record = await self._feedback_repo.get_feedback(feedback_id)
        if record is None:
            logger.warning(f"问题反馈 #{feedback_id} 不存在，不创建 issue")
            return None

        ok, url_or_error = await self._issue_creator.create_issue(repo=repo, title=title, body=body)
        if ok:
            return await self._write_result(
                feedback_id=feedback_id,
                channel=DELIVERY_CHANNEL_GITHUB_ISSUE,
                success=True,
                error="",
                issue_url=url_or_error,
                ts=now_ms(),
            )
        return await self._write_result(
            feedback_id=feedback_id,
            channel=DELIVERY_CHANNEL_GITHUB_ISSUE,
            success=False,
            error=url_or_error,
            issue_url="",
            ts=now_ms(),
        )

    async def record_issue_url(
        self, feedback_id: int, *, issue_url: str
    ) -> Optional[GameProblemFeedbackDeliveryRecord]:
        """人为开完 issue 后贴回地址的落账入口，返回新写的结果行；记录不存在时返回 None。

        与自动落账同一机制：写一行 GitHub 渠道的成功结果并发结束事件。
        """
        record = await self._feedback_repo.get_feedback(feedback_id)
        if record is None:
            logger.warning(f"问题反馈 #{feedback_id} 不存在，不记录 issue 地址")
            return None
        return await self._write_result(
            feedback_id=feedback_id,
            channel=DELIVERY_CHANNEL_GITHUB_ISSUE,
            success=True,
            error="",
            issue_url=issue_url,
            ts=now_ms(),
        )

    async def _write_result(
        self,
        *,
        feedback_id: int,
        channel: str,
        success: bool,
        error: str,
        issue_url: str,
        ts: int,
    ) -> GameProblemFeedbackDeliveryRecord:
        """追加一行结果并发结束事件（先写行、再发事件）；行与事件用同一时刻。"""
        delivery_id = await self._delivery_repo.create_delivery(
            feedback_id=feedback_id,
            channel=channel,
            success=success,
            error=error,
            issue_url=issue_url,
            created_at_ms=ts,
        )
        result_row = GameProblemFeedbackDeliveryRecord(
            id=delivery_id,
            feedback_id=feedback_id,
            channel=channel,
            success=success,
            error=error,
            issue_url=issue_url,
            created_at_ms=ts,
        )
        payload = GameProblemFeedbackDeliveryPayload(
            feedback_id=feedback_id,
            channel=channel,
            success=success,
            error=error,
            issue_url=issue_url,
            timestamp_ms=ts,
        )
        await self._event_bus.emit(CoreEvents.GAME_PROBLEM_FEEDBACK_DELIVERY_FINISHED, payload, source="minecraft")
        return result_row


__all__ = [
    "ProblemFeedbackGroupPoster",
    "ProblemFeedbackPushService",
    "build_group_message",
]
