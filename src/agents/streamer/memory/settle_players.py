"""下播整理里对游戏玩家的承诺：给模型看的玩家代号与游戏公屏段，以及"对谁"的代码核对。

她答应某位玩家的事，证据二选一，都必须是她自己说出去的：

- 她播出的那句台词，而且落库时记下了在回应哪位玩家（那一窗只有他一位在游戏里开过口）；
- 她在游戏公屏打出去的那句：点了他的名字（三个字以上的名字按子串认，两个字的要整词出现），或者在他
  上一句之后 3 句之内、60 秒之内、中间没有别人说话。

模型写的"对谁"必须按上面两条之一对上那位玩家，对不上的不登记、进未登记清单。和对观众的承诺
同一个口径：宁可漏登记、让运营者在整理报告里看见，也不把答应 A 的事记到 B 头上。提示词里玩家
只用本场代号（玩家1、玩家2），名字写在代号旁边，供模型对照她台词里的称呼。

同一段游戏公屏也是玩家自述候选的原料：她播出的台词在回应某位玩家时，他在那之前 3 分钟内说的最后一句
也给模型看，候选引他的原话要能在给模型看的那几行里找回来（``PlayerChat.player_line``）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

from src.modules.storage.models.game_players import (
    GAME_CHAT_PLAYER,
    GAME_CHAT_STREAMER,
    GameChatLine,
    GamePlayer,
)

__all__ = [
    "CHAT_NUMBER_PREFIX",
    "FOLLOW_MAX_GAP_MS",
    "FOLLOW_WINDOW",
    "PLAYER_CODE_PREFIX",
    "REPLY_LOOKBACK_MS",
    "PlayerChat",
    "build_player_chat",
    "chat_targets",
]

PLAYER_CODE_PREFIX = "玩家"
CHAT_NUMBER_PREFIX = "游戏公屏#"
# 她这句在他上一句之后几句之内（中间只能是她自己的话），才算接着他说
FOLLOW_WINDOW = 3
# 而且离他那句不超过这么久：隔久了多半已经换了话题，或者是在回别处的事
FOLLOW_MAX_GAP_MS = 60_000
# 她播出的台词在回应某位玩家时，往前找他说的最后一句最远找多久：再早多半是别的话题
REPLY_LOOKBACK_MS = 180_000
# 游戏公屏段至多给模型看多少行（她打的字连同前面几句）：刷屏的场次只留最后这些
MAX_CHAT_LINES = 120
# 短于这个长度的名字不按点名认：单字名太容易撞上普通的字
_MIN_NAME_CHARS = 2
# 至少这么长的名字按子串认；更短的（两个字）要整词出现，"小鱼"不认"小鱼干"、"Bo"不认"Bob"
_SUBSTRING_NAME_CHARS = 3


@dataclass(frozen=True)
class PlayerChat:
    """整理原料里和游戏玩家有关的部分：代号、给模型看的那一段、她在游戏公屏打的每一句能对上谁。"""

    # 玩家主键 → 本场代号（玩家1、玩家2，按在原料里先出现的先后）
    codes: Dict[int, str] = field(default_factory=dict)
    # 给模型看的段落；本场既没有回应玩家的台词、也没在游戏公屏打过字时为空串
    text: str = ""
    # 档案核对发言归属时还需要玩家主动说的话和她发言之后的答复。
    archive_text: str = ""
    # 游戏公屏编号 → 她打的那一行
    lines_by_number: Dict[int, GameChatLine] = field(default_factory=dict)
    # 她那一行（game_chat 主键）→ 代码认得出的对象玩家：点了名的、或者她紧接着回的那位
    targets: Dict[int, FrozenSet[int]] = field(default_factory=dict)
    # 给模型看了的玩家原话（按时间先后）：玩家自述候选引的他那句只能是这几行之一
    player_lines: Tuple[GameChatLine, ...] = ()

    def player_of(self, raw: Any) -> Optional[int]:
        """模型写的玩家代号换成玩家主键；"玩家1"、"1" 都认，认不出返回 None。"""
        text = str(raw or "").strip()
        if not text:
            return None
        if text.isdigit():
            text = f"{PLAYER_CODE_PREFIX}{text}"
        text = text.replace(" ", "")
        for player_id, code in self.codes.items():
            if code == text:
                return player_id
        return None

    def chat_line(self, raw: Any) -> Optional[GameChatLine]:
        """模型写的游戏公屏编号（"游戏公屏#3"、"#3"、3）换成她打的那一行；不是她打的、认不出的返回 None。"""
        if isinstance(raw, bool):
            return None
        if isinstance(raw, int):
            return self.lines_by_number.get(raw)
        text = str(raw or "").strip().replace(" ", "")
        for prefix in (CHAT_NUMBER_PREFIX, "#"):
            if text.startswith(prefix):
                text = text[len(prefix) :]
                break
        return self.lines_by_number.get(int(text)) if text.isdigit() else None

    def player_line(self, player_id: int, quote: str, *, before_ms: int) -> Optional[GameChatLine]:
        """他在 ``before_ms`` 之前说的、原文含这段引文的最后一句（压掉连续空白的写法也认）；找不到返回 None。

        只在给模型看了的那几行里找：模型没见过的话，不能算它引的。
        """
        text = (quote or "").strip()
        if not text:
            return None
        found: Optional[GameChatLine] = None
        for line in self.player_lines:
            if line.player_id != player_id or int(line.at_ms) > before_ms:
                continue
            raw = line.content or ""
            if text in raw or text in " ".join(raw.split()):
                found = line
        return found


def _names_of(player: GamePlayer) -> List[str]:
    """按点名认人用的名字：现在的名字、运营维护的常用称呼与以前用过的名字，太短的不算。"""
    names = {player.name, *player.names, *player.effective_aliases()}
    return [name for name in names if len(name.strip()) >= _MIN_NAME_CHARS]


def _mentions(content: str, name: str) -> bool:
    """她这句（已转小写）点没点这个名字：三个字以上按子串认，两个字的前后不能紧挨着字母、数字、下划线或汉字。"""
    key = name.strip().lower()
    if len(key) >= _SUBSTRING_NAME_CHARS:
        return key in content
    return re.search(rf"(?<!\w){re.escape(key)}(?!\w)", content) is not None


def chat_targets(lines: Sequence[GameChatLine], players: Mapping[int, GamePlayer]) -> Dict[int, FrozenSet[int]]:
    """她在游戏公屏打的每一句能算作对谁说的：点了名的玩家，加上她紧接着回的那位。

    点名：他现在或以前的名字出现在她这句里（不分大小写；两个字的名字要整词出现）。紧接着：从她这句
    往前数，3 句之内遇到的第一句别人的话是他说的、离她这句不超过 60 秒，中间只有她自己的话；先遇到
    认不出是谁的一句就不算接着谁。
    """
    targets: Dict[int, FrozenSet[int]] = {}
    for index, line in enumerate(lines):
        if line.direction != GAME_CHAT_STREAMER:
            continue
        content = (line.content or "").lower()
        found: Set[int] = {
            player_id
            for player_id, player in players.items()
            if any(_mentions(content, name) for name in _names_of(player))
        }
        # 往前找她这句接着的是谁：跳过她自己的话，碰到第一句别人的话就停
        for back in range(index - 1, max(-1, index - FOLLOW_WINDOW - 1), -1):
            previous = lines[back]
            if previous.direction == GAME_CHAT_STREAMER:
                continue
            # 他那句离她这句超过 60 秒：多半已经换了话题，不算接着他说
            if (
                previous.direction == GAME_CHAT_PLAYER
                and previous.player_id is not None
                and int(line.at_ms) - int(previous.at_ms) <= FOLLOW_MAX_GAP_MS
            ):
                found.add(int(previous.player_id))
            break
        targets[int(line.id)] = frozenset(found)
    return targets


def _shown_indices(lines: Sequence[GameChatLine], speech_replies: Sequence[Tuple[int, int]] = ()) -> List[int]:
    """给模型看哪几行：她打的每一句，连同它前面 3 句（判断她在回谁要看得到）；超出上限只留最后的。

    她播出的台词在回应某位玩家（``speech_replies`` 是"玩家主键, 台词时刻"）时，他在那之前 3 分钟内说的
    最后一句也给模型看：她在直播里接住的那句话，判断他说了什么关于自己的事要看得到原话。
    """
    shown: Set[int] = set()
    for index, line in enumerate(lines):
        if line.direction == GAME_CHAT_STREAMER:
            shown.update(range(max(0, index - FOLLOW_WINDOW), index + 1))
    for player_id, at_ms in speech_replies:
        # 从后往前找他在这句台词之前说的最后一句，隔太久的不算她在接这句
        for index in range(len(lines) - 1, -1, -1):
            line = lines[index]
            if line.direction != GAME_CHAT_PLAYER or line.player_id != player_id or int(line.at_ms) > at_ms:
                continue
            if at_ms - int(line.at_ms) <= REPLY_LOOKBACK_MS:
                shown.add(index)
            break
    return sorted(shown)[-MAX_CHAT_LINES:]


def build_player_chat(
    *,
    speech_player_ids: Sequence[int],
    lines: Sequence[GameChatLine],
    players: Mapping[int, GamePlayer],
    clock_text: Callable[[int], str],
    speech_replies: Sequence[Tuple[int, int]] = (),
) -> PlayerChat:
    """拼出整理原料里和玩家有关的那一段。

    ``speech_player_ids`` 是她台词里回应过的玩家（按台词先后），``lines`` 是本场全部游戏公屏
    （按时间先后，含认不出是谁的占位行），``players`` 是这些玩家的当前记录。代号先给台词里回应
    过的、再给游戏公屏上出现的；玩家记录读不到（已被删）的不给代号，他的话按认不出是谁处理。
    ``speech_replies`` 是回应玩家的那几句台词（玩家主键与台词时刻），他被接住的那句游戏公屏一并给模型看。
    """
    codes: Dict[int, str] = {}
    archive_codes: Dict[int, str] = {}

    def code_of(player_id: Optional[int]) -> Optional[str]:
        if player_id is None or int(player_id) not in players:
            return None
        return codes.setdefault(int(player_id), f"{PLAYER_CODE_PREFIX}{len(codes) + 1}")

    def dialog_label_of(player_id: Optional[int]) -> Optional[str]:
        # 档案对话沿用台词与承诺已给出的代号；没上过那边的玩家单独编号，不污染台词与承诺的代号表
        if player_id is None or int(player_id) not in players:
            return None
        key = int(player_id)
        if key in codes:
            return codes[key]
        return archive_codes.setdefault(key, f"{PLAYER_CODE_PREFIX}{len(codes) + len(archive_codes) + 1}")

    for player_id in speech_player_ids:
        code_of(player_id)
    shown = _shown_indices(lines, speech_replies)
    for index in shown:
        if lines[index].direction == GAME_CHAT_PLAYER:
            code_of(lines[index].player_id)
    # 档案另取连续对话，玩家最后的答复也能保留；摘录标签单独编号，不改台词与承诺的代号
    dialog = []
    for line in lines[-MAX_CHAT_LINES:]:
        content = " ".join((line.content or "").split())
        if not content or line.direction not in (GAME_CHAT_PLAYER, GAME_CHAT_STREAMER):
            continue
        speaker = "她" if line.direction == GAME_CHAT_STREAMER else dialog_label_of(line.player_id)
        if speaker:
            dialog.append(f"{clock_text(int(line.at_ms))} {speaker}：{content}")
    if not codes and not shown and not dialog:
        return PlayerChat()

    rendered: List[str] = []
    numbered: Dict[int, GameChatLine] = {}
    quoted: List[GameChatLine] = []
    for index in shown:
        line = lines[index]
        clock = clock_text(int(line.at_ms))
        content = " ".join((line.content or "").split())
        code = code_of(line.player_id) if line.direction == GAME_CHAT_PLAYER else None
        if line.direction == GAME_CHAT_STREAMER:
            number = len(numbered) + 1
            numbered[number] = line
            rendered.append(f"{CHAT_NUMBER_PREFIX}{number} {clock} 你：{content}")
        elif code is not None:
            rendered.append(f"    {clock} {code}：{content}")
            quoted.append(line)
        else:
            rendered.append(f"    {clock} （认不出是谁的一句）")

    def roster_of(register: Dict[int, str]) -> List[str]:
        rows: List[str] = []
        for player_id, code in register.items():
            player = players[player_id]
            aliases = player.effective_aliases()
            former = player.former_names()
            # 下播整理玩家清单同源标注常用称呼，让模型把口头简称准确对齐到对应玩家代号
            notes: List[str] = []
            if aliases:
                notes.append(f"常叫：{'、'.join(aliases)}")
            if former:
                notes.append(f"以前叫 {'、'.join(former[-2:])}")
            rows.append(f"{code} = {player.name}" + (f"（{'；'.join(notes)}）" if notes else ""))
        return rows

    parts = ["【游戏里的玩家】\n" + "；".join(roster_of(codes))]
    if rendered:
        parts.append("【你在游戏公屏打出去的字（前面附着玩家说的话）】\n" + "\n".join(rendered))
    known = {player_id: players[player_id] for player_id in codes}
    # 台词与承诺材料维持原契约：她没接话就没有这一段，即便档案对话摘录有内容
    text = "" if not codes and not shown else "\n\n".join(parts)
    archive_roster = roster_of(codes) + roster_of(archive_codes)
    return PlayerChat(
        codes=codes,
        text=text,
        archive_text=(
            "【游戏里的玩家】\n" + "；".join(archive_roster) + "\n【游戏公屏原话】\n" + "\n".join(dialog)
            if dialog
            else ""
        ),
        lines_by_number=numbered,
        targets=chat_targets(lines, known),
        player_lines=tuple(quoted),
    )
