"""原文查询只接受合法页码，历史中的操作和指令不会再被执行。"""

import pytest
from src.modules.context import HistoryArchive
from src.agents.minecraft.recent_history import RecentHistory


@pytest.mark.parametrize("offset,query", [(-1, ""), (1, "锅炉"), (10, "位置")])
def test_malformed_recall_does_not_mutate_history(offset: int, query: str) -> None:
    store = HistoryArchive()
    block = store.archive([{"role": "user", "content": "锅炉位置在北门"}])
    assert not store.recall(block=block, query=query, offset=offset, max_chars=100)["ok"]
    assert "锅炉位置在北门" in store.recall(block=block, max_chars=100)["original"]


@pytest.mark.parametrize("rounds", [1, 3, 12])
def test_old_action_text_is_retrieved_verbatim_after_repeated_trims(rounds: int) -> None:
    store = HistoryArchive()
    history = RecentHistory()
    messages = [
        {"role": "system", "content": "固定"},
        {"role": "user", "content": "旧要求", "_minecraft_instruction": True},
    ]
    for i in range(rounds):
        messages.extend(
            [
                {"role": "assistant", "tool_calls": [{"id": str(i), "function": {"name": "act", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": str(i), "content": f"暂存四件，还差两件，回执{i}。"},
                {"role": "user", "content": "继续"},
            ]
        )
        history.trim(messages, store, excess=50000, keep=1)
    assert "旧要求" in str(messages)
    assert "暂存四件，还差两件，回执0。" in str(store.recall(query="回执0。", max_chars=2000))
    assert len(messages) == 3
