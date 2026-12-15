"""
EventBus 事件广播器

订阅 EventBus 事件并广播给 WebSocket 客户端。

WS 类型规则：``type = 事件名``（精确直通）；两个折叠例外——``room.message.*``
折叠为 ``room.message``（前端多处按此聚合过滤）、``room.state.watched_count``
折叠为 ``room.state``（前端按族取最新值）。前端词汇镜像的契约测试见
``tests/dashboard/test_ws_event_vocabulary_contract.py``（与
dashboard/src/types/events.ts 双向核对）。

订阅清单：
- ``room.message.danmaku / gift / super_chat / guard / enter`` → ``"room.message"``
- ``room.state.watched_count`` → ``"room.state"``（状态快照：值即当前状态，
  变化即重发；前端按族取最新值显示）
- 决策可观测：``planner.decision`` / ``planner.verdict`` / ``streamer.stage``
- 场次生命周期：``live.started`` / ``live.ended``
- ``rundown.changed`` / ``streamer.speech``（直通）
- 游戏上报：``game.report`` / ``game.attention_required`` / ``game.error`` /
  ``game.milestone``（直通；游戏 Agent 的汇报/求助/异常/里程碑进直播时间线）
- ``game.problem_feedback.recorded``（直通；游戏 Agent 的问题反馈记录事实，管理后台弹通知与页面查看）
- ``game.problem_feedback.delivery_finished``（直通；一次问题反馈推送结束的事实，成与不成都发）
- ``game.body.#`` / ``game.chat.#`` 通配 → type 为具体事件名
  （AI 玩家身体事件流与游戏内聊天，直播时间线游戏域轻量行数据源）
- ``tts.utterance.started`` / ``tts.utterance.finished``（直通；
  前端按 utterance_id 关联到发言行显示播报态，不新增时间线行）
- ``tts.utterance.playback_started`` / ``tts.utterance.sentence_boundary``（直通；
  流式发声进度锚点，调试页整场回放按 utterance_id 逐段点亮台词）
- ``core.startup`` / ``core.shutdown`` / ``core.error``（直通）
- ``background.task.changed``（直通；后台任务条与系统通知的数据源）
- ``tool.result.#`` / ``tool.health.#`` 通配 → type 为具体事件名
"""

from typing import TYPE_CHECKING, Callable, Dict, List, Optional, Set

from pydantic import BaseModel

from src.modules.dashboard.schemas.event import WebSocketMessage
from src.modules.events.event_type_map import ROOM_MESSAGE_TYPE, ROOM_STATE_TYPE
from src.modules.events.names import CoreEvents
from src.modules.events.payloads import (
    AgentLeadChangedPayload,
    AgentLeadCommentaryPayload,
    AgentLeadSuggestionPayload,
    AgentPromptedPayload,
    BackgroundTaskChangedPayload,
    AgentRepliedPayload,
    BodyEventPayload,
    CoreErrorPayload,
    CoreShutdownPayload,
    CoreStartupPayload,
    GameChatPayload,
    GamePayload,
    GameProblemFeedbackDeliveryPayload,
    GameProblemFeedbackPayload,
    LiveEndedPayload,
    MaintenanceStatePayload,
    PreliveStatePayload,
    WrapupStatePayload,
    LiveStartedPayload,
    PlannerDecisionPayload,
    PlannerVerdictPayload,
    RoomMessagePayload,
    RoomStateWatchedPayload,
    RundownChangedPayload,
    StreamerAudienceTopicSummaryPayload,
    StreamerSpeechPayload,
    StreamerStagePayload,
    TaskChangedPayload,
    ToolHealthPayload,
    UtteranceDroppedPayload,
    UtteranceFailedPayload,
    UtteranceFinishedPayload,
    UtterancePlaybackStartedPayload,
    UtteranceSentenceBoundaryPayload,
    UtteranceStartedPayload,
    ToolResultPayload,
)
from src.modules.events.payloads.base import BasePayload
from src.modules.logging import get_logger
from src.modules.utils.time_utils import now_ms

if TYPE_CHECKING:
    from src.modules.dashboard.websocket.handler import WebSocketHandler
    from src.modules.events.event_bus import EventBus
    from src.modules.events.event_history import EventHistoryService

logger = get_logger("EventBroadcaster")

# 折叠族订阅名单（``_SUBSCRIPTIONS`` 之外的两个特判族）：room.message 五名折叠
# 广播为 "room.message"，room.state.watched_count 折叠为 "room.state"。
# 提为常量供订阅挂载/卸载与回看名单派生（session_events）共用，避免字面量二次手抄。
ROOM_MESSAGE_EVENTS: tuple[str, ...] = (
    CoreEvents.ROOM_MESSAGE_DANMAKU,
    CoreEvents.ROOM_MESSAGE_GIFT,
    CoreEvents.ROOM_MESSAGE_SUPER_CHAT,
    CoreEvents.ROOM_MESSAGE_GUARD,
    CoreEvents.ROOM_MESSAGE_ENTER,
)
ROOM_STATE_EVENTS: tuple[str, ...] = (CoreEvents.ROOM_STATE_WATCHED_COUNT,)


class EventBroadcaster:
    """EventBus 事件广播器 - 将 EventBus 事件广播到 WebSocket 客户端"""

    def __init__(
        self,
        event_bus: "EventBus",
        ws_handler: "WebSocketHandler",
        subscribe_events: Optional[List[str]] = None,
        event_history: Optional["EventHistoryService"] = None,
        history_push_limit: int = 100,
    ) -> None:
        self.event_bus = event_bus
        self.ws_handler = ws_handler
        self.subscribe_events = subscribe_events or []
        self.event_history = event_history
        self.history_push_limit = history_push_limit
        self._subscribed_events: Set[str] = set()
        self._is_running = False

    async def start(self) -> None:
        """启动事件广播器"""
        if self._is_running:
            return

        self._is_running = True
        logger.info("事件广播器启动中...")

        self._subscribe_events()

        logger.info(f"事件广播器已启动，订阅了 {len(self._subscribed_events)} 个事件")

    async def stop(self) -> None:
        """停止事件广播器"""
        self._is_running = False
        logger.info("事件广播器停止中...")

        for event_name in self._subscribed_events:
            try:
                handler = self._handler_for(event_name)
                if handler:
                    self.event_bus.off(event_name, handler)
            except Exception as e:
                logger.error(f"取消订阅 {event_name} 失败: {e}")

        self._subscribed_events.clear()
        logger.info("事件广播器已停止")

    def _handler_for(self, event_name: str) -> Optional[Callable]:
        """事件名 → 订阅时使用的 handler（与 ``_SUBSCRIPTIONS`` 一致）。"""
        if event_name in ROOM_MESSAGE_EVENTS:
            return self._on_room_message
        if event_name in ROOM_STATE_EVENTS:
            return self._on_room_state
        entry = self._SUBSCRIPTIONS.get(event_name)
        if entry is None:
            return None
        handler, _payload_class = entry
        return handler or self._on_named_event

    # 订阅清单：事件名 → (handler, payload 类型)。除 room.message 折叠外全部直通。
    _SUBSCRIPTIONS: Dict[str, tuple] = {
        CoreEvents.PLANNER_DECISION: (None, PlannerDecisionPayload),
        CoreEvents.PLANNER_VERDICT: (None, PlannerVerdictPayload),
        CoreEvents.STREAMER_STAGE: (None, StreamerStagePayload),
        # 观众话题摘要更新（直播控制台"观众在聊什么"话题行的实时刷新触发）
        CoreEvents.STREAMER_AUDIENCE_TOPIC_SUMMARY: (None, StreamerAudienceTopicSummaryPayload),
        CoreEvents.LIVE_STARTED: (None, LiveStartedPayload),
        CoreEvents.LIVE_ENDED: (None, LiveEndedPayload),
        # 准备下播状态（直播控制台"准备下播中"标记的实时来源）
        CoreEvents.LIVE_WRAPUP_STARTED: (None, WrapupStatePayload),
        CoreEvents.LIVE_WRAPUP_CANCELLED: (None, WrapupStatePayload),
        # 候场倒计时与直播中临时维护（控制台实时刷新状态条，时间线可见节点）
        CoreEvents.LIVE_PRELIVE_CHANGED: (None, PreliveStatePayload),
        CoreEvents.LIVE_MAINTENANCE_STARTED: (None, MaintenanceStatePayload),
        CoreEvents.LIVE_MAINTENANCE_ENDED: (None, MaintenanceStatePayload),
        CoreEvents.RUNDOWN_CHANGED: (None, RundownChangedPayload),
        CoreEvents.STREAMER_SPEECH: (None, StreamerSpeechPayload),
        # 主播备忘录观测（直播控制台备忘录面板的实时刷新触发）
        CoreEvents.GAME_REPORT: (None, GamePayload),
        CoreEvents.GAME_ATTENTION_REQUIRED: (None, GamePayload),
        CoreEvents.GAME_ERROR: (None, GamePayload),
        CoreEvents.GAME_MILESTONE: (None, GamePayload),
        # 游戏问题反馈记录事实（管理后台弹通知与问题反馈页的数据源）
        CoreEvents.GAME_PROBLEM_FEEDBACK_RECORDED: (None, GameProblemFeedbackPayload),
        # 问题反馈推送结果事实（没推成时弹右上角通知；问题反馈页显示推送结果）
        CoreEvents.GAME_PROBLEM_FEEDBACK_DELIVERY_FINISHED: (None, GameProblemFeedbackDeliveryPayload),
        # 游戏域事件流（通配订阅收到具体事件名后按该名直通，见 test_wildcard_*）
        CoreEvents.GAME_BODY_WILDCARD: (None, BodyEventPayload),
        CoreEvents.GAME_CHAT_WILDCARD: (None, GameChatPayload),
        # 任务卡实时增量（进行中委派记录变化；已完结从事件环聚合）
        CoreEvents.TASK_CHANGED: (None, TaskChangedPayload),
        # 后台任务可见性（底栏任务条/通知；终态事件前端摘行并弹提示）
        CoreEvents.BACKGROUND_TASK_CHANGED: (None, BackgroundTaskChangedPayload),
        # 递话受理（运营/跨 Agent 留言送达目标；时间线递话行 + 最近递话数据源）
        CoreEvents.AGENT_PROMPTED: (None, AgentPromptedPayload),
        # Agent 每步响应事实（时间线响应卡数据源）
        CoreEvents.AGENT_REPLIED: (None, AgentRepliedPayload),
        # 动态主从切换事实（主播与自主游戏 Agent 主控权交接/收回实时推送）
        CoreEvents.AGENT_LEAD_CHANGED: (None, AgentLeadChangedPayload),
        # 游戏侧实况解说提交事实（直播控制台解说卡：内容、情绪、受理状态实时推送）
        CoreEvents.AGENT_LEAD_COMMENTARY: (None, AgentLeadCommentaryPayload),
        # 非强杀建议转达事实（直播控制台建议卡：内容、来源、受理结果实时推送，含拒收）
        CoreEvents.AGENT_LEAD_SUGGESTION: (None, AgentLeadSuggestionPayload),
        # 两级语音打断的只读观察者：hard_interrupted（二级硬打断掐断在播句）与
        # priority_preempted（跨来源低优句被高优抢占）要在控制台可见，
        # 否则运营者看不到"这句话为什么没播出来"
        CoreEvents.TTS_UTTERANCE_DROPPED: (None, UtteranceDroppedPayload),
        # TTS 发声失败（冷启动服务不可用等）：运营者要在时间线看到"静默跳句"的原因
        CoreEvents.TTS_UTTERANCE_FAILED: (None, UtteranceFailedPayload),
        # TTS 播报态两端点：前端按 utterance_id 关联到既有发言行打"播报中/已播完"标记
        CoreEvents.TTS_UTTERANCE_STARTED: (None, UtteranceStartedPayload),
        CoreEvents.TTS_UTTERANCE_FINISHED: (None, UtteranceFinishedPayload),
        # 流式发声进度锚点（调试页整场回放逐段点亮台词：首块出声=首声锚，句间隙=已出声段计数）
        CoreEvents.TTS_UTTERANCE_PLAYBACK_STARTED: (None, UtterancePlaybackStartedPayload),
        CoreEvents.TTS_UTTERANCE_SENTENCE_BOUNDARY: (None, UtteranceSentenceBoundaryPayload),
        CoreEvents.TOOL_RESULT_WILDCARD: (None, ToolResultPayload),
        CoreEvents.TOOL_HEALTH_WILDCARD: (None, ToolHealthPayload),
        CoreEvents.CORE_STARTUP: (None, CoreStartupPayload),
        CoreEvents.CORE_SHUTDOWN: (None, CoreShutdownPayload),
        CoreEvents.CORE_ERROR: (None, CoreErrorPayload),
    }

    def _subscribe_events(self) -> None:
        """挂载全部订阅。handler 为 None 的条目统一走直通广播。"""
        for event_name, (handler, payload_class) in self._SUBSCRIPTIONS.items():
            self._subscribe_event(event_name, handler or self._on_named_event, payload_class)

        for event_name in ROOM_MESSAGE_EVENTS:
            self._subscribe_event(event_name, self._on_room_message, RoomMessagePayload)

        for event_name in ROOM_STATE_EVENTS:
            self._subscribe_event(event_name, self._on_room_state, RoomStateWatchedPayload)

    def _subscribe_event(self, event_name: str, handler: Callable, model_class: type[BaseModel]) -> None:
        try:
            self.event_bus.on(event_name, handler, model_class=model_class)
            self._subscribed_events.add(event_name)
            logger.debug(f"已订阅事件: {event_name}")
        except Exception as e:
            logger.error(f"订阅事件 {event_name} 失败: {e}")

    async def _on_room_message(self, event_name: str, data: RoomMessagePayload, source: str) -> None:
        try:
            dict_data = data.model_dump()
            await self.ws_handler.broadcast(ROOM_MESSAGE_TYPE, dict_data, message_id=data.id)
        except Exception as e:
            logger.error(f"广播 room message 失败: {e}")

    async def _on_room_state(self, event_name: str, data: RoomStateWatchedPayload, source: str) -> None:
        """room.state.* 族折叠广播：WS type 统一为 room.state，载荷透传。"""
        try:
            dict_data = data.model_dump()
            await self.ws_handler.broadcast(ROOM_STATE_TYPE, dict_data, message_id=data.id)
        except Exception as e:
            logger.error(f"广播 room state 失败: {e}")

    async def _on_named_event(self, event_name: str, data: BasePayload, source: str) -> None:
        """通用直通广播：WS type = 事件名。"""
        try:
            dict_data = data.model_dump() if isinstance(data, BaseModel) else {}
            await self.ws_handler.broadcast(event_name, dict_data, message_id=data.id)
        except Exception as e:
            logger.error(f"广播 {event_name} 失败: {e}")

    async def push_history_to_client(self, client_id: str) -> None:
        """向新连接的客户端推送最近的事件历史（匹配 LogStreamer 模式）。"""
        if not self.event_history:
            return
        recent = self.event_history.get_recent(self.history_push_limit)
        if not recent:
            return
        message = WebSocketMessage(
            type="events.history",
            timestamp_ms=now_ms(),
            data={"events": [e.model_dump() for e in recent]},
        )
        try:
            await self.ws_handler.send_to_client(client_id, message)
        except Exception as e:
            logger.debug(f"推送事件历史到客户端 {client_id} 失败: {e}")
