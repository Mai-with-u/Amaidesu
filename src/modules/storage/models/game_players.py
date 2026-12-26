"""游戏里的人域数据契约（game_players 及其互动、游戏公屏、观众关联的读写模型）

她在游戏里遇到的别的玩家按游戏给每个账号的 UUID 认：同一个 UUID 改了名仍是同一个人，同名不同 UUID
是两个人。只自动记和她发生过的互动，都是她亲身经历、直播画面里看得到的事；玩家说的关于他自己的事
要人批准才记。玩家记忆只给主播，不给游戏 Agent。

时间字段统一毫秒（Unix epoch 毫秒）。
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional, Sequence

from pydantic import BaseModel, ConfigDict, Field

from src.modules.types.game_save import OnlineMode

__all__ = [
    "GAME_CHAT_OTHER",
    "GAME_CHAT_PLAYER",
    "GAME_CHAT_STREAMER",
    "INTERACTION_GIFT",
    "INTERACTION_GREET",
    "INTERACTION_HELPED",
    "INTERACTION_KINDS",
    "INTERACTION_SPAR",
    "INTERACTION_TOGETHER",
    "MAX_PLAYER_ALIASES",
    "MAX_PLAYER_ALIAS_CHARS",
    "MAX_IDENTITY_NOTE_CHARS",
    "GameChatDirection",
    "GameChatLine",
    "GamePlayer",
    "PendingPlayerCandidate",
    "PendingPlayerInteraction",
    "PlayerCandidate",
    "PlayerInteraction",
    "PlayerSave",
    "PlayerStatement",
    "ViewerPlayerLink",
    "format_player_display",
    "normalize_identity_note",
    "normalize_player_aliases",
]

# 运营者维护的玩家常用称呼上限：限制条目数与单条长度，防止误粘贴长段文本污染提示词
MAX_PLAYER_ALIASES = 8
MAX_PLAYER_ALIAS_CHARS = 24
# 运营者维护的玩家身份注记上限：一句话说清账号背后是什么，超长截断防提示词污染
MAX_IDENTITY_NOTE_CHARS = 24


def normalize_identity_note(note: str) -> str:
    """清洗玩家身份注记：去首尾与多余空白，超长按上限截断；空串即未登记。"""
    cleaned = " ".join(str(note or "").split())
    return cleaned[:MAX_IDENTITY_NOTE_CHARS]


def normalize_player_aliases(aliases: Sequence[str], *, display_name: str = "") -> List[str]:
    """清洗玩家常用称呼列表：去首尾与多余空白、保序去重、忽略空串与与 ``display_name`` 完全相同的项。"""
    base = " ".join((display_name or "").split())
    result: List[str] = []
    seen: set[str] = set()
    for raw in aliases:
        cleaned = " ".join(str(raw or "").split())
        if not cleaned or (base and cleaned == base) or cleaned in seen:
            continue
        seen.add(cleaned)
        result.append(cleaned)
    return result


def format_player_display(name: str, aliases: Sequence[str] = ()) -> str:
    """统一格式化玩家显示名：无有效常用称呼返回现名，有则返回 ``Name（常叫：Alias1、Alias2）``。"""
    base = " ".join((name or "").split())
    if not base:
        return ""
    cleaned = normalize_player_aliases(aliases, display_name=base)
    if not cleaned:
        return base
    return f"{base}（常叫：{'、'.join(cleaned)}）"


# 和她的互动种类：打招呼（冲她蹲起挥手、游戏公屏点她名说话或她回应了他，按场合并计数）、送东西
# （朝她扔东西落在她身边）、切磋（谁赢、几局）、一起做的事（委派任务点名了这位玩家）、帮过忙
INTERACTION_GREET = "greet"
INTERACTION_GIFT = "gift"
INTERACTION_SPAR = "spar"
INTERACTION_TOGETHER = "together"
INTERACTION_HELPED = "helped"
INTERACTION_KINDS = (INTERACTION_GREET, INTERACTION_GIFT, INTERACTION_SPAR, INTERACTION_TOGETHER, INTERACTION_HELPED)

# 游戏公屏的方向：玩家说的（挂玩家）/ 她说的 / 认不出是谁说的（没有 UUID 或不在线的借名消息，
# 只占一行位置、不存原话：判断"她这句之前有没有别人插话"要知道有人说过话）
GAME_CHAT_PLAYER = "player"
GAME_CHAT_STREAMER = "streamer"
GAME_CHAT_OTHER = "other"
GameChatDirection = Literal["player", "streamer", "other"]


class PlayerSave(BaseModel):
    """见过这位玩家的一个存档。"""

    model_config = ConfigDict(extra="forbid")

    save_id: str = Field(..., description="存档编号（游戏报的世界编号）")
    save_name: str = Field(default="", description="存档给人看的名字")
    online_mode: OnlineMode = Field(
        default="unknown",
        description="这个存档的服务器验不验账号：off 时按名字认人，改名算新人，冒名认不出；unknown 没报",
    )


class GamePlayer(BaseModel):
    """``game_players`` 一行：一位按 UUID 认出的玩家。"""

    model_config = ConfigDict(extra="forbid")

    id: int = Field(..., description="玩家主键")
    game: str = Field(..., description="哪个游戏（minecraft）")
    uuid: str = Field(..., description="游戏给这个账号的 UUID")
    name: str = Field(..., description="最近一次见到时的名字")
    names: List[str] = Field(default_factory=list, description="见过的名字，按第一次见到的先后（含当前名字）")
    aliases: List[str] = Field(
        default_factory=list,
        description="运营者手动维护的纯游戏侧常用称呼（与观众对号表彻底无关）",
    )
    identity_note: str = Field(
        default="",
        description="运营者手动维护的身份注记（账号背后实际是什么，例如观众挂在游戏里跑的 AI）；空串即未登记",
    )
    saves: List[PlayerSave] = Field(default_factory=list, description="见过他的存档，按第一次见到的先后")
    first_session_id: Optional[int] = Field(default=None, description="第一次见到他的场次；场次被删时为空")
    first_seen_ms: int = Field(..., description="第一次见到的时刻")
    last_session_id: Optional[int] = Field(default=None, description="最近一次见到他的场次；场次被删时为空")
    last_seen_ms: int = Field(..., description="最近一次见到的时刻")
    forget_requested_at_ms: Optional[int] = Field(
        default=None, description="他在游戏公屏发'忘了我'的时刻；宽限期内不再记他、不推他的卡，None 即没发过"
    )

    def former_names(self) -> List[str]:
        """以前用过、和现在不同的名字（卡片写"以前叫某某"）。"""
        return [name for name in self.names if name != self.name]

    def effective_aliases(self) -> List[str]:
        """清洗后的有效常用称呼（去空白、去重、保序、忽略与当前名字完全相同的项）。"""
        return normalize_player_aliases(self.aliases, display_name=self.name)

    def display_label(self) -> str:
        """带常用称呼锚定的统一展示名：无别名返回现名，有则返回 ``Name（常叫：Alias1、Alias2）``。"""
        return format_player_display(self.name, self.aliases)


class PlayerInteraction(BaseModel):
    """``game_player_interactions`` 一行：和她的一次互动（打招呼一场合并成一行）。"""

    model_config = ConfigDict(extra="forbid")

    id: int = Field(..., description="互动主键")
    player_id: int = Field(..., description="哪位玩家")
    live_session_id: int = Field(..., description="哪一场")
    save_id: str = Field(default="", description="在哪个存档；不明为空")
    save_name: str = Field(default="", description="存档给人看的名字")
    kind: str = Field(..., description="greet / gift / spar / together / helped")
    fact: Dict[str, Any] = Field(default_factory=dict, description="结构化事实：次数、物品与数量、谁赢几局、任务标题")
    at_ms: int = Field(..., description="互动时刻（打招呼是这一场最近的一次）")


class GameChatLine(BaseModel):
    """``game_chat`` 一行：一条游戏公屏游戏聊天（私聊不落库）。"""

    model_config = ConfigDict(extra="forbid")

    id: int = Field(..., description="聊天主键")
    live_session_id: int = Field(..., description="哪一场")
    game: str = Field(..., description="哪个游戏")
    direction: GameChatDirection = Field(..., description="player 玩家说的 / streamer 她说的 / other 认不出是谁")
    player_id: Optional[int] = Field(default=None, description="玩家说的挂玩家；她说的、认不出的为空")
    content: str = Field(default="", description="原话；认不出是谁说的不存原话")
    save_id: str = Field(default="", description="在哪个存档；不明为空")
    save_name: str = Field(default="", description="存档给人看的名字")
    at_ms: int = Field(..., description="收到或发出的时刻")
    message_id: str = Field(default="", description="采集时发的消息号；她自己说的、旧行为空")


class PendingPlayerCandidate(BaseModel):
    """整理校验通过、等着写进待审区的一条玩家自述（批准前对她完全不可见）。

    挂在他那句游戏公屏和她的回应上：回应是她在游戏公屏打的那句（``reply_game_chat_id``）或播出的那句台词
    （``reply_live_chat_id``），两者恰有一个。
    """

    model_config = ConfigDict(extra="forbid")

    player_id: int = Field(..., description="说这件事的玩家")
    title: str = Field(..., description="标题（玩家代号已换成「他」；代码已截到上限）")
    player_chat_id: int = Field(..., description="他那句游戏公屏（game_chat 行）")
    player_quote: str = Field(..., description="他那句的逐字片段")
    reply_game_chat_id: Optional[int] = Field(default=None, description="她在游戏公屏回他的那句；回应是台词时为空")
    reply_live_chat_id: Optional[int] = Field(default=None, description="她播出的那句回应台词；回应在游戏公屏时为空")
    reply_quote: str = Field(..., description="她那句回应的逐字片段")


class PendingPlayerInteraction(BaseModel):
    """下播整理校验通过、等着写进互动表的一次"一起做的事"或"帮过忙"（有游戏公屏原话作依据才有）。"""

    model_config = ConfigDict(extra="forbid")

    player_id: int = Field(..., description="哪位玩家")
    kind: str = Field(..., description="together 一起做的事 / helped 帮过忙")
    fact: Dict[str, Any] = Field(default_factory=dict, description="结构化事实：做了什么、依据原话")
    save_id: str = Field(default="", description="在哪个存档；不明为空")
    save_name: str = Field(default="", description="存档给人看的名字")
    at_ms: int = Field(..., description="依据那句游戏公屏的时刻")


class PlayerCandidate(PendingPlayerCandidate):
    """``player_candidates`` 一行：待审、已批或已驳回的玩家自述。"""

    id: int = Field(..., description="候选主键")
    live_session_id: int = Field(..., description="列出它的场次")
    status: str = Field(..., description="pending 待审 / approved 已批 / rejected 已驳回")
    created_at_ms: int = Field(..., description="列出的时刻")
    decided_at_ms: Optional[int] = Field(default=None, description="批准或驳回的时刻")


class PlayerStatement(BaseModel):
    """批准过的一条玩家自述：玩家线索上"他跟你说过"那几条，带他说那句时所在的存档。"""

    model_config = ConfigDict(extra="forbid")

    id: int = Field(..., description="候选主键")
    title: str = Field(..., description="标题")
    game: str = Field(..., description="他那句游戏公屏所在的游戏")
    save_id: str = Field(default="", description="他说那句时所在的存档；不明为空")
    save_name: str = Field(default="", description="存档给人看的名字")
    decided_at_ms: int = Field(..., description="批准的时刻")


class ViewerPlayerLink(BaseModel):
    """``viewer_player_links`` 一行：运营者确认的观众与玩家对应（只用来连带删除，从不告诉她）。"""

    model_config = ConfigDict(extra="forbid")

    viewer_id: int = Field(..., description="直播间观众")
    player_id: int = Field(..., description="游戏玩家")
    confirmed_at_ms: int = Field(..., description="运营者确认的时刻")
