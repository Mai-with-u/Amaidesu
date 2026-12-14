"""线索推送各模块共享的数据类型与常量：一批的线索结果、发言人、单条线索、一批的判定材料与限频取数上限。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from src.modules.storage.models.memory import NewCueLogEntry
from src.modules.types.game_save import GameSave

from .passive import SOURCE_DANMAKU, SOURCE_PLAYER, ItemKey
from .render import render_archive_number, render_commitment_number

# 一批最多推几条线索、同一条线索每场最多推几次（只由她自己台词触发的必须来自两场以前且每场只推一次）
MAX_CARDS_PER_BATCH = 2
MAX_PUSHES_PER_CARD = 2
MAX_SELF_PUSHES_PER_CARD = 1
# 同一条线索两次推送的最小间隔
PUSH_COOLDOWN_MS = 10 * 60 * 1000
# 老观众在场一行的门槛：本场之前来过至少三场正式场
MIN_SESSIONS_FOR_PRESENCE = 3


@dataclass(frozen=True)
class MemoryCues:
    """一批的线索结果：拼好的参考段文本 + 本批出现的承诺与档案行编号（供点名校验）+ 老观众弹幕熟悉度映射。"""

    text: str = ""
    commitment_ids: Tuple[int, ...] = ()
    card_count: int = 0
    # 线索编号 → 对方称呼（对某位观众的承诺线索才有；回复器档要拿它说"答应过谁"）
    labels: Dict[int, str] = field(default_factory=dict)
    archive_ids: Tuple[int, ...] = ()
    # 本批由观众弹幕或玩家开口推上来的档案行：本场提过的旧事有人提到了，再点名不退回
    asked_archive_ids: Tuple[int, ...] = ()
    # 本批非遗忘观众弹幕 message_id → 熟悉度档位（"close" / "regular"；"none" 不写入）
    familiarity_by_message_id: Mapping[str, str] = field(default_factory=dict)


@dataclass
class _Sender:
    """本批发言人解析出的观众信息（解析不到观众时 viewer_id 为空）。"""

    external_id: str = ""
    id_kind: str = "account"
    user_name: str = ""
    content: str = ""
    message_id: str = ""
    message_type: str = ""
    platform: str = ""
    viewer_id: Optional[int] = None
    primary_viewer_id: Optional[int] = None
    cluster_viewer_ids: Tuple[int, ...] = ()
    forget_requested_at_ms: Optional[int] = None
    # 外部 ID 在不记录名单里：发过"忘了我"（建没建过档都算），或观众行已按要求删掉
    forget_listed: bool = False
    sessions_count: int = 0
    earlier_sessions: Optional[int] = None
    last_session_id: Optional[int] = None
    prev_seen_ms: Optional[int] = None
    familiarity_tier: str = "none"
    former_names: Tuple[str, ...] = ()
    message_ids: List[str] = field(default_factory=list)


def _forgetting(sender: _Sender) -> bool:
    """发过"忘了我"的观众：观众行上有待删标记，或外部 ID 在不记录名单里。"""
    return sender.forget_requested_at_ms is not None or sender.forget_listed


@dataclass
class _Card:
    """这一批推出去的一条线索：正文、条目、类别，以及写进线索推送记录的来源与分数。"""

    key: ItemKey
    text: str
    kind: str
    sources: Tuple[str, ...] = ()
    detail: Dict[str, Any] = field(default_factory=dict)
    self_triggered: bool = False


@dataclass
class _Round:
    """一批线索的判定材料与结果：用过的、记忆摘要里列着的条目，眼下的存档，推了哪些、没推哪些。"""

    used: Set[int]
    used_archive: Set[int]
    brief_commitments: Set[int]
    brief_archive: Set[int]
    saves: Mapping[str, GameSave]
    previous_session_id: Optional[int]
    recent_session_ids: Tuple[int, ...] = ()
    earliest_recent_ms: int = 0
    self_trigger_cutoff_ms: Optional[int] = None
    commitment_progress: Dict[int, str] = field(default_factory=dict)
    closed_commitments: Tuple[Any, ...] = ()
    closed_commitment_ids: Set[int] = field(default_factory=set)
    superseded_archive_ids: Set[int] = field(default_factory=set)
    cards: List[_Card] = field(default_factory=list)
    probes: List[NewCueLogEntry] = field(default_factory=list)
    carded_viewers: Set[int] = field(default_factory=set)
    skipped: List[str] = field(default_factory=list)
    max_cards: int = MAX_CARDS_PER_BATCH

    @property
    def full(self) -> bool:
        return len(self.cards) >= self.max_cards

    def ids(self, kind: str) -> Tuple[int, ...]:
        return tuple(int(card.key[1]) for card in self.cards if card.key[0] == kind)

    def asked_ids(self, kind: str) -> Tuple[int, ...]:
        """本批由观众弹幕或游戏玩家开口推上来的线索指向的条目：有人提到了，本场提过也可以再接。"""
        return tuple(
            int(card.key[1])
            for card in self.cards
            if card.key[0] == kind and {SOURCE_DANMAKU, SOURCE_PLAYER}.intersection(card.sources)
        )

    def commitment_ids(self) -> Tuple[int, ...]:
        """本批能点名的承诺编号：承诺线索的，加玩家线索尾写着的答应过他的事（线索上印着约#N，她点了要认）。"""
        ids = list(self.ids("commitment"))
        for card in self.cards:
            if card.kind == "player":
                ids.extend(int(item) for item in card.detail.get("commitment_ids", ()))
        return tuple(dict.fromkeys(ids))


def _label(key: ItemKey) -> str:
    """日志里认条目用的写法：约#7 / 档#41 / 事实#5 / 老观众#3 / 玩家#2 / 老梗「倒立洗头」。"""
    kind, value = key
    if kind == "commitment":
        return render_commitment_number(int(value))
    if kind == "archive":
        return render_archive_number(int(value))
    if kind == "social_fact":
        return f"事实#{int(value)}"
    if kind == "viewer_familiar":
        # 只记观众编号，不写昵称（日志与记忆线索记录同口径）
        return f"老观众#{int(value)}"
    if kind == "player":
        # 只记玩家编号，不写名字（日志与记忆线索记录同口径）
        return f"玩家#{int(value)}"
    if kind == "cross_channel":
        # 只记统一人物主键，不写跨端昵称与外部账号
        return f"跨端熟人#{int(value)}"
    return f"老梗「{value}」"
