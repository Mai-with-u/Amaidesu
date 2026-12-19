"""工具调用观测落库：ToolRegistry 出口埋点的回调本体。

职责只有两步——把一次工具调用归属到直播场次（``LiveSessionManager.resolve_attribution_pk()``
进行中场次优先，回退最近一场已结束场次），再写入 ``tool_calls`` 表。归属
解析失败（异常或解析不出）跳过落库并记 debug；写库失败由 registry 侧的
旁路兜底拦下（本类不额外吞异常，写库异常向上抛、由调用方记 warning），
调用方 ``invoke`` 的返回值与事件行为不受任何影响。
"""

from __future__ import annotations

from typing import Any

from src.modules.logging import get_logger
from src.modules.storage.models.tool_calls import NewToolCall
from src.modules.storage.repos.tool_calls import ToolCallRepo
from src.modules.tools.models import ToolCallObservation

logger = get_logger("ToolCallRecorder")


class ToolCallRecorder:
    """工具调用记录器：场次归属解析 + tool_calls 表写入。

    组合根构造后把 ``record`` 方法作为可选回调注入 ``ToolRegistry``；
    本类是 tools 层与 storage 层之间的装配粘合（registry 不 import storage）。
    """

    def __init__(self, repo: ToolCallRepo, session_manager: Any) -> None:
        self._repo = repo
        self._session_manager = session_manager

    async def record(self, observation: ToolCallObservation) -> None:
        """把一次工具调用落库；无归属场次时跳过（记 debug）。"""
        try:
            session_pk = await self._session_manager.resolve_attribution_pk()
        except Exception as exc:  # noqa: BLE001 - 归属失败跳过落库，不反噬调用方
            logger.debug(f"工具调用记录的场次归属解析失败，跳过落库（工具: {observation.tool_name}）: {exc}")
            return
        if not session_pk or int(session_pk) <= 0:
            logger.debug(f"工具调用无归属场次，跳过落库（工具: {observation.tool_name}）")
            return
        await self._repo.insert(
            NewToolCall(
                live_session_id=int(session_pk),
                tool_name=observation.tool_name,
                outcome=observation.outcome,
                caller_source=observation.caller_source,
                invoking_agent=observation.invoking_agent,
                round_id=observation.round_id,
                started_ms=observation.started_ms,
                ended_ms=observation.ended_ms,
                duration_ms=observation.duration_ms,
                error_message=observation.error_message,
            )
        )


__all__ = ["ToolCallRecorder"]
