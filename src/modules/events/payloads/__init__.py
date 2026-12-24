"""
事件 Payload 模块（按语义域组织）

为 EventBus 事件提供类型安全的 Pydantic Payload 定义，每个 Payload 经
``@register_event`` 绑定到具体事件名（tool.result.* 为通配族，不绑定具体名）。
RoomMessagePayload 保留 ConnectedPayload / DisconnectedPayload 同构字段，
供旧连接/断开语义的兼容导入。

模块结构：
- agents.py: 控制类事实（agent.prompted 递话受理）
- core.py: Core 系统事件 Payload（core.startup/shutdown/error）
- live.py: 场次生命周期（live.started/live.ended，LiveSessionManager 发布）
- room.py: 直播间行为流（room.message.*）
- room_state.py: 直播间状态快照（room.state.*）
- game.py: 游戏里程碑（game.*）
- rundown.py: 流程单变更（rundown.changed）
- planner.py: 决策轮记录 / 阶段状态（planner.decision / streamer.stage）
- tool_result.py: 异步工具结果（tool.result.*，不绑定具体名）
- utterance.py: TTS 一次发声实例生命周期（tts.utterance.*）
- speech.py: 主播发言业务事实（streamer.speech）
- streamer.py: 递话到达与送达事实（streamer.prompt_received / prompt_delivered，兼作续播重放数据源）
  与观众话题摘要更新（streamer.audience_topic_summary）

使用示例:
    from src.modules.events.payloads import RoomMessagePayload
    from src.modules.events.names import CoreEvents

    # 发送事件
    await event_bus.emit(
        CoreEvents.ROOM_MESSAGE_DANMAKU,
        RoomMessagePayload(...),
        source="bilibili_danmaku",
    )

    # 订阅事件（类型化订阅：事件名 + handler + Payload 类型）
    async def handle_danmaku(event_name: str, payload: RoomMessagePayload, source: str) -> None:
        logger.debug(f"收到弹幕: {payload.content}")

    event_bus.on(
        CoreEvents.ROOM_MESSAGE_DANMAKU,
        handle_danmaku,
        model_class=RoomMessagePayload,
    )
"""

from src.modules.logging import get_logger

from .agents import (
    AgentLeadChangedPayload,
    AgentLeadCommentaryPayload,
    AgentLeadSuggestionPayload,
    AgentPromptedPayload,
    AgentRepliedPayload,
)
from .background import BackgroundTaskChangedPayload
from .body import BodyEventPayload
from .core import (
    CoreErrorPayload,
    CoreShutdownPayload,
    CoreStartupPayload,
)
from .game import (
    GameCommentaryRejectedPayload,
    GamePayload,
    GameProblemFeedbackDeliveryPayload,
    GameProblemFeedbackPayload,
    GameSelfObservedPayload,
)
from .game_chat import GameChatPayload, GameSelfChattedPayload
from .game_place import GamePlacePayload
from .game_player import GamePlayerInteractedPayload
from .live import (
    LiveEndedPayload,
    LiveStartedPayload,
    MaintenanceStatePayload,
    PreliveStatePayload,
    WrapupStatePayload,
)
from .planner import (
    PlannerBatchItem,
    PlannerDecisionPayload,
    PlannerVerdictPayload,
    StreamerStagePayload,
)
from .room import (
    GiftInfo,
    RoomMessagePayload,
    RoomMessageUser,
    SuperChatInfo,
)
from .room_state import RoomStateWatchedPayload
from .rundown import RundownChangedPayload
from .speech import StreamerSpeechPayload
from .streamer import (
    StreamerAudienceTopicSummaryPayload,
    StreamerPromptDeliveredPayload,
    StreamerPromptReceivedPayload,
)
from .tasks import TaskChangedPayload
from .tool_health import ToolHealthPayload
from .tool_result import ToolResultPayload
from .utterance import (
    UtteranceDroppedPayload,
    UtteranceFailedPayload,
    UtteranceFinishedPayload,
    UtterancePlaybackStartedPayload,
    UtteranceSentenceBoundaryPayload,
    UtteranceStartedPayload,
)

logger = get_logger("Payloads")

__all__ = [
    # agents 控制类事实
    "AgentLeadChangedPayload",
    "AgentLeadCommentaryPayload",
    "AgentLeadSuggestionPayload",
    "AgentPromptedPayload",
    "AgentRepliedPayload",
    # Core 系统事件
    "CoreStartupPayload",
    "CoreShutdownPayload",
    "CoreErrorPayload",
    # live 语义域 — 场次生命周期
    "LiveStartedPayload",
    "LiveEndedPayload",
    "MaintenanceStatePayload",
    "PreliveStatePayload",
    "WrapupStatePayload",
    # room.message.* 直播间行为流
    "RoomMessageUser",
    "GiftInfo",
    "SuperChatInfo",
    "RoomMessagePayload",
    # room.state.* 直播间状态快照
    "RoomStateWatchedPayload",
    # game.* 游戏里程碑与观测
    "GameCommentaryRejectedPayload",
    "GamePayload",
    "GameProblemFeedbackDeliveryPayload",
    "GameProblemFeedbackPayload",
    "GameSelfObservedPayload",
    # game.place.noted 游戏里的地点动静（只落库）
    "GamePlacePayload",
    "GamePlayerInteractedPayload",
    "GameSelfChattedPayload",
    # game.body.* AI 玩家身体事件流
    "BodyEventPayload",
    # game.chat.* 游戏内聊天流
    "GameChatPayload",
    # planner / streamer 决策管线
    "PlannerBatchItem",
    "PlannerDecisionPayload",
    "PlannerVerdictPayload",
    "StreamerStagePayload",
    # rundown 流程单子系统
    "RundownChangedPayload",
    # task.* 异步任务生命周期
    "TaskChangedPayload",
    # background.task.changed 进程内后台长任务
    "BackgroundTaskChangedPayload",
    # tool.result.* 异步工具结果
    "ToolResultPayload",
    # tool.health.* 工具健康状态变更
    "ToolHealthPayload",
    # tts.utterance.* 发声实例生命周期
    "UtteranceStartedPayload",
    "UtteranceFinishedPayload",
    "UtteranceFailedPayload",
    "UtteranceDroppedPayload",
    "UtterancePlaybackStartedPayload",
    "UtteranceSentenceBoundaryPayload",
    # streamer.speech 主播发言业务事实
    "StreamerSpeechPayload",
    # streamer.prompt_received 递话到达事实
    "StreamerPromptReceivedPayload",
    # streamer.prompt_delivered 递话送达事实
    "StreamerPromptDeliveredPayload",
    # streamer.audience_topic_summary 观众话题摘要更新事实
    "StreamerAudienceTopicSummaryPayload",
]
