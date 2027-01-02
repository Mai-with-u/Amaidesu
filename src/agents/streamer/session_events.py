"""主播 Agent 场次事件簇：订阅事件族（room.message / room.state / game / live / core.startup）、
开播与下播回调、断线续播重放（递话 / 未结便条 / 玩家聊天 / 礼物 / 已聊话题 / 委派认领）、
准备下播两相回调，以及下播收尾编排（等队尾播完 → 本场整理 → 记录器清理 → 概览与跨端签入）。
"""

from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime
from typing import (
    List,
    Optional,
    Tuple,
)

from src.agents.streamer.delegation_posture import (
    DelegationPosture,
    posture_of_delegation_record,
    was_queued,
)
from src.modules.agents.base import AgentState
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.core import CoreStartupPayload
from src.modules.events.payloads.live import (
    LiveEndedPayload,
    LiveStartedPayload,
    MaintenanceStatePayload,
    WrapupStatePayload,
)
from src.modules.events.payloads.game import GamePayload
from src.modules.events.payloads.body import BodyEventPayload
from src.modules.events.payloads.game_chat import GameChatPayload, GameSelfChattedPayload
from src.modules.events.payloads.agents import AgentLeadSuggestionPayload
from src.modules.events.payloads.tasks import TaskChangedPayload
from src.modules.events.payloads.tool_result import ToolResultPayload
from src.modules.maigo_sync.checkin_payload import SessionArtifacts
from src.modules.utils.task_utils import spawn_background_task
from src.modules.utils.time_utils import now_ms
from src.modules.events.payloads.room import RoomMessagePayload
from src.modules.events.payloads.room_state import RoomStateWatchedPayload

from .session_scope import ClosingSession
from .memory.recall import RecallEntry
from .delegation_workbench import PLANNER_CALL_SOURCE
from .planner_render import Intent
from .trigger_cause import (
    TriggerCause,
    TriggerKind,
    TriggerSource,
    TriggerWrapupPhase,
)

from .round_context import (
    _REMINDER_QUEUE_MAX,
    _ROUND_WRAPUP_END_REQUESTED,
)
from .game_events import _game_chat_line, self_mention_word

# 续播重放递话的回扫上界（毫秒）：在窗口内找"上一次 core.startup"确定上一进程
# 窗口下界；找不到时退回扫描窗起点。正常重启间隔远小于该值，只是防扫描拖成灾
_PROMPT_REPLAY_SCAN_MS = 24 * 60 * 60 * 1000

# 续播只重放上一进程结束前这么久之内收到、又还没送进决策回合的递话（毫秒）：
# 更早的运营指令多半已经过时，重放出来让她照着做比丢了更糟
_PROMPT_REPLAY_RECENT_MS = 10 * 60 * 1000

# 下播整理前、Agent 停止前等播放队列播完队尾的上限（毫秒）。她最后几句（道别、"下次继续……"）
# 常排在队尾，先等它们播出去；TTS 卡住时等满这么久就照常往下走，不挡下播整理与停机
_SPEECH_TAIL_WAIT_MS = 30_000

# 下播收尾等本场整理跑完的上限（毫秒）：整理很慢时也放手执行清理，不让合规删除被模型拖住
_STREAM_END_SETTLE_WAIT_MS = 300_000

# 下播收尾等最后几句台词写库落完的上限（毫秒）
_STREAM_END_WRITE_WAIT_MS = 15_000

# 等待游戏侧收尾宣告的轮询粒度（秒）：到点重查准备下播是否仍在进行（取消/场次结束即中止等待）
_GAME_WRAPUP_ANNOUNCEMENT_POLL_S = 1.0

# 续播重放游戏公屏时的身边距离门槛（格）：超出此距离且未点名主播的玩家发言视作远处旁听，不灌入规划器
_RESUME_REPLAY_NEARBY_DISTANCE = 24.0

# 便条编号在建议正文里的出现形态（lead_mode 送达文本的统一开头："便条 #N（某人拜托）：…"）
_NOTE_ID_RE = re.compile(r"便条 #(\d+)")

# 便条结单回执事件名：ToolRegistry 每次工具调用完成发 tool.result.<provider>_<工具名>，
# maigo 工具包的 update_note 即此名；续播重放按它对账哪些便条重启前已经结单
_MAIGO_UPDATE_NOTE_RESULT_EVENT = "tool.result.maigo_update_note"


def closing_session_of(payload: LiveEndedPayload) -> ClosingSession:
    """从 live.ended 载荷取出正在结束的那一场：编号、类型，开播时刻由结束时刻减时长推得。"""
    started_at_ms = payload.ended_at_ms - payload.duration_ms if payload.duration_ms is not None else None
    return ClosingSession(
        live_session_id=payload.live_session_id,
        kind=payload.kind,
        started_at_ms=started_at_ms,
    )


class StreamerSessionEventsMixin:
    """场次事件：事件订阅、开播/下播回调、续播重放与下播收尾。"""

    def _subscribe_events(self) -> None:
        """订阅 room.message.* + room.state.* + game.* + live.* 事件（语义域事件）。"""
        if self._event_bus is None:
            return
        # room.message 全族（danmaku/gift/super_chat/guard）共用同一回调：
        # 按载荷自身 message_type 走 handle_message 统一入口，付费类型由
        # 强制触发判定（类型集合归属，非 importance 数值）
        for event_name in (
            CoreEvents.ROOM_MESSAGE_DANMAKU,
            CoreEvents.ROOM_MESSAGE_GIFT,
            CoreEvents.ROOM_MESSAGE_SUPER_CHAT,
            CoreEvents.ROOM_MESSAGE_GUARD,
        ):
            self._event_bus.on(
                event_name,
                self._on_room_message_received,
                model_class=RoomMessagePayload,
            )
        # 进房（room.message.enter）：只记 RoomState 的进房名单（活跃度行的
        # 欢迎原料），不是对话消息——不进决策缓冲、不触发决策回合
        self._event_bus.on(
            CoreEvents.ROOM_MESSAGE_ENTER,
            self._on_room_enter,
            model_class=RoomMessagePayload,
        )
        # 点赞（room.message.like）：只记 RoomState 的点赞窗口（态势快照的
        # like_count_60s 数据源），不是对话消息——不进决策缓冲、不影响热度分级
        self._event_bus.on(
            CoreEvents.ROOM_MESSAGE_LIKE,
            self._on_room_like,
            model_class=RoomMessagePayload,
        )
        # 房间状态流（room.state.*）：观看数等统计推送只更新 RoomState 快照
        # （后台记录数据源），不是对话消息——不进决策缓冲、不影响热度
        self._event_bus.on(
            CoreEvents.ROOM_STATE_WATCHED_COUNT,
            self._on_room_state_watched,
            model_class=RoomStateWatchedPayload,
        )
        # 直播画面不在此订阅：决策回合挂帧查询式读图像暂存的 latest 槽位（见 _latest_live_frame）
        # 游戏事件（三通道）：游戏 Agent（如 MinecraftAgent）emit game.*
        # → 主播侧入待写队列，决策回合边界批量追加进对话时间线（按 payload.game
        # 过滤可扩展到多游戏）
        self._event_bus.on(
            CoreEvents.GAME_MILESTONE,
            self._on_game_event,
            model_class=GamePayload,
        )
        self._event_bus.on(
            CoreEvents.GAME_ATTENTION_REQUIRED,
            self._on_game_event,
            model_class=GamePayload,
        )
        # 游戏异常也进事件行（如"无法执行目标：LLM 未注入"）——否则主播不知命令失败
        self._event_bus.on(
            CoreEvents.GAME_ERROR,
            self._on_game_event,
            model_class=GamePayload,
        )
        # 游戏主动上报（交付总结/升级决策）——追加进历史并兼作"是否回提示词"的决策数据源
        self._event_bus.on(
            CoreEvents.GAME_REPORT,
            self._on_game_event,
            model_class=GamePayload,
        )
        # 身体侧近况（AI 玩家遭遇：被袭击/死亡/重生/紧急反应）——采集器分类后的事件，
        # 与上面的 game.* 事件分两条线（行标签区分）；通配订阅覆盖 8 类，按 payload.kind 便于扩展
        self._event_bus.on(
            CoreEvents.GAME_BODY_WILDCARD,
            self._on_body_event,
            model_class=BodyEventPayload,
        )
        # 游戏里的聊天（采集器滤掉了 AI 自己的回显）：玩家搭话促发一轮决策，系统消息只作参考
        self._event_bus.on(
            CoreEvents.GAME_CHAT_WILDCARD,
            self._on_game_chat,
            model_class=GameChatPayload,
        )
        # 她自己在游戏公屏打出去的话（游戏那一面自己开口的也在内）：进时间线，她知道自己在游戏里说过什么
        self._event_bus.on(
            CoreEvents.GAME_SELF_CHATTED,
            self._on_self_chatted,
            model_class=GameSelfChattedPayload,
        )
        # provider 型目标的终态（task.changed，不过滤发起方）：游戏 Agent 自己发起的目标成败结果
        # 一出就唤醒下一轮。基类默认订阅按"发起方==自己"过滤，游戏 Agent 发起的目标进不来；
        # 委派型（source=agent）终态不在此列，仍走基类的发起方过滤订阅
        self._event_bus.on(
            CoreEvents.TASK_CHANGED,
            self._on_provider_task_terminal,
            model_class=TaskChangedPayload,
        )
        # 场次边界事件：开播放行主动发言，下播收闸（开场白属于场次，不属于进程）
        self._event_bus.on(
            CoreEvents.LIVE_STARTED,
            self._on_live_started,
            model_class=LiveStartedPayload,
        )
        # 准备下播两事件：各触发一轮强制决策（进入轮与取消轮情境不同）；订阅侧
        # 只镜像状态位，事实源在场次管理器
        self._event_bus.on(
            CoreEvents.LIVE_WRAPUP_STARTED,
            self._on_wrapup_started,
            model_class=WrapupStatePayload,
        )
        self._event_bus.on(
            CoreEvents.LIVE_WRAPUP_CANCELLED,
            self._on_wrapup_cancelled,
            model_class=WrapupStatePayload,
        )
        # 直播中临时维护：进入时暂停决策，结束时恢复并发一句"回来了"
        self._event_bus.on(
            CoreEvents.LIVE_MAINTENANCE_STARTED,
            self._on_maintenance_started,
            model_class=MaintenanceStatePayload,
        )
        self._event_bus.on(
            CoreEvents.LIVE_MAINTENANCE_ENDED,
            self._on_maintenance_ended,
            model_class=MaintenanceStatePayload,
        )
        self._event_bus.on(
            CoreEvents.LIVE_ENDED,
            self._on_live_ended,
            model_class=LiveEndedPayload,
        )
        # 进程启动完成（core.startup 在组件装配完成后发，本 Agent 已在订阅位）：
        # 记下本进程启动时刻，续播重放以它为界划上一进程窗口
        self._event_bus.on(
            CoreEvents.CORE_STARTUP,
            self._on_core_startup,
            model_class=CoreStartupPayload,
        )
        self._logger.info(
            "StreamerAgent 已订阅 room.message.danmaku|gift|super_chat|guard|enter / room.state.watched_count"
            " / game.* / game.body.* / game.chat.* / game.self.chatted / task.changed(provider 终态)"
            " / live.started|ended / core.startup"
        )

    async def _on_core_startup(
        self,
        event_name: str,
        payload: CoreStartupPayload,
        source: str,
    ) -> None:
        """``core.startup`` 回调：更新本进程启动时刻（续播重放的进程窗口边界）。

        启动事件的载荷不带时刻字段，按回调执行时的当前时刻记。
        """
        del event_name, source
        self._startup_ms = self._clock()
        self._startup_event_id = payload.id

    async def _on_live_started(
        self,
        event_name: str,
        payload: LiveStartedPayload,
        source: str,
    ) -> None:
        """live.started 回调：开播，放行主动发言，重置本场状态、拼第一份记忆摘要并先评估动态主从。

        断线续播场（``resumed=True``）是新场开播的减法：不清场（当场的对话
        历史在库里，按场次主键接着读）、先还原流程单实例快照让中断的进度
        接着跑（还原失败退化为从头起算）、重放上一进程未消费素材并认领未交付委派，
        随后先评估动态主从交接，再排一轮接回发言自然接上刚才聊到的内容——续播
        接回轮运行时主控归属已落位，避免在主播态抢跑委派后随即交权搁回待办。
        """
        del event_name, source
        resumed = payload.resumed
        # 在首个 await 之前锁定续播重放的诊断流截止时刻：既早于采集器拉取新事件，又兼容开机后手动续播，
        # 防止后续 await 期间 core.startup 到达推进 _startup_ms 把本进程新事件混入上一进程重放窗口
        replay_cutoff_ms = min(self._startup_ms, self._clock())
        # 标记开播初始化进行中：避免并发到达的候选游戏就绪通知抢在流程单恢复与记忆摘要刷新前触发半成品交权
        self._live_guard.begin_live_start()
        # 新场开播时维护位归零：上一场若停在维护态，新场不从维护态起步
        self._maintenance_active = False
        try:
            # 开播计数先加：上一场的下播回调若还在等道别那一轮，跑完后据此知道已经换场、不再清场
            self._live_guard.advance_epoch()
            self._live_active = True
            # 开播装定规划器抑制窗：开场第一句归解说要点通道，窗口内计划复述类自醒被丢弃
            self._arm_opening_planner_suppression()
            # 新开场开启【上次收尾】头两窗闸门，放在第一个 await 之前，避免开窗循环抢在初始化前读到旧状态；
            # 断线续播是同一场接回，不作为新开场重复灌上一场收尾
            self._opening_wrapup_active = not resumed
            self._opening_wrapup_windows = 0
            # 上一场的下播回调还在收尾（道别那一轮在等模型）时，内存里这份备忘录是上一场的
            # 工作笔记（每次写入都已落进上一场的场次行），不是开播前写下的：当场清掉、不带进
            # 新场次。放在第一个 await 之前，新场次的第一轮决策开窗时读到的已经是空备忘录
            if self._mouth is not None:
                self._mouth.reset()
            # 断线续播先把流程单实例快照还原进状态机（启动时装载的是 armed 空单，
            # 那时场次还没接回、崩溃恢复必然落空）：还原成功后计时锚点非空，下面
            # begin 被结构化拒绝，中断的流程单接着跑；还原失败（无快照/不匹配）
            # 保持 armed，begin 照常起算，退化为从头跑
            if resumed:
                await self._rundown_coord.resume_restore()
                await self._restore_interrupted_delegations_to_task_records(int(payload.live_session_id))
            # 流程单开播起算：armed（已装载待开播）→ running，双锚点 = 开播时刻。
            # 已起算的场（崩溃恢复的进行中/已完成）被结构化拒绝，保持现态静默忽略；
            # begin 经 on_changed 置位 proactive pending——开场白信号在开播时刻才置
            reject = self._rundown_coord.begin(by="system")
            if reject is not None:
                self._logger.debug(f"开播起算流程单跳过（{reject.reason}）：流程单已在进行中")
            # 开播后对话改由 live_chat 记录；开播前的调试闲聊不混进这一场的历史。
            # 续播场不清场：当场对话历史在库里按场次主键接着读，内存本来就空；手头的
            # 事、补充要求、已聊话题同样只属于"上一场"，续播场没有上一场，一并保留
            if not resumed:
                await self._scope.begin_session()
                # 手头的事、补充要求、已聊话题只属于上一场：开播清空，新的一场不从"两小时前在游戏里
                # 开始做某事"接着说（上一场下播时游戏侧已结算委派）
                self._planner.workbench.reset()
                # 游戏里找她的玩家条目、游戏那边的流水同样只属于上一场：留几分钟的那份不带进新场次
                self._planner.reset_player_notes()
                self._working_note.clear()
                self._game_side.reset()
                self._room_state.reset_session()
                self._spoken_log.reset()
                self._pending_operator_notes.clear()
                self._talk_workbench.sync_segment(None, [])
                self._talk_workbench.clear_viewer_tangent()
                self._talk_workbench.consume_interrupted_tail()
                if self._task_records is not None:
                    self._task_records.clear_provider_outcomes()
            # 按场次类型先拼第一份记忆摘要（正式场接正式场、彩排场接彩排场）；此后每回合按表快照重渲。
            # 上一场若还没整理完，补整理排到后台跑，不阻塞开播；跑完后的下一个决策回合自然重渲出
            # 新记忆摘要，这期间记忆摘要退化为更早一场的档案
            self._sync_current_saves()
            if self._maigo_lifecycle is not None:
                try:
                    await self._maigo_lifecycle.ensure_checked_out(payload, save_id=self._primary_save_id())
                except Exception as exc:  # noqa: BLE001 - 跨端签出失败不阻断开播主链路
                    self._logger.warning(f"MaiGO 开播签出异常（降级为单机记忆）: {exc}", exc=exc)
            await self._refresh_memory_brief(kind=payload.kind, announce=True)
            self._settle_pending_before_brief()
            # 线索推送的计数与回执追踪只在本场内有效，开播先清零
            if self._memory_cues is not None:
                self._memory_cues.reset()
            # 游戏活动也随场次重置：游戏承诺线索只看这一场"正在玩"什么，上一场的事件不带过来
            self._game_activity_ms.clear()
            self._session_games.clear()
            self._reset_commentary_state()
            await self._cancel_enter_welcome_task()
            self._last_silence_nudge_ms = None
            # 仅在当前未处于游戏主控态时清空进入锚点，防止合法主控的冷场兜底基线被清零
            if not self._is_game_lead_active():
                self._game_lead_entered_ms = None
            if resumed:
                self._logger.info(f"场次已续播（id={payload.live_session_id}）：中断场接回，主动发言放行")
                # 先从诊断事件流划出上一进程的时间段，递话、玩家聊天与已聊话题共用入口锁定的 replay_cutoff_ms 上界
                previous_window = self._previous_process_window(end_ms=replay_cutoff_ms)
                # 续播重放递话：上一进程里还没送进决策回合的运营留言随重启丢了，从诊断事件流
                # 补进提醒队列——接回那一轮（或下一轮）以【运营提醒】送达，必达跨重启
                self._replay_prompts_from_event_log(previous_window, end_ms=replay_cutoff_ms)
                # 续播重放玩家聊天：上一进程最后一轮决策之后玩家在游戏里说的话她还没接，
                # 回读后暂存一次性缓冲，下个决策轮注入参考段（消费后不重复）
                self._load_resume_chat_replay(previous_window, end_ms=replay_cutoff_ms)
                # 续播重放礼物：她最后一轮发言之后刚收到、还没来得及致谢的礼物随重启丢了，
                # 回读后暂存一次性缓冲，下个决策轮注入参考段（消费后不重复）
                self._load_resume_gift_replay(previous_window, end_ms=replay_cutoff_ms)
                # 续播重放未结便条：上一进程送达主控游戏、还没结单的跨端便条按结单回执对账后补进提醒队列
                self._replay_open_notes_from_event_log(previous_window, end_ms=replay_cutoff_ms)
                # 续播接回已聊话题：本场前面几个进程里说出口的那几轮按先后重新记进打算列表，
                # 早先讲过的段子（"更早聊过"）不随重启忘掉
                self._restore_spoken_topics(payload.live_session_id, payload.started_at_ms, end_ms=replay_cutoff_ms)
                # 续播认领委派：这一场重启前我派的、没交付完的那件记回手头的事并标成被打断，接回那一轮就看得到
                await self._restore_interrupted_delegations(payload.live_session_id)
            else:
                self._logger.info(f"场次已开启（id={payload.live_session_id}）：主动发言放行")
            # 流程单、存档与记忆摘要均就绪后，先评估动态主从（首段或续播所在环节为游玩环节且游戏就绪时
            # 立即交权），再跑续播接回轮。留在 live_start 守卫内执行：既确保初始化期间并发就绪通知与流程单
            # 变更不会抢在存档/记忆摘要就绪前提前交权，也防止重放递话唤醒的 flush 循环在交权或接回轮 await
            # 期间并发抢跑开轮；_sync_lead_mode 自身不检查 is_live_starting，在此调用正常生效
            try:
                await self._sync_lead_mode(reason="live_started")
            except Exception as exc:  # noqa: BLE001 - 主控交接评估异常不阻断开播与续播接回轮
                self._logger.exception(f"场次 {payload.live_session_id} 开播主控评估出错: {exc}")
            if resumed:
                # 断线续播的接回发言窗：从刚才聊到的地方自然接回，不提中断与恢复
                # （TriggerKind.RESUME 情境文案管内容），不打断流程单、不重新开场。await 形态同道别窗：本回调
                # 由事件总线的后台任务驱动，保证这一轮赶在事件订阅存活的窗口内完整走完
                try:
                    await self._execute_round(
                        [],
                        forced=True,
                        trigger_cause=TriggerCause(kind=TriggerKind.RESUME, source=TriggerSource.LIVE_START),
                        proactive=True,
                    )
                except Exception as exc:  # noqa: BLE001 - 接回发言失败不挡续播链路
                    self._logger.exception(f"场次 {payload.live_session_id} 的续播接回那一轮出错: {exc}")
        finally:
            self._live_guard.end_live_start()

    async def _restore_interrupted_delegations(self, live_session_id: int) -> None:
        """续播认领：这一场每个游戏里我最后派的那件，若是重启前受理、没交付完，就记回手头的事并标成被打断。

        重启后内存里的手头的事是空的，游戏那边也不会接着做原来的活：不记回来，她以为手上没事，
        观众问起答不上；记回来，【我手头在游戏里做的事】写着"重启前在做这件事，被打断了，做到哪
        不确定"，并明示重启后还没重新委派、游戏那边没有这件活，让她重新委派或用结单结掉这件。
        只读委派记录：库里那件记成被打断由存储落库器在启动时写，这里不写库。两边不分先后：
        库里已记成被打断的、还挂着受理的（落库器还没收尾）都算。只认我自己派的（运营在 WebUI
        直派的调试指令不是她手头的事），也只看这一场（别的场次的事不带进来）。
        认领失败只省掉这一步，不挡续播。
        """
        if self._event_repo is None or not live_session_id:
            return
        try:
            records = await self._event_repo.list_session_delegations(live_session_id=live_session_id)
        except Exception as exc:  # noqa: BLE001 - 认领失败只少一条手头的事，不挡续播
            self._logger.warning(f"续播读委派记录失败（手头的事不标被打断）: {exc}", exc=exc)
            return
        # 按受理先后筛选我派出的在途单：原本处于待办排队的单留在待办看板，不覆盖真正重启前在做的主任务；
        # 同一游戏若存在多条未标排队的存量中断行，取最早处于在做的第一条而非后面排队的待办
        claimed_games: set[str] = set()
        for record in records:
            if record.initiator != PLANNER_CALL_SOURCE or record.started_ms >= self._startup_ms:
                continue
            if posture_of_delegation_record(record) not in (DelegationPosture.IN_HAND, DelegationPosture.INTERRUPTED):
                continue
            if was_queued(record):
                continue
            # 现场归属由执行者恢复。身份尚未确认时不能用上一进程的委派替它认领。
            if self._task_records is not None and self._task_records.restores_own_tasks(record.game):
                continue
            if record.game in claimed_games:
                continue
            claimed_games.add(record.game)
            self._planner.workbench.restore_interrupted(
                record.game, instruction=record.instruction, task_id=record.task_id, at_ms=record.started_ms
            )
            self._logger.info(f"续播认领：{record.game} 重启前的委派 {record.task_id} 记回手头的事，标成被打断")

    def _previous_process_window(self, *, end_ms: Optional[int] = None) -> Optional[Tuple[int, int]]:
        """上一进程在诊断事件流里的时间段：（它的 core.startup 时刻, 它最后一条记录的时刻）。

        起点是 ``cutoff_ms`` 前最近的一条 core.startup（本进程自己那条按事件 id 排除）；
        回扫窗内找不到时退回回扫窗起点。终点取这段里最后一条落盘记录——崩溃不发
        core.shutdown，这是能拿到的最接近"上一进程结束"的时刻；本进程装配期的
        记录也落在 core.startup 之前，混进来时终点偏向本进程启动，重放窗口只会更窄。
        诊断流缺席（目录缺失/没有记录）返回 None，重放降级为不做。
        """
        cutoff_ms = self._startup_ms if end_ms is None else end_ms
        scan_start_ms = cutoff_ms - _PROMPT_REPLAY_SCAN_MS
        startups = [
            row
            for row in self._event_log_reader.read_records(
                event_name=CoreEvents.CORE_STARTUP,
                start_ms=scan_start_ms,
                end_ms=cutoff_ms,
            )
            if not self._startup_event_id or row.get("id") != self._startup_event_id
        ]
        prev_startup_ms = int(startups[-1]["timestamp_ms"]) if startups else scan_start_ms
        prev_end_ms = self._event_log_reader.latest_record_ms(start_ms=prev_startup_ms, end_ms=cutoff_ms)
        if prev_end_ms is None:
            return None
        return prev_startup_ms, prev_end_ms

    def _replay_prompts_from_event_log(
        self,
        previous_window: Optional[Tuple[int, int]],
        *,
        end_ms: Optional[int] = None,
    ) -> None:
        """续播重放递话：上一进程结束前收到、却没来得及送进决策回合的递话补回提醒队列。

        核对口径是"收到 − 已送达"：按时间先后走一遍 streamer.prompt_received 与
        streamer.prompt_delivered，送达一条就划掉最早一条同文的收到记录，剩下的才是
        重启时还压在队列里的。只看上一进程结束前 ``_PROMPT_REPLAY_RECENT_MS`` 之内收到的；
        超过队列余量时留最新的几条，按收到先后入队；与当前队列或彼此同文的只补一次。
        重放是尽力而为的补偿：诊断流缺席降级为不重放，不抛错阻断续播。
        """
        if previous_window is None:
            return
        cutoff_ms = self._startup_ms if end_ms is None else end_ms
        prev_startup_ms, prev_end_ms = previous_window
        since_ms = max(prev_startup_ms, prev_end_ms - _PROMPT_REPLAY_RECENT_MS)
        rows = [
            row
            for event_name in (CoreEvents.STREAMER_PROMPT_RECEIVED, CoreEvents.STREAMER_PROMPT_DELIVERED)
            for row in self._event_log_reader.read_records(event_name=event_name, start_ms=since_ms, end_ms=cutoff_ms)
        ]
        # 收到与送达合在一起按时刻排：送达只能划掉它之前收到的那几条
        rows.sort(key=lambda row: int(row.get("timestamp_ms", 0)))
        pending: list[str] = []
        for row in rows:
            data = row.get("data")
            if not isinstance(data, dict):
                continue
            if row.get("event_name") == CoreEvents.STREAMER_PROMPT_RECEIVED:
                content = str(data.get("content", "")).strip()
                if content:
                    pending.append(content)
                continue
            for delivered in data.get("contents") or []:
                delivered_text = str(delivered).strip()
                if delivered_text in pending:
                    pending.remove(delivered_text)
        # 从最新往回挑，直到队列余量用完；同文只补一次，已在当前队列里的不补
        room = _REMINDER_QUEUE_MAX - len(self._reminder_queue)
        seen = set(self._reminder_queue)
        chosen: list[str] = []
        for content in reversed(pending):
            if content in seen:
                continue
            seen.add(content)
            if len(chosen) >= room:
                self._logger.warning("续播重放递话时提醒队列余量不足，更早的几条递话不再重放")
                break
            chosen.append(content)
        if not chosen:
            return
        # 挑的时候是从新到旧，入队按收到先后
        self._reminder_queue.extend(reversed(chosen))
        self._logger.info(f"续播重放：已把上一进程没送出去的 {len(chosen)} 条递话补进提醒队列")
        self._flush_kick.set()

    def _replay_open_notes_from_event_log(
        self,
        previous_window: Optional[Tuple[int, int]],
        *,
        end_ms: Optional[int] = None,
    ) -> None:
        """续播重放未结便条：上一进程里送达主控游戏、重启前还没结单的跨端便条补回提醒队列。

        对账口径是"建议 − 结单回执"：``agent.lead.suggestion``（正文带"便条 #N"编号的即一条便条
        的送达记录）逐条登记候选，``tool.result.maigo_update_note`` 执行成功且 status 为
        done/deferred 的按编号结掉；剩下的说明重启时她还没结。纯想法类建议（source=group_idea）
        不属便条、没有编号也不用结单，跳过；被拒收的建议当时已回落递话队列，归递话重放管，同样跳过。
        未结的补进提醒队列——走递话重放同一条通道，提醒队列取空时的送达留痕
        （streamer.prompt_delivered）自带，送进决策回合后不会在下次重启重复重放。
        与当前队列或彼此同文的只补一次，超过队列余量时留最新的几条。
        重放是尽力而为的补偿：诊断流缺席降级为不重放，不抛错阻断续播。
        """
        if previous_window is None:
            return
        cutoff_ms = self._startup_ms if end_ms is None else end_ms
        prev_startup_ms, _prev_end_ms = previous_window
        try:
            suggestions = self._event_log_reader.read_records(
                event_name=CoreEvents.AGENT_LEAD_SUGGESTION, start_ms=prev_startup_ms, end_ms=cutoff_ms
            )
            receipts = self._event_log_reader.read_records(
                event_name=_MAIGO_UPDATE_NOTE_RESULT_EVENT, start_ms=prev_startup_ms, end_ms=cutoff_ms
            )
        except Exception as exc:  # noqa: BLE001 - 重放是尽力而为，读不了诊断流就不重放
            self._logger.warning(f"续播读不了诊断事件流，未结便条不重放: {exc}", exc=True)
            return
        # 结单回执按编号登记：执行成功且 status 为 done/deferred 才算已结
        closed_ids: set[int] = set()
        for row in receipts:
            data = row.get("data")
            if not isinstance(data, dict):
                continue
            try:
                payload = ToolResultPayload.model_validate(data)
            except ValueError as exc:
                self._logger.debug(f"续播重放跳过一条无法解析的便条结单回执: {exc}", exc=True)
                continue
            if payload.status != "success":
                continue
            # 带图请求可能只完成入队。只有旧回执没有状态时才沿用请求参数。
            note_status = str(payload.result.get("status") or payload.arguments.get("status") or "").strip().lower()
            try:
                sig_id = int(payload.arguments.get("signal_id"))
            except (TypeError, ValueError):
                continue
            if sig_id > 0 and note_status in ("done", "deferred"):
                closed_ids.add(sig_id)
            elif payload.arguments.get("status") == "correct" and note_status == "accepted":
                closed_ids.discard(sig_id)
        # 按时间先后登记候选：同一编号只登记最早的一条送达记录，编好号的即视为便条
        replayed: list[str] = []
        claimed: set[int] = set()
        for row in suggestions:
            data = row.get("data")
            if not isinstance(data, dict):
                continue
            try:
                payload = AgentLeadSuggestionPayload.model_validate(data)
            except ValueError as exc:
                self._logger.debug(f"续播重放跳过一条无法解析的主控建议记录: {exc}", exc=True)
                continue
            if payload.source == "group_idea" or not payload.accepted:
                continue
            content = payload.content.strip()
            note_ids = {
                nid
                for nid in (int(m.group(1)) for m in _NOTE_ID_RE.finditer(content))
                if nid > 0 and nid not in closed_ids and nid not in claimed
            }
            if not note_ids:
                continue
            claimed.update(note_ids)
            replayed.append(f"[重启前收到、还没结案的便条] {content}")
        # 从最新往回挑，直到队列余量用完；同文只补一次，已在当前队列里的不补
        room = _REMINDER_QUEUE_MAX - len(self._reminder_queue)
        seen = set(self._reminder_queue)
        chosen: list[str] = []
        for text in reversed(replayed):
            if text in seen:
                continue
            seen.add(text)
            if len(chosen) >= room:
                self._logger.warning("续播重放未结便条时提醒队列余量不足，更早的几条便条不再重放")
                break
            chosen.append(text)
        if not chosen:
            return
        # 挑的时候是从新到旧，入队按送达先后
        self._reminder_queue.extend(reversed(chosen))
        self._logger.info(f"续播重放：已把上一进程还没结单的 {len(chosen)} 条便条补进提醒队列")
        self._flush_kick.set()

    def _restore_spoken_topics(
        self,
        live_session_id: int,
        started_at_ms: int,
        *,
        end_ms: Optional[int] = None,
    ) -> None:
        """续播接回已聊话题：本场在前面几个进程里说出口的那几轮，按先后重新记进打算列表。

        已聊话题（最近几轮与"更早聊过"）只在内存里，程序重启后整份没了，续播场她会把这一场
        早先讲过的段子又当新话题讲。本场每轮决策都写进了诊断事件流（planner.decision，带话题短名、
        话题摘要、指引和说出口的台词），按场次编号挑出说出口的那几轮依次重放：最近几轮放满后更早的
        自然挪进"更早聊过"，和没重启时同一套规则。开播时刻不早于截止时刻时（载荷没带原场次的
        开播时刻）退回回扫窗起点。诊断流缺席或读不了时降级为不接回，不阻断续播。
        """
        cutoff_ms = self._startup_ms if end_ms is None else end_ms
        start_ms = started_at_ms if 0 < started_at_ms < cutoff_ms else cutoff_ms - _PROMPT_REPLAY_SCAN_MS
        try:
            rows = self._event_log_reader.read_records(
                event_name=CoreEvents.PLANNER_DECISION, start_ms=start_ms, end_ms=cutoff_ms
            )
        except Exception as exc:  # noqa: BLE001 - 接回是尽力而为，读不了诊断流就不接回
            self._logger.warning(f"续播读不了诊断事件流，已聊话题不接回: {exc}", exc=True)
            return
        restored = 0
        for row in rows:
            data = row.get("data")
            if not isinstance(data, dict) or data.get("live_session_id") != live_session_id:
                continue
            # 只接回说出口的那几轮：没开口、表达失败的不算聊过
            speech = str(data.get("speech") or "").strip()
            if not speech:
                continue
            self._planner.workbench.note_intent(
                Intent(
                    at_ms=int(row.get("timestamp_ms") or 0),
                    topic_summary=str(data.get("topic_summary") or ""),
                    reply_guidance=str(data.get("reply_guidance") or ""),
                    topic_tag=str(data.get("topic_tag") or ""),
                    speech=speech,
                )
            )
            restored += 1
        if restored:
            self._logger.info(f"续播接回已聊话题：本场前面说出口的 {restored} 轮重新记进打算列表")

    def _is_resume_replay_chat_relevant(self, payload: GameChatPayload) -> bool:
        """判定一条重启前玩家游戏公屏发言是否值得在续播时补给规划器。

        过滤依据全部取自事件载荷的结构化事实（不靠正则硬猜）：
        - 正文带 ``type="self"`` 自提及（采集器判定点名了主播）→ 一律保留；
        - 载荷携带明确距离且超过身边门槛（``sender_distance > 24`` 格）且未点名主播
          → 属于远处旁听的旁人闲聊，过滤掉，避免续播兜底灌入后诱导主播误以为有人找自己；
        - 其余（身边 ≤24 格，或旧版 Mod / 跨维度未上报距离）保守保留。
        """
        if self_mention_word(payload):
            return True
        if payload.sender_distance is not None and payload.sender_distance > _RESUME_REPLAY_NEARBY_DISTANCE:
            return False
        return True

    def _load_resume_chat_replay(
        self,
        previous_window: Optional[Tuple[int, int]],
        *,
        end_ms: Optional[int] = None,
    ) -> None:
        """续播重放玩家聊天：只补上一进程里她还没接过的那段尾巴，存一次性缓冲。

        上一进程活着的时候游戏聊天照常进决策回合或由游戏主控处理；真正没接的，是上一进程
        最后一次真正发声/回复锚点之后才到的那几句：
        - 主播规划器轮次：取最后一轮台词确实播出了的决策开窗时刻；
        - 游戏主控期间：同时认可实况解说/突发反应等 ``streamer.speech`` 与游戏公屏回复
          ``game.self.chatted``，避免游戏主控期间锚点永远落空触发整段 300 秒兜底。
        窗口 = 从锚点到 ``cutoff_ms``，且不早于上一进程结束前 ``resume_replay_window_ms``；
        这段里找不到锚点时兜底为整段 ``resume_replay_window_ms``，并按距离/自提及结构化事实
        滤掉明显属于远处旁听、未指向主播的旁人闲聊。私聊不重放。
        诊断流缺席降级为不重放，不抛错阻断续播。
        """
        window_ms = self.typed_config.resume_replay_window_ms
        if window_ms <= 0 or previous_window is None:
            return
        cutoff_ms = self._startup_ms if end_ms is None else end_ms
        prev_startup_ms, prev_end_ms = previous_window
        since_ms = max(prev_startup_ms, prev_end_ms - window_ms)
        # 先划出上一进程最后几分钟，再在这段里找最后一次真正发声或游戏公屏回复锚点：
        # 找到了就只补它之后的尾巴；找不到就整段补，并记一笔兜底原因
        aired_open_ms = self._last_aired_round_open_ms(since_ms, end_ms=cutoff_ms)
        if aired_open_ms is not None:
            since_ms = max(since_ms, aired_open_ms)
        else:
            self._logger.info(
                "续播重放：上一进程结束前这段里找不到台词播出过的决策轮或游戏主控发声/公屏回复记录"
                "（没开 TTS、没落盘或这段没开口），"
                f"按结束前 {window_ms // 1000} 秒整段补玩家聊天，其中可能有她已经回过的"
            )
        records = self._event_log_reader.read_records(
            event_name=CoreEvents.GAME_CHAT_RECEIVED,
            start_ms=since_ms,
            end_ms=cutoff_ms,
        )
        lines: list[str] = []
        filtered_distant = 0
        for row in records:
            data = row.get("data")
            if not isinstance(data, dict) or data.get("kind") != "player" or data.get("private"):
                continue
            try:
                payload = GameChatPayload.model_validate(data)
            except ValueError as exc:
                self._logger.debug(f"续播重放跳过一条无法解析的游戏聊天记录: {exc}", exc=True)
                continue
            if not payload.content.strip():
                continue
            if not self._is_resume_replay_chat_relevant(payload):
                filtered_distant += 1
                continue
            ts = int(row.get("timestamp_ms", 0))
            time_text = datetime.fromtimestamp(ts / 1000).strftime("%H:%M") if ts > 0 else "--:--"
            # 续播重放也是决策参考：提及标注与实时决策回合同款，判据对两种来源一视同仁
            mentioned = self_mention_word(payload)
            mark = f" [提及{mentioned}]" if mentioned else ""
            lines.append(f"{time_text} {_game_chat_line(payload)}{mark}")
        if filtered_distant:
            self._logger.info(f"续播重放：已按距离与自提及事实过滤 {filtered_distant} 条远处旁听的旁人公屏闲聊")
        if lines:
            self._resume_chat_replay = lines
            self._logger.info(f"续播重放：已暂存重启前她可能还没回的 {len(lines)} 条玩家发言，下个决策轮注入")

    def _load_resume_gift_replay(
        self,
        previous_window: Optional[Tuple[int, int]],
        *,
        end_ms: Optional[int] = None,
    ) -> None:
        """续播重放礼物：只补她最后一轮真正发声之后才到的礼物，存一次性缓冲。

        界线与玩家聊天重放同一条：上一进程最后一次真正发声/回复锚点之后到的礼物她还没来得及致谢；
        锚点之前到的上一进程已有致谢机会，不重放，避免重复致谢。找不到锚点时兜底为上一进程
        结束前 ``resume_replay_window_ms`` 整段（可能含她已谢过的）。礼物只进下个决策轮的
        参考段（消费后不重复）。诊断流缺席降级为不重放，不抛错阻断续播。
        """
        window_ms = self.typed_config.resume_replay_window_ms
        if window_ms <= 0 or previous_window is None:
            return
        cutoff_ms = self._startup_ms if end_ms is None else end_ms
        prev_startup_ms, prev_end_ms = previous_window
        since_ms = max(prev_startup_ms, prev_end_ms - window_ms)
        aired_open_ms = self._last_aired_round_open_ms(since_ms, end_ms=cutoff_ms)
        if aired_open_ms is not None:
            since_ms = max(since_ms, aired_open_ms)
        else:
            self._logger.info(
                "续播重放：上一进程结束前这段里找不到台词播出过的决策轮或游戏主控发声/公屏回复记录"
                f"（没开 TTS、没落盘或这段没开口），按结束前 {window_ms // 1000} 秒整段补礼物，"
                "其中可能有她已经谢过的"
            )
        records = self._event_log_reader.read_records(
            event_name=CoreEvents.ROOM_MESSAGE_GIFT, start_ms=since_ms, end_ms=cutoff_ms
        )
        lines: list[str] = []
        for row in records:
            data = row.get("data")
            if not isinstance(data, dict):
                continue
            try:
                payload = RoomMessagePayload.model_validate(data)
            except ValueError as exc:
                self._logger.debug(f"续播重放跳过一条无法解析的礼物记录: {exc}", exc=True)
                continue
            gift = payload.gift
            gift_name = gift.name.strip() if gift is not None else ""
            sender_name = payload.user.name.strip()
            if not gift_name or not sender_name:
                continue
            ts = int(row.get("timestamp_ms", 0))
            time_text = datetime.fromtimestamp(ts / 1000).strftime("%H:%M") if ts > 0 else "--:--"
            count_clause = f" ×{gift.count}" if gift.count > 1 else ""
            lines.append(f"{time_text} {sender_name} 送出 {gift_name}{count_clause}")
        if lines:
            self._resume_gift_replay = lines
            self._logger.info(f"续播重放：已暂存重启前她还没谢过的 {len(lines)} 份礼物，下个决策轮注入")

    def _last_aired_round_open_ms(self, start_ms: int, *, end_ms: Optional[int] = None) -> Optional[int]:
        """从 ``start_ms`` 到 ``cutoff_ms``，最后一次真正发声或游戏公屏回复的截断锚点时刻；没有返回 None。

        三类锚点取最晚者：
        1. 主播规划器轮次：``streamer.stage(planning)`` + ``planner.decision(utterance_id)`` +
           ``tts.utterance.started(utterance_id)`` 三者对上时取开窗时刻（保留"开口时刚到的话"）；
           静默收场、模型出错或台词尚未播出就崩溃的规划器轮次不算；
        2. 游戏主控期/非规划器口播：``streamer.speech``（如 ``game_commentary`` / ``mouth``，排除仅欢迎
           B 站观众进房的 ``enter_welcome`` 及未播出的 ``planner`` 轮次）取发声时刻；
        3. 游戏公屏回复：``game.self.chatted``（游戏侧已在公屏打出回复）取发送时刻。
        """
        cutoff_ms = self._startup_ms if end_ms is None else end_ms
        opened: dict[str, int] = {}
        utterance_round: dict[str, str] = {}
        aired: set[str] = set()
        speech_records: list[tuple[int, str, str, str]] = []
        self_chat_anchors: list[int] = []
        for row in self._event_log_reader.read_records(
            event_name=(
                CoreEvents.STREAMER_STAGE,
                CoreEvents.PLANNER_DECISION,
                CoreEvents.TTS_UTTERANCE_STARTED,
                CoreEvents.STREAMER_SPEECH,
                CoreEvents.GAME_SELF_CHATTED,
            ),
            start_ms=start_ms,
            end_ms=cutoff_ms,
        ):
            data = row.get("data")
            if not isinstance(data, dict):
                continue
            event_name = row.get("event_name")
            ts_ms = int(row.get("timestamp_ms", 0))
            round_id = str(data.get("round_id") or "")
            utterance_id = str(data.get("utterance_id") or "")
            # 开窗记时刻 → 决策记录把台词挂到这一轮 → 播放记录说明这句真的出声了
            if event_name == CoreEvents.STREAMER_STAGE and data.get("stage") == "planning" and round_id:
                opened[round_id] = ts_ms
            elif event_name == CoreEvents.PLANNER_DECISION and round_id and utterance_id:
                utterance_round[utterance_id] = round_id
            elif event_name == CoreEvents.TTS_UTTERANCE_STARTED and utterance_id:
                aired.add(utterance_id)
            elif event_name == CoreEvents.STREAMER_SPEECH:
                text = str(data.get("text") or "").strip()
                if text and ts_ms > 0:
                    source_tag = str(data.get("source") or "").strip()
                    speech_records.append((ts_ms, source_tag, round_id, utterance_id))
            elif event_name == CoreEvents.GAME_SELF_CHATTED:
                message = str(data.get("message") or "").strip()
                if message and ts_ms > 0:
                    self_chat_anchors.append(ts_ms)

        anchors: list[int] = [
            opened[round_id]
            for utterance_id, round_id in utterance_round.items()
            if utterance_id in aired and round_id in opened
        ]
        anchors.extend(self_chat_anchors)

        for ts_ms, source_tag, round_id, utterance_id in speech_records:
            # 轻量进房欢迎只针对 B 站观众，不能把游戏里玩家刚说的话一并截掉
            if source_tag == "enter_welcome":
                continue
            # 归属规划器轮次的发言沿用开窗+TTS 播出的严格三联口径，避免未播出的规划器轮次提前截断
            if source_tag == "planner" or (round_id and round_id in opened):
                if utterance_id and utterance_id in aired and round_id in opened:
                    anchors.append(opened[round_id])
                continue
            anchors.append(ts_ms)

        return max(anchors) if anchors else None

    def _drain_resume_replay(self) -> str:
        """取空续播重放缓冲（决策执行器在决策回合入口调用；注入一次制）。"""
        if not self._resume_chat_replay:
            return ""
        text = "\n".join(self._resume_chat_replay)
        self._resume_chat_replay.clear()
        return text

    def _drain_resume_gift_replay(self) -> str:
        """取空续播礼物重放缓冲（决策执行器在决策回合入口调用；注入一次制）。"""
        if not self._resume_gift_replay:
            return ""
        text = "\n".join(self._resume_gift_replay)
        self._resume_gift_replay.clear()
        return text

    def _is_prelive_active(self) -> bool:
        """当前是否处于开播前候场（事实源在场次管理器的 ``prelive_active``）。"""
        if self._session_manager is None:
            return False
        return bool(getattr(self._session_manager, "prelive_active", False))

    def _is_wrapup_in_progress(self) -> bool:
        """当前是否处于准备下播中（事实源在场次管理器的 ``wrapup_active_pk``）。

        场次管理器未装配（未接事件源的手工装配场景）一律视为不在收尾；
        ``wrapup_active_pk`` 不是整数即未进入收尾。
        """
        if self._session_manager is None:
            return False
        pk = getattr(self._session_manager, "wrapup_active_pk", None)
        return isinstance(pk, int)

    def _request_wrapup_end(self) -> None:
        """结束工具回调：登记"本轮收场后结束"请求（轮内私有，真正的结束在本轮收场时执行）。"""
        _ROUND_WRAPUP_END_REQUESTED.set(True)

    def _refresh_end_session_tool_visibility(self) -> None:
        """准备下播状态变更后刷新 streamer_end_session 的可见名单（进出工具清单）。

        Provider 的 ``list_tools`` 现算可见性，注册表侧的快照经
        ``refresh_provider_tools`` 重算登记；未注册工具清单（预启动窗口）或
        刷新失败不阻断状态变更主链。
        """
        if self._tool_registry is None or self._end_session_tool_provider is None:
            return
        try:
            self._tool_registry.refresh_provider_tools(self._end_session_tool_provider)
        except Exception as exc:  # noqa: BLE001 - 名单刷新失败不阻断状态变更
            self._logger.warning(f"刷新 streamer_end_session 可见名单失败: {exc}", exc=True)

    async def _on_wrapup_started(
        self,
        event_name: str,
        payload: WrapupStatePayload,
        source: str,
    ) -> None:
        """live.wrapup.started 回调：刷新结束工具可见名单、通知主控游戏，等游戏侧收尾宣告后触发进入收尾轮。

        收尾宣告（本场游戏事实的收尾内容）由主控游戏 Agent 在自己上下文里生成并经既有解说
        要点通道润色播出；进入收尾轮等它送达（有上限）再跑，宣告文本随触发原因带入本轮——
        规划器按"游戏事实已由游戏侧宣告"的情境写直播业务收尾词。等不到（超时、通知未投递、
        收尾被取消）退回现状：规划器在收尾轮自己写收尾词，不卡收播。
        """
        del event_name, source
        self._refresh_end_session_tool_visibility()
        self._clear_game_wrapup_announcement()
        # 游戏自主主控态下经协调器给当前主控游戏发收尾通知；主播主控态不发
        # （她用既有委派通道自己安排游戏收尾）
        delivered = False
        if self._lead_coordinator is not None and self._lead_hooks_bound:
            delivered = self._lead_coordinator.publish_wrapup_notice(cancelled=False)
            self._logger.debug(f"准备下播通知投递主控游戏: delivered={delivered}")
        self._logger.info(f"场次 {payload.live_session_id} 进入准备下播：触发收尾决策轮")
        if not self._running:
            return
        announcement = await self._await_game_wrapup_announcement(requested=delivered)
        if not self._is_wrapup_in_progress():
            self._logger.info("等待游戏侧收尾宣告期间准备下播已取消或场次已结束，不再触发进入收尾轮")
            return
        await self._execute_round(
            [],
            forced=True,
            trigger_cause=TriggerCause(
                kind=TriggerKind.WRAPUP,
                source=TriggerSource.LIVE_WRAPUP,
                wrapup_phase=TriggerWrapupPhase.STARTED,
                game_wrapup_announcement=announcement,
            ),
            proactive=True,
        )

    async def _await_game_wrapup_announcement(self, *, requested: bool) -> str:
        """等待游戏侧收尾宣告送达：已派发出发声返回宣告原文；未请求、超时或收尾中止返回空串。

        仅在收尾通知已投递当前主控游戏时等待；等待期间准备下播被取消或场次结束立即中止。
        上限 ``game_wrapup_announcement_wait_ms``（配置为 0 表示不等，收尾轮直接按现状执行）。
        """
        if not requested:
            return ""
        wait_s = max(0, int(self.typed_config.game_wrapup_announcement_wait_ms)) / 1000.0
        if wait_s <= 0:
            return ""
        deadline = time.monotonic() + wait_s
        while self._game_wrapup_announcement == "" and self._is_wrapup_in_progress():
            remaining_s = deadline - time.monotonic()
            if remaining_s <= 0:
                self._logger.info(f"等待游戏侧收尾宣告超时（{int(wait_s * 1000)}ms），收尾轮退回由规划器自行写收尾词")
                return ""
            try:
                await asyncio.wait_for(
                    self._game_wrapup_announcement_arrived.wait(),
                    timeout=min(remaining_s, _GAME_WRAPUP_ANNOUNCEMENT_POLL_S),
                )
            except asyncio.TimeoutError:
                continue
        if self._game_wrapup_announcement:
            return self._game_wrapup_announcement
        self._logger.info("等待游戏侧收尾宣告期间准备下播已取消或场次已结束，中止等待")
        return ""

    async def _on_wrapup_cancelled(
        self,
        event_name: str,
        payload: WrapupStatePayload,
        source: str,
    ) -> None:
        """live.wrapup.cancelled 回调：刷新结束工具可见名单、通知主控游戏，触发一轮恢复直播的强制决策。"""
        del event_name, source
        self._refresh_end_session_tool_visibility()
        if self._lead_coordinator is not None and self._lead_hooks_bound:
            delivered = self._lead_coordinator.publish_wrapup_notice(cancelled=True)
            self._logger.debug(f"收尾取消通知投递主控游戏: delivered={delivered}")
        # 唤醒可能正在等游戏侧收尾宣告的进入收尾轮：等待方复查准备下播状态后中止等待
        self._game_wrapup_announcement_arrived.set()
        self._logger.info(f"场次 {payload.live_session_id} 取消准备下播：触发恢复决策轮")
        if not self._running:
            return
        await self._execute_round(
            [],
            forced=True,
            trigger_cause=TriggerCause(
                kind=TriggerKind.WRAPUP,
                source=TriggerSource.LIVE_WRAPUP,
                wrapup_phase=TriggerWrapupPhase.CANCELLED,
            ),
            proactive=True,
        )

    async def _on_maintenance_started(
        self,
        event_name: str,
        payload: MaintenanceStatePayload,
        source: str,
    ) -> None:
        """live.maintenance.started 回调：置维护位、丢弃积压弹幕、撤除在途欢迎与待播解说并中止放行等待。"""
        del event_name, source
        self._maintenance_active = True
        # 维护前已经排队的旧弹幕不再等恢复后一次性冒出来当新消息回应
        self._buffer.drain()
        # 取消游戏主控态在途 7 秒进房欢迎合并任务，防止维护中突然开口欢迎
        self._cancel_enter_welcome_sync()
        # 清理播放队列里还没开始合成的普通实况解说，避免维护画面背后继续出声
        await self._speech.purge_stale_commentary(reason="maintenance_started")
        # 正在等放行的自主独白立刻中止等待，别在维护画面背后继续出声
        self._pace_wakeup.set()
        self._logger.info(f"场次 {payload.live_session_id} 进入临时维护：暂停决策与即时反应")

    async def _on_maintenance_ended(
        self,
        event_name: str,
        payload: MaintenanceStatePayload,
        source: str,
    ) -> None:
        """live.maintenance.ended 回调：解除维护位并触发一轮"回来了"的强制决策。"""
        del event_name, source
        async with self._flush_lock:
            self._maintenance_active = False
            self._logger.info(f"场次 {payload.live_session_id} 结束临时维护：恢复决策")
            if not self._running or not self._live_active:
                return
            # 用一句现场说明让模型自然接话；这句话不冒充观众弹幕，只进本轮参考段
            self._reminder_queue.append(
                "刚才直播间临时切到维护画面处理技术问题，现在已恢复正常直播；"
                "自然跟观众说一声回来了、刚才出了点小状况，接着之前的话题继续，不要念出这段说明。"
            )
            await self._execute_round(
                [],
                forced=True,
                trigger_cause=TriggerCause(kind=TriggerKind.REMINDER),
                proactive=True,
            )

    async def _on_live_ended(
        self,
        event_name: str,
        payload: LiveEndedPayload,
        source: str,
    ) -> None:
        """live.ended 回调：下播，主动发言收闸，道别收束本场，后台跑这次的下播整理。"""
        del event_name, source
        self._live_active = False
        self._maintenance_active = False
        self._opening_wrapup_active = False
        self._opening_suppress_until_ms = None
        # 准备下播随场次结束已由事实源（场次管理器）清零，这里刷新结束工具可见名单即可
        self._refresh_end_session_tool_visibility()
        self._reset_commentary_state()
        self._last_silence_nudge_ms = None
        await self._cancel_enter_welcome_task()
        self._pace_wakeup.set()
        if self._mouth is not None:
            self._mouth.reset()
        # 下播道别前先收回游戏主控权，把游戏收尾摘要写进近况供道别轮无缝承接
        await self._sync_lead_mode(reason="live_ended")
        self._logger.info("场次已结束：主动发言收闸")
        # 收播道别窗：手动结束场次会绕过流程单收尾环节（只有自然走完才道别），
        # 没有这一窗 Agent 会一路静默到停机。触发判据是"场次结束但 Agent 仍在
        # 运行"——应用停机路径（AgentManager 先停，live.ended 后到）此时
        # _running 已为 False，进程退出时的道别无意义，不触发。forced 豁免
        # 重复闸：道别话题常与收尾环节的发言字面重合，被误抑制就永远说不出再见。
        # await 形态：本回调由事件总线的后台任务驱动，await 不阻塞发布方，
        # 且保证道别决策回合赶在事件订阅仍在、发言管线未停的窗口内完整走完
        # （说完再见再做收播整理与记忆清理）。
        # 被新开的场次顶掉（如彩排直接转正式开播）不是真下播：紧接着就是下一场
        # 的开播，道别要好几秒才生成完，会落进新场次、在正式直播开头说"今天就到
        # 这儿"，所以不道别，直接收拾本场
        # 场次行已删或马上要删的两种情形：空场次（一条消息都没有，结算时整行丢弃），以及
        # Dashboard 删除进行中场次（场次管理器先结束这一场、发完 live.ended 紧接着删行）。
        # 这两种都不交场次上下文、不排收播整理，下面两处共用这一个判断
        session_row_gone = payload.empty_discarded or payload.deleted
        # 记下道别前的开播计数，并登记"有一场正在收尾"：道别那一轮要等模型好几秒，期间新开的
        # 场次由它自己的开播回调接管对话与备忘录，道别跑完后据此决定这里还清不清场
        epoch = self._live_guard.enter_close()
        try:
            # 准备下播中结束的场（in_wrapup=True）：她已自行说过收尾的话，不跑道别轮，
            # 清场与收播整理照常；为假（运营手动下播等）时一切照旧
            run_signoff = self._running and not payload.superseded and not payload.in_wrapup
            if run_signoff:
                # 场次管理器先把这一场写成已结束、清掉进行中场次，才发 live.ended，道别这一轮里
                # "当前场次"已解析不到：把正在结束的这一场显式交下去，她按这一场读最后的对话、
                # 道别句记进这一场、彩排场的道别仍按彩排算。场次行已删或将删时不交：道别要等
                # 模型好几秒才说出口，那时行早没了，交了会给道别句盖上已删场次的编号、在库里留下
                # 孤儿行；这时道别照旧运行（她照样说再见），只是这句不落库
                closing = None if session_row_gone else closing_session_of(payload)
                try:
                    await self._execute_round(
                        [],
                        forced=True,
                        trigger_cause=TriggerCause(kind=TriggerKind.SIGNOFF, source=TriggerSource.LIVE_END),
                        proactive=True,
                        closing_session=closing,
                    )
                except Exception as exc:  # noqa: BLE001 - 道别失败不能挡住清场与收播整理
                    # 道别没说出来只少一句再见；要是让异常穿出去，下面的清场与收播整理全被跳过，
                    # 这一场的对话留在内存里，下一场开播会把它当成开播前写下的带进去
                    self._logger.exception(
                        f"场次 {payload.live_session_id} 的道别那一轮出错，照常清场与收播整理: {exc}"
                    )
        finally:
            self._live_guard.leave_close()
        if self._live_guard.is_epoch_stale(epoch):
            # 道别那几秒里已开了新场次：新场次的开播回调已清过一次场（对话轮、游戏事件时间线、时间线
            # 归零），也已把这一场的备忘录清掉；此刻内存里的东西都是新场次刚记下的，再清就会
            # 抹掉新场次的开场内容
            self._logger.info(
                f"场次 {payload.live_session_id} 道别期间已开新场次，内存里的对话与备忘录归新场次，不再清场"
            )
        else:
            # 下播即结束这一场的对话记忆，下播后的调试对话重新从空白开始记
            # （道别句已带着这一场的编号落库，随场次留档，不再留在内存对话里）
            await self._scope.end_session()
            # 道别说完再清玩家条目与游戏那边的流水：下播后的调试对话不接着这一场的玩家和游戏说
            self._planner.reset_player_notes()
            self._working_note.clear()
            self._game_side.reset()
            self._room_state.reset_session()
            self._spoken_log.reset()
            self._pending_operator_notes.clear()
            self._talk_workbench.sync_segment(None, [])
            self._talk_workbench.clear_viewer_tangent()
            self._talk_workbench.consume_interrupted_tail()
            if self._task_records is not None:
                self._task_records.clear_provider_outcomes()
        # 收播收尾：排进后台，依次是"等队尾台词播完 → 本场整理（有上限）→ 记录器清理"。
        # 场次行已删或将删时不整理（空场次没东西可整理，用户删掉的场次本意是清掉它），
        # 但后面的清理照跑：待删观众与保留期清理不依赖场次行。
        if self.state in (AgentState.STOPPING, AgentState.STOPPED):
            # 应用停机路径：Agent 先停、live.ended 后到，LLM 与数据库紧接着就关，
            # 整理跑不完还白调一次模型，干脆不起；这场该做的删除由下次启动的清理
            # 与 24 小时宽限删除兜底
            self._logger.info(f"Agent 已停止，场次 {payload.live_session_id} 的收播整理与下播清理留给下次启动补上")
            return
        spawn_background_task(
            self._finish_stream_end(
                payload.live_session_id,
                settle=not session_row_gone and self._settler is not None,
                epoch=epoch,
            ),
            logger=self._logger,
            tasks=self._memory_tasks,
            label="StreamerAgent.finish_stream_end",
        )

    async def _wait_speech_tail(self, *, before: str) -> None:
        """等播放队列把已派发的台词播完再往下走，最多等 ``_SPEECH_TAIL_WAIT_MS``。

        下播整理前与 Agent 停止前共用：她最后几句（道别、"下次继续……"）常排在队尾，先让
        它们真的播给观众，整理时这几句已经说出口，停队列也不会把它们当没送达丢掉。TTS 关着
        时没有播放队列，立即返回。等满上限仍没播完（TTS 卡住）记 warning、照常往下走：
        下播整理不被挡住，停机时剩下的句子随队列停止标没送达。
        """
        try:
            idle = await self._speech.wait_idle(timeout_ms=_SPEECH_TAIL_WAIT_MS)
        except Exception as exc:  # noqa: BLE001 - 等不等队尾都不能挡住整理与停机
            self._logger.warning(f"{before}前等播放队列播完出错，不再等、照常继续: {exc}", exc=exc)
            return
        if not idle:
            self._logger.warning(
                f"{before}前等播放队列播完：等了 {_SPEECH_TAIL_WAIT_MS // 1000} 秒仍没播完（TTS 可能卡住），照常继续"
            )

    async def _finish_stream_end(self, live_session_id: int, *, settle: bool, epoch: int) -> None:
        """下播收尾：等队尾播完 → 本场整理（有上限）→ 记录器清理并清空遮名。

        清理必须排在最后：道别句要在遮名集合还在时写库，下播整理要读得到本场台词、
        且不能读到已删的观众。``settle=False`` 表示这一场没有可整理的（场次行已删或没配
        整理），仍要等队尾再清理。整理超过上限就放手照样清理：清理晚做会拖住合规删除，
        早于整理完成最多让这一场的整理读到已删观众（已知边界，宽限删除仍有 24 小时兜底）。
        """
        try:
            await self._wait_speech_tail(before=f"下播收尾场次 {live_session_id} ")
        except Exception as exc:  # noqa: BLE001 - 等不等队尾都要收尾
            self._logger.warning(f"下播收尾前等队尾出错（照常收尾）: {exc}", exc=exc)
        if settle:
            await self._settle_this_session(live_session_id)
        if self._stream_recorder is not None:
            try:
                await self._stream_recorder.wait_writes_idle(timeout_ms=_STREAM_END_WRITE_WAIT_MS)
                # 道别期间已开新场次时不清遮名：新场次刚记下的遮名不能被旧场次的收尾抹掉
                await self._stream_recorder.finish_stream_end(clear_masks=self._live_guard.is_epoch_current(epoch))
            except Exception as exc:  # noqa: BLE001 - 清理失败记日志，下次启动的清理兜底
                self._logger.error(
                    f"场次 {live_session_id} 的下播清理失败（下次启动的清理与 24 小时兜底补上）: {exc}",
                    exc=exc,
                )
        # 概览排在清理之后：它的原料（话题摘要、游戏事件）不含观众昵称，不依赖遮名集合
        await self._write_session_overview(live_session_id)
        if settle and self._maigo_lifecycle is not None:
            artifacts = SessionArtifacts(
                archive_repo=self._archive_repo,
                commitments_repo=self._commitments_repo,
                sessions_repo=self._sessions_repo,
                game_player_repo=self._game_player_repo,
                event_repo=self._event_repo,
                social_fact_repo=self._social_fact_repo,
                chat_repo=self._chat_repo,
                viewer_repo=self._viewer_repo,
                work_docs_repo=self._work_docs_repo,
            )
            try:
                await self._maigo_lifecycle.push_settled_session(
                    live_session_id,
                    artifacts=artifacts,
                    save_id=self._primary_save_id(),
                )
            except Exception as exc:  # noqa: BLE001 - 跨端签入失败不阻塞下播收尾
                self._logger.warning(f"MaiGO 下播签入异常（场次 {live_session_id} 照常收尾）: {exc}", exc=exc)

    async def _query_cross_branch_recall(self, query: str, limit: int) -> List[RecallEntry]:
        """场中联邦回忆回调：向 MaiGO 短超时拉取其他分支（QQ群/B站/X等）的高置信度记录。"""
        if self._maigo_agent_view is None:
            return []
        hits = await self._maigo_agent_view.recall_cross_branch(query, limit=limit)
        entries: List[RecallEntry] = []
        for idx, hit in enumerate(hits):
            text = str(hit.get("text") or "").strip()
            if not text:
                continue
            entries.append(
                RecallEntry(
                    source="cross_branch",
                    source_id=int(hit.get("item_id") or (idx + 1)),
                    timestamp_ms=int(hit.get("occurred_at_ms") or now_ms()),
                    text=f"- 【跨端回忆】{text}",
                )
            )
        return entries

    async def _write_session_overview(self, live_session_id: int) -> None:
        """给这一场写概览（给人看的这场发生了什么）；失败只记日志，不牵连任何记忆表。"""
        if self._overview_writer is None:
            return
        try:
            written = await self._overview_writer.write_overview(live_session_id)
        except Exception as exc:  # noqa: BLE001 - 概览失败不影响收尾
            self._logger.warning(f"场次 {live_session_id} 的概览没写成（照常收尾）: {exc}", exc=exc)
            return
        if written:
            self._logger.info(f"场次 {live_session_id} 的概览已写入")

    async def regenerate_session_overview(self, live_session_id: int) -> bool:
        """重新给这一场写概览并压成一句标题（WebUI 手动触发入口；与下播收尾链同一条生成路径）。

        概览与标题都按覆盖语义写；返回 False 表示这场没有留下可概括的记录
        （话题摘要、游戏事件与委派记录均为空），生成失败抛异常由调用方呈现。
        """
        if self._overview_writer is None:
            raise RuntimeError("概览写入器未装配（主播代理未启用概览写入）")
        return await self._overview_writer.write_overview(live_session_id)

    async def _settle_this_session(self, live_session_id: int) -> None:
        """整理这一场（最多等 ``self._settle_wait_ms``）；失败、超时都只记日志，不挡清理。"""
        if self._settler is None:
            return
        timed_out = False
        callback_result: Optional[bool] = None

        def _on_settle_done(settled_ok: bool) -> None:
            nonlocal callback_result
            callback_result = settled_ok
            # 当外层等待已因超时先行放行下播清理，而受 shield 保护的后台整理随后成功落库时，补叫醒记忆索引
            if timed_out and settled_ok:
                self._request_index_run()

        try:
            async with asyncio.timeout(self._settle_wait_ms / 1000):
                settled = await self._settler.settle_session(live_session_id, on_complete=_on_settle_done)
        except asyncio.TimeoutError:
            timed_out = True
            self._logger.warning(
                f"场次 {live_session_id} 的下播整理超过 {self._settle_wait_ms // 1000} 秒未结束，先执行下播清理"
            )
            # 兜住同一事件循环拍内超时与后台落库同时完成的边界，确保索引唤醒不漏调
            if callback_result is True:
                self._request_index_run()
            return
        except Exception as exc:  # noqa: BLE001 - 整理异常不挡清理
            self._logger.warning(f"场次 {live_session_id} 的下播整理出错（照常清理）: {exc}", exc=exc)
            return
        if not settled:
            self._logger.info(f"场次 {live_session_id} 的下播整理未完成（失败或跳过），照常执行下播清理")
            return
        # 本场新写的档案行与承诺马上补进索引，下一场开播就能查到
        self._request_index_run()

    def _request_index_run(self) -> None:
        """整理写完后叫醒记忆索引任务补一轮（没装配索引时什么也不做）。"""
        if self._memory_indexer is not None:
            self._memory_indexer.request_run()
