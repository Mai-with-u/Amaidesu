"""观众/玩家身份解析的统一实现：遗忘名单判定与称呼归属在主播侧只有这一套口径。

两件事收在这里：

- 遗忘名单：一位外部 ID 是否在不记录名单里。判定的种类（``id_kind``）取值全部登记在
  ``ID_KINDS``，新增一种只改这一处；查不了名单时按"在名单里"处理——宁可少想起一位
  可能要求过遗忘的人，也不把他的话拿去查身份。
- 称呼归属：把一个称呼（观众昵称、玩家账号名、模型写的代号或真名）对齐到唯一的玩家。
  归一方式统一为去掉前后空格并忽略大小写（含全角西文折叠）；零命中或多个玩家同名的
  一律不认，避免把 A 的事记到 B 头上。
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Protocol, Tuple

from src.modules.logging import get_logger
from src.modules.storage.models.game_players import GamePlayer

__all__ = [
    "ID_KINDS",
    "attributable_names",
    "build_call_name_index",
    "build_player_name_index",
    "is_forgotten",
    "mentions_player_name",
    "name_key",
    "other_call_names",
    "resolve_player_ref",
    "unique_call_name_match",
]

logger = get_logger("streamer.identity")

# 外部 ID 种类全集：``account``（账号 ID）/ ``open``（开放平台 ID）。新增种类只登记这里。
ID_KINDS: Tuple[str, ...] = ("account", "open")

# 点名认人的长度口径：短于这个长度的名字不按点名认（单字名太容易撞上普通的字）；
# 至少这么长的名字按子串认，更短的要整词出现（"小鱼"不认"小鱼干"、"Bo"不认"Bob"）
MIN_MENTION_NAME_CHARS = 2
SUBSTRING_MENTION_NAME_CHARS = 3


class ForgetListChecker(Protocol):
    """能查遗忘名单的服务：与 ``PrivacyService.is_external_id_forgotten`` 同形。"""

    async def is_external_id_forgotten(self, *, id_kind: str, external_id: str) -> bool:
        """外部 ID 是否在不记录名单里。"""
        ...


async def is_forgotten(
    checker: Optional[ForgetListChecker],
    *,
    external_id: str,
    id_kind: Optional[str] = None,
) -> bool:
    """这位外部 ID 是否在不记录名单里（单一口径，所有调用点共用）。

    ``id_kind`` 已知时只查这一种；未知（调用点拿到的 ID 没带种类标记）时把 ``ID_KINDS``
    逐种查一遍，任一命中即在名单里。没有隐私服务、ID 为空或服务查不了名单时按不在名单里；
    查询中途出错时按在名单里处理并保守返回 True。
    """
    ext = (external_id or "").strip()
    if checker is None or not ext or not hasattr(checker, "is_external_id_forgotten"):
        return False
    kinds: Tuple[str, ...] = (id_kind,) if id_kind else ID_KINDS
    try:
        for kind in kinds:
            if await checker.is_external_id_forgotten(id_kind=kind, external_id=ext):
                return True
        return False
    except Exception as exc:
        logger.warning(f"查遗忘名单失败（{ext!r} 按在名单里处理）: {exc}", exc=exc)
        return True


def name_key(name: str) -> str:
    """称呼对齐键：去掉前后空格并转小写（含全角西文折叠），所有称呼归属共用。"""
    return str(name or "").strip().casefold()


def call_name_keys(player: GamePlayer) -> List[str]:
    """可以用来称呼这位玩家的键：账号名在前、常用称呼在后，各自归一后去重保序。"""
    keys: List[str] = []
    player_name = str(getattr(player, "name", "") or "").strip()
    if player_name:
        keys.append(name_key(player_name))
    effective_fn = getattr(player, "effective_aliases", None)
    aliases = list(effective_fn()) if callable(effective_fn) else []
    for alias in aliases:
        cleaned = str(alias or "").strip()
        if cleaned:
            key = name_key(cleaned)
            if key and key not in keys:
                keys.append(key)
    return keys


def build_call_name_index(players: Iterable[GamePlayer]) -> Dict[str, List[GamePlayer]]:
    """按称呼键建玩家索引：键（账号名或常用称呼的归一形态）→ 同键玩家列表。"""
    index: Dict[str, List[GamePlayer]] = {}
    for player in players:
        for key in call_name_keys(player):
            bucket = index.setdefault(key, [])
            if player not in bucket:
                bucket.append(player)
    return index


def unique_call_name_match(index: Mapping[str, List[GamePlayer]], name: str) -> Optional[GamePlayer]:
    """称呼唯一命中的玩家：同键只有一位时返回她，零命中或重名一律 None（避免张冠李戴）。"""
    matches = index.get(name_key(name), ())
    return matches[0] if len(matches) == 1 else None


def other_call_names(target_name: str, player: GamePlayer) -> List[str]:
    """唯一命中的玩家身上、可用于替代 ``target_name`` 的已登记称呼（账号名与常用称呼，保序去重）。"""
    target_key = name_key(target_name)
    candidates: List[str] = []
    player_name = str(getattr(player, "name", "") or "").strip()
    if player_name:
        candidates.append(player_name)
    effective_fn = getattr(player, "effective_aliases", None)
    if callable(effective_fn):
        candidates.extend(str(alias or "").strip() for alias in effective_fn())
    result: List[str] = []
    seen: set[str] = {target_key}
    for item in candidates:
        if not item:
            continue
        key = item.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def attributable_names(player: GamePlayer) -> List[str]:
    """按点名认人用的名字：现在的名字、运营维护的常用称呼与以前用过的名字，太短的不算。"""
    names = {player.name, *player.names, *player.effective_aliases()}
    return [name for name in names if len(name.strip()) >= MIN_MENTION_NAME_CHARS]


def mentions_player_name(content: str, name: str) -> bool:
    """她这句点没点这个名字（不分大小写）：三个字以上按子串认，两个字的前后不能紧挨着字母、数字、下划线或汉字。"""
    key = name.strip().lower()
    if not key:
        return False
    lowered = (content or "").lower()
    if len(key) >= SUBSTRING_MENTION_NAME_CHARS:
        return key in lowered
    return re.search(rf"(?<!\w){re.escape(key)}(?!\w)", lowered) is not None


def build_player_name_index(player_names: Mapping[int, str]) -> Dict[str, Tuple[int, ...]]:
    """构造玩家真名反查表（归一键 → 候选玩家主键元组），供按真名反查玩家主键用。"""
    grouped: Dict[str, List[int]] = {}
    for player_id, name in player_names.items():
        key = name_key(name)
        if not key:
            continue
        bucket = grouped.setdefault(key, [])
        pid = int(player_id)
        if pid not in bucket:
            bucket.append(pid)
    return {key: tuple(ids) for key, ids in grouped.items()}


def resolve_player_ref(
    raw_player: Any,
    *,
    player_code_prefix: str,
    codes: Mapping[str, int],
    names_by_lower: Mapping[str, Tuple[int, ...]],
    line_player_id: Optional[int],
) -> Optional[int]:
    """解析模型填写的"对谁"指向的玩家主键：优先匹配"玩家N"代号，未命中时按真名归一键反查。

    真名命中多位时，若她那句原文对应的玩家就在候选里则取那位，否则不认。
    """
    trimmed = str(raw_player or "").strip()
    if not trimmed:
        return None
    code_key = trimmed.replace(" ", "")
    if code_key.isdigit():
        code_key = f"{player_code_prefix}{code_key}"
    if code_key in codes:
        return codes[code_key]
    candidates = names_by_lower.get(name_key(trimmed), ())
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1 and line_player_id is not None and int(line_player_id) in candidates:
        return int(line_player_id)
    return None
