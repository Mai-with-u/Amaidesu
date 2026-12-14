"""下播整理主链路：取料、引文与许诺校验、档案快照、失败重试与并发调度。"""

from __future__ import annotations

import asyncio
import json
from typing import Any, List, Tuple

import pytest

from src.agents.streamer.memory.settle import (
    MAX_ATTEMPTS,
    MAX_TITLE_CHARS,
    SettleError,
    clip_title,
    parse_json_object,
)
from src.modules.llm.payload import Response
from src.modules.prompts import PromptManager
from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.models.memory import SettleReport
from tests.agents.streamer.settle.helpers import ended_session, make_settler, reply, speech, viewer_message
from tests.modules.llm.fakes import FakeLLMManager


async def test_settle_writes_archive_new_commitment_and_closure(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    session_id = await ended_session(store)
    old = await store.commitments.insert_commitment(what="继续炸 TNT", quote="下次接着炸 TNT", now_ms_value=100)
    assert old is not None
    await speech(store, session_id, "下次接着讲那个鬼故事的结局", timestamp_ms=1_100)
    await speech(store, session_id, "TNT 炸完啦", timestamp_ms=1_200)
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="Minecraft",
        event_type="milestone",
        message="TNT 炸完了",
        timestamp_ms=1_250,
    )

    llm = reply(
        '{"archive": [{"line": 1, "title": "答应了讲鬼故事的结局", "quote": "下次接着讲那个鬼故事的结局"}]}',
        '{"commitments": [{"line": 1, "quote": "下次接着讲那个鬼故事的结局",'
        ' "what": "接着讲鬼故事的结局", "to": "everyone", "game": "Minecraft", "same_as": null}]}',
        '{"closed": [{"id": %d, "line": 2, "quote": "TNT 炸完啦"}]}' % old,
    )
    settler = make_settler(store, llm, prompt_manager)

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
    session_id = await ended_session(store)
    old = await store.commitments.insert_commitment(what="画生日贺图", quote="下播给你画张生日贺图", now_ms_value=100)
    assert old is not None
    await speech(store, session_id, "生日贺图那个我是真弄不来，跟你说声抱歉", timestamp_ms=1_100)

    llm = reply(
        '{"archive": []}',
        '{"commitments": []}',
        '{"closed": [{"id": %d, "line": 1, "quote": "生日贺图那个我是真弄不来"}]}' % old,
    )
    settler = make_settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    close_prompt = llm.calls[2]["input"]
    for kind in ("做完了", "不做了", "坦白做不到", "换了个方式兑现"):
        assert kind in close_prompt
    closed = await store.commitments.get_commitment(commitment_id=old)
    assert closed is not None and closed.status == "closed"


async def test_material_numbers_lines_and_resolves_reply_target(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    session_id = await ended_session(store)
    await viewer_message(store, session_id, content="主播下次还炸 TNT 吗", message_id="m812")
    await speech(store, session_id, "炸，下次接着炸", reply_to_message_id="m812")

    llm = reply('{"archive": []}', '{"commitments": []}')
    settler = make_settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    prompt = llm.calls[0]["input"]
    assert "#1 " in prompt and "你" in prompt
    assert "回复观众1「主播下次还炸 TNT 吗」" in prompt


# ---------------------------------------------------------------------------
# 校验：引文、游戏、对谁、不重复
# ---------------------------------------------------------------------------


async def test_quote_must_be_verbatim_else_reported(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    session_id = await ended_session(store)
    await speech(store, session_id, "下次接着讲那个鬼故事的结局")
    llm = reply(
        '{"archive": [{"line": 1, "title": "改写过的话", "quote": "下次讲鬼故事"}]}',
        '{"commitments": []}',
    )
    settler = make_settler(store, llm, prompt_manager)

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
    session_id = await ended_session(store)
    chat_id = await speech(store, session_id, "广场过去一看，都铺到南边了，石砖一块没缺，白操心", timestamp_ms=1_100)
    await speech(store, session_id, "明天接着去北边铺广场", timestamp_ms=1_200)
    llm = reply(
        '{"archive": [{"line": 2, "title": "广场铺完了", "quote": "石砖一块没缺，白操心"}]}',
        '{"commitments": []}',
    )
    settler = make_settler(store, llm, prompt_manager)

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
    session_id = await ended_session(store)
    await speech(store, session_id, "广场过去一看，都铺到南边了，石砖一块没缺，白操心")
    llm = reply(
        '{"archive": [{"line": 1, "title": "改写过的话", "quote": "广场已经全都铺好了"}]}',
        '{"commitments": []}',
    )
    settler = make_settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    assert await store.archive.list_lines(live_session_id=session_id) == []
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settle_report is not None
    report = SettleReport.model_validate_json(row.settle_report)
    assert report.unregistered and report.quote_rescues == []


async def test_quote_over_length_limit_stays_rejected(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    """超过长度上限的引文即使逐字存在于台词里也照旧拒：长度上限不因兜底放宽。"""
    session_id = await ended_session(store)
    long_line = "广场过去一看，都铺到南边了，石砖一块没缺，白操心" + "沿路还数了一遍砖缝，" * 6
    assert len(long_line) > 80
    await speech(store, session_id, long_line)
    llm = reply(
        f'{{"archive": [{{"line": 1, "title": "整句全抄", "quote": "{long_line}"}}]}}',
        '{"commitments": []}',
    )
    settler = make_settler(store, llm, prompt_manager)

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
    session_id = await ended_session(store)
    await speech(store, session_id, "你们说我该不该去北边看看呢？", timestamp_ms=1_100)
    await speech(store, session_id, "算了今天先不去", timestamp_ms=1_200)
    llm = reply(
        '{"archive": [{"line": 2, "title": "想去北边", "quote": "该不该去北边看看呢？"}]}',
        '{"commitments": []}',
    )
    settler = make_settler(store, llm, prompt_manager)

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
    session_id = await ended_session(store, started_at_ms=5_000_000)
    chat_id = await speech(store, session_id, "炉子点上火了，海带烤上啦", timestamp_ms=5_000_100)
    await speech(store, session_id, "海带真香", timestamp_ms=5_000_200)
    llm = reply(
        '{"previous": ['
        ' {"old": 1, "op": "keep"},'
        ' {"old": 2, "op": "keep"},'
        ' {"old": 3, "op": "replace", "line": 2, "title": "Minecraft：炉子点火烤海带", "quote": "炉子点上火了"}],'
        ' "archive": []}',
        '{"commitments": []}',
    )
    settler = make_settler(store, llm, prompt_manager)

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
    session_id = await ended_session(store)
    await speech(store, session_id, "等我把屋顶盖完就请大家来参观")
    llm = reply(
        '{"archive": []}',
        '{"commitments": [{"line": 1, "quote": "等我把屋顶盖完就请大家来参观",'
        ' "what": "请大家参观屋顶", "to": "everyone", "game": "不是本场玩的", "same_as": null}]}',
    )
    settler = make_settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    commitments = await store.commitments.list_commitments()
    assert len(commitments) == 1 and commitments[0].game is None


async def test_game_commitment_sticks_to_enabled_game_without_session_events(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """开错后马上重开的一两分钟里一条游戏事件都没记下：承诺明明是游戏里的事，挂到启用了的游戏
    Agent 上照样算数，不会因为挂不上游戏而进记忆摘要、不玩这个游戏时也被念叨。"""
    session_id = await ended_session(store)
    await speech(store, session_id, "这口气我记着了，下次接着救那块墓碑的女仆")
    llm = reply(
        '{"archive": []}',
        '{"commitments": [{"line": 1, "quote": "下次接着救那块墓碑的女仆",'
        ' "what": "接着救墓碑女仆", "to": "everyone", "game": "Minecraft", "same_as": null}]}',
    )
    settler = make_settler(store, llm, prompt_manager, games=["Minecraft"])

    assert await settler.settle_session(session_id) is True
    commitments = await store.commitments.list_commitments()
    assert len(commitments) == 1 and commitments[0].game == "Minecraft"


async def test_archive_and_commitments_carry_the_save_they_were_said_in(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """一场里从老档换到新档：挂游戏的档案与承诺按那句话说出口的时刻记下存档，不挂游戏的不记；
    模型看到事件标着存档、换过存档有说明、旧承诺标着挂在哪个存档。"""
    session_id = await ended_session(store)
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
    await speech(store, session_id, "麦子全收进仓库了，一粒没剩", timestamp_ms=1_200)
    await speech(store, session_id, "新世界出生点旁边就有村子，下回先去村里换绿宝石", timestamp_ms=1_600)
    await speech(store, session_id, "今天的猜谜大家猜得好准", timestamp_ms=1_700)
    llm = reply(
        '{"archive": ['
        '{"line": 1, "title": "Minecraft：麦子收完", "quote": "麦子全收进仓库了", "game": "Minecraft",'
        ' "evidence": "记录#1"},'
        '{"line": 2, "title": "Minecraft：出生点旁边有村子", "quote": "新世界出生点旁边就有村子", "game": "Minecraft「新档」"},'
        '{"line": 3, "title": "猜谜环节", "quote": "今天的猜谜大家猜得好准", "game": null}]}',
        '{"commitments": [{"line": 2, "quote": "下回先去村里换绿宝石",'
        ' "what": "去村里换绿宝石", "to": "everyone", "game": "Minecraft", "same_as": null}]}',
        '{"closed": []}',
    )
    settler = make_settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True

    lines = await store.archive.list_lines(live_session_id=session_id)
    assert [(line.text, line.game, line.save_id, line.save_name) for line in lines] == [
        ("Minecraft：她说麦子收完（游戏记录里没核实到）", "Minecraft", "a", "老档"),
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
    session_id = await ended_session(store)
    for kind, place, at_ms in (
        ("remembered", "海边营地", 1_050),
        ("near", "海边营地", 1_100),
        ("left", "海边营地", 1_400),
    ):
        await store.events.insert_place_mark(
            live_session_id=session_id, game="Minecraft", kind=kind, place=place, timestamp_ms=at_ms
        )
    await speech(store, session_id, "灯塔终于盖好了，晚上亮起来真好看", timestamp_ms=1_200)
    await speech(store, session_id, "回海边营地的路上捡到一只小猫", timestamp_ms=1_500)
    await speech(store, session_id, "这只猫就叫团子吧", timestamp_ms=1_600)
    llm = reply(
        '{"archive": ['
        '{"line": 1, "title": "Minecraft：灯塔盖好了", "quote": "灯塔终于盖好了", "game": "Minecraft",'
        ' "keywords": ["灯塔", "晚上亮", "房子"], "place": "海边营地"},'
        '{"line": 2, "title": "Minecraft：捡到小猫", "quote": "捡到一只小猫", "game": "Minecraft",'
        ' "keywords": ["小猫"], "place": "海边营地"},'
        '{"line": 3, "title": "Minecraft：猫叫团子", "quote": "这只猫就叫团子吧", "game": "Minecraft",'
        ' "keywords": ["团子"], "place": "海边营地"}]}',
        '{"commitments": []}',
    )
    settler = make_settler(store, llm, prompt_manager)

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
    session_id = await ended_session(store)
    await speech(store, session_id, "行，下次给你盖个小房子")
    llm = reply(
        '{"archive": []}',
        '{"commitments": [{"line": 1, "quote": "行，下次给你盖个小房子",'
        ' "what": "给 ta 盖小房子", "to": "person", "game": null, "same_as": null}]}',
    )
    settler = make_settler(store, llm, prompt_manager)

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
    session_id = await ended_session(store)
    await viewer_message(store, session_id, content="能不能给我盖个小房子", message_id="m900")
    await speech(store, session_id, "行，下次给你盖个小房子", reply_to_message_id="m900")
    llm = reply(
        '{"archive": []}',
        '{"commitments": [{"line": 1, "quote": "行，下次给你盖个小房子",'
        ' "what": "给 ta 盖小房子", "to": "person", "game": null, "same_as": null}]}',
    )
    settler = make_settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    commitments = await store.commitments.list_commitments()
    assert len(commitments) == 1 and commitments[0].viewer_id == 9


async def test_same_as_void_goes_to_report_and_open_is_skipped(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    session_id = await ended_session(store)
    voided = await store.commitments.insert_commitment(what="判过误记的事", now_ms_value=100)
    opened = await store.commitments.insert_commitment(what="还没了结的事", now_ms_value=100)
    assert voided is not None and opened is not None
    await store.commitments.void_commitment(commitment_id=voided)
    await speech(store, session_id, "那个明天再做吧")

    llm = reply(
        '{"archive": []}',
        '{"commitments": ['
        '{"line": 1, "quote": "那个明天再做吧", "what": "明天再做", "to": "everyone",'
        ' "game": null, "same_as": %d},'
        '{"line": 1, "quote": "那个明天再做吧", "what": "又说一遍", "to": "everyone",'
        ' "game": null, "same_as": %d}]}' % (voided, opened),
        '{"closed": []}',
    )
    settler = make_settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    assert await store.commitments.count_commitments() == 2  # 只多出被作废那条的墓碑与原有那条
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settle_report is not None
    report = json.loads(row.settle_report)
    assert len(report["unregistered"]) == 1
    assert "已判误记" in report["unregistered"][0]["reason"]


async def test_memory_refs_line_is_not_registered_again(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    session_id = await ended_session(store)
    await speech(store, session_id, "接着讲上次那个鬼故事", memory_refs='["约#5"]')
    llm = reply(
        '{"archive": []}',
        '{"commitments": [{"line": 1, "quote": "接着讲上次那个鬼故事", "what": "讲鬼故事",'
        ' "to": "everyone", "game": null, "same_as": null}]}',
    )
    settler = make_settler(store, llm, prompt_manager)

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
    session_id = await ended_session(store)
    old = await store.commitments.insert_commitment(what="画一张头像", quote="下次给你画张头像", now_ms_value=100)
    assert old is not None
    line = "头像我是真画不了，下次用方块给你拼一幅"
    await speech(store, session_id, line, memory_refs=f'["约#{old}"]')

    llm = reply(
        '{"archive": []}',
        '{"commitments": [{"line": 1, "quote": "下次用方块给你拼一幅", "what": "用方块拼一幅头像",'
        ' "to": "everyone", "game": null, "same_as": null}]}',
        '{"closed": [{"id": %d, "line": 1, "quote": "头像我是真画不了"}]}' % old,
    )
    settler = make_settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    closed = await store.commitments.get_commitment(commitment_id=old)
    assert closed is not None and closed.status == "closed"
    opened = await store.commitments.list_commitments(statuses=["open"])
    assert [item.what for item in opened] == ["用方块拼一幅头像"]


async def test_dropped_speech_is_not_material(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    session_id = await ended_session(store)
    await speech(store, session_id, "没送到观众面前的这句", dropped_at_ms=1_150)
    await speech(store, session_id, "送到了的这句", timestamp_ms=1_300)
    llm = reply(
        '{"archive": [{"line": 1, "title": "当成第 1 行", "quote": "没送到观众面前的这句"}]}',
        '{"commitments": []}',
    )
    settler = make_settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    prompt = llm.calls[0]["input"]
    assert "没送到观众面前的这句" not in prompt
    assert await store.archive.list_lines(live_session_id=session_id) == []


# ---------------------------------------------------------------------------
# 滚动档案快照：对上一份逐行挑留、去掉、替换，只引用原行
# ---------------------------------------------------------------------------


async def _previous_archive(store: SQLiteDatabase) -> int:
    """上一场（滚动之前的旧场次）：取了名、种了菜、炉子没点火。"""
    previous = await ended_session(store, started_at_ms=1_000)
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
    session_id = await ended_session(store, started_at_ms=5_000_000)
    await speech(store, session_id, "炉子点上火了，海带烤上啦", timestamp_ms=5_000_100)

    llm = reply(
        '{"previous": [{"old": 1, "op": "keep", "lasting": true},'
        ' {"old": 3, "op": "replace", "line": 1, "title": "Minecraft：炉子点火烤海带", "quote": "炉子点上火了"}],'
        ' "archive": []}',
        '{"commitments": []}',
    )
    settler = make_settler(store, llm, prompt_manager)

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
    session_id = await ended_session(store, started_at_ms=5_000_000)
    await speech(store, session_id, "那个炉子我拆了，不要了", timestamp_ms=5_000_100)
    llm = reply(
        '{"previous": [{"old": 1, "op": "drop", "reason": "一次性遭遇", "line": 1},'
        ' {"old": 2, "op": "drop", "reason": "这场没提到", "line": 1},'
        ' {"old": 3, "op": "drop", "reason": "了结：她说炉子拆了", "line": 1}, {"old": 9, "op": "drop"}],'
        ' "archive": []}',
        '{"commitments": []}',
    )

    assert await make_settler(store, llm, prompt_manager).settle_session(session_id) is True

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
    session_id = await ended_session(store, started_at_ms=5_000_000)
    await speech(store, session_id, "诶又卡了，我重开一下", timestamp_ms=5_000_100)
    settler = make_settler(store, reply("{}", '{"commitments": []}'), prompt_manager)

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
    session_id = await ended_session(store, started_at_ms=5_000_000)
    await speech(store, session_id, "今天就聊聊天", timestamp_ms=5_000_100)
    settler = make_settler(store, reply('{"previous": "全部", "archive": []}'), prompt_manager)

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
    session_id = await ended_session(store)
    await speech(store, session_id, "下次接着讲那个鬼故事的结局")
    settler = make_settler(store, FakeLLMManager(fail=True), prompt_manager)

    assert await settler.settle_session(session_id) is False
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None
    assert row.settled_at_ms is None and row.settle_attempts == 1
    report = json.loads(row.settle_report or "{}")
    assert "模型调用失败" in report["failure_reason"]


async def test_settle_stops_after_attempt_limit(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    session_id = await ended_session(store)
    await speech(store, session_id, "下次接着讲那个鬼故事的结局")
    settler = make_settler(store, FakeLLMManager(fail=True), prompt_manager)

    for _ in range(MAX_ATTEMPTS):
        assert await settler.settle_session(session_id) is False
    llm_after = make_settler(store, FakeLLMManager(), prompt_manager)
    assert await llm_after.settle_pending() == 0
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settle_attempts == MAX_ATTEMPTS


async def test_session_without_speech_is_settled_without_model_call(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    session_id = await ended_session(store)
    llm = FakeLLMManager()
    settler = make_settler(store, llm, prompt_manager)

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
    session_id = await ended_session(store)
    await speech(store, session_id, "下次接着讲那个鬼故事的结局", timestamp_ms=1_100)
    llm = reply(
        '{"archive": [{"line": 1, "title": "答应了讲鬼故事的结局", "quote": "下次接着讲那个鬼故事的结局"}]}',
        '{"commitments": []}',
    )
    settler = make_settler(store, llm, prompt_manager, cue_log_repo=_BrokenCueLog())

    assert await settler.settle_session(session_id) is True

    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settled_at_ms == 7_777 and row.settle_attempts == 0
    assert row.settle_report is None
    assert [line.text for line in await store.archive.list_lines(live_session_id=session_id)] == [
        "答应了讲鬼故事的结局"
    ]


async def test_rehearsal_session_is_not_settled(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    session_id = await ended_session(store, kind="rehearsal")
    await speech(store, session_id, "彩排里说的话")
    llm = FakeLLMManager()
    settler = make_settler(store, llm, prompt_manager)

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
    session_id = await ended_session(store)
    await speech(store, session_id, "下次接着讲那个鬼故事的结局")
    archive = '{"archive": [{"line": 1, "title": "答应了讲鬼故事的结局", "quote": "下次接着讲那个鬼故事的结局"}]}'
    llm = reply(archive, '{"commitments": []}', archive, '{"commitments": []}')
    settler = make_settler(store, llm, prompt_manager)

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
    session_id = await ended_session(store)
    opened = await store.commitments.insert_commitment(what="还没了结的事", now_ms_value=100)
    voided = await store.commitments.insert_commitment(what="判过误记的事", now_ms_value=100)
    assert opened is not None and voided is not None
    await store.commitments.void_commitment(commitment_id=voided)
    await speech(store, session_id, "那个明天再做吧")

    llm = reply(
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
    settler = make_settler(store, llm, prompt_manager)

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
    session_id = await ended_session(store)
    first = await store.commitments.insert_commitment(what="旧的 A", now_ms_value=100)
    second = await store.commitments.insert_commitment(what="旧的 B", now_ms_value=100)
    third = await store.commitments.insert_commitment(what="旧的 C", now_ms_value=100)
    assert first is not None and second is not None and third is not None
    await speech(store, session_id, "TNT 炸完啦")

    llm = reply(
        '{"archive": []}',
        '{"commitments": []}',
        '{"closed": ['
        '{"id": "约#%d", "line": 1, "quote": "TNT 炸完啦"},'
        '{"id": "#%d", "line": 1, "quote": "TNT 炸完啦"},'
        '{"id": "档#%d", "line": 1, "quote": "TNT 炸完啦"},'
        '{"id": "乱写", "line": 1, "quote": "TNT 炸完啦"}]}' % (first, second, third),
    )
    settler = make_settler(store, llm, prompt_manager)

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
    session_id = await ended_session(store)
    await speech(store, session_id, "下次接着讲鬼故事")
    await speech(store, session_id, "改天给大家唱首歌", timestamp_ms=1_200)

    llm = reply(
        '{"archive": []}',
        '{"commitments": ['
        '{"line": "#1", "quote": "下次接着讲鬼故事", "what": "接着讲鬼故事", "to": "everyone",'
        ' "game": null, "same_as": "无"},'
        '{"line": 2, "quote": "改天给大家唱首歌", "what": "给大家唱首歌", "to": "everyone",'
        ' "game": null, "same_as": "null"}]}',
        '{"closed": []}',
    )
    settler = make_settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    rows = await store.commitments.list_commitments(statuses=["open"])
    assert sorted(row.what for row in rows) == ["接着讲鬼故事", "给大家唱首歌"]
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.settle_report is None, "两条都正常登记，不该有未登记清单"


async def test_quote_accepts_compressed_whitespace(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    """给模型看的是压缩空白后的台词，模型照抄压缩文本也要通过逐字引文校验。"""
    session_id = await ended_session(store)
    await speech(store, session_id, "下次   接着讲那个鬼故事的结局\n讲完再睡")

    llm = reply(
        '{"archive": [{"line": 1, "title": "讲完鬼故事", "quote": "下次 接着讲那个鬼故事的结局"}]}',
        '{"commitments": [{"line": 1, "quote": "下次 接着讲那个鬼故事的结局",'
        ' "what": "讲完鬼故事", "to": "everyone", "game": null, "same_as": null}]}',
    )
    settler = make_settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    assert [line.text for line in await store.archive.list_lines(live_session_id=session_id)] == ["讲完鬼故事"]
    assert await store.commitments.count_commitments(statuses=["open"]) == 1


async def test_requeued_session_replaces_archive_and_commitments(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    session_id = await ended_session(store)
    await speech(store, session_id, "下次接着讲鬼故事", timestamp_ms=1_100)
    await speech(store, session_id, "下次一起盖房子", timestamp_ms=1_200)
    llm = reply(
        '{"archive": [{"line": 1, "title": "旧档案", "quote": "下次接着讲鬼故事"}]}',
        '{"commitments": [{"line": 1, "quote": "下次接着讲鬼故事", "what": "讲鬼故事",'
        ' "to": "everyone", "game": null, "same_as": null}]}',
        '{"archive": [{"line": 2, "title": "新档案", "quote": "下次一起盖房子"}]}',
        '{"commitments": [{"line": 2, "quote": "下次一起盖房子", "what": "盖房子",'
        ' "to": "everyone", "game": null, "same_as": null}]}',
    )
    settler = make_settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    assert await store.sessions.requeue_settlement(live_session_id=session_id)
    assert await settler.settle_session(session_id) is True

    lines = await store.archive.list_lines(live_session_id=session_id)
    assert [line.text for line in lines] == ["新档案"], "重新整理应整场替换档案行"
    open_whats = [row.what for row in await store.commitments.list_commitments(statuses=["open"])]
    assert open_whats == ["盖房子"], "本场上次登记且未了结的承诺应被替换，不重复登记"


async def test_type_change_during_settle_discards_result(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    """整理途中场次被改成彩排：写入侧复核类型，整场结果作废，不记为整理失败。"""
    session_id = await ended_session(store)
    await speech(store, session_id, "下次接着讲鬼故事")
    gate = asyncio.Event()
    llm = FakeLLMManager(response=Response(success=True, content='{"archive": []}'), gate=gate)
    settler = make_settler(store, llm, prompt_manager)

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
    session_id = await ended_session(store)
    await speech(store, session_id, "下次接着讲鬼故事")
    gate = asyncio.Event()
    llm = FakeLLMManager(response=Response(success=True, content='{"archive": []}'), gate=gate)
    settler = make_settler(store, llm, prompt_manager)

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
    session_id = await ended_session(store)
    await speech(store, session_id, "下次接着讲鬼故事")
    gate = asyncio.Event()
    llm = FakeLLMManager(response=Response(success=True, content='{"archive": []}'), gate=gate)
    settler = make_settler(store, llm, prompt_manager)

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
    later = await ended_session(store, started_at_ms=3_000)
    earlier = await ended_session(store, started_at_ms=1_000)
    middle = await ended_session(store, started_at_ms=2_000)
    await speech(store, earlier, "第一场的话", timestamp_ms=1_100)
    await speech(store, middle, "第二场的话", timestamp_ms=2_100)
    await speech(store, later, "第三场的话", timestamp_ms=3_100)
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
    settler = make_settler(store, llm, prompt_manager)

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
    session_id = await ended_session(store)
    voided = await store.commitments.insert_commitment(what="判过误记的事", now_ms_value=100)
    opened = await store.commitments.insert_commitment(what="还没了结的事", now_ms_value=100)
    assert voided is not None and opened is not None
    await store.commitments.void_commitment(commitment_id=voided)
    await speech(store, session_id, "那个事我做完了")

    llm = reply(
        '{"archive": []}',
        '{"commitments": []}',
        '{"closed": [{"id": %d, "line": 1, "quote": "那个事我做完了"},'
        ' {"id": %d, "line": 1, "quote": "那个事我做完了"}]}' % (voided, opened),
    )
    settler = make_settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    voided_row = await store.commitments.get_commitment(commitment_id=voided)
    assert voided_row is not None and voided_row.status == "void", "运营者判过误记的条目不能被模型了结"
    opened_row = await store.commitments.get_commitment(commitment_id=opened)
    assert opened_row is not None and opened_row.status == "closed", "未了结的承诺正常了结"
    assert any("不是未了结的旧承诺" in record["message"] for record in loguru_capture.records)


async def test_commitment_to_simulated_viewer_is_reported(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    """规-12：回应的是模拟观众的弹幕时，不当成对真实观众的承诺。"""
    session_id = await ended_session(store)
    await viewer_message(store, session_id, content="能不能给我盖个小房子", message_id="m900", simulated=True)
    await speech(store, session_id, "行，下次给你盖个小房子", reply_to_message_id="m900")
    llm = reply(
        '{"archive": []}',
        '{"commitments": [{"line": 1, "quote": "行，下次给你盖个小房子",'
        ' "what": "给 ta 盖小房子", "to": "person", "game": null, "same_as": null}]}',
    )
    settler = make_settler(store, llm, prompt_manager)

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
    session_id = await ended_session(store)
    await speech(store, session_id, "下次接着讲鬼故事")
    gate = asyncio.Event()
    llm = FakeLLMManager(response=Response(success=True, content='{"archive": []}'), gate=gate)
    settler = make_settler(store, llm, prompt_manager)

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
    session_id = await ended_session(store)
    await speech(store, session_id, "下次接着讲鬼故事")
    gate = asyncio.Event()
    llm = FakeLLMManager(response=Response(success=True, content='{"archive": []}'), gate=gate)
    settler = make_settler(store, llm, prompt_manager)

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


async def test_archive_call_input_carries_open_commitment_ledger(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """档案那笔调用的输入要带现行承诺台账（open 承诺的原文与当初原话）。

    场 67 实证：档案整理模型看不到台账，写了"当初答应的事兑现了"而台账里
    该承诺仍 open，自相矛盾落进结算报告。
    """
    session_id = await ended_session(store)
    old = await store.commitments.insert_commitment(what="画生日贺图", quote="下播给你画张生日贺图", now_ms_value=100)
    assert old is not None
    await speech(store, session_id, "今天聊得很开心", timestamp_ms=1_100)

    llm = reply('{"archive": []}', '{"commitments": []}', '{"closed": []}')
    settler = make_settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    archive_prompt = llm.calls[0]["input"]
    assert "【现行承诺台账】" in archive_prompt
    assert f"#{old} 「画生日贺图」" in archive_prompt
    assert "下播给你画张生日贺图" in archive_prompt


async def test_snapshot_replacements_precede_ordinary_new_lines_without_double_loss(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """替换旧快照行的更新排在本场普通新事之前：单场 6 条普通事件满额时优先保住替换行，防止旧行已删而新行被挤出的新旧双丢。"""
    await _previous_archive(store)
    session_id = await ended_session(store, started_at_ms=5_000_000)
    await speech(store, session_id, "炉子点上火了", timestamp_ms=5_000_100)
    for idx in range(1, 7):
        await speech(store, session_id, f"今天做了第{idx}件新小事", timestamp_ms=5_000_100 + idx * 100)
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
    llm = reply(archive_payload, '{"commitments": []}')
    settler = make_settler(store, llm, prompt_manager, games=["minecraft"])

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
