"""线索推送的限流频率门：一条线索本场用过没有、推了几次、隔了多久，用上即停。"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from .commitment_ttl import is_commitment_dormant
from .cue_types import MAX_PUSHES_PER_CARD, PUSH_COOLDOWN_MS, _Card, _Round, _label
from .passive import ItemKey, RulePool


class CueGates:
    """线索推送的推不推判定：用上即停、每场限次、推送间隔与自触发门槛；推送计数活在本场。"""

    def __init__(self, *, clock: Callable[[], int], pool: RulePool) -> None:
        self._clock = clock
        self._pool = pool
        # 条目 → 本场推送时刻列表
        self._push_at: Dict[ItemKey, List[int]] = {}

    def reset(self) -> None:
        self._push_at.clear()

    def _blocked(self, key: ItemKey, state: _Round, *, limit: int = MAX_PUSHES_PER_CARD) -> Optional[str]:
        """用上即停加限频：本场已用过、本批已推、推满或没到间隔都不推；返回原因，能推返回 None。"""
        kind, value = key
        if (kind == "commitment" and int(value) in state.used) or (
            kind == "archive" and int(value) in state.used_archive
        ):
            return "本场用过"
        if any(card.key == key for card in state.cards):
            return "本批已推"
        pushes = self._push_at.get(key, [])
        if len(pushes) >= limit:
            return "推满"
        if pushes and int(self._clock()) - pushes[-1] < PUSH_COOLDOWN_MS:
            return "冷却"
        return None

    def _passive_blocked(self, key: ItemKey, state: _Round, *, limit: int = MAX_PUSHES_PER_CARD) -> Optional[str]:
        """被动想起另加两条：记忆摘要里已经列着的不推；这一批已经凑满上限的不推。"""
        kind, value = key
        if (kind == "commitment" and int(value) in state.brief_commitments) or (
            kind == "archive" and int(value) in state.brief_archive
        ):
            return "已在记忆摘要"
        reason = self._blocked(key, state, limit=limit)
        if reason is None and state.full:
            return "每批上限"
        return reason

    @staticmethod
    def _dormant_commitment(commitment: Any, state: _Round) -> bool:
        """承诺已转成"搁了很久"时线索侧不再推送（只留回忆工具可查）。"""
        return is_commitment_dormant(
            commitment,
            recent_session_ids=state.recent_session_ids,
            earliest_recent_ms=state.earliest_recent_ms,
        )

    def _self_trigger_age_blocked(self, line_id: int, *, sid: int, state: _Round) -> Optional[str]:
        """只由她自己台词命中的规则一路线索，必须来自两场以前（排掉本场及最近两个完结正式场内的行）。"""
        line = self._pool.archive_line(line_id)
        if line is None:
            return None
        line_sid = int(line.live_session_id)
        if line_sid == sid:
            return "近两场内"
        if state.self_trigger_cutoff_ms is None:
            return None
        if state.self_trigger_cutoff_ms <= 0:
            return "近两场内"
        if line_sid in state.recent_session_ids[:2]:
            return "近两场内"
        started_ms = self._pool.session_started_at_ms(line_sid)
        if started_ms is not None and started_ms >= state.self_trigger_cutoff_ms:
            return "近两场内"
        return None

    @staticmethod
    def _skip(key: ItemKey, state: _Round, reason: Optional[str]) -> bool:
        """有原因就记下没推，返回 True。"""
        if reason is None:
            return False
        state.skipped.append(f"{_label(key)}（{reason}）")
        return True

    def _push(self, state: _Round, card: _Card) -> None:
        state.cards.append(card)
        self._push_at.setdefault(card.key, []).append(int(self._clock()))
