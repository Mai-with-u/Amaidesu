"""ProblemFeedbackService（记录服务）与 ProblemFeedbackEvidenceCollector（证据采集）。

覆盖：落库后事件发出（载荷八字段、timestamp_ms 与落库行一致）、注入时钟生效、
三类非法输入与非法证据条目各抛 ValueError 且不落库（intent/observed 上限边界）；
回执证据原样保留（超长结果逐字相等、无 truncated 标记）、只取最近 6 条、任务号有无、
目标回执有无（样例形状抄自 logs/events 里一条真实 maicraft_goal 回执）、
observe_self 失败不带 self_state、单类采集出错其余照常。
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, List, Optional

import pytest

from tests.modules.storage.helpers import make_jpeg_bytes

from src.agents.minecraft.problem_feedback import (
    INTENT_MAX_CHARS,
    OBSERVED_MAX_CHARS,
    ProblemFeedbackEvidenceCollector,
    ProblemFeedbackService,
)
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.game import GameProblemFeedbackPayload

FIXED_NOW_MS = 1_760_000_000_000


def _fixed_clock() -> int:
    return FIXED_NOW_MS


def _service(store: Any, bus: EventBus) -> ProblemFeedbackService:
    return ProblemFeedbackService(repo=store.game_problem_feedback, event_bus=bus, clock_ms=_fixed_clock)


def _collector(
    *,
    receipts: Optional[List[dict]] = None,
    task: Any = ("去挖一组铁", "task-1"),
    observe_self: Any = None,
    code_version: str = "2.3.1+a1b2c3d",
    mod_version: str = "0.9.0",
) -> ProblemFeedbackEvidenceCollector:
    return ProblemFeedbackEvidenceCollector(
        recent_receipts=lambda: receipts or [],
        current_task=lambda: task,
        observe_self=observe_self if observe_self is not None else _ok_observe_self,
        code_version=lambda: code_version,
        mod_version=lambda: mod_version,
        clock_ms=_fixed_clock,
    )


async def _ok_observe_self() -> Optional[dict]:
    return {
        "position": {"dimension": "overworld", "x": -354.5, "y": 65.0, "z": 48.2},
        "held": "minecraft:iron_pickaxe",
    }


# -------------------- 记录服务 --------------------


async def test_record_persists_row_and_emits_payload_with_matching_timestamp(store: Any) -> None:
    bus = EventBus()
    payloads: List[GameProblemFeedbackPayload] = []

    async def _capture(event_name: str, payload: GameProblemFeedbackPayload, source: str) -> None:
        del event_name, source
        payloads.append(payload)

    bus.on(
        CoreEvents.GAME_PROBLEM_FEEDBACK_RECORDED,
        _capture,
        model_class=GameProblemFeedbackPayload,
    )
    service = _service(store, bus)
    feedback_id = await service.record(
        kind="blocked",
        intent="想挖到铁矿",
        observed="附近没有看得见的铁矿",
        evidence=[
            {
                "type": "tool_receipt",
                "tool": "maicraft_execute",
                "arguments": '{"goal": {}}',
                "result": '{"ok": false}',
                "at_ms": FIXED_NOW_MS - 1,
            }
        ],
        live_session_id=None,  # 不挂场次主键（外键约束，挂了不存在的场次会拒绝写入）
        save_id="world-1",
        save_name="生存服",
    )
    await bus.wait_until_drained()

    row = await store.game_problem_feedback.get_feedback(feedback_id)
    assert row is not None
    assert (row.kind, row.intent, row.observed) == ("blocked", "想挖到铁矿", "附近没有看得见的铁矿")
    assert (row.game, row.source) == ("minecraft", "minecraft")
    assert row.live_session_id is None and row.created_at_ms == FIXED_NOW_MS
    assert row.evidence[0]["type"] == "tool_receipt"

    assert len(payloads) == 1
    payload = payloads[0]
    assert (payload.game, payload.feedback_id, payload.kind) == ("minecraft", feedback_id, "blocked")
    assert (payload.intent, payload.observed) == ("想挖到铁矿", "附近没有看得见的铁矿")
    assert payload.has_snapshot is False
    assert payload.timestamp_ms == FIXED_NOW_MS == row.created_at_ms
    await bus.cleanup()


async def test_invalid_inputs_raise_value_error_and_write_nothing(store: Any) -> None:
    bus = EventBus()
    service = _service(store, bus)
    evidence = [{"type": "environment", "amaidesu": "v", "maicraft": "m", "at_ms": 1}]
    with pytest.raises(ValueError):  # 非法 kind
        await service.record(kind="broken", intent="i", observed="o", evidence=evidence)
    with pytest.raises(ValueError):  # intent 空文本
        await service.record(kind="blocked", intent="  ", observed="o", evidence=evidence)
    with pytest.raises(ValueError):  # observed 空文本
        await service.record(kind="blocked", intent="i", observed="", evidence=evidence)
    with pytest.raises(ValueError):  # intent 超长
        await service.record(kind="blocked", intent="好" * (INTENT_MAX_CHARS + 1), observed="o", evidence=evidence)
    with pytest.raises(ValueError):  # observed 超长
        await service.record(kind="blocked", intent="i", observed="长" * (OBSERVED_MAX_CHARS + 1), evidence=evidence)
    with pytest.raises(ValueError):  # 非法证据条目（type 不在判别联合里）
        await service.record(kind="blocked", intent="i", observed="o", evidence=[{"type": "nope"}])
    rows, total = await store.game_problem_feedback.list_feedback()
    assert (rows, total) == ([], 0)
    await bus.cleanup()


async def test_invalid_evidence_entry_reports_unknown_field(store: Any) -> None:
    service = _service(store, EventBus())
    with pytest.raises(ValueError):
        await service.record(
            kind="blocked",
            intent="i",
            observed="o",
            evidence=[{"type": "environment", "amaidesu": "v", "at_ms": 1}],  # 缺 maicraft 字段
        )


async def test_intent_and_observed_at_limit_pass_and_over_limit_rejected_with_limit_in_message(store: Any) -> None:
    """intent 500 字、observed 2000 字恰好通过；超 1 字被拒，报错文案点出上限数字。"""
    bus = EventBus()
    service = _service(store, bus)
    evidence: List[dict] = []
    await service.record(
        kind="blocked",
        intent="想" * INTENT_MAX_CHARS,
        observed="果" * OBSERVED_MAX_CHARS,
        evidence=evidence,
    )
    rows, total = await store.game_problem_feedback.list_feedback()
    assert total == 1

    with pytest.raises(ValueError, match=f"intent 超过 {INTENT_MAX_CHARS} 字上限"):
        await service.record(kind="blocked", intent="想" * (INTENT_MAX_CHARS + 1), observed="o", evidence=evidence)
    with pytest.raises(ValueError, match=f"observed 超过 {OBSERVED_MAX_CHARS} 字上限"):
        await service.record(kind="blocked", intent="i", observed="果" * (OBSERVED_MAX_CHARS + 1), evidence=evidence)
    await bus.cleanup()


# -------------------- 证据采集 --------------------


def _receipt(tool: str, arguments: Any, result: Any, at_ms: int) -> dict:
    return {"tool": tool, "arguments": arguments, "result": result, "at_ms": at_ms}


# 目标回执样例：形状抄自主工作区 logs/events 里一条真实 tool.result.maicraft_goal 事件
_GOAL_RECEIPT = _receipt(
    "maicraft_goal",
    {"operation": "list"},
    {
        "ok": True,
        "data": {
            "goals": [
                {
                    "goal_id": 10400,
                    "ability": "maicraft:sequence",
                    "purpose": "到小窝旁洞口再钻进去找矿",
                    "state": "running",
                },
                {
                    "goal_id": 10398,
                    "ability": "maicraft:explore",
                    "purpose": "下洞口钻矿洞",
                    "state": "finished",
                    "status": "failed",
                },
                {"goal_id": 10396, "ability": "maicraft:find", "state": "finished", "status": "failed"},  # 没有 purpose
            ]
        },
    },
    FIXED_NOW_MS - 500,
)


def _types(evidence: List[Any]) -> List[str]:
    return [item.type for item in evidence]


async def test_collect_returns_evidence_in_fixed_order() -> None:
    collector = _collector(receipts=[_GOAL_RECEIPT])
    evidence = await collector.collect()
    assert _types(evidence) == [
        "environment",
        "task_instruction",
        "tool_receipt",
        "goal_purpose",
        "goal_purpose",
        "self_state",
    ]
    env = evidence[0]
    assert (env.amaidesu, env.maicraft, env.at_ms) == ("2.3.1+a1b2c3d", "0.9.0", FIXED_NOW_MS)
    task = evidence[1]
    assert (task.text, task.task_id) == ("去挖一组铁", "task-1")
    self_state = evidence[-1]
    assert (self_state.x, self_state.y, self_state.z, self_state.dimension) == (-354.5, 65.0, 48.2, "overworld")
    assert self_state.held_item == "minecraft:iron_pickaxe"


async def test_goal_purpose_takes_at_most_five_with_purpose_and_receipt_time() -> None:
    goals = [
        {"goal_id": 100 + i, "ability": "maicraft:obtain", "purpose": f"目的{i}", "status": "done"} for i in range(8)
    ]
    collector = _collector(receipts=[_receipt("maicraft_goal", {}, {"ok": True, "data": {"goals": goals}}, 42)])
    evidence = await collector.collect()
    purposes = [item for item in evidence if item.type == "goal_purpose"]
    assert len(purposes) == 5
    assert [item.goal_id for item in purposes] == [100, 101, 102, 103, 104]
    assert all(item.at_ms == 42 for item in purposes)


async def test_no_goal_receipt_means_no_goal_purpose_evidence() -> None:
    collector = _collector(receipts=[_receipt("maicraft_observe", {}, {"ok": True}, 1)])
    evidence = await collector.collect()
    assert "goal_purpose" not in _types(evidence)


async def test_task_id_absent_when_running_solo() -> None:
    collector = _collector(task=("自主探矿", None))
    evidence = await collector.collect()
    task = evidence[1]
    assert (task.text, task.task_id) == ("自主探矿", None)


async def test_no_task_instruction_when_callback_returns_none() -> None:
    """没有任务原话（如自主领航空手）时回调返回 None，不产空文本条目。"""
    collector = _collector(task=None)
    evidence = await collector.collect()
    assert "task_instruction" not in _types(evidence)


async def test_observe_self_failure_skips_self_state_only() -> None:
    async def broken() -> None:
        raise RuntimeError("game down")

    collector = _collector(observe_self=broken)
    evidence = await collector.collect()
    assert "self_state" not in _types(evidence)
    assert "environment" in _types(evidence) and "task_instruction" in _types(evidence)


async def test_receipts_capped_to_most_recent_six_in_chronological_order() -> None:
    receipts = [_receipt("maicraft_execute", {"i": i}, {"n": i}, FIXED_NOW_MS - 100 + i) for i in range(9)]
    collector = _collector(receipts=receipts)
    evidence = await collector.collect()
    tool_items = [item for item in evidence if item.type == "tool_receipt"]
    assert len(tool_items) == 6
    assert [item.at_ms for item in tool_items] == sorted(item.at_ms for item in tool_items)  # 时间正序
    assert [item.arguments for item in tool_items] == [f'{{"i":{i}}}' for i in range(3, 9)]  # 挤掉最旧 3 条


async def test_receipt_result_kept_verbatim_at_twenty_thousand_chars() -> None:
    """结果整体两万字的回执：证据里原样保留、逐字相等，且没有 truncated 标记键。"""
    result_text = "r" * 20_000
    receipt = _receipt("maicraft_execute", {"k": "v"}, result_text, 7)
    collector = _collector(receipts=[receipt])
    evidence = await collector.collect()
    item = evidence[2]
    assert item.result == json.dumps(result_text, ensure_ascii=False, separators=(",", ":"))
    assert len(item.result) == 20_000 + 2  # JSON 引号包裹后的长度
    item_dict = item.model_dump(mode="json")
    assert "arguments_truncated" not in item_dict
    assert "result_truncated" not in item_dict


async def test_receipt_long_string_value_kept_without_placeholder() -> None:
    """结果里一个上万字的正常文本字符串值：原样保留，不被占位文本替换。"""
    long_value = "这是一段很长的正常文本" * 2000  # 远超旧的占位阈值
    receipt = _receipt("maicraft_execute", {}, {"ok": False, "detail": long_value}, 7)
    collector = _collector(receipts=[receipt])
    evidence = await collector.collect()
    item = evidence[2]
    assert long_value in item.result
    assert "已省略" not in item.result


async def test_environment_collector_failure_skips_only_that_category() -> None:
    collector = ProblemFeedbackEvidenceCollector(
        recent_receipts=lambda: [],
        current_task=lambda: ("任务", None),
        observe_self=lambda: _ok_observe_self(),  # type: ignore[arg-type]
        code_version=lambda: (_ for _ in ()).throw(RuntimeError("git broken")),
        mod_version=lambda: "0.9.0",
        clock_ms=_fixed_clock,
    )
    evidence = await collector.collect()
    assert "environment" not in _types(evidence)
    assert "task_instruction" in _types(evidence) and "self_state" in _types(evidence)


# -------------------- 记录服务：当场截图（snapshot_taker） --------------------


def _capture_bus() -> tuple[EventBus, List[GameProblemFeedbackPayload]]:
    bus = EventBus()
    payloads: List[GameProblemFeedbackPayload] = []

    async def _capture(event_name: str, payload: GameProblemFeedbackPayload, source: str) -> None:
        del event_name, source
        payloads.append(payload)

    bus.on(CoreEvents.GAME_PROBLEM_FEEDBACK_RECORDED, _capture, model_class=GameProblemFeedbackPayload)
    return bus, payloads


async def test_snapshot_taker_bytes_attach_evidence_and_set_event_flag(store: Any, db_path: Any) -> None:
    """snapshot_taker 取到字节：行里多一条 snapshot 证据，事件 has_snapshot 为真。"""
    bus, payloads = _capture_bus()
    image = make_jpeg_bytes(width=4, height=3)
    seen_ids: List[tuple[int, int]] = []

    async def _taker(feedback_id: int, created_at_ms: int) -> Optional[bytes]:
        seen_ids.append((feedback_id, created_at_ms))
        return image

    service = _service(store, bus)
    feedback_id = await service.record(
        kind="blocked", intent="想挖到铁矿", observed="附近没有", evidence=[], snapshot_taker=_taker
    )
    await bus.wait_until_drained()

    row = await store.game_problem_feedback.get_feedback(feedback_id)
    assert row is not None
    entry = row.evidence[-1]
    assert entry["type"] == "snapshot"
    assert (entry["width"], entry["height"], entry["at_ms"]) == (4, 3, FIXED_NOW_MS)
    assert entry["path"].startswith("problem_feedback/")
    assert seen_ids == [(feedback_id, FIXED_NOW_MS)]
    date_dir = datetime.fromtimestamp(FIXED_NOW_MS / 1000).strftime("%Y-%m-%d")
    assert (db_path.parent / "problem_feedback" / date_dir / f"{feedback_id}.jpg").is_file()
    assert payloads[-1].has_snapshot is True
    await bus.cleanup()


async def _none_taker(feedback_id: int, created_at_ms: int) -> Optional[bytes]:
    """取不到画面的回调替身：按服务契约返回 None。"""
    del feedback_id, created_at_ms
    return None


async def _broken_taker(feedback_id: int, created_at_ms: int) -> Optional[bytes]:
    """恒抛异常的回调替身：验证服务兜住、不向上抛。"""
    del feedback_id, created_at_ms
    raise RuntimeError("mod down")


@pytest.mark.parametrize(
    ("case", "taker"),
    [
        pytest.param("不传 snapshot_taker", None),
        pytest.param("回调返回 None", _none_taker),
        pytest.param("回调抛异常", _broken_taker),
    ],
)
async def test_snapshot_unavailable_keeps_row_and_event_flag_false(
    store: Any, db_path: Any, case: str, taker: Any
) -> None:
    """取不到画面（不传 / 返回 None / 抛异常）：记录照常落库、证据无 snapshot、事件 has_snapshot 为假、不向上抛。"""
    del case
    bus, payloads = _capture_bus()
    kwargs: dict[str, Any] = {} if taker is None else {"snapshot_taker": taker}

    service = _service(store, bus)
    feedback_id = await service.record(kind="blocked", intent="想挖到铁矿", observed="附近没有", evidence=[], **kwargs)
    await bus.wait_until_drained()

    row = await store.game_problem_feedback.get_feedback(feedback_id)
    assert row is not None
    assert not any(item["type"] == "snapshot" for item in row.evidence)
    assert payloads[-1].has_snapshot is False
    date_dir = datetime.fromtimestamp(FIXED_NOW_MS / 1000).strftime("%Y-%m-%d")
    assert not (db_path.parent / "problem_feedback" / date_dir / f"{feedback_id}.jpg").exists()
    await bus.cleanup()
