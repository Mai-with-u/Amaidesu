"""
事件 Payload 定义：live.* 直播场次生命周期

定义 ``live.started`` / ``live.ended`` 场次生命周期事件 Payload，以及
``live.wrapup.started`` / ``live.wrapup.cancelled`` 准备下播状态变更事件。

场次 = 一段有开始/结束边界的直播时间段（LiveSessionManager 维护，
一房多场：房间是场次之上的静态属性）。由 LiveSessionManager 作为
唯一发布方：

- ``live.started``：显式场次开启（手动开启 / 模拟器回放自动开启 / 断线续播）。
  默认场次不复用：本事件只在显式 ``open_session`` 或 ``resume_session`` 时发布。
- ``live.ended``：显式场次结束（手动结束 / 进程退出时关闭 / 回放结束 / 删除进行中场次前
  先结束）。

字段约束：
- ``live_session_id`` 为 ``live_sessions`` 表 INTEGER 主键，事件即事实：
  订阅方无需再向存储反查。
- ``source`` 标记场次来源（manual=手动 / replay=模拟器回放 / generate=模拟器生成 /
  legacy=历史遗留）。
- ``kind`` 标记场次类型（live=正式，面向真实观众 / rehearsal=彩排，模拟、回放与
  调试）。订阅方按它分流：主播记忆只读同类场次的回顾，对外同步只认正式场。
- 时间字段统一毫秒（``timestamp_ms`` / ``started_at_ms`` / ``ended_at_ms``）。
"""

from typing import ClassVar, Literal, Optional

from pydantic import Field

from src.modules.events.names import CoreEvents
from src.modules.events.payloads.base import BasePayload
from src.modules.events.registry import register_event
from src.modules.types.session_kind import SESSION_KIND_LIVE, SessionKind
from src.modules.utils.time_utils import now_ms


@register_event(CoreEvents.LIVE_STARTED)
class LiveStartedPayload(BasePayload):
    """
    直播场次开始事件 Payload

    事件名：``live.started``
    发布者：LiveSessionManager（``open_session``）
    订阅者：观察器（场次侧边栏/状态条）、事件历史（场次边界回看）

    Attributes:
        live_session_id: 场次主键（live_sessions.id）
        source: 场次来源（manual / replay / generate / legacy）
        kind: 场次类型（live=正式 / rehearsal=彩排）
        title: 场次标题（新开场次必有值：未给时后端按开播时刻生成；None 仅见于续播的历史空标题行）
        room_id: 房间/频道标识（普通属性，可为空）
        platform: 平台标识（可为空）
        started_at_ms: 场次开始时刻（Unix 毫秒）
        resumed: 断线续播标记（True=恢复上次中断的场次继续播，而非新开一场）。
            订阅方据此跳过只属于"新场开播"的动作（如开场白、场内状态清零），
            只恢复"正在直播"的活跃态
        timestamp_ms: 事件发布时间戳（Unix 毫秒）
    """

    live_session_id: int = Field(..., description="场次主键（live_sessions.id）")
    source: str = Field(default="manual", description="场次来源：manual / replay / generate / legacy")
    kind: SessionKind = Field(default=SESSION_KIND_LIVE, description="场次类型：live=正式 / rehearsal=彩排")
    title: Optional[str] = Field(default=None, description="场次标题（可选）")
    room_id: str = Field(default="", description="房间/频道标识（普通属性，可为空）")
    platform: str = Field(default="", description="平台标识（可为空）")
    started_at_ms: int = Field(
        default_factory=lambda: now_ms(),
        description="场次开始时刻（Unix 毫秒）",
    )
    resumed: bool = Field(
        default=False,
        description="断线续播标记：True=恢复上次中断的场次继续播，订阅方跳过新场专属动作（开场白、清场）",
    )
    timestamp_ms: int = Field(
        default_factory=lambda: now_ms(),
        description="场次开始时刻（Unix 毫秒）",
    )
    timestamp_ms: int = Field(
        default_factory=lambda: now_ms(),
        description="事件发布时间戳（Unix 毫秒）",
    )


@register_event(CoreEvents.LIVE_ENDED)
class LiveEndedPayload(BasePayload):
    """
    直播场次结束事件 Payload

    事件名：``live.ended``
    发布者：LiveSessionManager（``close_session`` / 进程退出时关闭）
    订阅者：观察器、事件历史

    Attributes:
        live_session_id: 场次主键（live_sessions.id）
        source: 场次来源（manual / replay / generate / legacy）
        kind: 场次类型（live=正式 / rehearsal=彩排）
        reason: 结束原因说明（手动结束 / 进程退出 / 回放结束等，人类可读）
        duration_ms: 场次时长（毫秒；无法确定时为 None）
        empty_discarded: 空场次是否被丢弃（结束时无任何明细行的场次不保留，
            该标记为 True 时本场次行已被删除，live_session_id 不再有效）
        superseded: 是否被新开的场次顶掉（开新场次前自动结束旧场次时为 True）。
            紧接着就是下一场的 ``live.started``，订阅方据此跳过只属于
            "真下播"的动作（如主播道别）
        deleted: 场次行将被删除（删除进行中场次时先结束再删行，此时为 True）。
            发事件时行还在，订阅方处理时多半已删：与 ``empty_discarded`` 同样
            对待——不再往这一场写东西（如给主播道别句盖这一场的编号）、不做
            收播整理。缺省 False，旧发布方不填即"不删"
        ended_at_ms: 场次结束时刻（Unix 毫秒）
        timestamp_ms: 事件发布时间戳（Unix 毫秒）
    """

    live_session_id: int = Field(..., description="场次主键（live_sessions.id）")
    source: str = Field(default="manual", description="场次来源：manual / replay / generate / legacy")
    kind: SessionKind = Field(default=SESSION_KIND_LIVE, description="场次类型：live=正式 / rehearsal=彩排")
    reason: str = Field(default="", description="结束原因说明（人类可读）")
    duration_ms: Optional[int] = Field(default=None, ge=0, description="场次时长（毫秒）")
    empty_discarded: bool = Field(
        default=False,
        description="空场次丢弃标记：True 时场次行已删除，live_session_id 不再有效",
    )
    superseded: bool = Field(
        default=False,
        description="被新开的场次顶掉：True 时紧接着就是下一场的 live.started，不是真下播",
    )
    deleted: bool = Field(
        default=False,
        description="场次行将被删除（删除进行中场次时先结束再删行）：与 empty_discarded 同样对待，不再写入这一场",
    )
    in_wrapup: bool = Field(
        default=False,
        description="结束那一刻是否处于准备下播中：True 时主播已提前完成道别（不跑道别轮），"
        "下游据此跳过只属于道别轮的等待（如对外同步等 proactive:signoff 信号）",
    )
    ended_at_ms: int = Field(
        default_factory=lambda: now_ms(),
        description="场次结束时刻（Unix 毫秒）",
    )
    timestamp_ms: int = Field(
        default_factory=lambda: now_ms(),
        description="事件发布时间戳（Unix 毫秒）",
    )


@register_event(CoreEvents.LIVE_WRAPUP_STARTED)
@register_event(CoreEvents.LIVE_WRAPUP_CANCELLED)
class WrapupStatePayload(BasePayload):
    """
    准备下播状态变更事件 Payload（进入 / 取消共用一类，判别字段区分）

    事件名：``live.wrapup.started`` / ``live.wrapup.cancelled``
    发布者：LiveSessionManager（``start_wrapup`` / ``cancel_wrapup``）
    订阅者：主播 Agent（各触发一轮强制决策）、观察器（直播控制台状态条）

    两事件字段相同（同族同形状 → 一类多注册）；判别字段 ``action`` 由
    EventBus 在 emit 期与事件名末段核对，挂错名直接报错。不叫 ``kind`` 的
    原因：live 域既有载荷里 ``kind`` 已表示场次类型（live / rehearsal），
    同域同词不能两个意思；"变更动作名"沿用 ``rundown.changed`` 载荷的
    ``action`` 先例。

    Attributes:
        live_session_id: 场次主键（live_sessions.id）
        action: 状态变更动作（started=进入准备下播 / cancelled=取消准备下播）
        timestamp_ms: 事件发布时间戳（Unix 毫秒）
    """

    # 判别字段：EventBus 在 emit 期校验"事件名末段 == 该字段值"，
    # 两重注册共享一类，挂错事件名直接报错
    _DISCRIMINANT_FIELD: ClassVar[str] = "action"

    live_session_id: int = Field(..., description="场次主键（live_sessions.id）")
    action: Literal["started", "cancelled"] = Field(..., description="状态变更动作：started=进入 / cancelled=取消")
    timestamp_ms: int = Field(
        default_factory=lambda: now_ms(),
        description="事件发布时间戳（Unix 毫秒）",
    )


__all__ = [
    "LiveEndedPayload",
    "LiveStartedPayload",
    "MaintenanceStatePayload",
    "PreliveStatePayload",
    "WrapupStatePayload",
]


@register_event(CoreEvents.LIVE_PRELIVE_CHANGED)
class PreliveStatePayload(BasePayload):
    """候场倒计时状态变更事件 Payload（单一事件 + 动作字段）。

    事件名：``live.prelive.changed``
    发布者：PreliveCoordinator（进入/延长/切维护/恢复/转正式/取消各发一条）
    订阅者：观察器（直播控制台候场状态条与倒计时小部件）

    候场不建正式场次，因此载荷没有 ``live_session_id``；``action`` 只表达这次
    状态怎么变了，不参与事件名判别（同一事件承载多种变更）。
    """

    action: Literal["started", "extended", "maintenance_on", "maintenance_off", "finished", "cancelled"] = Field(
        ..., description="候场状态动作：开始/调整时长/切维护/恢复/转正式/取消"
    )
    kind: SessionKind = Field(default=SESSION_KIND_LIVE, description="本次预备开播的场次类型")
    ends_at_ms: int = Field(default=0, description="预计正式开播时刻；维护中或未激活时为 0")
    remaining_ms: int = Field(default=0, description="距正式开播还剩多久（发布时刻算）")
    stream_url: str = Field(default="", description="观众可访问的直播间地址")
    timestamp_ms: int = Field(default_factory=lambda: now_ms(), description="事件发布时间戳（Unix 毫秒）")


@register_event(CoreEvents.LIVE_MAINTENANCE_STARTED)
@register_event(CoreEvents.LIVE_MAINTENANCE_ENDED)
class MaintenanceStatePayload(BasePayload):
    """直播中临时维护状态变更 Payload（进入 / 结束共用一类）。

    事件名：``live.maintenance.started`` / ``live.maintenance.ended``
    发布者：PreliveCoordinator
    订阅者：主播 Agent（暂停/恢复决策）、观察器

    判别字段 ``action`` 与事件名末段一致（同族多注册）；场次仍在进行中，
    载荷带 ``live_session_id`` 供订阅方确认是哪一场。
    """

    _DISCRIMINANT_FIELD: ClassVar[str] = "action"

    live_session_id: int = Field(..., description="场次主键（live_sessions.id）")
    action: Literal["started", "ended"] = Field(..., description="维护动作：started=进入 / ended=结束")
    timestamp_ms: int = Field(default_factory=lambda: now_ms(), description="事件发布时间戳（Unix 毫秒）")
