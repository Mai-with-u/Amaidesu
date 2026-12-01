"""MaiGO 同步留档测试：签入成功载荷留档与接收内容留档（追加/读取/裁剪/损坏行容忍）。"""

from __future__ import annotations

import json
from pathlib import Path

from src.modules.maigo_sync.sync_log import CheckinSentLog, ReceivedItemLog


def test_checkin_sent_log_append_and_read_roundtrip(tmp_path: Path) -> None:
    disabled = CheckinSentLog(None)
    assert not disabled.enabled  # 未配路径时不落盘
    disabled.append_sent(live_session_id=1, title="x", checkout_id="c", sent_at_ms=0, discarded=False, payload={})
    assert disabled.read_all() == []

    enabled = CheckinSentLog(tmp_path / "sent.jsonl")
    enabled.append_sent(
        live_session_id=48,
        title="第一场",
        checkout_id="chk-48",
        sent_at_ms=1000,
        discarded=False,
        payload={"overview": "概览", "archive_lines": [{"text": "行"}]},
    )
    enabled.append_sent(
        live_session_id=49,
        title="丢弃场",
        checkout_id="chk-49",
        sent_at_ms=2000,
        discarded=True,
        payload={"ended_at_ms": 2000, "discarded": True},
    )
    records = enabled.read_all()
    assert [r["live_session_id"] for r in records] == [48, 49]
    assert records[0]["payload"]["archive_lines"] == [{"text": "行"}]
    assert records[1]["discarded"] is True


def test_jsonl_log_repairs_missing_trailing_newline_and_skips_corrupt_line(tmp_path: Path) -> None:
    path = tmp_path / "received.jsonl"
    path.write_text('{"kind": "signal", "signal_id": 1}', encoding="utf-8")  # 故意少结尾换行

    log = ReceivedItemLog(path)
    log.append_topic_used(live_session_id=7, seed_id=21, title="粘土手工视频", used_at_ms=3000)
    log.append_topic_used(live_session_id=7, seed_id=22, title="第二张话头", used_at_ms=4000)

    records = log.read_all()
    assert len(records) == 3  # 半行被补齐可解析，新行正常追加
    assert [r["kind"] for r in records] == ["signal", "topic_used", "topic_used"]

    lines = path.read_text(encoding="utf-8").splitlines()
    lines[1] = "{broken json"  # 中间一行损坏，模拟写入中断
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert len(log.read_all()) == 2  # 损坏行被跳过不抛错


def test_jsonl_log_trims_oldest_beyond_cap(tmp_path: Path) -> None:
    log = ReceivedItemLog(tmp_path / "received.jsonl", max_entries=3)
    for idx in range(5):
        log.append_topic_used(live_session_id=1, seed_id=idx, title=f"话头{idx}", used_at_ms=idx)

    records = log.read_all()
    assert [r["seed_id"] for r in records] == [2, 3, 4]  # 只留最新 3 条
    # 文件内容与读取结果一致（原子重写成功）
    on_disk = [json.loads(line) for line in (tmp_path / "received.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["seed_id"] for r in on_disk] == [2, 3, 4]


def test_signal_record_keeps_delivery_fields(tmp_path: Path) -> None:
    log = ReceivedItemLog(tmp_path / "received.jsonl")
    log.append_signal(
        live_session_id=48,
        signal_id=9,
        kind="action",
        requester="憧憬少",
        content="下播后帮我看看封面",
        status="pending",
        reply_back=True,
        reply_note="",
        created_at_ms=1500,
        received_at_ms=1600,
    )
    (record,) = log.read_all()
    assert record["kind"] == "signal"
    assert record["signal_id"] == 9 and record["content"] == "下播后帮我看看封面"
    assert record["received_at_ms"] == 1600
