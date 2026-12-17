"""主播 Agent 生命周期簇：启动钩子（订阅、起后台循环、注册工具、接线主从协调器）、
停止钩子（按依赖顺序逐层停机）与记忆整理任务收尾。
"""

from __future__ import annotations

import asyncio
from typing import (
    Any,
    Dict,
    Optional,
)

from src.modules.utils.task_utils import spawn_background_task

from .commentary_gate import should_exempt_same_round_commentary


class StreamerLifecycleMixin:
    """生命周期：启动、停止与记忆整理任务收尾。"""

    async def _on_start(self) -> None:
        """Agent 启动钩子：订阅事件 + 启动后台任务 + 注册工具。"""
        self._running = True

        # 构造并（若有 registry）注册自己的工具 Provider
        self._register_tools()

        # 绑定 MaiGO 播中跨端实时信令投递回调（开启 [maigo_sync] 且桥接器支持时生效）
        if self._maigo_lifecycle is not None and callable(getattr(self._maigo_lifecycle, "bind_signal_handler", None)):
            self._maigo_lifecycle.bind_signal_handler(self._on_maigo_live_signal)
        if self._maigo_lifecycle is not None and callable(
            getattr(self._maigo_lifecycle, "bind_board_message_handler", None)
        ):
            self._maigo_lifecycle.bind_board_message_handler(self._on_maigo_board_messages)

        # 订阅 room.message.*（collectors emit 的语义域事件）
        if self._event_bus is not None:
            self._subscribe_events()

        # 启动后台 flush 循环
        self._flush_task = asyncio.create_task(self._flush_loop())

        # 启动后台双任务（轻循环 + 压缩 worker）
        if self.typed_config.background.enabled:
            await self._background.start()

        # 先加载流程单再起记忆善后任务，使首次记忆摘要直接按开场环节的说话模式渲染
        await self._rundown_coord.start()

        # 收播整理善后：上次退出时没整理完的场次（没写回顾，或回顾写完后整理被打断），
        # 启动后在后台补完一场，补完再把长期记忆与"上场回顾"段读出来（开播前就能用）
        if self._settler is not None:
            spawn_background_task(
                self._bootstrap_recaps(),
                logger=self._logger,
                tasks=self._memory_tasks,
                label="StreamerAgent.recap_bootstrap",
            )

        # 记忆检索索引：第一轮就是启动补算，在后台跑，不挡开播
        if self._memory_indexer is not None:
            await self._memory_indexer.start()

        # 启动发言管线（speech → TTS / emotion → VTS；队列生命周期归 dispatcher）
        await self._speech.start()
        if self._mouth is not None:
            await self._mouth.start()

        # 动态主从协调器接线：同步 lead_mode 开关、绑定实况解说/交权记忆摘要/切权与候选就绪监听及口播回声转发
        if self._lead_coordinator is not None:
            if hasattr(self._lead_coordinator, "set_enabled"):
                self._lead_coordinator.set_enabled(self.typed_config.lead_mode == "dynamic")
            self._lead_coordinator.bind_commentary_handler(self._handle_game_commentary)
            # 注入主播侧同轮解说豁免判据（词表/阈值属主播业务策略，协调器只管轮次锚点记账）
            self._lead_coordinator.bind_same_round_exempt_predicate(should_exempt_same_round_commentary)
            self._lead_coordinator.bind_handover_builder(self._build_lead_handover_context)
            self._lead_coordinator.bind_lead_changed_listener(self._on_lead_changed)
            if hasattr(self._lead_coordinator, "bind_ready_listener"):
                self._lead_coordinator.bind_ready_listener(self._on_lead_agent_ready)
            if self._memory_cues is not None and hasattr(self._lead_coordinator, "set_passive_cue_provider"):
                self._lead_coordinator.set_passive_cue_provider(self._fetch_passive_cues_for_game_lead)
            if self._commitments_repo is not None and hasattr(self._lead_coordinator, "set_commitment_store"):
                self._lead_coordinator.set_commitment_store(self._build_game_commitment_ledger)
            self._lead_hooks_bound = True
            if not self._spoken_echo_registered:
                self._speech.add_spoken_listener(self._on_spoken_echo)
                self._spoken_echo_registered = True

        # 记录器把下播清理交给本 Agent 托管：那一刻不能清遮名、也不能删观众——
        # 道别句与下播整理都排在 live.ended 之后（收尾见 _finish_stream_end）
        if self._stream_recorder is not None:
            try:
                self._stream_recorder.set_cleanup_on_live_ended(False)
            except Exception as exc:  # noqa: BLE001 - 接管失败只影响清理时序，不挡启动
                self._logger.warning(f"记录器下播清理托管失败（记录器仍按自己的时机清理）: {exc}", exc=exc)

        self._logger.info("StreamerAgent 已启动")

    async def _on_stop(self) -> None:
        """Agent 停止钩子。"""
        self._running = False

        # 解绑 MaiGO 实时信令回调，防止停机期间再投递提醒
        if self._maigo_lifecycle is not None and callable(getattr(self._maigo_lifecycle, "bind_signal_handler", None)):
            self._maigo_lifecycle.bind_signal_handler(None)
        if self._maigo_lifecycle is not None and callable(
            getattr(self._maigo_lifecycle, "bind_board_message_handler", None)
        ):
            self._maigo_lifecycle.bind_board_message_handler(None)

        # 先取消未跑完的轻量进房欢迎任务，防止停机途中继续向发声管线塞台词
        await self._cancel_enter_welcome_task()

        # 动态主从解绑并在停机前安全收回游戏主控权，避免停止后仍收到解说或回声转发
        if self._lead_coordinator is not None:
            self._lead_hooks_bound = False
            self._lead_coordinator.bind_commentary_handler(None)
            self._lead_coordinator.bind_same_round_exempt_predicate(None)
            self._lead_coordinator.bind_handover_builder(None)
            self._lead_coordinator.unbind_lead_changed_listener(self._on_lead_changed)
            if hasattr(self._lead_coordinator, "unbind_ready_listener"):
                self._lead_coordinator.unbind_ready_listener(self._on_lead_agent_ready)
            if hasattr(self._lead_coordinator, "set_passive_cue_provider"):
                self._lead_coordinator.set_passive_cue_provider(None)
            if hasattr(self._lead_coordinator, "set_commitment_store"):
                self._lead_coordinator.set_commitment_store(None)
            if self._lead_coordinator.is_game_lead:
                try:
                    await self._lead_coordinator.reclaim_streamer_lead(reason="streamer_stop")
                except Exception as exc:  # noqa: BLE001 - 停机收权失败不阻断后续清理
                    self._logger.warning(f"停机收回游戏主控权失败（已忽略）: {exc}", exc=True)

        # 即时反应先停：它会往发声管线里塞台词
        if self._mouth is not None:
            await self._mouth.stop()

        # 停发声管线之前先等队尾播完（最多 30 秒）：关程序时 Agent 先停、live.ended 后到，
        # 她最后几句往往还排在播放队列里，直接停队列会把它们当没送达丢掉。即时反应已停、
        # 不再塞新台词，这里只等已派发的那几句；TTS 卡住等满上限就照常停，剩下的标没送达
        await self._wait_speech_tail(before="停止发声管线")

        # 停止发言管线（TTS 队列先停，保证不遗留 invoke 在飞）
        await self._speech.stop()

        # 停止后台双任务
        try:
            await self._background.stop()
        except Exception as exc:
            self._logger.warning(f"停止 BackgroundMaintainer 失败: {exc}")

        # 停止记忆索引任务（没补完的行下次启动再补）
        if self._memory_indexer is not None:
            await self._memory_indexer.stop()

        # 停止 flush 循环
        if self._flush_task is not None and not self._flush_task.done():
            self._flush_task.cancel()
            try:
                await self._flush_task
            except asyncio.CancelledError:
                pass
        self._flush_task = None

        # 时间线在跑的后台整理随 Agent 停止作废
        await self._timeline.reset()

        # 收拢本 Agent 派出的后台任务，保证停止返回后不再有它发起的写库或 LLM 调用
        # （停机随后就关 LLM、关库）。排在即时反应、发言管线、决策循环都停下之后：停止途中
        # 它们收尾时引起的流程单变更也已派出落库任务，一并等到。
        # 流程单落库与广播是短写入：等它做完，最后一次环节变更才进得了库
        await self._rundown_coord.stop()
        # 记忆整理含多次 LLM 调用：直接取消，不拖住停机
        await self._cancel_memory_tasks()

        # 把下播清理还给记录器：Agent 停了就没人再跑 _finish_stream_end，
        # 记录器在 live.ended 时按原时机清理；进程内的下一次启动清理也是兜底
        if self._stream_recorder is not None:
            try:
                self._stream_recorder.set_cleanup_on_live_ended(True)
            except Exception as exc:  # noqa: BLE001 - 交还失败不挡停机
                self._logger.warning(f"记录器下播清理交还失败（下次启动的清理兜底）: {exc}", exc=exc)

        # 资源清理契约：摘除本 Agent 注册的 provider（reply / rundown / memory）
        removed = self.unregister_tool_providers()

        self._logger.info(f"StreamerAgent 已停止（摘除 {removed} 个工具）")

    async def _cancel_memory_tasks(self) -> None:
        """取消在跑的记忆整理任务并等它们退出。

        停机退出时若有尚未跑完的下播整理任务，显式记录 warning 提示哪些场次未完成：
        已完成的模型调用步骤均已落入 settle_checkpoints，下次启动时从中断那一步接着跑。
        """
        inflight_sessions = self._settler.inflight_session_ids() if self._settler is not None else []
        cancelled = 0
        while self._memory_tasks:
            tasks = list(self._memory_tasks)
            for task in tasks:
                if task.cancel():
                    cancelled += 1
            # 任务完成先经回调移出集合，gather 返回时已退出的任务必已出集合
            await asyncio.gather(*tasks, return_exceptions=True)
        # 在途整理任务被 settle_session 用 shield 护住：上面取消外层等待不会取消底层任务，
        # 它会带着模型调用与落库继续跑；停机随后就关库，必须显式取消并等它们退出，
        # 否则停止返回后仍有本 Agent 发起的写库动作落在已关闭的库上
        if self._settler is not None:
            await self._settler.cancel_inflight()
        if inflight_sessions:
            joined = "、".join(f"#{sid}" for sid in inflight_sessions)
            self._logger.warning(
                f"进程退出时场次 {joined} 的下播记忆整理尚未跑完；已完成步骤断点已落库，下次启动将从断点续跑"
            )
        elif cancelled:
            self._logger.info(f"停止时取消了 {cancelled} 个记忆整理任务（没做完的整理下次启动从断点补完）")

    def _delegation_machine_status(self, task_id: str) -> Optional[Dict[str, Any]]:
        """委派任务在委派记录里的机器状态（planner 委派渲染的保底事实源，只读查询）。

        返回 ``None`` = 终态已移除或查不到（渲染侧以 LLM 交付语或"没有回音"为准）。
        """
        if self._task_records is None:
            return None
        record = self._task_records.get(task_id)
        if record is None:
            return None
        return {"status": record.status, "updated_at_ms": record.updated_at_ms, "snapshot": dict(record.snapshot)}
