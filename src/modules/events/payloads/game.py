"""
事件 Payload 定义：game.* 游戏事件

定义低频叙事类 ``GamePayload``（milestone / attention_required / error / report，
对应存储 ``game_events`` 表）与高频快照类 ``GameBoardStatePayload``
（进程内游戏状态流，呈现专用、不落存储）。

契约约定：
- GamePayload 低频、只发重大变化（挖到钻石 / 通关章节 / 安全阀偏差 / 异常 / 交付与升级）
- 同一 ``GamePayload`` 类在 4 个事件名下复用，通过 ``event_type`` 字段判别
- ``scene`` 字段携带场景信息（关卡坐标 / 区块名等自由文本），便于回顾
- ``report_kind`` 仅 report 事件使用：delivery=交付总结 / escalation=升级决策 /
  undelivered=游戏侧自己停了、没交付结果（系统代发，不算做完）
- GameBoardStatePayload 每步落子即发，事件名 ``game.state.changed``（三层名
  避开存储记录器的 ``game.*`` 单层通配），订阅者是 widget 呈现桥
"""

from typing import Any, ClassVar, Dict, List, Literal, Optional

from pydantic import ConfigDict, Field

from src.modules.events.names import CoreEvents
from src.modules.events.payloads.base import BasePayload
from src.modules.events.registry import register_event
from src.modules.utils.time_utils import now_ms


@register_event(CoreEvents.GAME_MILESTONE)
@register_event(CoreEvents.GAME_ATTENTION_REQUIRED)
@register_event(CoreEvents.GAME_ERROR)
@register_event(CoreEvents.GAME_REPORT)
@register_event(CoreEvents.GAME_SUSPEND_NO_PROGRESS)
class GamePayload(BasePayload):
    """
    游戏事件 Payload（统一形状 + event_type 判别）

    事件名：
    - ``game.milestone`` — 重大进展（挖到钻石 / 通关章节）
    - ``game.attention_required`` — 安全阀偏差报告（"我先回血再去挖钻石"）
    - ``game.error`` — 游戏异常
    - ``game.report`` — 游戏 Agent 主动向派发方上报（交付总结 / 升级决策）
    - ``game.suspend.no_progress`` — 挂起等目标事件的无进展看门狗（站桩超上限叫醒重新评估）

    发布者：游戏 Agent（BaseAgent 事件上报面）
    订阅者：主播 Planner（监听重大变化做决策）

    Attributes:
        live_session_id: 场次主键（int）。发布方不填（保持默认 0），
          由场次盖章拦截器注入当前场次的存储主键；0 表示未归属
        game: 游戏标识（如 "minecraft"/"stardew_valley"）
        event_type: 事件类型 Literal（与 5 个事件名一一对应）
        message: 人类可读的描述（"挖到钻石了！" / "生命值低于 30%"）
        scene: 场景信息（关卡坐标 / 区块名等自由文本，留空表示无场景上下文）
        report_kind: 上报种类（仅 event_type="report" 时有值）
        timestamp_ms: 事件时间戳（Unix 毫秒）
    """

    # 判别字段：EventBus 在 emit 期校验"事件名末段 == 该字段值"，
    # 四重注册共享一类，挂错事件名直接报错
    _DISCRIMINANT_FIELD: ClassVar[str] = "event_type"

    live_session_id: int = Field(
        default=0,
        description="场次主键（live_sessions.id）；发布方不填，由场次盖章拦截器注入",
    )
    game: str = Field(..., description="游戏标识（如 'minecraft'/'stardew_valley'）")
    event_type: Literal["milestone", "attention_required", "error", "report", "no_progress"] = Field(
        ...,
        description="事件类型。5 类与 game.* 五事件名一一对应，通配订阅 game.* 时按此分发",
    )
    message: str = Field(..., description="人类可读的描述")
    scene: str = Field(default="", description="场景信息（关卡坐标/区块名等自由文本）")
    # 事件发生时角色所在的存档：由发布方（游戏 Agent / 采集器）按自己读到的世界身份填，
    # 不由框架按分发时刻补——换存档前后几刻的事件会被归错。下播整理据此判定档案与承诺属于哪个存档
    save_id: str = Field(
        default="",
        description="存档编号（游戏给的不透明串，只做相等比较）；空串 = 这个游戏不分存档或当时还没认出存档",
    )
    save_name: str = Field(default="", description="存档给人看的名字（只显示，不当键）")
    report_kind: Optional[Literal["delivery", "escalation", "undelivered"]] = Field(
        default=None,
        description=(
            "上报种类（仅 event_type='report' 时有值：delivery=交付总结 / escalation=升级决策 / "
            "undelivered=游戏侧停了却没交付结果，不算做完）"
        ),
    )
    is_failure: bool = Field(
        default=False,
        description="是否属于失败或未完成的进展通报（如目标未做成时的 milestone），供副屏动态摘要跳过失败噪声",
    )
    # 上报针对哪件委派：主播侧按任务号对上手头那件，上一件的迟到上报、交付后被叫醒的新任务都不会改写它
    delegation_ids: List[str] = Field(
        default_factory=list,
        description="这条上报针对的委派任务号（游戏 Agent 这一批在做的委派）；空 = 不针对哪件委派",
    )
    # 任务上下文（超集形状：四类事件共用，缺省即"本次与身体事件无关"）。
    # 身体事件来自 MaiCraft 的任务事件流（紧急反应/处理不了的需求），由游戏 Agent 观察后随上报携带；
    # 主播据此说"你在进行 xx 任务的时候遭遇了僵尸的攻击"，而不必自己去猜时间与结局。
    occurred_at_ms: int = Field(
        default=0,
        description="所述事实的发生时刻（Unix 毫秒；0 = 不适用或未知，不得编造）",
    )
    already_resolved: bool = Field(
        default=False,
        description="所述状况在上报时刻是否已经结束（供主播措辞滞后：已结束就不说'正在被攻击'）",
    )
    body_events: List[Dict[str, Any]] = Field(
        default_factory=list,
        description="相关身体事件（本批任务期间观察到的身体事件，最多若干条；空 = 无）",
    )
    notable: bool = Field(
        default=False,
        description="是否为值得当场短反应的高光里程碑（如开箱发现稀罕宝物）",
    )
    timestamp_ms: int = Field(
        default_factory=lambda: now_ms(),
        description="事件时间戳（Unix 毫秒）",
    )

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "live_session_id": 0,
                "game": "minecraft",
                "event_type": "milestone",
                "message": "挖到钻石了！",
                "scene": "y=-12, biome=deepslate",
                "timestamp_ms": 1706745600000,
            }
        }
    )


@register_event(CoreEvents.GAME_STATE_CHANGED)
class GameBoardStatePayload(BasePayload):
    """进程内游戏状态高频快照（呈现流，不落存储）

    事件名：``game.state.changed``——每步状态迁移即发，消费方是 widget
    呈现桥（推给透明页渲染），刻意不走 ``game_events`` 低频表。

    Attributes:
        live_session_id: 场次主键（int）。发布方不填（保持默认 0），
          由场次盖章拦截器注入当前场次的存储主键；0 表示未归属
        game: 游戏标识（如 "game_2048"）
        board: 棋盘矩阵（0 表示空格；非方阵棋盘的游戏可自行约定形状）
        score: 当前累计得分
        moves: 已完成的有效步数
        max_tile: 当前盘面最大块值
        over: 是否终局
        last_direction: 触发本次变更的落子方向（up/down/left/right；restart
          或首帧推送为 None——前端据此决定是否播滑动动画）
        history: 最近若干步的方向序列（旧→新，环形截断；重开一局清空），
          供前端渲染操作历史
        timestamp_ms: 事件时间戳（Unix 毫秒）
    """

    live_session_id: int = Field(
        default=0,
        description="场次主键（live_sessions.id）；发布方不填，由场次盖章拦截器注入",
    )
    game: str = Field(..., description="游戏标识（如 'game_2048'）")
    board: List[List[int]] = Field(..., description="棋盘矩阵（0 表示空格）")
    score: int = Field(default=0, ge=0, description="当前累计得分")
    moves: int = Field(default=0, ge=0, description="已完成的有效步数")
    max_tile: int = Field(default=0, ge=0, description="当前盘面最大块值")
    over: bool = Field(default=False, description="是否终局")
    last_direction: Optional[str] = Field(
        default=None,
        description="触发本次变更的落子方向（up/down/left/right）；restart/首帧为 None",
    )
    history: List[str] = Field(
        default_factory=list,
        description="最近若干步方向序列（旧→新，环形截断；重开清空）",
    )
    timestamp_ms: int = Field(
        default_factory=lambda: now_ms(),
        description="事件时间戳（Unix 毫秒）",
    )


@register_event(CoreEvents.GAME_SELF_OBSERVED)
class GameSelfObservedPayload(BasePayload):
    """AI 玩家对自身的结构化读数（observe self）：只落 game_events 作证据，不唤醒主播。"""

    live_session_id: int = Field(
        default=0,
        description="场次主键；发布方不填，由场次盖章拦截器注入（0 = 未归属）",
    )
    game: str = Field(..., description="游戏标识")
    inventory: List[Dict[str, Any]] = Field(default_factory=list, description="背包物品读数（item/name/count）")
    held: str = Field(default="", description="主手物品 ID；空串 = 没读到主手")
    save_id: str = Field(default="", description="读数时所在存档编号")
    save_name: str = Field(default="", description="读数时所在存档显示名")
    timestamp_ms: int = Field(default_factory=lambda: now_ms(), description="读数时刻（Unix 毫秒）")


@register_event(CoreEvents.GAME_COMMENTARY_REJECTED)
class GameCommentaryRejectedPayload(BasePayload):
    """解说前提守卫拒回观测事件 Payload（三层名 ``game.commentary.rejected``）。

    用于记录宿主侧解说前提守卫的每次拦截事实，供诊断事件流与场次复盘统计消费；
    不携带解说正文等自由文本，也不触发主播决策或低频里程碑落库。
    """

    live_session_id: int = Field(
        default=0,
        description="场次主键（live_sessions.id）；发布方不填，由场次盖章拦截器注入",
    )
    game: str = Field(..., description="游戏标识（如 'minecraft'）")
    condition: Literal["recently_issued", "settled_during_step", "evidence_mismatch"] = Field(
        ...,
        description=(
            "命中的守卫条件（recently_issued=刚下达未落稳 / settled_during_step=写作期间目标变终态 / "
            "evidence_mismatch=证据强度或计划与要点不符）"
        ),
    )
    blocking_goal_ids: List[int] = Field(
        default_factory=list,
        description="触发本次拦截的受守卫目标编号列表（升序）",
    )
    window_ms: int = Field(
        default=0,
        ge=0,
        description="当前生效的条件①暂扣窗时长（毫秒）",
    )
    reason: str = Field(
        default="",
        description="返回给模型的简明拒回原因说明（不含敏感信息）",
    )
    round_id: str = Field(
        default="",
        description="关联的推理轮次 ID（空串表示无轮次标识）",
    )
    timestamp_ms: int = Field(
        default_factory=lambda: now_ms(),
        description="事件时间戳（Unix 毫秒）",
    )


@register_event(CoreEvents.GAME_PROBLEM_FEEDBACK_RECORDED)
class GameProblemFeedbackPayload(BasePayload):
    """游戏问题反馈记录事实事件 Payload（三层名 ``game.problem_feedback.recorded``）。

    游戏 Agent 调 ``minecraft_problem_feedback`` 把工具/能力层面的问题落库成功即发一条：
    载荷只带她填的三项与记录编号，完整证据列表按 ``feedback_id`` 查 ``game_problem_feedback``
    表。订阅者是管理后台（弹通知与页面查看）；不唤醒主播决策、不落 ``game_events`` 里程碑表。
    """

    live_session_id: int = Field(
        default=0,
        description="场次主键（live_sessions.id）；发布方不填，由场次盖章拦截器注入",
    )
    game: str = Field(..., description="游戏标识（现固定为 'minecraft'）")
    feedback_id: int = Field(..., description="记录编号（game_problem_feedback.id）；完整证据按它查")
    kind: Literal["blocked", "unexpected"] = Field(
        ..., description="问题类型（blocked=想做但做不成 / unexpected=表现和预期对不上）"
    )
    intent: str = Field(..., description="她当时想做成什么")
    observed: str = Field(..., description="实际怎样、和预期差在哪")
    has_snapshot: bool = Field(
        default=False,
        description="证据里是否带画面快照",
    )
    timestamp_ms: int = Field(
        ...,
        description="记录时刻（Unix 毫秒）；与落库行的 created_at_ms 是同一个值",
    )


@register_event(CoreEvents.GAME_PROBLEM_FEEDBACK_DELIVERY_FINISHED)
class GameProblemFeedbackDeliveryPayload(BasePayload):
    """一次问题反馈推送（往开发群发消息，或开 GitHub issue）结束事实事件 Payload（三层名 ``game.problem_feedback.delivery_finished``）。

    推送部件把结果行写进 ``game_problem_feedback_delivery`` 表后即发一条，成与不成都发；
    载荷带渠道与成败，订阅者是管理后台（没推成时弹右上角通知，问题反馈页显示推送结果）；
    不唤醒主播决策、不落 ``game_events`` 里程碑表。
    """

    live_session_id: int = Field(
        default=0,
        description="场次主键（live_sessions.id）；发布方不填，由场次盖章拦截器注入",
    )
    feedback_id: int = Field(..., description="推的是哪条问题反馈（game_problem_feedback.id）")
    channel: Literal["maigo_group", "github_issue"] = Field(
        ..., description="问题反馈推送渠道（maigo_group=开发群消息 / github_issue=GitHub issue）"
    )
    success: bool = Field(..., description="推成与否")
    error: str = Field(default="", description="没推成的原因；推成为空串")
    issue_url: str = Field(default="", description="GitHub 渠道推成时开出的 issue 地址；其余为空串")
    timestamp_ms: int = Field(
        ...,
        description="这次推送的时刻（Unix 毫秒）；与结果表该行的 created_at_ms 是同一个值",
    )


__all__ = [
    "GameBoardStatePayload",
    "GameCommentaryRejectedPayload",
    "GamePayload",
    "GameProblemFeedbackDeliveryPayload",
    "GameProblemFeedbackPayload",
    "GameSelfObservedPayload",
]
