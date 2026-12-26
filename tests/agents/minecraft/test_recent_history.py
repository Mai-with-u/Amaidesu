"""使用真实请求装配验证近期对话独立保留与历史取回。"""

import json
from typing import Any

from src.agents.minecraft.config import MinecraftContextConfig
from src.agents.minecraft.context import opening_message
from src.agents.minecraft.recent_history import RecentHistory
from src.agents.minecraft.short_term_memory import SessionShortTermMemory
from src.modules.context import DOC_KEY, HistoryArchive
from src.modules.llm.payload import Response
from tests.agents.minecraft_v1_fakes import (
    FakeMaicraft,
    _call,
    _reports,
    _resp,
    _wait_until,
    make_minecraft_agent,
    offline_config,
)


def test_related_chat_preserves_answer_without_overwriting_another_location() -> None:
    memory = SessionShortTermMemory(clock=lambda: 2_000_000)
    memory.record_player_chat("同伴", "为什么不从锅炉接？", timestamp_ms=1000)
    memory.record_self_chat("锅炉在哪里？", timestamp_ms=2000)
    memory.record_player_chat("同伴", "-341 68 38 附近", timestamp_ms=3000)
    memory.record_player_chat("另一个人", "私下约定", private=True, timestamp_ms=4000)
    for i in range(30):
        memory.record_player_chat("路人", f"闲聊{i}", timestamp_ms=5000 + i)
    memory.record_player_chat("同伴", "-343 66 41 那个传动轮", timestamp_ms=1_999_000)
    memory.record_self_chat("从哪段接轴？", timestamp_ms=1_999_500)
    text = memory.dialogue_context("锅炉", now_ms=2_000_000)
    assert text.index("锅炉在哪里") < text.index("-341 68 38") < text.index("-343 66 41")
    assert text.count("-341 68 38") == 1 and "私下约定" not in text
    assert "从哪段接轴" in text and "闲聊18" not in text
    memory.clear_session()
    assert not memory.dialogue_context("锅炉", now_ms=2_000_000)


async def test_default_history_keeps_acting_without_summary_requests(chars_as_tokens: None) -> None:
    server = FakeMaicraft()
    server.scene_view["summary"] = "目标附近" + "草" * 2300
    steps = 0

    def script(messages: list[dict[str, Any]]) -> Response:
        nonlocal steps
        steps += 1
        if steps <= 24:
            return _resp(calls=[_call("maicraft_observe", {"what": "scene"}, f"a{steps}")])
        return _resp(calls=[_call("minecraft_report", {"kind": "delivery", "content": "检查完成"}, "end")])

    config = offline_config().model_copy(update={"context": MinecraftContextConfig(max_tokens=32_000)})
    agent, llm, bus = await make_minecraft_agent(server, script, config=config)
    try:
        agent.receive_prompt(content="去看锅炉", source="test")
        await _wait_until(lambda: bool(_reports(bus)))
        assert len(llm.seen) == 25
        assert "minecraft_context_fold" not in str(llm.tools_given)
        assert "minecraft_context_recall" in str(llm.tools_given)
        assert "[宿主整理请求]" not in str(llm.seen)
        assert "去看锅炉" in str(llm.seen[-1])
        assert len(llm.seen[-1]) < 48
        for request in llm.seen:
            assert sum("[当前任务状态]" in str(m.get("content")) for m in request) <= 1
            ids = {c["id"] for m in request for c in m.get("tool_calls", []) or []}
            assert ids == {m["tool_call_id"] for m in request if m["role"] == "tool"}
    finally:
        await agent.stop()


def test_dialogue_retrieves_earlier_answer_after_topic_moves_to_a_second_location() -> None:
    memory = SessionShortTermMemory()
    memory.record_player_chat("队友", "从锅炉接过来", timestamp_ms=1000)
    memory.record_self_chat("锅炉在哪", timestamp_ms=3000)
    memory.record_player_chat("队友", "-341 68 38 附近", timestamp_ms=4000)
    memory.record_player_chat("队友", "-343 66 41 是传动轮", timestamp_ms=1_900_000)
    memory.record_self_chat("从锅炉的哪段拉轴？", timestamp_ms=1_950_000)
    memory.record_player_chat("队友", "累了", timestamp_ms=1_999_000)
    query = memory.dialogue_query(2_000_000)
    text = memory.dialogue_context(query, now_ms=2_000_000)
    assert "-341 68 38" in text and "-343 66 41" in text
    assert "哪段拉轴" in text


def test_large_receipt_keeps_requested_item_and_effects_and_supports_lossless_pages() -> None:
    history = RecentHistory()
    store = HistoryArchive()
    items = [{"item": f"example:item_{i}", "count": i, "extra": "资料" * 50} for i in range(300)]
    raw = {"ok": True, "data": {"contents": items, "remaining": 2, "changes": list(range(25))}}
    message = history.receipt(store, "c1", raw, expand=False, arguments={"item": "example:item_188"})
    result = json.loads(message["content"])
    assert result["ok"] and result["data"]["changes"] == list(range(25))
    assert items[188] in result["data"]["contents"] and items[166] not in result["data"]["contents"]
    assert result["data"]["remaining"] == 2
    block = result["原文编号"]
    offset = 0
    pages = []
    while True:
        page = store.recall(block=block, offset=offset, max_chars=1400)
        pages.append(page["original"])
        if "next_offset" not in page:
            break
        offset = page["next_offset"]
    assert json.loads("".join(pages).removeprefix("tool: ")) == raw
    assert len(pages) > 1


def test_history_keeps_unfinished_actions_and_archives_only_complete_pairs() -> None:
    store = HistoryArchive()
    history = RecentHistory()
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "规则"},
        {"role": "assistant", "tool_calls": [{"id": "1", "function": {"name": "read", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "1", "content": "原始结果"},
        {"role": "assistant", "tool_calls": [{"id": "2", "function": {"name": "go", "arguments": "{}"}}]},
        {"role": "user", "content": "刚收到的新消息"},
    ]
    assert history.trim(messages, store, excess=10_000, keep=1)
    assert [m["role"] for m in messages] == ["system", "assistant", "user"]
    assert messages[1]["tool_calls"][0]["id"] == "2"
    assert "原始结果" in store.recall(block="b1", max_chars=500)["original"]
    assert "原始结果" in str(store.recall(query="原始结果", max_chars=500))


def test_change_world_retires_old_receipts_but_keeps_pending_observation() -> None:
    history = RecentHistory()
    store = HistoryArchive()
    old = {"role": "user", "content": "旧仓库"}
    block = store.archive([old])
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "身份"},
        old,
        {"role": "assistant", "tool_calls": [{"id": "current", "function": {"name": "read", "arguments": "{}"}}]},
    ]
    history.switch_world(messages, store)
    assert [m["role"] for m in messages] == ["system", "assistant"]
    assert not store.recall(block=block, max_chars=500)["ok"]
    assert "旧仓库" not in str(messages)


def test_explicit_dialogue_query_can_recover_old_answers_without_background_noise() -> None:
    memory = SessionShortTermMemory()
    memory.record_player_chat("同伴", "仓库怎么走", timestamp_ms=2000)
    memory.record_self_chat("向东走", timestamp_ms=3500)
    memory.record_player_chat("同伴", "私人地址", private=True, timestamp_ms=3700)
    memory.record_player_chat("同伴", "河边钓鱼", timestamp_ms=4_000_000)
    text = memory.dialogue_context("仓库", now_ms=4_001_000, related_only=True)
    assert "向东走" in text and "私人地址" not in text and "河边钓鱼" not in text
    assert not memory.dialogue_context("桥梁", now_ms=4_001_000, related_only=True)


def test_latest_giant_tool_result_remains_retrievable(chars_as_tokens: None) -> None:
    history = RecentHistory()
    store = HistoryArchive()
    messages: list[dict[str, Any]] = [
        {"role": "tool", "tool_call_id": "one", "content": "很长" * 5000 + "最后一条证据"}
    ]
    assert history.fit_latest(messages, store, excess=4000)
    assert messages[0]["tool_call_id"] == "one" and "b1" in messages[0]["content"]
    assert "最后一条证据" in store.recall(block="b1", max_chars=20_000)["original"]
    assert not history.fit_latest(messages, store, excess=4000)


def test_recall_prioritizes_later_records_when_many_match() -> None:
    store = HistoryArchive()
    for i in range(30):
        store.archive([{"role": "user", "content": f"查找水车，还没到达 {i}"}])
    latest = store.archive([{"role": "user", "content": "到达水车旁"}])
    hits = store.recall(query="水车", max_chars=800)["hits"]
    assert hits[0]["block"] == latest
    assert "到达水车旁" in hits[0]["snippet"]


def test_large_opening_keeps_small_reads_and_links_to_full_observation() -> None:
    history = RecentHistory()
    store = HistoryArchive()
    messages = [
        opening_message([("self", {}, {"health": 18}), ("scene", {}, {"description": "石" * 9000 + "北门水轮"})])
    ]
    assert history.fit_latest(messages, store, excess=1000)
    assert "health" in str(messages) and "北门水轮" not in str(messages)
    assert "北门水轮" in store.recall(block="b1", max_chars=15000)["original"]


def test_restart_retains_evidence_without_pretending_pending_calls_completed() -> None:
    history = RecentHistory()
    store = HistoryArchive()
    history.archive_completed(
        [
            {"role": "system", "content": "系统"},
            {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "give", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "实际交付两件"},
            {"role": "assistant", "tool_calls": [{"id": "c2", "function": {"name": "give", "arguments": "{}"}}]},
        ],
        store,
    )
    assert "实际交付两件" in str(store.recall(query="c1", max_chars=500))
    assert not store.recall(query="c2", max_chars=500)["hits"]
    assert "b1" in history.references()


def test_newest_manual_survives_with_whole_tool_group_until_budget_runs_out(chars_as_tokens: None) -> None:
    messages = []
    for i, key in enumerate(("A", "B", "A")):
        messages.extend(
            [
                {"role": "assistant", "tool_calls": [{"id": str(i)}]},
                {"role": "tool", "tool_call_id": str(i), DOC_KEY: key, "content": key * 500},
            ]
        )
    messages.append({"role": "user", "content": "当前问题"})
    store = HistoryArchive()
    history = RecentHistory(doc_exempt_max_tokens=1200)
    history.trim(messages, store, excess=10000, keep=1)
    assert [m["tool_call_id"] for m in messages if m["role"] == "tool"] == ["1", "2"]
    assert [m["tool_calls"][0]["id"] for m in messages if m["role"] == "assistant"] == ["1", "2"]
    assert "A" * 500 in store.recall(block="b1", max_chars=800)["original"]
    RecentHistory(doc_exempt_max_tokens=0).trim(messages, store, excess=10000, keep=1)
    assert len(messages) == 1
