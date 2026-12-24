"""交付证据口径模块的判定与文案契约，以及 task_summary 转出口径的单一来源保证。"""

from __future__ import annotations

from src.modules.storage import delivery_evidence, task_summary


def test_result_unconfirmed_rejects_partial_or_zero_results() -> None:
    assert delivery_evidence.result_unconfirmed("只做了一半：墙体还没封顶")
    assert delivery_evidence.result_unconfirmed("新增 0 个火把")
    assert delivery_evidence.result_unconfirmed("已把料放进熔炉，等待产出")
    assert not delivery_evidence.result_unconfirmed("拿到 3 个铁锭")


def test_counted_receipt_only_accepts_real_receipts() -> None:
    assert delivery_evidence.counted_receipt("拿到 12 个橡木原木") == (12, "橡木原木")
    assert delivery_evidence.counted_receipt("需要 5 个铁锭") is None
    assert delivery_evidence.counted_receipt("库存里有 8 个石头") is None
    assert delivery_evidence.counted_receipt("炼出 3 个铁锭") == (3, "铁锭")
    assert delivery_evidence.counted_receipt("烧出四块钢锭") == (4, "钢锭")
    assert delivery_evidence.counted_receipt("没有炼出 3 个铁锭") is None


def test_unproven_status_text_and_failed_word() -> None:
    assert delivery_evidence.unproven_status_text("undelivered") == "停了没交付"
    assert delivery_evidence.unproven_status_text("succeeded") == "succeeded"
    assert delivery_evidence.has_failed_word("第 3 步：失败，炉子没点着")
    assert not delivery_evidence.has_failed_word("第 3 步：炉子点着了")


def test_mark_unverified_inserts_she_said_after_game_head() -> None:
    assert delivery_evidence.mark_unverified("Minecraft：门装好了") == "Minecraft：她说门装好了（游戏记录里没核实到）"
    assert delivery_evidence.mark_unverified("门装好了") == "她说门装好了（游戏记录里没核实到）"


def test_task_summary_reexports_point_at_the_single_source() -> None:
    """goal_records 等既有调用点经 task_summary 引用判定，两者必须是同一份实现。"""
    assert task_summary.result_unconfirmed is delivery_evidence.result_unconfirmed
    assert task_summary.counted_receipt is delivery_evidence.counted_receipt
