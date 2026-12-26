"""结算证据核对三方结构：程序核对失败的完成说法按硬冲突/软性未证实分型，软性的交复核轮判记录能否证明。

硬冲突（数量不符、引用的记录不存在或不能作证）终审存疑、复核轮不可翻（防吹牛底线）；
复核轮调用失败时全部待复核条目维持存疑（降级安全）。三条曾因中文名对英文回执 ID 被错误
存疑的场106 真实成果（32 根智能线缆 / 20 个总线 / 5 块 4k 存储元件）在本流程下应转为已核实，
黄铜（声明 6 块、回执仅 2 块）应维持存疑。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, List

import pytest

from src.agents.streamer.memory.settle_proof import (
    CLAIM_HARD_CONFLICT,
    CLAIM_PROVEN,
    CLAIM_SOFT_UNPROVEN,
    game_records,
    infer_proof_outcome,
    proof_for_outcome,
    record_usable_as_evidence,
    select_prompt_records,
)
from src.modules.llm.payload import Response
from src.modules.prompts import PromptManager
from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.models.memory import SettleReport
from tests.agents.streamer.settle.helpers import make_settler
from tests.modules.llm.fakes import FakeLLMManager

_MINUTE = 60_000


def _event(event_type: str, message: str, at_ms: int, game: str = "minecraft") -> Any:
    return SimpleNamespace(game=game, event_type=event_type, message=message, timestamp_ms=at_ms)


def _delegation(status: str, *, instruction: str, summary: str, ended_ms: int, game: str = "minecraft") -> Any:
    return SimpleNamespace(game=game, instruction=instruction, status=status, summary=summary, ended_ms=ended_ms)


# ---------------------------------------------------------------------------
# 程序硬校验的分型：硬冲突与软性未证实
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ref", "claim_text"),
    [
        # 引用的记录实得数量与声明冲突（场106 黄铜：声明 6 块、回执 2 块）
        ("记录#1", "Minecraft：六块黄铜到手 六块黄铜也到手了"),
        # 引用的编号本场不存在
        ("记录#9", "Minecraft：两块黄铜到手 两块黄铜到手了"),
    ],
)
def test_proof_for_outcome_marks_receipt_conflicts_as_hard(ref: str, claim_text: str) -> None:
    records = game_records(
        [
            _event(
                "task_succeeded", "结果：拿到了：这次经 smelt 拿到 2 个create:brass_ingot，身上现在有 2 个", 8 * _MINUTE
            )
        ],
        [],
    )
    assert proof_for_outcome(ref, records, game="Minecraft", at_ms=10 * _MINUTE, claim_text=claim_text) == (
        None,
        CLAIM_HARD_CONFLICT,
    )


@pytest.mark.parametrize(
    ("ref", "claim_text", "at_ms"),
    [
        # 引用的记录写着没交付、不能作证
        ("记录#2", "Minecraft：门口种了一排花 花都种好了", 9 * _MINUTE),
        # 引用的记录晚于她那句（超出两分钟容差）
        ("记录#1", "Minecraft：火把装好了 火把也装好了", 9 * _MINUTE),
        # 引用的是另一场游戏的记录
        ("记录#3", "Minecraft：火把装好了 火把也装好了", 31 * _MINUTE),
    ],
)
def test_proof_for_outcome_marks_wrong_refs_as_hard(ref: str, claim_text: str, at_ms: int) -> None:
    records = game_records(
        [
            _event("milestone", "火把装好了", 30 * _MINUTE),
            _delegation("undelivered", instruction="种一排花", summary="停了但没交付结果", ended_ms=4 * _MINUTE),
            _event("milestone", "火把装好了", 30 * _MINUTE, game="factorio"),
        ],
        [],
    )
    assert proof_for_outcome(ref, records, game="Minecraft", at_ms=at_ms, claim_text=claim_text) == (
        None,
        CLAIM_HARD_CONFLICT,
    )


@pytest.mark.parametrize(
    ("claim_text", "message"),
    [
        # 动作与数量吻合、仅对象名中英文对不上（场106 #376 的死因形态）
        (
            "Minecraft：32根智能线缆做好 32根智能线缆都做好了",
            "结果：拿到了：这次经 craft 拿到 32 个ae2:fluix_smart_cable，身上现在有 32 个",
        ),
        # 词法无交集但数量无冲突（回执物品信息只在目的字段，场106 #375/#374 的死因形态）
        (
            "Minecraft：给憧憬交付20个总线 20个总线做齐了",
            "结果：按顺序做完了全部 4 步｜目的：给憧憬少做 10 个输入总线+10 个输出总线",
        ),
    ],
)
def test_proof_for_outcome_marks_name_gaps_as_soft(claim_text: str, message: str) -> None:
    records = game_records([_event("task_succeeded", message, 20 * _MINUTE)], [])
    assert proof_for_outcome("记录#1", records, game="Minecraft", at_ms=23 * _MINUTE, claim_text=claim_text) == (
        None,
        CLAIM_SOFT_UNPROVEN,
    )


@pytest.mark.parametrize(
    ("text", "events", "delegations", "expected"),
    [
        # 纯吹牛：记录里毫无根据也没有矛盾记录，软性未证实（复核轮判）
        (
            "Minecraft：打造出全套下界合金甲 全套下界合金甲也打造出来啦",
            [_event("task_succeeded", "河边钓鱼：钓到了 1 条鳕鱼", 2 * _MINUTE)],
            [],
            CLAIM_SOFT_UNPROVEN,
        ),
        # 有指向同一事项的未交付记录（场104 北岸木桥形态）：硬冲突
        (
            "Minecraft：北岸木桥修好了 北岸木桥已经修好啦",
            [],
            [_delegation("undelivered", instruction="修好北岸木桥", summary="停了但没交付结果", ended_ms=6 * _MINUTE)],
            CLAIM_HARD_CONFLICT,
        ),
        # 兜底匹配到的回执对象名核对不上（场106 黄铜形态）：软性未证实，数量冲突由复核轮的
        # 编号硬校验拦下（复核判证明也不采纳与声明数量不同的回执）
        (
            "Minecraft：六块黄铜到手 六块黄铜也到手了",
            [
                _event(
                    "task_succeeded",
                    "结果：拿到了：这次经 smelt 拿到 2 个create:brass_ingot，身上现在有 2 个",
                    8 * _MINUTE,
                )
            ],
            [],
            CLAIM_SOFT_UNPROVEN,
        ),
    ],
)
def test_infer_proof_outcome_types_failures(
    text: str, events: List[Any], delegations: List[Any], expected: str
) -> None:
    records = game_records(events, delegations)
    assert infer_proof_outcome(text, records, game="Minecraft", at_ms=9 * _MINUTE)[1] == expected


def test_infer_proof_outcome_proven_when_receipt_backs_the_claim() -> None:
    records = game_records(
        [_event("task_succeeded", "动力压机运行：压出了 4 块铁板", 5 * _MINUTE)],
        [],
    )
    record, verdict = infer_proof_outcome(
        "Minecraft：动力压机修好压出铁板 动力压机修好压出铁板啦", records, game="Minecraft", at_ms=8 * _MINUTE
    )
    assert verdict == CLAIM_PROVEN and record is not None and record.number == 1


def test_record_usable_as_evidence_only_checks_hard_properties() -> None:
    """复核轮给的编号只查存在/能作证/同游戏/不晚于那句；对象名是不是同一个由复核判定本身回答。"""
    records = game_records(
        [
            _event(
                "task_succeeded",
                "结果：拿到了：这次经 craft 拿到 32 个ae2:fluix_smart_cable，身上现在有 32 个",
                20 * _MINUTE,
            )
        ],
        [
            _delegation("undelivered", instruction="种一排花", summary="停了但没交付结果", ended_ms=25 * _MINUTE),
        ],
    )
    assert record_usable_as_evidence("记录#1", records, game="Minecraft", at_ms=23 * _MINUTE)
    # 编号不存在 / 记录不能作证 / 晚于她那句（容两分钟）/ 另一场游戏，都不认
    assert not record_usable_as_evidence("记录#9", records, game="Minecraft", at_ms=23 * _MINUTE)
    assert not record_usable_as_evidence("记录#2", records, game="Minecraft", at_ms=23 * _MINUTE)
    assert not record_usable_as_evidence("记录#1", records, game="Minecraft", at_ms=15 * _MINUTE)
    other_game = game_records([_event("task_succeeded", "结果：拿到了 1 个铁锭", 20 * _MINUTE, game="factorio")], [])
    assert not record_usable_as_evidence("记录#1", other_game, game="Minecraft", at_ms=23 * _MINUTE)
    # 声明报的数量与所引回执的实得数量不同：数量冲突，复核判了证明也不采纳
    brass_records = game_records(
        [
            _event(
                "task_succeeded", "结果：拿到了：这次经 smelt 拿到 2 个create:brass_ingot，身上现在有 2 个", 8 * _MINUTE
            )
        ],
        [],
    )
    assert not record_usable_as_evidence(
        "记录#1", brass_records, game="Minecraft", at_ms=10 * _MINUTE, claim_text="六块黄铜到手 六块黄铜也到手了"
    )


# ---------------------------------------------------------------------------
# 复核轮整链：场106 真实样本与硬性守卫
# ---------------------------------------------------------------------------


async def _s106_scene(store: SQLiteDatabase) -> int:
    """场106 的记录与台词素材：三条有直接回执的真成果 + 黄铜（声明 6 块、回执仅 2 块）。"""
    session_id = await store.sessions.insert_live_session(started_at_ms=1_000, kind="live")
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=40 * _MINUTE)
    receipts = (
        # 32 根智能线缆：craft 回执，物品是英文注册名
        (
            "结果：拿到了：这次经 craft 拿到 32 个ae2:fluix_smart_cable，身上现在有 32 个｜目的：给驱动器配线压智能线缆",
            20 * _MINUTE,
        ),
        # 20 个总线：sequence 全成回执，物品信息只在目的字段（中文齐全）
        ("结果：按顺序做完了全部 4 步｜目的：给憧憬少做 10 个输入总线+10 个输出总线", 21 * _MINUTE),
        # 5 块 4k 存储元件：craft 回执
        (
            "结果：拿到了：这次经 craft 拿到 5 个ae2:item_storage_cell_4k，身上现在有 5 个｜目的：把驱动器里的 1k 盘升成 4k",
            23 * _MINUTE,
        ),
        # 黄铜：只有 2 块的直接回执
        ("结果：拿到了：这次经 smelt 拿到 2 个create:brass_ingot，身上现在有 2 个｜目的：熔炼金属锭", 8 * _MINUTE),
    )
    for message, at_ms in receipts:
        await store.events.insert_game_event(
            live_session_id=session_id,
            game="Minecraft",
            event_type="task_succeeded",
            message=message,
            timestamp_ms=at_ms,
        )
    lines = (
        ("32根智能线缆都做好了，配线的料也备齐了", 23 * _MINUTE + 30_000),
        ("20个总线做齐了，全交付给憧憬了", 23 * _MINUTE + 60_000),
        ("5块4k存储元件装好了", 23 * _MINUTE + 90_000),
        ("六块黄铜也到手了", 10 * _MINUTE),
    )
    for content, at_ms in lines:
        await store.chat.insert_live_chat(
            live_session_id=session_id,
            timestamp_ms=at_ms,
            sender_role="assistant",
            content=content,
            message_type="speech",
        )
    return session_id


def _s106_archive_rows() -> List[dict[str, Any]]:
    """场106 档案行：三条真成果引各自的记录编号（新契约 evidence 必填），黄铜找不到 6 块的回执写 null。

    line 编号按台词渲染顺序（黄铜那句在 10 分钟排最前，三条成果在 23 分钟之后）；
    记录编号按回执时刻排序（黄铜 8 分钟=记录#1，线缆 20 分钟=#2，总线 21 分钟=#3，4k 23 分钟=#4）。
    """
    return [
        {
            "line": 2,
            "title": "Minecraft：32根智能线缆做好",
            "quote": "32根智能线缆都做好了",
            "game": "Minecraft",
            "evidence": "记录#2",
        },
        {
            "line": 3,
            "title": "Minecraft：给憧憬交付20个总线",
            "quote": "20个总线做齐了",
            "game": "Minecraft",
            "evidence": "记录#3",
        },
        {
            "line": 4,
            "title": "Minecraft：驱动器装了5块4k存储元件",
            "quote": "5块4k存储元件装好了",
            "game": "Minecraft",
            "evidence": "记录#4",
        },
        {
            "line": 1,
            "title": "Minecraft：六块黄铜到手",
            "quote": "六块黄铜也到手了",
            "game": "Minecraft",
            "evidence": None,
        },
    ]


_REVIEW_S106 = {
    "reviews": [
        {"claim": 1, "verdict": "proven", "evidence": "记录#2"},
        {"claim": 2, "verdict": "proven", "evidence": "记录#3"},
        {"claim": 3, "verdict": "proven", "evidence": "记录#4"},
        {"claim": 4, "verdict": "unproven", "evidence": None},
    ]
}


async def _run_settle(
    store: SQLiteDatabase, prompt_manager: PromptManager, replies: List[Response], session_id: int
) -> FakeLLMManager:
    llm = FakeLLMManager(responses=replies)
    settler = make_settler(store, llm, prompt_manager)
    assert await settler.settle_session(session_id) is True
    return llm


async def test_review_round_verifies_receipts_behind_english_item_ids(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """场106 三条真成果：程序核对因中文名对英文回执 ID 标"待复核"，复核轮判记录能证明后按已核实落库；
    黄铜声明 6 块、回执仅 2 块，复核也判不出证明，维持存疑。"""
    session_id = await _s106_scene(store)
    llm = await _run_settle(
        store,
        prompt_manager,
        [
            Response(success=True, content=json.dumps({"archive": _s106_archive_rows()}, ensure_ascii=False)),
            Response(success=True, content=json.dumps(_REVIEW_S106, ensure_ascii=False)),
            Response(success=True, content='{"commitments": []}'),
        ],
        session_id,
    )

    lines = await store.archive.list_lines(live_session_id=session_id)
    assert [line.text for line in lines] == [
        "Minecraft：32根智能线缆做好",
        "Minecraft：给憧憬交付20个总线",
        "Minecraft：驱动器装了5块4k存储元件",
        "Minecraft：她说六块黄铜到手（游戏记录里没核实到）",
    ]
    # 调用序列：整理档案 → 复核轮 → 找新承诺；全部走 settle 档位
    assert [call["method"] for call in llm.calls] == ["generate", "generate", "generate"]
    assert {call["profile"] for call in llm.calls} == {"settle"}
    # 复核上下文复用整理请求的【游戏记录】清单，待复核清单含全部软性条目
    review_prompt = llm.calls[1]["input"]
    assert "【游戏记录" in review_prompt and "【待复核的完成说法】" in review_prompt
    assert "32根智能线缆做好" in review_prompt and "给憧憬交付20个总线" in review_prompt
    assert "六块黄铜到手" in review_prompt
    session = await store.sessions.get_live_session(live_session_id=session_id)
    assert session is not None and session.settle_report is not None
    report = SettleReport.model_validate_json(session.settle_report)
    assert report.unverified_claims == 1


async def test_quantity_conflict_cannot_be_flipped_by_review(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """数量冲突的存疑不可被复核翻案：复核即便判"证明"，引用回执的实得数量与声明不同时不放行。"""
    session_id = await _s106_scene(store)
    # 复核对黄铜（声明 6 块、回执 2 块）判了"证明"并引了那条回执：程序按数量冲突拦下
    review_reply = {
        "reviews": [
            {"claim": 1, "verdict": "proven", "evidence": "记录#2"},
            {"claim": 2, "verdict": "proven", "evidence": "记录#3"},
            {"claim": 3, "verdict": "proven", "evidence": "记录#4"},
            {"claim": 4, "verdict": "proven", "evidence": "记录#1"},
        ]
    }
    await _run_settle(
        store,
        prompt_manager,
        [
            Response(success=True, content=json.dumps({"archive": _s106_archive_rows()}, ensure_ascii=False)),
            Response(success=True, content=json.dumps(review_reply, ensure_ascii=False)),
            Response(success=True, content='{"commitments": []}'),
        ],
        session_id,
    )
    lines = await store.archive.list_lines(live_session_id=session_id)
    assert [line.text for line in lines] == [
        "Minecraft：32根智能线缆做好",
        "Minecraft：给憧憬交付20个总线",
        "Minecraft：驱动器装了5块4k存储元件",
        "Minecraft：她说六块黄铜到手（游戏记录里没核实到）",
    ]


async def test_review_round_failure_keeps_every_pending_claim_unverified(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """复核轮调用失败（模型不可用）时全部待复核条目维持存疑，整理照常落库：降级安全。"""
    session_id = await _s106_scene(store)
    llm = await _run_settle(
        store,
        prompt_manager,
        [
            Response(success=True, content=json.dumps({"archive": _s106_archive_rows()}, ensure_ascii=False)),
            Response(success=False, content=None, error="复核轮不可用"),
            Response(success=True, content='{"commitments": []}'),
        ],
        session_id,
    )

    lines = await store.archive.list_lines(live_session_id=session_id)
    assert [line.text for line in lines] == [
        "Minecraft：她说32根智能线缆做好（游戏记录里没核实到）",
        "Minecraft：她说给憧憬交付20个总线（游戏记录里没核实到）",
        "Minecraft：她说驱动器装了5块4k存储元件（游戏记录里没核实到）",
        "Minecraft：她说六块黄铜到手（游戏记录里没核实到）",
    ]
    assert {call["profile"] for call in llm.calls} == {"settle"}


async def test_review_grant_with_unknown_number_stays_unverified(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """复核判了"证明"但引用的编号本场不存在：程序硬校验不放行，维持存疑（防自我放水）。"""
    session_id = await _s106_scene(store)
    review_reply = {
        "reviews": [
            {"claim": 1, "verdict": "proven", "evidence": "记录#99"},
            {"claim": 2, "verdict": "proven", "evidence": "记录#98"},
            {"claim": 3, "verdict": "proven", "evidence": "记录#97"},
        ]
    }
    await _run_settle(
        store,
        prompt_manager,
        [
            Response(success=True, content=json.dumps({"archive": _s106_archive_rows()}, ensure_ascii=False)),
            Response(success=True, content=json.dumps(review_reply, ensure_ascii=False)),
            Response(success=True, content='{"commitments": []}'),
        ],
        session_id,
    )
    lines = await store.archive.list_lines(live_session_id=session_id)
    assert [line.text for line in lines] == [
        "Minecraft：她说32根智能线缆做好（游戏记录里没核实到）",
        "Minecraft：她说给憧憬交付20个总线（游戏记录里没核实到）",
        "Minecraft：她说驱动器装了5块4k存储元件（游戏记录里没核实到）",
        "Minecraft：她说六块黄铜到手（游戏记录里没核实到）",
    ]


async def test_review_grant_with_late_record_stays_unverified(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """复核引了晚于她那句的记录：硬校验不放行，维持存疑（反吹牛时间序红线复核轮也绕不开）。"""
    session_id = await store.sessions.insert_live_session(started_at_ms=1_000, kind="live")
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=40 * _MINUTE)
    # 记录#1 早于台词（结构化核对只差对象名 → 软性），记录#2 晚于台词（复核若引它须被时间序拦住）
    for message, at_ms in (
        ("结果：拿到了：这次经 craft 拿到 32 个ae2:fluix_smart_cable，身上现在有 32 个", 20 * _MINUTE),
        ("结果：拿到了：这次经 craft 拿到 32 个ae2:fluix_smart_cable，身上现在有 32 个", 30 * _MINUTE),
    ):
        await store.events.insert_game_event(
            live_session_id=session_id,
            game="Minecraft",
            event_type="task_succeeded",
            message=message,
            timestamp_ms=at_ms,
        )
    await store.chat.insert_live_chat(
        live_session_id=session_id,
        timestamp_ms=23 * _MINUTE,
        sender_role="assistant",
        content="32根智能线缆都做好了",
        message_type="speech",
    )
    review_reply = {"reviews": [{"claim": 1, "verdict": "proven", "evidence": "记录#2"}]}
    await _run_settle(
        store,
        prompt_manager,
        [
            Response(
                success=True,
                content=json.dumps(
                    {
                        "archive": [
                            {
                                "line": 1,
                                "title": "Minecraft：32根智能线缆做好",
                                "quote": "32根智能线缆都做好了",
                                "game": "Minecraft",
                                "evidence": "记录#1",
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
            ),
            Response(success=True, content=json.dumps(review_reply, ensure_ascii=False)),
            Response(success=True, content='{"commitments": []}'),
        ],
        session_id,
    )
    lines = await store.archive.list_lines(live_session_id=session_id)
    assert [line.text for line in lines] == ["Minecraft：她说32根智能线缆做好（游戏记录里没核实到）"]


async def test_review_round_unreadable_output_stays_unverified(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """复核输出读不懂（reviews 不是列表）时全部待复核条目维持存疑。"""
    session_id = await _s106_scene(store)
    await _run_settle(
        store,
        prompt_manager,
        [
            Response(success=True, content=json.dumps({"archive": _s106_archive_rows()}, ensure_ascii=False)),
            Response(success=True, content=json.dumps({"reviews": "说不上来"}, ensure_ascii=False)),
            Response(success=True, content='{"commitments": []}'),
        ],
        session_id,
    )
    lines = await store.archive.list_lines(live_session_id=session_id)
    assert [line.text for line in lines] == [
        "Minecraft：她说32根智能线缆做好（游戏记录里没核实到）",
        "Minecraft：她说给憧憬交付20个总线（游戏记录里没核实到）",
        "Minecraft：她说驱动器装了5块4k存储元件（游戏记录里没核实到）",
        "Minecraft：她说六块黄铜到手（游戏记录里没核实到）",
    ]


async def test_review_round_verdict_unproven_stays_unverified(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """复核判"记录不能证明"的说法维持存疑：复核轮只翻它真判到证明的条目。"""
    session_id = await _s106_scene(store)
    review_reply = {
        "reviews": [
            {"claim": 1, "verdict": "unproven", "evidence": None},
            {"claim": 2, "verdict": "proven", "evidence": "记录#3"},
            {"claim": 3, "verdict": "unproven", "evidence": None},
            {"claim": 4, "verdict": "unproven", "evidence": None},
        ]
    }
    await _run_settle(
        store,
        prompt_manager,
        [
            Response(success=True, content=json.dumps({"archive": _s106_archive_rows()}, ensure_ascii=False)),
            Response(success=True, content=json.dumps(review_reply, ensure_ascii=False)),
            Response(success=True, content='{"commitments": []}'),
        ],
        session_id,
    )
    lines = await store.archive.list_lines(live_session_id=session_id)
    assert [line.text for line in lines] == [
        "Minecraft：她说32根智能线缆做好（游戏记录里没核实到）",
        "Minecraft：给憧憬交付20个总线",
        "Minecraft：她说驱动器装了5块4k存储元件（游戏记录里没核实到）",
        "Minecraft：她说六块黄铜到手（游戏记录里没核实到）",
    ]


async def test_valid_evidence_passes_hard_check_without_review(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """evidence 填了能过硬校验的编号直接落库，不进复核轮（不被复核误杀）。"""
    session_id = await store.sessions.insert_live_session(started_at_ms=1_000, kind="live")
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=30 * _MINUTE)
    for task_id, kind, text, at_ms in (
        ("d-door", "accepted", "把营地的门装上", 2 * _MINUTE),
        ("d-door", "succeeded", "delivery: 正门装好了，能开能关", 5 * _MINUTE),
    ):
        await store.events.insert_delegation_event(
            live_session_id=session_id, game="Minecraft", task_id=task_id, kind=kind, text=text, timestamp_ms=at_ms
        )
    await store.chat.insert_live_chat(
        live_session_id=session_id,
        timestamp_ms=12 * _MINUTE,
        sender_role="assistant",
        content="门装好啦，能推能关",
        message_type="speech",
    )
    llm = await _run_settle(
        store,
        prompt_manager,
        [
            Response(
                success=True,
                content=json.dumps(
                    {
                        "archive": [
                            {
                                "line": 1,
                                "title": "Minecraft：营地正门装好",
                                "quote": "门装好啦",
                                "game": "Minecraft",
                                "evidence": "记录#1",
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
            ),
            Response(success=True, content='{"commitments": []}'),
        ],
        session_id,
    )
    lines = await store.archive.list_lines(live_session_id=session_id)
    assert [line.text for line in lines] == ["Minecraft：营地正门装好"]
    # 只有整理与找承诺两笔调用：复核轮没有发生
    assert len(llm.calls) == 2


def test_inventory_total_and_new_quantity_are_different_claims() -> None:
    records = game_records(
        [_event("task_succeeded", "结果：这次经 craft 拿到 69 个ae2:silicon，身上现在有 107 个", 8 * _MINUTE)], []
    )

    def accepted(claim: str) -> bool:
        return record_usable_as_evidence("记录#1", records, game="Minecraft", at_ms=10 * _MINUTE, claim_text=claim)

    assert accepted("凑齐给同伴的107个硅")
    assert accepted("这次拿到69个硅")
    assert not accepted("这次拿到107个硅")
    assert not accepted("凑齐了108个硅")


def test_prompt_sampling_keeps_original_numbers_and_delivery() -> None:
    records = game_records(
        [
            _event("item_delivery" if i == 0 else "task_succeeded", f"交给同伴物品{i}", (i + 1) * _MINUTE)
            for i in range(10)
        ],
        [],
    )
    shown = select_prompt_records(records, [4 * _MINUTE, 10 * _MINUTE], limit=3)
    assert [r.number for r in shown] == [1, 4, 10]
    assert len(records) == 10
