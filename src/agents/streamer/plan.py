"""DecisionPlan - reply_tool 与 Replier 之间的表达意图契约。

设计原则：
- 这是主播 Agent **内部**数据结构，不跨 Agent 共享，因此放在
  ``src/agents/streamer/`` 下，而不是 ``src/modules/types/``。
- Planner（决策主体）的 ReAct 循环实际以 dict 形式流转决策产物
  （见 ``planner.py`` 的 outcome dict）；DecisionPlan 只在 reply_tool
  ↔ Replier 边界构造——``tools/reply_tool.py`` 把工具调用参数适配为
  DecisionPlan，作为 ``Replier.generate`` 的接口形态。
- 字段集最小化：只保留表达阶段真正需要的决策信息，不加投机性未来字段。
- ``extra="forbid"``：与代码库其他 Pydantic 模型一致，严格拒绝未知字段。

字段说明：
- ``should_reply``: 是否参与回复
- ``target``: 要回应的弹幕 message_id 或片段（None 表示无特定目标）
- ``topic_summary``: 当前话题摘要（来自态势缓存，给表达阶段提供上下文）
- ``reply_guidance``: 给 Replier 的回复指引（语气、重点等）
- ``speculation``: 解说通路的推测素材（游戏侧提交、还没查证的方向性猜想；规划器路径保持空串）
- ``emotion`` / ``intensity``: Planner 决定的情绪与强度，上层组装发声数据使用
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field

from src.agents.streamer.timeline import PlayerNote
from src.modules.tools.models import ToolCallAttachment
from src.modules.types.emotion_vocab import Emotion

from .canonical import strip_assistant_channel_prefix, turn_to_message


class DecisionPlan(BaseModel):
    """决策阶段产出 / 表达阶段消费的结构化计划。

    所有字段都有默认值，允许决策阶段在"不参与"场景下直接 ``DecisionPlan()``
    返回一个语义清晰的空计划。
    """

    model_config = ConfigDict(extra="forbid")

    should_reply: bool = False
    target: Optional[str] = None
    topic_summary: str = ""
    reply_guidance: str = ""
    # 解说通路的推测素材（游戏 Agent 提交、还没查证的方向性猜想）；规划器路径不填保持空串
    speculation: str = ""
    emotion: Emotion = Emotion.NEUTRAL
    intensity: float = Field(default=0.5, ge=0.0, le=1.0)


@dataclass(slots=True)
class ReplyRoundAttachment(ToolCallAttachment):
    """reply 调用的本回合发言要点（``ToolCallAttachment`` 的 streamer 域子类）。

    Planner（宿主代码）在每次 reply 调用前构造、随 ``ToolInvocation.attachment``
    传入 reply 工具；生命周期 = 单次调用，不经 LLM、模型不可伪造。
    与本文件 ``DecisionPlan`` 的分工：DecisionPlan 是 LLM 决策产物的契约形态，
    本类是宿主随调用单附带的材料，两者在 reply_tool ↔ Replier 边界汇合。
    字段沿用原槽位语义，全部带默认值 = "无本回合材料"。

    Attributes:
        thinking_callback: 本轮 replier 阶段的思考流回调（LLM 层形态 ``on_delta``）
        round_batch: 本轮弹幕批——回复器据此看到观众原话，回应弹幕时不会被
            当成"本批无弹幕"的主动发言
        game_chat: 本回合新到的游戏聊天原话——玩家在游戏里搭话促发的一轮弹幕批
            是空的，没有它回复器只能看到转述
        state_facts: 本回合状态跃迁事实块——回复器的客观事实底稿
        speech_history: 本回合开始前主播已说过的台词（旧→新，未截窗口）——回复器
            据此看见自己刚说过什么，聊天记录里看不到的那几句单列成"更早一点你说过的话"；
            与本回合批材料同源同生命周期。``None`` = 调用方未随单携带（裸调用，工具内
            兜底现读）；空列表 = 确认本回合前无台词（刚开播）
        game_people: 最近几分钟游戏里玩家找她的条目（谁在游戏公屏说了什么、谁冲她做了
            什么，旧→新）——回复器据此把话和举动归到对的人头上
        reply_to: 回应对象的玩家名——不在回弹幕、本回合只有一位玩家在游戏公屏开口时是他；
            空串 = 没有特定玩家
    """

    thinking_callback: Optional[Any] = None
    round_batch: List[Any] = field(default_factory=list)
    game_chat: List[str] = field(default_factory=list)
    state_facts: str = ""
    speech_history: Optional[List[str]] = None
    #: Planner 点名的那条旧事（回复器档写法，已去掉编号与原话）；空串 = 本轮没用旧事
    remembered: str = ""
    game_people: List[PlayerNote] = field(default_factory=list)
    reply_to: str = ""
    #: 本轮说话档位（"play" 边玩边说 / "talk" 杂谈唠嗑），由宿主按环节与游戏态势判定
    speech_mode: str = "play"
    #: 本轮观众弹幕 message_id → 熟悉度档位（"close" / "regular"），供回复器对老观众放轻松语气
    familiarity_by_message_id: Dict[str, str] = field(default_factory=dict)


def assistant_speech_lines(history: Optional[List[Any]]) -> List[str]:
    """历史里主播已说过的台词原文（旧→新）——回复器"她刚说过什么"的语料。

    历史里自己说过的话才是观众听过的内容。决策回合起点由 Planner 从本回合
    历史算一次，随 attachment 交 reply 工具（见 ``ReplyRoundAttachment.speech_history``）。
    canonical 行带的通道标注前缀在这里剥掉：这份语料与实时口头流水同在原始
    文本域，复读比对与"更早说过的话"去重都按原文比对。
    """
    lines: List[str] = []
    for turn in history or []:
        message = turn_to_message(turn)
        content = str(message.get("content") or "").strip()
        if message.get("role") == "assistant" and content:
            lines.append(strip_assistant_channel_prefix(content))
    return lines


__all__ = ["DecisionPlan", "ReplyRoundAttachment", "assistant_speech_lines"]
