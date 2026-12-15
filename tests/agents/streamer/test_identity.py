"""身份解析统一口径的测试：遗忘名单判定与称呼归属的唯一实现（identity 模块）。

线索推送与轻量进房欢迎两处遗忘名单检查、进房熟人匹配、下播整理的点名认人与
玩家主键反查，全部共用这里的函数；这里守住它们各自的口径行为。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Tuple

from src.agents.streamer.identity import (
    ID_KINDS,
    attributable_names,
    build_call_name_index,
    build_player_name_index,
    is_forgotten,
    mentions_player_name,
    name_key,
    other_call_names,
    resolve_player_ref,
    unique_call_name_match,
)


class _FakeChecker:
    """能查遗忘名单的替身：记录每次查询的种类，按预置名单命中。"""

    def __init__(self, forgotten: set[Tuple[str, str]], *, fail: bool = False) -> None:
        self.forgotten = forgotten
        self.fail = fail
        self.queries: List[Tuple[str, str]] = []

    async def is_external_id_forgotten(self, *, id_kind: str, external_id: str) -> bool:
        self.queries.append((id_kind, external_id))
        if self.fail:
            raise RuntimeError("名单服务不可用")
        return (id_kind, external_id) in self.forgotten


def _player(**overrides: Any) -> SimpleNamespace:
    fields: Dict[str, Any] = {
        "name": "Bob",
        "names": ["Bob"],
        "effective_aliases": lambda: ["小波"],
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


async def test_is_forgotten_known_kind_checks_once() -> None:
    checker = _FakeChecker({("open", "u1")})
    assert await is_forgotten(checker, external_id="u1", id_kind="open") is True
    assert await is_forgotten(checker, external_id="u1", id_kind="account") is False
    # 种类已知只查这一种，不做穷举
    assert checker.queries == [("open", "u1"), ("account", "u1")]


async def test_is_forgotten_unknown_kind_checks_all_kinds() -> None:
    checker = _FakeChecker({(ID_KINDS[-1], "u2")})
    assert await is_forgotten(checker, external_id="u2") is True
    assert [kind for kind, _ext in checker.queries] == list(ID_KINDS)


async def test_is_forgotten_fail_is_conservative_true_and_missing_service_false() -> None:
    checker = _FakeChecker(set(), fail=True)
    assert await is_forgotten(checker, external_id="u3", id_kind="account") is True
    assert await is_forgotten(None, external_id="u3", id_kind="account") is False
    assert await is_forgotten(checker, external_id="  ", id_kind="account") is False


class _BrokenService:
    """没有遗忘名单查询方法的服务：按查不了名单处理，返回不在名单里。"""

    async def is_player_forgotten(self, *, game: str, uuid: str) -> bool:
        return False


async def test_is_forgotten_service_without_method_is_false() -> None:
    assert await is_forgotten(_BrokenService(), external_id="u4", id_kind="account") is False


def test_name_key_and_call_name_index() -> None:
    assert name_key("  Bob ") == "bob"
    players = [_player(), _player(name="Alice", names=["Alice"], effective_aliases=lambda: [])]
    index = build_call_name_index(players)
    assert set(index) == {"bob", "小波", "alice"}
    assert unique_call_name_match(index, " BOB ") is players[0]
    assert unique_call_name_match(index, "小波") is players[0]
    assert unique_call_name_match(index, "没人") is None


def test_unique_call_name_match_rejects_duplicate_key() -> None:
    players = [_player(), _player(id=2)]
    index = build_call_name_index(players)
    assert unique_call_name_match(index, "Bob") is None


def test_other_call_names_dedup_and_order() -> None:
    player = _player(effective_aliases=lambda: ["小波", "Bob", "  ", "波哥"])
    assert other_call_names("Bob", player) == ["小波", "波哥"]


def test_attributable_names_and_mentions_player_name() -> None:
    player = _player(names=["Bob", "老Bob"], effective_aliases=lambda: ["小波", "x"])
    names = attributable_names(player)
    assert "Bob" in names and "小波" in names and "老Bob" in names
    assert "x" not in names
    # 三个字以上按子串认
    assert mentions_player_name("Bob 抢到了钻石", "Bob") is True
    # 两个字要整词出现："小鱼"不认"小鱼干"
    assert mentions_player_name("小鱼干放哪了", "小鱼") is False
    assert mentions_player_name("小鱼 在哪", "小鱼") is True
    assert mentions_player_name("什么都没有", "Bob") is False


def test_build_player_name_index_and_resolve_player_ref() -> None:
    names_by_lower = build_player_name_index({1: "Bob", 2: "Alice", 3: " Bob "})
    assert names_by_lower == {"bob": (1, 3), "alice": (2,)}
    codes = {"玩家1": 1, "玩家2": 2}
    # 代号优先
    assert (
        resolve_player_ref(
            "玩家2", player_code_prefix="玩家", codes=codes, names_by_lower=names_by_lower, line_player_id=None
        )
        == 2
    )
    # 真名唯一命中
    assert (
        resolve_player_ref(
            " Alice ", player_code_prefix="玩家", codes=codes, names_by_lower=names_by_lower, line_player_id=None
        )
        == 2
    )
    # 真名重名：她那句原文对应的玩家在候选里才认
    assert (
        resolve_player_ref(
            "bob", player_code_prefix="玩家", codes=codes, names_by_lower=names_by_lower, line_player_id=3
        )
        == 3
    )
    assert (
        resolve_player_ref(
            "bob", player_code_prefix="玩家", codes=codes, names_by_lower=names_by_lower, line_player_id=2
        )
        is None
    )
    # 空值与纯数字不认
    assert (
        resolve_player_ref(
            "", player_code_prefix="玩家", codes=codes, names_by_lower=names_by_lower, line_player_id=None
        )
        is None
    )


def test_resolve_player_ref_accepts_bare_number_code() -> None:
    assert (
        resolve_player_ref("2", player_code_prefix="玩家", codes={"玩家2": 7}, names_by_lower={}, line_player_id=None)
        == 7
    )
    assert (
        resolve_player_ref(
            "玩家 2", player_code_prefix="玩家", codes={"玩家2": 7}, names_by_lower={}, line_player_id=None
        )
        == 7
    )
