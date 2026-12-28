"""回忆工具测试：memory_recall 的检索、排序、定位、遮名与异常降级。

真库（临时 SQLite），时间全用固定毫秒戳（HH:MM 只做形状断言，不依赖真实时钟）。
台词、档案、承诺走混合检索（这里不配嵌入服务，只有关键词一路），每个用例先把索引补算好再查。
覆盖：按相关度给全相关命中（不设总条数上限）、工作笔记/短期/跨端/弹幕四个保底来源各按名额给足且不被本地强
命中挤掉、弱擦边最多 2 条、newest / oldest 两向排序、scope 只查本场、只认已播出台词
（dropped_at_ms 带标记的不返回）、承诺状态与了结原话、不返回对具体观众的承诺与
判误记的承诺、跨场结果遮名而本场不遮、关键词是昵称时忽略并在抬头提示、
抬头写命中共 N 与给出条数、空结果与查询异常都给平实说明不抛。
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any, AsyncGenerator, Generator, List, Optional

import pytest

from src.agents.streamer.memory.index import MemoryIndexer
from src.agents.streamer.memory.recall import (
    LITERAL_ONLY_NOTICE,
    MAX_NEAR_DUPLICATE_SPEECH,
    MEMORY_RECALL_PROVIDER_NAME,
    MEMORY_RECALL_TOOL_NAME,
    ORDER_NEWEST,
    ORDER_OLDEST,
    ORDER_RELEVANT,
    RECALL_MIN_COSINE,
    SCOPE_ALL,
    SCOPE_THIS_STREAM,
    WEAK_MATCH_MAX_RESULTS,
    WEAK_MATCH_NOTICE,
    MemoryRecallService,
    RecallEntry,
    build_memory_recall_provider,
)
from src.agents.streamer.memory.search import MemorySearch, SearchResult
from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.models.memory import KeptSnapshotLine
from src.modules.tools import ToolInvocation
from src.modules.types.game_save import GameSave
from tests.helpers import FakeClock
from tests.modules.storage.viewer_seed import seed_message, seed_viewer


@pytest.fixture
def temp_db_path() -> Generator[Path, None, None]:
    td = Path(tempfile.mkdtemp(prefix="memory-recall-"))
    yield td / "recall.db"
    shutil.rmtree(td, ignore_errors=True)


@pytest.fixture
async def store(temp_db_path: Path) -> AsyncGenerator[SQLiteDatabase, None]:
    db = SQLiteDatabase(temp_db_path)
    await db.initialize()
    yield db
    await db.close()


async def _session(store: SQLiteDatabase, *, started: int, ended: Optional[int] = None) -> int:
    pk = await store.sessions.insert_live_session(stream_id="room", platform="bilibili", started_at_ms=started)
    if ended is not None:
        await store.sessions.close_live_session(live_session_id=pk, ended_at_ms=ended)
    return pk


async def _streamer_says(
    store: SQLiteDatabase,
    pk: int,
    text: str,
    ts: int,
    *,
    dropped_at_ms: Optional[int] = None,
) -> int:
    return await store.chat.insert_live_chat(
        live_session_id=pk,
        timestamp_ms=ts,
        sender_role="assistant",
        sender_id="麦麦",
        sender_name="麦麦",
        content=text,
        message_type="speak",
        dropped_at_ms=dropped_at_ms,
    )


async def _viewer_says(store: SQLiteDatabase, pk: int, *, user_id: str, name: str, text: str, ts: int) -> int:
    """造一条观众弹幕：先归到观众并计数，再落带观众 ID 的 live_chat 行（与记录器同效果）。"""
    viewer_id = await seed_message(store.viewers, platform="bilibili", user_id=user_id, user_name=name, timestamp_ms=ts)
    return await store.chat.insert_live_chat(
        live_session_id=pk,
        timestamp_ms=ts,
        sender_role="viewer",
        sender_id=user_id,
        sender_name=name,
        content=text,
        message_type="danmaku",
        platform="bilibili",
        message_id=f"{user_id}-{ts}",
        viewer_id=viewer_id,
        id_kind="account",
    )


async def _index(store: SQLiteDatabase) -> None:
    """把库里该收的行补进检索索引（后台索引任务跑一轮的效果；用例里的时刻都早于假时钟 30 秒以上）。"""
    await MemoryIndexer(repo=store.memory_index, embedding=None, embedding_note="", clock=FakeClock().now_ms).run_once()


async def _service(store: SQLiteDatabase, *, current_session: Optional[int] = None) -> MemoryRecallService:
    """先补算索引，再建一个接了混合检索的回忆服务。"""
    await _index(store)
    return MemoryRecallService(
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        archive_repo=store.archive,
        viewer_repo=store.viewers,
        current_session_provider=lambda: current_session,
        clock=FakeClock().now_ms,
        event_repo=store.events,
        search=MemorySearch(repo=store.memory_index, embedding=None),
    )


def _hit_lines(text: str) -> List[str]:
    return [line for line in text.splitlines() if line.startswith("- ")]


# ---------------------------------------------------------------------------
# 检索与排序
# ---------------------------------------------------------------------------


async def test_recall_gives_all_relevant_hits_without_requiring_every_keyword(store: SQLiteDatabase) -> None:
    """主路不再设总条数上限：十二句相关台词全部给出，只提钻石的也能查到。"""
    pk = await _session(store, started=1_000)
    await _streamer_says(store, pk, "今天挖矿挖到钻石了", 1_100)
    for minute in range(1, 11):
        await _streamer_says(store, pk, f"第 {minute} 回接着挖矿", 1_100 + minute * 60_000)
    await _streamer_says(store, pk, "钻石真好看", 1_100 + 11 * 60_000)
    service = await _service(store, current_session=pk)

    text = await service.recall("挖矿 钻石", SCOPE_ALL, ORDER_NEWEST)

    assert "【回忆】关键词「挖矿 钻石」" in text
    assert text.splitlines()[0].endswith("命中共 12，给出 12 条")
    assert "挖矿挖到钻石了" in text
    assert "钻石真好看" in text, "不要求每个词都出现"


async def test_recall_newest_and_oldest_order(store: SQLiteDatabase) -> None:
    pk = await _session(store, started=1_000)
    await _streamer_says(store, pk, "第一次提挖矿", 1_100)
    await _streamer_says(store, pk, "第二次提挖矿", 1_200)
    service = await _service(store, current_session=pk)

    newest = await service.recall("挖矿", SCOPE_ALL, ORDER_NEWEST)
    oldest = await service.recall("挖矿", SCOPE_ALL, ORDER_OLDEST)
    assert "顺序：最新在前" in newest and "第二次提挖矿" in _hit_lines(newest)[0]
    assert "顺序：最早在前" in oldest and "第一次提挖矿" in _hit_lines(oldest)[0]


async def test_recall_lists_the_most_relevant_first_by_default(store: SQLiteDatabase) -> None:
    """默认相关在前：同时提到两个词的那句排第一，哪怕它是最早说的。"""
    pk = await _session(store, started=1_000)
    await _streamer_says(store, pk, "今天挖矿挖到钻石了", 1_100)
    await _streamer_says(store, pk, "接着挖矿", 1_200)
    await _streamer_says(store, pk, "又在挖矿", 1_300)
    service = await _service(store, current_session=pk)

    text = await service.recall("挖矿 钻石")

    assert "顺序：相关在前" in text
    assert "挖矿挖到钻石了" in _hit_lines(text)[0]
    assert ORDER_RELEVANT == "relevant"


async def test_recall_says_it_only_matched_literally_when_the_semantic_path_was_not_used(
    store: SQLiteDatabase,
) -> None:
    """没配嵌入（或这次没算好）时抬头注明只按字面查；语义一路用上了就不注。"""
    pk = await _session(store, started=1_000)
    await _streamer_says(store, pk, "今天挖矿很顺利", 1_100)
    literal = await (await _service(store, current_session=pk)).recall("挖矿")
    assert LITERAL_ONLY_NOTICE in literal.splitlines()

    class _SemanticSearch:
        async def search_detailed(self, query: str, **_kwargs: Any) -> SearchResult:
            return SearchResult(hits=[], vector_used=True)

    semantic = MemoryRecallService(
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        archive_repo=store.archive,
        current_session_provider=lambda: pk,
        clock=FakeClock().now_ms,
        search=_SemanticSearch(),  # type: ignore[arg-type]
    )
    assert LITERAL_ONLY_NOTICE not in await semantic.recall("挖矿")


async def test_recall_scope_this_stream_only_returns_current_session(store: SQLiteDatabase) -> None:
    first = await _session(store, started=1_000, ended=2_000)
    current = await _session(store, started=3_000)
    await _streamer_says(store, first, "上一场聊到挖矿", 1_100)
    await _streamer_says(store, current, "本场也聊挖矿", 3_100)
    await _viewer_says(store, current, user_id="u1", name="路人甲", text="我问挖矿的事", ts=3_200)
    service = await _service(store, current_session=current)

    this_stream = await service.recall("挖矿", SCOPE_THIS_STREAM, ORDER_NEWEST)
    assert "范围：本场" in this_stream
    assert "本场也聊挖矿" in this_stream
    assert "上一场聊到挖矿" not in this_stream
    assert "我问挖矿的事" in this_stream  # 本场观众弹幕

    everything = await service.recall("挖矿", SCOPE_ALL, ORDER_NEWEST)
    assert "范围：全部" in everything
    assert "上一场聊到挖矿" in everything
    assert "本场也聊挖矿" in everything


async def test_recall_danmaku_matches_any_keyword_and_ranks_by_hit_count(store: SQLiteDatabase) -> None:
    """本场弹幕任一关键词命中即入选（或语义）；命中词数多者在前，同数按时间新到旧。"""
    pk = await _session(store, started=1_000)
    # 三条都只进弹幕路（没有台词可查），命中两词的那条时间最早——排序生效时它必须第一
    await _viewer_says(store, pk, user_id="u1", name="路人甲", text="挖矿挖到钻石了", ts=3_100)
    await _viewer_says(store, pk, user_id="u2", name="路人乙", text="钻石涨了", ts=3_300)
    await _viewer_says(store, pk, user_id="u3", name="路人丙", text="好想要钻石", ts=3_200)
    service = await _service(store, current_session=pk)

    outcome = await service.recall_detailed("挖矿 钻石", SCOPE_THIS_STREAM)

    danmaku_lines = [line for line in outcome.text.splitlines() if "观众说" in line]
    assert len(danmaku_lines) == 3
    assert "挖矿挖到钻石了" in danmaku_lines[0]
    assert "钻石涨了" in danmaku_lines[1]
    assert "好想要钻石" in danmaku_lines[2]


async def test_recall_danmaku_returns_nothing_for_pure_stopword_keywords(store: SQLiteDatabase) -> None:
    """关键词剥掉纯虚词后全空时弹幕路返回空：不把全场弹幕捞出来，查询本身也不报错。"""
    pk = await _session(store, started=1_000)
    await _viewer_says(store, pk, user_id="u1", name="路人甲", text="那个 什么", ts=3_100)
    service = await _service(store, current_session=pk)

    outcome = await service.recall_detailed("那个 什么", SCOPE_THIS_STREAM)

    assert outcome.text.startswith("【回忆】"), "查询正常完成而非转成异常说明"
    assert all(entry.source != "danmaku" for entry in outcome.entries)


async def test_recall_keeps_danmaku_and_cross_branch_even_when_local_hits_are_strong(
    store: SQLiteDatabase,
) -> None:
    """保底来源不再被挤掉：本地有足够多强命中时，跨端与本场弹幕仍按各自名额出现在结果前排。"""
    pk = await _session(store, started=1_000)
    for idx in range(10):
        await _streamer_says(store, pk, f"今天在矿区修好了第 {idx} 台钻机", 1_100 + idx * 60_000)
    await _viewer_says(store, pk, user_id="u1", name="路人甲", text="钻机几时出货", ts=2_000)
    await _viewer_says(store, pk, user_id="u2", name="路人乙", text="这台钻机真稳", ts=2_100)
    seen_limits: List[int] = []

    async def _cross_branch(query: str, limit: int) -> List[RecallEntry]:
        seen_limits.append(limit)
        return [
            RecallEntry(
                source="cross_branch",
                source_id=idx + 1,
                timestamp_ms=500 + idx,
                text=f"- 【跨端回忆】QQ 群聊过钻机 {idx}",
            )
            for idx in range(3)
        ]

    await _index(store)
    service = MemoryRecallService(
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        archive_repo=store.archive,
        viewer_repo=store.viewers,
        current_session_provider=lambda: pk,
        clock=FakeClock().now_ms,
        event_repo=store.events,
        search=MemorySearch(repo=store.memory_index, embedding=None),
        cross_branch_recall=_cross_branch,
    )

    outcome = await service.recall_detailed("钻机", SCOPE_ALL)

    sources = [entry.source for entry in outcome.entries]
    assert seen_limits == [5], "跨端取回上限应为保底名额 5"
    assert sources.count("cross_branch") == 3
    assert sources.count("danmaku") == 2
    assert sources.count("speech") == 10, "本地强命中不再被总额上限截断"
    assert sources[:5] == ["cross_branch", "cross_branch", "cross_branch", "danmaku", "danmaku"]


async def test_recall_does_not_return_dropped_speech(store: SQLiteDatabase) -> None:
    pk = await _session(store, started=1_000)
    await _streamer_says(store, pk, "这句没送到观众面前，提到挖矿", 1_100, dropped_at_ms=1_150)
    service = await _service(store, current_session=pk)

    text = await service.recall("挖矿")
    assert "这句没送到" not in text
    assert "没找到相关的记忆" in text


async def test_recall_searches_archive_lines_of_previous_session(store: SQLiteDatabase) -> None:
    first = await _session(store, started=1_000, ended=2_000)
    current = await _session(store, started=3_000)
    chat_id = await _streamer_says(store, first, "今天挖到钻石了", 1_100)
    await store.archive.insert_line(
        live_session_id=first,
        text="挖矿收获不错",
        quote="今天挖到钻石了",
        evidence_chat_id=chat_id,
    )
    service = await _service(store, current_session=current)

    text = await service.recall("挖矿")
    assert "上一场" in text
    assert "（档案「挖矿收获不错」）" in text
    assert "「今天挖到钻石了」" in text


async def test_recall_says_a_viewer_sourced_line_was_decided_with_viewers(store: SQLiteDatabase) -> None:
    """人批准的观众候选写成的行：回忆结果注明和观众一起定的，别点名是哪一位。"""
    first = await _session(store, started=1_000, ended=2_000)
    current = await _session(store, started=3_000)
    chat_id = await _streamer_says(store, first, "好，小羊就叫雪球", 1_100)
    with store.manager.transaction() as conn:
        conn.execute(
            "INSERT INTO archive_lines(live_session_id, text, quote, evidence_chat_id, source)"
            " VALUES (?, '和观众一起给小羊取名雪球', '小羊就叫雪球', ?, 'viewer')",
            (first, chat_id),
        )
    service = await _service(store, current_session=current)

    text = await service.recall("雪球")
    assert "（档案「和观众一起给小羊取名雪球」）：「小羊就叫雪球」（和观众一起定的，不记得是哪一位，别点名）" in text


async def test_recall_gives_a_snapshot_row_once_dated_by_where_it_was_said(store: SQLiteDatabase) -> None:
    """第二场的快照接住了第一场的一行：快照只引用原行，回忆只给一条，时间按写下它的那一场标（之前）。"""
    first = await _session(store, started=1_000, ended=2_000)
    second = await _session(store, started=3_000, ended=4_000)
    current = await _session(store, started=5_000)
    chat_id = await _streamer_says(store, first, "从今天起你就叫团子", 1_100)
    await _streamer_says(store, second, "今天接着种菜", 3_100)
    line_id = await store.archive.insert_line(
        live_session_id=first, text="女仆取名团子", quote="从今天起你就叫团子", evidence_chat_id=chat_id
    )
    await store.sessions.apply_settlement(
        live_session_id=second,
        archive_lines=[],
        commitments=[],
        closures=[],
        settled_at_ms=4_500,
        now_ms_value=4_500,
        snapshot_kept=[KeptSnapshotLine(archive_line_id=line_id, lasting=True, seen_at_ms=1_000)],
    )
    service = await _service(store, current_session=current)

    text = await service.recall("团子")

    archive_hits = [line for line in _hit_lines(text) if "档案「女仆取名团子」" in line]
    assert len(archive_hits) == 1
    assert "上一场" not in archive_hits[0]


# ---------------------------------------------------------------------------
# 承诺
# ---------------------------------------------------------------------------


async def test_recall_reports_commitment_status_and_close_quote(store: SQLiteDatabase) -> None:
    pk = await _session(store, started=1_000)
    assert await store.commitments.insert_commitment(
        what="下次带大家打末影龙", quote="下次带你们打末影龙", created_session_id=pk, now_ms_value=1_500
    )
    closed_id = await store.commitments.insert_commitment(
        what="下次玩恐怖游戏", quote="下次玩恐怖游戏", now_ms_value=1_600
    )
    assert closed_id is not None
    await store.commitments.close_commitment(commitment_id=closed_id, close_quote="恐怖游戏玩过了，好吓人")
    service = await _service(store, current_session=pk)

    text = await service.recall("下次")
    assert "你答应过（未了结）下次带大家打末影龙" in text
    assert "原话「下次带你们打末影龙」" in text
    assert "你答应过（已了结）下次玩恐怖游戏" in text
    assert "了结时你说「恐怖游戏玩过了，好吓人」" in text


async def test_recall_skips_viewer_specific_and_void_commitments(store: SQLiteDatabase) -> None:
    pk = await _session(store, started=1_000)
    viewer_id = await seed_viewer(store.viewers, platform="bilibili", user_id="u1", user_name="老王", timestamp_ms=900)
    await store.commitments.insert_commitment(
        what="给老王盖房子", quote="下次给你盖房子", viewer_id=viewer_id, now_ms_value=1_500
    )
    void_id = await store.commitments.insert_commitment(what="明天讲鬼故事", quote="明天讲鬼故事", now_ms_value=1_600)
    assert void_id is not None
    await store.commitments.void_commitment(commitment_id=void_id)
    service = await _service(store, current_session=pk)

    no_viewer_commitment = await service.recall("盖房子")
    assert "给老王盖房子" not in no_viewer_commitment
    assert "没找到相关的记忆" in no_viewer_commitment

    no_void = await service.recall("鬼故事")
    assert "明天讲鬼故事" not in no_void
    assert "没找到相关的记忆" in no_void


# ---------------------------------------------------------------------------
# 遮名与昵称关键词
# ---------------------------------------------------------------------------


async def test_recall_masks_names_across_sessions_but_not_this_stream(store: SQLiteDatabase) -> None:
    await seed_viewer(store.viewers, platform="bilibili", user_id="u1", user_name="老王", timestamp_ms=900)
    first = await _session(store, started=1_000, ended=2_000)
    current = await _session(store, started=3_000)
    await _streamer_says(store, first, "老王你上次说的挖矿我记着呢", 1_100)
    await _streamer_says(store, current, "老王你来了，接着挖矿", 3_100)
    service = await _service(store, current_session=current)

    text = await service.recall("挖矿")
    assert "某位观众你上次说的挖矿我记着呢" in text  # 跨场结果遮名
    assert "老王你上次说的" not in text
    assert "老王你来了，接着挖矿" in text  # 本场结果不遮


async def test_recall_ignores_viewer_name_keywords_with_notice(store: SQLiteDatabase) -> None:
    await seed_viewer(store.viewers, platform="bilibili", user_id="u1", user_name="老王", timestamp_ms=900)
    pk = await _session(store, started=1_000)
    await _streamer_says(store, pk, "今天挖矿很顺利", 1_100)
    service = await _service(store, current_session=pk)

    text = await service.recall("老王 挖矿")
    assert "（回忆工具不按观众名字查，已忽略 1 个名字）" in text
    assert "关键词「老王 挖矿」" in text  # 抬头照抄原查询词，便于核对
    assert "今天挖矿很顺利" in text

    only_name = await service.recall("老王")
    assert "已忽略 1 个名字" in only_name
    assert "没有可用的关键词了" in only_name


# ---------------------------------------------------------------------------
# 抬头命中总量
# ---------------------------------------------------------------------------


async def test_recall_header_shows_hit_total_when_danmaku_quota_truncates(store: SQLiteDatabase) -> None:
    """弹幕路命中 7 条只给保底名额 5 条时，抬头如实写命中共 7，模型看得出不是恰好给满。"""
    pk = await _session(store, started=1_000)
    for minute in range(7):
        await _viewer_says(
            store,
            pk,
            user_id=f"u{minute}",
            name="路人甲",
            text=f"挖矿大队第 {minute} 棒出发",
            ts=1_100 + minute * 60_000,
        )
    service = await _service(store, current_session=pk)

    outcome = await service.recall_detailed("挖矿", SCOPE_THIS_STREAM, ORDER_NEWEST)

    assert len(outcome.entries) == 5
    assert len([line for line in outcome.text.splitlines() if "观众说" in line]) == 5
    assert outcome.text.splitlines()[0].endswith("命中共 7，给出 5 条")


async def test_recall_header_shows_hit_total_when_everything_is_given(store: SQLiteDatabase) -> None:
    """命中数等于给出数时，抬头写命中共 2、给出 2 条，模型可知全部命中都已给出。"""
    pk = await _session(store, started=1_000)
    await _streamer_says(store, pk, "第一次提挖矿", 1_100)
    await _streamer_says(store, pk, "第二次提挖矿", 61_200)
    service = await _service(store, current_session=pk)

    text = await service.recall("挖矿", SCOPE_ALL)

    assert text.splitlines()[0].endswith("命中共 2，给出 2 条")


async def test_recall_header_without_hybrid_search_counts_remaining_paths(store: SQLiteDatabase) -> None:
    """没接混合检索时抬头不失真：命中总量改由弹幕等其余各路计数。"""
    pk = await _session(store, started=1_000)
    await _viewer_says(store, pk, user_id="u1", name="路人甲", text="挖矿真辛苦", ts=1_200)
    await _viewer_says(store, pk, user_id="u2", name="路人乙", text="挖矿加油", ts=1_300)
    service = MemoryRecallService(
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        archive_repo=store.archive,
        current_session_provider=lambda: pk,
        clock=FakeClock().now_ms,
    )

    text = await service.recall("挖矿", SCOPE_THIS_STREAM)

    assert text.splitlines()[0].endswith("命中共 2，给出 2 条")


# ---------------------------------------------------------------------------
# 空结果与异常
# ---------------------------------------------------------------------------


async def test_recall_returns_plain_note_when_nothing_matches(store: SQLiteDatabase) -> None:
    pk = await _session(store, started=1_000)
    await _streamer_says(store, pk, "今天挖矿很顺利", 1_100)
    service = await _service(store, current_session=pk)

    text = await service.recall("养猫")
    assert "0 条" in text
    assert "没找到相关的记忆" in text


async def test_recall_this_stream_without_live_session_says_so(store: SQLiteDatabase) -> None:
    service = await _service(store, current_session=None)
    text = await service.recall("挖矿", SCOPE_THIS_STREAM)
    assert "0 条" in text
    assert "现在不在直播" in text


async def test_recall_empty_query_asks_for_keywords(store: SQLiteDatabase) -> None:
    service = await _service(store, current_session=None)
    assert "想查什么" in await service.recall("  ")


class _ExplodingChatRepo:
    """读面一调用就抛错的仓储替身：验证查询异常转成平实说明、不反噬决策轮。

    只用作故障注入（不是可复用的正常替身），所以留在本测试文件内。
    """

    async def list_chat_session_bounds(self) -> List[Any]:
        raise RuntimeError("数据库炸了")


async def test_recall_query_failure_returns_note_without_raising() -> None:
    service = MemoryRecallService(
        chat_repo=_ExplodingChatRepo(),
        commitments_repo=None,
        archive_repo=None,
        viewer_repo=None,
        current_session_provider=lambda: None,
    )
    assert "没查到" in await service.recall("挖矿")


# ---------------------------------------------------------------------------
# Provider 组装
# ---------------------------------------------------------------------------


async def test_provider_exposes_memory_recall_tool(store: SQLiteDatabase) -> None:
    pk = await _session(store, started=1_000)
    await _streamer_says(store, pk, "今天挖矿很顺利", 1_100)
    provider = build_memory_recall_provider(await _service(store, current_session=pk))

    assert provider.name == MEMORY_RECALL_PROVIDER_NAME
    assert {spec.full_name for spec in provider.list_tools()} == {MEMORY_RECALL_TOOL_NAME}

    result = await provider.invoke(ToolInvocation(tool_name=MEMORY_RECALL_TOOL_NAME, arguments={"query": "挖矿"}))
    assert result.success, result.error_message
    assert "今天挖矿很顺利" in result.content
    assert "范围：全部" in result.content  # 缺省 scope = all
    assert "顺序：相关在前" in result.content  # 缺省 order = relevant

    # 空 query 走业务说明（不是执行失败）
    empty = await provider.invoke(ToolInvocation(tool_name=MEMORY_RECALL_TOOL_NAME, arguments={}))
    assert empty.success
    assert "想查什么" in empty.content


async def test_recall_marks_which_save_game_memories_belong_to(store: SQLiteDatabase) -> None:
    """眼下在新档：老档里的档案行、承诺注明不是眼下这个存档；那场只在老档玩过时，她那场说过的话也注明。"""
    old = await _session(store, started=1_000, ended=2_000)
    roof_chat_id = await _streamer_says(store, old, "屋顶终于封好了", 1_100)
    await _streamer_says(store, old, "屋顶还差避雷针", 1_150)
    await store.events.insert_game_event(
        live_session_id=old,
        game="minecraft",
        event_type="milestone",
        message="m",
        timestamp_ms=1_050,
        save_id="a",
        save_name="老档",
    )
    await store.archive.insert_line(
        live_session_id=old,
        text="Minecraft：屋顶封好了",
        quote="屋顶终于封好了",
        evidence_chat_id=roof_chat_id,
        game="minecraft",
        save_id="a",
        save_name="老档",
    )
    await store.commitments.insert_commitment(what="屋顶再加一层", quote="屋顶下次再加一层", game="minecraft")
    await _index(store)
    service = MemoryRecallService(
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        archive_repo=store.archive,
        current_session_provider=lambda: None,
        clock=FakeClock().now_ms,
        event_repo=store.events,
        saves_provider=lambda: {"minecraft": GameSave(id="b", name="新档")},
        search=MemorySearch(repo=store.memory_index, embedding=None),
    )

    lines = _hit_lines(await service.recall("屋顶"))

    assert any("你说：「屋顶还差避雷针」（那场 minecraft 在「老档」里，不是眼下这个存档）" in line for line in lines)
    assert not any("你说：「屋顶终于封好了」" in line for line in lines)
    assert any(
        "档案「Minecraft：屋顶封好了」" in line and "在 minecraft「老档」里，不是眼下这个存档" in line for line in lines
    )
    assert any("屋顶再加一层" in line and "在 minecraft 里，不确定是哪个存档" in line for line in lines)
    # 不分存档时一句都不注
    assert "存档" not in await (await _service(store)).recall("屋顶")


async def test_recall_deduplicates_speech_covered_by_archive_or_commitment(store: SQLiteDatabase) -> None:
    """同一句话既有台词又有档案行/公开承诺时只占一个回忆名额，8 件独立往事都能进前 8 条。"""
    old = await _session(store, started=1_000, ended=2_000)
    current = await _session(store, started=3_000)
    # 7 件各有台词+档案行的往事 + 1 件有台词+公开承诺的往事：若不去重，前 4 件就会占满 8 个名额
    for index in range(7):
        phrase = f"我们在花园第 {index} 区种了蓝绣球"
        chat_id = await _streamer_says(store, old, phrase, 1_100 + index * 10)
        await store.archive.insert_line(
            live_session_id=old,
            text=f"花园第 {index} 区种蓝绣球",
            quote=phrase,
            evidence_chat_id=chat_id,
        )
    promise_phrase = "下次在花园入口补一排蓝绣球"
    promise_chat_id = await _streamer_says(store, old, promise_phrase, 1_500)
    await store.commitments.insert_commitment(
        what="花园入口补蓝绣球",
        quote=promise_phrase,
        evidence_chat_id=promise_chat_id,
        created_session_id=old,
        now_ms_value=1_500,
    )
    service = await _service(store, current_session=current)

    outcome = await service.recall_detailed("花园 蓝绣球")
    lines = _hit_lines(outcome.text)

    assert len(outcome.entries) == 8
    assert len(lines) == 8
    for index in range(7):
        assert any(f"档案「花园第 {index} 区种蓝绣球」" in line for line in lines)
    assert any("你答应过（未了结）花园入口补蓝绣球" in line for line in lines)
    assert all(entry.source in ("archive", "commitment") for entry in outcome.entries)


async def test_recall_promotes_archive_line_when_its_speech_ranks_higher(store: SQLiteDatabase) -> None:
    """裸台词因多含一个查询词排第 1、引用它的档案行排在干扰项后面时，仍在第 1 名给出带来源注记的档案行。"""
    old = await _session(store, started=1_000, ended=2_000)
    current = await _session(store, started=3_000)
    target_chat_id = await _streamer_says(store, old, "我们在古堡塔尖挂好了风铃", 1_100)
    for index in range(9):
        await _streamer_says(store, old, f"走廊窗边也挂了第 {index} 串风铃", 1_200 + index * 10)
    with store.manager.transaction() as conn:
        conn.execute(
            "INSERT INTO archive_lines(live_session_id, text, quote, evidence_chat_id, source)"
            " VALUES (?, '塔尖挂风铃', '挂好了风铃', ?, 'viewer')",
            (old, target_chat_id),
        )
    service = await _service(store, current_session=current)

    outcome = await service.recall_detailed("古堡 风铃")
    lines = _hit_lines(outcome.text)

    assert outcome.entries[0].source == "archive"
    assert "档案「塔尖挂风铃」" in lines[0]
    assert "和观众一起定的，不记得是哪一位，别点名" in lines[0]
    assert not any("你说：「我们在古堡塔尖挂好了风铃」" in line for line in lines)


# ---------------------------------------------------------------------------
# 游戏进展
# ---------------------------------------------------------------------------


async def _game_event(store: SQLiteDatabase, pk: int, event_type: str, message: str, ts: int, save_id: str = "") -> int:
    return await store.events.insert_game_event(
        live_session_id=pk,
        game="minecraft",
        event_type=event_type,
        message=message,
        timestamp_ms=ts,
        save_id=save_id,
        save_name="老档" if save_id else "",
    )


async def test_recall_finds_game_milestones_and_reports_but_not_chat_or_alerts(store: SQLiteDatabase) -> None:
    """里程碑与阶段汇报是"做到哪一步"的事实，查得到；游戏聊天、安全阀不进索引，查不到。"""
    old = await _session(store, started=1_000, ended=2_000)
    await _streamer_says(store, old, "今天先到这里", 1_900)  # 有台词的场次才认得出"上一场"
    await _game_event(store, old, "milestone", "灯塔盖好了", 1_100)
    await _game_event(store, old, "report", "灯塔地基打完，还差塔身", 1_200)
    await _game_event(store, old, "chat", "玩家 某人：灯塔好丑", 1_300)
    await _game_event(store, old, "attention_required", "灯塔附近卡住了", 1_400)
    current = await _session(store, started=3_000)
    service = await _service(store, current_session=current)

    lines = _hit_lines(await service.recall("灯塔"))

    assert "- 上一场 游戏里（里程碑）：灯塔盖好了" in lines
    assert "- 上一场 游戏里（阶段汇报）：灯塔地基打完，还差塔身" in lines
    assert len(lines) == 2


async def test_recall_marks_the_save_of_game_progress_and_respects_this_stream(store: SQLiteDatabase) -> None:
    old = await _session(store, started=1_000, ended=2_000)
    await _streamer_says(store, old, "今天先到这里", 1_900)
    await _game_event(store, old, "milestone", "灯塔盖好了", 1_100, save_id="a")
    current = await _session(store, started=3_000)
    await _game_event(store, current, "report", "开始在新档盖灯塔", 3_100, save_id="b")
    await _index(store)
    service = MemoryRecallService(
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        archive_repo=store.archive,
        current_session_provider=lambda: current,
        clock=FakeClock().now_ms,
        event_repo=store.events,
        saves_provider=lambda: {"minecraft": GameSave(id="b", name="新档")},
        search=MemorySearch(repo=store.memory_index, embedding=None),
    )

    everything = _hit_lines(await service.recall("灯塔"))
    assert "- 上一场 游戏里（里程碑）：灯塔盖好了（在 minecraft「老档」里，不是眼下这个存档）" in everything
    this_stream = _hit_lines(await service.recall("灯塔", scope=SCOPE_THIS_STREAM))
    assert len(this_stream) == 1 and "开始在新档盖灯塔" in this_stream[0] and "就是眼下这个存档" in this_stream[0]


async def test_recall_merges_adjacent_same_session_speech_once_without_danmaku_or_dropped(
    store: SQLiteDatabase,
) -> None:
    """同场 ±30s 内相邻两句同时命中时拼成连贯单条，只占 1 个名额、covered_chat_ids 含两句主键，且绝不混入观众弹幕。"""
    old = await _session(store, started=1_000, ended=200_000)
    current = await _session(store, started=300_000)
    first_id = await _streamer_says(store, old, "北边刚摆好高炉", 10_000)
    await _viewer_says(store, old, user_id="u1", name="路人甲", text="高炉旁边蒸汽管歪了", ts=15_000)
    await _streamer_says(store, old, "高炉这句没送出去", 18_000, dropped_at_ms=18_500)
    second_id = await _streamer_says(store, old, "结果蒸汽管接反了", 22_000)

    service = await _service(store, current_session=current)
    outcome = await service.recall_detailed("高炉 蒸汽管")
    lines = _hit_lines(outcome.text)

    assert len(outcome.entries) == 1
    assert len(lines) == 1
    assert "北边刚摆好高炉 结果蒸汽管接反了" in lines[0]
    assert "蒸汽管歪了" not in outcome.text
    assert "没送出去" not in outcome.text
    assert outcome.entries[0].covered_chat_ids == (first_id, second_id)


async def test_recall_caps_near_duplicate_speech_across_sessions_without_blocking_distinct_memories(
    store: SQLiteDatabase,
) -> None:
    """跨 5 场反复说几乎同一句话时，近似复读台词最多占 2 个名额，把剩余坑位留给不同往事。"""
    for idx in range(5):
        sess = await _session(store, started=1_000 + idx * 100_000, ended=50_000 + idx * 100_000)
        suffix = "了" if idx % 2 == 0 else "啦"
        await _streamer_says(store, sess, f"拐角那台运输矿车又卡住{suffix}", 10_000 + idx * 100_000)

    other_sess = await _session(store, started=600_000, ended=650_000)
    await _streamer_says(store, other_sess, "今天把海底神殿的矿车铁轨全铺通了", 610_000)
    await _streamer_says(store, other_sess, "矿车卸载站加了漏斗箱子", 645_000)
    current = await _session(store, started=800_000)

    service = await _service(store, current_session=current)
    outcome = await service.recall_detailed("矿车")
    lines = _hit_lines(outcome.text)

    repeated = [line for line in lines if "拐角那台运输矿车又卡住" in line]
    assert len(repeated) == MAX_NEAR_DUPLICATE_SPEECH == 2
    assert any("海底神殿的矿车铁轨全铺通了" in line for line in lines)
    assert any("矿车卸载站加了漏斗箱子" in line for line in lines)


async def test_recall_trims_weak_literal_matches_to_two_with_plain_notice(store: SQLiteDatabase) -> None:
    """整次查询无强相关命中、只剩字面孤立碎片或纯虚词擦边时，最多保留前 2 条并在抬头下附平实提醒。"""
    old = await _session(store, started=1_000, ended=500_000)
    for idx in range(6):
        await _streamer_says(store, old, f"今天吃了个红苹果补充体力第 {idx} 次", 10_000 + idx * 60_000)
    current = await _session(store, started=600_000)
    service = await _service(store, current_session=current)

    # 查询"沙漠神殿 附魔金苹果"（多个汉字实词二元组），库里只零星擦到"苹果"一词，无强相关命中
    outcome = await service.recall_detailed("沙漠神殿 附魔金苹果")
    lines = _hit_lines(outcome.text)

    assert len(outcome.entries) <= WEAK_MATCH_MAX_RESULTS == 2
    assert len(lines) == len(outcome.entries) <= 2
    assert WEAK_MATCH_NOTICE in outcome.text.splitlines()
    assert RECALL_MIN_COSINE == pytest.approx(0.50)


async def test_recall_weak_speech_stays_capped_while_danmaku_quota_still_applies(store: SQLiteDatabase) -> None:
    """弱擦边台词最多 2 条的降级形态不变；弹幕保底命中照给且排在前，有保底命中时不附弱擦边提醒。"""
    old = await _session(store, started=1_000, ended=500_000)
    for idx in range(6):
        await _streamer_says(store, old, f"今天吃了个红苹果补充体力第 {idx} 次", 10_000 + idx * 60_000)
    current = await _session(store, started=600_000)
    await _viewer_says(store, current, user_id="u1", name="路人甲", text="附魔金苹果到底在哪弄", ts=601_000)
    await _viewer_says(store, current, user_id="u2", name="路人乙", text="我也想要附魔金苹果", ts=602_000)
    service = await _service(store, current_session=current)

    outcome = await service.recall_detailed("沙漠神殿 附魔金苹果")

    sources = [entry.source for entry in outcome.entries]
    assert sources.count("danmaku") == 2
    assert sources.count("speech") == 2, "弱擦边台词仍最多 2 条"
    assert sources[0] == "danmaku", "保底弹幕排在擦边台词前"
    assert WEAK_MATCH_NOTICE not in outcome.text.splitlines()


async def test_recall_reads_current_save_work_docs_with_masking_and_isolates_other_saves(
    store: SQLiteDatabase,
) -> None:
    """回忆只读命中眼下所在存档的工作笔记与未完成待办，跨场遮名、跳过已完结待办，且别的存档工作文档绝不串入。"""
    await seed_viewer(store.viewers, platform="bilibili", user_id="u1", user_name="路人甲", timestamp_ms=500)
    old = await _session(store, started=1_000, ended=50_000)
    current = await _session(store, started=100_000)

    await store.game_work_docs.save_work_docs(
        game="minecraft",
        save_id="save-now",
        save_name="现行世界",
        notebook="## 刷铁机\n- 北侧还差两格栏杆，路人甲提醒过注意防雷",
        todos=[
            {"content": "补齐刷铁机北侧两格栏杆", "status": "in_progress"},
            {"content": "刷铁机旧脚手架已拆除", "status": "completed"},
        ],
        updated_session_id=old,
    )
    await store.game_work_docs.save_work_docs(
        game="minecraft",
        save_id="save-other",
        save_name="隔壁旧档",
        notebook="【刷铁机】隔壁旧档的刷铁机建在海底",
        todos=[{"content": "隔壁旧档刷铁机扩建", "status": "pending"}],
        updated_session_id=old,
    )
    for idx in range(8):
        await _streamer_says(store, old, f"之前聊过刷铁机方案第 {idx} 版", 2_000 + idx * 60_000)
    await _index(store)

    service = MemoryRecallService(
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        archive_repo=store.archive,
        viewer_repo=store.viewers,
        current_session_provider=lambda: current,
        clock=FakeClock().now_ms,
        event_repo=store.events,
        saves_provider=lambda: {"minecraft": GameSave(id="save-now", name="现行世界")},
        search=MemorySearch(repo=store.memory_index, embedding=None),
        work_docs_repo=store.game_work_docs,
    )

    outcome = await service.recall_detailed("刷铁机")
    lines = _hit_lines(outcome.text)

    # 总额上限已退役：主路 8 句相关台词全给 + 工作笔记保底 2 条，共 10 条
    assert len(outcome.entries) == 10
    work_doc_entries = [entry for entry in outcome.entries if entry.source == "work_doc"]
    assert len(work_doc_entries) >= 1
    assert any(
        "当前存档工作笔记（minecraft「现行世界」）：【刷铁机】北侧还差两格栏杆，某位观众提醒过注意防雷" in line
        for line in lines
    )
    assert any("进行中待办：补齐刷铁机北侧两格栏杆" in line for line in lines)
    assert "路人甲" not in outcome.text, "跨场工作笔记须遮掉已知观众昵称"
    assert "旧脚手架已拆除" not in outcome.text, "已完成待办不返回"
    assert "隔壁旧档" not in outcome.text, "非当前存档的工作文档绝不串入"


async def test_recall_searches_pinned_rules_with_masking_and_length_limit(
    store: SQLiteDatabase,
) -> None:
    """存档工作文档的 pinned_rules 纳入回忆检索，渲染为「当前存档长期规矩」，遵守遮名与长度上限。"""
    await seed_viewer(store.viewers, platform="bilibili", user_id="u2", user_name="路人乙", timestamp_ms=500)
    old = await _session(store, started=1_000, ended=50_000)
    current = await _session(store, started=100_000)
    long_rule = "公共高炉使用规矩：路人乙强调过烧矿前先检查燃料槽" + "细节" * 90

    await store.game_work_docs.save_work_docs(
        game="minecraft",
        save_id="save-now",
        save_name="现行世界",
        notebook="",
        todos=[],
        pinned_rules=[long_rule],
        updated_session_id=old,
    )

    service = MemoryRecallService(
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        archive_repo=store.archive,
        viewer_repo=store.viewers,
        current_session_provider=lambda: current,
        clock=FakeClock().now_ms,
        event_repo=store.events,
        saves_provider=lambda: {"minecraft": GameSave(id="save-now", name="现行世界")},
        search=MemorySearch(repo=store.memory_index, embedding=None),
        work_docs_repo=store.game_work_docs,
    )

    outcome = await service.recall_detailed("公共高炉")
    lines = _hit_lines(outcome.text)
    assert len(lines) == 1
    assert "当前存档长期规矩（minecraft「现行世界」）：公共高炉使用规矩：某位观众强调过烧矿前先检查燃料槽" in lines[0]
    assert "路人乙" not in outcome.text
    assert lines[0].endswith("…")
    # 片段正文（冒号后）不得超过 SPEECH_SNIPPET_MAX_CHARS
    body = lines[0].split("）：", 1)[1]
    assert len(body) <= 140


async def test_recall_merges_short_term_callback_with_dedup_privacy_and_error_isolation(
    store: SQLiteDatabase,
    loguru_capture: Any,
) -> None:
    """short_term_recall 在 all / this_stream 下拉取合并、去重、尊重遗忘名单遮名，且异常时隔离降级。"""
    current = await _session(store, started=100_000)
    await store.game_work_docs.save_work_docs(
        game="minecraft",
        save_id="save-now",
        save_name="现行世界",
        notebook="## 仓库\n- 东侧红石箱归同伴共用，取完要补齐",
        todos=[],
        updated_session_id=current,
    )

    class _FakePrivacy:
        def mask_speech(self, text: str) -> str:
            return text.replace("隐身观众", "某位观众")

    seen_calls: list[tuple[str, str, int]] = []

    async def _short_term(query: str, scope: str, limit: int) -> list[RecallEntry]:
        seen_calls.append((query, scope, limit))
        return [
            RecallEntry(
                source="short_term",
                source_id=1,
                timestamp_ms=120_000,
                text="- 本场游戏短期记忆：东侧红石箱归同伴共用，取完要补齐",
            ),
            RecallEntry(
                source="short_term",
                source_id=2,
                timestamp_ms=130_000,
                text="本场游戏短期记忆：隐身观众提醒红石箱旁边有隐藏暗门",
            ),
        ]

    service = MemoryRecallService(
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        archive_repo=store.archive,
        privacy_service=_FakePrivacy(),
        viewer_repo=store.viewers,
        current_session_provider=lambda: current,
        clock=FakeClock().now_ms,
        event_repo=store.events,
        saves_provider=lambda: {"minecraft": GameSave(id="save-now", name="现行世界")},
        search=MemorySearch(repo=store.memory_index, embedding=None),
        work_docs_repo=store.game_work_docs,
        short_term_recall=_short_term,
    )

    all_outcome = await service.recall_detailed("红石箱", scope="all")
    stream_outcome = await service.recall_detailed("红石箱", scope="this_stream")

    assert [call[1] for call in seen_calls] == ["all", "this_stream"]
    assert any("隐藏暗门" in entry.text for entry in all_outcome.entries)
    assert any("隐藏暗门" in entry.text for entry in stream_outcome.entries)
    assert "隐身观众" not in all_outcome.text and "某位观众提醒红石箱旁边有隐藏暗门" in all_outcome.text
    # 与工作笔记重复的那条短期记忆被去重，不出现两次「东侧红石箱归同伴共用」
    assert all_outcome.text.count("东侧红石箱归同伴共用") == 1

    # 回调抛异常时记录 warning 并降级，其余记忆照常返回
    async def _broken(_query: str, _scope: str, _limit: int) -> list[RecallEntry]:
        raise RuntimeError("短期记忆暂不可用")

    broken_service = MemoryRecallService(
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        archive_repo=store.archive,
        viewer_repo=store.viewers,
        current_session_provider=lambda: current,
        clock=FakeClock().now_ms,
        event_repo=store.events,
        saves_provider=lambda: {"minecraft": GameSave(id="save-now", name="现行世界")},
        search=MemorySearch(repo=store.memory_index, embedding=None),
        work_docs_repo=store.game_work_docs,
        short_term_recall=_broken,
    )
    fallback = await broken_service.recall_detailed("红石箱", scope="all")
    assert "东侧红石箱归同伴共用" in fallback.text
    assert any(rec["level"] == "WARNING" and "短期记忆回调失败" in rec["message"] for rec in loguru_capture.records)
