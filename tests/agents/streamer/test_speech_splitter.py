"""长台词拆段：按发声单位预算在句末标点处贪心打包，产出段内不超预算的多次合成请求。"""

from __future__ import annotations

import pytest

from src.agents.streamer.speech_splitter import split_synthesis_segments


def test_splits_at_sentence_ends_within_budget() -> None:
    """多句台词超预算：只在句末标点处切段，段尾标点保留在段内。"""
    text = "今天我们去挖矿吧！山那边有钻石。"
    assert split_synthesis_segments(text, 10) == ["今天我们去挖矿吧！", "山那边有钻石。"]


def test_punctuation_inside_quotes_is_not_a_cut_point() -> None:
    """引号内的句末标点不是切点（引语里的感叹号不是这句话的结束）；弯引号配对后句末照常切。"""
    text = "他说：“你好呀！”就走了。然后我笑了。"
    assert split_synthesis_segments(text, 8) == ["他说：“你好呀！”就走了。", "然后我笑了。"]


def test_straight_quotes_pair_as_self_closing() -> None:
    """直角引号成对的直引号自配对：闭引号弹栈后，引号外的句末标点照常切。"""
    text = '她喊："别碰！"我没听。跑远了。'
    assert split_synthesis_segments(text, 7) == ['她喊："别碰！"我没听。', "跑远了。"]


def test_greedy_packing_yields_fewest_segments() -> None:
    """贪心打包段数最少：三句装得进两段就给两段，不按一句一段拆成三段。"""
    text = "甲乙丙丁戊己。庚辛壬癸。子丑寅卯。"
    segments = split_synthesis_segments(text, 10)
    assert len(segments) == 2
    assert segments == ["甲乙丙丁戊己。庚辛壬癸。", "子丑寅卯。"]


@pytest.mark.parametrize(
    ("text", "budget", "expected"),
    [
        # 整段恰好等于预算：单段放行
        ("一二三四五六七八九十。", 10, ["一二三四五六七八九十。"]),
        # 累计恰好等于预算继续并段：5+5 恰好装进一段
        ("一二三四五。六七八九十。", 10, ["一二三四五。六七八九十。"]),
        # 超过预算才在句末切
        ("一二三四五。六七八九十。", 5, ["一二三四五。", "六七八九十。"]),
    ],
    ids=["single_exact", "cumulative_exact_merges", "just_over_splits"],
)
def test_budget_boundaries(text: str, budget: int, expected: list[str]) -> None:
    assert split_synthesis_segments(text, budget) == expected


def test_oversized_sentence_splits_at_semicolon() -> None:
    """单句超预算且无句末标点：分号兜底切断，分号保留在左半段尾。"""
    text = "一二三四五六七八九；abcdefghij"
    assert split_synthesis_segments(text, 10) == ["一二三四五六七八九；", "abcdefghij"]


def test_oversized_sentence_picks_cut_closest_to_midpoint() -> None:
    """多个分号切点：选发声单位最接近中点的那一个，段数最少且最均衡。"""
    text = "甲乙丙；丁戊己；庚辛壬癸"
    assert split_synthesis_segments(text, 6) == ["甲乙丙；丁戊己；", "庚辛壬癸"]


def test_oversized_sentence_falls_back_to_commas() -> None:
    """没有分号时退到逗号切点，逗号同样保留在左半段尾。"""
    text = "甲乙丙丁，己庚辛壬"
    assert split_synthesis_segments(text, 5) == ["甲乙丙丁，", "己庚辛壬"]


def test_oversized_sentence_bisects_recursively() -> None:
    """切完仍超预算的半段继续递归二分，直到每段都不超预算；全段拼接恒等于原文。"""
    text = "一二三四五，六七八九十，甲乙丙丁，戊己庚辛"
    segments = split_synthesis_segments(text, 5)
    assert segments == ["一二三四五，", "六七八九十，", "甲乙丙丁，", "戊己庚辛"]
    assert "".join(segments) == text


@pytest.mark.parametrize(
    ("text", "budget"),
    [("这句话从头到尾没有任何可以切分的标点符号", 10), ("甲乙，", 1)],
    ids=["no_cut_point_kept_whole", "trailing_comma_cut_is_useless"],
)
def test_oversized_without_usable_cut_points_is_kept_whole(text: str, budget: int) -> None:
    """无切点可用（无标点，或唯一切点落在句尾切不出右半）：整句保留、允许超预算，不硬切字符。"""
    assert split_synthesis_segments(text, budget) == [text]


def test_semicolon_and_comma_are_not_sentence_cut_points() -> None:
    """分号与逗号不算句末切点：预算装得下就并作一段，只在句号处切。"""
    text = "甲；乙，丙。丁戊。"
    assert split_synthesis_segments(text, 4) == ["甲；乙，丙。", "丁戊。"]


def test_consecutive_sentence_end_punctuation_stays_with_its_sentence() -> None:
    """省略号是句末切点，连用的句末标点归同一句：……好的并进一段。"""
    text = "等一下……好的。走吧。"
    assert split_synthesis_segments(text, 5) == ["等一下……好的。", "走吧。"]


@pytest.mark.parametrize(
    ("text", "budget"),
    [("……！！", 5), ("", 100), ("……！！", 0), ("", 0)],
    ids=["all_punctuation", "empty_text", "all_punctuation_zero_budget", "empty_text_zero_budget"],
)
def test_punctuation_only_and_empty_text_stay_single(text: str, budget: int) -> None:
    """全标点与空文本切不出句子：原样单段返回，不截成空串也不异常。"""
    assert split_synthesis_segments(text, budget) == [text]


@pytest.mark.parametrize("budget", [0, -1], ids=["zero", "negative"])
def test_zero_or_negative_budget_disables_splitting(budget: int) -> None:
    """预算 ≤ 0 = 不拆分（用户可关的保底语义）：超长文本也整段一次请求。"""
    text = "今天我们去挖矿吧！山那边有钻石。回来记得带火把。"
    assert split_synthesis_segments(text, budget) == [text]
