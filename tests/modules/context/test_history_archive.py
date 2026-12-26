"""原文分页、检索、隔离及调用组边界。"""

from typing import Any

import pytest

from src.modules.context import HistoryArchive, group_messages, group_spans


def _history() -> list[dict[str, Any]]:
    return [
        {"role": "user", "content": "保留原话"},
        {
            "role": "assistant",
            "tool_calls": [
                {"id": "c1", "function": {"name": "read", "arguments": "{}"}},
                {"id": "c2", "function": {"name": "check", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "仓库库存四件"},
        {"role": "tool", "tool_call_id": "c2", "content": "仍需两件"},
        {"role": "user", "content": "知道了"},
    ]


def test_group_spans_cut_like_group_messages() -> None:
    messages = _history()
    assert [messages[start:end] for start, end in group_spans(messages)] == group_messages(messages)
    assert group_spans(messages) == [(0, 1), (1, 4), (4, 5)]


def test_original_is_immutable_and_contains_both_call_results() -> None:
    store = HistoryArchive()
    messages = _history()
    ref = store.archive(messages[1:4])
    messages[2]["content"] = "别的结果"
    text = store.recall(block=ref, max_chars=1000)["original"]
    assert "c1 read" in text and "c2 check" in text
    assert "仓库库存四件" in text and "仍需两件" in text and "别的结果" not in text


def test_clear_invalidates_ids_without_reuse() -> None:
    store = HistoryArchive()
    old = store.archive(_history())
    store.clear()
    assert old != store.archive([{"role": "user", "content": "新任务"}])
    assert not store.recall(block=old, max_chars=20)["ok"]
    assert not store.recall(query="仓库", max_chars=50)["hits"]


@pytest.mark.parametrize("page_size", [1, 13, 128, 4000])
def test_pages_are_lossless_without_binary_payloads(page_size: int) -> None:
    store = HistoryArchive()
    content = "原文 🧭 " * 301
    ref = store.archive(
        [{"role": "user", "content": [{"type": "text", "text": content}, {"type": "image_url", "image_url": "binary"}]}]
    )
    pages = []
    offset = 0
    while True:
        page = store.recall(block=ref, offset=offset, max_chars=page_size)
        pages.append(page["original"])
        if "next_offset" not in page:
            break
        assert page["next_offset"] == offset + page_size
        offset = page["next_offset"]
    assert "".join(pages) == "user: " + content + "[图]"


@pytest.mark.parametrize("query", ["WATER", "water", "water 其他词"])
def test_search_is_newest_first_and_block_scoped(query: str) -> None:
    store = HistoryArchive()
    old = store.archive([{"role": "user", "content": "Water 位置未知"}])
    latest = store.archive([{"role": "user", "content": "Water 北门"}])
    hits = store.recall(query=query, max_chars=80)["hits"]
    assert [hit["block"] for hit in hits] == [latest, old]
    assert "北门" in hits[0]["snippet"]
    assert "北门" not in str(store.recall(block=old, query=query, max_chars=100))
    assert not store.recall(query="无关", max_chars=100)["hits"]


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"offset": 4},
        {"query": "库存", "offset": 1},
        {"block": "b1", "offset": -1},
        {"block": "b1", "query": "库存", "offset": 1},
    ],
)
def test_bad_parameters_do_not_discard_history(args: dict[str, Any]) -> None:
    store = HistoryArchive()
    ref = store.archive(_history())
    assert not store.recall(**args, max_chars=100)["ok"]
    assert "库存" in store.recall(block=ref, max_chars=400)["original"]
