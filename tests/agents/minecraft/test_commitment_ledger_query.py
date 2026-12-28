"""open 承诺快照按人查挂事条目摘要（WaitingMixin._first_open_commitment）的单元测试。

只测 mixin 逻辑本身：用最小桩对象承载，被测查询只读承诺表缓存这一个成员；
真实 Agent 装配与进退服轻提醒链路见 test_system_chat_and_pinned_rules.py 的接线测试。
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from src.agents.minecraft.agent_waiting import WaitingMixin


def _concerns_unclas(text: str) -> bool:
    """测试用挂名判定：摘要文本里出现 UnCLAS（不分大小写）即算挂着这位玩家的事。"""
    return "unclas" in text.casefold()


class _LedgerHostStub(WaitingMixin):
    """只装承诺表缓存的最小桩：被测查询只读这一个成员。"""

    def __init__(self, cache: Dict[str, Any]) -> None:
        self._commitment_ledger_cache: Dict[str, Any] = cache


def test_first_open_commitment_returns_what_with_id_suffix() -> None:
    host = _LedgerHostStub({"open": [{"id": "约#89", "target": "UnCLAS", "what": "给 UnCLAS 107 个硅"}]})

    assert host._first_open_commitment(_concerns_unclas) == "给 UnCLAS 107 个硅（约#89）"


def test_first_open_commitment_matches_target_and_returns_what_summary() -> None:
    """what 未挂名而 target 挂名时同样命中，摘要仍以 what 为正文。"""
    host = _LedgerHostStub({"open": [{"id": "约#90", "target": "给 UnCLAS", "what": "寄存备用工具箱"}]})

    assert host._first_open_commitment(_concerns_unclas) == "寄存备用工具箱（约#90）"


def test_first_open_commitment_with_blank_id_returns_what_only() -> None:
    """承诺编号为空白时摘要不带编号后缀。"""
    host = _LedgerHostStub({"open": [{"id": "  ", "target": "UnCLAS", "what": "给 UnCLAS 107 个硅"}]})

    assert host._first_open_commitment(_concerns_unclas) == "给 UnCLAS 107 个硅"


def test_first_open_commitment_returns_first_hit_in_order() -> None:
    """多条命中时按快照顺序取第一条。"""
    host = _LedgerHostStub(
        {
            "open": [
                {"id": "约#95", "target": "公共", "what": "给 UnCLAS 107 个硅"},
                {"id": "约#96", "target": "UnCLAS", "what": "寄存备用工具箱"},
            ]
        }
    )

    assert host._first_open_commitment(_concerns_unclas) == "给 UnCLAS 107 个硅（约#95）"


@pytest.mark.parametrize(
    "cache",
    [
        pytest.param({}, id="empty_cache"),
        pytest.param({"open": None}, id="open_bucket_none"),
        pytest.param({"open": []}, id="open_bucket_empty"),
        pytest.param({"open": [{"id": "约#91", "target": "公共", "what": "修补东侧围墙"}]}, id="no_name_match"),
        pytest.param(
            {"open": ["不是映射的脏条目", {"id": "约#92", "target": "公共", "what": "修补东侧围墙"}]},
            id="non_mapping_entry_skipped",
        ),
        pytest.param({"open": [{"id": "约#93", "target": "", "what": ""}]}, id="blank_summary_not_matched"),
    ],
)
def test_first_open_commitment_without_hit_returns_none(cache: Dict[str, Any]) -> None:
    """空快照、空桶、未挂名、脏条目与全空摘要都返回 None。"""
    assert _LedgerHostStub(cache)._first_open_commitment(_concerns_unclas) is None
