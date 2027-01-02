"""主播 Agent 公开门面簇：Dashboard 直播控制台用的主动发言开关、流程单读取与控制、
reply 工具的历史读取鸭子接口与运行时统计导出。
"""

from __future__ import annotations

from typing import (
    Any,
    Coroutine,
    Dict,
    List,
    Optional,
)


from .round_context import (
    _CLOSING_SESSION,
)


class StreamerPublicFacadeMixin:
    """公开门面：开关、流程单控制、历史读取接口与统计。"""

    def is_proactive_enabled(self) -> bool:
        """主动发言总开关当前状态（运行时实际值，供动态开关展示）。"""
        return self._proactive_trigger.is_enabled()

    def is_live_active(self) -> bool:
        """场次进行位当前状态（live.started 置位 / live.ended 复位；只读只读观察者）。"""
        return self._live_active

    def is_opening_planner_suppressed(self) -> bool:
        """开播规划器抑制窗是否仍有效（窗内计划复述类主动触发被丢弃，开场第一句归解说要点通道）。"""
        return self._opening_planner_suppression_active()

    def set_proactive_enabled(self, enabled: bool) -> None:
        """切换主动发言总开关（运行时立即生效；落盘由调用方负责）。"""
        self._proactive_trigger.set_enabled(enabled)

    def is_rundown_available(self) -> bool:
        """判定流程单是否对外可用（运行时已加载流程单）。"""
        return self._rundown_coord.is_available()

    def get_rundown_view(self, *, now_ms: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """聚合 Dashboard 编排页所需的流程单视图数据（视图拼装见 rundown 子包）。"""
        return self._rundown_coord.get_rundown_view(now_ms=now_ms)

    async def rundown_control(
        self,
        action: str,
        *,
        segment_id: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
        now_ms: Optional[int] = None,
    ) -> tuple[bool, str, Optional[Dict[str, Any]]]:
        """执行 Dashboard 手动控制动作（动作翻译见 rundown 子包；insert 的 payload 为 ``{title, content?}``）。"""
        ok, message, view = await self._rundown_coord.control(
            action,
            segment_id=segment_id,
            payload=payload,
            now_ms=now_ms,
        )
        if ok:
            await self._sync_lead_mode(reason="rundown_changed")
        return ok, message, view

    async def switch_rundown(self, rundown_id: str) -> tuple[bool, str, Optional[Dict[str, Any]]]:
        """直播中热切换流程单（Dashboard activate 的运行态直写持久化）。"""
        ok, message, view = await self._rundown_coord.switch(rundown_id)
        if ok:
            await self._sync_lead_mode(reason="rundown_changed")
        return ok, message, view

    async def apply_rundown_definition(
        self,
        definition: Dict[str, Any],
    ) -> tuple[bool, str, Optional[Dict[str, Any]]]:
        """应用编辑后的流程单定义（Dashboard 保存时的运行态直写持久化）。"""
        ok, message, view = await self._rundown_coord.apply_definition(definition)
        if ok:
            await self._sync_lead_mode(reason="rundown_changed")
        return ok, message, view

    def _read_history_sync(self) -> "Coroutine[Any, Any, Any]":
        """reply_tool.history_provider 鸭子接口（返回 awaitable）。

        实际实现是返回 coroutine（不是同步 list），由 ReplyToolProvider 检测 awaitable 并 await。
        """
        return self._read_history()

    async def _read_history(self) -> Optional[List[Any]]:
        """读取当前对话并经时间线投影（兼容转发门面；本体见 ``SessionScope.read_history``）。

        reply_tool 的 history_provider 锚在本方法上，既有测试也经它读历史——
        保留薄转发，读数语义（合并投影/读库失败返回 None）在 SessionScope 单点维护。
        收播道别那一轮按正在结束的那一场读：回复器写道别句时看得到本场最后的对话，
        时间线也不会因为"当前场次"解析成空而被当作换场清空。这一场从 ``_CLOSING_SESSION``
        取，只有道别那一轮自己的调用链读得到；并发的常规轮次照常读进行中场次。
        """
        closing = _CLOSING_SESSION.get()
        return await self._scope.read_history(scope_pk=closing.live_session_id if closing is not None else None)

    def get_statistics(self) -> Dict[str, Any]:
        """获取运行时统计信息（结构向后兼容旧 get_statistics）。"""
        return self._stats.as_dict()
