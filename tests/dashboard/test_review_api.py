"""Review API：场次复盘聚合端点与数据包导出（聚合口径用构造数据断言）。"""

from __future__ import annotations

import io
import json
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncGenerator, Dict

import httpx
import pytest

from datetime import datetime

from src.modules.dashboard.services.session_events import SessionEventReader
from src.modules.dashboard.services.session_review import (
    SessionReviewAggregator,
    _to_brief,
    longest_silence,
    longest_silence_ms,
    percentile,
)
from src.modules.storage.database import SQLiteDatabase
from tests.modules.storage.viewer_seed import seed_viewer

from tests.dashboard.fakes import database_stub

BASE = 1_700_000_000_000


# ---------------------------------------------------------------------- #
# 纯函数口径                                                              #
# ---------------------------------------------------------------------- #


def test_percentile_interpolates() -> None:
    assert percentile([], 0.9) is None
    assert percentile([5.0], 0.5) == 5.0
    # 线性插值：p50 与 p90 落在相邻样本之间
    assert percentile([10.0, 20.0, 30.0, 40.0], 0.5) == 25.0
    assert percentile([10.0, 20.0, 30.0, 40.0], 0.9) == 37.0


def test_longest_silence_counts_boundaries() -> None:
    # 首尾边界计入：0s 开播 → 60s 首发 → 90s 末次 → 150s 收播，最长 60s
    assert longest_silence_ms([60_000, 90_000], 0, 150_000) == 60_000
    # 零发言：整场即沉默
    assert longest_silence_ms([], 1_000, 61_000) == 60_000


def test_longest_silence_start_marks_gap_left_edge() -> None:
    # 90s→600s 是最长区间，沉默起点 = 90s（上一条发言时刻）
    gap, start = longest_silence([60_000, 90_000], 0, 600_000)
    assert (gap, start) == (510_000, 90_000)
    # 零发言：起点 = 开播时刻
    assert longest_silence([], 1_000, 61_000) == (60_000, 1_000)


def test_cny_total_skips_free_and_unknown_currency() -> None:
    from src.modules.dashboard.services.session_review import cny_total

    # 空币种按 B 站金瓜子兜底：1000 瓜子 = 1 元
    assert cny_total({"": 1000, "bilibili_gold_coin": 2000}) == 3.0
    # 银瓜子（免费）与未知币种不计入；全部不可折算 → None
    assert cny_total({"bilibili_silver_coin": 500, "unknown_coin": 7}) is None
    assert cny_total({}) is None


def _ongoing_row(pk: int, started: int) -> Dict[str, object]:
    return {
        "id": pk,
        "title": None,
        "source": "manual",
        "platform": "",
        "started_at_ms": started,
        "ended_at_ms": None,
        "heat": 0,
        "viewer_count": 0,
    }


def test_to_brief_ongoing_window_right_end_is_now() -> None:
    # 进行中场次（ended 缺失）以当前时刻为窗口右端：时长=now-started，不为零宽
    now_ms = BASE + 300_000
    brief = _to_brief(_ongoing_row(7, BASE), now_ms=now_ms)
    assert brief.ended_at_ms is None
    assert brief.duration_ms == 300_000
    # 已结束场次不受 now 影响
    ended_row = {**_ongoing_row(8, BASE), "ended_at_ms": BASE + 60_000}
    assert _to_brief(ended_row, now_ms=now_ms).duration_ms == 60_000


async def test_aggregator_ongoing_session_window_extends_to_now(store) -> None:
    # 开播时刻取 10 分钟前（真实 now 口径）：距 now 过远的开播会把速率稀释为 0
    started = int(time.time() * 1000) - 600_000
    pk = await store.sessions.insert_live_session(started_at_ms=started, title="进行中场")
    await _seed_chat(store, pk, started + 60_000, "assistant", "还在播", mtype="speak")

    agg = SessionReviewAggregator(chat_repo=store.chat)
    body = await agg.build((await store.sessions.get_live_session(live_session_id=pk)).model_dump())

    brief = body.session
    assert brief.ended_at_ms is None
    # 窗口右端=当前时刻：时长为正、window_end 晚于开播
    assert brief.duration_ms > 0
    assert body.window_end_ms > started
    # 速率口径随窗口生效：有发言即得正速率
    assert body.speech.rate_per_min is not None and body.speech.rate_per_min > 0


# ---------------------------------------------------------------------- #
# 聚合服务（真实仓储构造数据）                                            #
# ---------------------------------------------------------------------- #


async def _seed_session(store, started: int, ended: int) -> int:
    pk = await store.sessions.insert_live_session(started_at_ms=started, title="复盘场")
    await store.sessions.close_live_session(live_session_id=pk, ended_at_ms=ended)
    return pk


async def _seed_chat(
    store,
    pk: int,
    ts: int,
    role: str,
    content: str,
    mtype: str = "danmaku",
    *,
    sender_id: str | None = None,
    sender_name: str | None = None,
    platform: str = "",
) -> None:
    # 观众行先归到观众（与记录器一致），明细带上观众 ID
    viewer_id = None
    if role == "viewer" and sender_id:
        viewer_id = await seed_viewer(
            store.viewers, platform=platform, user_id=sender_id, user_name=sender_name or "", timestamp_ms=ts
        )
    await store.chat.insert_live_chat(
        live_session_id=pk,
        timestamp_ms=ts,
        sender_role=role,
        content=content,
        message_type=mtype,
        sender_id=sender_id,
        sender_name=sender_name,
        platform=platform,
        viewer_id=viewer_id,
    )


async def test_aggregator_counts_and_silence(store) -> None:
    pk = await _seed_session(store, BASE, BASE + 600_000)
    await _seed_chat(store, pk, BASE + 1_000, "viewer", "你好", mtype="danmaku")
    await _seed_chat(store, pk, BASE + 2_000, "viewer", "来了", mtype="enter")
    await _seed_chat(store, pk, BASE + 60_000, "assistant", "欢迎", mtype="speak")
    await _seed_chat(store, pk, BASE + 90_000, "assistant", "开玩", mtype="speak")
    await store.chat.insert_gift(
        live_session_id=pk, timestamp_ms=BASE + 5_000, user_id="u1", user_name="A",
        gift_name="小花", quantity=1, total_price=100,
    )  # fmt: skip
    await store.chat.insert_super_chat(
        live_session_id=pk, timestamp_ms=BASE + 6_000, user_id="u1", user_name="A",
        message="SC", total_price=1000,
    )  # fmt: skip
    await store.events.insert_game_event(
        live_session_id=pk, game="minecraft", event_type="died", message="摔死", timestamp_ms=BASE + 7_000
    )

    row = (await store.sessions.get_live_session(live_session_id=pk)).model_dump()
    agg = SessionReviewAggregator(chat_repo=store.chat, llm_repo=store.llm, event_repo=store.events)
    body = await agg.build(row)

    assert (body.chips.danmaku_count, body.chips.enter_count) == (1, 1)
    # 金额为付费折算人民币（空币种按金瓜子兜底：100 瓜子=0.1 元、1000 瓜子=1 元）
    assert (body.chips.gift_count, body.chips.gift_total_cny) == (1, pytest.approx(0.1))
    assert (body.chips.super_chat_count, body.chips.super_chat_total_cny) == (1, pytest.approx(1.0))
    assert body.speech.count == 2
    # 首发 60s、末次 90s、收播 600s → 最长沉默 510s，起点=末次发言
    assert body.speech.longest_silence_ms == 510_000
    assert body.speech.longest_silence_start_ms == BASE + 90_000
    assert body.game.by_type == {"died": 1}
    assert body.window_start_ms == BASE and body.window_end_ms == BASE + 600_000


async def test_aggregator_llm_window_and_input_token_series(store) -> None:
    pk = await _seed_session(store, BASE, BASE + 600_000)
    await store.llm.insert_llm_request(
        request_id="r1", timestamp_ms=BASE + 1_000, profile_name="planner",
        prompt_tokens=1_000, completion_tokens=100, total_tokens=1_100,
        cache_hit_tokens=900, cache_miss_tokens=100, cost=0.5, latency_ms=20_000, success=True,
    )  # fmt: skip
    await store.llm.insert_llm_request(
        request_id="r2", timestamp_ms=BASE + 2_000, profile_name="minecraft",
        prompt_tokens=2_000, completion_tokens=10, total_tokens=2_010,
        cache_hit_tokens=0, cache_miss_tokens=2_010, cost=0.0, latency_ms=5_000, success=False,
    )  # fmt: skip
    # 场外请求不进窗口
    await store.llm.insert_llm_request(
        request_id="r3", timestamp_ms=BASE + 700_000, profile_name="planner", prompt_tokens=99
    )
    await store.llm.insert_llm_request(
        request_id="r4", timestamp_ms=BASE + 3_600_000 + 1_000, profile_name="planner", prompt_tokens=3_000
    )

    agg = SessionReviewAggregator(
        chat_repo=store.chat,
        llm_repo=store.llm,
        slow_thresholds={"planner": 15_000, "minecraft": 15_000},
    )
    body = await agg.build((await store.sessions.get_live_session(live_session_id=pk)).model_dump())

    assert body.llm.overall.calls == 2  # 场外 r3/r4 被窗口排除
    assert body.llm.overall.failed_calls == 1
    assert body.llm.overall.cost == pytest.approx(0.5)
    assert body.llm.overall.cache_hit_rate == pytest.approx(900 / 3010)
    assert body.llm.overall.slow_calls == 1  # r1 20s > 15s 阈值
    # 阈值表原样透出（前端慢调用深链换算统一耗时下限用）
    assert body.llm.slow_thresholds == {"planner": 15_000, "minecraft": 15_000}
    # 缺省兜底阈值随响应下发（前端不本地写死）
    assert body.default_slow_threshold_ms == 15_000

    by_profile = {row.profile_name: row for row in body.llm.by_profile}
    assert by_profile["minecraft"].calls == 1 and by_profile["minecraft"].failed_calls == 1
    assert by_profile["planner"].slow_calls == 1

    series = {s.profile_name: s for s in body.input_token_series}
    planner_pts = [(p.timestamp_ms, p.prompt_tokens, p.session_id) for p in series["planner"].points]
    assert planner_pts == [(BASE + 1_000, 1_000, pk)]
    assert [p.prompt_tokens for p in series["minecraft"].points] == [2_000]


async def test_aggregator_default_slow_threshold_configurable(store) -> None:
    """缺省兜底阈值改动时，响应下发实际生效值（未配置 profile 阈值表为空）。"""
    pk = await _seed_session(store, BASE, BASE + 600_000)
    agg = SessionReviewAggregator(chat_repo=store.chat, llm_repo=store.llm, slow_thresholds={})
    agg.default_slow_threshold_ms = 9_000
    body = await agg.build((await store.sessions.get_live_session(live_session_id=pk)).model_dump())
    assert body.llm.slow_thresholds == {}
    assert body.default_slow_threshold_ms == 9_000


def _decision_line(pk: int, seq: int, ts: int, data: Dict[str, Any]) -> str:
    return _event_line(pk, seq, ts, "planner.decision", data)


def _event_line(pk: int, seq: int, ts: int, event_type: str, data: Dict[str, Any]) -> str:
    payload = {
        "id": f"evt-{seq}",
        "type": event_type,
        "level": "info",
        "source": "test",
        "summary": f"事件{seq}",
        "data": {"live_session_id": pk, **data},
        "timestamp_ms": ts,
    }
    return json.dumps(payload, ensure_ascii=False)


async def test_aggregator_decisions_from_events_jsonl(store, tmp_path: Path) -> None:
    pk = await _seed_session(store, BASE, BASE + 600_000)
    events_dir = tmp_path / "logs" / "events"
    day = events_dir / datetime.fromtimestamp(BASE / 1000).strftime("%Y-%m-%d")
    day.mkdir(parents=True)
    lines = [
        _decision_line(pk, 1, BASE + 40_000, {"trigger_reason": "rundown", "speech": "你好", "round_id": "rnd_1"}),
        _decision_line(pk, 2, BASE + 70_000, {"trigger_reason": "game", "speech": "打怪", "round_id": "rnd_2"}),
        _decision_line(pk, 3, BASE + 80_000, {"trigger_reason": "game", "silent_reason": "low_confidence"}),
        _decision_line(pk, 4, BASE + 90_000, {"trigger_reason": "game", "error": "planner_failed"}),
        # 时延样本：verdict（表达生成之前）与 speech 按 round_id 配对取差
        _event_line(pk, 5, BASE + 30_000, "planner.verdict", {"round_id": "rnd_1"}),
        _event_line(pk, 6, BASE + 35_000, "streamer.speech", {"round_id": "rnd_1"}),
        _event_line(pk, 7, BASE + 60_000, "planner.verdict", {"round_id": "rnd_2"}),
        _event_line(pk, 8, BASE + 83_000, "streamer.speech", {"round_id": "rnd_2"}),
        # 有 speech 无 verdict 的轮次（关联缺失）不进样本
        _event_line(pk, 9, BASE + 95_000, "streamer.speech", {"round_id": "rnd_9"}),
        # 场外决策不进窗口
        _decision_line(999, 10, BASE + 10_000, {"trigger_reason": "rundown"}),
    ]
    (day / "00.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    reader_dep = SimpleNamespace(base_dir=tmp_path / "logs")
    reader = SessionEventReader(event_history=None, events_dir=reader_dep.base_dir / "events")
    agg = SessionReviewAggregator(event_reader=reader)
    body = await agg.build((await store.sessions.get_live_session(live_session_id=pk)).model_dump())

    assert body.decisions.total == 4
    assert body.decisions.distribution == {"game": 3, "rundown": 1}
    assert body.decisions.silent_count == 1
    assert body.decisions.failed_count == 1
    # 配对样本 5s/23s → p50=14s、p90=21.2s、max=23s（线性插值口径）
    assert body.decisions.latency.sample_count == 2
    assert body.decisions.latency.p50_ms == 14_000
    assert body.decisions.latency.p90_ms == 21_200
    assert body.decisions.latency.max_ms == 23_000
    # 最慢一轮（rnd_2）的开口时刻，供复盘页锚定跳转
    assert body.decisions.latency.max_at_ms == BASE + 83_000
    assert body.degraded is False


# ---------------------------------------------------------------------- #
# 单场语义分节（观众构成 / 游戏明细）                                     #
# ---------------------------------------------------------------------- #


async def test_aggregator_viewer_cohorts(store) -> None:
    old = await _seed_session(store, BASE - 600_000, BASE - 300_000)
    pk = await _seed_session(store, BASE, BASE + 600_000)
    # 老观众：历史首条发言在上一场，本场再来 → 回头
    await _seed_chat(
        store, old, BASE - 500_000, "viewer", "上场的", sender_id="u_old", sender_name="老张", platform="bilibili"
    )
    await _seed_chat(
        store, pk, BASE + 1_000, "viewer", "又来了", sender_id="u_old", sender_name="老张", platform="bilibili"
    )
    # 新观众：历史首条发言就在本场
    await _seed_chat(
        store, pk, BASE + 2_000, "viewer", "第一次来", sender_id="u_new", sender_name="小李", platform="bilibili"
    )
    # 顶条观众：多发言者排前
    for i in range(3):
        await _seed_chat(
            store, pk, BASE + 10_000 + i, "viewer", f"话痨{i}",
            sender_id="u_chatty", sender_name="话痨王", platform="bilibili",
        )  # fmt: skip

    row = (await store.sessions.get_live_session(live_session_id=pk)).model_dump()
    agg = SessionReviewAggregator(chat_repo=store.chat)
    body = await agg.build(row)
    assert body.viewers is not None
    assert body.viewers.active_total == 3
    assert (body.viewers.new_viewers, body.viewers.returning_viewers) == (2, 1)
    assert body.viewers.top_speakers[0].message_count == 3
    assert body.viewers.top_speakers[0].user_name == "话痨王"


async def test_aggregator_game_items(store) -> None:
    pk = await _seed_session(store, BASE, BASE + 600_000)
    await store.events.insert_game_event(
        live_session_id=pk, game="minecraft", event_type="died", message="摔死", timestamp_ms=BASE + 7_000
    )
    await store.events.insert_game_event(
        live_session_id=pk, game="minecraft", event_type="milestone", message="拿到钻石", timestamp_ms=BASE + 8_000
    )

    row = (await store.sessions.get_live_session(live_session_id=pk)).model_dump()
    agg = SessionReviewAggregator(event_repo=store.events)
    body = await agg.build(row)
    assert body.game.total == 2
    assert [i.event_type for i in body.game.items] == ["died", "milestone"]  # 时间正序
    assert body.game.truncated is False


# ---------------------------------------------------------------------- #
# P2 新增分节（任务账目 / TTS / 游戏扩口径 / 空窗段 / 工具 / 对照）        #
# ---------------------------------------------------------------------- #


async def test_aggregator_tasks_terminal_account(store, tmp_path: Path) -> None:
    """task.changed 终态事件 → 成功/失败/取消/超时/未交付账目 + 失败原因归组。

    部分达成不是独立状态：执行侧把 result_status=partial 写进终态快照，另计数。
    """
    pk = await _seed_session(store, BASE, BASE + 600_000)
    day = tmp_path / "logs" / "events" / datetime.fromtimestamp(BASE / 1000).strftime("%Y-%m-%d")
    day.mkdir(parents=True)
    lines = [
        _event_line(pk, 1, BASE + 10_000, "task.changed", {"task_id": "t1", "status": "running", "summary": "跑"}),
        # 进行中不进账目
        _event_line(pk, 2, BASE + 20_000, "task.changed", {"task_id": "t1", "status": "succeeded", "summary": "成了"}),
        _event_line(
            pk,
            3,
            BASE + 30_000,
            "task.changed",
            {
                "task_id": "t2",
                "status": "failed",
                "summary": "挖到了一半没挖完",
                "snapshot": {"result_status": "partial"},
            },
        ),  # fmt: skip
        _event_line(
            pk,
            4,
            BASE + 40_000,
            "task.changed",
            {"task_id": "t3", "status": "failed", "summary": "", "snapshot": {"reason": "方块被占"}},
        ),  # fmt: skip
        _event_line(pk, 5, BASE + 50_000, "task.changed", {"task_id": "t4", "status": "cancelled", "summary": "撤了"}),
        _event_line(pk, 6, BASE + 60_000, "task.changed", {"task_id": "t5", "status": "timeout", "summary": "超时"}),
        _event_line(
            pk, 7, BASE + 70_000, "task.changed", {"task_id": "t6", "status": "undelivered", "summary": "自停"}
        ),
        # 别人的场不进本场账目
        _event_line(999, 8, BASE + 10_000, "task.changed", {"task_id": "x", "status": "failed", "summary": "别场"}),
    ]
    (day / "00.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    reader = SessionEventReader(event_history=None, events_dir=tmp_path / "logs" / "events")
    agg = SessionReviewAggregator(event_reader=reader)
    body = await agg.build((await store.sessions.get_live_session(live_session_id=pk)).model_dump())

    tasks = body.tasks
    assert tasks.total == 6
    assert (tasks.succeeded_count, tasks.failed_count, tasks.cancelled_count) == (1, 2, 1)
    assert (tasks.timeout_count, tasks.undelivered_count) == (1, 1)
    assert tasks.partial_count == 1
    assert tasks.status_counts == {"succeeded": 1, "failed": 2, "cancelled": 1, "timeout": 1, "undelivered": 1}
    # 失败原因：快照 reason 优先，缺了退回摘要，再没有归"未知"
    assert tasks.failure_reasons == {"方块被占": 1, "挖到了一半没挖完": 1, "超时": 1, "自停": 1}


async def test_aggregator_tts_health_and_speak_latency(store, tmp_path: Path) -> None:
    """tts.utterance.* 计数 + 发言→出声时延（speech 与 started 按 utterance_id 配对）。"""
    pk = await _seed_session(store, BASE, BASE + 600_000)
    day = tmp_path / "logs" / "events" / datetime.fromtimestamp(BASE / 1000).strftime("%Y-%m-%d")
    day.mkdir(parents=True)
    lines = [
        _event_line(pk, 1, BASE + 30_000, "streamer.speech", {"utterance_id": "utt_1", "round_id": "r1"}),
        _event_line(pk, 2, BASE + 35_000, "streamer.speech", {"utterance_id": "utt_2", "round_id": "r2"}),
        _event_line(pk, 3, BASE + 38_000, "tts.utterance.started", {"utterance_id": "utt_1", "speech_text": "一"}),
        _event_line(pk, 4, BASE + 58_000, "tts.utterance.started", {"utterance_id": "utt_2", "speech_text": "二"}),
        _event_line(pk, 5, BASE + 70_000, "tts.utterance.started", {"utterance_id": "utt_3", "speech_text": "三"}),
        _event_line(pk, 6, BASE + 71_000, "tts.utterance.failed", {"utterance_id": "utt_3", "error_message": "爆"}),
        _event_line(pk, 7, BASE + 80_000, "tts.utterance.dropped", {"utterance_id": "utt_2", "reason": "expired"}),
        # 关联不上的开声（无 speech 记录）不进时延样本
        _event_line(pk, 8, BASE + 90_000, "tts.utterance.started", {"utterance_id": "utt_9", "speech_text": "孤"}),
    ]
    (day / "00.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    reader = SessionEventReader(event_history=None, events_dir=tmp_path / "logs" / "events")
    agg = SessionReviewAggregator(event_reader=reader)
    body = await agg.build((await store.sessions.get_live_session(live_session_id=pk)).model_dump())

    assert body.tts.utterance_count == 4  # utt_1/2/3/9（按 utterance_id 去重）
    assert (body.tts.failed_count, body.tts.dropped_count) == (1, 1)
    # 时延样本 8s（utt_1）/23s（utt_2）：p50=15.5s、p90=21.5s、max=23s；utt_9 无配对不进样本
    assert body.tts.speak_latency.sample_count == 2
    assert body.tts.speak_latency.p50_ms == 15_500
    assert body.tts.speak_latency.p90_ms == 21_500
    assert body.tts.speak_latency.max_ms == 23_000


async def test_aggregator_game_body_event_counts(store, tmp_path: Path) -> None:
    """阵亡/跨维度计数取诊断流身体事件（game.body.* 不落 game_events 表）。"""
    pk = await _seed_session(store, BASE, BASE + 600_000)
    await store.events.insert_game_event(
        live_session_id=pk, game="minecraft", event_type="milestone", message="拿到钻石", timestamp_ms=BASE + 8_000
    )
    day = tmp_path / "logs" / "events" / datetime.fromtimestamp(BASE / 1000).strftime("%Y-%m-%d")
    day.mkdir(parents=True)
    lines = [
        _event_line(pk, 1, BASE + 10_000, "game.body.died", {"cause": "fall"}),
        _event_line(pk, 2, BASE + 20_000, "game.body.died", {"cause": "lava"}),
        _event_line(pk, 3, BASE + 30_000, "game.body.dimension_changed", {"from": "overworld", "to": "nether"}),
        # 别的场不进本场计数
        _event_line(999, 4, BASE + 10_000, "game.body.died", {"cause": "fall"}),
    ]
    (day / "00.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    reader = SessionEventReader(event_history=None, events_dir=tmp_path / "logs" / "events")
    agg = SessionReviewAggregator(event_reader=reader, event_repo=store.events)
    body = await agg.build((await store.sessions.get_live_session(live_session_id=pk)).model_dump())

    assert (body.game.died_count, body.game.dimension_changed_count) == (2, 1)
    assert body.game.by_type == {"milestone": 1}  # 身体事件不在 game_events 计数里


def test_speech_gaps_threshold_and_ordering() -> None:
    from src.modules.dashboard.services.session_review import speech_gaps

    gaps = speech_gaps([0, 10_000, 90_000, 200_000])
    assert [(g.start_ms, g.end_ms, g.duration_ms) for g in gaps] == [
        (10_000, 90_000, 80_000),
        (90_000, 200_000, 110_000),
    ]
    # 间隔恰为阈值不构成空窗（阈值是"超过 60s"）
    assert speech_gaps([0, 60_000]) == []
    assert speech_gaps([]) == []


async def test_aggregator_gaps_section(store) -> None:
    pk = await _seed_session(store, BASE, BASE + 600_000)
    await _seed_chat(store, pk, BASE + 1_000, "assistant", "一", mtype="speak")
    await _seed_chat(store, pk, BASE + 2_000, "assistant", "二", mtype="speak")
    await _seed_chat(store, pk, BASE + 90_000, "assistant", "三", mtype="speak")

    agg = SessionReviewAggregator(chat_repo=store.chat)
    body = await agg.build((await store.sessions.get_live_session(live_session_id=pk)).model_dump())

    assert body.gaps.threshold_ms == 60_000
    assert body.gaps.count == 1
    assert [(g.start_ms, g.end_ms) for g in body.gaps.segments] == [(BASE + 2_000, BASE + 90_000)]


async def test_aggregator_tools_section(store) -> None:
    """tool_calls 记录按侧（invoking_agent=minecraft 归游戏侧）与按工具聚合。"""
    from src.modules.storage.models.tool_calls import NewToolCall

    pk = await _seed_session(store, BASE, BASE + 600_000)
    rows = [
        NewToolCall(
            live_session_id=pk,
            tool_name="move_to",
            outcome="success",
            invoking_agent="minecraft",
            started_ms=BASE,
            ended_ms=BASE + 100,
            duration_ms=100,
        ),  # fmt: skip
        NewToolCall(
            live_session_id=pk,
            tool_name="move_to",
            outcome="error",
            invoking_agent="minecraft",
            started_ms=BASE,
            ended_ms=BASE + 300,
            duration_ms=300,
        ),  # fmt: skip
        NewToolCall(
            live_session_id=pk,
            tool_name="reply",
            outcome="success",
            invoking_agent="streamer",
            started_ms=BASE,
            ended_ms=BASE + 50,
            duration_ms=50,
        ),  # fmt: skip
        NewToolCall(
            live_session_id=pk,
            tool_name="hallucinate",
            outcome="unknown_tool",
            invoking_agent="streamer",
            started_ms=BASE,
            duration_ms=0,
        ),  # fmt: skip
    ]
    for row in rows:
        await store.tool_calls.insert(row)

    agg = SessionReviewAggregator(tool_repo=store.tool_calls)
    body = await agg.build((await store.sessions.get_live_session(live_session_id=pk)).model_dump())

    assert body.tools.total == 4
    by_side = {row.side: row for row in body.tools.by_side}
    assert by_side["game"].total == 2 and (by_side["game"].success_count, by_side["game"].error_count) == (1, 1)
    assert by_side["streamer"].unknown_tool_count == 1 and by_side["streamer"].rejected_count == 1
    assert body.tools.unknown_tool_names == ["hallucinate"]
    by_tool = {row.tool_name: row for row in body.tools.by_tool}
    assert by_tool["move_to"].total == 2
    # 平均时延 (100+300)/2=200，最慢 300
    assert by_tool["move_to"].avg_duration_ms == pytest.approx(200)
    assert by_tool["move_to"].slowest_duration_ms == 300


async def test_aggregator_compare_section_lightweight(store, tmp_path: Path) -> None:
    """对照分节：上一场 + 近 10 场头行指标，逐场轻量读取（事件流逐场计数）。"""
    old = await _seed_session(store, BASE - 1_200_000, BASE - 600_000)
    pk = await _seed_session(store, BASE, BASE + 600_000)
    # 两场各一场弹幕；LLM 请求按场次归属列分组
    await _seed_chat(store, old, BASE - 1_100_000, "viewer", "上场弹幕", mtype="danmaku")
    await _seed_chat(store, pk, BASE + 1_000, "viewer", "本场弹幕一", mtype="danmaku")
    await _seed_chat(store, pk, BASE + 2_000, "viewer", "本场弹幕二", mtype="danmaku")
    await store.llm.insert_llm_request(
        request_id="c1", timestamp_ms=BASE - 1_100_000, profile_name="planner", cost=1.0,
        cache_hit_tokens=0, cache_miss_tokens=0, live_session_id=old,
    )  # fmt: skip
    await store.llm.insert_llm_request(
        request_id="c2", timestamp_ms=BASE + 1_000, profile_name="planner", cost=2.0,
        cache_hit_tokens=800, cache_miss_tokens=200, live_session_id=pk,
    )  # fmt: skip

    # 上场一条决策事件（事件流逐场读）
    day = tmp_path / "logs" / "events" / datetime.fromtimestamp((BASE - 1_100_000) / 1000).strftime("%Y-%m-%d")
    day.mkdir(parents=True)
    (day / "00.jsonl").write_text(
        _event_line(old, 1, BASE - 1_100_000, "planner.decision", {"trigger_reason": "rundown"}) + "\n",
        encoding="utf-8",
    )
    reader = SessionEventReader(event_history=None, events_dir=tmp_path / "logs" / "events")

    agg = SessionReviewAggregator(
        chat_repo=store.chat, llm_repo=store.llm, event_repo=store.events, event_reader=reader
    )
    current_row = (await store.sessions.get_live_session(live_session_id=pk)).model_dump()
    compare_rows = [{"id": old, "started_at_ms": BASE - 1_200_000, "ended_at_ms": BASE - 600_000}]
    body = await agg.build(current_row, compare_rows=compare_rows)

    compare = body.compare
    assert compare is not None
    assert compare.previous is not None and compare.previous.live_session_id == old
    # 上一场指标：1 弹幕 0 发言 1 决策 1 元
    assert (compare.previous.danmaku_count, compare.previous.speech_count) == (1, 0)
    assert compare.previous.decision_count == 1
    assert compare.previous.llm_cost == pytest.approx(1.0)
    # 分布含当前场（排首位）：2 弹幕、缓存命中 0.8
    assert [item.live_session_id for item in compare.distribution] == [pk, old]
    assert compare.distribution[0].danmaku_count == 2
    assert compare.distribution[0].cache_hit_rate == pytest.approx(0.8)
    assert compare.distribution[0].llm_cost == pytest.approx(2.0)

    # 不给对照样本行时不产出对照分节
    bare = await agg.build(current_row)
    assert bare.compare is None


# ---------------------------------------------------------------------- #
# 端点                                                                    #
# ---------------------------------------------------------------------- #


@pytest.fixture
async def review_client(api, event_bus, store, tmp_path: Path) -> AsyncGenerator[httpx.AsyncClient, None]:
    from src.modules.session import LiveSessionManager

    manager = LiveSessionManager(store.sessions, store.chat, event_bus)
    await manager.start()
    try:
        client = await api(
            session_manager=manager,
            database=database_stub(
                sessions=store.sessions,
                chat=store.chat,
                llm=store.llm,
                events=store.events,
                tool_calls=store.tool_calls,
                db_path=store.db_path,
            ),  # fmt: skip
            diagnostics_writer=SimpleNamespace(base_dir=tmp_path / "logs"),
        )
        client.tmp_path = tmp_path  # type: ignore[attr-defined]
        yield client
    finally:
        if manager.active_pk is not None:
            await manager.close_session()


async def test_review_endpoint_default_latest_ended(review_client, store) -> None:
    await _seed_session(store, BASE, BASE + 60_000)
    latest = await _seed_session(store, BASE + 100_000, BASE + 200_000)

    body = (await review_client.get("/api/v1/review")).json()
    assert body["session"]["live_session_id"] == latest

    picked = (await review_client.get("/api/v1/review", params={"session_id": str(latest)})).json()
    assert picked["window_start_ms"] == BASE + 100_000

    assert (await review_client.get("/api/v1/review", params={"session_id": "99999"})).status_code == 404
    assert (await review_client.get("/api/v1/review", params={"session_id": "abc"})).status_code == 400


async def test_review_endpoint_rejects_multi_and_ongoing_contract(review_client, store) -> None:
    """单场契约：逗号多场 id 一律 400，不保留合并视图兼容。"""
    a = await _seed_session(store, BASE, BASE + 60_000)
    b = await _seed_session(store, BASE + 600_000, BASE + 660_000)

    resp = await review_client.get("/api/v1/review", params={"session_id": f"{a},{b}"})
    assert resp.status_code == 400
    assert "单场" in resp.json()["detail"]


async def test_review_endpoint_attaches_compare(review_client, store) -> None:
    """端点自动附对照：上一场头行指标 + 近场分布（当前场排首位）。"""
    old = await _seed_session(store, BASE, BASE + 60_000)
    latest = await _seed_session(store, BASE + 600_000, BASE + 660_000)
    await _seed_chat(store, old, BASE + 1_000, "viewer", "上场弹幕")
    await _seed_chat(store, latest, BASE + 601_000, "viewer", "本场弹幕")

    body = (await review_client.get("/api/v1/review", params={"session_id": str(latest)})).json()
    compare = body["compare"]
    assert compare["previous"]["live_session_id"] == old
    assert compare["previous"]["danmaku_count"] == 1
    assert [item["live_session_id"] for item in compare["distribution"]] == [latest, old]


async def test_export_zip_contains_db_manifest_logs(review_client, store, tmp_path: Path) -> None:
    pk = await _seed_session(store, BASE, BASE + 60_000)
    await _seed_chat(store, pk, BASE + 1_000, "viewer", "打包我")

    # 造一天日志素材：events 目录由 client 的 diagnostics_writer.base_dir 指向 tmp
    events_dir = tmp_path / "logs" / "events" / datetime.fromtimestamp(BASE / 1000).strftime("%Y-%m-%d")
    events_dir.mkdir(parents=True)
    (events_dir / "00.jsonl").write_text('{"type": "game.report"}\n', encoding="utf-8")

    resp = await review_client.get("/api/v1/review/export", params={"session_id": str(pk)})
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"

    zf = zipfile.ZipFile(io.BytesIO(resp.content))
    names = zf.namelist()
    assert "manifest.json" in names
    assert any(n.startswith("db/") and n.endswith(".db") for n in names)
    assert any(n.startswith("logs/events/") and n.endswith("00.jsonl") for n in names)

    manifest = json.loads(zf.read("manifest.json"))
    assert manifest["session"]["live_session_id"] == pk
    assert manifest["window_start_ms"] == BASE and manifest["window_end_ms"] == BASE + 60_000
    assert manifest["notice"] == "包里含观众身份，仅限开发组使用，用完删除"
    assert any(f["path"].startswith("logs/events/") for f in manifest["files"])


async def test_export_includes_only_selected_feedback_snapshots(
    review_client: httpx.AsyncClient, store: SQLiteDatabase, tmp_path: Path
) -> None:
    """同日多场只带选中场次的截图，过期缺图时其余证据照常导出。"""
    selected = await _seed_session(store, BASE, BASE + 60_000)
    other = await _seed_session(store, BASE + 90_000, BASE + 120_000)
    day = datetime.fromtimestamp(BASE / 1000).strftime("%Y-%m-%d")
    root = tmp_path / "logs" / "problem_feedback" / day
    root.mkdir(parents=True)
    for session_id, offset in [(selected, 0), (other, 90_000), (selected, 1_000)]:
        record_id = await store.game_problem_feedback.create_feedback(
            game="minecraft",
            source="minecraft",
            kind="blocked",
            intent="操作",
            observed="受阻",
            live_session_id=session_id,
            created_at_ms=BASE + offset,
            evidence=[{"type": "snapshot"}],
        )
        if offset != 1_000:
            (root / f"{record_id}.jpg").write_bytes(b"photo")
        if offset == 0:
            expected = f"logs/problem_feedback/{day}/{record_id}.jpg"

    resp = await review_client.get("/api/v1/review/export", params={"session_id": str(selected)})
    assert resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        assert [name for name in zf.namelist() if name.endswith(".jpg")] == [expected]
        assert zf.read(expected) == b"photo"
        assert {"path": expected, "size_bytes": 5} in json.loads(zf.read("manifest.json"))["files"]


async def test_export_single_session_llm_requests_logs(review_client, store, tmp_path: Path) -> None:
    await _seed_session(store, BASE, BASE + 60_000)
    llm_dir = tmp_path / "logs" / "llm_requests" / datetime.fromtimestamp(BASE / 1000).strftime("%Y-%m-%d")
    llm_dir.mkdir(parents=True)
    (llm_dir / "00.jsonl").write_text('{"request_id": "r1"}\n', encoding="utf-8")

    resp = await review_client.get("/api/v1/review/export")
    assert resp.status_code == 200
    zf = zipfile.ZipFile(io.BytesIO(resp.content))
    assert any(n.startswith("logs/llm_requests/") for n in zf.namelist())


async def test_review_report_file_single_session_with_report(review_client, store, tmp_path: Path) -> None:
    """单场且报告存在：report_file 填文件名，files 端点可取回页面。"""
    pk = await _seed_session(store, BASE, BASE + 60_000)
    reviews_dir = tmp_path / "logs" / "reviews"
    reviews_dir.mkdir(parents=True)
    (reviews_dir / f"session-{pk}-2026-10-26.html").write_text("<html>报告</html>", encoding="utf-8")
    (reviews_dir / "report.css").write_text(":root{}", encoding="utf-8")

    body = (await review_client.get("/api/v1/review", params={"session_id": str(pk)})).json()
    assert body["report_file"] == f"session-{pk}-2026-10-26.html"

    page = await review_client.get(f"/api/v1/review/files/session-{pk}-2026-10-26.html")
    assert page.status_code == 200
    assert "报告" in page.text
    # 相对引用（report.css / report.js）从同一 URL 目录解析：同端点可取
    css = await review_client.get("/api/v1/review/files/report.css")
    assert css.status_code == 200


async def test_review_report_file_none_when_missing(review_client, store, tmp_path: Path) -> None:
    """报告未生成 → None。"""
    b = await _seed_session(store, BASE + 600_000, BASE + 660_000)
    reviews_dir = tmp_path / "logs" / "reviews"
    reviews_dir.mkdir(parents=True)

    no_report = (await review_client.get("/api/v1/review", params={"session_id": str(b)})).json()
    assert no_report["report_file"] is None


async def test_review_report_files_endpoint_rejects_unsafe_names(review_client) -> None:
    """files 端点：非白名单文件名 / 越权路径 / 缺失文件一律 404，不泄漏目录信息。"""
    for bad in ("..%2F..%2Fsecret.html", "session-1.html%00.css", "notes.txt", "no-such-file.html"):
        resp = await review_client.get(f"/api/v1/review/files/{bad}")
        assert resp.status_code == 404


# ---------------------------------------------------------------------- #
# 逐句台词与删除单句                                                       #
# ---------------------------------------------------------------------- #


async def _seed_speech(
    store,
    pk: int,
    ts: int,
    content: str,
    *,
    memory_refs: str | None = None,
    dropped_at_ms: int | None = None,
) -> int:
    return await store.chat.insert_live_chat(
        live_session_id=pk,
        timestamp_ms=ts,
        sender_role="assistant",
        content=content,
        message_type="speak",
        memory_refs=memory_refs,
        dropped_at_ms=dropped_at_ms,
    )


async def test_speech_endpoint_lists_utterances(review_client, store) -> None:
    """按时间正序返回逐句台词，带未送达标记与解析后的记忆引用编号。"""
    pk = await _seed_session(store, BASE, BASE + 600_000)
    first = await _seed_speech(store, pk, BASE + 1_000, "第一句", memory_refs='["约#7", "档#41", 5, "别的"]')
    dropped = await _seed_speech(store, pk, BASE + 2_000, "没送到", dropped_at_ms=BASE + 2_100)
    plain = await _seed_speech(store, pk, BASE + 3_000, "普通一句", memory_refs="不是 JSON")

    resp = await review_client.get("/api/v1/review/speech", params={"session_id": pk})
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert [item["chat_id"] for item in items] == [first, dropped, plain]
    assert items[0]["memory_refs"] == ["约#7", "档#41"], "按主播写进去的写法解析，认不出的条目不给"
    assert items[1]["dropped"] is True
    assert items[2]["memory_refs"] == [] and items[2]["dropped"] is False


async def test_speech_endpoint_requires_chat_repo(api) -> None:
    """未装配对话仓储时 503（极简启动形态）。"""
    client = await api()

    resp = await client.get("/api/v1/review/speech", params={"session_id": 1})

    assert resp.status_code == 503


async def test_cues_endpoint_lists_cards_with_titles_and_scores(api, store) -> None:
    """按推送先后列出本场记忆线索：条目写法、标题、来源、分数与用上时刻；条目删了标题留空。

    记录只存编号和分数：触发词、地点名按档案行眼下的字段现查；早先存进去的原词不往外给。
    """
    from src.modules.storage.models.memory import NewCueLogEntry

    pk = await _seed_session(store, BASE, BASE + 600_000)
    line = await store.archive.insert_line(
        live_session_id=pk,
        text="女仆取名团子",
        quote="就叫团子",
        evidence_chat_id=1,
        keywords=["团子", "女仆"],
        game="minecraft",
        place="北边农场",
    )
    gone = await store.archive.insert_line(live_session_id=pk, text="答应画头像", quote="画头像", evidence_chat_id=2)
    promise = await store.commitments.insert_commitment(what="给猫做个窝", quote="下次给猫做个窝")
    assert line and gone and promise is not None
    await store.memory_cue_log.insert_entries(
        entries=[
            NewCueLogEntry(
                live_session_id=pk,
                pushed_at_ms=BASE + 1_000,
                card_kind="rule",
                archive_line_id=line,
                sources=["danmaku"],
                detail={"keyword_index": [1], "how": ["exact"]},
            ),
            NewCueLogEntry(
                live_session_id=pk,
                pushed_at_ms=BASE + 2_000,
                card_kind="vector",
                commitment_id=promise,
                sources=["situation"],
                detail={"cosine": 0.71, "rank": 1, "fused": 0.03},
            ),
            NewCueLogEntry(live_session_id=pk, pushed_at_ms=BASE + 3_000, card_kind="joke", detail={"joke_index": 1}),
            NewCueLogEntry(live_session_id=pk, pushed_at_ms=BASE + 4_000, card_kind="rule", archive_line_id=gone),
            # 早先的记录：原词存在明细里
            NewCueLogEntry(
                live_session_id=pk,
                pushed_at_ms=BASE + 5_000,
                card_kind="place",
                archive_line_id=line,
                sources=["place"],
                detail={"place": "阿杰家门口", "distance": 12},
            ),
            NewCueLogEntry(
                live_session_id=pk, pushed_at_ms=BASE + 6_000, card_kind="joke", detail={"joke": "阿杰的猫"}
            ),
            NewCueLogEntry(
                live_session_id=pk,
                pushed_at_ms=BASE + 7_000,
                card_kind="social_fact",
                sources=["player"],
                detail={"social_fact_id": 42, "fact_kind": "works"},
            ),
        ]
    )
    await store.memory_cue_log.mark_used(live_session_id=pk, archive_line_ids=[line], used_at_ms=BASE + 5_000)
    await store.archive.delete_line(line_id=gone)
    client = await api(
        database=database_stub(
            memory_cue_log=store.memory_cue_log, archive=store.archive, commitments=store.commitments
        ),
    )

    resp = await client.get("/api/v1/review/cues", params={"session_id": pk})

    assert resp.status_code == 200
    items = resp.json()["items"]
    assert [(item["label"], item["title"], item["card_kind"]) for item in items] == [
        (f"档#{line}", "女仆取名团子", "rule"),
        (f"约#{promise}", "给猫做个窝", "vector"),
        ("老梗第 2 条", "", "joke"),
        (f"档#{line}", "女仆取名团子", "place"),
        ("老梗", "", "joke"),
        ("社交事实#42", "", "social_fact"),
    ], "指向的档案行删掉后，那条记录跟着删"
    assert items[0]["used_at_ms"] == BASE + 5_000 and items[0]["sources"] == ["danmaku"]
    assert items[0]["detail"] == {"keyword_index": [1], "how": ["exact"], "keywords": ["女仆"]}
    # fused 是检索融合分（调参内部口径），不出运营者面
    assert items[1]["detail"] == {"cosine": 0.71, "rank": 1} and items[1]["used_at_ms"] is None
    assert items[3]["detail"] == {"distance": 12, "place": "北边农场"}, "地点名按档案行现查，记录里的原词不给"
    assert items[4]["detail"] == {}


async def test_cues_endpoint_requires_cue_log_repo(api) -> None:
    """未装配记忆线索记录仓储时 503（极简启动形态）。"""
    client = await api()

    resp = await client.get("/api/v1/review/cues", params={"session_id": 1})

    assert resp.status_code == 503


async def test_delete_speech_removes_references_and_clears_quote(review_client, store) -> None:
    """删一句：台词行与引用它的档案行一起删；对它的承诺保留、原话清空。"""
    pk = await _seed_session(store, BASE, BASE + 600_000)
    chat_id = await _seed_speech(store, pk, BASE + 1_000, "这句会被删掉")
    line_id = await store.archive.insert_line(
        live_session_id=pk, text="档案行", quote="这句会被删掉", evidence_chat_id=chat_id
    )
    assert line_id > 0
    commitment_id = await store.commitments.insert_commitment(
        what="答应过的事", quote="这句会被删掉", evidence_chat_id=chat_id, created_session_id=pk
    )
    assert commitment_id is not None

    resp = await review_client.delete(f"/api/v1/review/speech/{chat_id}")

    assert resp.status_code == 200
    body = resp.json()
    assert body == {"deleted": True, "archive_lines_removed": 1, "commitments_cleared": 1}
    assert await store.archive.list_lines(live_session_id=pk) == []
    kept = await store.commitments.get_commitment(commitment_id=int(commitment_id))
    assert kept is not None and kept.quote == ""
    assert await store.chat.list_session_speech_for_settle(live_session_id=pk) == []
    # 同一句删第二次：行已不在 → 404
    assert (await review_client.delete(f"/api/v1/review/speech/{chat_id}")).status_code == 404


async def test_delete_speech_rejects_viewer_message(review_client, store) -> None:
    """观众弹幕不是主播台词，删句端点 404，不误删。"""
    pk = await _seed_session(store, BASE, BASE + 600_000)
    viewer_chat_id = await store.chat.insert_live_chat(
        live_session_id=pk,
        timestamp_ms=BASE + 1_000,
        sender_role="viewer",
        content="观众弹幕",
        message_type="danmaku",
        sender_id="u1",
        sender_name="某人",
    )

    resp = await review_client.delete(f"/api/v1/review/speech/{viewer_chat_id}")

    assert resp.status_code == 404


async def test_delete_speech_requires_chat_repo(api) -> None:
    """未装配对话仓储时 503。"""
    client = await api()

    resp = await client.delete("/api/v1/review/speech/1")

    assert resp.status_code == 503
