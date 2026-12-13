"""MaiGO 已推内容读取器测试：回填后按断点枚举（L1/L0/L2）、遮名一致、缺行占位与留档服务列表。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List


from src.modules.maigo_sync import CheckinSentLog, MaigoSyncContentService, ReceivedItemLog
from src.modules.maigo_sync.backfill import StartupHistoryBackfiller
from src.modules.maigo_sync.selection import (
    L1_ARCHIVE_KEY_PREFIX,
    L1_COMMITMENT_KEY_PREFIX,
    L1_SUMMARY_KEY_PREFIX,
    WorldKeyParts,
    creature_world_key,
    l1_archive_key,
    l1_commitment_key,
    l1_summary_key,
    parse_l1_key_id,
    parse_world_key,
    workdoc_world_key,
)
from src.modules.maigo_sync.synced_content import SyncedContentReader
from src.modules.storage.database import SQLiteDatabase
from src.modules.types.session_kind import SESSION_KIND_LIVE, SESSION_KIND_REHEARSAL
from tests.modules.maigo_sync.fakes import StubMaiGOClient


async def _seed_and_backfill(tmp_path: Path) -> tuple[SyncedContentReader, int, int, int]:
    """播种一场正式场（含台词/档案/承诺/互动/事实/世界记录）并真实跑一轮回填，返回读取器与场次号。"""
    db_file = tmp_path / "amaidesu.db"
    state_file = tmp_path / "maigo_backfill_state.json"
    now_val = 1_795_660_000_000
    recent_t = now_val - 2 * 86_400_000

    db = SQLiteDatabase(db_file)
    await db.initialize()
    try:
        live_sid = await db.sessions.insert_live_session(
            stream_id="live-1", platform="bilibili", kind=SESSION_KIND_LIVE, started_at_ms=recent_t, title="主线建家"
        )
        await db.sessions.insert_live_session(
            stream_id="reh-1",
            platform="bilibili",
            kind=SESSION_KIND_REHEARSAL,
            started_at_ms=recent_t + 100,
            title="彩排",
        )
        chat_id = await db.chat.insert_live_chat(
            live_session_id=live_sid,
            timestamp_ms=recent_t + 50,
            sender_role="assistant",
            content="高炉终于亮起来了！周末一定铺完铁路。",
            message_type="speech",
        )
        await db.chat.insert_live_chat(
            live_session_id=live_sid,
            timestamp_ms=recent_t + 60,
            sender_role="assistant",
            content="观众丙 送的面包收到了，谢谢观众丙！",
            message_type="speech",
        )
        await db.archive.insert_line(
            live_session_id=live_sid,
            text="在海边建成高炉仓库",
            quote="高炉终于亮起来了！",
            evidence_chat_id=chat_id,
            game="minecraft",
            save_id="save-ocean-1",
            save_name="海洋一号档",
            highlight=True,
        )
        await db.commitments.insert_commitment(
            what="周末继续铺设铁路",
            quote="周末一定铺完",
            evidence_chat_id=chat_id,
            created_session_id=live_sid,
            save_id="save-ocean-1",
            now_ms_value=recent_t + 200,
        )
        await db.execute(
            "INSERT INTO viewers (id, platform, account_id, user_name, name_seen_ms, last_active_ms) VALUES (77, 'bilibili', 'u-77', '观众丙', ?, ?)",
            (recent_t, recent_t),
        )
        await db.commitments.insert_commitment(
            what="私下答应某观众的悄悄话",
            quote="悄悄话",
            evidence_chat_id=chat_id,
            viewer_id=77,
            created_session_id=live_sid,
            now_ms_value=recent_t + 250,
        )
        p_keep = await db.game_players.meet_player(
            game="minecraft", uuid="uuid-keep-100", name="好友甲", live_session_id=live_sid, at_ms=recent_t + 300
        )
        p_forget = await db.game_players.meet_player(
            game="minecraft", uuid="uuid-forget-200", name="遗忘玩家乙", live_session_id=live_sid, at_ms=recent_t + 350
        )
        await db.execute("UPDATE game_players SET forget_requested_at_ms=? WHERE id=?", (recent_t + 360, p_forget.id))
        keep_inter_id = await db.game_players.add_interaction(
            player_id=p_keep.id,
            live_session_id=live_sid,
            kind="gift",
            fact={"item": "面包", "count": 2},
            at_ms=recent_t + 400,
        )
        forget_inter_id = await db.game_players.add_interaction(
            player_id=p_forget.id,
            live_session_id=live_sid,
            kind="gift",
            fact={"item": "苹果", "count": 1},
            at_ms=recent_t + 450,
        )
        await db.events.insert_game_event(
            live_session_id=live_sid,
            game="minecraft",
            event_type="milestone",
            message="解锁成就：高炉试运行成功",
            timestamp_ms=recent_t + 120,
            save_id="save-ocean-1",
            save_name="海洋一号档",
        )
        await db.execute(
            "INSERT INTO timeline_summary (live_session_id, start_ms, end_ms, summary) VALUES (?, ?, ?, ?)",
            (live_sid, recent_t + 10, recent_t + 200, "前半小时铺铁轨，后半小时建高炉仓库"),
        )
        await db.execute(
            "INSERT INTO game_work_docs (game, save_id, save_name, notebook, todos, pinned_rules, updated_session_id, updated_at_ms) "
            "VALUES ('minecraft', 'save-ocean-1', '海洋一号档', '高炉配料表与红石线路笔记', '[]', '[]', ?, ?)",
            (live_sid, recent_t + 480),
        )
        await db.execute(
            "INSERT INTO game_creatures (game, world_key, creature_key, type, kind, name, nickname, updated_at_ms) "
            "VALUES ('minecraft', 'save-ocean-1', 'uuid:dog-1', 'wolf', 'wolf', '狼', '小花', ?)",
            (recent_t + 490,),
        )
        await db.execute(
            "INSERT INTO game_social_facts (game, save_id, save_name, kind, text, quote, status, created_session_id, created_at_ms, updated_at_ms) "
            "VALUES ('minecraft', 'save-ocean-1', '海洋一号档', 'members', '好友甲负责照看海岸农场', '我来看着农场', 'active', ?, ?, ?)",
            (live_sid, recent_t + 460, recent_t + 460),
        )
    finally:
        await db.close()

    client = StubMaiGOClient()
    backfiller = StartupHistoryBackfiller(
        db_path=db_file,
        state_path=state_file,
        client=client,
        since_days=30,
        batch_interval_ms=0,
    )
    sent = await backfiller.run()
    assert sent > 0  # 回填真实送达

    # 断点文件里记下的是回填真实推送的集合（含遗忘玩家的互动未推）
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state["completed_sessions"] == [live_sid]  # 彩排场不进断点

    reader = SyncedContentReader(db_path=db_file, state_path=state_file)
    return reader, live_sid, keep_inter_id, forget_inter_id


async def test_reader_lists_backfilled_content_matching_push(tmp_path: Path) -> None:
    reader, live_sid, _keep_inter_id, _forget_inter_id = await _seed_and_backfill(tmp_path)

    # L1：档案行与公开承诺在列，私人承诺与彩排场不在
    l1 = reader.list_l1_entries()
    summaries = {item["summary"] for item in l1["items"]}
    assert "在海边建成高炉仓库" in summaries
    assert "周末继续铺设铁路" in summaries
    assert "私下答应某观众的悄悄话" not in summaries
    assert all(item["missing"] is False for item in l1["items"])
    commitment = next(item for item in l1["items"] if item["source"] == "commitment")
    assert commitment["promise_action"] == "open"

    # L0：场次清单只有正式场；原件明细含台词（遮名）/游戏事件/分段实录/档案行
    l0 = reader.list_l0_sessions()
    assert l0["total"] == 1 and l0["items"][0]["id"] == live_sid
    detail = reader.list_l0_records(live_sid)
    assert detail["in_backfill"] is True and detail["total"] >= 4
    # 场次清单带 record_count（档案行/游戏事件/分段实录/台词四表合计），
    # 供前端左列与右栏头用同一口径计数
    assert l0["items"][0]["record_count"] == detail["total"]
    by_type: Dict[str, list[Dict[str, Any]]] = {}
    for record in detail["records"]:
        by_type.setdefault(record["record_type"], []).append(record)
    masked = by_type["speech"][-1]["content"]
    assert "观众丙" not in masked and "某位观众" in masked  # 与推送同规则遮名
    assert any("解锁成就" in r["content"] for r in by_type["game_event"])
    assert any("铺铁轨" in r["content"] for r in by_type["timeline_chunk"])

    # L2：互动 / 社交事实 / 世界记录三桶齐全；推送侧已跳过遗忘玩家
    l2 = reader.list_l2_entries()
    assert l2["interactions"]["total"] == 1
    assert l2["interactions"]["items"][0]["player_name"] == "好友甲"
    assert "面包" in l2["interactions"]["items"][0]["fact_text"]
    assert l2["social_facts"]["total"] == 1 and "海岸农场" in l2["social_facts"]["items"][0]["text"]
    world_types = {item["record_type"] for item in l2["world"]["items"]}
    assert world_types == {"work_doc", "creature"}
    creature = next(item for item in l2["world"]["items"] if item["record_type"] == "creature")
    assert "小花" in creature["content"] and creature["metadata"]["died"] is False


async def test_reader_hides_interaction_for_player_forget_requested_after_push(tmp_path: Path) -> None:
    """推送后玩家才申请遗忘：断点集合里有这条互动，展示面也必须隐藏。"""
    db_file = tmp_path / "amaidesu.db"
    state_file = tmp_path / "maigo_backfill_state.json"
    db = SQLiteDatabase(db_file)
    await db.initialize()
    try:
        sid = await db.sessions.insert_live_session(
            stream_id="live-9",
            platform="bilibili",
            kind=SESSION_KIND_LIVE,
            started_at_ms=1_795_000_000_000,
            title="遗忘前推过",
        )
        player = await db.game_players.meet_player(
            game="minecraft", uuid="uuid-late-forget", name="后遗忘玩家", live_session_id=sid, at_ms=1_795_000_100_000
        )
        inter_id = await db.game_players.add_interaction(
            player_id=player.id, live_session_id=sid, kind="gift", fact={"item": "面包"}, at_ms=1_795_000_200_000
        )
    finally:
        await db.close()

    state_file.write_text(
        json.dumps(
            {
                "state_version": 2,
                "completed_knowledge_interactions": [inter_id],
                "updated_at_ms": 0,
            }
        ),
        encoding="utf-8",
    )
    # 推送之后玩家申请了遗忘
    db = SQLiteDatabase(db_file)
    await db.initialize()
    try:
        await db.execute("UPDATE game_players SET forget_requested_at_ms=? WHERE id=?", (1_795_000_300_000, player.id))
    finally:
        await db.close()

    reader = SyncedContentReader(db_path=db_file, state_path=state_file)
    l2 = reader.list_l2_entries()
    assert l2["interactions"]["total"] == 1  # 断点计数仍如实
    assert l2["interactions"]["items"] == []  # 展示页隐藏已遗忘玩家


async def test_reader_marks_rows_missing_without_failing(tmp_path: Path) -> None:
    db_file = tmp_path / "amaidesu.db"
    state_file = tmp_path / "maigo_backfill_state.json"
    db = SQLiteDatabase(db_file)
    await db.initialize()
    try:
        sid = await db.sessions.insert_live_session(
            stream_id="live-8",
            platform="bilibili",
            kind=SESSION_KIND_LIVE,
            started_at_ms=1_795_000_000_000,
            title="占位场",
        )
        await db.archive.insert_line(
            live_session_id=sid,
            text="还在的档案行",
            quote="还在的原话",
            evidence_chat_id=1,
            game="minecraft",
            save_id="s1",
        )
    finally:
        await db.close()

    state_file.write_text(
        json.dumps(
            {
                "state_version": 2,
                "completed_l1_keys": [
                    "backfill-amaidesu-archive-9999",  # 行已不在
                    "backfill-amaidesu-summary-8888",  # 行已不在
                    "未知格式键",  # 解析不了，跳过
                ],
                "completed_commitments": [7777],  # 行已不在
                "completed_archive_sessions": [sid, 424242],  # 一场真实、一场已删
                "completed_world_keys": [
                    "workdoc:minecraft:s1:1795000500000",  # 无匹配行（版本已更新）
                    "creature:minecraft:s1:uuid:cat-9:1795000600000",  # 无匹配行
                ],
                "updated_at_ms": 0,
            }
        ),
        encoding="utf-8",
    )
    reader = SyncedContentReader(db_path=db_file, state_path=state_file)

    l1 = reader.list_l1_entries()
    missing_items = [item for item in l1["items"] if item["missing"]]
    assert len(missing_items) == 3  # 三类来源的缺行都给占位条目
    assert all(item["summary"] for item in missing_items)  # 占位条目带说明文案

    l0 = reader.list_l0_sessions()
    assert l0["total"] == 2
    titles = {item["id"]: item["title"] for item in l0["items"]}
    assert "占位场" in titles[sid] and "已不在" in titles[424242]
    # 真实场计四表行数（这里只有 1 条档案行），本地记录已删的场给 0
    counts = {item["id"]: item["record_count"] for item in l0["items"]}
    assert counts[sid] == 1 and counts[424242] == 0
    detail = reader.list_l0_records(sid)
    assert detail["in_backfill"] is True and detail["total"] == 1
    assert reader.list_l0_records(999)["in_backfill"] is False  # 未回填过的场次

    l2 = reader.list_l2_entries()
    assert l2["world"]["total"] == 2 and all(item["missing"] for item in l2["world"]["items"])


async def test_reader_pagination_and_empty_state(tmp_path: Path) -> None:
    db_file = tmp_path / "amaidesu.db"
    state_file = tmp_path / "maigo_backfill_state.json"
    db = SQLiteDatabase(db_file)
    await db.initialize()
    try:
        sid = await db.sessions.insert_live_session(
            stream_id="live-7",
            platform="bilibili",
            kind=SESSION_KIND_LIVE,
            started_at_ms=1_795_000_000_000,
            title="分页场",
        )
        for idx in range(3):
            chat_id = await db.chat.insert_live_chat(
                live_session_id=sid,
                timestamp_ms=1_795_000_100_000 + idx,
                sender_role="assistant",
                content=f"档案行{idx}的证据句",
                message_type="speech",
            )
            await db.archive.insert_line(
                live_session_id=sid,
                text=f"档案行{idx}",
                quote=f"原话{idx}",
                evidence_chat_id=chat_id,
                game="minecraft",
                save_id="s1",
            )
    finally:
        await db.close()
    keys = [f"backfill-amaidesu-archive-{idx}" for idx in range(1, 4)]
    state_file.write_text(
        json.dumps({"state_version": 2, "completed_l1_keys": keys, "completed_archive_sessions": [sid]}),
        encoding="utf-8",
    )
    reader = SyncedContentReader(db_path=db_file, state_path=state_file)

    page_one = reader.list_l1_entries(limit=2, offset=0)
    page_two = reader.list_l1_entries(limit=2, offset=2)
    assert page_one["total"] == 3 and len(page_one["items"]) == 2
    assert len(page_two["items"]) == 1
    assert {item["summary"] for item in page_one["items"]}.isdisjoint({item["summary"] for item in page_two["items"]})

    empty_reader = SyncedContentReader(db_path=db_file, state_path=tmp_path / "not_exist.json")
    assert empty_reader.list_l1_entries()["total"] == 0
    assert empty_reader.list_l0_sessions()["total"] == 0
    l2 = empty_reader.list_l2_entries()
    assert l2["interactions"]["total"] == 0 and l2["world"]["total"] == 0


async def test_l1_two_phase_pagination_matches_full_resolution_order(tmp_path: Path) -> None:
    """L1 两阶段真分页契约：逐页拼回与全量解析口径逐条一致，total 恒定，页间不重不漏。

    occurred 编排（档案行无 created_at_ms 列，回退场次 started_at_ms）：
    承诺 t+5000 > 分段实录 end_ms t+4000 > 晚场档案行 t+3000 > 早场档案行 t+1000
    > 三条本地缺行 0（occurred 同为 0 时按幂等键字符串降序）。
    """
    db_file = tmp_path / "amaidesu.db"
    state_file = tmp_path / "maigo_backfill_state.json"
    t = 1_795_000_000_000
    db = SQLiteDatabase(db_file)
    await db.initialize()
    try:
        sid_early = await db.sessions.insert_live_session(
            stream_id="live-a", platform="bilibili", kind=SESSION_KIND_LIVE, started_at_ms=t + 1000, title="早场"
        )
        sid_late = await db.sessions.insert_live_session(
            stream_id="live-b", platform="bilibili", kind=SESSION_KIND_LIVE, started_at_ms=t + 3000, title="晚场"
        )
        for sid, texts in ((sid_early, ("早场档案行甲", "早场档案行乙")), (sid_late, ("晚场档案行甲", "晚场档案行乙"))):
            for text in texts:
                chat_id = await db.chat.insert_live_chat(
                    live_session_id=sid,
                    timestamp_ms=t,
                    sender_role="assistant",
                    content=f"{text}的证据句",
                    message_type="speech",
                )
                await db.archive.insert_line(
                    live_session_id=sid, text=text, quote=f"{text}原话", evidence_chat_id=chat_id, game="minecraft"
                )
        cid = await db.commitments.insert_commitment(
            what="周末继续铺设铁路",
            quote="周末一定铺完",
            evidence_chat_id=None,
            created_session_id=sid_early,
            now_ms_value=t + 5000,
        )
        assert cid is not None
        await db.execute(
            "INSERT INTO timeline_summary (live_session_id, start_ms, end_ms, summary) VALUES (?, ?, ?, ?)",
            (sid_late, t + 10, t + 4000, "晚场前半铺铁轨"),
        )
    finally:
        await db.close()

    state_file.write_text(
        json.dumps(
            {
                "state_version": 2,
                "completed_l1_keys": [f"backfill-amaidesu-archive-{idx}" for idx in range(1, 5)]
                + [
                    "backfill-amaidesu-summary-1",  # 真实分段实录（end_ms t+4000）
                    "backfill-amaidesu-archive-9999",
                    "backfill-amaidesu-commitment-7777",
                    "backfill-amaidesu-summary-8888",
                ],
                "completed_commitments": [cid],
                "updated_at_ms": 0,
            }
        ),
        encoding="utf-8",
    )
    reader = SyncedContentReader(db_path=db_file, state_path=state_file)

    expected_keys = [
        f"backfill-amaidesu-commitment-{cid}",  # 承诺 occurred t+5000（completed_commitments 走并入路径）
        "backfill-amaidesu-summary-1",  # 分段实录 end_ms t+4000
        "backfill-amaidesu-archive-4",  # 晚场 t+3000，同 occurred 按幂等键降序
        "backfill-amaidesu-archive-3",
        "backfill-amaidesu-archive-2",  # 早场 t+1000
        "backfill-amaidesu-archive-1",
        "backfill-amaidesu-summary-8888",  # 三条缺行 occurred 0，键降序
        "backfill-amaidesu-commitment-7777",
        "backfill-amaidesu-archive-9999",
    ]
    full = reader.list_l1_entries(limit=200, offset=0)
    assert full["total"] == 9
    assert [item["idempotency_key"] for item in full["items"]] == expected_keys

    # 逐页（页宽 3）拼回与全量口径逐条一致；total 每页不变
    paged_keys: List[str] = []
    for offset in (0, 3, 6):
        page = reader.list_l1_entries(limit=3, offset=offset)
        assert page["total"] == 9
        paged_keys.extend(item["idempotency_key"] for item in page["items"])
        for item, baseline in zip(page["items"], full["items"][offset : offset + 3], strict=True):
            assert item == baseline
    assert paged_keys == expected_keys

    # 页宽 2 的第 1/2 页内容不同且不重叠
    page_one = reader.list_l1_entries(limit=2, offset=0)
    page_two = reader.list_l1_entries(limit=2, offset=2)
    keys_one = {item["idempotency_key"] for item in page_one["items"]}
    keys_two = {item["idempotency_key"] for item in page_two["items"]}
    assert keys_one == {f"backfill-amaidesu-commitment-{cid}", "backfill-amaidesu-summary-1"}
    assert keys_two == {"backfill-amaidesu-archive-4", "backfill-amaidesu-archive-3"}
    assert keys_one.isdisjoint(keys_two)


async def test_l2_world_bucket_pages_across_many_keys(tmp_path: Path) -> None:
    """世界桶多键分页：整表一条查询 + 内存排序后切页，逐页拼回与全量一致，缺行给占位。"""
    db_file = tmp_path / "amaidesu.db"
    state_file = tmp_path / "maigo_backfill_state.json"
    t = 1_795_000_000_000
    db = SQLiteDatabase(db_file)
    await db.initialize()
    try:
        sid = await db.sessions.insert_live_session(
            stream_id="live-w", platform="bilibili", kind=SESSION_KIND_LIVE, started_at_ms=t, title="世界桶场"
        )
        for idx, updated in enumerate((t + 500, t + 300, t + 100)):
            await db.execute(
                "INSERT INTO game_work_docs (game, save_id, save_name, notebook, todos, pinned_rules,"
                " updated_session_id, updated_at_ms) VALUES ('minecraft', ?, '存档', ?, '[]', '[]', ?, ?)",
                (f"save-{idx}", f"笔记{idx}", sid, updated),
            )
        for idx, updated in enumerate((t + 400, t + 200)):
            await db.execute(
                "INSERT INTO game_creatures (game, world_key, creature_key, type, kind, name, nickname,"
                " updated_at_ms) VALUES ('minecraft', 'save-0', ?, 'wolf', 'wolf', ?, '', ?)",
                (f"uuid:pet-{idx}", f"同伴{idx}", updated),
            )
    finally:
        await db.close()

    state_file.write_text(
        json.dumps(
            {
                "state_version": 2,
                "completed_world_keys": [
                    workdoc_world_key("minecraft", "save-0", t + 500),
                    workdoc_world_key("minecraft", "save-1", t + 300),
                    workdoc_world_key("minecraft", "save-2", t + 100),
                    creature_world_key("minecraft", "save-0", "uuid:pet-0", t + 400),
                    creature_world_key("minecraft", "save-0", "uuid:pet-1", t + 200),
                    workdoc_world_key("minecraft", "save-0", t + 999),  # 该版本已更新，行匹配不到
                ],
                "updated_at_ms": 0,
            }
        ),
        encoding="utf-8",
    )
    reader = SyncedContentReader(db_path=db_file, state_path=state_file)

    full = reader.list_l2_entries(limit=100, offset=0)["world"]
    assert full["total"] == 6
    assert [item["occurred_at_ms"] for item in full["items"]] == [t + 999, t + 500, t + 400, t + 300, t + 200, t + 100]
    assert full["items"][0]["missing"] is True  # 最新键匹配不到行，占位条目仍按断点键时刻参与排序

    paged_keys: List[Any] = []
    for offset in (0, 2, 4):
        page = reader.list_l2_entries(limit=2, offset=offset)["world"]
        assert page["total"] == 6
        paged_keys.extend(item["idempotency_key"] for item in page["items"])
        for item, baseline in zip(page["items"], full["items"][offset : offset + 2], strict=True):
            assert item == baseline
    assert paged_keys == [item["idempotency_key"] for item in full["items"]]


async def test_service_list_cache_invalidation_on_append(tmp_path: Path, monkeypatch: Any) -> None:
    """留档读缓存：同键命中不重读文件；追加改 size 后失效，清单立即见新值。"""
    sent_path = tmp_path / "sent.jsonl"
    sent_log = CheckinSentLog(sent_path)
    received_log = ReceivedItemLog(tmp_path / "received.jsonl")
    reader = SyncedContentReader(db_path=tmp_path / "amaidesu.db", state_path=tmp_path / "state.json")
    service = MaigoSyncContentService(reader=reader, checkin_sent_log=sent_log, received_log=received_log)

    sent_log.append_sent(
        live_session_id=48,
        title="早场",
        checkout_id="chk-48",
        sent_at_ms=1000,
        discarded=False,
        payload={"archive_lines": [], "archive_records": [], "promises": [], "interactions": [], "social_facts": []},
    )

    calls = {"n": 0}
    original_read_text = Path.read_text

    def counting_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == sent_path:
            calls["n"] += 1
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting_read_text)

    assert service.list_checkins()["total"] == 1
    reads_after_first = calls["n"]
    assert service.list_checkins()["total"] == 1  # 同 (mtime_ns, size) 键命中，不重读
    assert service.get_checkin(48) is not None
    assert calls["n"] == reads_after_first

    sent_log.append_sent(
        live_session_id=49,
        title="晚场",
        checkout_id="chk-49",
        sent_at_ms=2000,
        discarded=False,
        payload={"archive_lines": [], "archive_records": [], "promises": [], "interactions": [], "social_facts": []},
    )
    assert service.list_checkins()["total"] == 2  # 追加必改 size，缓存失效后读到新行
    assert calls["n"] > reads_after_first


async def test_service_lists_checkins_and_received_with_filters(tmp_path: Path) -> None:
    sent_log = CheckinSentLog(tmp_path / "sent.jsonl")
    received_log = ReceivedItemLog(tmp_path / "received.jsonl")
    reader = SyncedContentReader(db_path=tmp_path / "amaidesu.db", state_path=tmp_path / "state.json")
    service = MaigoSyncContentService(reader=reader, checkin_sent_log=sent_log, received_log=received_log)

    sent_log.append_sent(
        live_session_id=48,
        title="早场",
        checkout_id="chk-48",
        sent_at_ms=1000,
        discarded=False,
        payload={
            "archive_lines": [{"text": "行"}],
            "archive_records": [],
            "promises": [],
            "interactions": [],
            "social_facts": [],
        },
    )
    sent_log.append_sent(
        live_session_id=49,
        title="晚场",
        checkout_id="chk-49",
        sent_at_ms=2000,
        discarded=False,
        payload={
            "archive_lines": [],
            "archive_records": [{"record_type": "speech"}],
            "promises": [{"what": "承诺"}],
            "interactions": [],
            "social_facts": [{"text": "事实"}],
        },
    )
    received_log.append_signal(
        live_session_id=48,
        signal_id=9,
        kind="action",
        requester="憧憬少",
        content="看下封面",
        status="pending",
        reply_back=True,
        reply_note="",
        created_at_ms=1500,
        received_at_ms=1600,
    )
    received_log.append_checkout_brief(
        live_session_id=48,
        title="早场",
        stable_brief="简报正文",
        live_context="",
        save_brief="",
        open_promises=[],
        topic_cards=[],
        person_count=0,
        received_at_ms=1200,
    )

    checkins = service.list_checkins()
    assert checkins["total"] == 2
    assert checkins["items"][0]["live_session_id"] == 49  # 最近签入在前
    assert checkins["items"][0]["promise_count"] == 1
    assert checkins["items"][1]["archive_line_count"] == 1

    detail = service.get_checkin(48)
    assert detail is not None and detail["title"] == "早场"
    assert detail["payload"]["archive_lines"] == [{"text": "行"}]
    assert service.get_checkin(999) is None

    received = service.list_received()
    assert received["total"] == 2
    only_signals = service.list_received(kind="signal")
    assert only_signals["total"] == 1 and only_signals["items"][0]["content"] == "看下封面"
    brief_page = service.list_received(kind="checkout_brief")
    assert brief_page["items"][0]["stable_brief"] == "简报正文"


async def test_l0_record_count_survives_missing_tables(tmp_path: Path) -> None:
    """L0 四表缺任意几张时计数按剩余表给出，不因缺表抛错。"""
    db_file = tmp_path / "amaidesu.db"
    conn = sqlite3.connect(db_file)
    try:
        # 只建 live_sessions 与 archive_lines，其余三张 L0 表缺席
        conn.execute(
            "CREATE TABLE live_sessions (id INTEGER PRIMARY KEY, title TEXT, platform TEXT, "
            "started_at_ms INTEGER, ended_at_ms INTEGER)"
        )
        conn.execute(
            "CREATE TABLE archive_lines (id INTEGER PRIMARY KEY, live_session_id INTEGER, "
            "text TEXT, quote TEXT, save_id TEXT)"
        )
        conn.execute("INSERT INTO live_sessions VALUES (7, '缺表场', 'bilibili', 1, 2)")
        conn.executemany(
            "INSERT INTO archive_lines (live_session_id, text, quote, save_id) VALUES (7, ?, ?, 's1')",
            [("行一", "原话一"), ("行二", "原话二")],
        )
        conn.commit()
    finally:
        conn.close()

    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps({"state_version": 2, "completed_archive_sessions": [7]}),
        encoding="utf-8",
    )
    reader = SyncedContentReader(db_path=db_file, state_path=state_file)
    l0 = reader.list_l0_sessions()
    assert l0["items"][0]["record_count"] == 2


async def test_l0_record_count_matches_rendered_detail_not_raw_table_rows(tmp_path: Path) -> None:
    """live_chat 混入观众弹幕、simulated 行与超短台词：计数按渲染规则取，不等于裸表行数。"""
    db_file = tmp_path / "amaidesu.db"
    state_file = tmp_path / "maigo_backfill_state.json"
    t = 1_795_000_000_000
    db = SQLiteDatabase(db_file)
    await db.initialize()
    try:
        sid = await db.sessions.insert_live_session(
            stream_id="live-5", platform="bilibili", kind=SESSION_KIND_LIVE, started_at_ms=t, title="计数场"
        )
        chat_id = await db.chat.insert_live_chat(
            live_session_id=sid,
            timestamp_ms=t + 50,
            sender_role="assistant",
            content="这句主播原话足够长所以要计入明细",
            message_type="speech",
        )
        await db.archive.insert_line(
            live_session_id=sid,
            text="一条档案行",
            quote="原话",
            evidence_chat_id=chat_id,
            game="minecraft",
            save_id="s1",
        )
        # 观众弹幕（sender_role 非 assistant）不进明细
        for idx in range(3):
            await db.chat.insert_live_chat(
                live_session_id=sid,
                timestamp_ms=t + 100 + idx,
                sender_role="viewer",
                content=f"观众弹幕{idx}，再长也不进明细",
                message_type="chat",
            )
        # simulated 行与超短的 assistant 台词不进明细
        sim_id = await db.chat.insert_live_chat(
            live_session_id=sid,
            timestamp_ms=t + 200,
            sender_role="assistant",
            content="模拟消息同样足够长但被标记为 simulated",
            message_type="speech",
        )
        await db.execute("UPDATE live_chat SET simulated=1 WHERE id=?", (sim_id,))
        await db.chat.insert_live_chat(
            live_session_id=sid, timestamp_ms=t + 300, sender_role="assistant", content="太短", message_type="speech"
        )
    finally:
        await db.close()

    state_file.write_text(
        json.dumps({"state_version": 2, "completed_archive_sessions": [sid]}),
        encoding="utf-8",
    )
    reader = SyncedContentReader(db_path=db_file, state_path=state_file)
    l0 = reader.list_l0_sessions()
    # 裸表行数是 6（1 档案 + 5 聊天），渲染数只有档案行 1 + 合格台词 1
    assert l0["items"][0]["record_count"] == 2
    assert l0["items"][0]["record_count"] == reader.list_l0_records(sid)["total"]


def test_key_construction_parse_roundtrip() -> None:
    """断点键往返：构造→解析还原各字段；creature_key 含冒号时中段整段合并仍可还原。"""
    # L1 幂等键
    assert l1_archive_key(7) == "backfill-amaidesu-archive-7"
    assert l1_commitment_key(12) == "backfill-amaidesu-commitment-12"
    assert l1_summary_key(33) == "backfill-amaidesu-summary-33"
    assert parse_l1_key_id(l1_archive_key(7), L1_ARCHIVE_KEY_PREFIX) == 7
    assert parse_l1_key_id(l1_commitment_key(12), L1_COMMITMENT_KEY_PREFIX) == 12
    assert parse_l1_key_id(l1_summary_key(33), L1_SUMMARY_KEY_PREFIX) == 33
    # 前缀不匹配或尾段非纯数字时解析为 None
    assert parse_l1_key_id("backfill-amaidesu-archive-", L1_ARCHIVE_KEY_PREFIX) is None
    assert parse_l1_key_id(l1_archive_key(7), L1_COMMITMENT_KEY_PREFIX) is None
    assert parse_l1_key_id("checkin-speech-1-2", L1_ARCHIVE_KEY_PREFIX) is None

    # 世界记录断点键
    wkey = workdoc_world_key("minecraft", "save-1", 1_700_000_000_000)
    assert wkey == "workdoc:minecraft:save-1:1700000000000"
    parts = parse_world_key(wkey)
    assert parts == WorldKeyParts("workdoc", "minecraft", "save-1", "", 1_700_000_000_000)

    ckey = creature_world_key("minecraft", "world-overworld", "uuid:abc:123", 1_700_000_000_001)
    assert ckey == "creature:minecraft:world-overworld:uuid:abc:123:1700000000001"
    cparts = parse_world_key(ckey)
    assert cparts == WorldKeyParts("creature", "minecraft", "world-overworld", "uuid:abc:123", 1_700_000_000_001)

    # 格式不符（缺段 / 末段非数字 / 未知 kind / creature 段数不足）返回 None
    assert parse_world_key("workdoc:minecraft") is None
    assert parse_world_key("workdoc:minecraft:save-1:not-a-number") is None
    assert parse_world_key("other:minecraft:save-1:123") is None
    assert parse_world_key("creature:minecraft:world:1700000000000") is None
