"""明确送礼的回应义务：识别朝她扔来的物品、合并同一位玩家的短时多件、到期提醒并验证回应。

Mod 的肢体动作原话里，只有明确写"朝你扔了某物"的分句才算送礼；普通掉落、拿在手里比划
不算。游戏 Agent 收到这类事件后，必须留下一次语义明确的感谢或确认（游戏公屏、主控态
口播要点，或点头/挥手这类明确示意的动作）；只原地跳等普通动作不算致谢。未得到回应时
保留义务并在安全时机重提，设次数和有效期上限，避免无限打扰；同一玩家短时间内多次
扔东西合并成一件礼物，不每件都新开一轮模型调用。
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Callable, Dict, List, Optional

__all__ = [
    "DEFAULT_GIFT_TTL_MS",
    "GiftLedger",
    "GiftObligation",
    "gift_notice",
]

DEFAULT_GIFT_TTL_MS = 120_000
_MAX_REMINDERS = 2
_REMINDER_MIN_INTERVAL_MS = 15_000
_THANKS_WORDS = ("谢", "感谢", "多谢")
_ACCEPT_WORDS = ("收到", "收下", "收好", "喜欢", "拿着", "客气", "有心", "破费", "礼物")
_GENERIC_CHARS = frozenset("朝我扔了给送个件物品白色绿色红色的和及与、，；。 ")


def _cjk_windows(text: str, *, width: int = 2) -> List[str]:
    runs = re.findall(r"[\u4e00-\u9fff]+", text or "")
    tokens: List[str] = []
    for run in runs:
        for idx in range(max(0, len(run) - width + 1)):
            token = run[idx : idx + width]
            if token and any(ch not in _GENERIC_CHARS for ch in token):
                tokens.append(token)
    return tokens


@dataclass
class GiftObligation:
    """一位玩家的一份待确认礼物。"""

    key: str
    player_uuid: str
    player_name: str
    summary: str
    first_at_ms: int
    last_at_ms: int
    expires_at_ms: int
    reminders_sent: int = 0
    prompted: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "player_uuid": self.player_uuid,
            "player_name": self.player_name,
            "summary": self.summary,
            "first_at_ms": self.first_at_ms,
            "last_at_ms": self.last_at_ms,
            "expires_at_ms": self.expires_at_ms,
            "reminders_sent": self.reminders_sent,
        }


class GiftLedger:
    """待回应礼物记录表：非线程安全，只在 Agent 事件循环里使用。"""

    def __init__(self, *, clock: Callable[[], int], ttl_ms: int = DEFAULT_GIFT_TTL_MS) -> None:
        self._clock = clock
        self._ttl_ms = max(1_000, int(ttl_ms))
        self._entries: Dict[str, GiftObligation] = {}
        self._last_reminder_at_ms: Optional[int] = None

    def _now(self) -> int:
        return int(self._clock())

    def _expire(self, now: Optional[int] = None) -> None:
        current = self._now() if now is None else int(now)
        for key, entry in list(self._entries.items()):
            if current >= entry.expires_at_ms:
                self._entries.pop(key, None)

    def observe(self, *, player_uuid: str, player_name: str, fact: str) -> tuple[GiftObligation, bool]:
        """登记一条明确送礼事件；同一位玩家在合并窗口内或尚有未确认礼物时合并。返回 (义务, 是否新建)。"""
        now = self._now()
        self._expire(now)
        key = (player_uuid or player_name or "unknown").strip()
        existing = self._entries.get(key)
        if existing is not None:
            if fact and fact not in existing.summary:
                existing.summary = f"{existing.summary}；{fact}"
            existing.last_at_ms = now
            # 新礼物并入同一义务，但保留首次到期与已经用掉的重提次数，避免持续投喂无限续命
            return existing, False
        entry = GiftObligation(
            key=key,
            player_uuid=player_uuid,
            player_name=player_name,
            summary=fact or "向你扔来了东西",
            first_at_ms=now,
            last_at_ms=now,
            expires_at_ms=now + self._ttl_ms,
        )
        self._entries[key] = entry
        return entry, True

    def pending(self) -> List[GiftObligation]:
        self._expire()
        return list(self._entries.values())

    def has_pending(self) -> bool:
        return bool(self.pending())

    def acknowledge(self, text: str) -> List[GiftObligation]:
        """工具回执里的文字是否对某份礼物给出了语义明确的感谢/确认；命中的义务结清并返回。"""
        content = (text or "").strip()
        if not content:
            return []
        self._expire()
        cleared: List[GiftObligation] = []
        thanks = any(word in content for word in _THANKS_WORDS)
        accept = any(word in content for word in _ACCEPT_WORDS)
        if not thanks and not accept:
            return []
        multiple = len(self._entries) > 1
        for key, entry in list(self._entries.items()):
            name_hit = bool(entry.player_name and entry.player_name in content)
            item_tokens = [token for token in _cjk_windows(entry.summary) if token not in _GENERIC_CHARS]
            item_hit = any(token in content for token in item_tokens)
            gift_ref = "礼物" in content or any(word in content for word in ("送你", "送我", "送给"))
            if multiple:
                matched = name_hit and (thanks or accept)
            else:
                # 单份时纯“谢谢”即可；只出现“收到/拿着/喜欢”等宽泛词时必须同时指向这位玩家、物品或礼物
                matched = thanks or (accept and (name_hit or item_hit or gift_ref))
            if matched:
                cleared.append(entry)
                self._entries.pop(key, None)
        return cleared

    def mark_prompted(self) -> None:
        """礼物提醒已真正排给模型后标记，只有提示过的义务才接受动作示意结清。"""
        for entry in self._entries.values():
            entry.prompted = True

    def acknowledge_gesture(self, player_name: str = "") -> List[GiftObligation]:
        """朝赠礼者做的点头/挥手且动作确认完成时，只结清该玩家已提示过的礼物义务。"""
        self._expire()
        target = (player_name or "").strip()
        if not target:
            return []
        cleared: List[GiftObligation] = []
        for key, entry in list(self._entries.items()):
            if not entry.prompted:
                continue
            if entry.player_name.casefold() != target.casefold():
                continue
            cleared.append(entry)
            self._entries.pop(key, None)
        return cleared

    def retry_reminder(self) -> Optional[str]:
        """给安全时机重提待回应提醒；跳过次数用尽的条目，并限制重提最小间隔。"""
        self._expire()
        if not self._entries:
            return None
        now = self._now()
        if self._last_reminder_at_ms is not None and now - self._last_reminder_at_ms < _REMINDER_MIN_INTERVAL_MS:
            return None
        for key, entry in list(self._entries.items()):
            if entry.reminders_sent >= _MAX_REMINDERS:
                self._entries.pop(key, None)
                continue
            entry.reminders_sent += 1
            self._last_reminder_at_ms = now
            return gift_notice(entry, reminder=True)
        return None

    def clear(self) -> None:
        self._entries.clear()
        self._last_reminder_at_ms = None


def gift_notice(entry: GiftObligation, *, reminder: bool = False) -> str:
    """给游戏 Agent 的送礼义务提示：初始提示说明对方明确送的，重提只要求补上语义回应。"""
    who = entry.player_name or "有人"
    if reminder:
        return (
            f"[互动·送礼待回应] 刚才 {who} 明确扔给你的东西还没有得到语义明确的回应（只回普通动作不算）。"
            "请现在在游戏公屏道谢，或结合当前局面把感谢/收到说给观众听；不用停下手上的事，也不要重复感谢同一份礼物。"
        )
    return (
        f"[互动·明确送礼] {who} {entry.summary}。这是对方明确送给你的东西，不是普通掉落或只拿着展示。"
        "本轮请给出一次对方能收到或观众能听到的语义回应：在游戏公屏道谢，或用 framework_commentary "
        "把感谢/收到自然说出来，也可以明确点头/挥手示意；只回原地跳这类普通动作不算致谢。"
        "同时过来的玩家动作按普通互动处理；手上的活不用为此停下。"
    )
