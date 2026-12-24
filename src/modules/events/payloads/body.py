"""
事件 Payload 定义：game.body.* 身体事件（AI 玩家遭遇，已叙事化）

上游是 MaiCraft 的任务事件流；**分类与叙事化**（哪些值得讲、怎么讲）由
``src/agents/minecraft/attention_matrix.py`` 负责——那是游戏侧知识。
本模块只定义事件契约：具名事件共享一个 payload 类，``kind`` 为判别字段。

契约约定：
- **封闭集合**：``kind`` 取值与事件名一一对应；上游类型可增可减，
  未知类型归 ``unknown`` 并保留 ``source_event_type``，事件类型集合不随上游漂移。
- **遥测不入事件**：血量数值、坐标、游标编号不在这里；主播要这些时走
  工具直读（``minecraft_glance``），不占用叙事通道。
- ``summary`` 是一句可直接讲述的中文事实，由结构化字段生成，
  只陈述有证据的部分。
"""

from typing import Any, ClassVar, Dict, Literal

from pydantic import ConfigDict, Field

from src.modules.events.names import CoreEvents
from src.modules.events.payloads.base import BasePayload
from src.modules.events.registry import register_event
from src.modules.utils.time_utils import now_ms

#: 叙事种类（判别字段取值；与事件名末段一一对应）
BodyKind = Literal[
    "attacked",
    "attack_ended",
    "died",
    "respawned",
    "reflex_started",
    "reflex_finished",
    "dimension_changed",
    "need_unhandled",
    "unknown",
    "gear_broken",
    "discovered",
    "follow_status",
    "sky_changed",
    "player_body_language",
    "player_block_use",
    "others_food_taken",
    "others_things_touched",
    "rare_sighted",
    "items_tossed",
]


@register_event(CoreEvents.GAME_BODY_ATTACKED)
@register_event(CoreEvents.GAME_BODY_ATTACK_ENDED)
@register_event(CoreEvents.GAME_BODY_DIED)
@register_event(CoreEvents.GAME_BODY_RESPAWNED)
@register_event(CoreEvents.GAME_BODY_REFLEX_STARTED)
@register_event(CoreEvents.GAME_BODY_REFLEX_FINISHED)
@register_event(CoreEvents.GAME_BODY_DIMENSION_CHANGED)
@register_event(CoreEvents.GAME_BODY_NEED_UNHANDLED)
@register_event(CoreEvents.GAME_BODY_UNKNOWN)
@register_event(CoreEvents.GAME_BODY_GEAR_BROKEN)
@register_event(CoreEvents.GAME_BODY_DISCOVERED)
@register_event(CoreEvents.GAME_BODY_FOLLOW_STATUS)
@register_event(CoreEvents.GAME_BODY_SKY_CHANGED)
@register_event(CoreEvents.GAME_BODY_PLAYER_BODY_LANGUAGE)
@register_event(CoreEvents.GAME_BODY_PLAYER_BLOCK_USE)
@register_event(CoreEvents.GAME_BODY_OTHERS_FOOD_TAKEN)
@register_event(CoreEvents.GAME_BODY_OTHERS_THINGS_TOUCHED)
@register_event(CoreEvents.GAME_BODY_RARE_SIGHTED)
@register_event(CoreEvents.GAME_BODY_ITEMS_TOSSED)
class BodyEventPayload(BasePayload):
    """AI 玩家身体事件（已分类、已叙事化）。

    发布者：``maicraft_attention`` 采集器
    订阅者：主播 Agent（叙事素材）、Dashboard 只读观察者

    Attributes:
        live_session_id: 场次主键（int）。发布方不填（保持默认 0），
          由场次盖章拦截器注入当前场次的存储主键；0 表示未归属
        game: 游戏标识（发布方必填，如 "minecraft"）
        kind: 叙事种类（判别字段；与事件名末段一致）
        summary: 一句可直接讲述的中文事实（只陈述有证据的部分）
        source_event_type: 上游事件种类（如 ``temporary_task_started``），留痕用
        attacker: 攻击者实体 id（如 ``minecraft:zombie``；无来源时为空串）
        hits: 该次遭遇的命中次数（来自上游片段聚合；0 = 上游未提供）
        resolved: 该次遭遇是否已结束（供主播措辞滞后：已结束就不说"正在被攻击"）
        occurred_at_ms: 上游事实发生时刻（Unix 毫秒；0 = 未提供或无法解析）
        player_uuid: 事件说到的那位玩家的 UUID：player_body_language 是冲 AI 玩家做动作的人（主播据此推他的
          玩家线索），follow_status 是它跟着的人（只透传，不推卡）；其余遭遇、认不出时为空串
        player_name: 同一位玩家的名字（和 ``player_uuid`` 一起有或一起空）
        save_id: 事件发生时角色所在的存档编号；空串表示不分存档或存档不明
        save_name: 同一存档的显示名；空串表示未提供
        details: 事件附带的结构化明细（如容器操作 action 或扔出物品明细），默认为空字典
        timestamp_ms: 本系统发布该事件的时刻（Unix 毫秒）
    """

    # 判别字段：EventBus 在 emit 期校验"事件名末段 == 该字段值"，
    # 多个事件名注册共享一类，挂错事件名直接报错。
    # 必须标 ClassVar：否则 pydantic 会把它当成私有属性（ModelPrivateAttr），
    # 校验期取属性名会直接抛 TypeError。
    _DISCRIMINANT_FIELD: ClassVar[str] = "kind"

    live_session_id: int = Field(
        default=0,
        description="场次主键（live_sessions.id）；发布方不填，由场次盖章拦截器注入",
    )
    game: str = Field(..., description="游戏标识（发布方必填：框架不假定是哪款游戏）")
    kind: BodyKind = Field(..., description="叙事种类（与事件名末段一致）")
    summary: str = Field(default="", description="一句可直接讲述的中文事实")
    source_event_type: str = Field(default="", description="上游事件种类（留痕）")
    attacker: str = Field(default="", description="攻击者实体 id；无来源时为空串")
    hits: int = Field(default=0, description="该次遭遇的命中次数（0 = 上游未提供）")
    resolved: bool = Field(default=False, description="该次遭遇是否已结束")
    reflex_in_danger: bool = Field(
        default=False,
        description="临时生存任务是否属于战斗/自卫类即时危险（只有这类会触发进房欢迎的危急窗口）",
    )
    occurred_at_ms: int = Field(default=0, description="上游事实发生时刻（Unix 毫秒；0 = 未知）")
    player_uuid: str = Field(
        default="",
        description=(
            "事件说到的那位玩家的 UUID（肢体动作：冲它做动作的人；机器操作：动机器的人；"
            "跟随状况：它跟着的人）；没有时为空串"
        ),
    )
    player_name: str = Field(default="", description="同一位玩家的名字；没有时为空串")
    sighting_kind: str = Field(
        default="",
        description="罕见目击细类（如 boss / rare_ore），供即时反应冷却分桶与叙事区分",
    )
    intentional: bool = Field(
        default=False,
        description="是否角色主动选择的死亡回城（寻死回家为 True，意外阵亡为 False）",
    )
    save_id: str = Field(
        default="",
        description="事件发生时角色所在的存档编号；空串表示不分存档或存档不明",
    )
    save_name: str = Field(
        default="",
        description="同一存档的显示名；空串表示未提供",
    )
    details: Dict[str, Any] = Field(
        default_factory=dict,
        description="事件附带的结构化明细（如容器操作 action 或扔出物品明细），缺省为空字典",
    )
    timestamp_ms: int = Field(default_factory=lambda: now_ms(), description="本系统发布时刻（Unix 毫秒）")

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "live_session_id": 0,
                "game": "minecraft",
                "kind": "attacked",
                "summary": "正在被僵尸攻击（已命中 3 次）",
                "source_event_type": "agent.damaged",
                "attacker": "minecraft:zombie",
                "hits": 3,
                "resolved": False,
                "occurred_at_ms": 1789556183580,
                "timestamp_ms": 1789556184000,
            }
        }
    )


__all__ = ["BodyEventPayload", "BodyKind"]
