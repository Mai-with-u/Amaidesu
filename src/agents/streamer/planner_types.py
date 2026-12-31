"""Planner 拆分模块的共享数据类与小常量：决策回合收场值对象、轮次上下文与 LLM profile 绑定。

Planner 本体（planner.py）与其拆出的参考装配、提示词区块、回复调用等模块都要在运行期
使用这些名字，集中在此叶子模块以保持依赖单向（各模块只 import 这里，互不 import）。
planner.py 原样再导出，既有 ``from ...planner import RoundOutcome`` 等用法不受影响。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from src.agents.streamer.timeline import PlayerNote

#: Planner 绑定的 LLM profile（代码显式声明，配置不承载绑定，无静默兜底）。
PLANNER_PROFILE: str = "planner"


@dataclass(frozen=True)
class RoundOutcome:
    """一个决策回合的完整收场（:meth:`Planner.plan` 产物，Agent 内部值对象）。

    ``replied=True`` 时 speech/emotion/target/reply_payload 等字段承载 reply 工具
    的产出；``replied=False`` 时以 ``silent_reason`` 说明未说话原因
    （natural=自然终止 / max_steps=超步 / llm_error 等），``error`` 携带降级
    细节（无异常为 None）。决策执行器据字段直取组装 result 视图与
    planner.decision 事件——决策事实的键名在此单点定义，不再以 dict 键手抄。
    """

    replied: bool = False
    speech: Optional[str] = None
    emotion: Optional[str] = None
    emotion_intensity: float = 0.5
    target: Optional[str] = None
    reply_to: Optional[str] = None
    topic_summary: str = ""
    reply_guidance: str = ""
    # 话题短名（3–8 字）：已聊话题清单按它聚合，同一话题合并成一行
    topic_tag: str = ""
    silent_reason: Optional[str] = None
    steps: int = 0
    tool_trace: List[str] = field(default_factory=list)
    error: Optional[str] = None
    raw_content: str = ""
    llm_request_id: Optional[str] = None
    reply_payload: Optional[Dict[str, Any]] = None
    reply_duration_ms: int = 0
    reply_failures: int = 0
    # 本回合因点名本场已提过的旧事被退回的次数（每回合至多一次）：复盘看得出这一窗为什么换了话题或没开口
    memory_repeat_bounces: int = 0
    # 本轮点名的旧事编号（写法如 约#7、档#41；随 streamer.speech 落库，供"用上即停"与复盘核对）
    memory_refs: List[str] = field(default_factory=list)
    # 这句在回应游戏里的哪位玩家，(游戏, UUID)：落库时记成在回应他，口径见 Planner._reply_player_identity；
    # 记不下时两个空串
    reply_player: Tuple[str, str] = ("", "")
    # 出声前最后一次与嘴核对的时刻（Unix 毫秒，0 表示未核对）：执行器在等播放槽位后只补查这一刻之后的新嘴话
    mouth_checked_ms: int = 0
    # 杂谈档话头推进：模型在 streamer_reply 声明本轮已把当前提纲要点/话题卡聊透收尾
    beat_done: bool = False
    # 杂谈档选用哪张话题卡开话头（整数编号；未选用为 None）
    use_card_id: Optional[int] = None


@dataclass
class RoundContext:
    """一个决策回合的轮次上下文：plan() 开窗时装配一次，随取料、渲染与工具执行的调用链显式传递。

    窗内的工具回执会改写其中的字段（游戏公屏已发出、台词被退回的标记等），这些改动
    全部落在这一份对象里，不再散成实例字段靠读写顺序隐式约定；窗结束即弃，
    下一窗重新装配，字段之间没有跨窗残留。
    """

    # 本回合说话档位（"play" / "talk"），开窗按环节与游戏态势刷新
    speech_mode: str = "play"
    # 本轮新写入的游戏事件素材：状态跃迁事实块与回复器交接各用一份
    facts_text: str = ""
    game_events: List[str] = field(default_factory=list)
    # 本回合游戏公屏只来自一位核对过的玩家时是 (游戏, UUID)：这一窗说的话落库时记成在回应他
    reply_player: Tuple[str, str] = ("", "")
    # 本回合的弹幕（编号, 原文）：她这句的回应目标对得上其中一条时，这句在回那条弹幕，不记成在回应玩家
    danmaku: Tuple[Tuple[str, str], ...] = ()
    # 本回合批次是否含付费事件（礼物/醒目留言/上舰）：付费礼物常无 message_id，含付费事件时直接判回观众、禁绑游戏玩家
    has_paid_event: bool = False
    # 本回合付过费的观众身份键集合：这些观众的弹幕行加「（付费观众）」标注，
    # 她据此权衡"谁的要求优先满足"（事实基础，见 paid_viewers 模块）
    paid_identities: Set[str] = field(default_factory=set)
    # 本回合交来的历史：回应目标是更早一窗的观众弹幕时，在这里查得到
    history: List[Any] = field(default_factory=list)
    # 本批的现行游戏社交事实（每批从库现读，参考段【游戏社交事实】渲染用）
    social_facts: List[Any] = field(default_factory=list)
    # 社交事实的场次定位：(本场场次主键, 最近两场已完结正式场主键 新→旧)；行尾标"隔几场记的"用，
    # 场次信息缺席时（本场未开 / 读失败）行尾退回纯时长写法
    social_facts_session: Tuple[Optional[int], Tuple[int, ...]] = (None, ())
    # 本回合由观众弹幕或玩家开口推上来的档案行（记忆线索来源里有人提到）
    asked_archive_ids: Set[int] = field(default_factory=set)
    # 本回合是否已因点名提过的旧事退回过一次：每回合只退一次，第二次照常说（点名留着，照样记成提过）
    memory_bounced: bool = False
    # 本回合游戏公屏回话追踪：是否已真实业务成功发送游戏公屏文字、是否已因漏发游戏公屏回字退回过一次口播
    game_chat_sent: bool = False
    directed_chat_players: Set[str] = field(default_factory=set)
    game_chat_bounced: bool = False
    # 本轮可用工具名集合及已按回应对象结算过游戏公屏已回的玩家名单
    tool_names: Optional[Set[str]] = None
    answered_chat_players: Set[str] = field(default_factory=set)
    # 本回合开窗时刻（毫秒）与是否已因嘴带来的新事实推翻退回过一次（每回合最多退一次重想）
    started_ms: int = 0
    mouth_bounced: bool = False
    # 本回合非遗忘老观众弹幕 message_id → 熟悉度档位，随 reply 调用单交回复器
    familiarity_by_msg_id: Dict[str, str] = field(default_factory=dict)
    # 本回合在游戏里开口或冲她做动作的玩家：线索推送据此推玩家线索
    game_players: Tuple[Tuple[str, str], ...] = ()
    # 玩家找她的条目：本回合新到的（定回应对象；回复器拿的是 _recent_player_notes 里最近几分钟的）
    player_notes: Tuple[PlayerNote, ...] = ()
    # 本回合合法的点名编号：记忆摘要里标着编号的加本批线索里的
    memory_ids: Set[int] = field(default_factory=set)
    archive_ids: Set[int] = field(default_factory=set)
    # 动态主从运行态：当前是否处于游戏自主主控态、主控游戏注册名、以及本轮是否为低频冷场兜底轮
    in_game_lead: bool = False
    lead_agent: str = ""
    game_lead_idle_fallback: bool = False
    # 本回合话题匣是否有可用卡片（为 False 时从工具列表动态隐藏 talk_draw_cards，避免反复空抽）
    has_talk_cards: bool = True
    # 本轮是否为收播道别轮（道别轮隐藏 rundown_control，配合执行层只读闸杜绝播后改单）
    signoff_window: bool = False
