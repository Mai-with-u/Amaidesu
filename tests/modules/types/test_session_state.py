"""场次状态单点判定：八档状态表驱动 + needs_attention 解析 + 判定顺序边界。"""

from __future__ import annotations

from typing import Optional

import pytest

from src.modules.types.session_state import (
    MAX_SETTLE_ATTEMPTS,
    NEEDS_ATTENTION_STATES,
    SESSION_STATES,
    derive_session_state,
    parse_session_state_filter,
)


def _derive(
    *,
    kind: str = "live",
    ended_at_ms: Optional[int] = 100_000,
    is_active: bool = False,
    reviewed_at_ms: Optional[int] = None,
    settled_at_ms: Optional[int] = None,
    settle_attempts: int = 0,
) -> str:
    return derive_session_state(
        kind=kind,  # type: ignore[arg-type]
        ended_at_ms=ended_at_ms,
        is_active=is_active,
        reviewed_at_ms=reviewed_at_ms,
        settled_at_ms=settled_at_ms,
        settle_attempts=settle_attempts,
    )


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"is_active": True, "ended_at_ms": None}, "active"),
        ({"is_active": False, "ended_at_ms": None}, "residual"),
        ({"reviewed_at_ms": 200_000, "settled_at_ms": 150_000}, "reviewed"),
        ({"kind": "rehearsal", "settled_at_ms": None, "settle_attempts": 3}, "rehearsal"),
        ({"settled_at_ms": None, "settle_attempts": 1}, "settling"),
        ({"settled_at_ms": None, "settle_attempts": MAX_SETTLE_ATTEMPTS - 1}, "settling"),
        ({"settled_at_ms": None, "settle_attempts": MAX_SETTLE_ATTEMPTS}, "retries_exhausted"),
        ({"settled_at_ms": None, "settle_attempts": MAX_SETTLE_ATTEMPTS + 1}, "retries_exhausted"),
        ({"settled_at_ms": 150_000}, "settled"),
        ({"settled_at_ms": 100_000}, "migration_marked"),  # settled == ended：升级期标记，从未真正整理
    ],
)
def test_derive_session_state(kwargs: dict, expected: str) -> None:
    """八档状态各至少一例；含 attempts 恰等于上限、settled==ended、彩排不整理等边界。"""
    assert _derive(**kwargs) == expected


def test_reviewed_wins_over_rehearsal() -> None:
    """判定顺序：已审的彩排场仍算 reviewed（先判已审、再判彩排）。"""
    assert _derive(kind="rehearsal", reviewed_at_ms=200_000, settled_at_ms=150_000) == "reviewed"


def test_state_filter_parse() -> None:
    """state 参数解析：单状态、needs_attention 展开、空不过滤、未知报错。"""
    assert parse_session_state_filter(None) is None
    assert parse_session_state_filter("") is None
    assert parse_session_state_filter("settled") == {"settled"}
    assert parse_session_state_filter("needs_attention") == set(NEEDS_ATTENTION_STATES)
    assert set(SESSION_STATES) >= set(NEEDS_ATTENTION_STATES)
    with pytest.raises(ValueError):
        parse_session_state_filter("nope")
