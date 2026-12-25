"""主动折叠原语单测：编号、可折区间、就地折叠与拒绝、收起、取回、请模型的节奏。"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

import pytest

from src.modules.context import (
    BLOCK_KEY,
    DOC_KEY,
    REF_KEY,
    ContextFolds,
    FoldPacer,
    FoldRequest,
    TokenCounter,
    group_messages,
    group_spans,
)

HINT = "原文可用 recall 取回"


@pytest.fixture(autouse=True)
def _chars_as_tokens(chars_as_tokens: None) -> None:
    """整个文件按字符数计 token：转用 tests/conftest.py 的共享夹具。"""


def _pinned(message: Mapping[str, Any]) -> bool:
    return message.get("role") == "system" or bool(message.get("_pinned"))


def _folds() -> ContextFolds:
    return ContextFolds(TokenCounter(), is_pinned=_pinned, recall_hint=HINT)


def _history(rounds: int = 6, size: int = 400) -> List[Dict[str, Any]]:
    """系统说明 + 一条固定指令 + 若干轮"调用 + 回执"，每份回执 ``size`` 字。"""
    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": "规则"},
        {"role": "user", "content": "去挖铁", "_pinned": True},
    ]
    for i in range(rounds):
        messages.append(
            {
                "role": "assistant",
                "content": f"第{i}步",
                "tool_calls": [{"id": f"c{i}", "type": "function", "function": {"name": "observe", "arguments": "{}"}}],
            }
        )
        messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": f"回执{i}:" + "石" * size})
    return messages


def _refs(messages: List[Dict[str, Any]]) -> List[str]:
    return [message[REF_KEY] for message in messages if REF_KEY in message]


def _pairs_intact(messages: List[Dict[str, Any]]) -> bool:
    """每份回执都紧跟在发起它的调用之后。"""
    pending: set = set()
    for message in messages:
        if message.get("tool_calls"):
            pending = {call["id"] for call in message["tool_calls"]}
        elif message.get("role") == "tool":
            if message["tool_call_id"] not in pending:
                return False
        else:
            pending = set()
    return True


def test_group_spans_cut_like_group_messages() -> None:
    """按下标切组与按列表切组同一套规则：调用与其回执一组，其余每条一组。"""
    messages = _history(rounds=3)
    assert [messages[start:end] for start, end in group_spans(messages)] == group_messages(messages)


def test_number_writes_ref_once_into_new_messages_only() -> None:
    """只给没编号的 user / tool 消息编号，写进正文开头；固定层与助手消息不编号，再调一次不重复写。"""
    folds = _folds()
    messages = _history(rounds=2)
    assert folds.number(messages) == 2
    assert _refs(messages) == ["m0001", "m0002"]
    assert messages[3]["content"].startswith("[m0001] 回执0:")
    assert REF_KEY not in messages[1] and REF_KEY not in messages[2]
    before = [dict(message) for message in messages]
    messages.append({"role": "user", "content": [{"type": "image_ref", "ref": "img1"}, {"type": "text", "text": "看"}]})
    assert folds.number(messages) == 1
    assert messages[:-1] == before
    assert messages[-1]["content"][1]["text"] == "[m0003] 看"


def test_ref_numbers_keep_growing_after_clear() -> None:
    """开新任务清空块库，但编号继续往后数：旧任务的折叠提议对不上新任务的消息。"""
    folds = _folds()
    folds.number(_history(rounds=2))
    folds.clear()
    fresh = _history(rounds=1)
    folds.number(fresh)
    assert _refs(fresh) == ["m0003"]


def test_ranges_skip_pinned_and_recent_groups() -> None:
    """可折区间避开固定层和最近几组，列出起止编号、体积与调用过的工具。"""
    folds = _folds()
    messages = _history(rounds=6)
    folds.number(messages)
    ranges = folds.ranges(messages, keep_recent=2, min_tokens=100)
    assert len(ranges) == 1
    assert (ranges[0].start, ranges[0].end) == ("m0001", "m0004")
    assert ranges[0].tools == ("observe×4",)
    assert not folds.ranges(messages, keep_recent=2, min_tokens=10_000)


def test_apply_replaces_whole_groups_and_keeps_original_for_recall() -> None:
    """从回执编号起折也会带上发起它的调用；原区间换成一条替身，原文按块号读得回来。"""
    folds = _folds()
    messages = _history(rounds=6)
    folds.number(messages)
    outcome = folds.apply(
        messages,
        [FoldRequest("m0001", "m0003", "挖了三处：都是石头，没铁")],
        keep_recent=2,
        min_tokens=100,
        max_summary_chars=500,
    )
    assert not outcome.errors and len(outcome.blocks) == 1
    stand_in = messages[2]
    assert stand_in[BLOCK_KEY] == "b1" and stand_in["role"] == "user"
    assert stand_in["content"].startswith("[已折叠 b1 · m0001–m0003") and "没铁" in stand_in["content"]
    assert _pairs_intact(messages) and len(messages) == 2 + 1 + 6
    assert outcome.tokens_saved > 0
    recalled = folds.recall(block="b1", max_chars=100_000)
    assert recalled["ok"] and "回执2:" in recalled["original"] and "调用 observe" in recalled["original"]


def test_apply_on_earlier_snapshot_survives_tail_appends() -> None:
    """提议基于稍早的历史算出，期间尾部又追加了几轮：按编号重新定位照样折得上。"""
    folds = _folds()
    messages = _history(rounds=6)
    folds.number(messages)
    snapshot_ranges = folds.ranges(list(messages), keep_recent=2, min_tokens=100)
    messages.extend(_history(rounds=2)[2:])
    folds.number(messages)
    request = FoldRequest(snapshot_ranges[0].start, snapshot_ranges[0].end, "前四步的观察都已用完")
    outcome = folds.apply(messages, [request], keep_recent=2, min_tokens=100, max_summary_chars=500)
    assert not outcome.errors and messages[2][BLOCK_KEY] == "b1" and _pairs_intact(messages)


def test_fold_can_swallow_an_earlier_block() -> None:
    """新区间可以从已有块号起折：旧块被新块吞并，旧块原文仍在块库里。"""
    folds = _folds()
    messages = _history(rounds=8)
    folds.number(messages)
    folds.apply(
        messages, [FoldRequest("m0001", "m0002", "前两步")], keep_recent=2, min_tokens=100, max_summary_chars=500
    )
    outcome = folds.apply(
        messages, [FoldRequest("b1", "m0004", "前四步")], keep_recent=2, min_tokens=100, max_summary_chars=500
    )
    assert not outcome.errors and messages[2][BLOCK_KEY] == "b2"
    assert "[已折叠 b1" in folds.recall(block="b2", max_chars=100_000)["original"]
    assert folds.recall(block="b1", max_chars=100_000)["ok"]


@pytest.mark.parametrize(
    ("request_", "reason"),
    [
        (FoldRequest("m0099", "m0002", "摘要"), "编号不在"),
        (FoldRequest("m0003", "m0001", "摘要"), "起点在终点之后"),
        (FoldRequest("m0001", "m0002", "  "), "摘要为空"),
        (FoldRequest("m0001", "m0006", "摘要"), "不能折"),
        (FoldRequest("m0001", "m0001", "摘要"), "不值得折"),
        (FoldRequest("m0001", "m0002", "长" * 620), "净省不足"),
        (FoldRequest("m0001", "m0002", "长" * 900), "净省不足"),
    ],
)
def test_apply_refuses_bad_requests_and_keeps_history(request_: FoldRequest, reason: str) -> None:
    """编号不存在、起止颠倒、摘要为空、碰到最近几组、区间太小、或折后净省空间不足：一律拒绝且历史不动。"""
    folds = _folds()
    messages = _history(rounds=6)
    folds.number(messages)
    before = [dict(message) for message in messages]
    outcome = folds.apply(messages, [request_], keep_recent=2, min_tokens=600, max_summary_chars=600)
    assert not outcome.blocks and reason in outcome.errors[0]
    assert messages == before and not folds.blocks


def test_apply_accepts_slightly_over_limit_summary_within_grace() -> None:
    """轻微超限缓冲（第 66 场 3008 字超 3000 字上限 8 字）：落在缓冲内且净省充足时全文写入，不整单作废也不截断。"""
    folds = _folds()
    messages = _history(rounds=8, size=1100)
    folds.number(messages)
    summary = "记" * 3008
    outcome = folds.apply(
        messages,
        [FoldRequest("m0001", "m0006", summary)],
        keep_recent=2,
        min_tokens=1000,
        max_summary_chars=3000,
    )
    assert not outcome.errors and len(outcome.blocks) == 1
    block = outcome.blocks[0]
    assert block.summary == summary
    assert "超长部分已截断" not in messages[2]["content"]
    assert block.tokens_after < block.tokens_before
    assert outcome.tokens_saved >= int(block.tokens_before * 0.4)


def test_apply_truncates_overlong_summary_at_sentence_or_newline_with_recall_note() -> None:
    """超出缓冲上限的长摘要：优先在后半段句号（含闭合引号）或换行处安全截断并附注取回方式，块库原文完整可查。"""
    # 句末标点（带右引号）处截断，丢掉末尾半截残句
    folds_sentence = _folds()
    messages_a = _history(rounds=8, size=1100)
    folds_sentence.number(messages_a)
    prefix_a = "矿洞记录：" + "石" * 2400 + "第 3 层报错“路径被流体阻挡。”"
    overlong_a = prefix_a + "后面这半句超出预算还没写完" + "尾" * 1200
    outcome_a = folds_sentence.apply(
        messages_a,
        [FoldRequest("m0001", "m0006", overlong_a)],
        keep_recent=2,
        min_tokens=1000,
        max_summary_chars=3000,
    )
    assert not outcome_a.errors and len(outcome_a.blocks) == 1
    saved_a = outcome_a.blocks[0].summary
    assert saved_a.endswith(f"第 3 层报错“路径被流体阻挡。”\n（超长部分已截断，{HINT}）")
    assert "后面这半句超出预算还没写完" not in saved_a
    assert len(saved_a) <= 3000
    assert folds_sentence.recall(block="b1", max_chars=100_000)["ok"]

    # 无句号的多行条目：在换行处干净截断
    folds_newline = _folds()
    messages_b = _history(rounds=8, size=1100)
    folds_newline.number(messages_b)
    line_block = "\n".join(f"- 条目{idx}：" + "木" * 180 for idx in range(14))
    overlong_b = line_block + "\n- 未完条目：" + "枝" * 1200
    outcome_b = folds_newline.apply(
        messages_b,
        [FoldRequest("m0001", "m0006", overlong_b)],
        keep_recent=2,
        min_tokens=1000,
        max_summary_chars=3000,
    )
    assert not outcome_b.errors and len(outcome_b.blocks) == 1
    saved_b = outcome_b.blocks[0].summary
    assert saved_b.endswith(f"\n（超长部分已截断，{HINT}）")
    assert "未完条目" not in saved_b


def test_apply_guardrail_rejects_summary_fatter_than_or_too_close_to_original() -> None:
    """配对副作用护栏：放宽字数后若摘要换算成替身消息比原区间还胖、或净省空间不足，必须拒收并保持历史不动。"""
    folds = _folds()
    messages = _history(rounds=6, size=400)
    folds.number(messages)
    before_snapshot = [dict(message) for message in messages]

    # 摘要 1200 字虽未超 max_summary_chars=3000，但 m0001–m0002 原区间仅约 860 token，折后反而更胖
    fatter = folds.apply(
        messages,
        [FoldRequest("m0001", "m0002", "胖" * 1200)],
        keep_recent=2,
        min_tokens=600,
        max_summary_chars=3000,
    )
    assert not fatter.blocks and "净省不足" in fatter.errors[0]
    assert messages == before_snapshot and not folds.blocks

    # 折后略小于原区间但净省不到四成（m0001–m0003 原区间约 1527 token，摘要 1000 字折后约 1060 token）
    meager = folds.apply(
        messages,
        [FoldRequest("m0001", "m0003", "近" * 1000)],
        keep_recent=2,
        min_tokens=600,
        max_summary_chars=3000,
    )
    assert not meager.blocks and "净省不足" in meager.errors[0]
    assert messages == before_snapshot and not folds.blocks


def test_overlapping_request_in_same_batch_is_refused_alone() -> None:
    """同批两段重叠时只拒后一段，前一段照常折。"""
    folds = _folds()
    messages = _history(rounds=6)
    folds.number(messages)
    outcome = folds.apply(
        messages,
        [FoldRequest("m0001", "m0002", "前两步"), FoldRequest("m0002", "m0003", "又一遍")],
        keep_recent=2,
        min_tokens=100,
        max_summary_chars=500,
    )
    assert len(outcome.blocks) == 1 and "重叠" in outcome.errors[0]


def test_stow_swaps_oldest_large_records_until_target() -> None:
    """收起从最老的大条记录起换成一行占位，降到目标线就停；编号与调用配对不变，原文按块号可取回。"""
    folds = _folds()
    messages = _history(rounds=6)
    folds.number(messages)
    counter = TokenCounter()
    total = counter.messages(messages)
    saved = folds.stow(messages, keep_recent=2, current_tokens=total, target_tokens=total - 700, min_tokens=200)
    assert 700 <= saved < 1300
    assert messages[3]["content"].startswith("[m0001] [原文已收起 b1")
    assert messages[3]["tool_call_id"] == "c0" and messages[3][REF_KEY] == "m0001"
    assert messages[5]["content"].startswith("[m0002] [原文已收起 b2") and "回执2:" in messages[7]["content"]
    assert "回执0:" in folds.recall(block="b1", max_chars=100_000)["original"]
    assert _pairs_intact(messages)


def test_stow_never_touches_pinned_or_recent_records() -> None:
    """固定层和最近几组再大也不收起；没东西可收时返回 0。"""
    folds = _folds()
    messages = _history(rounds=2)
    messages[1]["content"] = "指令" * 500
    folds.number(messages)
    assert folds.stow(messages, keep_recent=2, current_tokens=10_000, target_tokens=0, min_tokens=10) == 0


def test_recall_by_query_returns_snippets_across_blocks() -> None:
    """按关键词在整个块库里找，只回命中处前后的片段；找不到时写明没找到。"""
    folds = _folds()
    messages = _history(rounds=6)
    messages[5]["content"] = "回执1:" + "石" * 300 + "铁矿在 x=12 y=40 z=-7" + "石" * 300
    folds.number(messages)
    folds.apply(messages, [FoldRequest("m0001", "m0003", "找矿")], keep_recent=2, min_tokens=100, max_summary_chars=500)
    found = folds.recall(query="x=12 y=40", max_chars=100_000)
    assert found["ok"] and found["hits"][0]["block"] == "b1"
    assert "铁矿在 x=12 y=40" in found["hits"][0]["snippet"] and len(found["hits"][0]["snippet"]) < 400
    assert folds.recall(query="钻石", max_chars=100_000)["hits"] == []
    assert not folds.recall(max_chars=100)["ok"]
    assert not folds.recall(block="b9", max_chars=100)["ok"]


def test_recall_truncates_long_block_and_says_so() -> None:
    """整块原文超过上限时只给前一段，并说明原文多长、怎么只看相关部分。"""
    folds = _folds()
    messages = _history(rounds=6)
    folds.number(messages)
    folds.apply(messages, [FoldRequest("m0001", "m0003", "找矿")], keep_recent=2, min_tokens=100, max_summary_chars=500)
    recalled = folds.recall(block="b1", max_chars=200)
    assert len(recalled["original"]) == 200 and "query" in recalled["truncated"]


def test_pacer_waits_for_line_and_growth() -> None:
    """没到折叠线不请；请过一次后要再涨一截才请，避免模型刚说没东西可折又被叫来。"""
    pacer = FoldPacer()
    assert not pacer.due(900, line=1000, growth=200)
    assert pacer.due(1000, line=1000, growth=200)
    pacer.settle(1000)
    assert not pacer.due(1150, line=1000, growth=200)
    assert pacer.due(1200, line=1000, growth=200)
    pacer.reset()
    assert pacer.due(1000, line=1000, growth=200)


def test_pacer_baseline_follows_history_down() -> None:
    """历史被别的途径压小后，再涨一截从压小后的体积起算：不必涨回压小前的高位。"""
    pacer = FoldPacer()
    pacer.settle(129_000)
    # 集中整理把历史压到 4 万：还没到折叠线，不请
    assert not pacer.due(40_000, line=80_000, growth=20_000)
    # 涨过折叠线、比压小后的体积多出一截：该请了（按旧基线要等到 14.9 万）
    assert pacer.due(81_000, line=80_000, growth=20_000)


def test_apply_appends_preserved_lines_and_exposes_block_readers() -> None:
    """配置保留原话回调时：折叠替身末尾附 [本段人类原话保留]，块对象与只读查询接口均可取回原话。"""

    def _extract(originals: List[Mapping[str, Any]]) -> List[str]:
        found: List[str] = []
        for message in originals:
            text = str(message.get("content") or "")
            if "回执1:" in text:
                found.extend(["同伴甲：北边那个箱子别动", "  ", "同伴甲：北边那个箱子别动", "- 主播建议：先看清领地"])
        return found

    folds = ContextFolds(TokenCounter(), is_pinned=_pinned, recall_hint=HINT, extract_preserved_lines=_extract)
    messages = _history(rounds=6, size=400)
    folds.number(messages)

    outcome = folds.apply(
        messages,
        [FoldRequest("m0001", "m0003", "前三步查过矿洞")],
        keep_recent=2,
        min_tokens=100,
        max_summary_chars=500,
    )

    assert not outcome.errors and len(outcome.blocks) == 1
    stand_in_text = messages[2]["content"]
    assert "[本段人类原话保留]" in stand_in_text
    assert "- 同伴甲：北边那个箱子别动" in stand_in_text
    assert "- 主播建议：先看清领地" in stand_in_text
    assert stand_in_text.count("同伴甲：北边那个箱子别动") == 1
    block = folds.get_block("b1")
    assert block is not None
    assert block.preserved_lines == ("同伴甲：北边那个箱子别动", "- 主播建议：先看清领地")
    assert block.tokens_after == TokenCounter().message(messages[2])
    assert folds.get_block("b99") is None
    assert [item.block_id for item in folds.list_blocks()] == ["b1"]


def test_apply_counts_preserved_lines_toward_net_token_saving_guardrail() -> None:
    """保留原话的体积计入折后替身 token：即便摘要很短，加上保留原话后净省不足仍必须拒收。"""
    folds = ContextFolds(
        TokenCounter(),
        is_pinned=_pinned,
        recall_hint=HINT,
        extract_preserved_lines=lambda _originals: ["原话" * 350],
    )
    messages = _history(rounds=6, size=400)
    folds.number(messages)
    before = [dict(message) for message in messages]

    outcome = folds.apply(
        messages,
        [FoldRequest("m0001", "m0002", "很短的摘要")],
        keep_recent=2,
        min_tokens=600,
        max_summary_chars=500,
    )

    assert not outcome.blocks
    assert "净省不足" in outcome.errors[0]
    assert messages == before and folds.list_blocks() == []


def test_apply_degrades_gracefully_when_preserved_line_extractor_fails(loguru_capture: Any) -> None:
    """保留原话抽取回调抛异常时记录 warning 并按无保留原话照常折叠，不阻断整理。"""

    def _broken(_originals: List[Mapping[str, Any]]) -> List[str]:
        raise RuntimeError("抽取失败")

    folds = ContextFolds(TokenCounter(), is_pinned=_pinned, recall_hint=HINT, extract_preserved_lines=_broken)
    messages = _history(rounds=6, size=400)
    folds.number(messages)

    outcome = folds.apply(
        messages,
        [FoldRequest("m0001", "m0003", "前三步查过矿洞")],
        keep_recent=2,
        min_tokens=100,
        max_summary_chars=500,
    )

    assert not outcome.errors and len(outcome.blocks) == 1
    assert "[本段人类原话保留]" not in messages[2]["content"]
    assert outcome.blocks[0].preserved_lines == ()
    assert any(rec["level"] == "WARNING" and "保留原话" in rec["message"] for rec in loguru_capture.records)


def test_apply_skips_range_already_covered_by_start_block_without_false_order_error() -> None:
    """起始折叠块已完全覆盖终点（含嵌套吞并块）时，识别为无需重复折叠并进 skipped，不误报起点在终点之后。"""
    folds = _folds()
    messages = _history(rounds=8)
    folds.number(messages)

    # 先把 m0001–m0003 折成 b1，再让 b2 吞并 b1–m0004
    first_out = folds.apply(
        messages,
        [FoldRequest("m0001", "m0003", "前三步勘察")],
        keep_recent=2,
        min_tokens=100,
        max_summary_chars=500,
    )
    assert not first_out.errors and len(first_out.blocks) == 1
    second_out = folds.apply(
        messages,
        [FoldRequest("b1", "m0004", "前四步合并")],
        keep_recent=2,
        min_tokens=100,
        max_summary_chars=500,
    )
    assert not second_out.errors and len(second_out.blocks) == 1

    before = [dict(message) for message in messages]
    # 传入 start=b2 且终点是已被 b2 覆盖的末号 m0004、内含编号 m0002、被吞并子块 b1 或自身 b2：均记入 skipped，无 errors
    covered_out = folds.apply(
        messages,
        [
            FoldRequest("b2", "m0004", "重复摘要"),
            FoldRequest("b2", "m0002", "重复摘要"),
            FoldRequest("b2", "b1", "重复摘要"),
            FoldRequest("b2", "b2", "重复摘要"),
        ],
        keep_recent=2,
        min_tokens=100,
        max_summary_chars=500,
    )
    assert not covered_out.blocks
    assert not covered_out.errors
    assert len(covered_out.skipped) == 4
    assert all("完全覆盖，无需重复折叠" in item for item in covered_out.skipped)
    assert messages == before

    # 同批混入一条已覆盖区间与一条真正新增区间：前一条跳过，后一条照常折叠，errors 仍为空
    mixed_out = folds.apply(
        messages,
        [
            FoldRequest("b2", "m0004", "已覆盖"),
            FoldRequest("m0005", "m0006", "五六步新摘要"),
        ],
        keep_recent=2,
        min_tokens=100,
        max_summary_chars=500,
    )
    assert not mixed_out.errors
    assert len(mixed_out.skipped) == 1
    assert len(mixed_out.blocks) == 1


def test_apply_still_reports_reversed_error_when_end_is_before_and_not_covered_by_start_block() -> None:
    """真正倒序传参（普通编号倒序，或终点位于起始折叠块之前且未被其覆盖）仍严格报“起点在终点之后”。"""
    folds = _folds()
    messages = _history(rounds=8)
    folds.number(messages)

    # 只折中段 m0002–m0004 为 b1，m0001 仍留在 b1 之前未被覆盖
    out = folds.apply(
        messages,
        [FoldRequest("m0002", "m0004", "中段摘要")],
        keep_recent=2,
        min_tokens=100,
        max_summary_chars=500,
    )
    assert not out.errors and len(out.blocks) == 1

    # b1 之前未被覆盖的 m0001 与普通编号倒序 m0006–m0005 都必须报“起点在终点之后”
    reversed_out = folds.apply(
        messages,
        [
            FoldRequest("b1", "m0001", "倒序"),
            FoldRequest("m0006", "m0005", "倒序"),
        ],
        keep_recent=2,
        min_tokens=100,
        max_summary_chars=500,
    )
    assert not reversed_out.blocks
    assert not reversed_out.skipped
    assert len(reversed_out.errors) == 2
    assert all("起点在终点之后" in err for err in reversed_out.errors)


def _doc_folds(limit: int) -> ContextFolds:
    """带说明书豁免上限的折叠器。"""
    return ContextFolds(TokenCounter(), is_pinned=_pinned, recall_hint=HINT, doc_exempt_max_tokens=limit)


def _doc_history(
    rounds: int = 6, size: int = 400, doc_rounds: Optional[Mapping[int, str]] = None
) -> List[Dict[str, Any]]:
    """系统说明 + 一条固定指令 + 若干轮"调用 + 回执"；``doc_rounds`` 给指定轮的回执打文档键。"""
    marks = dict(doc_rounds or {})
    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": "规则"},
        {"role": "user", "content": "去挖铁", "_pinned": True},
    ]
    for i in range(rounds):
        messages.append(
            {
                "role": "assistant",
                "content": f"第{i}步",
                "tool_calls": [{"id": f"c{i}", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}],
            }
        )
        receipt: Dict[str, Any] = {"role": "tool", "tool_call_id": f"c{i}", "content": f"回执{i}:" + "石" * size}
        if i in marks:
            receipt[DOC_KEY] = marks[i]
        messages.append(receipt)
    return messages


def test_doc_latest_copy_exempt_while_older_copy_folds() -> None:
    """同键说明书只保历史中最新一份：最新份不进可折区间、折它被拒；同键旧份照常折。"""
    folds = _doc_folds(limit=100_000)
    messages = _doc_history(doc_rounds={0: "knowledge#gearbox", 2: "knowledge#gearbox"})
    folds.number(messages)
    ranges = folds.ranges(messages, keep_recent=2, min_tokens=100)
    starts = {item.start for item in ranges}
    assert "m0001" in starts
    # 最新份所在组（m0003）与最近两组都不在可折区间里
    assert "m0003" not in starts and "m0005" not in starts

    snapshot = [dict(message) for message in messages]
    blocked = folds.apply(
        messages,
        [FoldRequest("m0002", "m0003", "想连最新说明书一起折")],
        keep_recent=2,
        min_tokens=100,
        max_summary_chars=500,
    )
    assert not blocked.blocks and "不能折" in blocked.errors[0]
    assert messages == snapshot

    folded = folds.apply(
        messages,
        [FoldRequest("m0001", "m0002", "第一批勘察完成，说明书还没用上")],
        keep_recent=2,
        min_tokens=100,
        max_summary_chars=500,
    )
    assert not folded.errors and len(folded.blocks) == 1
    # 折叠块吞掉旧份后，历史里只剩最新一份，正文与文档键原样
    docs = [message for message in messages if message.get(DOC_KEY) == "knowledge#gearbox"]
    assert len(docs) == 1 and docs[0]["content"].startswith("[m0003] 回执2:")
    assert _pairs_intact(messages)


def test_doc_exempt_blocks_stow_but_not_same_key_old_copy() -> None:
    """收起同样绕不开豁免：说明书最新份不收，同键旧份与普通大条照收，占位仍带文档键。"""
    folds = _doc_folds(limit=100_000)
    messages = _doc_history(rounds=4, doc_rounds={1: "knowledge#gearbox", 2: "knowledge#gearbox"})
    folds.number(messages)
    total = TokenCounter().messages(messages)
    saved = folds.stow(messages, keep_recent=1, current_tokens=total, target_tokens=0, min_tokens=200)
    assert saved > 0
    latest = messages[7]
    assert latest[DOC_KEY] == "knowledge#gearbox" and latest["content"].startswith("[m0003] 回执2:")
    assert BLOCK_KEY not in latest
    old = messages[5]
    assert old["content"].startswith("[m0002] [原文已收起") and old[DOC_KEY] == "knowledge#gearbox"
    assert _pairs_intact(messages)


def test_doc_exempt_limit_drops_oldest_keys_first() -> None:
    """豁免总量超上限：按文档键从最旧开始整键恢复可折，直到总量回到上限内。"""
    counter = TokenCounter()
    messages = _doc_history(doc_rounds={0: "key_a", 1: "key_b", 3: "key_c"})
    folds = _doc_folds(limit=100_000)
    folds.number(messages)
    per_receipt = counter.message(messages[3])

    # 上限容不下三份：最旧的 key_a 整键恢复可折，key_b、key_c 仍豁免
    limited = _doc_folds(limit=2 * per_receipt)
    protected = _doc_history(doc_rounds={0: "key_a", 1: "key_b", 3: "key_c"})
    limited.number(protected)
    starts = {item.start for item in limited.ranges(protected, keep_recent=2, min_tokens=100)}
    assert starts == {"m0001", "m0003"}
    still_protected = limited.apply(
        protected,
        [FoldRequest("m0002", "m0002", "想折还受保护的说明书")],
        keep_recent=2,
        min_tokens=100,
        max_summary_chars=500,
    )
    assert not still_protected.blocks and "不能折" in still_protected.errors[0]
    restored = limited.apply(
        protected,
        [FoldRequest("m0001", "m0001", "最旧的说明书恢复可折")],
        keep_recent=2,
        min_tokens=100,
        max_summary_chars=500,
    )
    assert not restored.errors and len(restored.blocks) == 1

    # 上限恰容下三份（等于总量不算超）：三份全部保持豁免，只剩未打标的组可折
    roomy = _doc_folds(limit=3 * per_receipt)
    full = _doc_history(doc_rounds={0: "key_a", 1: "key_b", 3: "key_c"})
    roomy.number(full)
    assert [(item.start, item.end) for item in roomy.ranges(full, keep_recent=2, min_tokens=100)] == [
        ("m0003", "m0003")
    ]


def test_doc_exempt_disabled_at_zero_limit() -> None:
    """上限为 0 表示不豁免：带文档键的回执照常进可折区间。"""
    folds = _doc_folds(limit=0)
    messages = _doc_history(doc_rounds={2: "knowledge#gearbox"})
    folds.number(messages)
    assert [(item.start, item.end) for item in folds.ranges(messages, keep_recent=2, min_tokens=100)] == [
        ("m0001", "m0004")
    ]


def test_fold_refold_cycle_keeps_exempt_doc_intact() -> None:
    """折叠-再折叠循环：想把已折块连同说明书一并归并的提议被拒且历史分毫不动。"""
    folds = _doc_folds(limit=100_000)
    messages = _doc_history(doc_rounds={2: "knowledge#gearbox"})
    folds.number(messages)
    first = folds.apply(
        messages,
        [FoldRequest("m0001", "m0002", "前两步勘察完成")],
        keep_recent=2,
        min_tokens=100,
        max_summary_chars=500,
    )
    assert not first.errors and len(first.blocks) == 1
    snapshot = [dict(message) for message in messages]
    again = folds.apply(
        messages,
        [FoldRequest("b1", "m0003", "想把折叠块连同说明书一并归并")],
        keep_recent=2,
        min_tokens=100,
        max_summary_chars=500,
    )
    assert not again.blocks and "不能折" in again.errors[0]
    assert messages == snapshot
