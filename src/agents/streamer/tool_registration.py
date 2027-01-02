"""主播 Agent 工具簇：对外声明工具清单（审计口径）与启动期把 reply / 流程单 / 回忆 /
社交事实 / 更正 / 话题卡等 Provider 注册进 ToolRegistry。
"""

from __future__ import annotations

import inspect
from typing import (
    Any,
    Dict,
    Iterable,
    List,
)

from src.modules.tools import ToolSpec

from .tools.end_session_tool import EndSessionToolProvider
from .tools.rundown_tool import build_rundown_tool_provider
from .memory.recall import build_memory_recall_provider
from .tools.memory_correct import MemoryCorrectionToolProvider, build_memory_correct_tool_spec
from .tools.reply_tool import ReplyToolProvider
from .tools.social_fact import SocialFactToolProvider, build_social_fact_tool_spec
from .tools.talk_cards_tool import build_talk_cards_tool_provider
from .tools.working_note import WorkingNoteToolProvider, build_working_note_tool_spec


class StreamerToolRegistrationMixin:
    """工具清单：对外声明与注册。"""

    def list_tools(self) -> Iterable[ToolSpec]:
        """声明本 Agent 暴露的工具（审计核对口径，AgentManager.audit_tools）。

        只有真工具进声明：``streamer_reply``（注册 + 名单 ["streamer"]）。
        should_speak_proactively / parse_command 是代码直连的内部件，不是工具、
        不声明不注册（注册处生产侧声明判据）；rundown_control 由 rundown 注册项声明（provider
        ="rundown"，非本 Agent 名下）。

        前置启动窗口兜底：Provider 槽位在 ``__init__`` 里被置 None，直到
        ``_on_start → _register_tools`` 才实例化；此时回退到工厂函数构造
        spec（同一套定义，无事实源漂移）。
        """
        # 工作便签工具始终注册；社交事实与场内记忆更正工具只在对应仓储可用时注册，声明口径同注册口径
        extra: List[ToolSpec] = [build_working_note_tool_spec()]
        if self._social_fact_repo is not None:
            extra.append(build_social_fact_tool_spec())
        if self._memory_correction_repo is not None:
            if self._memory_correct_tool_provider is not None:
                extra.extend(self._memory_correct_tool_provider.list_tools())
            else:
                extra.append(build_memory_correct_tool_spec())
        if self._reply_provider is not None:
            return [*self._reply_provider.list_tools(), *extra]

        # 预启动窗口：Provider 尚未构造（Agent 已 register 但未 start）
        from .tools.reply_tool import build_reply_tool_spec

        return [build_reply_tool_spec(), *extra]

    def _register_tools(self) -> None:
        """构造 reply Provider；reply / rundown_control / memory_* 注册进 ToolRegistry。

        名单口径（注册处声明）：
        - ``streamer_reply``：LLM 可调的真工具，注册 + 名单 ``["streamer"]``
          （自己的工具填自己）；Planner 经 registry 统一调用，本回合发言要点
          随 ``ToolInvocation.attachment`` 传入（不经实例槽位）。
        - ``rundown_control``：注册（provider="rundown"，可见名单动态计算：
          主播恒可见，游戏主控态并入当前主控游戏 Agent——环节推进归当场主控）
          进 ToolRegistry，与其他工具同一路径被 Planner 调用；主控切换回调处
          经 ``refresh_provider_tools`` 刷新名单。
        - ``memory_recall``：回忆工具（provider="memory"，名单 ``["streamer"]``），
          台词/承诺/档案三个仓储都注入时才注册；没注册时工具清单里没有它，
          提示词里关于回忆工具的条款照常渲染。
        - ``streamer_social_fact``：登记游戏社交事实（provider="streamer"，名单 ``["streamer"]``），
          社交事实仓储注入时才注册；没注册时 Planner 的工具列表里没有它。
        """

        # reply tool（构造注入的替身复用不重建；缺省时构造——注册与 Planner 侧引用共用同一实例）
        if self._reply_provider is None:
            self._reply_provider = ReplyToolProvider(
                replier=self._replier,
                # 没有聊天仓储时历史仍由内存对话轮承载，回复器照样知道上一句说了什么
                history_provider=self._read_history_sync,
                rundown_text_provider=self._rundown_coord.build_text_sync,
                name_aliases_provider=self._lookup_player_aliases,
                # 近逐字复读守卫生成时点现读的比对样本（最近已说 + 已生成未出口的在途台词）
                repeat_guard_texts_provider=self._repeat_guard_texts,
                event_bus=self._event_bus,
            )
        # Planner 的 reply 调用经 registry；Provider 经 PlannerEnv 工厂迟解析，
        # 仅供引用/诊断（材料走 attachment）

        # proactive tool
        # 注册：reply 与 rundown_control（可见名单动态计算：主播恒可见，游戏主控态并入当前主控
        # 游戏 Agent）；经基类入口登记归属，stop 路径逐一摘除（disable/重建不留残留工具）
        if self._tool_registry is not None:
            self.register_tool_provider(self._reply_provider, registry=self._tool_registry)
            self.register_tool_provider(
                WorkingNoteToolProvider(self._working_note),
                registry=self._tool_registry,
            )
            # streamer_end_session：只在准备下播中对主播可见（可见名单 list_tools 现算），
            # 执行体二次校验状态，登记"本轮收场后结束"请求
            self._end_session_tool_provider = EndSessionToolProvider(
                wrapup_active_provider=self._is_wrapup_in_progress,
                on_end_requested=self._request_wrapup_end,
            )
            self.register_tool_provider(self._end_session_tool_provider, registry=self._tool_registry)
            registered = "streamer_reply / streamer_note / streamer_end_session / rundown_control"
            self._rundown_tool_provider = build_rundown_tool_provider(
                self._rundown_coord.tool_provider,
                lead_agent_provider=self._active_game_lead_agent,
            )
            self.register_tool_provider(self._rundown_tool_provider, registry=self._tool_registry)
            # 回忆工具：她说过的话、档案行、不针对具体人的承诺、本场观众弹幕（唯一的回忆工具）
            if self._memory_recall is not None:
                recall_kwargs: Dict[str, Any] = {}
                # 当回忆工具工厂支持扩展可见名单时，动态传入具备自主领航能力的游戏 Agent 查询回调（零硬编码游戏名）
                if "extra_visible_agents" in inspect.signature(build_memory_recall_provider).parameters:
                    recall_kwargs["extra_visible_agents"] = (
                        self._lead_coordinator.lead_capable_agents if self._lead_coordinator is not None else None
                    )
                self.register_tool_provider(
                    build_memory_recall_provider(self._memory_recall, **recall_kwargs),
                    registry=self._tool_registry,
                )
                registered += " / memory_recall"
            if self._social_fact_repo is not None:
                self.register_tool_provider(
                    SocialFactToolProvider(
                        repo=self._social_fact_repo,
                        session_provider=self._current_session_pk,
                        game_scope_provider=self._social_game_scope,
                        on_written=self._wake_memory_indexer,
                        recent_sessions_provider=self._recent_two_session_bounds,
                    ),
                    registry=self._tool_registry,
                )
                registered += " / streamer_social_fact"
            if self._memory_correction_repo is not None:
                self._memory_correct_tool_provider = MemoryCorrectionToolProvider(
                    correction_repo=self._memory_correction_repo,
                    session_provider=self._current_session_pk,
                    brief_archive_ids_provider=lambda: self._memory_brief_archive_ids,
                    commitments_repo=self._commitments_repo,
                    archive_repo=self._archive_repo,
                    event_repo=self._event_repo,
                    game_player_repo=self._game_player_repo,
                    chat_repo=self._chat_repo,
                    overview_provider=lambda: getattr(self._planner, "last_overview_text", ""),
                    on_written=self._refresh_memory_brief,
                    lead_agent_provider=self._active_game_lead_agent,
                    maigo_agent_view=self._maigo_agent_view,
                )
                self.register_tool_provider(
                    self._memory_correct_tool_provider,
                    registry=self._tool_registry,
                )
                registered += " / streamer_memory_correct"
            if self._topic_deck is not None:
                self.register_tool_provider(
                    build_talk_cards_tool_provider(self._topic_deck),
                    registry=self._tool_registry,
                )
                registered += " / talk_draw_cards"
            if self._maigo_agent_view is not None and bool(getattr(self._maigo_agent_view, "expose_tools", False)):
                # 可选依赖延迟加载：MaiGO 工具透出是可关的能力，只在开关打开时才拉起 maigo_sync 依赖链
                from src.modules.maigo_sync.tools import MaiGOToolProvider

                self._maigo_tool_provider = MaiGOToolProvider(
                    self._maigo_agent_view,
                    lead_agent_provider=self._active_game_lead_agent,
                )
                self.register_tool_provider(self._maigo_tool_provider, registry=self._tool_registry)
                registered += " / maigo_update_note / maigo_post_to_group / maigo_check_messages"
            self._logger.info(f"StreamerAgent 工具已注册：{registered}（名单 [streamer]）")
