"""被持久化实体的数据契约子包。

存放存储表对应的数据模型（Pydantic 契约）：仓储据此序列化 / 反序列化，
Agent 与 Dashboard 等消费方依赖方向一律向下（agents → modules、
dashboard → storage），本包不反向依赖任何上层。
"""

from src.modules.storage.models.chat import (
    ChatDateCount,
    DailyDanmakuCount,
    GiftRecord,
    GuardRecord,
    LiveChatMessage,
    SessionSpeaker,
    SessionSpeechMoment,
    SuperChatRecord,
    ViewerSessionParticipation,
)
from src.modules.storage.models.clipping import (
    ClipSegment,
    ClipSegmentUpdate,
    NewClipSegment,
)
from src.modules.storage.models.events import (
    DelegationRecord,
    GameEventRecord,
    GameEventTypeCount,
    GamePlaceMark,
    GameSaveSpan,
    IndexedGameEvent,
)
from src.modules.storage.models.game_creatures import GameCreatureRecord
from src.modules.storage.models.game_problem_feedback import (
    FEEDBACK_CLOSE_REASON_DUPLICATE,
    FEEDBACK_CLOSE_REASON_NOT_PLANNED,
    FEEDBACK_CLOSE_REASON_RESOLVED,
    FEEDBACK_CLOSE_REASONS,
    FEEDBACK_STATUS_CLOSED,
    FEEDBACK_STATUS_OPEN,
    FEEDBACK_STATUSES,
    GameProblemFeedbackRecord,
)
from src.modules.storage.models.game_problem_feedback_delivery import (
    DELIVERY_CHANNEL_GITHUB_ISSUE,
    DELIVERY_CHANNEL_MAIGO_GROUP,
    DELIVERY_CHANNELS,
    GameProblemFeedbackDeliveryRecord,
)
from src.modules.storage.models.game_work_docs import GameWorkDocRecord
from src.modules.storage.models.learned_skills import LearnedSkillRecord, LearnedSkillScope
from src.modules.storage.models.memory import (
    Viewer,
    ViewerName,
    ViewerSelfNote,
)
from src.modules.storage.models.rundown import (
    DEBUT_ZATSUDAN_RUNDOWN,
    DEFAULT_RUNDOWN,
    GAME_OPENING_TALK_RUNDOWN,
    RUNDOWN_PRESETS,
    Rundown,
    RundownInstance,
    RundownInstanceSegment,
    RundownSegment,
    RundownTransition,
    SegmentMode,
)
from src.modules.storage.models.sessions import LiveSession, LiveSessionListItem
from src.modules.storage.models.social_facts import (
    SOCIAL_FACT_KINDS,
    SOCIAL_FACT_STATUSES,
    NewSocialFact,
    SocialFact,
    SocialFactKind,
)
from src.modules.storage.models.sim import SimGift, SimPersona
from src.modules.storage.models.tool_calls import (
    TOOL_CALL_OUTCOMES,
    TOOL_CALL_REJECTED_OUTCOMES,
    NewToolCall,
    ToolCallStats,
)
from src.modules.storage.models.topics import TimelineSummaryEntry
from src.modules.storage.models.viewer_identity import PendingViewerSummary

__all__ = [
    # chat 域
    "ChatDateCount",
    "DailyDanmakuCount",
    "GiftRecord",
    "GuardRecord",
    "LiveChatMessage",
    "SessionSpeaker",
    "SessionSpeechMoment",
    "SuperChatRecord",
    "ViewerSessionParticipation",
    # clipping 域
    "ClipSegment",
    "ClipSegmentUpdate",
    "NewClipSegment",
    # events 域
    "DelegationRecord",
    "GameEventRecord",
    "GameSaveSpan",
    "GamePlaceMark",
    "IndexedGameEvent",
    "GameEventTypeCount",
    # game_creatures 域
    "GameCreatureRecord",
    # game_work_docs 域
    "GameWorkDocRecord",
    # game_problem_feedback 域
    "FEEDBACK_CLOSE_REASON_DUPLICATE",
    "FEEDBACK_CLOSE_REASON_NOT_PLANNED",
    "FEEDBACK_CLOSE_REASON_RESOLVED",
    "FEEDBACK_CLOSE_REASONS",
    "FEEDBACK_STATUS_CLOSED",
    "FEEDBACK_STATUS_OPEN",
    "FEEDBACK_STATUSES",
    "GameProblemFeedbackRecord",
    # game_problem_feedback_delivery 域
    "DELIVERY_CHANNEL_GITHUB_ISSUE",
    "DELIVERY_CHANNEL_MAIGO_GROUP",
    "DELIVERY_CHANNELS",
    "GameProblemFeedbackDeliveryRecord",
    # agent_learned_skills 域
    "LearnedSkillRecord",
    "LearnedSkillScope",
    # memory 域
    "Viewer",
    "ViewerName",
    "ViewerSelfNote",
    # rundown 域
    "DEBUT_ZATSUDAN_RUNDOWN",
    "DEFAULT_RUNDOWN",
    "GAME_OPENING_TALK_RUNDOWN",
    "RUNDOWN_PRESETS",
    "Rundown",
    "RundownInstance",
    "RundownInstanceSegment",
    "RundownSegment",
    "RundownTransition",
    "SegmentMode",
    # sessions 域
    "LiveSession",
    "LiveSessionListItem",
    # social_facts 域
    "SOCIAL_FACT_KINDS",
    "SOCIAL_FACT_STATUSES",
    "NewSocialFact",
    "SocialFact",
    "SocialFactKind",
    # sim 域
    "SimGift",
    "SimPersona",
    # tool_calls 域
    "TOOL_CALL_OUTCOMES",
    "TOOL_CALL_REJECTED_OUTCOMES",
    "NewToolCall",
    "ToolCallStats",
    # topics 域
    "TimelineSummaryEntry",
    # viewer_identity 域
    "PendingViewerSummary",
]
