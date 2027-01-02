"""MinecraftAgent 的生命周期、只读观察者与工具提供方法（混入类，由 MinecraftAgent 继承）。

方法由 MinecraftAgent 继承组装；跨簇共享的常量与模块函数
分别落在 config.py 与各簇模块，经模块导入引用。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from src.agents.minecraft.config import _GAME
from src.agents.minecraft.short_term_memory import DEFAULT_MAX_PLAYER_CHATS
from src.agents.minecraft.maicraft import (
    HOST_ONLY_TOOLS,
    PROVIDER,
)
from src.agents.minecraft.tools import MaicraftMcpProvider, project_lead_report_definition
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.game_chat import GameChatPayload, GameSelfChattedPayload
from src.modules.events.payloads.live import LiveEndedPayload, LiveStartedPayload
from src.modules.tools.llm_defs import function_definition
from src.modules.tools.models import ToolSpec
from src.modules.vision.look_at_screen import LOOK_AT_SCREEN_SPEC


# 可见名单里有、但不交给游戏 Agent 模型的工具：事件流只给宿主读；截桌面的工具截的是整块显示器
# （直播时多半是 OBS 或控制台，还带着聊天栏和别的窗口），看游戏画面用 MaiCraft 的 observe(picture)。
# 截桌面的工具本身和它的可见名单不动，文字冒险等别的 Agent 照用
_NOT_FOR_MODEL = HOST_ONLY_TOOLS | {LOOK_AT_SCREEN_SPEC.full_name}


class LifecycleMixin:
    """MinecraftAgent 的生命周期、只读观察者与工具提供方法。"""

    # ==================================================================
    # 生命周期
    # ==================================================================

    async def _on_start(self) -> None:
        """启动钩子：注册专属工具 + 装配 Agent 私有 MCP + 启动命令 worker 与目标跟踪。"""
        await self._work.restore(Path("data/minecraft/work.sqlite3"))
        self._delegations.checkpoint_for(self._work.checkpoint)
        if self._tool_registry is not None:
            self._register_tools()
            await self._bind_agent_owned_mcp()
        self._running = True
        if not self._live_active_injected:
            self._live_active = False
        self._pending_silence_nudge_commentary = False
        self._reset_silence_nudge_streak()
        self._worker_task = asyncio.create_task(self._worker())
        self._goals.start()
        self._check_loop = asyncio.create_task(self._verification_loop())
        if self._event_bus is not None:
            self._event_bus.on(CoreEvents.LIVE_STARTED, self._on_live_started, model_class=LiveStartedPayload)
            self._event_bus.on(CoreEvents.LIVE_ENDED, self._on_live_ended, model_class=LiveEndedPayload)
            # 聊天流：系统死亡播报走生物名册，任务中旁听玩家游戏公屏与主播替角色发出的游戏公屏话（空闲零消耗）
            self._event_bus.on(CoreEvents.GAME_CHAT_RECEIVED, self._on_game_chat, model_class=GameChatPayload)
            self._event_bus.on(CoreEvents.GAME_SELF_CHATTED, self._on_self_chatted, model_class=GameSelfChattedPayload)
        self._tts_delivery.bind()
        self._logger.info("MinecraftAgent 已启动（命令驱动：等待委派指令；当前收工态，开播后接受委派）")

    def _cancel_resume_dialogue(self) -> None:
        self._resume_before_ms = None
        if self._resume_dialogue_task is not None:
            self._resume_dialogue_task.cancel()
            self._resume_dialogue_task = None

    def _start_resume_dialogue(self) -> None:
        """只在场次和存档均已确认时补读一次。恢复失败也不阻塞开播或游戏行动。"""
        session_id = self._current_session_id
        save_id = self._world.save_fields()[0]
        before = self._resume_before_ms
        if before is None or not session_id or not save_id or self._game_player_repo is None:
            return
        self._resume_before_ms = None

        async def restore() -> None:
            try:
                rows = await self._game_player_repo.recent_public_dialogue(
                    live_session_id=session_id,
                    game=_GAME,
                    save_id=save_id,
                    before_ms=before,
                    limit=DEFAULT_MAX_PLAYER_CHATS,
                )
                if (
                    self._live_active
                    and self._current_session_id == session_id
                    and self._world.save_fields()[0] == save_id
                ):
                    self._short_term_memory.restore_public_dialogue(rows, wall_now_ms=self._wall_clock_ms())
            except Exception as exc:
                self._logger.warning(f"续播读取公屏失败，沿用当前对话（场次 {session_id}）：{exc}", exc=exc)

        self._resume_dialogue_task = asyncio.create_task(restore())

    async def _on_live_started(self, event_name: str, payload: LiveStartedPayload, source: str) -> None:
        """live.started 回调：开播，清空上场临时规矩与本场短期记忆、恢复接受委派并在具备自主领航条件时通知主从协调器重评交权。"""
        del event_name, source
        async with self._session_transition:
            await self._begin_live(payload)

    async def _begin_live(self, payload: LiveStartedPayload) -> None:
        same_session = payload.resumed and self._current_session_id == payload.live_session_id
        self._live_active = True
        self._current_session_id = payload.live_session_id
        self._delegations.restore(self._work.board())
        self._check_due.set()
        if same_session:
            return
        self._cancel_resume_dialogue()
        self._reset_silence_nudge_streak()
        # 新场次清空上一场遗留的自动拍图预算与最近帧，避免旧场次画面/额度带入当前直播。
        self._step_picture_budget.reset()
        self._last_step_frame = None
        # 新场次开播先等待残留合批定时器彻底退出，再清空上场游戏公屏门控与纯内存本场短期记忆
        await self._cancel_chat_flush_task(await_done=True)
        self._reset_session_chat_and_memory()
        if payload.resumed:
            self._goals.resume_session()
            self._resume_before_ms = self._wall_clock_ms()
            self._start_resume_dialogue()
        self._player_alias_cache_at = None
        # 新场次开播自动清空仅本场有效的临时钉住规矩（长期持久规矩不受影响）
        if self._mc_state.clear_session_rules():
            self._sync_pinned_rules_message(self._messages, expect_rewrite=True)
        # 笔记改写计数按场次计：新场归零，"本场改写 N 次"从这一刻重算
        self._mc_state.reset_session_notebook_writes()
        self._sync_short_term_work_docs()
        # 名册按场次决定已死的还提不提：死在上一场的，这一场是最后一次提起
        self._creatures.start_session(payload.live_session_id)
        await self._save_creatures()
        self._logger.info(f"场次已开启（id={payload.live_session_id}）：minecraft 恢复接受委派")
        # 消除并发开播竞态：若主播侧先于本回调评估过交权并因本侧未置位而错过，此处立即通知协调器触发幂等重评
        if self._lead_coordinator is not None and self.can_take_lead():
            await self._notify_lead_ready("live_started")

    async def _on_live_ended(self, event_name: str, payload: LiveEndedPayload, source: str) -> None:
        """live.ended 回调：收工即停，未处理消息一并丢弃，不留到下一场突然开跑。"""
        del event_name, source
        async with self._session_transition:
            await self._end_live(payload)

    async def _end_live(self, payload: LiveEndedPayload) -> None:
        self._live_active = False
        self._release_epoch += 1
        self._drawing_builder.cancel()
        # 先冻结正在做和排队的委派。网络撤回只作用于收工这一刻的请求，不能拖住下一场。
        self._work.interrupt(self._delegations.interrupted())
        settled = self._delegations.suspend()
        if not self._in_lead_mode:
            self._background_cleanup(self._withdraw(self._retire(None)))
        self._pending_silence_nudge_commentary = False
        self._step_picture_budget.reset()
        self._last_step_frame = None
        # 若下播瞬间仍处于游戏自主主控态，先经协调器或本机收手退出主控并取消在跑目标，防止残留主控态跨场
        if self._in_lead_mode:
            if self._lead_coordinator is not None and self._lead_coordinator.is_agent_leading(self.name):
                try:
                    await self._lead_coordinator.reclaim_streamer_lead(reason="live_ended")
                except Exception as exc:  # noqa: BLE001 - 下播收权失败仍继续本机复位
                    self._logger.warning(f"下播回收游戏主控权异常，执行本机兜底收手: {exc}", exc=True)
            if self._in_lead_mode:
                await self.yield_lead(reason="live_ended")
        await self._save_work_docs()
        # 下播先等待挂起的合批定时器退出，再清空纯内存本场短期记忆与游戏公屏门控
        await self._cancel_chat_flush_task(await_done=True)
        self._reset_session_chat_and_memory()
        self._player_aliases_by_uuid.clear()
        self._player_aliases_by_name.clear()
        self._player_alias_cache_at = None
        # 下播清空仅本场有效的临时钉住规矩与系统提示节流状态，不带入下一场
        if self._mc_state.clear_session_rules():
            self._sync_pinned_rules_message(self._messages, expect_rewrite=True)
        self._cancel_resume_dialogue()
        self._current_session_id = None
        self._creatures.end_session()
        dropped = len(self._message_queue)
        self._wake_queue.clear()
        self._spoken_echo_buffer.clear()
        self._pending_silence_nudge_commentary = False
        self._reset_silence_nudge_streak()
        self._lead_idle_state.reset()
        self._lead_idle_state.clear_idle_todo_nudge()
        # 攒着的互动通知一并作废：下一场开播时冒出上一场的蹲起只是过时的事
        self._interaction_throttle.clear()
        self._social_gifts.clear()
        self._repeat_failures.clear()
        self._outspoken_claims.clear()
        self._recent_evidence.clear()
        self._last_death_at_ms = 0
        self._tts_utterance_results.clear()
        self._pending_gift_ack_by_utterance.clear()
        self._danger_until_ms = 0
        self._wait_progress.reset()
        self._solo_pacing.reset()
        self._last_self_coords = None
        self._last_position = None
        self._last_dimension = ""
        self._pending_handover_summary = ""
        self._own_emitted_chats.clear()
        self._recorded_self_chats.clear()
        self._recent_chat_notices.clear()
        self._system_chat_throttle.clear()
        self._work.take("", "")
        await self._work.flush()
        self._logger.info(
            f"场次已结束（id={payload.live_session_id}）：minecraft 收工"
            f"（在途批跑完当前步即停；丢弃 {dropped} 条未处理消息；保留 {settled} 个中断委派）"
        )

    def _note_tts_utterance_status(self, utterance_id: str, status: str) -> None:
        """记录近期语音结局；完播时才结清关联的送礼口播，未播出则把义务留在表里。"""
        uid = str(utterance_id or "").strip()
        if not uid:
            return
        self._tts_utterance_results[uid] = status
        while len(self._tts_utterance_results) > 32:
            self._tts_utterance_results.pop(next(iter(self._tts_utterance_results)))
        summary = self._pending_gift_ack_by_utterance.pop(uid, "")
        if not summary:
            return
        if status == "finished":
            cleared = self._social_gifts.acknowledge(summary)
            if cleared:
                self._logger.info(f"送礼口播已实际播完，结清送礼义务（{len(cleared)} 份）")
            return
        self._logger.info("送礼口播未实际播出（failed/dropped），保留送礼义务等待补回应")

    async def _bind_agent_owned_mcp(self) -> None:
        """装配 Agent 私有 MCP server（[agents.minecraft.mcp]）——失败常驻重试。

        provider 常驻登记到 ToolRegistry（逐工具名单 fail-closed：只有 minecraft 可见，
        主播读游戏状态走 minecraft_glance）。连接失败以 0 工具降级登记，后台退避重试；
        "Mod 没开"是常态而非事故，Agent 启动不阻断。
        """
        if self._tool_registry is None or not self.typed_config.mcp.enabled:
            return
        if self._mcp_client is not None or self._mcp_provider is not None:
            # 构造注入了私有 MCP 实例：装配已完成（测试替身自管注册），不再真实连接
            return
        # 函数内 import：mcp 模块涉及 fastmcp 重型依赖，按"可选重型依赖延迟加载"只在启动期导入一次。
        from src.modules.mcp.client import McpClient

        client = (
            self._mcp_client_factory(PROVIDER, self.typed_config.mcp)
            if self._mcp_client_factory is not None
            else McpClient(name=PROVIDER, config=self.typed_config.mcp)
        )
        self._mcp_client = client
        prov: MaicraftMcpProvider = (
            self._mcp_provider_factory(
                client=client, server_name=PROVIDER, provider=PROVIDER, goal_lookup=self._query_game_task
            )
            if self._mcp_provider_factory is not None
            else MaicraftMcpProvider(
                client=client, server_name=PROVIDER, provider=PROVIDER, goal_lookup=self._query_game_task
            )
        )
        self._mcp_provider = prov
        prov.switch_config = {"file": "agents.toml", "key": "agents.minecraft.mcp.enabled"}
        try:
            count = await prov.setup()
        except Exception as exc:  # noqa: BLE001 - 装配异常按连接失败同径降级
            self._logger.warning(f"Agent 私有 MCP 装配异常: {type(exc).__name__}: {exc}")
            count = 0
        try:
            # Agent 私有 MCP 通道显式接管同名工具槽位，防止全局误配的同名 server 抢先占位并污染归属
            self.register_tool_provider(prov, registry=self._tool_registry, replace_existing=True)
        except Exception as exc:  # noqa: BLE001 - 注册异常兜底
            self._logger.warning(f"Agent 私有 MCP 注册失败: {type(exc).__name__}: {exc}")
            return
        # 登记进注册表之后再挂连接态回调：初次 setup 已由上面 register_tool_provider 写入；
        # 此后无论启动期失败后的首次后台恢复、中途断线重连还是手动重连，连上都走 refresh 换血补注册
        prov.on_connection_changed = self._on_mcp_connection_changed
        self.register_mcp_client(client)
        if count > 0:
            self._logger.info(f"Agent 私有 MCP 已就绪：{count} 个工具")
            self._prime_remote_skills()
            return
        self._logger.warning("Agent 私有 MCP 连接失败或 server 未暴露工具，已降级登记（0 工具），后台退避重试装配")
        prov.start_recovery()

    def _on_mcp_connection_changed(self, connected: bool) -> None:
        """私有 MCP 连接态跃迁：断开摘除工具；连上（首次恢复或重连）刷新补注册工具表并唤醒任务。

        断开也刷新登记：provider 清单在断开路径已置空，refresh 把降级前的
        工具从注册表整体摘除，避免 Agent 调到必然失败的陈旧条目。
        """
        # 断开或重连都可能换了一个 Mod 进程、进了另一个存档：记住的地点清单、上次位置与设施短目录整份丢掉，连上后重读
        self._remembered_places.forget()
        self._clear_known_places_state()
        self._last_position = None
        self._last_dimension = ""
        if not connected:
            try:
                self._tool_registry.refresh_provider_tools(self._mcp_provider)
                count = len(list(self._mcp_provider.list_tools())) if self._mcp_provider is not None else 0
                self._logger.info(f"Agent 私有 MCP 工具集已刷新（摘除，当前 {count} 个）")
            except Exception as exc:  # noqa: BLE001 - 刷新失败不影响连接态本身
                self._logger.warning(f"Agent 私有 MCP 断开刷新失败: {type(exc).__name__}: {exc}")
            # 游戏自主主控态期间遇到 MCP 断连：主动通知协调器平滑降级回主播主控，重连恢复后不自行抢回主控
            if self._in_lead_mode:
                self._schedule_lead_unavailable("mcp_disconnected")
            return
        prov = self._mcp_provider
        try:
            count = len(list(prov.list_tools())) if prov is not None else 0
            self._logger.info(f"Agent 私有 MCP 装配恢复：{count} 个工具")
            report = self._tool_registry.refresh_provider_tools(prov)
        except Exception as exc:  # noqa: BLE001 - 预读或刷新失败都只告警，下轮恢复重试再补
            self._logger.warning(f"Agent 私有 MCP 恢复刷新失败: {type(exc).__name__}: {exc}")
            return
        if report.get("ok"):
            self._logger.info(f"Agent 私有 MCP 工具集已换血（新增 {len(report.get('added', []))} 个）")
            self._on_mcp_recovered()

    def _on_mcp_recovered(self) -> None:
        """连接恢复：Mod 可能重启过，能力清单、远端技能与事件流都重新读；在做的任务收到通知后评估现场。"""
        self._skill_support.reset_connection_cache()
        self._prime_remote_skills()
        self._visit_ready = False
        self._work.retry.clear()
        self._work.views.clear()
        self._goals.forget_stream()
        self._inject_wakeup_message(
            "[系统] Minecraft 连接已恢复，maicraft 工具重新可用。若此前因连接失败受阻，请评估现场并继续原任务。"
        )
        self._task_run_state.suspended = False
        self._wake_event.set()
        # 直播中 MCP 重连恢复且具备自主领航条件时，仅向协调器发送就绪通知，由主播侧按流程单与人工覆盖策略幂等重评（绝不自行抢权）
        if self._live_active and self._lead_coordinator is not None and self.can_take_lead():
            self._schedule_lead_ready("mcp_reconnected")

    def _prime_remote_skills(self) -> "asyncio.Task[None] | None":
        """连接建立即后台预读远端技能目录：不等第一批任务，检视页与首批都不用等。

        开批处的兜底读保留（``ensure_remote_skills`` 幂等，读了就跳过）；与本读并发时
        最坏重复一次 ``resources/list``，无害。预读失败只记日志，由下次开批兜底重试。
        Returns:
            预读任务（未注入技能库或本轮已读过时为 None），测试据此等待预读完成。
        """
        if self._skills is None or self._skill_support.remote_skills_loaded:
            return None
        task = asyncio.create_task(self._skill_support.ensure_remote_skills())

        def _log_failure(done: "asyncio.Task[None]") -> None:
            if not done.cancelled() and done.exception() is not None:
                exc = done.exception()
                self._logger.error(f"远端技能目录预读失败: {type(exc).__name__}: {exc}")

        task.add_done_callback(_log_failure)
        return task

    def _maicraft_ready(self) -> bool:
        client = self._mcp_client
        return client is not None and bool(getattr(client, "connected", False))

    def _current_mcp_client(self) -> Optional[Any]:
        """当前 MCP 客户端（支撑件经取值回调读；连接恢复会整体换实例，不缓存）。"""
        return self._mcp_client

    def _has_maicraft_tools(self) -> bool:
        """maicraft 至少有一个工具：连接失败时按 0 个工具降级登记，没开私有 MCP 时连 provider 都没有。"""
        provider = self._mcp_provider
        return provider is not None and bool(list(provider.list_tools()))

    async def _on_stop(self) -> None:
        """停止钩子：先退出游戏主控（如有），再取消命令 worker、目标跟踪与恢复循环，摘除工具并关闭 MCP。"""
        self._running = False
        self._release_epoch += 1
        self._cancel_resume_dialogue()
        for task in list(self._lead_unavailable_tasks):
            task.cancel()
        if self._lead_unavailable_tasks:
            await asyncio.gather(*list(self._lead_unavailable_tasks), return_exceptions=True)
            self._lead_unavailable_tasks.clear()
        # 若停机/热重启时仍处于游戏自主主控态，必须在关闭 MCP 与清本地态之前主动向协调器上报不可用，
        # 触发有序收权回主播主控并取消在跑目标，防止协调器永久卡在 mode="game"
        if self._in_lead_mode:
            if self._lead_coordinator is not None and self._lead_coordinator.is_agent_leading(self.name):
                try:
                    await self._lead_coordinator.notify_agent_unavailable(self.name, reason="agent_stopped")
                except Exception as exc:  # noqa: BLE001 - 协调器通知失败仍须继续本机收手与停机
                    self._logger.warning(f"停机通知协调器退出主控异常，执行本机兜底收手: {exc}", exc=True)
            if self._in_lead_mode:
                try:
                    await self.yield_lead(reason="agent_stopped")
                except Exception as exc:  # noqa: BLE001 - 兜底收手异常不阻断停机
                    self._logger.warning(f"停机本机兜底收手异常（忽略继续停机）: {exc}", exc=True)
        self._in_lead_mode = False
        self._lead_handover_context = None
        self._solo_pacing.reset()
        self._spoken_echo_buffer.clear()
        self._reset_silence_nudge_streak()
        self._lead_idle_state.reset()
        self._lead_idle_state.clear_idle_todo_nudge()
        await self._cancel_chat_flush_task(await_done=True)
        self._reset_session_chat_and_memory()
        self._wake_event.set()
        if self._event_bus is not None:
            self._event_bus.off(CoreEvents.GAME_CHAT_RECEIVED, self._on_game_chat)
            self._event_bus.off(CoreEvents.GAME_SELF_CHATTED, self._on_self_chatted)
        self._tts_delivery.unbind()
        if self._cleanup_tasks:
            await asyncio.gather(*list(self._cleanup_tasks), return_exceptions=True)
        await self._goals.stop()
        if self._check_loop:
            self._check_loop.cancel()
            await asyncio.gather(self._check_loop, return_exceptions=True)
        for check in list(self._checks.values()):
            check.cancel()
        await asyncio.gather(*list(self._checks.values()), return_exceptions=True)
        for task in (self._worker_task,):
            if task is None:
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001 - 边界兜底
                self._logger.warning(f"后台协程退出异常: {exc}")
        self._worker_task = None
        self._mcp_provider = None
        self._skill_support.reset_connection_cache()
        removed = self.unregister_tool_providers()
        self._delegations.checkpoint_for(None)
        await self._work.flush()
        await self.close_mcp_clients()
        self._mcp_client = None
        self._logger.info(f"MinecraftAgent 已停止（摘除 {removed} 个工具）")

    async def _on_pause(self) -> None:
        """暂停钩子：任务循环在步骤间挂起（不打断当前工具调用）。"""
        self._paused.clear()

    async def _on_resume(self) -> None:
        """恢复钩子：任务循环继续。"""
        self._paused.set()

    # ==================================================================
    # 只读观察者（只读快照，供 dashboard REST 查询；无任何写入口）
    # ==================================================================

    def memo_snapshot(self) -> Dict[str, Any]:
        """备忘录/待办/近期上报三元组快照（只读）：``GET /agents/minecraft/memo`` 的数据源。

        展示辅助字段（笔记本场改写计数/最近改写时刻、上一场留下标记、钉住规矩、
        在等主播定夺的上报）供控制台观测条区分三份文档的时间性质，无业务语义。
        """
        return {
            "notebook": self._mc_state.notebook,
            "todos": [{"content": t.content, "status": t.status} for t in self._mc_state.todos],
            "reports": [dict(r) for r in self._mc_state.reports],
            "notebook_from_last_session": self._mc_state.notebook_from_last_session,
            "notebook_write_count": self._mc_state.notebook_write_count,
            "notebook_updated_at_ms": self._mc_state.notebook_updated_at_ms,
            "pinned_rules": list(self._mc_state.pinned_rules),
            "session_rules": list(self._mc_state.session_rules),
            "pending_escalation": self._pending_escalation_snapshot(),
        }

    def _pending_escalation_snapshot(self) -> Optional[Dict[str, str]]:
        """在等主播定夺的上报（escalation 发出后任务挂起等待）：没有则 None。

        挂起但没挂着问题的路径（LLM 故障停任务等）不算——那些已在错误事件里
        透出，不进"等定夺"告警。
        """
        if not (self._task_run_state.suspended and self._open_question):
            return None
        question = self._open_question
        prefix = "escalation: "
        if question.startswith(prefix):
            question = question[len(prefix) :]
        return {"content": question}

    def remote_skill_status(self) -> Dict[str, Any]:
        """远端技能登记状态快照（只读）：技能检视页的连接态数据源。

        ``loaded`` 为 True 表示本轮连接已读过 MaiCraft 的技能目录（读到空目录
        也算已读，即服务端未发布玩法技能）；为 False 表示尚未连上或还没轮到读。
        """
        return {"loaded": self._skill_support.remote_skills_loaded}

    async def read_skill_body(self, name: str) -> Dict[str, Any]:
        """读一份技能正文（检视页预览用）：与 minecraft_skill 工具同一条通道，模型读到什么这里读到什么。

        无状态副作用：读取结果不进 Agent 的记忆与开局资料包，也不触发短窗防重读限制。
        """
        return await self._skill_support.read_skill(name)

    async def _handle_skill_tool(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """``minecraft_skill`` 工具后端：把当前任务步号透传给支撑件以支持短窗防重读与自建技能管理。"""
        return await self._skill_support.handle_skill_tool(args, current_step=self._task_steps)

    # ==================================================================
    # 工具提供（list_tools）
    # ==================================================================

    def list_tools(self) -> Iterable[ToolSpec]:
        """声明 Agent 专属工具（provider="minecraft"）。"""
        return list(self._tool_provider.list_tools())

    def capability_notes(self) -> List[str]:
        """对外能力目录：MaiCraft 已缓存的能力清单（lookup）逐项给出，供其他 Agent 发现可委派能力。"""
        notes = [
            f"游戏能力 {name}：{summary}" if summary else f"游戏能力 {name}"
            for name, summary in self._skill_support.ability_catalog()
        ]
        if self._photo_buffer is not None:
            notes.append("游戏内拍摄干净无标注画面并生成可分享的 photo_id；可配合副屏群发图")
        return notes

    def _register_tools(self) -> None:
        if self._tool_registry is None:
            return
        # 可见名单随各 spec 声明（MinecraftToolProvider.list_tools 逐 spec 盖）；
        # 没有技能库时技能工具本就不提供，名单不残留。
        self.register_tool_provider(self._tool_provider, registry=self._tool_registry)
        self._logger.info("MinecraftAgent 工具已注册：minecraft_todo / notebook / report / get_work_log / glance")

    def _tool_definitions(self) -> List[Dict[str, Any]]:
        """本批交给模型的工具：可见名单里的全部，减去只给宿主读的事件流与截桌面的工具；按名字排序，发送顺序稳定。

        游戏主控态下常规隐藏 ``minecraft_report``（改由框架暴露的 ``framework_commentary`` 提交解说要点）；
        仅当存在待处置的遗留委派时，把 ``minecraft_report`` 以收窄后的按编号结单形态暴露给模型，
        结清后自动重新隐藏。非主控态保持完整形态。
        """
        if self._tool_registry is None:
            self._logger.warning("任务执行无 tool_registry：工具列表为空")
            return []
        excluded = set(_NOT_FOR_MODEL)
        legacy_delegations = self._pending_legacy_delegations() if self._in_lead_mode else []
        if self._in_lead_mode and not legacy_delegations:
            # 主控态由游戏侧自主推进且无遗留委派待结，隐藏 minecraft_report
            excluded.add("minecraft_report")
        specs = [spec for spec in self._tool_registry.list_tools(for_agent=self.name) if spec.full_name not in excluded]
        # 定义形状由工具域的 LLM 转换层统一生成（llm_defs），附上下文计量归属
        definitions = [
            function_definition(spec, self._tool_registry.category_of(spec.full_name))
            for spec in sorted(specs, key=lambda s: s.full_name)
        ]
        if self._in_lead_mode and legacy_delegations:
            pending_ids = [str(item["task_id"]) for item in legacy_delegations]
            definitions = [
                project_lead_report_definition(definition, pending_ids)
                if definition["name"] == "minecraft_report"
                else definition
                for definition in definitions
            ]
        for definition in definitions:
            if definition["name"] not in ("maicraft_execute", "maicraft_goal", "maicraft_observe"):
                continue
            # 请求身份属于宿主。模型只需选择目标和用途。
            schema = dict(definition.get("parameters") or {})
            props = dict(schema.get("properties") or {})
            for key in ("request_key", "owner_key", "target_key"):
                props.pop(key, None)
            if definition["name"] in ("maicraft_execute", "maicraft_observe"):
                props["photo_for"] = {
                    "type": "integer",
                    "minimum": 0,
                    "description": "拍照或看无标注画面时，QQ 委托填原便条编号，主动分享填 0，留空可在选片后决定。",
                }
            if definition["name"] == "maicraft_execute":
                props["reply_player"] = {
                    "type": "string",
                    "description": "单条公屏 chat 点名回复的游戏账号。宿主按近期游戏观察核实并补上原名，正文只写要说的话。全服交流省略该参数。",
                }
                props["work_role"] = {
                    "type": "string",
                    "enum": ["work", "interaction"],
                    "description": "顺手互动可标 interaction，受托做的互动仍属 work。默认归本件。",
                }
            elif definition["name"] == "maicraft_goal" and "operation" in props:
                props["operation"] = {"type": "string", "enum": ["get", "list", "pause", "resume", "answer", "cancel"]}
            definition["parameters"] = {**schema, "properties": props}
        return definitions
