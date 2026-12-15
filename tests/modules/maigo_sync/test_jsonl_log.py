"""JsonlLog 基类的行为测试（无上限形态、坏行容错、半行结尾处理）。

经由两个具体子类的公开接口驱动：带上限的 CheckinSentLog 与无上限的
PendingCheckinLog，基类能力不单独造测试子类。
"""

from __future__ import annotations

import json
from pathlib import Path

from src.modules.maigo_sync.pending_log import PendingCheckinLog
from src.modules.maigo_sync.sync_log import CheckinSentLog


def test_unbounded_pending_log_appends_without_trimming(tmp_path: Path) -> None:
    log = PendingCheckinLog(tmp_path / "pending.jsonl")
    for i in range(5):
        log.append(checkout_id=f"c{i}", payload={"i": i})
    assert [r["checkout_id"] for r in log.read_all()] == [f"c{i}" for i in range(5)]


def test_bounded_sent_log_trims_oldest_on_append(tmp_path: Path) -> None:
    log = CheckinSentLog(tmp_path / "sent.jsonl", max_entries=3)
    for i in range(5):
        log.append_sent(
            live_session_id=i,
            title=f"t{i}",
            checkout_id=f"c{i}",
            sent_at_ms=i,
            discarded=False,
            payload={"i": i},
        )
    assert [r["checkout_id"] for r in log.read_all()] == ["c2", "c3", "c4"]


def test_read_all_skips_corrupt_lines_and_blank_lines(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    path.write_text(
        json.dumps({"checkout_id": "a"}, ensure_ascii=False)
        + "\n不是 JSON 的一行\n"
        + json.dumps({"checkout_id": "b"}, ensure_ascii=False)
        + "\n\n",
        encoding="utf-8",
    )
    log = PendingCheckinLog(path)
    assert log.read_all() == [{"checkout_id": "a"}, {"checkout_id": "b"}]


def test_append_repairs_missing_trailing_newline(tmp_path: Path) -> None:
    path = tmp_path / "pending.jsonl"
    path.write_text(json.dumps({"checkout_id": "a"}, ensure_ascii=False), encoding="utf-8")
    log = PendingCheckinLog(path)
    log.append(checkout_id="b", payload={})
    lines = path.read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["checkout_id"] for line in lines] == ["a", "b"]


def test_no_path_is_disabled_and_reads_empty() -> None:
    log = PendingCheckinLog(None)
    assert log.enabled is False
    assert log.stamp() is None
    log.append(checkout_id="a", payload={})
    assert log.read_all() == []
