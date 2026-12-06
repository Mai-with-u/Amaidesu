"""下播整理的观众候选记忆：候选从她的回复里来、人批准才进记忆。"""

from __future__ import annotations

import asyncio
import json

import pytest

from src.agents.streamer.memory.settle import (
    SessionSettler,
)
from src.modules.llm.payload import Response
from src.modules.prompts import PromptManager
from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.models.memory import NewCueLogEntry, SettleReport
from tests.agents.streamer.settle.helpers import ended_session, make_settler, reply, speech, viewer_message
from tests.modules.llm.fakes import FakeLLMManager


async def test_viewer_candidates_are_listed_from_her_replies_and_kept_out_of_memory(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """档案那次调用顺带列候选：只认她回复真实观众弹幕的那几行，两段原话逐字核对；
    含个人信息的整条丢掉只计数；候选进待审区，不进档案行，报告里记下列了几条。"""
    session_id = await ended_session(store)
    named = await viewer_message(store, session_id, content="以后打卡就说麦麦早吧", message_id="m1")
    await speech(store, session_id, "好呀就这么定了", reply_to_message_id="m1", timestamp_ms=1_100)
    await viewer_message(store, session_id, content="我住在幸福小区三栋", message_id="m2")
    await speech(store, session_id, "记住啦", reply_to_message_id="m2", timestamp_ms=1_200)
    await viewer_message(store, session_id, content="叫它年糕", message_id="m3", simulated=True)
    await speech(store, session_id, "年糕也行", reply_to_message_id="m3", timestamp_ms=1_300)

    llm = reply(
        '{"archive": [], "viewer_candidates": ['
        '{"line": 1, "title": "和观众3一起把打卡口号定成麦麦早", "word": "麦麦早", "viewer_quote": "打卡就说麦麦早",'
        ' "quote": "就这么定了"},'
        '{"line": 2, "title": "观众住哪", "word": "幸福小区", "viewer_quote": "我住在幸福小区三栋", "quote": "记住啦"},'
        '{"line": 3, "title": "狗叫年糕", "word": "年糕", "viewer_quote": "叫它年糕", "quote": "年糕也行"},'
        '{"line": 1, "title": "又列一遍麦麦早", "word": "麦麦早", "viewer_quote": "麦麦早", "quote": "好呀"}]}',
        '{"commitments": []}',
    )
    assert await make_settler(store, llm, prompt_manager).settle_session(session_id) is True

    (candidate,) = await store.viewer_candidates.list_candidates()
    assert (candidate.title, candidate.viewer_chat_id, candidate.viewer_quote, candidate.reply_quote) == (
        "和观众一起把打卡口号定成麦麦早",
        named,
        "打卡就说麦麦早",
        "就这么定了",
    ), "代号换成观众；同一行只列一条"
    assert candidate.word == "麦麦早", "核对过的名字或梗词跟着候选存下，批准后渲染原话时这一段不遮"
    assert await store.archive.list_lines(live_session_id=session_id) == [], "批准前不进档案"
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settle_report is not None
    report = SettleReport.model_validate_json(row.settle_report)
    assert (report.candidates_listed, report.candidates_personal_dropped) == ({"viewer_defined": 1}, 1)
    assert [item.reason for item in report.unregistered if item.kind == "candidate"] == [
        "引用的不是她回复观众弹幕的那一行"
    ], "模拟观众说的不算观众定下的"
    assert "幸福小区" not in row.settle_report, "个人信息不写进报告"


async def test_candidate_whose_name_is_not_in_the_danmaku_is_reported_not_listed(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """观众只问了"叫啥"、名字是她自己起的：名字不在那条弹幕里，代码不列，写进整理报告；
    没写名字或梗词、名字不在标题里的同样不列。名字确实出自弹幕的照常列。"""
    session_id = await ended_session(store)
    await viewer_message(store, session_id, content="那只鸭子叫啥呀", message_id="m1")
    await speech(store, session_id, "它叫布丁，我刚想的", reply_to_message_id="m1", timestamp_ms=1_100)
    await viewer_message(store, session_id, content="鹦鹉就叫阿彩吧", message_id="m2")
    await speech(store, session_id, "行，听你的", reply_to_message_id="m2", timestamp_ms=1_200)
    await viewer_message(store, session_id, content="兔子叫棉花", message_id="m3")
    await speech(store, session_id, "可以呀", reply_to_message_id="m3", timestamp_ms=1_300)
    await viewer_message(store, session_id, content="仓鼠叫团团", message_id="m4")
    await speech(store, session_id, "好", reply_to_message_id="m4", timestamp_ms=1_400)
    llm = reply(
        '{"archive": [], "viewer_candidates": ['
        '{"line": 1, "title": "和观众一起给鸭子取名布丁", "word": "布丁", "viewer_quote": "鸭子叫啥", "quote": "它叫布丁"},'
        '{"line": 2, "title": "和观众一起给鹦鹉取名阿彩", "word": "阿彩", "viewer_quote": "鹦鹉就叫阿彩", "quote": "听你的"},'
        '{"line": 3, "title": "和观众一起给兔子取名", "word": "棉花", "viewer_quote": "兔子叫棉花", "quote": "可以呀"},'
        '{"line": 4, "title": "和观众一起给仓鼠取名团团", "viewer_quote": "仓鼠叫团团", "quote": "好"}]}',
        '{"commitments": []}',
    )
    assert await make_settler(store, llm, prompt_manager).settle_session(session_id) is True

    assert [item.title for item in await store.viewer_candidates.list_candidates()] == ["和观众一起给鹦鹉取名阿彩"]
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settle_report is not None
    report = SettleReport.model_validate_json(row.settle_report)
    assert [(item.what, item.reason) for item in report.unregistered if item.kind == "candidate"] == [
        ("和观众一起给鸭子取名布丁", "名字或梗词「布丁」不在标题里，或不在第 1 行回复的那条弹幕原文里"),
        ("和观众一起给兔子取名", "名字或梗词「棉花」不在标题里，或不在第 3 行回复的那条弹幕原文里"),
        ("和观众一起给仓鼠取名团团", "没写观众定下的名字或梗词"),
    ]


async def test_resettling_after_an_approval_carries_the_viewer_line_into_the_snapshot(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """批准过候选的场次重新整理：观众定下的事行留着、接着带进重写的快照（稳定照批准时标的、不标放回），
    同一件事不再列成候选；模型这一轮又用同一句台词写的那一行不再写第二行。"""
    session_id = await ended_session(store)
    await viewer_message(store, session_id, content="猫叫芝麻吧", message_id="m1")
    await speech(store, session_id, "芝麻好听", reply_to_message_id="m1", timestamp_ms=1_100)
    await speech(store, session_id, "今天挖到铁矿了", timestamp_ms=1_200)
    candidate = (
        '"viewer_candidates": [{"line": 1, "title": "猫取名芝麻", "word": "芝麻", "viewer_quote": "猫叫芝麻",'
        ' "quote": "芝麻好听"}]'
    )
    first = reply(
        '{"archive": [{"line": 2, "title": "挖到铁矿", "quote": "挖到铁矿"}], ' + candidate + "}",
        '{"commitments": []}',
    )
    assert await make_settler(store, first, prompt_manager).settle_session(session_id) is True
    (pending,) = await store.viewer_candidates.list_candidates()
    approved = await store.viewer_candidates.approve(candidate_id=pending.id, lasting=True, at_ms=8_000)

    assert await store.memory_review.count_human_edits(live_session_id=session_id) == 0
    await store.sessions.requeue_settlement(live_session_id=session_id)
    again = reply(
        '{"archive": [{"line": 2, "title": "挖到铁矿", "quote": "挖到铁矿"},'
        ' {"line": 1, "title": "猫叫芝麻", "quote": "芝麻好听"}], ' + candidate + "}",
        '{"commitments": []}',
    )
    assert await make_settler(store, again, prompt_manager).settle_session(session_id) is True

    lines = await store.archive.list_lines(live_session_id=session_id)
    assert sorted((line.text, line.source) for line in lines) == [("挖到铁矿", "streamer"), ("猫取名芝麻", "viewer")]
    snapshot = await store.archive.get_snapshot(live_session_id=session_id)
    assert snapshot is not None
    carried = {item.line.id: (item.lasting, item.pinned) for item in snapshot.lines}
    assert carried[approved.archive_line_id or 0] == (True, False)
    assert [(item.title, item.status) for item in await store.viewer_candidates.list_candidates(status=None)] == [
        ("猫取名芝麻", "approved")
    ], "批准过的同一句不再列成待审"


@pytest.mark.parametrize("resettle", [False, True], ids=["下一场第一次整理", "同一场重新整理"])
async def test_a_candidate_approved_while_the_model_runs_still_reaches_the_new_snapshot(
    store: SQLiteDatabase, prompt_manager: PromptManager, resettle: bool
) -> None:
    """整理在调模型时人批准了一条候选：它插进了当时最新的那份快照，落库时同一事务里补进本场新快照最前面。"""
    first_id = await ended_session(store)
    await viewer_message(store, first_id, content="猫叫芝麻吧", message_id="m1")
    await speech(store, first_id, "芝麻好听", reply_to_message_id="m1", timestamp_ms=1_100)
    await speech(store, first_id, "今天挖到铁矿了", timestamp_ms=1_200)
    candidate = (
        '"viewer_candidates": [{"line": 1, "title": "猫取名芝麻", "word": "芝麻", "viewer_quote": "猫叫芝麻",'
        ' "quote": "芝麻好听"}]'
    )
    archive = '{"archive": [{"line": 2, "title": "挖到铁矿", "quote": "挖到铁矿"}], ' + candidate + "}"
    assert await make_settler(store, reply(archive, '{"commitments": []}'), prompt_manager).settle_session(first_id)
    (pending,) = await store.viewer_candidates.list_candidates()

    if resettle:
        target = first_id
        await store.sessions.requeue_settlement(live_session_id=first_id)
    else:
        target = await ended_session(store, started_at_ms=5_000_000)
        await speech(store, target, "今天去钓鱼", timestamp_ms=5_000_100)
    gate = asyncio.Event()
    llm = FakeLLMManager(
        responses=[Response(success=True, content=archive), Response(success=True, content='{"commitments": []}')],
        gate=gate,
    )
    running = asyncio.create_task(make_settler(store, llm, prompt_manager).settle_session(target))
    await llm.gate_reached.wait()
    # 模型还在跑：运营者批准了那条候选（插进当时最新的那份快照）
    approved = await store.viewer_candidates.approve(candidate_id=pending.id, lasting=True, at_ms=8_000)
    gate.set()
    assert await running is True

    snapshot = await store.archive.get_snapshot(live_session_id=target)
    assert snapshot is not None
    assert (snapshot.lines[0].line.id, snapshot.lines[0].lasting, snapshot.lines[0].pinned) == (
        approved.archive_line_id,
        True,
        False,
    ), "批准的那一行排在最前，稳定照批准时标的、不标放回"


async def test_rejected_candidates_and_archived_lines_are_not_listed_again(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    session_id = await ended_session(store)
    await viewer_message(store, session_id, content="小羊叫雪球", message_id="m1")
    await speech(store, session_id, "好，这只羊就叫雪球", reply_to_message_id="m1", timestamp_ms=1_100)
    await viewer_message(store, session_id, content="猫叫芝麻吧", message_id="m2")
    await speech(store, session_id, "芝麻好听", reply_to_message_id="m2", timestamp_ms=1_200)
    candidates = (
        '"viewer_candidates": ['
        '{"line": 1, "title": "小羊取名雪球", "word": "雪球", "viewer_quote": "小羊叫雪球", "quote": "就叫雪球"},'
        '{"line": 2, "title": "猫取名芝麻", "word": "芝麻", "viewer_quote": "猫叫芝麻", "quote": "芝麻好听"}]'
    )
    llm = reply(
        '{"archive": [{"line": 1, "title": "小羊取名雪球", "quote": "这只羊就叫雪球"}], ' + candidates + "}",
        '{"commitments": []}',
    )
    assert await make_settler(store, llm, prompt_manager).settle_session(session_id) is True
    (candidate,) = await store.viewer_candidates.list_candidates()
    assert candidate.title == "猫取名芝麻", "她自己说出来、已经写成档案的不再列"
    await store.viewer_candidates.reject(candidate_id=candidate.id, at_ms=8_000)

    # 重新整理：驳回过的同一条弹幕不再列
    await store.sessions.requeue_settlement(live_session_id=session_id)
    llm = reply('{"archive": [], ' + candidates.replace("小羊取名雪球", "给小羊起名雪球") + "}", '{"commitments": []}')
    assert await make_settler(store, llm, prompt_manager).settle_session(session_id) is True
    assert [(item.title, item.status) for item in await store.viewer_candidates.list_candidates(status=None)] == [
        ("给小羊起名雪球", "pending"),
        ("猫取名芝麻", "rejected"),
    ]


async def test_report_carries_nagging_stats_from_named_memories_and_cards(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """唠叨指标和整理一起写进报告：同一条点了两次、没人问时主动提、推出去的卡用上几张。"""
    session_id = await ended_session(store)
    promise = await store.commitments.insert_commitment(what="给小猫做个窝", quote="下次给小猫做个窝", now_ms_value=100)
    assert promise is not None
    refs = f'["约#{promise}"]'
    await speech(store, session_id, "小猫的窝还欠着呢", timestamp_ms=1_100, memory_refs=refs)
    await speech(store, session_id, "窝的事我记着呢", timestamp_ms=1_300, memory_refs=refs)
    await store.memory_cue_log.insert_entries(
        entries=[
            NewCueLogEntry(
                live_session_id=session_id,
                pushed_at_ms=1_000,
                card_kind="rule",
                commitment_id=promise,
                sources=["self"],
                self_triggered=True,
            )
        ]
    )
    await store.memory_cue_log.mark_used(live_session_id=session_id, commitment_ids=[promise], used_at_ms=1_100)
    llm = reply('{"archive": []}', '{"commitments": []}', '{"closed": []}')
    settler = SessionSettler(
        sessions_repo=store.sessions,
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        archive_repo=store.archive,
        llm_service=llm,
        prompt_manager=prompt_manager,
        clock=lambda: 7_777,
        cue_log_repo=store.memory_cue_log,
    )

    assert await settler.settle_session(session_id) is True

    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settle_report is not None
    stats = SettleReport.model_validate_json(row.settle_report).side_effects
    assert stats is not None
    # 两句都没在回应谁，那张卡又是她自己的台词触发的：两次都算没人问时主动提
    assert (stats.mentions, stats.max_per_item, stats.max_item, stats.unprompted) == (2, 2, f"约#{promise}", 2)
    assert stats.cards["rule"].pushed == 1 and stats.cards["rule"].used == 1
    assert stats.self_triggered_cards == 1


async def test_viewer_self_candidates_require_familiar_viewer_and_drop_personal_privacy(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """老观众近况提取：仅老观众标『回复老观众N』并允许进待审；新观众硬门禁拦进 unregistered；隐私词计入 personal_dropped 不落库。"""
    s1 = await ended_session(store, started_at_ms=1_000)
    familiar = await store.viewers.resolve_viewer(
        platform="bilibili",
        id_kind="account",
        external_id="u_familiar",
        user_name="阿杰",
        timestamp_ms=1_050,
        name_match_window_ms=0,
    )
    await store.execute(
        "INSERT INTO guards(live_session_id, timestamp_ms, platform, user_id, user_name, viewer_id, simulated)"
        " VALUES (?, 1100, 'bilibili', 'u_familiar', '阿杰', ?, 0)",
        (s1, familiar.viewer_id),
    )
    newcomer = await store.viewers.resolve_viewer(
        platform="bilibili",
        id_kind="account",
        external_id="u_newcomer",
        user_name="小夏",
        timestamp_ms=1_060,
        name_match_window_ms=0,
    )

    session_id = await ended_session(store, started_at_ms=50_000)
    await store.chat.insert_live_chat(
        live_session_id=session_id,
        timestamp_ms=50_100,
        sender_role="viewer",
        sender_name="阿杰",
        viewer_id=familiar.viewer_id,
        content="我平时喜欢手冲咖啡",
        message_type="danmaku",
        message_id="m_fam_ok",
    )
    await speech(store, session_id, "手冲咖啡很香呀", reply_to_message_id="m_fam_ok", timestamp_ms=50_150)

    await store.chat.insert_live_chat(
        live_session_id=session_id,
        timestamp_ms=50_200,
        sender_role="viewer",
        sender_name="小夏",
        viewer_id=newcomer.viewer_id,
        content="我周末常去攀岩",
        message_type="danmaku",
        message_id="m_new",
    )
    await speech(store, session_id, "攀岩很锻炼核心", reply_to_message_id="m_new", timestamp_ms=50_250)

    await store.chat.insert_live_chat(
        live_session_id=session_id,
        timestamp_ms=50_300,
        sender_role="viewer",
        sender_name="阿杰",
        viewer_id=familiar.viewer_id,
        content="我在软件公司写代码",
        message_type="danmaku",
        message_id="m_fam_priv",
    )
    await speech(store, session_id, "写代码注意护眼", reply_to_message_id="m_fam_priv", timestamp_ms=50_350)

    llm = reply(
        '{"archive": [], "viewer_candidates": ['
        '{"kind": "viewer_self", "line": 1, "title": "老观众1平时喜欢手冲咖啡", "word": "手冲咖啡",'
        ' "viewer_quote": "平时喜欢手冲咖啡", "quote": "手冲咖啡很香呀"},'
        '{"kind": "viewer_self", "line": 2, "title": "ta 周末常去攀岩", "word": "攀岩",'
        ' "viewer_quote": "周末常去攀岩", "quote": "攀岩很锻炼核心"},'
        '{"kind": "viewer_self", "line": 3, "title": "ta 在软件公司写代码", "word": "软件公司",'
        ' "viewer_quote": "在软件公司写代码", "quote": "写代码注意护眼"}'
        "]}",
        '{"commitments": []}',
    )
    settler = SessionSettler(
        sessions_repo=store.sessions,
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        event_repo=store.events,
        archive_repo=store.archive,
        viewer_repo=store.viewers,
        llm_service=llm,
        prompt_manager=prompt_manager,
        clock=lambda: 60_000,
    )
    assert await settler.settle_session(session_id) is True

    archive_input = llm.calls[0]["input"]
    assert "（回复老观众1「我平时喜欢手冲咖啡」）" in archive_input
    assert "（回复观众2「我周末常去攀岩」）" in archive_input

    candidates = await store.viewer_candidates.list_candidates(status=None)
    assert [(c.kind, c.title, c.viewer_id) for c in candidates] == [
        ("viewer_self", "ta 平时喜欢手冲咖啡", familiar.viewer_id)
    ]

    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settle_report is not None
    report = SettleReport.model_validate_json(row.settle_report)
    assert report.candidates_personal_dropped == 1
    assert [(u.kind, u.what) for u in report.unregistered] == [("candidate", "ta 周末常去攀岩")]


async def test_settle_viewer_names_guard_excludes_known_player_aliases(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """下播档案标题观众名护栏排除已知游戏玩家常用称呼：撞名玩家别名放行，纯观众昵称仍拦截。"""
    session_id = await ended_session(store, started_at_ms=2_000_000)
    await speech(store, session_id, "今天跟阿甲小队把仓库修好了", timestamp_ms=2_010_000)
    await speech(store, session_id, "谢谢路人观众甲提醒我们带火把", timestamp_ms=2_020_000)

    # 观众表同时登记“阿甲小队”（与游戏玩家别名撞名）和“路人观众甲”（纯观众昵称）
    await store.viewers.resolve_viewer(
        platform="bilibili",
        id_kind="account",
        external_id="v1",
        user_name="阿甲小队",
        timestamp_ms=2_005_000,
        name_match_window_ms=0,
    )
    await store.viewers.resolve_viewer(
        platform="bilibili",
        id_kind="account",
        external_id="v2",
        user_name="路人观众甲",
        timestamp_ms=2_006_000,
        name_match_window_ms=0,
    )

    player_alpha = await store.game_players.meet_player(
        game="minecraft", uuid="uuid-alpha", name="PlayerAlpha", live_session_id=session_id, at_ms=2_007_000
    )
    await store.game_players.set_aliases(player_id=player_alpha.id, aliases=["阿甲小队"])

    llm = reply(
        json.dumps(
            {
                "archive": [
                    {
                        "line": 1,
                        "title": "和阿甲小队一起修好了仓库",
                        "quote": "今天跟阿甲小队把仓库修好了",
                    },
                    {
                        "line": 2,
                        "title": "路人观众甲提醒直播间带火把",
                        "quote": "谢谢路人观众甲提醒我们带火把",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        '{"commitments": []}',
    )
    settler = SessionSettler(
        sessions_repo=store.sessions,
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        event_repo=store.events,
        archive_repo=store.archive,
        viewer_repo=store.viewers,
        game_player_repo=store.game_players,
        llm_service=llm,
        prompt_manager=prompt_manager,
        game_names_provider=lambda: ["Minecraft"],
        clock=lambda: 7_777,
    )
    assert await settler.settle_session(session_id) is True

    lines = await store.archive.list_lines(live_session_id=session_id)
    texts = [line.text for line in lines]
    assert any("阿甲小队" in text for text in texts)
    assert all("路人观众甲" not in text for text in texts)
    sess = await store.sessions.get_live_session(live_session_id=session_id)
    assert sess is not None and sess.settle_report is not None
    unregistered = json.loads(sess.settle_report)["unregistered"]
    assert any("观众昵称" in item.get("reason", "") for item in unregistered)
