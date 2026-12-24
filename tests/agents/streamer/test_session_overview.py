"""场次概览与场次标题：取料、两次模型调用、写进 live_sessions.overview 与 title，以及没料与失败时的行为。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

import pytest

from src.agents.streamer.session_overview import SessionOverviewWriter
from src.modules.llm.payload import Response
from src.modules.prompts import PromptManager
from src.modules.storage.database import SQLiteDatabase
from tests.agents.streamer.helpers import make_streamer_agent
from tests.modules.llm.fakes import FakeLLMManager


@pytest.fixture(scope="module")
def prompt_manager() -> PromptManager:
    manager = PromptManager(auto_scan_src=True)
    manager.load_all()
    return manager


@pytest.fixture()
async def store(tmp_path: Path):
    db = SQLiteDatabase(tmp_path / "overview.db")
    await db.initialize()
    try:
        yield db
    finally:
        await db.close()


def _writer(
    store: SQLiteDatabase,
    llm: Any,
    prompt_manager: PromptManager,
    work_docs_repo: Any = None,
) -> SessionOverviewWriter:
    return SessionOverviewWriter(
        sessions_repo=store.sessions,
        topic_repo=store.topics,
        event_repo=store.events,
        work_docs_repo=work_docs_repo,
        llm_service=llm,
        prompt_manager=prompt_manager,
        clock=lambda: 9_999,
    )


async def _ended_session(
    store: SQLiteDatabase,
    *,
    started_at_ms: int = 1_700_000_000_000,
    title: Optional[str] = None,
) -> int:
    """建一场已下播的场次；title 给的是开播时落库的标题（默认时间名或手打的名字）。"""
    session_id = await store.sessions.insert_live_session(started_at_ms=started_at_ms, kind="live", title=title)
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=started_at_ms + 7_200_000)
    return session_id


async def _seed_material(store: SQLiteDatabase, session_id: int) -> None:
    """给场次播一段话题摘要与一条游戏事件（有素材才会走模型调用）。"""
    await store.topics.insert_timeline_summary(
        live_session_id=session_id,
        start_ms=1_700_000_000_000,
        end_ms=1_700_000_060_000,
        summary="观众在问水车怎么搭",
    )
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="minecraft",
        event_type="milestone",
        message="完成任务：搭起一座水车",
        timestamp_ms=1_700_000_120_000,
    )


async def test_write_overview_and_title_call_model_twice_and_persist(store, prompt_manager) -> None:
    """有素材时调两次模型：第一次写概览（提示词里带着摘要与游戏事件），第二次把概览压成一句标题。"""
    session_id = await _ended_session(store)
    await _seed_material(store, session_id)
    llm = FakeLLMManager(
        responses=[
            Response(success=True, content="这场在造水车，中间翻车一次，后来跑酷。"),
            Response(success=True, content="在营地搭起水车"),
        ]
    )
    writer = _writer(store, llm, prompt_manager)

    assert await writer.write_overview(session_id) is True
    assert len(llm.calls) == 2
    assert llm.calls[0]["profile"] == "summary"
    assert llm.calls[1]["profile"] == "summary"
    prompt = str(llm.calls[0]["input"])
    assert "观众在问水车怎么搭" in prompt
    assert "完成任务：搭起一座水车" in prompt
    assert "这场在造水车" in str(llm.calls[1]["input"])
    assert "一眼认出" in str(llm.calls[1]["system"])

    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None
    assert row.overview == "这场在造水车，中间翻车一次，后来跑酷。"
    assert row.title == "在营地搭起水车"


async def test_title_overwrites_existing_title_unconditionally(store, prompt_manager) -> None:
    """下播后无条件覆盖开播时已有的标题（开播前手打的也会被覆盖）。"""
    session_id = await _ended_session(store, title="周年庆回")
    await _seed_material(store, session_id)
    llm = FakeLLMManager(
        responses=[
            Response(success=True, content="这场在造水车。"),
            Response(success=True, content="在营地搭起水车"),
        ]
    )
    writer = _writer(store, llm, prompt_manager)

    assert await writer.write_overview(session_id) is True
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None
    assert row.title == "在营地搭起水车" and row.overview == "这场在造水车。"


async def test_title_failure_keeps_overview_and_existing_title(store, prompt_manager) -> None:
    """标题那次调用失败：概览照写、开播时的默认标题原样保留，异常不传到收尾链。"""
    session_id = await _ended_session(store, title="2026-11-30 周一 20:42")
    await _seed_material(store, session_id)
    llm = FakeLLMManager(
        responses=[
            Response(success=True, content="这场在造水车。"),
            Response(success=False, error="boom"),
        ]
    )
    writer = _writer(store, llm, prompt_manager)

    assert await writer.write_overview(session_id) is True
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None
    assert row.overview == "这场在造水车。" and row.title == "2026-11-30 周一 20:42"


async def test_title_is_sanitized_to_one_line_without_wrappers(store, prompt_manager) -> None:
    """模型给了带引号、带"标题："前缀的多行内容：只取第一行并剥掉外壳。"""
    session_id = await _ended_session(store, title="2026-11-30 周一 20:42")
    await _seed_material(store, session_id)
    llm = FakeLLMManager(
        responses=[
            Response(success=True, content="这场在造水车。"),
            Response(success=True, content="「标题：守卫二战首次守住村庄」。\n（多余的第二行）"),
        ]
    )
    writer = _writer(store, llm, prompt_manager)

    assert await writer.write_overview(session_id) is True
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None
    assert row.title == "守卫二战首次守住村庄"


async def test_title_over_cap_is_cut_back_to_separator(store, prompt_manager) -> None:
    """标题超长时在前 24 字内按最后一个分隔符回退截断。"""
    session_id = await _ended_session(store, title="2026-11-30 周一 20:42")
    await _seed_material(store, session_id)
    llm = FakeLLMManager(
        responses=[
            Response(success=True, content="这场在造水车。"),
            Response(success=True, content="在营地搭起红沙自动合成线，随后去南边找野羊并烤了猪排当晚饭"),
        ]
    )
    writer = _writer(store, llm, prompt_manager)

    assert await writer.write_overview(session_id) is True
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None
    assert row.title == "在营地搭起红沙自动合成线"


async def test_empty_title_after_sanitize_keeps_existing_title(store, prompt_manager) -> None:
    """模型给的内容剥掉外壳后没有字：保留原标题。"""
    session_id = await _ended_session(store, title="2026-11-30 周一 20:42")
    await _seed_material(store, session_id)
    llm = FakeLLMManager(
        responses=[
            Response(success=True, content="这场在造水车。"),
            Response(success=True, content="「」"),
        ]
    )
    writer = _writer(store, llm, prompt_manager)

    assert await writer.write_overview(session_id) is True
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None
    assert row.title == "2026-11-30 周一 20:42"


async def test_no_material_skips_model_call(store, prompt_manager) -> None:
    """既没有话题摘要也没有游戏事件时，不白花一次模型调用。"""
    session_id = await _ended_session(store)
    llm = FakeLLMManager(Response(success=True, content="不该被调用"))
    writer = _writer(store, llm, prompt_manager)

    assert await writer.write_overview(session_id) is False
    assert llm.calls == []
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.overview is None


async def test_missing_session_row_returns_false(store, prompt_manager) -> None:
    """场次行不在（已删）时直接放弃，不调模型。"""
    llm = FakeLLMManager(Response(success=True, content="不该被调用"))
    writer = _writer(store, llm, prompt_manager)

    assert await writer.write_overview(999_999) is False
    assert llm.calls == []


async def test_model_failure_raises_and_writes_nothing(store, prompt_manager) -> None:
    """模型调用失败：抛给调用方（它只记日志），库里不留半截概览。"""
    session_id = await _ended_session(store)
    await store.topics.insert_timeline_summary(
        live_session_id=session_id, start_ms=1_700_000_000_000, end_ms=1_700_000_060_000, summary="在闲聊"
    )
    llm = FakeLLMManager(fail=True)
    writer = _writer(store, llm, prompt_manager)

    with pytest.raises(RuntimeError):
        await writer.write_overview(session_id)
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.overview is None


async def test_write_overview_covers_early_mid_late_events_for_long_session(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """2.5 小时 200 条事件长场：场次概览原料同时覆盖前段跨维度、中段汇报与末段进展，不截断前半场。"""
    t0 = 1_700_000_000_000
    minute = 60_000
    session_id = await store.sessions.insert_live_session(started_at_ms=t0, kind="live")
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=t0 + 150 * minute)

    # 前段（第 8 分钟）跨维度 + 中段（第 70 分钟）阶段汇报
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="minecraft",
        event_type="dimension_changed",
        message="从主世界到了下界",
        timestamp_ms=t0 + 8 * minute,
    )
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="minecraft",
        event_type="report",
        message="交付：完成自动磨坊布线",
        timestamp_ms=t0 + 70 * minute,
    )
    # 后段（第 100–149 分钟）198 条密集常规事件，远超原先 DESC LIMIT 60 上限
    for idx in range(198):
        await store.events.insert_game_event(
            live_session_id=session_id,
            game="minecraft",
            event_type="attention_required" if idx % 2 else "milestone",
            message=f"末段常规事件 #{idx}",
            timestamp_ms=t0 + 100 * minute + idx * 15_000,
        )

    llm = FakeLLMManager(Response(success=True, content="本场先去下界探险，中段搭起磨坊，后半场继续推进。"))
    writer = _writer(store, llm, prompt_manager)

    assert await writer.write_overview(session_id) is True
    prompt = str(llm.calls[0]["input"])
    assert "从主世界到了下界" in prompt
    assert "交付：完成自动磨坊布线" in prompt
    assert "末段常规事件 #197" in prompt
    assert prompt.index("从主世界到了下界") < prompt.index("交付：完成自动磨坊布线") < prompt.index("末段常规事件 #197")


async def test_write_overview_includes_task_succeeded_and_succeeded_delegations_in_order(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """概览同时纳入失败里程碑、单步成功 task_succeeded 与交付委派，防止偏失败事件把已跑通机器写反。"""
    t0 = 1_700_000_000_000
    minute = 60_000
    session_id = await store.sessions.insert_live_session(started_at_ms=t0, kind="live")
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=t0 + 60 * minute)

    # 先有一条失败里程碑，随后通过单步 task_succeeded 与委派交付跑通机器
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="minecraft",
        event_type="milestone",
        message="使用动力压机未完成：站位不对",
        timestamp_ms=t0 + 5 * minute,
    )
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="minecraft",
        event_type="task_succeeded",
        message="使用动力压机：压出 4 块铁板",
        timestamp_ms=t0 + 12 * minute,
    )
    await store.events.insert_delegation_event(
        live_session_id=session_id,
        game="minecraft",
        task_id="deleg-mill",
        kind="accepted",
        text="接通自动磨坊",
        timestamp_ms=t0 + 15 * minute,
    )
    await store.events.insert_delegation_event(
        live_session_id=session_id,
        game="minecraft",
        task_id="deleg-mill",
        kind="succeeded",
        text="delivery: 磨坊已接通开始出面粉",
        timestamp_ms=t0 + 25 * minute,
    )

    llm = FakeLLMManager(Response(success=True, content="本场先遇压机站位问题，随后顺利压出铁板并接通磨坊。"))
    writer = _writer(store, llm, prompt_manager)

    assert await writer.write_overview(session_id) is True
    prompt = str(llm.calls[0]["input"])
    assert "使用动力压机未完成：站位不对" in prompt
    assert "完成：使用动力压机：压出 4 块铁板" in prompt
    assert "压出 4 块铁板" in str(llm.calls[1]["input"])
    assert "站位不对" not in str(llm.calls[1]["input"])
    assert "委派完成「接通自动磨坊」：磨坊已接通开始出面粉" in prompt
    assert (
        prompt.index("使用动力压机未完成：站位不对")
        < prompt.index("完成：使用动力压机：压出 4 块铁板")
        < prompt.index("委派完成「接通自动磨坊」：磨坊已接通开始出面粉")
    )


async def _seed_save_visit(store: SQLiteDatabase, session_id: int, *, save_id: str = "world-1") -> None:
    """给场次记一条带存档的事件（带存档的事件才并出存档段，成果段靠它解析本场存档）。"""
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="minecraft",
        event_type="milestone",
        message="进了一个新的存档「新营地」",
        timestamp_ms=1_700_000_060_000,
        save_id=save_id,
        save_name="新营地",
    )


async def test_todo_outcome_section_in_material_before_game_events(store, prompt_manager) -> None:
    """工作文档里留有本场终态时，成果段进材料且排在游戏事件段之前；装配点把仓储透传给写入器。"""
    session_id = await _ended_session(store)
    await _seed_material(store, session_id)
    await _seed_save_visit(store, session_id)
    await store.game_work_docs.save_work_docs(
        game="minecraft",
        save_id="world-1",
        save_name="新营地",
        todos=[
            {"content": "接通冲压机", "status": "done"},
            {"content": "给基地补一面墙", "status": "pending"},
        ],
        updated_session_id=session_id,
    )
    llm = FakeLLMManager(Response(success=True, content="本场接通了冲压机。"))
    writer = _writer(store, llm, prompt_manager, work_docs_repo=store.game_work_docs)

    assert await writer.write_overview(session_id) is True
    prompt = str(llm.calls[0]["input"])
    assert "【本场成果（她收工时的待办清单）】" in prompt
    assert "接通冲压机" in prompt and "给基地补一面墙" in prompt
    assert prompt.index("【本场成果") < prompt.index("【游戏里发生的事】")

    # 装配点透传：经代理入口手动重生成同样带成果段
    agent_llm = FakeLLMManager(Response(success=True, content="本场接通了冲压机。"))
    agent = make_streamer_agent(
        llm=agent_llm,
        prompt=prompt_manager,
        sessions_repo=store.sessions,
        topic_repo=store.topics,
        event_repo=store.events,
        work_docs_repo=store.game_work_docs,
    )
    assert await agent.regenerate_session_overview(session_id) is True
    assert "【本场成果（她收工时的待办清单）】" in str(agent_llm.calls[0]["input"])


async def test_work_docs_last_written_by_other_session_keep_outcome_section_out(store, prompt_manager) -> None:
    """工作文档最后写的场次不是本场时（后来别的场次写过），成果段不进材料。"""
    session_id = await _ended_session(store)
    await _seed_material(store, session_id)
    await _seed_save_visit(store, session_id)
    # 外键要求 updated_session_id 指向真实场次行：另建一场作为"后来写过文档的那场"
    later_session_id = await _ended_session(store, started_at_ms=1_900_000_000_000)
    await store.game_work_docs.save_work_docs(
        game="minecraft",
        save_id="world-1",
        todos=[{"content": "接通冲压机", "status": "done"}],
        updated_session_id=later_session_id,
    )
    llm = FakeLLMManager(Response(success=True, content="本场在造水车。"))
    writer = _writer(store, llm, prompt_manager, work_docs_repo=store.game_work_docs)

    assert await writer.write_overview(session_id) is True
    prompt = str(llm.calls[0]["input"])
    assert "【本场成果" not in prompt
    assert "接通冲压机" not in prompt


async def test_missing_work_docs_repo_writes_overview_without_outcome_section(store, prompt_manager) -> None:
    """没注入工作文档仓储时概览照常生成，材料里没有成果段。"""
    session_id = await _ended_session(store)
    await _seed_material(store, session_id)
    llm = FakeLLMManager(Response(success=True, content="本场在造水车。"))
    writer = _writer(store, llm, prompt_manager)

    assert await writer.write_overview(session_id) is True
    prompt = str(llm.calls[0]["input"])
    assert "【本场成果" not in prompt
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.overview == "本场在造水车。"


async def test_todo_outcome_section_marks_three_statuses_with_done_first(store, prompt_manager) -> None:
    """成果段逐条带状态标记：完成在前、进行中次之、未开始殿后，同组保持库内原序。"""
    session_id = await _ended_session(store)
    await _seed_material(store, session_id)
    await _seed_save_visit(store, session_id)
    await store.game_work_docs.save_work_docs(
        game="minecraft",
        save_id="world-1",
        todos=[
            {"content": "给基地补一面墙", "status": "pending"},
            {"content": "烤出一炉面包", "status": "in_progress"},
            {"content": "接通冲压机", "status": "done"},
            {"content": "点亮熔炉", "status": "done"},
            {"content": "去下界找要塞", "status": "pending"},
        ],
        updated_session_id=session_id,
    )
    llm = FakeLLMManager(Response(success=True, content="本场接通了冲压机。"))
    writer = _writer(store, llm, prompt_manager, work_docs_repo=store.game_work_docs)

    assert await writer.write_overview(session_id) is True
    prompt = str(llm.calls[0]["input"])
    expected = (
        "【本场成果（她收工时的待办清单）】\n"
        "[已完成] 接通冲压机\n"
        "[已完成] 点亮熔炉\n"
        "[进行中] 烤出一炉面包\n"
        "[未开始] 给基地补一面墙\n"
        "[未开始] 去下界找要塞"
    )
    assert expected in prompt


async def test_overview_and_title_prompts_prioritize_verified_final_state_over_early_failures(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """最终状态核对：早期失败/中途计划被后续成果推翻时，概览与标题都看到最后核实的成果。"""
    t0 = 1_700_000_000_000
    minute = 60_000
    session_id = await store.sessions.insert_live_session(started_at_ms=t0, kind="live")
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=t0 + 90 * minute)
    await store.topics.insert_timeline_summary(
        live_session_id=session_id, start_ms=t0, end_ms=t0 + minute, summary="今天修机器和引猪"
    )
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="minecraft",
        event_type="milestone",
        message="把野猪引进猪圈未完成：西门方向不对",
        timestamp_ms=t0 + 5 * minute,
    )
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="minecraft",
        event_type="milestone",
        message="找到 5 头猪并关严西门，五头都在圈里",
        timestamp_ms=t0 + 55 * minute,
    )
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="minecraft",
        event_type="task_succeeded",
        message="使用动力压机：压出 4 块铁板",
        timestamp_ms=t0 + 70 * minute,
    )
    llm = FakeLLMManager(
        responses=[
            Response(success=True, content="本场最终把五头猪都关进圈里，并压出了铁板。"),
            Response(success=True, content="五头猪归圈与压出铁板"),
        ]
    )
    writer = _writer(store, llm, prompt_manager)

    assert await writer.write_overview(session_id) is True
    overview_prompt = str(llm.calls[0]["input"])
    title_prompt = str(llm.calls[1]["input"])
    assert "已核实的最终状态" in overview_prompt and "五头都在圈里" in overview_prompt
    assert "已核实的最终状态" in title_prompt and "五头都在圈里" in title_prompt
    assert "压出 4 块铁板" in title_prompt
    assert "未完成：西门方向不对" not in title_prompt
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.title == "五头猪归圈与压出铁板"


async def test_final_state_facts_drop_dismantled_and_negated_events(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """曾经搭成但后来拆掉的状态、以及否定说法，不能进“已核实的最终状态”。"""
    t0 = 1_700_000_000_000
    minute = 60_000
    session_id = await store.sessions.insert_live_session(started_at_ms=t0, kind="live")
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=t0 + 30 * minute)
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="minecraft",
        event_type="milestone",
        message="在水边搭起一座水车",
        timestamp_ms=t0 + 5 * minute,
    )
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="minecraft",
        event_type="milestone",
        message="拆掉了水车",
        timestamp_ms=t0 + 10 * minute,
    )
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="minecraft",
        event_type="milestone",
        message="没接通漏斗",
        timestamp_ms=t0 + 12 * minute,
    )
    await store.events.insert_game_event(
        live_session_id=session_id,
        game="minecraft",
        event_type="milestone",
        message="烤好了两个面包",
        timestamp_ms=t0 + 15 * minute,
    )
    llm = FakeLLMManager(
        responses=[
            Response(success=True, content="水车搭好后被拆掉了。"),
            Response(success=True, content="水车搭建与拆除"),
        ]
    )
    writer = _writer(store, llm, prompt_manager)
    assert await writer.write_overview(session_id) is True
    overview_prompt = str(llm.calls[0]["input"])
    final_section = overview_prompt.split("【已核实的最终状态", 1)[1]
    assert "烤好了两个面包" in final_section
    assert "搭起一座水车" not in final_section
    assert "没接通漏斗" not in final_section


async def test_write_overview_does_not_swallow_short_delegation_summary_on_substring_report(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """短委派摘要不因偶然是某条无关 report 的子串而被去重吞掉；长摘要子串命中时仍正常去重。"""
    t0 = 1_700_000_000_000
    minute = 60_000
    session_id = await store.sessions.insert_live_session(started_at_ms=t0, kind="live")
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=t0 + 30 * minute)

    await store.events.insert_game_event(
        live_session_id=session_id,
        game="minecraft",
        event_type="report",
        message="交付：营地仓库整理好了，自动熔炉已点火投入运转",
        timestamp_ms=t0 + 10 * minute,
    )
    for task_id, instruction, summary, ended in (
        ("d-short", "给正门换门板", "delivery: 好了", t0 + 12 * minute),
        ("d-dup", "点亮自动熔炉", "delivery: 自动熔炉已点火投入运转", t0 + 14 * minute),
    ):
        await store.events.insert_delegation_event(
            live_session_id=session_id,
            game="minecraft",
            task_id=task_id,
            kind="accepted",
            text=instruction,
            timestamp_ms=t0 + 5 * minute,
        )
        await store.events.insert_delegation_event(
            live_session_id=session_id,
            game="minecraft",
            task_id=task_id,
            kind="succeeded",
            text=summary,
            timestamp_ms=ended,
        )

    llm = FakeLLMManager(Response(success=True, content="本场整理了仓库并更换门板。"))
    writer = _writer(store, llm, prompt_manager)

    assert await writer.write_overview(session_id) is True
    prompt = str(llm.calls[0]["input"])
    assert "委派完成「给正门换门板」：好了" in prompt
    assert "委派完成「点亮自动熔炉」" not in prompt


async def test_write_overview_sanitizes_shell_and_caps_at_sentence_boundary(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """写回场次概览前剥去 Markdown 标题、外壳前缀与包裹引号，超 320 字时按句末标点回退截断。"""
    t0 = 1_700_000_000_000
    session_id = await store.sessions.insert_live_session(started_at_ms=t0, kind="live")
    await store.sessions.close_live_session(live_session_id=session_id, ended_at_ms=t0 + 600_000)
    await store.topics.insert_timeline_summary(
        live_session_id=session_id, start_ms=t0, end_ms=t0 + 60_000, summary="整理仓库"
    )

    sentence1 = "“# 场次概览\n本场概览：主播前半场在营地整理自动合成线与烧烤摊补货。"
    sentence2 = "中段与同伴一起钓了鱼并交换了附魔书，随后尝试排查石磨进料口被上方空供应器堵住的问题。"
    long_tail = (
        "后半场又反复尝试从多种渠道收集紫水晶碎片与合成材料并逐一排查周边洞口与地下裂谷位置但始终没能找到可直接开采的矿脉，最终决定先回营地收摊休息准备下次直播继续推进。"
        + ("持续尝试探索周边地形与仓库补给流程直到接近收播阶段才返回营地准备整理下播。" * 2)
    )
    raw_reply = f"{sentence1}\n\n\n{sentence2}{long_tail}”"
    # 再测一段极简带包裹引号与标题前缀的完整短概览（确保能去掉外层外壳）
    llm = FakeLLMManager(Response(success=True, content=raw_reply))
    writer = _writer(store, llm, prompt_manager)
    assert await writer.write_overview(session_id) is True
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None and row.overview is not None
    assert len(row.overview) <= 320
    assert row.overview.endswith(("。", "！", "？"))
    assert "主播前半场在营地整理自动合成线" in row.overview

    # 外壳剥除单独校验：标题行 + “场次概览：” + 包裹双引号
    session2 = await store.sessions.insert_live_session(started_at_ms=t0 + 1_000_000, kind="live")
    await store.sessions.close_live_session(live_session_id=session2, ended_at_ms=t0 + 1_600_000)
    await store.topics.insert_timeline_summary(
        live_session_id=session2, start_ms=t0 + 1_000_000, end_ms=t0 + 1_060_000, summary="逛街"
    )
    llm2 = FakeLLMManager(Response(success=True, content="# 第 84 场\n“场次概览：主播整场都在搭建新桥。”"))
    writer2 = _writer(store, llm2, prompt_manager)
    assert await writer2.write_overview(session2) is True
    row2 = await store.sessions.get_live_session(live_session_id=session2)
    assert row2 is not None and row2.overview == "主播整场都在搭建新桥。"

    # 无句末标点的单句超限兜底截断加省略号
    session3 = await store.sessions.insert_live_session(started_at_ms=t0 + 2_000_000, kind="live")
    await store.sessions.close_live_session(live_session_id=session3, ended_at_ms=t0 + 2_600_000)
    await store.topics.insert_timeline_summary(
        live_session_id=session3, start_ms=t0 + 2_000_000, end_ms=t0 + 2_060_000, summary="长句"
    )
    llm3 = FakeLLMManager(Response(success=True, content="测" * 380))
    writer3 = _writer(store, llm3, prompt_manager)
    assert await writer3.write_overview(session3) is True
    row3 = await store.sessions.get_live_session(live_session_id=session3)
    assert row3 is not None and row3.overview is not None
    assert len(row3.overview) == 320 and row3.overview.endswith("…")


async def test_regenerate_facade_shares_writer_and_reports_no_material(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """手动触发门面与下播收尾链共用同一个写入器：成功落库返回 True，没料返回 False，未装配明确报错。"""
    session_id = await _ended_session(store)
    await _seed_material(store, session_id)
    llm = FakeLLMManager(
        responses=[
            Response(success=True, content="这场在造水车。"),
            Response(success=True, content="在营地搭起水车"),
        ]
    )
    agent = make_streamer_agent(
        llm=llm,
        prompt=prompt_manager,
        sessions_repo=store.sessions,
        topic_repo=store.topics,
        event_repo=store.events,
    )

    assert await agent.regenerate_session_overview(session_id) is True
    row = await store.sessions.get_live_session(live_session_id=session_id)
    assert row is not None
    assert row.overview == "这场在造水车。" and row.title == "在营地搭起水车"

    # 没有话题摘要、游戏事件与委派记录的场次：False，不白花模型调用
    empty_id = await _ended_session(store, started_at_ms=1_800_000_000_000)
    assert await agent.regenerate_session_overview(empty_id) is False

    # 仓储缺失时写入器未装配：明确报错而不是静默
    bare = make_streamer_agent(llm=llm, prompt=prompt_manager)
    with pytest.raises(RuntimeError, match="概览写入器未装配"):
        await bare.regenerate_session_overview(session_id)
