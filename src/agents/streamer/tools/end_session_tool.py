"""streamer_end_session —— 主播结束场次工具（仅准备下播中对主播可见）。

职责：
- 准备下播期间给主播一个"收场"出口：调用后**本轮收场即结束场次**——工具
  本身只登记"本轮收场后结束"的请求，真正的结束由 Agent 在本轮台词派发与
  补记都完成后调场次管理器执行。不立即结束的原因：同一决策回合里结束调用
  与发言调用并列时，立即结束会让那句台词按"开窗时的场次已下播"作废。
- 可见性与闸门都按运行期回调现算：只有准备下播中才可见、才可执行；不在
  准备下播中或场次已结束时执行体返回结构化拒绝，Agent 读到原因后自纠。

注册形态：provider="streamer"、声明名 end_session → 全名 ``streamer_end_session``。
可见名单 ``["streamer"]``；不在准备下播中时 ``list_tools`` 返回空——工具清单
随状态进出，模型在常规回合看不到它。
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any, Callable, ClassVar, Dict, Iterable, List

from src.modules.logging import get_logger
from src.modules.tools import ToolInvocation, ToolSpec
from src.modules.tools.models import ToolExecutionResult
from src.modules.tools.provider import BaseToolProvider, as_tool_impl

__all__ = [
    "END_SESSION_TOOL_NAME",
    "EndSessionToolProvider",
]

_TOOL_NAME: str = "end_session"
_PROVIDER: str = "streamer"
END_SESSION_TOOL_NAME: str = f"{_PROVIDER}_{_TOOL_NAME}"

_DESCRIPTION: str = (
    "结束当前直播场次：收尾做完、决定收场时调用；"
    "本轮所有话说完、台词派发完成后场次才会真正结束，所以结束调用和道别可以在同一步进行。"
)

_PARAMETERS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {},
}

# 注册形态的 spec：provider="streamer"、声明名 end_session（全名 streamer_end_session 派生）。
# visible_to 不在常量上写死：Provider 每次 list_tools 时按当前准备下播状态现算
_END_SESSION_SPEC = ToolSpec(
    name=_TOOL_NAME,
    description=_DESCRIPTION,
    parameters_schema=_PARAMETERS_SCHEMA,
    kind="sync",
    provider=_PROVIDER,
)


class EndSessionToolProvider(BaseToolProvider):
    """``streamer_end_session`` 的注册 Provider：可见性与执行闸门按准备下播状态现算。

    ``wrapup_active_provider`` 返回当前是否处于准备下播中（Agent 是状态承载方，
    场次管理器是事实源）；回调异常按不可见/拒收处理，不阻断主链。名单变化由
    宿主在准备下播状态变更处经 ``ToolRegistry.refresh_provider_tools`` 触发重算。
    """

    category: ClassVar[str] = "framework"

    def __init__(
        self,
        *,
        wrapup_active_provider: Callable[[], bool],
        on_end_requested: Callable[[], None],
    ) -> None:
        self._wrapup_active_provider = wrapup_active_provider
        self._on_end_requested = on_end_requested
        self._logger = get_logger("EndSessionToolProvider")
        self._impl = as_tool_impl(END_SESSION_TOOL_NAME, self._run)

    @property
    def name(self) -> str:
        return _PROVIDER

    def _wrapup_active(self) -> bool:
        """读取当前是否处于准备下播中；探测异常按不可见处理（保守降级）。"""
        try:
            return bool(self._wrapup_active_provider())
        except Exception as exc:  # noqa: BLE001 - 闸门探测异常保守降级为不可见
            self._logger.warning(f"streamer_end_session 读取准备下播状态失败（按不可见处理）: {exc}", exc=True)
            return False

    def list_tools(self) -> Iterable[ToolSpec]:
        """列出工具规格：只在准备下播中对主播可见，其余时候工具清单里没有它。"""
        if not self._wrapup_active():
            return []
        visible: List[str] = ["streamer"]
        return [replace(_END_SESSION_SPEC, visible_to=visible)]

    async def _run(self, invocation: ToolInvocation) -> ToolExecutionResult:
        tool_name = _END_SESSION_SPEC.full_name
        # 执行体二次校验：可见性现算之外再核一次状态（登记表快照可能滞后于状态变化）
        if not self._wrapup_active():
            self._logger.info("streamer_end_session 在非准备下播状态下被调用，拒绝执行")
            payload: Dict[str, Any] = {
                "ok": False,
                "reason": "not_wrapup",
                "error": "当前不在准备下播阶段，不能结束场次；准备下播由运营在直播控制台发起",
            }
            return ToolExecutionResult(
                tool_name=tool_name,
                success=True,
                content=json.dumps(payload, ensure_ascii=False),
                structured_content=payload,
                failure_kind="business",
            )
        # 不立即结束：登记"本轮收场后结束"，由 Agent 在本轮台词派发与补记完成后执行
        self._on_end_requested()
        self._logger.info("主播请求本轮收场后结束场次（已登记，待本轮收场执行）")
        payload = {"ok": True, "detail": "已登记结束请求：本轮话说完后场次即结束"}
        return ToolExecutionResult(
            tool_name=tool_name,
            success=True,
            content=json.dumps(payload, ensure_ascii=False),
            structured_content=payload,
        )

    async def invoke(self, invocation: ToolInvocation) -> ToolExecutionResult:
        if invocation.tool_name == END_SESSION_TOOL_NAME:
            return await self._run(invocation)
        return ToolExecutionResult(
            tool_name=invocation.tool_name,
            success=False,
            error_message=f"工具 '{invocation.tool_name}' 不属于 Provider '{self.name}'",
        )
