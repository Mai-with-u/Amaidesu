"""
事件 Payload 定义：streamer 递话到达与送达事实

- ``streamer.prompt_received``：主播 Agent 受理递话成功即发一条（含全文原文）。
  与 ``agent.prompted``（只读观察者，两条调用面在 AgentControl 收口）互补：本事件
  在递话进入提醒队列的单一受理点发出，兼作续播重放的数据源——进程重启接回
  场次时，从诊断事件流文件回读上一进程窗口的递话补进提醒队列，重启不再吞掉
  运营留言。
- ``streamer.prompt_delivered``：决策执行器开窗取空提醒队列时发一条（载荷是这一窗
  取走的递话原文）。续播重放按"收到 − 已送达"对账，已经送进决策回合的不再重放。
- ``streamer.audience_topic_summary``：后台维护器的话题摘要落地事实（一句话概括
  观众弹幕在聊什么；``text`` 为空串表示清空，回到无摘要空态）。
"""

from typing import List

from pydantic import Field

from src.modules.events.names import CoreEvents
from src.modules.events.payloads.base import BasePayload
from src.modules.events.registry import register_event
from src.modules.utils.time_utils import now_ms


@register_event(CoreEvents.STREAMER_PROMPT_RECEIVED)
class StreamerPromptReceivedPayload(BasePayload):
    """
    递话到达主播 Agent 事件 Payload（receive_prompt 受理成功的单一受理点）。

    Attributes:
        content: 递话内容全文（不截断；应用日志只留 60 字符，全文以本事件为准）
        source: 发起方标识（运营 REST / 跨 Agent 调用面各自的自述）
        live_session_id: 场次主键（发布方不填，由场次盖章拦截器注入；0=未归属）
        timestamp_ms: 事件发布时间戳（Unix 毫秒）
    """

    content: str = Field(..., description="递话内容全文（不截断）")
    source: str = Field(default="", description="发起方标识")
    live_session_id: int = Field(
        default=0,
        description="场次主键（live_sessions.id）；发布方不填，由场次盖章拦截器注入；0=未归属",
    )
    timestamp_ms: int = Field(
        default_factory=lambda: now_ms(),
        description="事件发布时间戳（Unix 毫秒）",
    )


@register_event(CoreEvents.STREAMER_PROMPT_DELIVERED)
class StreamerPromptDeliveredPayload(BasePayload):
    """
    递话送进决策回合事件 Payload（提醒队列取空的单一送达点）。

    Attributes:
        contents: 这一窗取走的递话全文（按入队先后；同文多条照实多次列出）
        live_session_id: 场次主键（发布方不填，由场次盖章拦截器注入；0=未归属）
        timestamp_ms: 事件发布时间戳（Unix 毫秒）
    """

    contents: List[str] = Field(default_factory=list, description="这一窗取走的递话全文（按入队先后）")
    live_session_id: int = Field(
        default=0,
        description="场次主键（live_sessions.id）；发布方不填，由场次盖章拦截器注入；0=未归属",
    )
    timestamp_ms: int = Field(
        default_factory=lambda: now_ms(),
        description="事件发布时间戳（Unix 毫秒）",
    )


@register_event(CoreEvents.STREAMER_AUDIENCE_TOPIC_SUMMARY)
class StreamerAudienceTopicSummaryPayload(BasePayload):
    """
    观众话题摘要更新事件 Payload（``streamer.audience_topic_summary``）。

    一句话概括"观众弹幕在聊什么"，由后台维护器每轮摘要落地后发布；
    长时间无观众弹幕走清空路径时也发一条、``text`` 为空串（订阅方据此
    回到空态）。与 Planner 决策载荷里的 ``topic_summary``（发言要点）是
    两个概念，命名里加 audience 以示区分。

    Attributes:
        live_session_id: 场次主键（发布方已解析，填实际值；0=未归属）
        text: 摘要文本（≤80 字一句话；空串=摘要已清空，回到无摘要空态）
        updated_ms: 本条摘要的生成/清空时刻（Unix 毫秒）
    """

    live_session_id: int = Field(
        default=0,
        description="场次主键（live_sessions.id）；0=未归属",
    )
    text: str = Field(
        default="",
        description="摘要文本（一句话，≤80 字）；空串=摘要已清空，回到无摘要空态",
    )
    updated_ms: int = Field(
        default_factory=lambda: now_ms(),
        description="本条摘要的生成/清空时刻（Unix 毫秒）",
    )


__all__ = [
    "StreamerAudienceTopicSummaryPayload",
    "StreamerPromptDeliveredPayload",
    "StreamerPromptReceivedPayload",
]
