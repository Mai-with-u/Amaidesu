"""下播整理核对"她说做好了"：游戏记录编号列给模型，档案与了结里的完成说法要引撑着它的记录，代码核对。

她嘴上说"门装好了"不等于游戏里真装好了；没核实到的完成说法当事实写进档案，下一场她就带着一件没发生的事
开播。所以没核实到的写成"她说……（游戏记录里没核实到）"，了结不认。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, List

import pytest

from src.agents.streamer.memory.settle import SessionSettler
from src.agents.streamer.memory.settle_proof import (
    GameRecord,
    game_records,
    infer_proof_for_claim,
    is_done_claim,
    mark_unverified,
    proof_for,
    render_records,
)
from src.modules.llm.payload import Response
from src.modules.prompts import PromptManager
from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.models.memory import PendingArchiveLine, SettleReport
from tests.modules.llm.fakes import FakeLLMManager

_MINUTE = 60_000


@pytest.mark.parametrize(
    ("text", "claimed"),
    [
        ("门装好啦，能推能关", True),
        ("钻石拿到了", True),
        ("门口那排花种下了", True),
        ("TNT 炸完啦", True),
        ("这事搞定", True),
        ("火把也插好了", True),
        ("三面墙立好了", True),
        ("钻石镐合成出来啦", True),
        ("重生点设好了", True),
        ("重生点改到矿洞啦", True),
        ("重生点换到矿洞黄床了", True),
        ("海带还没烤完", False),
        ("门没装好", False),
        ("重生点还没设好", False),
        ("打算把重生点换到矿洞", False),
        ("动力压机还没完全修好", False),
        ("打算把门装好", False),
        ("准备去拿到钻石", False),
        ("听说 Alex 把刷铁机修好了", False),
        ("明天去挖铁", False),
        ("今天好累", False),
        ("修复热力发电机燃料链路，灌注机通电出钢粉", True),
        ("四个钢锭出炉啦，手上凑够八个了！", True),
        ("拍好鸟居正面照和营地全景发群里", True),
        ("还没修复发电机", False),
        ("明天再炼四块钢锭", False),
        ("回头再发群里", False),
        ("刚打算拍好照片", False),
    ],
)
def test_done_claims_are_spotted_but_not_when_negated(text: str, claimed: bool) -> None:
    assert is_done_claim(text) is claimed


def _delegation(status: str, *, instruction: str, summary: str, ended_ms: int, game: str = "minecraft") -> Any:
    return SimpleNamespace(game=game, instruction=instruction, status=status, summary=summary, ended_ms=ended_ms)


def _event(event_type: str, message: str, at_ms: int, game: str = "minecraft") -> Any:
    return SimpleNamespace(game=game, event_type=event_type, message=message, timestamp_ms=at_ms)


def test_records_list_finished_delegations_and_successful_steps_in_time_order() -> None:
    """交付了的委派能作证，没交付的照列、标明不能作证；还没了结的不列；写着没做成的里程碑不列。"""
    records = game_records(
        [
            _event("milestone", "第 2 步（maicraft:use），用东西没有完成，需要换站位", 3 * _MINUTE),
            _event("milestone", "第 1 步（maicraft:obtain），拿到了 1 个熔炉", 2 * _MINUTE),
            _event("attention_required", "被僵尸打了一下", 2 * _MINUTE),
        ],
        [
            _delegation("succeeded", instruction="把门装上", summary="delivery: 正门装好了", ended_ms=5 * _MINUTE),
            _delegation("undelivered", instruction="种一排花", summary="停了但没交付结果", ended_ms=4 * _MINUTE),
            _delegation("closed_by_initiator", instruction="铺木地板", summary="做完了", ended_ms=6 * _MINUTE),
            _delegation("accepted", instruction="去挖铁", summary="", ended_ms=0),
        ],
    )

    assert [(record.number, record.kind, record.text, record.proves) for record in records] == [
        (1, "里程碑", "第 1 步，拿到了 1 个熔炉", True),
        (2, "委派", "委派「种一排花」停了没交付，不能作证", False),
        (3, "委派", "委派「把门装上」交付了：正门装好了", True),
        (4, "委派", "委派「铺木地板」她认定做完了，游戏那边没交付，不能作证", False),
    ]
    assert render_records(records).splitlines()[1].startswith("- 记录#1 ") and render_records([]) == ""


@pytest.mark.parametrize(
    ("message", "claim", "accepted"),
    [
        (
            "用灌注机把 4 件富集铁加煤粉做成 4 件钢粉：已把料放进冶金灌注机并启动（不等待出货，已跳过本次收货，稍后自行来取）",
            "做成 4 件钢粉",
            False,
        ),
        ("结果：出行，走到了目的地｜目的：在广场搭烧烤摊", "烧烤摊搭好了", False),
        (
            "把网络里的 4 个钢粉烧成钢锭：拿到了：这次经 smelt 拿到 4 个mekanism:ingot_steel，身上现在有 4 个",
            "四块钢锭到手了",
            True,
        ),
        (
            "结果：拿到了：这次经 smelt 拿到 4 个mekanism:ingot_steel，身上现在有 4 个｜目的：把网络里的 4 个钢粉烧成钢锭",
            "四块钢锭到手了",
            True,
        ),
        ("结果：拿到了：这次经 smelt 拿到 1 个mekanism:ingot_steel｜目的：做出四块钢锭", "四块钢锭到手了", False),
        ("结果：这次拿到 4 个mekanism:ingot_steel", "这次拿到 5 个mekanism:ingot_steel", False),
        ("结果：这次拿到 4 个mekanism:ingot_steel", "这次拿到 4 个mekanism:dust_steel", False),
        ("结果：这次拿到 4 个mekanism:ingot_steel", "这次拿到 4 个mekanism:ingot_steel", True),
        ("结果：压出了 14 块铁板", "十四块铁板到手了", True),
        ("结果：压出了 4 块铁板", "十四块铁板到手了", False),
    ],
)
def test_proof_only_uses_observed_result(message: str, claim: str, accepted: bool) -> None:
    records = game_records([_event("task_succeeded", message, 1_000)], [])
    assert (proof_for(1, records, game="minecraft", at_ms=1_001, claim_text=claim) is not None) == accepted
    assert (infer_proof_for_claim(claim, records, game="minecraft", at_ms=1_001) is not None) == accepted


def test_partial_and_zero_receipts_cannot_prove_and_block_inference() -> None:
    """只做了一半、部分拿到、产量为 0 和实际产量未知的回执不是完成证据，也不能被兜底核验选中。"""
    records = game_records(
        [
            _event(
                "task_succeeded",
                "用灌注机把富集铁灌成钢粉：冶金灌注机出口观察到新增 0 / 10 件 mekanism:dust_steel，"
                "收进背包 0 件，实际产量未知，可能已被转运",
                2 * _MINUTE,
            ),
            _event(
                "milestone",
                "看钢粉是不是已经进了 ME 网络只做了一半：部分拿到；经 ae2 拿到 4 个mekanism:dust_steel，"
                "身上现在有 4 个，还差 6 个mekanism:dust_steel",
                3 * _MINUTE,
            ),
            _event(
                "task_succeeded",
                "用灌注机把富集铁灌成钢粉：已把料放进冶金灌注机并启动（不等待出货，已跳过本次收货，稍后自行来取）",
                4 * _MINUTE,
            ),
        ],
        [],
    )

    assert [record.proves for record in records] == [False, False, False]
    assert all("不能作证" in record.text for record in records)
    assert infer_proof_for_claim("灌注机通电出钢粉", records, game="minecraft", at_ms=4 * _MINUTE) is None


def test_s95_false_completion_claims_are_not_proven_by_actual_receipts() -> None:
    """第 95 场三条误记：钢锭数量、产线通电出粉、照片并发群，都不能由已有真实回执撑住。"""
    records = game_records(
        [
            _event(
                "task_succeeded",
                "把 4 个钢粉烧成钢锭：拿到了：这次经 smelt 拿到 4 个mekanism:ingot_steel，身上现在有 8 个",
                2 * _MINUTE,
            ),
            _event(
                "milestone",
                "冶金灌注机出口观察到新增 0 / 10 件 mekanism:dust_steel，收进背包 0 件，实际产量未知",
                3 * _MINUTE,
            ),
            _event(
                "task_succeeded",
                "拍红鸟居正面：已拍摄干净截图（目标：-361, 67, 60），视角 first_person，入画：whole，"
                "保存至 photo-20261213-212626-738.jpg",
                4 * _MINUTE,
            ),
        ],
        [],
    )
    at_ms = 5 * _MINUTE
    smelt_claim = "Minecraft：钢粉产线修复后再炼四块钢锭，共八个 四个钢锭出炉啦，手上凑够八个了！"
    line_claim = "Minecraft：修复热力发电机燃料链路，灌注机通电出钢粉 通了通了！灌注机攒了十个富集铁，电是真送到了。"
    photo_claim = "Minecraft：拍好鸟居正面照和营地全景发群里 憧憬少要的那张鸟居正面照，拍好发群里了！"
    for claim in (smelt_claim, line_claim, photo_claim):
        assert is_done_claim(claim)
        assert infer_proof_for_claim(claim, records, game="minecraft", at_ms=at_ms) is None
    assert proof_for("记录#1", records, game="minecraft", at_ms=at_ms, claim_text=smelt_claim) is None
    assert proof_for("记录#3", records, game="minecraft", at_ms=at_ms, claim_text=photo_claim) is None


def test_proof_must_exist_prove_match_the_game_and_not_come_later() -> None:
    records = game_records(
        [_event("milestone", "火把插好了", 10 * _MINUTE), _event("report", "钻石挖到了", _MINUTE // 2, game="other")],
        [_delegation("succeeded", instruction="把门装上", summary="门装好了", ended_ms=_MINUTE)],
    )
    at_ms = 5 * _MINUTE

    assert proof_for("记录#1", records, game="minecraft", at_ms=at_ms) is None, "别的游戏的记录"
    assert proof_for("#2", records, game="minecraft", at_ms=at_ms) is not None
    assert proof_for("2", records, game="Minecraft", at_ms=at_ms) is not None, "游戏名不分大小写"
    assert proof_for("记录#3", records, game="minecraft", at_ms=at_ms) is None, "晚于她那句"
    assert proof_for("记录#3", records, game="minecraft", at_ms=9 * _MINUTE) is not None, "容两分钟"
    for ref in (None, "", "记录#99", "门装好那条"):
        assert proof_for(ref, records, game="minecraft", at_ms=at_ms) is None


def test_several_refs_pass_when_any_one_holds() -> None:
    """evidence 引了几条（顿号、空格隔开或 JSON 列表）时有一条撑得住就算；都撑不住才算没核实到。"""
    records = game_records(
        [_event("milestone", "火把插好了", 10 * _MINUTE), _event("report", "钻石挖到了", _MINUTE // 2, game="other")],
        [_delegation("succeeded", instruction="把门装上", summary="门装好了", ended_ms=_MINUTE)],
    )
    at_ms = 5 * _MINUTE

    for ref in ("记录#1、记录#2", "记录#3 记录#2", ["记录#1", "#2"], "#1，2"):
        held = proof_for(ref, records, game="minecraft", at_ms=at_ms)
        assert held is not None and held.number == 2, ref
    assert proof_for("记录#1、记录#3", records, game="minecraft", at_ms=at_ms) is None, "一条别的游戏、一条晚于她那句"
    assert proof_for("记录#1（23:10 交付）", records, game="other", at_ms=at_ms) is None, "认不出的那截不当编号"


def test_long_session_keeps_every_record_and_folds_consecutive_steps() -> None:
    """记录不截最近几条：长场前半段做成的也引得到。条数多时同一次执行里连续的几步并成一行，
    时刻取第一步（核对按它），显示成时段；夹着上报、步号从头开始，就是另一次执行。"""
    events = [_event("report", "开场先把正门装好了", _MINUTE)]
    for run in range(40):
        start = (10 + run * 5) * _MINUTE
        for step in range(1, 4):
            message = f"第 {step} 步（maicraft:obtain，第{run}次），拿到了 1 个 minecraft:dirt"
            events.append(_event("milestone", message, start + step * _MINUTE))
    events.append(_event("report", "最后把窗台的花种下了", 300 * _MINUTE))

    records = game_records(events, [])

    assert len(records) == 42, "开场那条上报 + 40 次执行各并成一行 + 收尾那条上报"
    assert records[0].text == "开场先把正门装好了" and records[-1].text == "最后把窗台的花种下了"
    folded = records[1]
    assert (folded.at_ms, folded.until_ms) == (11 * _MINUTE, 13 * _MINUTE) and folded.proves
    assert folded.text.startswith("连续 3 步：第 1 步，拿到了 1 个 dirt；第 2 步")
    assert "maicraft:" not in folded.text and "minecraft:" not in folded.text
    assert "- 记录#2 " in render_records(records) and "–" in render_records(records).splitlines()[2]
    assert proof_for("记录#1", records, game="minecraft", at_ms=2 * _MINUTE) is not None, "开场做成的还引得到"
    assert proof_for("记录#2", records, game="minecraft", at_ms=11 * _MINUTE) is not None, "并成一行按第一步核对"

    few = game_records(events[:7], [])
    assert [record.until_ms for record in few] == [0] * 7, "条数不多时一步一行，不并"


def test_unverified_claim_reads_as_her_words() -> None:
    assert mark_unverified("Minecraft：门口种了一排花") == "Minecraft：她说门口种了一排花（游戏记录里没核实到）"
    assert mark_unverified("窗台的花摆好了") == "她说窗台的花摆好了（游戏记录里没核实到）"


# ---------------------------------------------------------------------------
# 接进整理
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def prompt_manager() -> PromptManager:
    manager = PromptManager(auto_scan_src=True)
    manager.load_all()
    return manager


@pytest.fixture()
async def store(tmp_path: Path) -> AsyncIterator[SQLiteDatabase]:
    db = SQLiteDatabase(tmp_path / "settle_proof.db")
    await db.initialize()
    try:
        yield db
    finally:
        await db.close()


async def _scene(store: SQLiteDatabase) -> Dict[str, int]:
    """一场：派去装门交付了、派去种花停了没交付、火把的里程碑比她那句晚；三条挂游戏的旧承诺加一条唱歌的。"""
    session = await store.sessions.insert_live_session(started_at_ms=1_000, kind="live")
    await store.sessions.close_live_session(live_session_id=session, ended_at_ms=60 * _MINUTE)
    events = store.events
    for task_id, kind, text, at_ms in (
        ("d-door", "accepted", "把营地的门装上", 2 * _MINUTE),
        ("d-flower", "accepted", "在门口种一排花", 2 * _MINUTE),
        ("d-door", "succeeded", "delivery: 正门装好了，能开能关", 5 * _MINUTE),
        ("d-flower", "undelivered", "停了但没交付结果", 6 * _MINUTE),
    ):
        await events.insert_delegation_event(
            live_session_id=session, game="Minecraft", task_id=task_id, kind=kind, text=text, timestamp_ms=at_ms
        )
    await events.insert_game_event(
        live_session_id=session,
        game="Minecraft",
        event_type="milestone",
        message="火把插好了",
        timestamp_ms=30 * _MINUTE,
    )
    ids: Dict[str, int] = {"session": session}
    for key, what, game in (("door", "把营地的门装上", "Minecraft"), ("flower", "在门口种花", "Minecraft")):
        commitment = await store.commitments.insert_commitment(what=what, quote=what, game=game, now_ms_value=100)
        assert commitment is not None
        ids[key] = commitment
    song = await store.commitments.insert_commitment(what="唱那首歌", quote="下次唱那首歌", now_ms_value=100)
    assert song is not None
    ids["song"] = song
    for content, at_ms in (
        ("门装好啦，能推能关", 7 * _MINUTE),
        ("花都种好了，门口一排", 8 * _MINUTE),
        ("火把也插好了", 9 * _MINUTE),
        ("海带还没烤完，等等", 10 * _MINUTE),
        ("那首歌我是真唱不来，跟大家说声抱歉", 11 * _MINUTE),
    ):
        await store.chat.insert_live_chat(
            live_session_id=session, timestamp_ms=at_ms, sender_role="assistant", content=content, message_type="speech"
        )
    return ids


def _archive(line: int, title: str, quote: str, evidence: Any) -> Dict[str, Any]:
    return {"line": line, "title": title, "quote": quote, "game": "Minecraft", "evidence": evidence}


async def test_done_claims_need_a_game_record_in_archive_and_closures(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """引了交付了的委派的照常写；引没交付的、引比她那句晚的完成说法写成"她说……（游戏记录里没核实到）"、
    不算稳定的事，整理报告记下条数；了结时没核实到的不了结、进未登记清单。不是完成说法的、说做不到的照常。
    模型在档案与了结两次调用里都看得到编了号的游戏记录。"""
    ids = await _scene(store)
    archive = [
        _archive(1, "Minecraft：营地正门装好", "门装好啦", "记录#1"),
        {**_archive(2, "Minecraft：门口种了一排花", "花都种好了", "记录#2"), "lasting": True},
        _archive(3, "Minecraft：火把插好", "火把也插好了", "记录#3"),
        _archive(4, "Minecraft：海带还没烤完", "海带还没烤完", None),
    ]
    closed = [
        {"id": ids["door"], "line": 1, "quote": "门装好啦", "evidence": "记录#1"},
        {"id": ids["flower"], "line": 2, "quote": "花都种好了", "evidence": None},
        {"id": ids["song"], "line": 5, "quote": "那首歌我是真唱不来", "evidence": None},
    ]
    llm = FakeLLMManager(
        responses=[
            Response(success=True, content=json.dumps({"archive": archive}, ensure_ascii=False)),
            Response(success=True, content='{"commitments": []}'),
            Response(success=True, content=json.dumps({"closed": closed}, ensure_ascii=False)),
        ]
    )
    settler = SessionSettler(
        sessions_repo=store.sessions,
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        event_repo=store.events,
        archive_repo=store.archive,
        llm_service=llm,
        prompt_manager=prompt_manager,
        game_names_provider=lambda: ["Minecraft"],
        clock=lambda: 7_777,
    )

    assert await settler.settle_session(ids["session"]) is True

    for call in (llm.calls[0], llm.calls[2]):
        assert "- 记录#1 " in call["input"] and "委派「把营地的门装上」交付了：正门装好了" in call["input"]
    lines = await store.archive.list_lines(live_session_id=ids["session"])
    assert sorted(line.text for line in lines) == sorted(
        [
            "Minecraft：营地正门装好",
            "Minecraft：她说门口种了一排花（游戏记录里没核实到）",
            "Minecraft：她说火把插好（游戏记录里没核实到）",
            "Minecraft：海带还没烤完",
        ]
    )
    snapshot = await store.archive.get_snapshot(live_session_id=ids["session"])
    assert snapshot is not None
    marked = [item.lasting for item in snapshot.lines if "没核实到" in item.line.text]
    assert marked == [False, False], "模型标了稳定也不算：没核实到的不当稳定的事"
    statuses: Dict[int, str] = {}
    for key in ("door", "flower", "song"):
        row = await store.commitments.get_commitment(commitment_id=ids[key])
        assert row is not None
        statuses[ids[key]] = row.status
    assert statuses == {ids["door"]: "closed", ids["flower"]: "open", ids["song"]: "closed"}
    session = await store.sessions.get_live_session(live_session_id=ids["session"])
    assert session is not None and session.settle_report is not None
    report = SettleReport.model_validate_json(session.settle_report)
    unproven: List[str] = [item.what for item in report.unregistered if "游戏记录里没核实到" in item.reason]
    assert unproven == [f"了结 #{ids['flower']}"] and report.unverified_claims == 2


async def test_unverified_claim_cannot_be_highlight_and_session_caps_highlights_at_two(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """下播整理硬护栏：未核实到的完成说法即使模型填了 highlight:true 也强制降为 False；
    单场通过核实的 highlight:true 最多保留前 2 条，第 3 条起自动降为 False。"""
    ids = await _scene(store)
    await store.chat.insert_live_chat(
        live_session_id=ids["session"],
        timestamp_ms=12 * _MINUTE,
        sender_role="assistant",
        content="刚才过桥直接一脚踩空摔进岩浆，全直播间都在笑我",
        message_type="speech",
    )
    await store.chat.insert_live_chat(
        live_session_id=ids["session"],
        timestamp_ms=13 * _MINUTE,
        sender_role="assistant",
        content="今天和大家一起把开场暗号对上了，特别默契",
        message_type="speech",
    )
    archive = [
        # 未核实的完成说法（种花停在 undelivered）：模型硬标 highlight:true 也必须降为 False，且不占 2 条名额
        {**_archive(2, "Minecraft：门口种了一排花", "花都种好了", "记录#2"), "highlight": True},
        # 第 1 条合法名场面（有交付委派记录#1 支撑）
        {**_archive(1, "Minecraft：营地正门装好", "门装好啦", "记录#1"), "highlight": True},
        # 第 2 条合法名场面（非完成说法的翻车经历）
        {
            "line": 6,
            "title": "Minecraft：过桥踩空摔进岩浆",
            "quote": "过桥直接一脚踩空摔进岩浆",
            "game": "Minecraft",
            "highlight": True,
            "evidence": None,
        },
        # 第 3 条模型标了 highlight:true：超出单场 2 条上限，自动降为普通档案行
        {
            "line": 7,
            "title": "和观众对上开场暗号",
            "quote": "和大家一起把开场暗号对上了",
            "game": None,
            "highlight": True,
            "evidence": None,
        },
    ]
    llm = FakeLLMManager(
        responses=[
            Response(success=True, content=json.dumps({"archive": archive}, ensure_ascii=False)),
            Response(success=True, content='{"commitments": []}'),
            Response(success=True, content='{"closed": []}'),
        ]
    )
    settler = SessionSettler(
        sessions_repo=store.sessions,
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        event_repo=store.events,
        archive_repo=store.archive,
        llm_service=llm,
        prompt_manager=prompt_manager,
        game_names_provider=lambda: ["Minecraft"],
        clock=lambda: 8_888,
    )

    assert await settler.settle_session(ids["session"]) is True

    lines = await store.archive.list_lines(live_session_id=ids["session"])
    assert [(line.text, line.highlight) for line in lines] == [
        ("Minecraft：她说门口种了一排花（游戏记录里没核实到）", False),
        ("Minecraft：营地正门装好", True),
        ("Minecraft：过桥踩空摔进岩浆", True),
        ("和观众对上开场暗号", False),
    ]
    snapshot = await store.archive.get_snapshot(live_session_id=ids["session"])
    assert snapshot is not None
    assert [(item.line.text, item.highlight) for item in snapshot.lines] == [
        ("Minecraft：她说门口种了一排花（游戏记录里没核实到）", False),
        ("Minecraft：营地正门装好", True),
        ("Minecraft：过桥踩空摔进岩浆", True),
        ("和观众对上开场暗号", False),
    ]


async def test_dimension_changed_event_proves_cross_dimension_claim_in_settle(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """跨维度事件 dimension_changed 纳入可作证游戏记录，去下界/末地等完成说法不被误标未核实。"""
    records = game_records([_event("dimension_changed", "从主世界到了下界", 5 * _MINUTE)], [])
    assert [(r.number, r.kind, r.text, r.proves) for r in records] == [(1, "跨维度", "从主世界到了下界", True)]
    assert proof_for("记录#1", records, game="minecraft", at_ms=6 * _MINUTE) is not None

    session_id = await store.sessions.insert_live_session(started_at_ms=1_000, kind="live")
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=30 * _MINUTE)
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="Minecraft",
        event_type="dimension_changed",
        message="从主世界到了下界",
        timestamp_ms=5 * _MINUTE,
    )
    await store.chat.insert_live_chat(
        live_session_id=session_id,
        timestamp_ms=6 * _MINUTE,
        sender_role="assistant",
        content="终于穿过传送门来到下界啦",
        message_type="speech",
    )
    archive = [
        {
            "line": 1,
            "title": "Minecraft：抵达下界探索",
            "quote": "终于穿过传送门来到下界啦",
            "game": "Minecraft",
            "evidence": "记录#1",
        }
    ]
    llm = FakeLLMManager(
        responses=[
            Response(success=True, content=json.dumps({"archive": archive}, ensure_ascii=False)),
            Response(success=True, content='{"commitments": []}'),
        ]
    )
    settler = SessionSettler(
        sessions_repo=store.sessions,
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        event_repo=store.events,
        archive_repo=store.archive,
        llm_service=llm,
        prompt_manager=prompt_manager,
        game_names_provider=lambda: ["Minecraft"],
        clock=lambda: 9_000,
    )

    assert await settler.settle_session(session_id) is True
    assert "跨维度：从主世界到了下界" in str(llm.calls[0]["input"])
    lines = await store.archive.list_lines(live_session_id=session_id)
    assert [line.text for line in lines] == ["Minecraft：抵达下界探索"]


async def test_item_delivery_event_proves_archive_and_commitment_closure_in_settle(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """物品交付事件 item_delivery 纳入游戏记录（标签「交付」、proves=True），可撑起档案与了结旧承诺核验。"""
    records = game_records(
        [
            _event("item_delivery", "往 PlayerA 放的木桶存进了 3 个钻石", 4 * _MINUTE),
            _event("item_delivery", "朝 PlayerB 扔出钻石失败", 5 * _MINUTE),
        ],
        [],
    )
    assert [(r.number, r.kind, r.text, r.proves) for r in records] == [
        (1, "交付", "往 PlayerA 放的木桶存进了 3 个钻石", True),
    ]
    assert proof_for("记录#1", records, game="minecraft", at_ms=6 * _MINUTE) is not None

    session_id = await store.sessions.insert_live_session(started_at_ms=1_000, kind="live")
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=30 * _MINUTE)
    comm_id = await store.commitments.insert_commitment(
        what="补还 PlayerA 三颗钻石",
        quote="下次还你三颗钻石",
        game="Minecraft",
        now_ms_value=100,
    )
    assert comm_id is not None
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="Minecraft",
        event_type="item_delivery",
        message="往 PlayerA 放的木桶存进了 3 个钻石",
        timestamp_ms=4 * _MINUTE,
    )
    await store.chat.insert_live_chat(
        live_session_id=session_id,
        timestamp_ms=6 * _MINUTE,
        sender_role="assistant",
        content="三颗钻石已经放好进 PlayerA 的木桶里，这笔账搞定啦",
        message_type="speech",
    )
    archive = [
        {
            "line": 1,
            "title": "Minecraft：把三颗钻石放好进木桶",
            "quote": "三颗钻石已经放好进 PlayerA 的木桶里",
            "game": "Minecraft",
            "evidence": "记录#1",
        }
    ]
    closed = [
        {
            "id": comm_id,
            "line": 1,
            "quote": "三颗钻石已经放好进 PlayerA 的木桶里，这笔账搞定啦",
            "evidence": "记录#1",
        }
    ]
    llm = FakeLLMManager(
        responses=[
            Response(success=True, content=json.dumps({"archive": archive}, ensure_ascii=False)),
            Response(success=True, content='{"commitments": []}'),
            Response(success=True, content=json.dumps({"closed": closed}, ensure_ascii=False)),
        ]
    )
    settler = SessionSettler(
        sessions_repo=store.sessions,
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        event_repo=store.events,
        archive_repo=store.archive,
        llm_service=llm,
        prompt_manager=prompt_manager,
        game_names_provider=lambda: ["Minecraft"],
        clock=lambda: 9_500,
    )

    assert await settler.settle_session(session_id) is True
    assert "交付：往 PlayerA 放的木桶存进了 3 个钻石" in str(llm.calls[0]["input"])
    assert "交付：往 PlayerA 放的木桶存进了 3 个钻石" in str(llm.calls[2]["input"])
    lines = await store.archive.list_lines(live_session_id=session_id)
    assert [line.text for line in lines] == ["Minecraft：把三颗钻石放好进木桶"]
    comm_after = await store.commitments.get_commitment(commitment_id=comm_id)
    assert comm_after is not None and comm_after.status == "closed"


async def test_task_succeeded_proves_single_step_actions_while_bluffs_and_contradictions_stay_marked(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """单步成功事件 task_succeeded 进入记录#（含连续同文折叠），真实达成不误标、与失败矛盾或无依据吹牛仍拦截。"""
    # 连续同文单步完成自动折叠；含失败词的摘要不作证
    recs = game_records(
        [
            _event("task_succeeded", "对动力合成器使用成功，放入铁锭", 2 * _MINUTE),
            _event("task_succeeded", "对动力合成器使用成功，放入铁锭", 3 * _MINUTE),
            _event("task_succeeded", "河边钓鱼：钓到了 1 条鳕鱼", 5 * _MINUTE),
            _event("task_succeeded", "用东西失败", 6 * _MINUTE),
        ],
        [],
    )
    assert [(r.number, r.kind, r.text, r.proves, r.until_ms) for r in recs] == [
        (1, "完成", "对动力合成器使用成功，放入铁锭（共 2 次）", True, 3 * _MINUTE),
        (2, "完成", "钓到了 1 条鳕鱼", True, 0),
    ]

    # 端到端真库回归：验证高频告警不挤掉单步成功、真实成果不误标、无依据吹牛与失败矛盾仍标未核实
    session_id = await store.sessions.insert_live_session(started_at_ms=1_000, kind="live")
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=40 * _MINUTE)
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="Minecraft",
        event_type="task_succeeded",
        message="河边钓鱼：钓到了 1 条鳕鱼",
        timestamp_ms=4 * _MINUTE,
    )
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="Minecraft",
        event_type="task_succeeded",
        message="动力压机运行：压出了 4 块铁板",
        timestamp_ms=5 * _MINUTE,
    )
    # 510 条高频 attention_required 排在后面，不应把前半场的 task_succeeded 挤出核验窗口
    for idx in range(510):
        await store.events.insert_game_event(
            live_session_id=session_id,
            game="Minecraft",
            event_type="attention_required",
            message=f"战斗告警 #{idx}",
            timestamp_ms=10 * _MINUTE + idx * 1_000,
        )
    await store.events.insert_delegation_event(
        live_session_id=session_id,
        game="Minecraft",
        task_id="d-bridge",
        kind="accepted",
        text="修好北岸木桥",
        timestamp_ms=2 * _MINUTE,
    )
    await store.events.insert_delegation_event(
        live_session_id=session_id,
        game="Minecraft",
        task_id="d-bridge",
        kind="undelivered",
        text="停了但没交付结果",
        timestamp_ms=6 * _MINUTE,
    )
    for content, at_ms in (
        ("在河边钓到一条鳕鱼啦", 7 * _MINUTE),
        ("动力压机修好压出铁板啦", 8 * _MINUTE),
        ("全套下界合金甲也打造出来啦", 9 * _MINUTE),
        ("北岸木桥已经修好啦", 10 * _MINUTE),
    ):
        await store.chat.insert_live_chat(
            live_session_id=session_id,
            timestamp_ms=at_ms,
            sender_role="assistant",
            content=content,
            message_type="speech",
        )

    archive = [
        # 显式引单步成功记录#1 -> 核实通过
        {
            "line": 1,
            "title": "Minecraft：河边钓到鳕鱼",
            "quote": "在河边钓到一条鳕鱼啦",
            "game": "Minecraft",
            "evidence": "记录#1",
        },
        # 漏填 evidence，但存在同游戏更早且无矛盾的 task_succeeded（动力压机压出铁板）-> 兜底核实通过不误标
        {
            "line": 2,
            "title": "Minecraft：动力压机修好压出铁板",
            "quote": "动力压机修好压出铁板啦",
            "game": "Minecraft",
            "evidence": None,
        },
        # 纯吹牛，记录里毫无根据 -> 仍标未核实
        {
            "line": 3,
            "title": "Minecraft：打造出全套下界合金甲",
            "quote": "全套下界合金甲也打造出来啦",
            "game": "Minecraft",
            "evidence": None,
        },
        # 与未交付委派 d-bridge 矛盾 -> 仍标未核实
        {
            "line": 4,
            "title": "Minecraft：北岸木桥修好了",
            "quote": "北岸木桥已经修好啦",
            "game": "Minecraft",
            "evidence": None,
        },
    ]
    llm = FakeLLMManager(
        responses=[
            Response(success=True, content=json.dumps({"archive": archive}, ensure_ascii=False)),
            # 纯吹牛（记录里毫无根据、也没有矛盾记录）是软性未证实，进复核轮；复核判不能证明，维持存疑
            Response(success=True, content='{"reviews": [{"claim": 1, "verdict": "unproven", "evidence": null}]}'),
            Response(success=True, content='{"commitments": []}'),
        ]
    )
    settler = SessionSettler(
        sessions_repo=store.sessions,
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        event_repo=store.events,
        archive_repo=store.archive,
        llm_service=llm,
        prompt_manager=prompt_manager,
        game_names_provider=lambda: ["Minecraft"],
        clock=lambda: 9_800,
    )

    assert await settler.settle_session(session_id) is True
    assert "单步结果：钓到了 1 条鳕鱼（目的：河边钓鱼）" in str(llm.calls[0]["input"])
    assert "单步结果：压出了 4 块铁板（目的：动力压机运行）" in str(llm.calls[0]["input"])
    # 待复核清单只含软性条目（吹牛）；北岸木桥那条与未交付委派矛盾，是硬冲突不进复核
    assert "全套下界合金甲" in str(llm.calls[1]["input"]) and "北岸木桥修好了" not in str(llm.calls[1]["input"])
    lines = await store.archive.list_lines(live_session_id=session_id)
    assert [line.text for line in lines] == [
        "Minecraft：河边钓到鳕鱼",
        "Minecraft：动力压机修好压出铁板",
        "Minecraft：她说打造出全套下界合金甲（游戏记录里没核实到）",
        "Minecraft：她说北岸木桥修好了（游戏记录里没核实到）",
    ]


def test_infer_proof_rejects_broad_prefix_bluffs_and_supports_single_char_nouns_and_scoped_contradictions() -> None:
    """兜底核验不得被单个宽泛地标或修饰前缀穿透，同时正确识别单字核心物词且不被无关前缀失败记录误杀。"""
    bluff_records = game_records(
        [
            _event("task_succeeded", "营地门口采木头", 2 * _MINUTE),
            _event("milestone", "动力水车装好", 3 * _MINUTE),
            _event("dimension_changed", "从主世界到了下界", 4 * _MINUTE),
            _event("milestone", "发现下界要塞", 4 * _MINUTE + 10_000),
            _event("task_succeeded", "在矿洞采了 5 个圆石", 5 * _MINUTE),
        ],
        [],
    )
    # 宽泛前缀与单点局部重合均不可放行吹牛，且“门口”不误认作核心物词“门”
    assert (
        infer_proof_for_claim(
            "Minecraft：营地城堡盖好了 营地二楼城堡盖好了", bluff_records, game="Minecraft", at_ms=8 * _MINUTE
        )
        is None
    )
    assert (
        infer_proof_for_claim(
            "Minecraft：动力磨粉机做好了 动力磨粉机和压板机全做好了", bluff_records, game="Minecraft", at_ms=8 * _MINUTE
        )
        is None
    )
    assert (
        infer_proof_for_claim(
            "Minecraft：下界要塞刷怪笼拆完了 下界要塞刷怪笼拆完了", bluff_records, game="Minecraft", at_ms=8 * _MINUTE
        )
        is None
    )
    assert (
        infer_proof_for_claim(
            "Minecraft：矿洞里的刷怪笼和附魔台全拆完了", bluff_records, game="Minecraft", at_ms=8 * _MINUTE
        )
        is None
    )
    assert infer_proof_for_claim("门装好啦", bluff_records, game="Minecraft", at_ms=8 * _MINUTE) is None

    # 短单字核心物词（门/床/树）存在真实成功交付记录时可兜底核实
    short_noun_records = game_records(
        [
            _event("task_succeeded", "把木床摆在屋里", 2 * _MINUTE),
            _event("task_succeeded", "砍完后院橡树", 3 * _MINUTE),
        ],
        [
            _delegation(
                "succeeded",
                instruction="把营地的门装上",
                summary="delivery: 正门装好了，能开能关",
                ended_ms=4 * _MINUTE,
            )
        ],
    )
    door_hit = infer_proof_for_claim("门装好啦", short_noun_records, game="Minecraft", at_ms=6 * _MINUTE)
    assert door_hit is not None and "正门" in door_hit.text
    bed_hit = infer_proof_for_claim("床摆好了", short_noun_records, game="Minecraft", at_ms=6 * _MINUTE)
    assert bed_hit is not None and "木床" in bed_hit.text
    tree_hit = infer_proof_for_claim("树砍完了", short_noun_records, game="Minecraft", at_ms=6 * _MINUTE)
    assert tree_hit is not None and "橡树" in tree_hit.text

    # 共享宽泛前缀“动力”的不同设备失败记录，不得误杀已跑通的“动力压机”
    scoped_records = game_records(
        [
            _event("task_succeeded", "动力压机运行：压出了 4 块铁板", 5 * _MINUTE),
            _event("milestone", "北岸木桥搭好第一根柱子", 4 * _MINUTE),
        ],
        [
            _delegation("undelivered", instruction="修好动力磨粉机", summary="停了但没交付结果", ended_ms=6 * _MINUTE),
            _delegation("undelivered", instruction="修好北岸木桥", summary="停了但没交付结果", ended_ms=6 * _MINUTE),
        ],
    )
    press_hit = infer_proof_for_claim(
        "Minecraft：动力压机压出铁板 动力压机跑通压出铁板啦", scoped_records, game="Minecraft", at_ms=8 * _MINUTE
    )
    assert press_hit is not None and "压机" in press_hit.purpose and "铁板" in press_hit.result
    # 指向同一事项“北岸木桥”的后续未交付记录仍须拦截
    assert (
        infer_proof_for_claim(
            "Minecraft：北岸木桥修好了 北岸木桥已经修好啦", scoped_records, game="Minecraft", at_ms=8 * _MINUTE
        )
        is None
    )


async def test_commitment_closure_requires_explicit_evidence_and_disallows_fuzzy_inference(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """旧承诺结案严禁靠语义兜底放行：未显式填写有效 evidence 时保持 open，而档案行仍可由真实单步成功兜底核实。"""
    session_id = await store.sessions.insert_live_session(started_at_ms=1_000, kind="live")
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=30 * _MINUTE)
    comm_id = await store.commitments.insert_commitment(
        what="跑通动力压机压出铁板",
        quote="下次把动力压机跑通压出铁板",
        game="Minecraft",
        now_ms_value=100,
    )
    assert comm_id is not None
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="Minecraft",
        event_type="task_succeeded",
        message="动力压机运行：压出了 4 块铁板",
        timestamp_ms=4 * _MINUTE,
    )
    await store.chat.insert_live_chat(
        live_session_id=session_id,
        timestamp_ms=6 * _MINUTE,
        sender_role="assistant",
        content="动力压机修好压出铁板啦",
        message_type="speech",
    )
    archive = [
        {
            "line": 1,
            "title": "Minecraft：动力压机修好压出铁板",
            "quote": "动力压机修好压出铁板啦",
            "game": "Minecraft",
            "evidence": None,
        }
    ]
    closed = [
        {
            "id": comm_id,
            "line": 1,
            "quote": "动力压机修好压出铁板啦",
            "evidence": None,
        }
    ]
    llm = FakeLLMManager(
        responses=[
            Response(success=True, content=json.dumps({"archive": archive}, ensure_ascii=False)),
            Response(success=True, content='{"commitments": []}'),
            Response(success=True, content=json.dumps({"closed": closed}, ensure_ascii=False)),
        ]
    )
    settler = SessionSettler(
        sessions_repo=store.sessions,
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        event_repo=store.events,
        archive_repo=store.archive,
        llm_service=llm,
        prompt_manager=prompt_manager,
        game_names_provider=lambda: ["Minecraft"],
        clock=lambda: 9_900,
    )

    assert await settler.settle_session(session_id) is True
    lines = await store.archive.list_lines(live_session_id=session_id)
    assert [line.text for line in lines] == ["Minecraft：动力压机修好压出铁板"]
    comm_after = await store.commitments.get_commitment(commitment_id=comm_id)
    assert comm_after is not None and comm_after.status == "open"
    session = await store.sessions.get_live_session(live_session_id=session_id)
    assert session is not None and session.settle_report is not None
    report = SettleReport.model_validate_json(session.settle_report)
    assert any(item.what == f"了结 #{comm_id}" and "游戏记录里没核实到" in item.reason for item in report.unregistered)


async def test_quote_rescue_and_time_order_rebind_avoid_early_preview_line(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """同一段引文在早先出发预告与事后结果汇报两行都出现时，不得错挂早先预告行而误判记录晚于发言；
    若早先发言的引文在事件之后从未再出现，反吹牛时间序红线仍旧生效。"""
    session_id = await store.sessions.insert_live_session(started_at_ms=1_000, kind="live")
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=60 * _MINUTE)
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="Minecraft",
        event_type="milestone",
        message="矿洞宝箱获得音乐唱片",
        timestamp_ms=20 * _MINUTE,
    )
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="Minecraft",
        event_type="item_delivery",
        message="从箱子取出了 3 个钻石",
        timestamp_ms=20 * _MINUTE + 17_000,
    )
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="Minecraft",
        event_type="task_succeeded",
        message="黑曜石门框搭建完成",
        timestamp_ms=24 * _MINUTE,
    )
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="Minecraft",
        event_type="milestone",
        message="清空秘银宝箱",
        timestamp_ms=35 * _MINUTE,
    )

    chat_early_preview = await store.chat.insert_live_chat(
        live_session_id=session_id,
        timestamp_ms=11 * _MINUTE,
        sender_role="assistant",
        content="出发下矿开箱，看看能不能摸到音乐唱片、凑齐三颗钻石",
        message_type="speech",
    )
    chat_early_portal = await store.chat.insert_live_chat(
        live_session_id=session_id,
        timestamp_ms=12 * _MINUTE,
        sender_role="assistant",
        content="回头把黑曜石门框搭好准备去下界",
        message_type="speech",
    )
    chat_early_bluff = await store.chat.insert_live_chat(
        live_session_id=session_id,
        timestamp_ms=13 * _MINUTE,
        sender_role="assistant",
        content="秘银宝箱已经全部清完啦",
        message_type="speech",
    )
    await store.chat.insert_live_chat(
        live_session_id=session_id,
        timestamp_ms=19 * _MINUTE,
        sender_role="assistant",
        content="顺着矿洞继续往深处探索",
        message_type="speech",
    )
    chat_after_event = await store.chat.insert_live_chat(
        live_session_id=session_id,
        timestamp_ms=21 * _MINUTE,
        sender_role="assistant",
        content="真下矿开箱摸到音乐唱片、凑齐三颗钻石啦",
        message_type="speech",
    )
    chat_after_portal = await store.chat.insert_live_chat(
        live_session_id=session_id,
        timestamp_ms=25 * _MINUTE,
        sender_role="assistant",
        content="黑曜石门框搭好啦，随时可以点火",
        message_type="speech",
    )

    archive = [
        # 场景 1：行号偏移（填了相邻第 4 行而非第 5 行），全场检索兜底须落到事件后的第 5 行而非早 9 分钟的第 1 行
        {
            "line": 4,
            "title": "Minecraft：下矿开箱摸到音乐唱片、凑齐三颗钻石",
            "quote": "摸到音乐唱片、凑齐三颗钻石",
            "game": "Minecraft",
            "evidence": "记录#1、记录#2",
        },
        # 场景 2：模型直接填了早先预告第 2 行，但同文原话在第 6 行事后发言逐字存在且能通过核验 -> 改挂第 6 行
        {
            "line": 2,
            "title": "Minecraft：黑曜石门框搭好了",
            "quote": "黑曜石门框搭好",
            "game": "Minecraft",
            "evidence": "记录#3",
        },
        # 场景 3：早先发言原话在事件（35 分钟）后从未再次播出 -> 反吹牛红线仍拦截，保持原行并标未核实
        {
            "line": 3,
            "title": "Minecraft：秘银宝箱全部清完",
            "quote": "秘银宝箱已经全部清完啦",
            "game": "Minecraft",
            "evidence": "记录#4",
        },
    ]
    llm = FakeLLMManager(
        responses=[
            Response(success=True, content=json.dumps({"archive": archive}, ensure_ascii=False)),
            Response(success=True, content='{"commitments": []}'),
        ]
    )
    settler = SessionSettler(
        sessions_repo=store.sessions,
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        event_repo=store.events,
        archive_repo=store.archive,
        llm_service=llm,
        prompt_manager=prompt_manager,
        game_names_provider=lambda: ["Minecraft"],
        clock=lambda: 10_000,
    )

    assert await settler.settle_session(session_id) is True
    lines = await store.archive.list_lines(live_session_id=session_id)
    assert [(line.text, line.evidence_chat_id) for line in lines] == [
        ("Minecraft：下矿开箱摸到音乐唱片、凑齐三颗钻石", chat_after_event),
        ("Minecraft：黑曜石门框搭好了", chat_after_portal),
        ("Minecraft：她说秘银宝箱全部清完（游戏记录里没核实到）", chat_early_bluff),
    ]
    assert all(line.evidence_chat_id not in (chat_early_preview, chat_early_portal) for line in lines)
    session = await store.sessions.get_live_session(live_session_id=session_id)
    assert session is not None and session.settle_report is not None
    report = SettleReport.model_validate_json(session.settle_report)
    assert report.unverified_claims == 1
    assert len(report.quote_rescues) == 2
    assert any("第 5 行" in note and "非所引第 4 行" in note for note in report.quote_rescues)
    assert any("第 6 行" in note and "非所引第 2 行" in note for note in report.quote_rescues)


async def test_bed_placement_does_not_prove_respawn_change_or_overwrite_verified_home_anchor(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """只放床未睡觉不得核实换重生点，且未核实口播不得经 replace 覆盖原有已核实快照记录；同步守护提示词规则。"""
    archive_prompt = prompt_manager.render("memory_archive_system")
    assert "摆放或搭建了设施" in archive_prompt
    assert "目标状态实际生效" in archive_prompt
    assert "不同机制的独立锚点或设施记录" in archive_prompt

    commitment_prompt = prompt_manager.render("memory_commitment_system")
    assert "截至本场结束时仍然成立的公开约定" in commitment_prompt
    assert "本场内已被否决、改口或放弃的方案" in commitment_prompt

    # 纯放床记录既不能显式引用证明“换重生点/设传送家点”，也不能兜底证明；而真实躺下或入睡更新重生点的记录放行
    bed_only_records = game_records([_event("task_succeeded", "在矿洞摆下一张黄床", 4 * _MINUTE)], [])
    assert (
        proof_for(
            "记录#1",
            bed_only_records,
            game="Minecraft",
            at_ms=6 * _MINUTE,
            claim_text="Minecraft：把重生点换到矿洞黄床 重生点换到矿洞黄床啦",
        )
        is None
    )
    assert (
        proof_for(
            "记录#1",
            bed_only_records,
            game="Minecraft",
            at_ms=6 * _MINUTE,
            claim_text="Minecraft：传送家点定在矿洞",
        )
        is None
    )
    assert (
        infer_proof_for_claim(
            "Minecraft：把重生点换到矿洞黄床 重生点换到矿洞黄床啦",
            bed_only_records,
            game="Minecraft",
            at_ms=6 * _MINUTE,
        )
        is None
    )
    # 真实 SleepTask 躺床文案“躺下了”与入睡更新重生点文案均应正常通过显式引用与兜底核验
    for sleep_msg in ("在矿洞黄床躺下了", "在矿洞黄床入睡并刷新重生点"):
        sleep_records = game_records([_event("task_succeeded", sleep_msg, 4 * _MINUTE)], [])
        assert (
            proof_for(
                "记录#1",
                sleep_records,
                game="Minecraft",
                at_ms=6 * _MINUTE,
                claim_text="Minecraft：把重生点换到矿洞黄床 重生点换到矿洞黄床啦",
            )
            is not None
        ), sleep_msg
        assert (
            infer_proof_for_claim(
                "Minecraft：把重生点换到矿洞黄床 重生点换到矿洞黄床啦",
                sleep_records,
                game="Minecraft",
                at_ms=6 * _MINUTE,
            )
            is not None
        ), sleep_msg

    # 端到端下播结算：上一场已有已核实的 /sethome 营地家点；本场仅摆下黄床未睡觉，模型误用 replace 替换旧行
    s1 = await store.sessions.insert_live_session(started_at_ms=1_000, kind="live")
    c_prev = await store.chat.insert_live_chat(
        live_session_id=s1,
        timestamp_ms=2 * _MINUTE,
        sender_role="assistant",
        content="用传送家点把营地定成主家了",
        message_type="speech",
    )
    await store.sessions.close_live_session(live_session_id=s1, ended_at_ms=10 * _MINUTE)
    await store.sessions.apply_settlement(
        live_session_id=s1,
        settled_at_ms=11 * _MINUTE,
        now_ms_value=11 * _MINUTE,
        archive_lines=[
            PendingArchiveLine(
                text="Minecraft：/sethome 传送家点定在营地",
                quote="用传送家点把营地定成主家了",
                evidence_chat_id=int(c_prev),
                game="Minecraft",
                lasting=True,
                in_snapshot=True,
            )
        ],
        commitments=[],
        closures=[],
        settle_report="{}",
    )

    s2 = await store.sessions.insert_live_session(started_at_ms=20 * _MINUTE, kind="live")
    await store.sessions.close_live_session(live_session_id=s2, ended_at_ms=40 * _MINUTE)
    await store.events.insert_game_event(
        live_session_id=s2,
        game="Minecraft",
        event_type="task_succeeded",
        message="在矿洞摆下一张黄床",
        timestamp_ms=25 * _MINUTE,
    )
    await store.chat.insert_live_chat(
        live_session_id=s2,
        timestamp_ms=26 * _MINUTE,
        sender_role="assistant",
        content="黄床放下来了，重生点换到矿洞黄床啦",
        message_type="speech",
    )

    llm = FakeLLMManager(
        responses=[
            Response(
                success=True,
                content=json.dumps(
                    {
                        "previous": [
                            {
                                "old": 1,
                                "op": "replace",
                                "line": 1,
                                "title": "Minecraft：把重生点换到矿洞黄床",
                                "quote": "重生点换到矿洞黄床啦",
                                "game": "Minecraft",
                                "lasting": True,
                                # 即便模型显式引用仅放床的记录#1，也必须被状态生效门槛拦截并保住原家点
                                "evidence": "记录#1",
                            }
                        ],
                        "archive": [],
                    },
                    ensure_ascii=False,
                ),
            ),
            Response(success=True, content='{"commitments": []}'),
        ]
    )
    settler = SessionSettler(
        sessions_repo=store.sessions,
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        event_repo=store.events,
        archive_repo=store.archive,
        llm_service=llm,
        prompt_manager=prompt_manager,
        game_names_provider=lambda: ["Minecraft"],
        clock=lambda: 50 * _MINUTE,
    )

    assert await settler.settle_session(s2) is True
    snap = await store.archive.get_snapshot(live_session_id=s2)
    assert snap is not None
    # 原有的已核实 /sethome 营地家点必须被代码保护保留，不得被未核实的放床换重生点口播顶掉
    assert [item.line.text for item in snap.lines] == ["Minecraft：/sethome 传送家点定在营地"]
    session2 = await store.sessions.get_live_session(live_session_id=s2)
    assert session2 is not None and session2.settle_report is not None
    report = SettleReport.model_validate_json(session2.settle_report)
    assert any(ch.action == "refused" and "未获游戏记录核实" in ch.reason for ch in report.snapshot_changes)


def test_proof_for_rejects_unrelated_record_while_accepting_topic_overlap() -> None:
    """显式引用的记录必须与完成声明在实词骨架或核心物词上有最低重合，风马牛不相及的误引直接拦截。"""
    records = [
        GameRecord(
            number=1,
            game="Minecraft",
            at_ms=10_000,
            kind="report",
            text="把炉里的烤土豆收了并存进箱子",
            proves=True,
        ),
        GameRecord(
            number=2,
            game="Minecraft",
            at_ms=20_000,
            kind="report",
            text="在石磨下方接通红沙输出漏斗",
            proves=True,
        ),
    ]
    # 1) 显式引到风马牛不相及的烤土豆记录：哪怕时间/游戏/状态都对，也不能撑“红沙自动合成线通了”
    assert proof_for("记录#1", records, game="Minecraft", at_ms=25_000, claim_text="红沙自动合成线试跑成功") is None
    # 2) 引多个记录时跳过无关记录#1，选中同主题的记录#2
    matched = proof_for("记录#1、记录#2", records, game="Minecraft", at_ms=25_000, claim_text="红沙合成线试跑成功")
    assert matched is not None and matched.number == 2
    # 3) 单字核心物词（如“正门装好/门装好了”）匹配记录词段尾字仍放行
    door_records = [
        GameRecord(number=3, game="Minecraft", at_ms=15_000, kind="delivery", text="把正门装好了", proves=True),
    ]
    assert proof_for("记录#3", door_records, game="Minecraft", at_ms=20_000, claim_text="门装好啦") is not None
    # 4) 同词素改写（麦子/麦田共享“麦”）放行，但仅共享弱后缀（麦子/空箱子共享“子”）拦截
    wheat_records = [
        GameRecord(number=4, game="Minecraft", at_ms=16_000, kind="milestone", text="把空箱子整理好了", proves=True),
        GameRecord(number=5, game="Minecraft", at_ms=17_000, kind="milestone", text="麦田收完了", proves=True),
    ]
    assert proof_for("记录#4", wheat_records, game="Minecraft", at_ms=20_000, claim_text="麦子收完") is None
    wheat_matched = proof_for("记录#5", wheat_records, game="Minecraft", at_ms=20_000, claim_text="麦子收完")
    assert wheat_matched is not None and wheat_matched.number == 5
