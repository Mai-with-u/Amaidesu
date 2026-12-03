"""下播整理：取料、三次调用的代码校验、失败重试与整理报告。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator, List, Optional, Tuple

import pytest

from src.agents.streamer.memory.settle import (
    MAX_ATTEMPTS,
    MAX_TITLE_CHARS,
    SessionSettler,
    SettleError,
    clip_title,
    parse_json_object,
)
from src.modules.background import BackgroundTaskRegistry
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.background import BackgroundTaskChangedPayload
from src.modules.events.payloads.live import LiveEndedPayload
from src.modules.llm.payload import Response
from src.modules.prompts import PromptManager
from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.models.memory import NewCueLogEntry, PendingArchiveLine, SettleReport
from tests.agents.streamer.helpers import FakeRoundExecutor, make_streamer_agent
from tests.modules.llm.fakes import FakeLLMManager, FakeStream, chunk, engine_with, make_openai_client, usage


@pytest.fixture(scope="module")
def prompt_manager() -> PromptManager:
    manager = PromptManager(auto_scan_src=True)
    manager.load_all()
    return manager


@pytest.fixture()
async def store(tmp_path: Path):
    db = SQLiteDatabase(tmp_path / "settle.db")
    await db.initialize()
    try:
        yield db
    finally:
        await db.close()


def _settler(
    store: SQLiteDatabase,
    llm: Any,
    prompt_manager: PromptManager,
    *,
    games: Optional[List[str]] = None,
    cue_log_repo: Any = None,
    task_registry: Optional[BackgroundTaskRegistry] = None,
) -> SessionSettler:
    return SessionSettler(
        sessions_repo=store.sessions,
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        event_repo=store.events,
        archive_repo=store.archive,
        llm_service=llm,
        prompt_manager=prompt_manager,
        game_names_provider=lambda: ["Minecraft"] if games is None else games,
        task_registry=task_registry,
        clock=lambda: 7_777,
        cue_log_repo=cue_log_repo,
    )


async def _ended_session(store: SQLiteDatabase, *, kind: str = "live", started_at_ms: int = 1_000) -> int:
    session_id = await store.sessions.insert_live_session(started_at_ms=started_at_ms, kind=kind)
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=started_at_ms + 1_800_000)
    return session_id


async def _speech(
    store: SQLiteDatabase,
    session_id: int,
    content: str,
    *,
    timestamp_ms: int = 1_100,
    dropped_at_ms: Optional[int] = None,
    reply_to_message_id: Optional[str] = None,
    message_id: Optional[str] = None,
    viewer_id: Optional[int] = None,
    simulated: bool = False,
    memory_refs: Optional[str] = None,
) -> int:
    return await store.chat.insert_live_chat(
        live_session_id=session_id,
        timestamp_ms=timestamp_ms,
        sender_role="assistant",
        content=content,
        message_type="speech",
        message_id=message_id,
        reply_to_message_id=reply_to_message_id,
        dropped_at_ms=dropped_at_ms,
        viewer_id=viewer_id,
        simulated=simulated,
        memory_refs=memory_refs,
    )


async def _viewer_message(
    store: SQLiteDatabase, session_id: int, *, content: str, message_id: str, simulated: bool = False
) -> int:
    return await store.chat.insert_live_chat(
        live_session_id=session_id,
        timestamp_ms=1_050,
        sender_role="viewer",
        content=content,
        message_type="danmaku",
        message_id=message_id,
        sender_id="u1",
        sender_name="阿杰",
        viewer_id=9,
        simulated=simulated,
    )


def _reply(*contents: str) -> FakeLLMManager:
    return FakeLLMManager(responses=[Response(success=True, content=content) for content in contents])


# ---------------------------------------------------------------------------
# 正常路径
# ---------------------------------------------------------------------------


async def test_settle_writes_archive_new_commitment_and_closure(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    session_id = await _ended_session(store)
    old = await store.commitments.insert_commitment(what="继续炸 TNT", quote="下次接着炸 TNT", now_ms_value=100)
    assert old is not None
    await _speech(store, session_id, "下次接着讲那个鬼故事的结局", timestamp_ms=1_100)
    await _speech(store, session_id, "TNT 炸完啦", timestamp_ms=1_200)
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="Minecraft",
        event_type="milestone",
        message="TNT 炸完了",
        timestamp_ms=1_250,
    )

    llm = _reply(
        '{"archive": [{"line": 1, "title": "答应了讲鬼故事的结局", "quote": "下次接着讲那个鬼故事的结局"}]}',
        '{"commitments": [{"line": 1, "quote": "下次接着讲那个鬼故事的结局",'
        ' "what": "接着讲鬼故事的结局", "to": "everyone", "game": "Minecraft", "same_as": null}]}',
        '{"closed": [{"id": %d, "line": 2, "quote": "TNT 炸完啦"}]}' % old,
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True

    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settled_at_ms == 7_777 and row.settle_report is None
    lines = await store.archive.list_lines(live_session_id=session_id)
    assert [line.text for line in lines] == ["答应了讲鬼故事的结局"]
    # 原料自带小标题时不再叠一层：评测脚本（scripts/memory_eval）按同一份提示词跑
    assert llm.calls[1]["input"].count("【本场玩过的游戏】") == 1
    commitments = await store.commitments.list_commitments(statuses=["open"])
    assert [item.what for item in commitments] == ["接着讲鬼故事的结局"]
    assert commitments[0].game == "Minecraft" and commitments[0].created_session_id == session_id
    closed = await store.commitments.get_commitment(commitment_id=old)
    assert closed is not None and closed.status == "closed" and closed.close_quote == "TNT 炸完啦"
    # 三次调用各一份提示词，第三次只在本场之前有未了结承诺时才调；都走单独的整理档位
    assert [call["method"] for call in llm.calls] == ["generate", "generate", "generate"]
    assert {call["profile"] for call in llm.calls} == {"settle"}


async def test_close_call_asks_for_all_four_kinds_of_closure(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """了结那次调用的问法要列全四种了结，与了结系统提示词一致。

    只问"做完了或不做了"时，她当众坦白"那个我真弄不来"的承诺了结不了，一直留在记忆摘要里。
    """
    session_id = await _ended_session(store)
    old = await store.commitments.insert_commitment(what="画生日贺图", quote="下播给你画张生日贺图", now_ms_value=100)
    assert old is not None
    await _speech(store, session_id, "生日贺图那个我是真弄不来，跟你说声抱歉", timestamp_ms=1_100)

    llm = _reply(
        '{"archive": []}',
        '{"commitments": []}',
        '{"closed": [{"id": %d, "line": 1, "quote": "生日贺图那个我是真弄不来"}]}' % old,
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    close_prompt = llm.calls[2]["input"]
    for kind in ("做完了", "不做了", "坦白做不到", "换了个方式兑现"):
        assert kind in close_prompt
    closed = await store.commitments.get_commitment(commitment_id=old)
    assert closed is not None and closed.status == "closed"


async def test_material_numbers_lines_and_resolves_reply_target(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    session_id = await _ended_session(store)
    await _viewer_message(store, session_id, content="主播下次还炸 TNT 吗", message_id="m812")
    await _speech(store, session_id, "炸，下次接着炸", reply_to_message_id="m812")

    llm = _reply('{"archive": []}', '{"commitments": []}')
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    prompt = llm.calls[0]["input"]
    assert "#1 " in prompt and "你" in prompt
    assert "回复观众1「主播下次还炸 TNT 吗」" in prompt


# ---------------------------------------------------------------------------
# 校验：引文、游戏、对谁、不重复
# ---------------------------------------------------------------------------


async def test_quote_must_be_verbatim_else_reported(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    session_id = await _ended_session(store)
    await _speech(store, session_id, "下次接着讲那个鬼故事的结局")
    llm = _reply(
        '{"archive": [{"line": 1, "title": "改写过的话", "quote": "下次讲鬼故事"}]}',
        '{"commitments": []}',
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    assert await store.archive.list_lines(live_session_id=session_id) == []
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settle_report is not None
    report = json.loads(row.settle_report)
    assert report["unregistered"][0]["kind"] == "archive"
    assert "逐字片段" in report["unregistered"][0]["reason"]


async def test_quote_with_wrong_line_number_is_rescued_by_full_search(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """行号引错一行但引文逐字对：全场检索兜底收档，档案行记到引文实际所在的台词上，
    整理报告留痕注明实际所在行（行号系统性错位的绊线）。"""
    session_id = await _ended_session(store)
    chat_id = await _speech(store, session_id, "广场过去一看，都铺到南边了，石砖一块没缺，白操心", timestamp_ms=1_100)
    await _speech(store, session_id, "明天接着去北边铺广场", timestamp_ms=1_200)
    llm = _reply(
        '{"archive": [{"line": 2, "title": "广场铺完了", "quote": "石砖一块没缺，白操心"}]}',
        '{"commitments": []}',
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True

    lines = await store.archive.list_lines(live_session_id=session_id)
    assert [(line.text, line.quote, line.evidence_chat_id) for line in lines] == [
        ("广场铺完了", "石砖一块没缺，白操心", chat_id)
    ]
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settle_report is not None
    report = SettleReport.model_validate_json(row.settle_report)
    assert len(report.quote_rescues) == 1
    assert "第 1 行" in report.quote_rescues[0] and "非所引第 2 行" in report.quote_rescues[0]


async def test_quote_not_found_in_any_line_stays_rejected(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    """引文在哪一行都锚不回（转述的原话）照旧拒：全场检索兜底不放行伪造的引文。"""
    session_id = await _ended_session(store)
    await _speech(store, session_id, "广场过去一看，都铺到南边了，石砖一块没缺，白操心")
    llm = _reply(
        '{"archive": [{"line": 1, "title": "改写过的话", "quote": "广场已经全都铺好了"}]}',
        '{"commitments": []}',
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    assert await store.archive.list_lines(live_session_id=session_id) == []
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settle_report is not None
    report = SettleReport.model_validate_json(row.settle_report)
    assert report.unregistered and report.quote_rescues == []


async def test_quote_over_length_limit_stays_rejected(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    """超过长度上限的引文即使逐字存在于台词里也照旧拒：长度上限不因兜底放宽。"""
    session_id = await _ended_session(store)
    long_line = "广场过去一看，都铺到南边了，石砖一块没缺，白操心" + "沿路还数了一遍砖缝，" * 6
    assert len(long_line) > 80
    await _speech(store, session_id, long_line)
    llm = _reply(
        f'{{"archive": [{{"line": 1, "title": "整句全抄", "quote": "{long_line}"}}]}}',
        '{"commitments": []}',
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    assert await store.archive.list_lines(live_session_id=session_id) == []
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settle_report is not None
    report = SettleReport.model_validate_json(row.settle_report)
    assert report.unregistered and "逐字片段" in report.unregistered[0].reason
    assert report.quote_rescues == []


async def test_question_quote_found_in_another_line_stays_rejected(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """疑问句引文即使全场检索兜底找得到也照旧拒：疑问句守卫在兜底之后照常生效。"""
    session_id = await _ended_session(store)
    await _speech(store, session_id, "你们说我该不该去北边看看呢？", timestamp_ms=1_100)
    await _speech(store, session_id, "算了今天先不去", timestamp_ms=1_200)
    llm = _reply(
        '{"archive": [{"line": 2, "title": "想去北边", "quote": "该不该去北边看看呢？"}]}',
        '{"commitments": []}',
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    assert await store.archive.list_lines(live_session_id=session_id) == []
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settle_report is not None
    report = SettleReport.model_validate_json(row.settle_report)
    assert report.unregistered and "疑问句或猜测句" in report.unregistered[0].reason
    assert report.quote_rescues == []


async def test_replacement_with_wrong_line_number_is_rescued_by_full_search(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """替换旧行的新行行号引错但引文逐字对：兜底放行，替换成功并在报告留痕。"""
    await _previous_archive(store)
    session_id = await _ended_session(store, started_at_ms=5_000_000)
    chat_id = await _speech(store, session_id, "炉子点上火了，海带烤上啦", timestamp_ms=5_000_100)
    await _speech(store, session_id, "海带真香", timestamp_ms=5_000_200)
    llm = _reply(
        '{"previous": ['
        ' {"old": 1, "op": "keep"},'
        ' {"old": 2, "op": "keep"},'
        ' {"old": 3, "op": "replace", "line": 2, "title": "Minecraft：炉子点火烤海带", "quote": "炉子点上火了"}],'
        ' "archive": []}',
        '{"commitments": []}',
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True

    (replacement,) = await store.archive.list_lines(live_session_id=session_id)
    assert (replacement.text, replacement.quote, replacement.evidence_chat_id) == (
        "Minecraft：炉子点火烤海带",
        "炉子点上火了",
        chat_id,
    )
    snapshot = await store.archive.get_snapshot(live_session_id=session_id)
    assert [item.line.text for item in snapshot.lines] == [
        "Minecraft：炉子点火烤海带",
        "Minecraft：女仆取名团子",
        "Minecraft：菜地围好了",
    ]
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settle_report is not None
    report = SettleReport.model_validate_json(row.settle_report)
    assert len(report.quote_rescues) == 1 and "非所引第 2 行" in report.quote_rescues[0]


async def test_game_outside_session_is_dropped(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    session_id = await _ended_session(store)
    await _speech(store, session_id, "等我把屋顶盖完就请大家来参观")
    llm = _reply(
        '{"archive": []}',
        '{"commitments": [{"line": 1, "quote": "等我把屋顶盖完就请大家来参观",'
        ' "what": "请大家参观屋顶", "to": "everyone", "game": "不是本场玩的", "same_as": null}]}',
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    commitments = await store.commitments.list_commitments()
    assert len(commitments) == 1 and commitments[0].game is None


async def test_game_commitment_sticks_to_enabled_game_without_session_events(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """开错后马上重开的一两分钟里一条游戏事件都没记下：承诺明明是游戏里的事，挂到启用了的游戏
    Agent 上照样算数，不会因为挂不上游戏而进记忆摘要、不玩这个游戏时也被念叨。"""
    session_id = await _ended_session(store)
    await _speech(store, session_id, "这口气我记着了，下次接着救那块墓碑的女仆")
    llm = _reply(
        '{"archive": []}',
        '{"commitments": [{"line": 1, "quote": "下次接着救那块墓碑的女仆",'
        ' "what": "接着救墓碑女仆", "to": "everyone", "game": "Minecraft", "same_as": null}]}',
    )
    settler = _settler(store, llm, prompt_manager, games=["Minecraft"])

    assert await settler.settle_session(session_id) is True
    commitments = await store.commitments.list_commitments()
    assert len(commitments) == 1 and commitments[0].game == "Minecraft"


async def test_archive_and_commitments_carry_the_save_they_were_said_in(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """一场里从老档换到新档：挂游戏的档案与承诺按那句话说出口的时刻记下存档，不挂游戏的不记；
    模型看到事件标着存档、换过存档有说明、旧承诺标着挂在哪个存档。"""
    session_id = await _ended_session(store)
    old = await store.commitments.insert_commitment(
        what="把北边的桥修完",
        quote="桥我下次一定修完",
        game="Minecraft",
        save_id="a",
        save_name="老档",
        now_ms_value=100,
    )
    assert old is not None
    for at_ms, save_id, save_name, message in (
        (1_150, "a", "老档", "麦田收完了"),
        (1_500, "b", "新档", "进了新世界"),
    ):
        await store.events.insert_game_event(
            live_session_id=session_id,
            game="Minecraft",
            event_type="milestone",
            message=message,
            timestamp_ms=at_ms,
            save_id=save_id,
            save_name=save_name,
        )
    await _speech(store, session_id, "麦子全收进仓库了，一粒没剩", timestamp_ms=1_200)
    await _speech(store, session_id, "新世界出生点旁边就有村子，下回先去村里换绿宝石", timestamp_ms=1_600)
    await _speech(store, session_id, "今天的猜谜大家猜得好准", timestamp_ms=1_700)
    llm = _reply(
        '{"archive": ['
        '{"line": 1, "title": "Minecraft：麦子收完", "quote": "麦子全收进仓库了", "game": "Minecraft",'
        ' "evidence": "记录#1"},'
        '{"line": 2, "title": "Minecraft：出生点旁边有村子", "quote": "新世界出生点旁边就有村子", "game": "Minecraft「新档」"},'
        '{"line": 3, "title": "猜谜环节", "quote": "今天的猜谜大家猜得好准", "game": null}]}',
        '{"commitments": [{"line": 2, "quote": "下回先去村里换绿宝石",'
        ' "what": "去村里换绿宝石", "to": "everyone", "game": "Minecraft", "same_as": null}]}',
        '{"closed": []}',
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True

    lines = await store.archive.list_lines(live_session_id=session_id)
    assert [(line.text, line.game, line.save_id, line.save_name) for line in lines] == [
        ("Minecraft：麦子收完", "Minecraft", "a", "老档"),
        ("Minecraft：出生点旁边有村子", "Minecraft", "b", "新档"),
        ("猜谜环节", None, "", ""),
    ]
    added = [item for item in await store.commitments.list_commitments(statuses=["open"]) if item.id != old]
    assert [(item.what, item.save_id, item.save_name) for item in added] == [("去村里换绿宝石", "b", "新档")]
    commitment_prompt = llm.calls[1]["input"]
    assert "[Minecraft「老档」] 麦田收完了" in commitment_prompt
    assert "Minecraft 这一场待过不止一个存档：「老档」「新档」" in commitment_prompt
    assert (
        "#%d 「把北边的桥修完」（当初的原话「桥我下次一定修完」；挂在 Minecraft 的存档「老档」）" % old
        in commitment_prompt
    )


async def test_archive_lines_get_checked_keywords_and_places(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """模型提名触发词与地点，代码核对：触发词要在标题或原话里；地点要说到了地名、或说话时就在那里。"""
    session_id = await _ended_session(store)
    for kind, place, at_ms in (
        ("remembered", "海边营地", 1_050),
        ("near", "海边营地", 1_100),
        ("left", "海边营地", 1_400),
    ):
        await store.events.insert_place_mark(
            live_session_id=session_id, game="Minecraft", kind=kind, place=place, timestamp_ms=at_ms
        )
    await _speech(store, session_id, "灯塔终于盖好了，晚上亮起来真好看", timestamp_ms=1_200)
    await _speech(store, session_id, "回海边营地的路上捡到一只小猫", timestamp_ms=1_500)
    await _speech(store, session_id, "这只猫就叫团子吧", timestamp_ms=1_600)
    llm = _reply(
        '{"archive": ['
        '{"line": 1, "title": "Minecraft：灯塔盖好了", "quote": "灯塔终于盖好了", "game": "Minecraft",'
        ' "keywords": ["灯塔", "晚上亮", "房子"], "place": "海边营地"},'
        '{"line": 2, "title": "Minecraft：捡到小猫", "quote": "捡到一只小猫", "game": "Minecraft",'
        ' "keywords": ["小猫"], "place": "海边营地"},'
        '{"line": 3, "title": "Minecraft：猫叫团子", "quote": "这只猫就叫团子吧", "game": "Minecraft",'
        ' "keywords": ["团子"], "place": "海边营地"}]}',
        '{"commitments": []}',
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True

    lines = await store.archive.list_lines(live_session_id=session_id)
    assert [(line.text, line.keywords, line.place) for line in lines] == [
        # 说这句话时就在营地跟前；"晚上亮"只在整句台词里、"房子"哪都没有，都不在标题和原话里，丢掉
        ("Minecraft：灯塔盖好了", ["灯塔"], "海边营地"),
        # 已经离开营地，但台词里说到了这个地名
        ("Minecraft：捡到小猫", ["小猫"], "海边营地"),
        # 已经离开、也没说到地名：不挂地点
        ("Minecraft：猫叫团子", ["团子"], ""),
    ]
    assert "【本场记住的地点】\n海边营地" in llm.calls[0]["input"]


async def test_commitment_to_person_without_reply_target_is_reported(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    session_id = await _ended_session(store)
    await _speech(store, session_id, "行，下次给你盖个小房子")
    llm = _reply(
        '{"archive": []}',
        '{"commitments": [{"line": 1, "quote": "行，下次给你盖个小房子",'
        ' "what": "给 ta 盖小房子", "to": "person", "game": null, "same_as": null}]}',
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    assert await store.commitments.count_commitments() == 0
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settle_report is not None
    report = json.loads(row.settle_report)
    assert report["unregistered"][0]["kind"] == "commitment"
    assert "没有回应任何弹幕" in report["unregistered"][0]["reason"]


async def test_commitment_to_person_with_reply_binds_viewer(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    session_id = await _ended_session(store)
    await _viewer_message(store, session_id, content="能不能给我盖个小房子", message_id="m900")
    await _speech(store, session_id, "行，下次给你盖个小房子", reply_to_message_id="m900")
    llm = _reply(
        '{"archive": []}',
        '{"commitments": [{"line": 1, "quote": "行，下次给你盖个小房子",'
        ' "what": "给 ta 盖小房子", "to": "person", "game": null, "same_as": null}]}',
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    commitments = await store.commitments.list_commitments()
    assert len(commitments) == 1 and commitments[0].viewer_id == 9


async def test_same_as_void_goes_to_report_and_open_is_skipped(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    session_id = await _ended_session(store)
    voided = await store.commitments.insert_commitment(what="判过误记的事", now_ms_value=100)
    opened = await store.commitments.insert_commitment(what="还没了结的事", now_ms_value=100)
    assert voided is not None and opened is not None
    await store.commitments.void_commitment(commitment_id=voided)
    await _speech(store, session_id, "那个明天再做吧")

    llm = _reply(
        '{"archive": []}',
        '{"commitments": ['
        '{"line": 1, "quote": "那个明天再做吧", "what": "明天再做", "to": "everyone",'
        ' "game": null, "same_as": %d},'
        '{"line": 1, "quote": "那个明天再做吧", "what": "又说一遍", "to": "everyone",'
        ' "game": null, "same_as": %d}]}' % (voided, opened),
        '{"closed": []}',
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    assert await store.commitments.count_commitments() == 2  # 只多出被作废那条的墓碑与原有那条
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settle_report is not None
    report = json.loads(row.settle_report)
    assert len(report["unregistered"]) == 1
    assert "已判误记" in report["unregistered"][0]["reason"]


async def test_memory_refs_line_is_not_registered_again(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    session_id = await _ended_session(store)
    await _speech(store, session_id, "接着讲上次那个鬼故事", memory_refs='["约#5"]')
    llm = _reply(
        '{"archive": []}',
        '{"commitments": [{"line": 1, "quote": "接着讲上次那个鬼故事", "what": "讲鬼故事",'
        ' "to": "everyone", "game": null, "same_as": null}]}',
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    assert await store.commitments.count_commitments() == 0
    # 不新建，但也不静默丢：整理报告里看得见是哪一行、因为点名了哪条旧承诺
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settle_report is not None
    reasons = [item["reason"] for item in json.loads(row.settle_report)["unregistered"]]
    assert reasons == ["这一行提到了旧承诺 约#5，本场没有了结，按又提起旧事处理，未登记"]


async def test_new_way_on_a_line_naming_a_closed_commitment_is_registered(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """她当众说旧的做不到、改用新办法兑现：旧的那条本场了结，同一行里新答应的事照常登记。"""
    session_id = await _ended_session(store)
    old = await store.commitments.insert_commitment(what="画一张头像", quote="下次给你画张头像", now_ms_value=100)
    assert old is not None
    line = "头像我是真画不了，下次用方块给你拼一幅"
    await _speech(store, session_id, line, memory_refs=f'["约#{old}"]')

    llm = _reply(
        '{"archive": []}',
        '{"commitments": [{"line": 1, "quote": "下次用方块给你拼一幅", "what": "用方块拼一幅头像",'
        ' "to": "everyone", "game": null, "same_as": null}]}',
        '{"closed": [{"id": %d, "line": 1, "quote": "头像我是真画不了"}]}' % old,
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    closed = await store.commitments.get_commitment(commitment_id=old)
    assert closed is not None and closed.status == "closed"
    opened = await store.commitments.list_commitments(statuses=["open"])
    assert [item.what for item in opened] == ["用方块拼一幅头像"]


async def test_dropped_speech_is_not_material(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    session_id = await _ended_session(store)
    await _speech(store, session_id, "没送到观众面前的这句", dropped_at_ms=1_150)
    await _speech(store, session_id, "送到了的这句", timestamp_ms=1_300)
    llm = _reply(
        '{"archive": [{"line": 1, "title": "当成第 1 行", "quote": "没送到观众面前的这句"}]}',
        '{"commitments": []}',
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    prompt = llm.calls[0]["input"]
    assert "没送到观众面前的这句" not in prompt
    assert await store.archive.list_lines(live_session_id=session_id) == []


# ---------------------------------------------------------------------------
# 滚动档案快照：对上一份逐行挑留、去掉、替换，只引用原行
# ---------------------------------------------------------------------------


async def _previous_archive(store: SQLiteDatabase) -> int:
    """上一场（滚动之前的旧场次）：取了名、种了菜、炉子没点火。"""
    previous = await _ended_session(store, started_at_ms=1_000)
    for evidence, (title, quote) in enumerate(
        (
            ("Minecraft：女仆取名团子", "从今天起你就叫团子"),
            ("Minecraft：菜地围好了", "菜地我自己围的"),
            ("Minecraft：炉子还没点火", "炉子做好了还没点火"),
        ),
        start=901,
    ):
        await store.archive.insert_line(
            live_session_id=previous, text=title, quote=quote, evidence_chat_id=evidence, game="minecraft"
        )
    return previous


def _snapshot_view(snapshot: Any) -> List[Tuple[int, str, bool]]:
    return [(item.line.live_session_id, item.line.text, item.lasting) for item in snapshot.lines]


async def test_snapshot_keeps_old_rows_as_they_are_and_replaces_with_this_sessions_quote(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """名字与菜地留下（名字重标稳定），"还没点火"换成这一场原话写的新行：快照引用上一场那两行本身，
    本场名下只有替换出的新行；替换写进整理报告。"""
    previous = await _previous_archive(store)
    before = await store.archive.list_lines(live_session_id=previous)
    session_id = await _ended_session(store, started_at_ms=5_000_000)
    await _speech(store, session_id, "炉子点上火了，海带烤上啦", timestamp_ms=5_000_100)

    llm = _reply(
        '{"previous": [{"old": 1, "op": "keep", "lasting": true},'
        ' {"old": 3, "op": "replace", "line": 1, "title": "Minecraft：炉子点火烤海带", "quote": "炉子点上火了"}],'
        ' "archive": []}',
        '{"commitments": []}',
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True

    prompt = llm.calls[0]["input"]
    assert "【上一份档案】" in prompt
    assert "旧1 [上一场] Minecraft：女仆取名团子（原话「从今天起你就叫团子」；在 minecraft）" in prompt
    (replacement,) = await store.archive.list_lines(live_session_id=session_id)
    assert (replacement.text, replacement.quote) == ("Minecraft：炉子点火烤海带", "炉子点上火了")
    snapshot = await store.archive.get_snapshot(live_session_id=session_id)
    assert _snapshot_view(snapshot) == [
        (session_id, "Minecraft：炉子点火烤海带", False),
        (previous, "Minecraft：女仆取名团子", True),
        (previous, "Minecraft：菜地围好了", False),
    ]
    assert [item.line for item in snapshot.lines[1:]] == before[:2], "留下的行一个字节都不变"
    row = await store.sessions.get_live_session(live_session_id=session_id)
    report = SettleReport.model_validate_json(row.settle_report or "{}")
    assert [(change.action, change.what) for change in report.snapshot_changes] == [
        ("replace", "Minecraft：炉子还没点火")
    ]


async def test_dropping_an_old_row_needs_evidence_from_this_session(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """拿"一次性遭遇"当理由的去掉（哪怕指了本场台词）、拿"这场没提到"当理由的去掉都不采纳，
    旧行照留；理由写明了结且有本场证据的才去掉；认不出的编号也只进整理报告。"""
    await _previous_archive(store)
    session_id = await _ended_session(store, started_at_ms=5_000_000)
    await _speech(store, session_id, "那个炉子我拆了，不要了", timestamp_ms=5_000_100)
    llm = _reply(
        '{"previous": [{"old": 1, "op": "drop", "reason": "一次性遭遇", "line": 1},'
        ' {"old": 2, "op": "drop", "reason": "这场没提到", "line": 1},'
        ' {"old": 3, "op": "drop", "reason": "了结：她说炉子拆了", "line": 1}, {"old": 9, "op": "drop"}],'
        ' "archive": []}',
        '{"commitments": []}',
    )

    assert await _settler(store, llm, prompt_manager).settle_session(session_id) is True

    snapshot = await store.archive.get_snapshot(live_session_id=session_id)
    assert [item.line.text for item in snapshot.lines] == ["Minecraft：女仆取名团子", "Minecraft：菜地围好了"]
    row = await store.sessions.get_live_session(live_session_id=session_id)
    report = SettleReport.model_validate_json(row.settle_report or "{}")
    assert [(change.action, change.what) for change in report.snapshot_changes] == [
        ("refused", "Minecraft：女仆取名团子"),
        ("refused", "Minecraft：菜地围好了"),
        ("drop", "Minecraft：炉子还没点火"),
        ("refused", "旧9"),
    ]
    assert report.snapshot_changes[2].quote == "那个炉子我拆了，不要了"


async def test_thin_session_and_empty_output_keep_the_previous_snapshot(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """又薄又乱的一场，模型什么都没挑（输出里没有 previous）：上一份原样留着，一行都不少。"""
    await _previous_archive(store)
    session_id = await _ended_session(store, started_at_ms=5_000_000)
    await _speech(store, session_id, "诶又卡了，我重开一下", timestamp_ms=5_000_100)
    settler = _settler(store, _reply("{}", '{"commitments": []}'), prompt_manager)

    assert await settler.settle_session(session_id) is True
    snapshot = await store.archive.get_snapshot(live_session_id=session_id)
    assert [item.line.text for item in snapshot.lines] == [
        "Minecraft：女仆取名团子",
        "Minecraft：菜地围好了",
        "Minecraft：炉子还没点火",
    ]
    assert await store.archive.list_lines(live_session_id=session_id) == []


async def test_previous_that_is_not_a_list_fails_the_session(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """previous 不是列表按输出读不懂处理：整场不提交、重试次数加一，不写本场快照，简报仍读上一份。"""
    previous = await _previous_archive(store)
    session_id = await _ended_session(store, started_at_ms=5_000_000)
    await _speech(store, session_id, "今天就聊聊天", timestamp_ms=5_000_100)
    settler = _settler(store, _reply('{"previous": "全部", "archive": []}'), prompt_manager)

    assert await settler.settle_session(session_id) is False
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settled_at_ms is None and row.settle_attempts == 1
    assert "previous 不是列表" in (row.settle_report or "")
    assert await store.archive.get_snapshot(live_session_id=session_id) is None
    assert (await store.archive.latest_snapshot()).owner_session_id == previous


# ---------------------------------------------------------------------------
# 失败与调度
# ---------------------------------------------------------------------------


async def test_model_failure_records_attempt_and_reason(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    session_id = await _ended_session(store)
    await _speech(store, session_id, "下次接着讲那个鬼故事的结局")
    settler = _settler(store, FakeLLMManager(fail=True), prompt_manager)

    assert await settler.settle_session(session_id) is False
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None
    assert row.settled_at_ms is None and row.settle_attempts == 1
    report = json.loads(row.settle_report or "{}")
    assert "模型调用失败" in report["failure_reason"]


async def test_settle_stops_after_attempt_limit(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    session_id = await _ended_session(store)
    await _speech(store, session_id, "下次接着讲那个鬼故事的结局")
    settler = _settler(store, FakeLLMManager(fail=True), prompt_manager)

    for _ in range(MAX_ATTEMPTS):
        assert await settler.settle_session(session_id) is False
    llm_after = _settler(store, FakeLLMManager(), prompt_manager)
    assert await llm_after.settle_pending() == 0
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settle_attempts == MAX_ATTEMPTS


async def test_session_without_speech_is_settled_without_model_call(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    session_id = await _ended_session(store)
    llm = FakeLLMManager()
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    assert llm.calls == []
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settled_at_ms == 7_777


class _BrokenCueLog:
    """记忆线索记录里读出坏行（不是记忆线索的东西）：唠叨指标算到它就出错。"""

    async def list_session_entries(self, *, live_session_id: int) -> List[Any]:
        return [object()]


async def test_side_effect_metrics_failure_does_not_block_settling(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """唠叨指标算出错：本场整理照常写入（档案落库、整理完成时刻写上），报告里只是没有这一节，不记失败。"""
    session_id = await _ended_session(store)
    await _speech(store, session_id, "下次接着讲那个鬼故事的结局", timestamp_ms=1_100)
    llm = _reply(
        '{"archive": [{"line": 1, "title": "答应了讲鬼故事的结局", "quote": "下次接着讲那个鬼故事的结局"}]}',
        '{"commitments": []}',
    )
    settler = _settler(store, llm, prompt_manager, cue_log_repo=_BrokenCueLog())

    assert await settler.settle_session(session_id) is True

    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settled_at_ms == 7_777 and row.settle_attempts == 0
    assert row.settle_report is None
    assert [line.text for line in await store.archive.list_lines(live_session_id=session_id)] == [
        "答应了讲鬼故事的结局"
    ]


async def test_rehearsal_session_is_not_settled(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    session_id = await _ended_session(store, kind="rehearsal")
    await _speech(store, session_id, "彩排里说的话")
    llm = FakeLLMManager()
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is False
    assert llm.calls == []
    assert await settler.settle_pending() == 0


async def test_settling_the_same_session_twice_writes_archive_lines_once(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """同一场被整理两次（重新整理与启动补跑撞车）：第二次直接跳过，不重复写。

    已整理场次在入口按 settled_at_ms 跳过（不白跑模型调用）；即使绕过入口，
    写入侧也按"已完成"抢占挡下（written 全为 0），库里只保留第一份整理结果。
    """
    session_id = await _ended_session(store)
    await _speech(store, session_id, "下次接着讲那个鬼故事的结局")
    archive = '{"archive": [{"line": 1, "title": "答应了讲鬼故事的结局", "quote": "下次接着讲那个鬼故事的结局"}]}'
    llm = _reply(archive, '{"commitments": []}', archive, '{"commitments": []}')
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    assert [line.text for line in await store.archive.list_lines(live_session_id=session_id)] == [
        "答应了讲鬼故事的结局"
    ]

    assert await settler.settle_session(session_id) is False, "已整理场次应直接跳过"
    lines = await store.archive.list_lines(live_session_id=session_id)
    assert [line.text for line in lines] == ["答应了讲鬼故事的结局"], "重复整理不重复写档案行"
    assert await store.commitments.count_commitments() == 0
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settled_at_ms == 7_777 and row.settle_report is None


# ---------------------------------------------------------------------------
# JSON 解析
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        '{"archive": []}',
        '好的，给你结果：\n{"archive": []}',
        '\n```json\n{"archive": []}\n```\n',
    ],
)
def test_parse_json_object_tolerates_preamble_and_fences(text: str) -> None:
    assert parse_json_object(text) == {"archive": []}


@pytest.mark.parametrize("text", ["", "没有对象", "{不是合法 JSON}"])
def test_parse_json_object_rejects_unreadable(text: str) -> None:
    with pytest.raises(SettleError):
        parse_json_object(text)


# ---------------------------------------------------------------------------
# 编号写法、引文口径与重跑替换
# ---------------------------------------------------------------------------


async def test_same_as_accepts_hashed_commitment_refs_and_reports_unreadable(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """模型把旧承诺编号照抄成 约#N / #N 都要认；档#N 与乱写进未登记清单，不悄悄忽略。"""
    session_id = await _ended_session(store)
    opened = await store.commitments.insert_commitment(what="还没了结的事", now_ms_value=100)
    voided = await store.commitments.insert_commitment(what="判过误记的事", now_ms_value=100)
    assert opened is not None and voided is not None
    await store.commitments.void_commitment(commitment_id=voided)
    await _speech(store, session_id, "那个明天再做吧")

    llm = _reply(
        '{"archive": []}',
        '{"commitments": ['
        '{"line": 1, "quote": "那个明天再做吧", "what": "又说一遍作废的", "to": "everyone",'
        ' "game": null, "same_as": "约#%d"},'
        '{"line": 1, "quote": "那个明天再做吧", "what": "又说一遍没做完的", "to": "everyone",'
        ' "game": null, "same_as": "#%d"},'
        '{"line": 1, "quote": "那个明天再做吧", "what": "档案编号误填", "to": "everyone",'
        ' "game": null, "same_as": "档#%d"},'
        '{"line": 1, "quote": "那个明天再做吧", "what": "乱填编号", "to": "everyone",'
        ' "game": null, "same_as": "乱写"}]}' % (voided, opened, opened),
        '{"closed": []}',
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    assert await store.commitments.count_commitments() == 2, "已判误记与又说一遍都不该新建承诺"
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settle_report is not None
    reasons = [item["reason"] for item in json.loads(row.settle_report)["unregistered"]]
    assert any("已判误记" in reason for reason in reasons)
    assert sum("认不出" in reason for reason in reasons) == 2


async def test_closure_accepts_hashed_refs_and_reports_unreadable(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    session_id = await _ended_session(store)
    first = await store.commitments.insert_commitment(what="旧的 A", now_ms_value=100)
    second = await store.commitments.insert_commitment(what="旧的 B", now_ms_value=100)
    third = await store.commitments.insert_commitment(what="旧的 C", now_ms_value=100)
    assert first is not None and second is not None and third is not None
    await _speech(store, session_id, "TNT 炸完啦")

    llm = _reply(
        '{"archive": []}',
        '{"commitments": []}',
        '{"closed": ['
        '{"id": "约#%d", "line": 1, "quote": "TNT 炸完啦"},'
        '{"id": "#%d", "line": 1, "quote": "TNT 炸完啦"},'
        '{"id": "档#%d", "line": 1, "quote": "TNT 炸完啦"},'
        '{"id": "乱写", "line": 1, "quote": "TNT 炸完啦"}]}' % (first, second, third),
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    assert (await store.commitments.get_commitment(commitment_id=first)).status == "closed"
    assert (await store.commitments.get_commitment(commitment_id=second)).status == "closed"
    assert (await store.commitments.get_commitment(commitment_id=third)).status == "open", "认不出的编号不能乱指"
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settle_report is not None
    reasons = [item["reason"] for item in json.loads(row.settle_report)["unregistered"]]
    assert sum("认不出" in reason for reason in reasons) == 2


async def test_empty_literal_same_as_and_hashed_line_still_register(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """same_as 写成 "无" / "null" 按没填处理，照常登记新承诺；台词编号照抄成 "#1" 也认。

    给模型的台词逐行写作 #N，模型常把编号原样抄回；"不是同一件事"也常写成字符串。
    这两种写法以前分别会让承诺进未登记清单、被当成"引用的不是本场台词"。
    """
    session_id = await _ended_session(store)
    await _speech(store, session_id, "下次接着讲鬼故事")
    await _speech(store, session_id, "改天给大家唱首歌", timestamp_ms=1_200)

    llm = _reply(
        '{"archive": []}',
        '{"commitments": ['
        '{"line": "#1", "quote": "下次接着讲鬼故事", "what": "接着讲鬼故事", "to": "everyone",'
        ' "game": null, "same_as": "无"},'
        '{"line": 2, "quote": "改天给大家唱首歌", "what": "给大家唱首歌", "to": "everyone",'
        ' "game": null, "same_as": "null"}]}',
        '{"closed": []}',
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    rows = await store.commitments.list_commitments(statuses=["open"])
    assert sorted(row.what for row in rows) == ["接着讲鬼故事", "给大家唱首歌"]
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settle_report is None, "两条都正常登记，不该有未登记清单"


async def test_quote_accepts_compressed_whitespace(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    """给模型看的是压缩空白后的台词，模型照抄压缩文本也要通过逐字引文校验。"""
    session_id = await _ended_session(store)
    await _speech(store, session_id, "下次   接着讲那个鬼故事的结局\n讲完再睡")

    llm = _reply(
        '{"archive": [{"line": 1, "title": "讲完鬼故事", "quote": "下次 接着讲那个鬼故事的结局"}]}',
        '{"commitments": [{"line": 1, "quote": "下次 接着讲那个鬼故事的结局",'
        ' "what": "讲完鬼故事", "to": "everyone", "game": null, "same_as": null}]}',
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    assert [line.text for line in await store.archive.list_lines(live_session_id=session_id)] == ["讲完鬼故事"]
    assert await store.commitments.count_commitments(statuses=["open"]) == 1


async def test_requeued_session_replaces_archive_and_commitments(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    session_id = await _ended_session(store)
    await _speech(store, session_id, "下次接着讲鬼故事", timestamp_ms=1_100)
    await _speech(store, session_id, "下次一起盖房子", timestamp_ms=1_200)
    llm = _reply(
        '{"archive": [{"line": 1, "title": "旧档案", "quote": "下次接着讲鬼故事"}]}',
        '{"commitments": [{"line": 1, "quote": "下次接着讲鬼故事", "what": "讲鬼故事",'
        ' "to": "everyone", "game": null, "same_as": null}]}',
        '{"archive": [{"line": 2, "title": "新档案", "quote": "下次一起盖房子"}]}',
        '{"commitments": [{"line": 2, "quote": "下次一起盖房子", "what": "盖房子",'
        ' "to": "everyone", "game": null, "same_as": null}]}',
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    assert await store.sessions.requeue_settlement(live_session_id=session_id)
    assert await settler.settle_session(session_id) is True

    lines = await store.archive.list_lines(live_session_id=session_id)
    assert [line.text for line in lines] == ["新档案"], "重新整理应整场替换档案行"
    open_whats = [row.what for row in await store.commitments.list_commitments(statuses=["open"])]
    assert open_whats == ["盖房子"], "本场上次登记且未了结的承诺应被替换，不重复登记"


async def test_type_change_during_settle_discards_result(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    """整理途中场次被改成彩排：写入侧复核类型，整场结果作废，不记为整理失败。"""
    session_id = await _ended_session(store)
    await _speech(store, session_id, "下次接着讲鬼故事")
    gate = asyncio.Event()
    llm = FakeLLMManager(response=Response(success=True, content='{"archive": []}'), gate=gate)
    settler = _settler(store, llm, prompt_manager)

    task = asyncio.create_task(settler.settle_session(session_id))
    await llm.gate_reached.wait()
    await store.sessions.set_live_session_kind_with_ledger(
        live_session_id=session_id, kind="rehearsal", updated_at_ms=2_000
    )
    gate.set()

    assert await task is False
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.kind == "rehearsal" and row.settled_at_ms is None
    assert await store.archive.list_lines(live_session_id=session_id) == []
    assert await store.commitments.count_commitments() == 0


# ---------------------------------------------------------------------------
# 并发、等待与调度
# ---------------------------------------------------------------------------


async def test_concurrent_settles_of_same_session_share_model_calls(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    session_id = await _ended_session(store)
    await _speech(store, session_id, "下次接着讲鬼故事")
    gate = asyncio.Event()
    llm = FakeLLMManager(response=Response(success=True, content='{"archive": []}'), gate=gate)
    settler = _settler(store, llm, prompt_manager)

    first = asyncio.create_task(settler.settle_session(session_id))
    await llm.gate_reached.wait()
    second = asyncio.create_task(settler.settle_session(session_id))
    await asyncio.sleep(0)
    gate.set()

    assert await asyncio.gather(first, second) == [True, True]
    assert len(llm.calls) == 2, "同一场的并发整理应共享同一串模型调用（档案 + 承诺各一次）"


async def test_wait_settled_joins_inflight_and_returns_false_when_idle(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    session_id = await _ended_session(store)
    await _speech(store, session_id, "下次接着讲鬼故事")
    gate = asyncio.Event()
    llm = FakeLLMManager(response=Response(success=True, content='{"archive": []}'), gate=gate)
    settler = _settler(store, llm, prompt_manager)

    assert await settler.wait_settled(session_id) is False, "没有在途整理时立即返回"

    task = asyncio.create_task(settler.settle_session(session_id))
    await llm.gate_reached.wait()
    waiter = asyncio.create_task(settler.wait_settled(session_id))
    await asyncio.sleep(0)
    gate.set()

    assert await waiter is True
    assert await task is True


async def test_settle_pending_orders_by_start_time_and_continues_after_failure(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    later = await _ended_session(store, started_at_ms=3_000)
    earlier = await _ended_session(store, started_at_ms=1_000)
    middle = await _ended_session(store, started_at_ms=2_000)
    await _speech(store, earlier, "第一场的话", timestamp_ms=1_100)
    await _speech(store, middle, "第二场的话", timestamp_ms=2_100)
    await _speech(store, later, "第三场的话", timestamp_ms=3_100)
    llm = FakeLLMManager(
        responses=[
            # 第一场并发发起 archive + commitment 两笔：其中一笔失败即整场失败，另一笔仍会正常落断点
            Response(success=False, content=None, error="模型挂了"),
            Response(success=True, content='{"commitments": []}'),
            Response(success=True, content='{"archive": []}'),
            Response(success=True, content='{"commitments": []}'),
            Response(success=True, content='{"archive": []}'),
            Response(success=True, content='{"commitments": []}'),
        ]
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_pending() == 2, "一场失败不挡后面的场"
    prompts = [call["input"] for call in llm.calls]
    assert "第一场的话" in prompts[0]
    assert "第二场的话" in prompts[2]
    assert "第三场的话" in prompts[4], "按开播时间从早到晚逐场整理"
    failed = await store.sessions.get_live_session(live_session_id=earlier)
    assert failed is not None and failed.settled_at_ms is None and failed.settle_attempts == 1
    for settled_id in (middle, later):
        row = await store.sessions.get_live_session(live_session_id=settled_id)
        assert row is not None and row.settled_at_ms == 7_777


# ---------------------------------------------------------------------------
# 规则分支：规-14 与规-12
# ---------------------------------------------------------------------------


async def test_closure_of_voided_commitment_is_rejected_and_logged(
    store: SQLiteDatabase, prompt_manager: PromptManager, loguru_capture: Any
) -> None:
    """模型想「了结」运营者已判误记的条目：状态不动，并留下可排查的日志。"""
    session_id = await _ended_session(store)
    voided = await store.commitments.insert_commitment(what="判过误记的事", now_ms_value=100)
    opened = await store.commitments.insert_commitment(what="还没了结的事", now_ms_value=100)
    assert voided is not None and opened is not None
    await store.commitments.void_commitment(commitment_id=voided)
    await _speech(store, session_id, "那个事我做完了")

    llm = _reply(
        '{"archive": []}',
        '{"commitments": []}',
        '{"closed": [{"id": %d, "line": 1, "quote": "那个事我做完了"},'
        ' {"id": %d, "line": 1, "quote": "那个事我做完了"}]}' % (voided, opened),
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    voided_row = await store.commitments.get_commitment(commitment_id=voided)
    assert voided_row is not None and voided_row.status == "void", "运营者判过误记的条目不能被模型了结"
    opened_row = await store.commitments.get_commitment(commitment_id=opened)
    assert opened_row is not None and opened_row.status == "closed", "未了结的承诺正常了结"
    assert any("不是未了结的旧承诺" in record["message"] for record in loguru_capture.records)


async def test_commitment_to_simulated_viewer_is_reported(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    """规-12：回应的是模拟观众的弹幕时，不当成对真实观众的承诺。"""
    session_id = await _ended_session(store)
    await _viewer_message(store, session_id, content="能不能给我盖个小房子", message_id="m900", simulated=True)
    await _speech(store, session_id, "行，下次给你盖个小房子", reply_to_message_id="m900")
    llm = _reply(
        '{"archive": []}',
        '{"commitments": [{"line": 1, "quote": "行，下次给你盖个小房子",'
        ' "what": "给 ta 盖小房子", "to": "person", "game": null, "same_as": null}]}',
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    assert await store.commitments.count_commitments() == 0
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settle_report is not None
    reasons = [item["reason"] for item in json.loads(row.settle_report)["unregistered"]]
    assert any("模拟观众" in reason for reason in reasons)


async def test_cancelling_waiting_caller_does_not_cancel_settlement(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """调用方超时取消只取消自己的等待；共享的整理任务要继续跑完并写出结果。"""
    session_id = await _ended_session(store)
    await _speech(store, session_id, "下次接着讲鬼故事")
    gate = asyncio.Event()
    llm = FakeLLMManager(response=Response(success=True, content='{"archive": []}'), gate=gate)
    settler = _settler(store, llm, prompt_manager)

    runner = asyncio.create_task(settler.settle_session(session_id))
    await llm.gate_reached.wait()
    waiter = asyncio.create_task(settler.settle_session(session_id))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    gate.set()

    assert await runner is True
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settled_at_ms == 7_777
    assert len(llm.calls) == 2, "取消等待不应让整理重跑一遍模型调用"


async def test_cancel_inflight_stops_shielded_settlement_tasks(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """停机收口：在途整理任务被显式取消并等它们退出，不再带着落库动作跑下去。

    整理任务的等待方经 shield 护住底层任务，取消外层等待不会取消它；停机随后
    关库，所以必须显式取消底层任务，否则停止返回后仍有写库动作落在已关闭的库上。
    """
    session_id = await _ended_session(store)
    await _speech(store, session_id, "下次接着讲鬼故事")
    gate = asyncio.Event()
    llm = FakeLLMManager(response=Response(success=True, content='{"archive": []}'), gate=gate)
    settler = _settler(store, llm, prompt_manager)

    runner = asyncio.create_task(settler.settle_session(session_id))
    await llm.gate_reached.wait()
    assert settler.inflight_session_ids() == [session_id], "整理在途时场次号可见"

    cancelled = await settler.cancel_inflight()

    assert cancelled == [session_id], "被取消的是在途整理的场次"
    assert settler.inflight_session_ids() == [], "取消后没有在途整理"
    assert runner.cancelled() or runner.done(), "在途整理任务已退出"
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await runner
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settled_at_ms is None, "被取消的整理不落库"


# ---------------------------------------------------------------------------
# 离线评测器跟得上生产整理器
# ---------------------------------------------------------------------------


def test_memory_eval_dry_self_check_passes() -> None:
    """离线评测器（scripts/memory_eval）回放生产整理器，仓储用替身：生产取料改了接口而替身没跟上，
    旧承诺就静默缺席，发版门槛的 live 评测里"了结""又说了一遍"这类用例全部失真。dry 自检不调模型，
    按生产流程把四份样本集过一遍，失败就说明替身或样本跟生产对不上了。"""
    script = Path(__file__).resolve().parents[3] / "scripts" / "memory_eval" / "run_eval.py"
    completed = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, encoding="utf-8", timeout=300, check=False
    )
    assert completed.returncode == 0, completed.stdout[-3000:] + completed.stderr[-3000:]


def test_archive_game_eval_dry_self_check_passes() -> None:
    """档案挂游戏的评测器（scripts/memory_eval/archive_game.py）同样回放生产整理器：档案提示词、
    取料或档案校验改了而评测没跟上，live 量出的游戏归属准确率就不是生产的真实水平。"""
    script = Path(__file__).resolve().parents[3] / "scripts" / "memory_eval" / "archive_game.py"
    completed = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, encoding="utf-8", timeout=300, check=False
    )
    assert completed.returncode == 0, completed.stdout[-3000:] + completed.stderr[-3000:]


def test_archive_rolling_eval_dry_self_check_passes() -> None:
    """档案快照多场序列评测器（scripts/memory_eval/archive_rolling.py）在真实库上跑生产整理器：快照的
    写入、取舍或档案提示词改了而评测没跟上，live 量出的遗忘率就不是生产的真实水平。"""
    script = Path(__file__).resolve().parents[3] / "scripts" / "memory_eval" / "archive_rolling.py"
    completed = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, encoding="utf-8", timeout=300, check=False
    )
    assert completed.returncode == 0, completed.stdout[-3000:] + completed.stderr[-3000:]


def test_viewer_candidates_eval_dry_self_check_passes() -> None:
    """观众候选评测器（scripts/memory_eval/viewer_candidates.py）回放生产整理器的写档案那次调用：理想输出
    里故意带上个人信息行与模拟观众行，代码必须拦下。候选校验、取料或档案提示词改了而评测没跟上，这里先红。"""
    script = Path(__file__).resolve().parents[3] / "scripts" / "memory_eval" / "viewer_candidates.py"
    completed = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, encoding="utf-8", timeout=300, check=False
    )
    assert completed.returncode == 0, completed.stdout[-3000:] + completed.stderr[-3000:]


# 假端点每次都回同一份空档案；用量取固定值，测试按它核对每次调用都记上了
_FAKE_USAGE = {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}


class _FakeChatCompletionsHandler(BaseHTTPRequestHandler):
    """本机假的 OpenAI 兼容端点：收到任何对话补全请求都回一份空档案，并带上 token 用量。"""

    def do_POST(self) -> None:  # noqa: N802 - http.server 规定的方法名
        # 先把请求体读完再回话，免得客户端在写请求时被提前断开
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.dumps(
            {
                "id": "fake",
                "object": "chat.completion",
                "created": 0,
                "model": "fake-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": '{"previous": [], "archive": []}'},
                        "finish_reason": "stop",
                    }
                ],
                "usage": _FAKE_USAGE,
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 覆盖基类的同名参数
        # 每次请求的访问日志对测试没有信息量，不往输出里打
        return


@pytest.fixture()
def fake_model_endpoint() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeChatCompletionsHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _run_eval_live_once(script_name: str, base_url: str, out: Path) -> subprocess.CompletedProcess[str]:
    script = Path(__file__).resolve().parents[3] / "scripts" / "memory_eval" / script_name
    # 本机配了代理时，发往 127.0.0.1 的请求也绕开代理，直达假端点
    env = {**os.environ, "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    return subprocess.run(
        [
            sys.executable,
            str(script),
            "--live",
            "--limit",
            "1",
            "--out",
            str(out),
            "--model",
            "fake-model",
            "--api-key",
            "fake-key",
            "--base-url",
            base_url,
            "--timeout",
            "30",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
        check=False,
        env=env,
    )


def test_archive_rolling_eval_live_path_reaches_the_model(fake_model_endpoint: str, tmp_path: Path) -> None:
    """档案快照多场序列评测器的 live 入口真能把请求发出去、把用量记下来。

    它借用找承诺评测器的模型调用；那边改了调用参数而这边没跟上时，每场"写档案"都在发请求之前
    抛错，被整理器记成整理失败——报告看起来像模型把稳定的事全忘了，门槛评测量到的就不是提示词。
    dry 自检不走这条路，所以用本机假端点跑一条序列，只看请求到没到、用量记没记；假端点回的是空
    档案，遗忘率本来就不达标，不看指标。"""
    out = tmp_path / "rolling.json"
    completed = _run_eval_live_once("archive_rolling.py", fake_model_endpoint, out)
    assert out.exists(), completed.stdout[-3000:] + completed.stderr[-3000:]
    report = json.loads(out.read_text(encoding="utf-8"))
    settle_failures = [problem for case in report["cases"] for problem in case["problems"] if "整理失败" in problem]
    assert settle_failures == []
    usage = report["usage"]
    assert usage["calls"] >= 1 and usage["missing_calls"] == 0
    assert usage["total_tokens"] == _FAKE_USAGE["total_tokens"] * usage["calls"]


def test_archive_game_eval_live_path_reaches_the_model(fake_model_endpoint: str, tmp_path: Path) -> None:
    """档案挂游戏评测器的 live 入口同样借用找承诺评测器的模型调用，参数没跟上时每条用例都记成调用
    失败，量出的游戏归属准确率是 0 而不是提示词的真实水平。"""
    out = tmp_path / "game.json"
    completed = _run_eval_live_once("archive_game.py", fake_model_endpoint, out)
    assert out.exists(), completed.stdout[-3000:] + completed.stderr[-3000:]
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["errors"] == []
    assert report["usage"]["calls"] == 1 and report["usage"]["missing_calls"] == 0
    assert report["usage"]["total_tokens"] == _FAKE_USAGE["total_tokens"]


# 例句与评测台词共用的连续字数达到这么多，就算"同一句"：短于它的多是"下次一定"这类说法标签，本来就该共用。
_SHARED_RUN_CHARS = 6


def test_memory_prompt_examples_stay_out_of_eval_datasets() -> None:
    """记忆提示词里的例句不能出现在评测样本的台词里。

    评测量的是提示词对没见过的说法能不能判对：例句和样本是同一句话时，这条样本必然判对，
    召回与误登记率被它抬高，发版门槛第 1 步就量不出真实泛化能力。真实场次里抓到的说法留在
    评测集，提示词只写类型说明，配另外编的例句。
    """
    root = Path(__file__).resolve().parents[3]
    # （样本集名, 台词）：只拿台词比对，样本集名只用来报出是哪一份——名字里的英文词会撞上 JSON 示例的键
    speech: List[Tuple[str, str]] = []
    for dataset in sorted((root / "scripts" / "memory_eval" / "datasets").glob("*.jsonl")):
        for raw in dataset.read_text(encoding="utf-8").splitlines():
            if raw.strip():
                record = json.loads(raw)
                # 多场序列样本的台词按场次分开放；游戏里的人那份另有她在游戏公屏打的字，同样不能撞例句
                turns = [
                    *record.get("speech", []),
                    *(turn for session in record.get("sessions", []) for turn in session.get("speech", [])),
                    *record.get("game_chat", []),
                ]
                speech.extend((dataset.stem, line["text"]) for line in turns if line["text"])
    shared: List[str] = []
    for prompt in sorted((root / "src" / "agents" / "streamer" / "prompts").glob("memory_*.md")):
        # 例句写在半角双引号里；JSON 示例里的键值带冒号或逗号，排除掉
        for example in re.findall(r'"([^"\n{}:,]+)"', prompt.read_text(encoding="utf-8")):
            runs = {example[i : i + _SHARED_RUN_CHARS] for i in range(len(example) - _SHARED_RUN_CHARS + 1)}
            shared.extend(
                f"{prompt.name}「{example}」↔ {stem}:{text}"
                for stem, text in speech
                if any(run in text for run in runs)
            )
    assert shared == []


# ---------------------------------------------------------------------------
# 观众候选：观众定下、她当场接受的事，人批准才进记忆
# ---------------------------------------------------------------------------


async def test_viewer_candidates_are_listed_from_her_replies_and_kept_out_of_memory(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """档案那次调用顺带列候选：只认她回复真实观众弹幕的那几行，两段原话逐字核对；
    含个人信息的整条丢掉只计数；候选进待审区，不进档案行，报告里记下列了几条。"""
    session_id = await _ended_session(store)
    named = await _viewer_message(store, session_id, content="以后打卡就说麦麦早吧", message_id="m1")
    await _speech(store, session_id, "好呀就这么定了", reply_to_message_id="m1", timestamp_ms=1_100)
    await _viewer_message(store, session_id, content="我住在幸福小区三栋", message_id="m2")
    await _speech(store, session_id, "记住啦", reply_to_message_id="m2", timestamp_ms=1_200)
    await _viewer_message(store, session_id, content="叫它年糕", message_id="m3", simulated=True)
    await _speech(store, session_id, "年糕也行", reply_to_message_id="m3", timestamp_ms=1_300)

    llm = _reply(
        '{"archive": [], "viewer_candidates": ['
        '{"line": 1, "title": "和观众3一起把打卡口号定成麦麦早", "word": "麦麦早", "viewer_quote": "打卡就说麦麦早",'
        ' "quote": "就这么定了"},'
        '{"line": 2, "title": "观众住哪", "word": "幸福小区", "viewer_quote": "我住在幸福小区三栋", "quote": "记住啦"},'
        '{"line": 3, "title": "狗叫年糕", "word": "年糕", "viewer_quote": "叫它年糕", "quote": "年糕也行"},'
        '{"line": 1, "title": "又列一遍麦麦早", "word": "麦麦早", "viewer_quote": "麦麦早", "quote": "好呀"}]}',
        '{"commitments": []}',
    )
    assert await _settler(store, llm, prompt_manager).settle_session(session_id) is True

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
    session_id = await _ended_session(store)
    await _viewer_message(store, session_id, content="那只鸭子叫啥呀", message_id="m1")
    await _speech(store, session_id, "它叫布丁，我刚想的", reply_to_message_id="m1", timestamp_ms=1_100)
    await _viewer_message(store, session_id, content="鹦鹉就叫阿彩吧", message_id="m2")
    await _speech(store, session_id, "行，听你的", reply_to_message_id="m2", timestamp_ms=1_200)
    await _viewer_message(store, session_id, content="兔子叫棉花", message_id="m3")
    await _speech(store, session_id, "可以呀", reply_to_message_id="m3", timestamp_ms=1_300)
    await _viewer_message(store, session_id, content="仓鼠叫团团", message_id="m4")
    await _speech(store, session_id, "好", reply_to_message_id="m4", timestamp_ms=1_400)
    llm = _reply(
        '{"archive": [], "viewer_candidates": ['
        '{"line": 1, "title": "和观众一起给鸭子取名布丁", "word": "布丁", "viewer_quote": "鸭子叫啥", "quote": "它叫布丁"},'
        '{"line": 2, "title": "和观众一起给鹦鹉取名阿彩", "word": "阿彩", "viewer_quote": "鹦鹉就叫阿彩", "quote": "听你的"},'
        '{"line": 3, "title": "和观众一起给兔子取名", "word": "棉花", "viewer_quote": "兔子叫棉花", "quote": "可以呀"},'
        '{"line": 4, "title": "和观众一起给仓鼠取名团团", "viewer_quote": "仓鼠叫团团", "quote": "好"}]}',
        '{"commitments": []}',
    )
    assert await _settler(store, llm, prompt_manager).settle_session(session_id) is True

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
    session_id = await _ended_session(store)
    await _viewer_message(store, session_id, content="猫叫芝麻吧", message_id="m1")
    await _speech(store, session_id, "芝麻好听", reply_to_message_id="m1", timestamp_ms=1_100)
    await _speech(store, session_id, "今天挖到铁矿了", timestamp_ms=1_200)
    candidate = (
        '"viewer_candidates": [{"line": 1, "title": "猫取名芝麻", "word": "芝麻", "viewer_quote": "猫叫芝麻",'
        ' "quote": "芝麻好听"}]'
    )
    first = _reply(
        '{"archive": [{"line": 2, "title": "挖到铁矿", "quote": "挖到铁矿"}], ' + candidate + "}",
        '{"commitments": []}',
    )
    assert await _settler(store, first, prompt_manager).settle_session(session_id) is True
    (pending,) = await store.viewer_candidates.list_candidates()
    approved = await store.viewer_candidates.approve(candidate_id=pending.id, lasting=True, at_ms=8_000)

    assert await store.memory_review.count_human_edits(live_session_id=session_id) == 0
    await store.sessions.requeue_settlement(live_session_id=session_id)
    again = _reply(
        '{"archive": [{"line": 2, "title": "挖到铁矿", "quote": "挖到铁矿"},'
        ' {"line": 1, "title": "猫叫芝麻", "quote": "芝麻好听"}], ' + candidate + "}",
        '{"commitments": []}',
    )
    assert await _settler(store, again, prompt_manager).settle_session(session_id) is True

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
    first_id = await _ended_session(store)
    await _viewer_message(store, first_id, content="猫叫芝麻吧", message_id="m1")
    await _speech(store, first_id, "芝麻好听", reply_to_message_id="m1", timestamp_ms=1_100)
    await _speech(store, first_id, "今天挖到铁矿了", timestamp_ms=1_200)
    candidate = (
        '"viewer_candidates": [{"line": 1, "title": "猫取名芝麻", "word": "芝麻", "viewer_quote": "猫叫芝麻",'
        ' "quote": "芝麻好听"}]'
    )
    archive = '{"archive": [{"line": 2, "title": "挖到铁矿", "quote": "挖到铁矿"}], ' + candidate + "}"
    assert await _settler(store, _reply(archive, '{"commitments": []}'), prompt_manager).settle_session(first_id)
    (pending,) = await store.viewer_candidates.list_candidates()

    if resettle:
        target = first_id
        await store.sessions.requeue_settlement(live_session_id=first_id)
    else:
        target = await _ended_session(store, started_at_ms=5_000_000)
        await _speech(store, target, "今天去钓鱼", timestamp_ms=5_000_100)
    gate = asyncio.Event()
    llm = FakeLLMManager(
        responses=[Response(success=True, content=archive), Response(success=True, content='{"commitments": []}')],
        gate=gate,
    )
    running = asyncio.create_task(_settler(store, llm, prompt_manager).settle_session(target))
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
    session_id = await _ended_session(store)
    await _viewer_message(store, session_id, content="小羊叫雪球", message_id="m1")
    await _speech(store, session_id, "好，这只羊就叫雪球", reply_to_message_id="m1", timestamp_ms=1_100)
    await _viewer_message(store, session_id, content="猫叫芝麻吧", message_id="m2")
    await _speech(store, session_id, "芝麻好听", reply_to_message_id="m2", timestamp_ms=1_200)
    candidates = (
        '"viewer_candidates": ['
        '{"line": 1, "title": "小羊取名雪球", "word": "雪球", "viewer_quote": "小羊叫雪球", "quote": "就叫雪球"},'
        '{"line": 2, "title": "猫取名芝麻", "word": "芝麻", "viewer_quote": "猫叫芝麻", "quote": "芝麻好听"}]'
    )
    llm = _reply(
        '{"archive": [{"line": 1, "title": "小羊取名雪球", "quote": "这只羊就叫雪球"}], ' + candidates + "}",
        '{"commitments": []}',
    )
    assert await _settler(store, llm, prompt_manager).settle_session(session_id) is True
    (candidate,) = await store.viewer_candidates.list_candidates()
    assert candidate.title == "猫取名芝麻", "她自己说出来、已经写成档案的不再列"
    await store.viewer_candidates.reject(candidate_id=candidate.id, at_ms=8_000)

    # 重新整理：驳回过的同一条弹幕不再列
    await store.sessions.requeue_settlement(live_session_id=session_id)
    llm = _reply('{"archive": [], ' + candidates.replace("小羊取名雪球", "给小羊起名雪球") + "}", '{"commitments": []}')
    assert await _settler(store, llm, prompt_manager).settle_session(session_id) is True
    assert [(item.title, item.status) for item in await store.viewer_candidates.list_candidates(status=None)] == [
        ("给小羊起名雪球", "pending"),
        ("猫取名芝麻", "rejected"),
    ]


async def test_report_carries_nagging_stats_from_named_memories_and_cards(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """唠叨指标和整理一起写进报告：同一条点了两次、没人问时主动提、推出去的卡用上几张。"""
    session_id = await _ended_session(store)
    promise = await store.commitments.insert_commitment(what="给小猫做个窝", quote="下次给小猫做个窝", now_ms_value=100)
    assert promise is not None
    refs = f'["约#{promise}"]'
    await _speech(store, session_id, "小猫的窝还欠着呢", timestamp_ms=1_100, memory_refs=refs)
    await _speech(store, session_id, "窝的事我记着呢", timestamp_ms=1_300, memory_refs=refs)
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
    llm = _reply('{"archive": []}', '{"commitments": []}', '{"closed": []}')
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


# ---------------------------------------------------------------------------
# 后台任务登记（底栏任务面板可见性）
# ---------------------------------------------------------------------------


def _registry_with_recorder() -> tuple[BackgroundTaskRegistry, EventBus, List[BackgroundTaskChangedPayload]]:
    """装配登记处 + 真实 EventBus，收集全部 background.task.changed 载荷供断言。"""
    bus = EventBus()
    payloads: List[BackgroundTaskChangedPayload] = []

    async def record(event_name: str, payload: BackgroundTaskChangedPayload, source: str) -> None:
        payloads.append(payload)

    bus.on(CoreEvents.BACKGROUND_TASK_CHANGED, record, model_class=BackgroundTaskChangedPayload)
    return BackgroundTaskRegistry(bus), bus, payloads


async def test_settle_reports_background_task_progress(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    """整理一场：登记 → 并发整体进度（含已完成 k/N） → 完成注销；载荷始终带该任务完整现状。"""
    registry, bus, payloads = _registry_with_recorder()
    session_id = await _ended_session(store)
    old = await store.commitments.insert_commitment(what="画生日贺图", quote="下播给你画张生日贺图", now_ms_value=100)
    assert old is not None
    await _speech(store, session_id, "生日贺图那个我是真弄不来，跟你说声抱歉", timestamp_ms=1_100)
    llm = _reply(
        '{"archive": []}',
        '{"commitments": []}',
        '{"closed": [{"id": %d, "line": 1, "quote": "生日贺图那个我是真弄不来"}]}' % old,
    )
    settler = _settler(store, llm, prompt_manager, task_registry=registry)

    assert await settler.settle_session(session_id) is True
    await bus.wait_until_drained()

    assert payloads[0].state == "running" and payloads[0].progress_text == ""
    assert payloads[0].task_id == f"settle-{session_id}"
    assert payloads[0].title.startswith("整理场次：")
    texts = [payload.progress_text for payload in payloads]
    assert any("3 笔并行中（已完成 0/3）" in text for text in texts), texts
    assert any("已完成 1/3" in text for text in texts), texts
    assert any("已完成 2/3" in text for text in texts), texts
    assert "模型整理已完成（3/3）" in texts, texts
    assert payloads[-1].state == "finished" and payloads[-1].failure_reason is None
    assert registry.snapshot() == []  # 终态任务不留行


async def test_settle_failure_reports_failed_with_reason(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    """整理失败：面板按 failed 注销并带原因，登记处不留行（重试由下轮调度接管）。"""
    registry, bus, payloads = _registry_with_recorder()
    session_id = await _ended_session(store)
    await _speech(store, session_id, "下次接着讲那个鬼故事的结局")
    llm = _reply("这不是 JSON")
    settler = _settler(store, llm, prompt_manager, task_registry=registry)

    assert await settler.settle_session(session_id) is False
    await bus.wait_until_drained()

    assert payloads[-1].state == "failed"
    assert payloads[-1].failure_reason is not None
    assert registry.snapshot() == []


async def test_settle_without_registry_runs_unchanged(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    """不装配登记处（None）时整理照常跑：可见性是可选增强，不挡主流程。"""
    session_id = await _ended_session(store)
    await _speech(store, session_id, "下次接着讲那个鬼故事的结局")
    llm = _reply('{"archive": []}', '{"commitments": []}')
    assert await _settler(store, llm, prompt_manager).settle_session(session_id) is True


# ---------------------------------------------------------------------------
# 取料进度与模型整理阶段的活性信号
# ---------------------------------------------------------------------------


class _SlowLLM(FakeLLMManager):
    """应答前先让出事件循环的假模型：整理阶段的刷新协程因此有机会写出进度文案。

    ``emit_delta`` 为真时顺带回调一次正文增量，``emit_reasoning`` 为真时回调一次
    思考增量，模拟模型边生成边吐字。
    """

    def __init__(self, *contents: str, emit_delta: bool = False, emit_reasoning: bool = False) -> None:
        super().__init__(responses=[Response(success=True, content=content) for content in contents])
        self._emit_delta = emit_delta
        self._emit_reasoning = emit_reasoning

    async def generate(self, input: Any, **kwargs: Any) -> Response:
        on_delta = kwargs.get("on_delta")
        if on_delta is not None and self._emit_delta:
            on_delta("content", "整理中")
        if on_delta is not None and self._emit_reasoning:
            on_delta("reasoning", "想一想")
        await asyncio.sleep(0.01)
        return await super().generate(input, **kwargs)


class _JumpingClock:
    """每次取时刻都往前跳一截的假时钟：用来造出"某一步等了很久"。"""

    def __init__(self, step_ms: int) -> None:
        self._step_ms = step_ms
        self._calls = 0

    def __call__(self) -> int:
        self._calls += 1
        return 7_777 + self._calls * self._step_ms


async def test_settle_reports_material_step_progress(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    """取料逐步报进度：面板能看到"取料 k/N：步骤名"，据此区分在干活与卡住。"""
    registry, bus, payloads = _registry_with_recorder()
    session_id = await _ended_session(store)
    await _speech(store, session_id, "下次接着讲那个鬼故事的结局")
    llm = _reply('{"archive": []}', '{"commitments": []}')
    settler = _settler(store, llm, prompt_manager, task_registry=registry)

    assert await settler.settle_session(session_id) is True
    await bus.wait_until_drained()

    texts = [payload.progress_text for payload in payloads]
    assert "取料 0/10：读游戏玩家与游戏公屏" in texts, texts
    assert "取料 8/10：读本场游戏记录" in texts, texts
    assert "取料 9/10：读游戏社交事实" in texts, texts


async def test_settle_warns_when_material_step_is_slow(
    store: SQLiteDatabase, prompt_manager: PromptManager, loguru_capture: Any
) -> None:
    """单步取料等太久：日志点名步骤与已等待时长，运营者据此定位卡住的步骤。"""
    session_id = await _ended_session(store)
    await _speech(store, session_id, "下次接着讲那个鬼故事的结局")
    llm = _reply('{"archive": []}', '{"commitments": []}')
    settler = SessionSettler(
        sessions_repo=store.sessions,
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        event_repo=store.events,
        archive_repo=store.archive,
        llm_service=llm,
        prompt_manager=prompt_manager,
        clock=_JumpingClock(61_000),
    )

    assert await settler.settle_session(session_id) is True

    warnings = [r["message"] for r in loguru_capture.records if r["level"] == "WARNING"]
    assert any("读游戏玩家与游戏公屏" in message and "61000" in message for message in warnings), warnings


async def test_settle_reports_model_stage_elapsed(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    """并发模型整理期间面板报并行进度摘要加已过秒数（不给百分比）：模型不提供进度，报百分比是编的。"""
    registry, bus, payloads = _registry_with_recorder()
    session_id = await _ended_session(store)
    await _speech(store, session_id, "下次接着讲那个鬼故事的结局")
    llm = _SlowLLM('{"archive": []}', '{"commitments": []}')
    settler = _settler(store, llm, prompt_manager, task_registry=registry)

    assert await settler.settle_session(session_id) is True
    await bus.wait_until_drained()

    texts = [payload.progress_text for payload in payloads]
    assert "整理本场档案等 2 笔并行中（已完成 0/2） · 模型整理中（已 0 秒）" in texts, texts


async def test_settle_reports_model_output_activity(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    """模型出过字后面板改报汇总输出字数与最近活动时间：说明并发整理仍在吐字，不是卡住。"""
    registry, bus, payloads = _registry_with_recorder()
    session_id = await _ended_session(store)
    await _speech(store, session_id, "下次接着讲那个鬼故事的结局")
    llm = _SlowLLM('{"archive": []}', '{"commitments": []}', emit_delta=True)
    settler = _settler(store, llm, prompt_manager, task_registry=registry)

    assert await settler.settle_session(session_id) is True
    await bus.wait_until_drained()

    texts = [payload.progress_text for payload in payloads]
    assert any("2 笔并行中（已完成 0/2） · 模型输出中（已 6 字，最后活动 0s 前）" in text for text in texts), texts
    # 输出信号随载荷一起走：面板浮层拿汇总字数与文字尾巴画实时预览
    carried = [payload for payload in payloads if payload.output_tail]
    assert carried, texts
    assert all(payload.output_chars == 6 and payload.output_tail == "整理中整理中" for payload in carried)


async def test_settle_reports_reasoning_phase(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    """只出思考没出正文时面板报汇总思考字数：思考也在推进，不算卡住；尾巴仍为空（正文才有预览）。"""
    registry, bus, payloads = _registry_with_recorder()
    session_id = await _ended_session(store)
    await _speech(store, session_id, "下次接着讲那个鬼故事的结局")
    llm = _SlowLLM('{"archive": []}', '{"commitments": []}', emit_reasoning=True)
    settler = _settler(store, llm, prompt_manager, task_registry=registry)

    assert await settler.settle_session(session_id) is True
    await bus.wait_until_drained()

    texts = [payload.progress_text for payload in payloads]
    assert any("2 笔并行中（已完成 0/2） · 模型思考中（已 6 字，最后活动 0s 前）" in text for text in texts), texts
    assert all(payload.output_chars == 0 and payload.output_tail == "" for payload in payloads)


async def test_settle_resets_panel_to_step_label_after_each_call(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """并发模型调用全部结束后文案还原为纯完成标签并清零输出预览：过期的活性时间戳不冒充还在跑。"""
    registry, bus, payloads = _registry_with_recorder()
    session_id = await _ended_session(store)
    await _speech(store, session_id, "下次接着讲那个鬼故事的结局")
    llm = _SlowLLM('{"archive": []}', '{"commitments": []}', emit_delta=True)
    settler = _settler(store, llm, prompt_manager, task_registry=registry)

    assert await settler.settle_session(session_id) is True
    await bus.wait_until_drained()

    texts = [payload.progress_text for payload in payloads]
    assert "整理本场档案等 2 笔并行中（已完成 0/2）" in texts, texts
    assert "模型整理已完成（2/2）" in texts, texts
    # 完成态还原载荷不带调用期留下的输出信号
    reset_payloads = [payload for payload in payloads if payload.progress_text == "模型整理已完成（2/2）"]
    assert reset_payloads
    assert all(payload.output_chars == 0 and payload.output_tail == "" for payload in reset_payloads)


async def test_archive_call_input_carries_open_commitment_ledger(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """档案那笔调用的输入要带现行承诺台账（open 承诺的原文与当初原话）。

    场 67 实证：档案整理模型看不到台账，写了"当初答应的事兑现了"而台账里
    该承诺仍 open，自相矛盾落进结算报告。
    """
    session_id = await _ended_session(store)
    old = await store.commitments.insert_commitment(what="画生日贺图", quote="下播给你画张生日贺图", now_ms_value=100)
    assert old is not None
    await _speech(store, session_id, "今天聊得很开心", timestamp_ms=1_100)

    llm = _reply('{"archive": []}', '{"commitments": []}', '{"closed": []}')
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    archive_prompt = llm.calls[0]["input"]
    assert "【现行承诺台账】" in archive_prompt
    assert f"#{old} 「画生日贺图」" in archive_prompt
    assert "下播给你画张生日贺图" in archive_prompt


async def test_viewer_self_candidates_require_familiar_viewer_and_drop_personal_privacy(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """老观众近况提取：仅老观众标『回复老观众N』并允许进待审；新观众硬门禁拦进 unregistered；隐私词计入 personal_dropped 不落库。"""
    s1 = await _ended_session(store, started_at_ms=1_000)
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

    session_id = await _ended_session(store, started_at_ms=50_000)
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
    await _speech(store, session_id, "手冲咖啡很香呀", reply_to_message_id="m_fam_ok", timestamp_ms=50_150)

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
    await _speech(store, session_id, "攀岩很锻炼核心", reply_to_message_id="m_new", timestamp_ms=50_250)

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
    await _speech(store, session_id, "写代码注意护眼", reply_to_message_id="m_fam_priv", timestamp_ms=50_350)

    llm = _reply(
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


async def test_snapshot_replacements_precede_ordinary_new_lines_without_double_loss(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """替换旧快照行的更新排在本场普通新事之前：单场 6 条普通事件满额时优先保住替换行，防止旧行已删而新行被挤出的新旧双丢。"""
    await _previous_archive(store)
    session_id = await _ended_session(store, started_at_ms=5_000_000)
    await _speech(store, session_id, "炉子点上火了", timestamp_ms=5_000_100)
    for idx in range(1, 7):
        await _speech(store, session_id, f"今天做了第{idx}件新小事", timestamp_ms=5_000_100 + idx * 100)
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="minecraft",
        event_type="milestone",
        message="炉子开始烧炼",
        timestamp_ms=5_000_050,
    )

    archive_items = [
        {
            "line": idx + 1,
            "title": f"Minecraft：第{idx}件新小事",
            "quote": f"今天做了第{idx}件新小事",
            "game": "minecraft",
        }
        for idx in range(1, 7)
    ]
    archive_payload = json.dumps(
        {
            "previous": [
                {"old": 1, "op": "keep", "lasting": True},
                {
                    "old": 3,
                    "op": "replace",
                    "line": 1,
                    "title": "Minecraft：炉子点上火了",
                    "quote": "炉子点上火了",
                    "game": "minecraft",
                },
            ],
            "archive": archive_items,
        },
        ensure_ascii=False,
    )
    llm = _reply(archive_payload, '{"commitments": []}')
    settler = _settler(store, llm, prompt_manager, games=["minecraft"])

    assert await settler.settle_session(session_id) is True

    snapshot = await store.archive.get_snapshot(live_session_id=session_id)
    snap_texts = [item.line.text for item in snapshot.lines]
    assert "Minecraft：炉子点上火了" in snap_texts
    assert "Minecraft：炉子还没点火" not in snap_texts
    for idx in range(1, 6):
        assert f"Minecraft：第{idx}件新小事" in snap_texts
    assert "Minecraft：第6件新小事" not in snap_texts
    all_session_texts = [line.text for line in await store.archive.list_lines(live_session_id=session_id)]
    assert "Minecraft：第6件新小事" in all_session_texts


class _CleanupSignalLedger:
    """下播记账器观察替身：在 finish_stream_end 被调用时置位事件，用于确认外层整理等待已超时放行清理。"""

    def __init__(self) -> None:
        self.cleaned = asyncio.Event()

    def set_cleanup_on_live_ended(self, enabled: bool) -> None:
        del enabled

    async def wait_writes_idle(self, timeout_ms: int) -> bool:
        del timeout_ms
        return True

    async def finish_stream_end(self, *, clear_masks: bool) -> None:
        del clear_masks
        self.cleaned.set()


class _ArchiveIndexSignalRepo:
    """包装真实 MemoryIndexRepo：当全文索引写入本场新档案行时置位事件，供测试零睡眠同步断言。"""

    def __init__(self, repo: Any) -> None:
        self._repo = repo
        self.archive_indexed = asyncio.Event()
        self.indexed_documents: List[str] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._repo, name)

    async def write_full_text(self, *, source: str, items: Any) -> int:
        written = int(await self._repo.write_full_text(source=source, items=items))
        if source == "archive" and written > 0:
            self.indexed_documents.extend(doc.document for doc, _tokens in items)
            self.archive_indexed.set()
        return written


async def test_settle_timeout_wakes_memory_indexer_when_shielded_task_commits(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """_settle_this_session 外层超时先行执行下播清理后，受 shield 保护的后台整理落库成功时仍经回调叫醒记忆索引。"""
    session_id = await _ended_session(store, started_at_ms=10_000)
    await _speech(store, session_id, "下次去海底神殿探险", timestamp_ms=10_500)

    gate = asyncio.Event()
    llm = FakeLLMManager(
        responses=[
            Response(
                success=True,
                content='{"archive": [{"line": 1, "title": "约好去海底神殿探险", "quote": "下次去海底神殿探险"}]}',
            ),
            Response(success=True, content='{"commitments": []}'),
        ],
        gate=gate,
    )
    bus = EventBus()
    ledger_probe = _CleanupSignalLedger()
    index_probe = _ArchiveIndexSignalRepo(store.memory_index)
    agent = make_streamer_agent(
        {"background": {"enabled": False}, "mouth": {"enabled": False}},
        llm=llm,
        prompt=prompt_manager,
        event_bus=bus,
        round_executor=FakeRoundExecutor(),
        chat_repo=store.chat,
        sessions_repo=store.sessions,
        commitments_repo=store.commitments,
        archive_repo=store.archive,
        memory_index_repo=index_probe,
        stream_ledger=ledger_probe,
        settle_wait_ms=0,
    )
    await agent.start()
    try:
        await bus.emit(
            CoreEvents.LIVE_ENDED,
            LiveEndedPayload(
                live_session_id=session_id,
                ended_at_ms=1_810_000,
                duration_ms=1_800_000,
                kind="live",
            ),
            "test",
        )
        await asyncio.wait_for(ledger_probe.cleaned.wait(), timeout=5.0)
        await asyncio.wait_for(llm.gate_reached.wait(), timeout=5.0)
        assert index_probe.archive_indexed.is_set() is False

        gate.set()
        await asyncio.wait_for(index_probe.archive_indexed.wait(), timeout=5.0)
        assert any("约好去海底神殿探险" in doc for doc in index_probe.indexed_documents)
    finally:
        await agent.stop()
        await bus.cleanup()


# ---------------------------------------------------------------------------
# 并发执行与思考强度控制
# ---------------------------------------------------------------------------


class _BarrierParallelLLM:
    """用异步栅栏验证多笔提取真正并发进入 generate：只有全部到达栅栏才一起放行。"""

    def __init__(self, expected_parallel: int, replies: List[str]) -> None:
        self._expected = expected_parallel
        self._replies = list(replies)
        self._arrived = 0
        self._all_entered = asyncio.Event()
        self.calls: List[dict[str, Any]] = []

    async def generate(
        self,
        input: Any,
        *,
        profile: Optional[str] = None,
        system: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        on_delta: Any = None,
    ) -> Response:
        index = self._arrived
        self._arrived += 1
        self.calls.append(
            {
                "input": input,
                "profile": profile,
                "system": system,
                "reasoning_effort": reasoning_effort,
                "on_delta": on_delta,
            }
        )
        if self._arrived >= self._expected:
            self._all_entered.set()
        # 若为串行执行，这里会在第 1 笔永久卡死并触发 timeout；只有真并发才能三笔同时过栅栏
        await asyncio.wait_for(self._all_entered.wait(), timeout=3.0)
        return Response(success=True, content=self._replies[index])


class _NarrowSignatureLLM:
    """不接收 reasoning_effort 也不接收 **kwargs 的窄签名模型替身：验证能力探测不触发 TypeError。"""

    def __init__(self, replies: List[str]) -> None:
        self._replies = list(replies)
        self.call_count = 0

    async def generate(self, prompt: str, *, profile: Optional[str] = None, system: Optional[str] = None) -> Response:
        self.call_count += 1
        return Response(success=True, content=self._replies.pop(0))


async def test_settle_runs_extract_steps_in_parallel_and_preserves_downstream_order(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """archive / commitment / closure 三笔经 asyncio.gather 真正并发调用，返回后仍严格先了结旧承诺再建新承诺。"""
    session_id = await _ended_session(store)
    old = await store.commitments.insert_commitment(what="修铁轨", quote="下次修铁轨", now_ms_value=100)
    assert old is not None
    await _speech(
        store,
        session_id,
        "铁轨修完啦，改天去挖黑曜石",
        timestamp_ms=1_100,
        memory_refs=json.dumps([f"C#{old}"]),
    )

    llm = _BarrierParallelLLM(
        expected_parallel=3,
        replies=[
            '{"archive": [{"line": 1, "title": "把铁轨修完了", "quote": "铁轨修完啦"}]}',
            '{"commitments": [{"line": 1, "quote": "改天去挖黑曜石", "what": "去挖黑曜石", "to": "everyone",'
            ' "game": "Minecraft", "same_as": null}]}',
            '{"closed": [{"id": %d, "line": 1, "quote": "铁轨修完啦"}]}' % old,
        ],
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    assert len(llm.calls) == 3
    # 默认压低思考强度，避免整理阶段单笔狂想数万字超时
    assert [call["reasoning_effort"] for call in llm.calls] == ["low", "low", "low"]
    # 下游确定性顺序：旧承诺先被认出了结，因此同一句点了旧承诺编号的新答应仍能正常登记
    closed = await store.commitments.get_commitment(commitment_id=old)
    assert closed is not None and closed.status == "closed"
    open_list = await store.commitments.list_commitments(statuses=["open"])
    assert [item.what for item in open_list] == ["去挖黑曜石"]


async def test_settle_reasoning_effort_override_and_narrow_stub_compatibility(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """reasoning_effort=None 时不覆盖档位默认值；遇到不接收该参数的窄签名替身时优雅跳过不下发。"""
    session_a = await _ended_session(store, started_at_ms=1_000)
    await _speech(store, session_a, "今天聊得很开心", timestamp_ms=1_100)
    llm_default = _reply('{"archive": []}', '{"commitments": []}')
    settler_no_override = SessionSettler(
        sessions_repo=store.sessions,
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        event_repo=store.events,
        archive_repo=store.archive,
        llm_service=llm_default,
        prompt_manager=prompt_manager,
        clock=lambda: 7_777,
        reasoning_effort=None,
    )
    assert await settler_no_override.settle_session(session_a) is True
    assert all("reasoning_effort" not in call for call in llm_default.calls)

    session_b = await _ended_session(store, started_at_ms=5_000)
    await _speech(store, session_b, "明天继续挖矿", timestamp_ms=5_100)
    narrow_llm = _NarrowSignatureLLM(['{"archive": []}', '{"commitments": []}'])
    settler_narrow = _settler(store, narrow_llm, prompt_manager)
    assert await settler_narrow.settle_session(session_b) is True
    assert narrow_llm.call_count == 2


async def test_settle_respects_profile_reasoning_effort_and_falls_back_to_low_when_unset(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """未显式传构造参数时：若 model.toml 的 settle 档位已配 reasoning_effort（如 none）则尊重配置；留空时兜底 low。"""
    # 场景 1：settle 档位显式配了 reasoning_effort="none" 且指向 DeepSeek → 不被默认 low 覆盖，流式请求翻译为 thinking.disabled
    session_a = await _ended_session(store, started_at_ms=1_000)
    await _speech(store, session_a, "今天顺利下播啦", timestamp_ms=1_100)
    client_ds, sdk_ds = make_openai_client({"base_url": "https://api.deepseek.com"})
    sdk_ds.chat.completions.create.side_effect = [
        FakeStream([chunk(content='{"archive": []}'), chunk(usage=usage(10, 5))]),
        FakeStream([chunk(content='{"commitments": []}'), chunk(usage=usage(10, 5))]),
    ]
    async with engine_with(
        client_ds,
        {"settle": {"temperature": 0.3, "reasoning_effort": "none"}},
        base_url="https://api.deepseek.com",
    ) as manager:
        settler = _settler(store, manager, prompt_manager)
        assert await settler.settle_session(session_a) is True
    assert sdk_ds.chat.completions.create.await_count == 2
    for call in sdk_ds.chat.completions.create.await_args_list:
        assert "reasoning_effort" not in call.kwargs
        assert call.kwargs["extra_body"] == {"thinking": {"type": "disabled"}}

    # 场景 2：settle 档位 reasoning_effort 为空串（未配置）→ 兜底透传 low 到 SDK
    session_b = await _ended_session(store, started_at_ms=5_000)
    await _speech(store, session_b, "明天继续造房子", timestamp_ms=5_100)
    client_low, sdk_low = make_openai_client({"base_url": "https://api.deepseek.com"})
    sdk_low.chat.completions.create.side_effect = [
        FakeStream([chunk(content='{"archive": []}'), chunk(usage=usage(10, 5))]),
        FakeStream([chunk(content='{"commitments": []}'), chunk(usage=usage(10, 5))]),
    ]
    async with engine_with(
        client_low,
        {"settle": {"temperature": 0.3, "reasoning_effort": ""}},
        base_url="https://api.deepseek.com",
    ) as manager:
        settler = _settler(store, manager, prompt_manager)
        assert await settler.settle_session(session_b) is True
    assert [call.kwargs.get("reasoning_effort") for call in sdk_low.chat.completions.create.await_args_list] == [
        "low",
        "low",
    ]


@pytest.mark.parametrize("slow_effort", ["high", "max", "xhigh", "HIGH"])
async def test_settle_warns_once_for_slow_profile_reasoning_effort_without_overriding(
    store: SQLiteDatabase,
    prompt_manager: PromptManager,
    loguru_capture: Any,
    slow_effort: str,
) -> None:
    """settle 档位显式配置高思考慢档位（high/max/xhigh）时，单次整理仅告警一次且不篡改用户配置。"""
    session = await _ended_session(store, started_at_ms=2_000)
    await _speech(store, session, "今天把工坊收拾好了", timestamp_ms=2_100)
    await store.commitments.insert_commitment(
        what="下次把水车接通",
        quote="下次把水车接通",
        created_session_id=session - 1 if session > 1 else None,
        now_ms_value=1_000,
    )

    class _SlowProfileLLM(FakeLLMManager):
        def get_profile_reasoning_effort(self, profile: str) -> Optional[str]:
            return slow_effort if profile == "settle" else None

    llm = _SlowProfileLLM(
        responses=[
            Response(success=True, content='{"archive": []}'),
            Response(success=True, content='{"commitments": []}'),
            Response(success=True, content='{"closed": []}'),
        ]
    )
    settler = _settler(store, llm, prompt_manager)
    assert await settler.settle_session(session) is True

    # 3 笔并行调用均尊重用户显式档位（不覆盖成 low），且慢档告警单次整理仅记录 1 次不刷屏
    assert len(llm.calls) == 3
    assert all("reasoning_effort" not in call for call in llm.calls)
    slow_warnings = [
        r["message"] for r in loguru_capture.records if r["level"] == "WARNING" and "高思考强度" in r["message"]
    ]
    assert len(slow_warnings) == 1
    assert slow_effort in slow_warnings[0]
    assert "停机中断" in slow_warnings[0] and "low" in slow_warnings[0]


@pytest.mark.parametrize("fast_effort", ["low", "none", ""])
async def test_settle_does_not_warn_for_fast_or_unset_reasoning_effort(
    store: SQLiteDatabase,
    prompt_manager: PromptManager,
    loguru_capture: Any,
    fast_effort: str,
) -> None:
    """settle 档位配置 low/none 或留空时不产生高思考强度告警。"""
    session = await _ended_session(store, started_at_ms=3_000)
    await _speech(store, session, "今天播得很开心", timestamp_ms=3_100)

    class _FastProfileLLM(FakeLLMManager):
        def get_profile_reasoning_effort(self, profile: str) -> Optional[str]:
            return fast_effort if profile == "settle" else None

    llm = _FastProfileLLM(
        responses=[
            Response(success=True, content='{"archive": []}'),
            Response(success=True, content='{"commitments": []}'),
        ]
    )
    settler = _settler(store, llm, prompt_manager)
    assert await settler.settle_session(session) is True

    slow_warnings = [
        r["message"] for r in loguru_capture.records if r["level"] == "WARNING" and "高思考强度" in r["message"]
    ]
    assert slow_warnings == []


async def test_settle_cancel_reaps_parallel_step_tasks_cleanly(tmp_path: Path, prompt_manager: PromptManager) -> None:
    """外层取消 _extract 并发阶段时，所有在途子任务被显式取消并回收，关闭 SQLite 不会触发残留写库异常。"""
    db = SQLiteDatabase(tmp_path / "cancel_reap.db")
    await db.initialize()
    entered = 0
    all_entered = asyncio.Event()
    cancelled_count = 0
    block_forever = asyncio.Event()

    class _HangingParallelLLM:
        async def generate(self, input: Any, **kwargs: Any) -> Response:
            nonlocal entered, cancelled_count
            del input, kwargs
            entered += 1
            if entered >= 2:
                all_entered.set()
            try:
                await block_forever.wait()
            except asyncio.CancelledError:
                cancelled_count += 1
                raise
            return Response(success=True, content="{}")

    try:
        session_id = await _ended_session(db)
        await _speech(db, session_id, "今天来测试取消回收", timestamp_ms=1_100)
        settler = _settler(db, _HangingParallelLLM(), prompt_manager)
        material = await settler._collect_material(
            (await db.sessions.get_live_session(live_session_id=session_id)),
            await db.chat.list_session_speech_for_settle(live_session_id=session_id),
        )
        task = asyncio.create_task(settler._extract(material))
        await asyncio.wait_for(all_entered.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # 两个并发子任务必须在外层退出前全部收到取消并完成回收
        assert cancelled_count == 2
    finally:
        await db.close()


async def test_settle_progress_correction_not_flagged_unhandled_and_feeds_closure_context(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """verdict='progress' 的更正既不会在下播报假 unhandled 告警，也会与本场已结案更正一并注入了结旧承诺上下文。"""
    s1 = await _ended_session(store, started_at_ms=1_000)
    prev_chat = await _speech(store, s1, "营地东门还没封顶", timestamp_ms=1_500)
    await store.sessions.apply_settlement(
        live_session_id=s1,
        settled_at_ms=2_100,
        now_ms_value=2_100,
        archive_lines=[
            PendingArchiveLine(
                text="Minecraft：营地东门还没封顶",
                quote="营地东门还没封顶",
                evidence_chat_id=int(prev_chat),
                game="Minecraft",
                in_snapshot=True,
            )
        ],
        commitments=[],
        closures=[],
        settle_report=None,
    )
    snap = await store.archive.latest_snapshot(kind="live", min_duration_ms=0)
    assert snap is not None and len(snap.lines) == 1
    arch_id = int(snap.lines[0].line.id)

    comm_open = await store.commitments.insert_commitment(
        what="补还 PlayerA 三颗钻石",
        quote="下次还你三颗钻石",
        game="Minecraft",
        created_session_id=s1,
        now_ms_value=1_600,
    )
    comm_closed = await store.commitments.insert_commitment(
        what="帮 PlayerB 修木桥",
        quote="帮你修好木桥",
        game="Minecraft",
        created_session_id=s1,
        now_ms_value=1_700,
    )
    assert comm_open is not None and comm_closed is not None

    s2 = await _ended_session(store, started_at_ms=5_000_000)
    await _speech(store, s2, "今天先往 PlayerA 箱子里放了两颗钻石，还差一颗下次补上", timestamp_ms=5_015_000)

    # 1. 对档案行记录一条 progress（模拟异常/边界情况）→ 不应被误判 unhandled，也不能当 drop 依据
    corr_arch_prog = await store.memory_corrections.insert_and_apply(
        live_session_id=s2,
        target_kind="archive",
        archive_line_id=arch_id,
        verdict="progress",
        summary="东门搭了一半框架",
        evidence_kind="game_receipt",
        evidence_quote="搭好框架",
        source="streamer",
        created_at_ms=14_000,
    )
    # 2. 对 comm_open 记录一条 progress（仍保持 open）
    corr_comm_prog = await store.memory_corrections.insert_and_apply(
        live_session_id=s2,
        target_kind="commitment",
        commitment_id=comm_open,
        verdict="progress",
        summary="已存进 2 颗钻石，还欠 1 颗",
        evidence_kind="game_receipt",
        evidence_quote="往 PlayerA 放的木桶存进了 2 个钻石",
        source="streamer",
        created_at_ms=15_100,
    )
    # 3. 对 comm_closed 当场结案 done（已改为 closed）
    corr_comm_done = await store.memory_corrections.insert_and_apply(
        live_session_id=s2,
        target_kind="commitment",
        commitment_id=comm_closed,
        verdict="done",
        summary="木桥已经修完并验收",
        evidence_kind="game_receipt",
        evidence_quote="木桥完工",
        source="streamer",
        created_at_ms=16_000,
    )

    llm = _reply(
        '{"previous": [{"old": 1, "op": "keep"}], "archive": []}',
        '{"commitments": []}',
        '{"closed": []}',
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(s2) is True

    # 了结旧承诺调用（第 3 笔）的提示词同时看见 progress 进展与本场已通过 correction 结案的承诺
    closure_prompt = str(llm.calls[2]["input"])
    assert "【本场承诺场内更正与进展" in closure_prompt
    assert f"约#{comm_open} [本场进展·仍未了结] 已存进 2 颗钻石，还欠 1 颗" in closure_prompt
    assert f"约#{comm_closed} [场内已结案·做完了] 木桥已经修完并验收" in closure_prompt

    # 三条更正全部标为 applied，不产生任何 unhandled 假告警
    corrs = {row.id: row for row in await store.memory_corrections.list_by_session(live_session_id=s2)}
    assert corrs[corr_arch_prog.id].settled_disposition == "applied"
    assert corrs[corr_comm_prog.id].settled_disposition == "applied"
    assert corrs[corr_comm_done.id].settled_disposition == "applied"

    sess2 = await store.sessions.get_live_session(live_session_id=s2)
    assert sess2 is not None
    unregistered = json.loads(sess2.settle_report)["unregistered"] if sess2.settle_report else []
    assert unregistered == []

    # comm_open 仍为 open，comm_closed 仍为 closed
    assert (await store.commitments.get_commitment(commitment_id=comm_open)).status == "open"
    assert (await store.commitments.get_commitment(commitment_id=comm_closed)).status == "closed"


async def test_settle_cross_promise_correction_visible_counted_but_no_disposition(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """跨端约定结案留痕行：下播取料可见、计入 corrections_made 指标，但不触发承诺处置也不报 unhandled。"""
    s1 = await _ended_session(store, started_at_ms=1_000)
    comm = await store.commitments.insert_commitment(
        what="帮 PlayerA 修风车",
        quote="下次帮你修风车",
        game="Minecraft",
        created_session_id=s1,
        now_ms_value=1_600,
    )
    assert comm is not None

    s2 = await _ended_session(store, started_at_ms=5_000_000)
    await _speech(store, s2, "风车修好啦", timestamp_ms=5_015_000)

    # 跨端约#N 结案留痕（工具结案成功后写的只记录行；N 是 MaiGO 中心编号，本地承诺表无对应行）
    await store.memory_corrections.insert_record(
        live_session_id=s2,
        target_kind="cross_promise",
        verdict="done",
        summary="风车已经修好",
        evidence_kind="self_seen",
        target_number=82,
        source="streamer",
        created_at_ms=15_000,
    )

    llm = _reply(
        '{"previous": [], "archive": []}',
        '{"commitments": []}',
        '{"closed": []}',
    )
    settler = _settler(store, llm, prompt_manager)

    assert await settler.settle_session(s2) is True

    # 取料（第 1 笔）提示词可见该留痕，且明示无需处理；了结旧承诺调用的承诺更正段不收它
    archive_prompt = str(llm.calls[0]["input"])
    assert "跨端约#82" in archive_prompt
    assert "跨端约定结案留痕（本地无对应行，无需处理）" in archive_prompt
    if len(llm.calls) > 2:
        assert "跨端约#82" not in str(llm.calls[2]["input"])

    # 处置回填为 applied（不产生 unhandled 复核告警）
    rows = await store.memory_corrections.list_by_session(live_session_id=s2)
    assert len(rows) == 1 and rows[0].settled_disposition == "applied"

    sess2 = await store.sessions.get_live_session(live_session_id=s2)
    assert sess2 is not None and sess2.settle_report is not None
    report = SettleReport.model_validate_json(sess2.settle_report)
    assert report.unregistered == []
    # 统计指标计入该留痕行
    assert report.side_effects is not None and report.side_effects.corrections_made == 1


async def test_settle_viewer_names_guard_excludes_known_player_aliases(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """下播档案标题观众名护栏排除已知游戏玩家常用称呼：撞名玩家别名放行，纯观众昵称仍拦截。"""
    session_id = await _ended_session(store, started_at_ms=2_000_000)
    await _speech(store, session_id, "今天跟阿甲小队把仓库修好了", timestamp_ms=2_010_000)
    await _speech(store, session_id, "谢谢路人观众甲提醒我们带火把", timestamp_ms=2_020_000)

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

    llm = _reply(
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


@pytest.mark.parametrize(
    ("raw", "limit", "expected"),
    [
        # 48 字上限内包含较长英文账号名时完整保留，不再在 30 字处截裂
        (
            "Minecraft：和同伴 PartnerAlpha 一起修好了河边的大水车与传动轴",
            MAX_TITLE_CHARS,
            "Minecraft：和同伴 PartnerAlpha 一起修好了河边的大水车与传动轴",
        ),
        # 落点恰好切在 PartnerAlpha 中间时回退到该词之前，绝不产出半截英文账号名
        (
            "Minecraft：在矿洞入口遇到了热心同伴 PartnerAlpha 并收下补给",
            30,
            "Minecraft：在矿洞入口遇到了热心同伴",
        ),
        # 带下划线和数字的英文 ID 同样视作连续词边界
        (
            "Minecraft：和队友 Player_01_Alpha 合作点亮了整片矿洞",
            20,
            "Minecraft：和队友",
        ),
        # 切在中文之间时照常按上限截断
        ("这是一段全中文而且长度明显超过限制的档案标题文本", 12, "这是一段全中文而且长度明"),
        # 极端情况：整条标题开头就是超长单个英文词，兜底截到上限避免退化成空串
        ("SuperLongIdentifierWithoutSpacesOrChineseChars", 16, "SuperLongIdentif"),
        # 极端情况：首字符为孤立标点紧跟超长英文词，避免回退成孤立单字符标点
        ("（SuperLongIdentifierWithoutSpacesOrChineseChars）", 16, "（SuperLongIdenti"),
    ],
    ids=[
        "within-48-keeps-id",
        "cut-mid-ascii-id",
        "cut-mid-underscore-id",
        "chinese-cut",
        "leading-overlong-word",
        "leading-punct-overlong-word",
    ],
)
def test_clip_title_avoids_splitting_ascii_identifiers(raw: str, limit: int, expected: str) -> None:
    """档案与承诺标题上限放宽至 48 字，且截断落点切在连续 ASCII 账号名中间时回退到词前不切半截。"""
    assert MAX_TITLE_CHARS == 48
    clipped = clip_title(raw, limit)
    assert clipped == expected
    assert len(clipped) <= limit
