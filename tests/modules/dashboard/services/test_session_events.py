"""SessionEventReader：环形缓冲 ∪ 诊断文件合并 / 去重 / 白名单 / 游标 / 降级信号。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from src.modules.dashboard.services.session_events import (
    REPLAY_EVENT_PREFIXES,
    REPLAY_EVENT_TYPES,
    SessionEventReader,
    is_replay_event_type,
)
from src.modules.events.event_history import EventHistoryService, EventRecord

# 扫描范围按时间戳落在的本地日期枚举天目录，夹具统一用真实时刻
_DAY = datetime(2026, 10, 11, 21, 0, 0)
_START_MS = int(datetime(2026, 10, 11, 20, 0, 0).timestamp() * 1000)
_END_MS = int(datetime(2026, 10, 11, 23, 0, 0).timestamp() * 1000)


def _ms(minute: int) -> int:
    """场次日内第 minute 分钟对应的毫秒时刻（落在 2026-10-11 21 时文件）。"""
    return int(_DAY.replace(minute=minute).timestamp() * 1000)


def _record(type_: str, ts_ms: int, session_id: int = 7, record_id: str = "") -> EventRecord:
    return EventRecord(
        id=record_id,
        type=type_,
        event_name=type_,
        timestamp_ms=ts_ms,
        level="info",
        source=str(session_id),
        summary="s",
        data={"live_session_id": session_id},
    )


def _write_hour_file(events_dir: Path, records: list[EventRecord]) -> None:
    day_dir = events_dir / "2026-10-11"
    day_dir.mkdir(parents=True, exist_ok=True)
    (day_dir / "21.jsonl").write_text("".join(record.model_dump_json() + "\n" for record in records), encoding="utf-8")


def _collect(reader: SessionEventReader, **kwargs):
    return reader.collect(live_session_id=7, started_at_ms=_START_MS, ended_at_ms=_END_MS, **kwargs)


def test_replay_whitelist_covers_exact_names_and_dynamic_prefixes() -> None:
    for name in ("planner.decision", "game.milestone", "tool.result.maicraft_observe"):
        assert is_replay_event_type(name)
    for name in ("room.message.danmaku", "room.state.watched_count", "core.startup"):
        assert not is_replay_event_type(name)
    # 任务状态本身不出卡，但游戏侧记录（任务区间/终态）要靠它在回看里复现
    assert is_replay_event_type("task.changed")


def test_replay_vocabulary_is_derived_from_live_subscription_vocabulary() -> None:
    """锁定派生输出全集：回看事件类型 = 实时订阅词汇 − 已落物表的事件类型
    （回看名单由实时订阅词汇自动派生，不手工维护，两者保持口径一致）。"""
    expected_types = frozenset(
        {
            # 原 13 条精确名
            "planner.decision",
            "planner.verdict",
            "streamer.speech",
            "streamer.stage",
            "live.started",
            "live.ended",
            "rundown.changed",
            "game.report",
            "game.attention_required",
            "game.error",
            "game.milestone",
            # 问题反馈记录（回看时间线还原问题反馈卡）
            "game.problem_feedback.recorded",
            # 问题反馈推送结束（回看时间线还原推送结果）
            "game.problem_feedback.delivery_finished",
            "agent.prompted",
            "agent.replied",
            # 动态主从切换事实（回看时间线还原主控权交接分隔行）
            "agent.lead.changed",
            # tts 播报态五名（回看按 utterance_id 回填发言卡；首声锚与句界供
            # 回放调试卡的耗时分段与逐句点亮）
            "tts.utterance.started",
            "tts.utterance.finished",
            "tts.utterance.failed",
            "tts.utterance.playback_started",
            "tts.utterance.sentence_boundary",
            # 任务区间数据源（不出卡，供游戏侧记录分组）
            "task.changed",
            # 游戏侧解说提交与建议转达事实（控制台解说卡/建议卡）
            "agent.lead.commentary",
            "agent.lead.suggestion",
            # 两级语音打断只读观察者（台词未送达标记）
            "tts.utterance.dropped",
            # 准备下播进出（回看时间线还原「准备下播 / 取消准备下播」边界条目）
            "live.wrapup.started",
            "live.wrapup.cancelled",
            # 直播中临时维护进出（回看时间线还原「切入维护 / 结束维护」边界条目）
            "live.maintenance.started",
            "live.maintenance.ended",
            # 候场倒计时状态变化（回看时间线还原候场期边界条目）
            "live.prelive.changed",
        }
    )
    expected_prefixes = ("game.body.", "game.chat.", "tool.health.", "tool.result.")
    assert REPLAY_EVENT_TYPES == expected_types
    assert REPLAY_EVENT_PREFIXES == expected_prefixes


def test_collect_merges_buffer_and_files_dedupes_by_id_or_type_at_timestamp_and_sorts_ascending(tmp_path) -> None:
    history = EventHistoryService(max_events=100)
    buffered = _record("planner.decision", _ms(2), record_id="evt-1")
    no_id = _record("streamer.stage", _ms(5))  # id 为空：退回 type@timestamp_ms 键去重
    history.record(buffered)
    history.record(no_id)
    _write_hour_file(
        tmp_path / "events",
        [
            buffered,
            no_id,
            _record("planner.verdict", _ms(1), record_id="evt-0"),
            _record("streamer.stage", _ms(3), record_id="evt-2"),
        ],
    )

    window = _collect(SessionEventReader(event_history=history, events_dir=tmp_path / "events"))

    assert [r.timestamp_ms for r in window.records] == [_ms(1), _ms(2), _ms(3), _ms(5)]
    assert window.days_pruned is False


def test_collect_drops_other_sessions_and_events_outside_the_whitelist(tmp_path) -> None:
    _write_hour_file(
        tmp_path / "events",
        [
            _record("planner.decision", _ms(1)),
            _record("planner.decision", _ms(1) + 10, session_id=8),  # 他场
            _record("task.changed", _ms(2)),  # 不出卡，但是游戏侧记录的区间数据源
            _record("room.state.watched_count", _ms(3)),  # 非卡面
            _record("tool.result.minecraft_glance", _ms(4)),  # 动态族
        ],
    )

    window = _collect(SessionEventReader(events_dir=tmp_path / "events"))

    assert [r.type for r in window.records] == [
        "planner.decision",
        "task.changed",
        "tool.result.minecraft_glance",
    ]


def test_collect_drops_records_after_the_session_window(tmp_path) -> None:
    """场次关闭后仍带该场 id 的记录（收尾事件 / 同日后继条目）不得混进回看尾部。"""
    late_ms = int(datetime(2026, 10, 11, 23, 30, 0).timestamp() * 1000)
    history = EventHistoryService(max_events=100)
    history.record(_record("planner.decision", late_ms, record_id="late-buffer"))
    _write_hour_file(
        tmp_path / "events",
        [
            _record("planner.decision", _ms(1), record_id="in-window"),
            _record("planner.verdict", late_ms, record_id="late-file"),
        ],
    )

    window = _collect(SessionEventReader(event_history=history, events_dir=tmp_path / "events"))

    assert [r.id for r in window.records] == ["in-window"]


def test_collect_skips_malformed_lines_and_cursor_keeps_strictly_older(tmp_path) -> None:
    day_dir = tmp_path / "events" / "2026-10-11"
    day_dir.mkdir(parents=True)
    good = [_record("planner.decision", _ms(1), record_id="a"), _record("planner.verdict", _ms(2), record_id="b")]
    lines = ["{broken json"] + [json.dumps(record.model_dump()) for record in good]
    (day_dir / "21.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    reader = SessionEventReader(events_dir=tmp_path / "events")

    assert [r.id for r in _collect(reader).records] == ["a", "b"]  # 坏行跳过不抛错
    assert [r.id for r in _collect(reader, before_timestamp_ms=_ms(2)).records] == ["a"]


def test_collect_after_timestamp_keeps_strictly_newer(tmp_path) -> None:
    """范围下界：只保留严格晚于该时刻的记录（选段补窗的范围查询）。"""
    _write_hour_file(
        tmp_path / "events",
        [
            _record("planner.decision", _ms(1), record_id="early"),
            _record("planner.verdict", _ms(2), record_id="mid"),
            _record("streamer.stage", _ms(3), record_id="late"),
        ],
    )
    reader = SessionEventReader(events_dir=tmp_path / "events")

    assert [r.id for r in _collect(reader, after_timestamp_ms=_ms(2)).records] == ["late"]
    # 与 before 游标组合成范围窗：边界时刻两侧都不保留
    assert [r.id for r in _collect(reader, before_timestamp_ms=_ms(3), after_timestamp_ms=_ms(1)).records] == ["mid"]


def test_collect_signals_pruned_days_only_when_a_day_dir_is_missing_and_empty_without_any_source(tmp_path) -> None:
    window = _collect(SessionEventReader(events_dir=tmp_path / "events"))
    assert window.records == [] and window.days_pruned is True  # 范围内天目录缺失：事件侧降级信号

    window = _collect(SessionEventReader())  # 诊断未装配且无环形缓冲（极简启动）：空窗口、不报裁剪
    assert window.records == [] and window.days_pruned is False
