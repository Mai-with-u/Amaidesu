"""问题反馈推送服务（开发群渠道）与开发群消息模板。

覆盖：未配置频道时事件来了不推、不写行、不发事件；推送成功写一行推成结果
并发结束事件（载荷七字段、行与事件同时刻）；频道别名查不到、发群通路返回
失败、发群抛异常各写一行没推成（error 用对端短语原文或简短自组句）；没启用
MaiGO 同步（poster 为 None）时配了别名记一行没推成、没配别名不写行；手动
重发走同路径再写一行；两条记录互不影响；消息模板三段式与类型标签；
GitHub issue 创建与地址贴回落 GitHub 渠道结果行，记录不存在返回 None。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

from src.agents.minecraft.problem_feedback_push import (
    ProblemFeedbackPushService,
    build_group_message,
)
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.game import (
    GameProblemFeedbackDeliveryPayload,
    GameProblemFeedbackPayload,
)

CHANNEL_ALIAS = "dev-group"


class FakePoster:
    """假发群入口：可预设换名表、每次发群的返回（或异常），并记录收到的调用。"""

    def __init__(
        self,
        *,
        targets: Optional[Dict[str, str]] = None,
        results: Optional[List[Any]] = None,
    ) -> None:
        self._targets = targets if targets is not None else {CHANNEL_ALIAS: "group-123"}
        self._results: List[Any] = list(results) if results is not None else []
        self.calls: List[Dict[str, str]] = []

    def resolve_group_target(self, channel_id: str) -> Optional[str]:
        return self._targets.get(channel_id)

    async def post_to_group(self, *, content: str, group_target: str = "") -> Dict[str, Any]:
        self.calls.append({"content": content, "group_target": group_target})
        if not self._results:
            return {"ok": True}
        result = self._results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


async def _seed_feedback(store: Any, *, intent: str, observed: str, kind: str = "blocked") -> int:
    return await store.game_problem_feedback.create_feedback(
        game="minecraft",
        source="minecraft",
        kind=kind,
        intent=intent,
        observed=observed,
        evidence=[],
        save_id="save-1",
        save_name="生存档",
        live_session_id=None,
        created_at_ms=1_000,
    )


def _service(
    store: Any, bus: EventBus, poster: Optional[FakePoster], channel: str = CHANNEL_ALIAS
) -> ProblemFeedbackPushService:
    return ProblemFeedbackPushService(
        event_bus=bus,
        delivery_repo=store.game_problem_feedback_delivery,
        feedback_repo=store.game_problem_feedback,
        poster=poster,
        maigo_group_channel=channel,
    )


async def _emit_recorded(bus: EventBus, feedback_id: int) -> None:
    payload = GameProblemFeedbackPayload(
        game="minecraft",
        feedback_id=feedback_id,
        kind="blocked",
        intent="占位",
        observed="占位",
        timestamp_ms=1_000,
    )
    await bus.emit(CoreEvents.GAME_PROBLEM_FEEDBACK_RECORDED, payload, source="minecraft")
    await bus.wait_until_drained()


async def test_unconfigured_channel_pushes_nothing(store: Any) -> None:
    bus = EventBus()
    finished: List[GameProblemFeedbackDeliveryPayload] = []

    async def _capture(event_name: str, payload: GameProblemFeedbackDeliveryPayload, source: str) -> None:
        del event_name, source
        finished.append(payload)

    bus.on(CoreEvents.GAME_PROBLEM_FEEDBACK_DELIVERY_FINISHED, _capture, GameProblemFeedbackDeliveryPayload)
    poster = FakePoster()
    service = _service(store, bus, poster, channel="")
    feedback_id = await _seed_feedback(store, intent="想挖到铁矿", observed="附近没有铁矿")

    await _emit_recorded(bus, feedback_id)
    assert poster.calls == []
    assert await store.game_problem_feedback_delivery.list_deliveries(feedback_id) == []
    assert finished == []
    assert await service.push_to_group(feedback_id) is None
    assert poster.calls == []
    await bus.cleanup()


async def test_no_poster_configured_channel_writes_failure_row_and_event(store: Any) -> None:
    """没启用 MaiGO 同步（poster 为 None）但配了别名：记一行没推成并发事件，原因写明同步未启用。"""
    bus = EventBus()
    finished: List[GameProblemFeedbackDeliveryPayload] = []

    async def _capture(event_name: str, payload: GameProblemFeedbackDeliveryPayload, source: str) -> None:
        del event_name, source
        finished.append(payload)

    bus.on(CoreEvents.GAME_PROBLEM_FEEDBACK_DELIVERY_FINISHED, _capture, GameProblemFeedbackDeliveryPayload)
    service = _service(store, bus, None)
    feedback_id = await _seed_feedback(store, intent="想挖到铁矿", observed="附近没有铁矿")

    row = await service.push_to_group(feedback_id)
    await bus.wait_until_drained()
    await bus.cleanup()

    assert row is not None and row.success is False
    assert row.error == "MaiGO 同步未启用，无法往群里推送"
    assert len(finished) == 1
    assert finished[0].success is False and finished[0].error == row.error


async def test_no_poster_unconfigured_channel_writes_nothing(store: Any) -> None:
    """没启用 MaiGO 同步且没配别名：不写行、不发事件（未配置优先于缺 poster）。"""
    bus = EventBus()
    finished: List[GameProblemFeedbackDeliveryPayload] = []

    async def _capture(event_name: str, payload: GameProblemFeedbackDeliveryPayload, source: str) -> None:
        del event_name, source
        finished.append(payload)

    bus.on(CoreEvents.GAME_PROBLEM_FEEDBACK_DELIVERY_FINISHED, _capture, GameProblemFeedbackDeliveryPayload)
    service = _service(store, bus, None, channel="")
    feedback_id = await _seed_feedback(store, intent="想挖到铁矿", observed="附近没有铁矿")

    assert await service.push_to_group(feedback_id) is None
    assert await store.game_problem_feedback_delivery.list_deliveries(feedback_id) == []
    assert finished == []
    await bus.cleanup()


async def test_auto_push_success_writes_row_and_event(store: Any) -> None:
    bus = EventBus()
    finished: List[GameProblemFeedbackDeliveryPayload] = []

    async def _capture(event_name: str, payload: GameProblemFeedbackDeliveryPayload, source: str) -> None:
        del event_name, source
        finished.append(payload)

    bus.on(CoreEvents.GAME_PROBLEM_FEEDBACK_DELIVERY_FINISHED, _capture, GameProblemFeedbackDeliveryPayload)
    poster = FakePoster()
    _service(store, bus, poster)
    feedback_id = await _seed_feedback(
        store,
        intent="在岸边水线钓 4 条鱼",
        observed="fish 两次都以 STUCK 提前结束",
        kind="unexpected",
    )

    await _emit_recorded(bus, feedback_id)
    await bus.cleanup()

    # 消息三段式：抬头带类型标签，想做成与实际原样带入
    assert len(poster.calls) == 1
    assert poster.calls[0]["group_target"] == "group-123"
    assert poster.calls[0]["content"] == (
        f'【问题反馈 #{feedback_id}｜表现不对劲｜完整证据在管理后台"问题反馈"页】'
        "想做成：在岸边水线钓 4 条鱼 实际：fish 两次都以 STUCK 提前结束"
    )

    # 结果行：推成一行
    rows = await store.game_problem_feedback_delivery.list_deliveries(feedback_id)
    assert len(rows) == 1
    row = rows[0]
    assert (row.channel, row.success, row.error, row.issue_url) == ("maigo_group", True, "", "")

    # 结束事件：七字段全对，时刻与结果行同值
    assert len(finished) == 1
    payload = finished[0]
    assert payload.live_session_id == 0
    assert payload.feedback_id == feedback_id
    assert payload.channel == "maigo_group"
    assert payload.success is True
    assert payload.error == ""
    assert payload.issue_url == ""
    assert payload.timestamp_ms == row.created_at_ms


async def test_unknown_channel_alias_writes_failure_row_and_event(store: Any) -> None:
    bus = EventBus()
    finished: List[GameProblemFeedbackDeliveryPayload] = []

    async def _capture(event_name: str, payload: GameProblemFeedbackDeliveryPayload, source: str) -> None:
        del event_name, source
        finished.append(payload)

    bus.on(CoreEvents.GAME_PROBLEM_FEEDBACK_DELIVERY_FINISHED, _capture, GameProblemFeedbackDeliveryPayload)
    poster = FakePoster(targets={})
    service = _service(store, bus, poster)
    feedback_id = await _seed_feedback(store, intent="想挖到铁矿", observed="附近没有铁矿")

    row = await service.push_to_group(feedback_id)
    await bus.wait_until_drained()
    await bus.cleanup()

    assert poster.calls == []
    assert row is not None and row.success is False
    assert row.error == f"频道别名未登记：{CHANNEL_ALIAS}"
    assert len(finished) == 1
    assert finished[0].success is False and finished[0].error == row.error


async def test_post_rejected_uses_peer_error_verbatim(store: Any) -> None:
    bus = EventBus()
    poster = FakePoster(results=[{"ok": False, "error": "通路退回：冷却中，稍后再发"}])
    service = _service(store, bus, poster)
    feedback_id = await _seed_feedback(store, intent="想挖到铁矿", observed="附近没有铁矿")

    row = await service.push_to_group(feedback_id)
    await bus.wait_until_drained()
    await bus.cleanup()

    assert row is not None and row.success is False
    assert row.error == "通路退回：冷却中，稍后再发"


async def test_post_exception_writes_failure_without_raising(store: Any) -> None:
    bus = EventBus()
    poster = FakePoster(results=[RuntimeError("连接断了")])
    service = _service(store, bus, poster)
    feedback_id = await _seed_feedback(store, intent="想挖到铁矿", observed="附近没有铁矿")

    row = await service.push_to_group(feedback_id)
    await bus.wait_until_drained()
    await bus.cleanup()

    assert row is not None and row.success is False
    assert row.error == "推送时出错：RuntimeError: 连接断了"


async def test_missing_feedback_logs_warning_and_writes_nothing(store: Any) -> None:
    bus = EventBus()
    poster = FakePoster()
    service = _service(store, bus, poster)

    assert await service.push_to_group(999) is None
    assert poster.calls == []
    await bus.cleanup()


async def test_manual_resend_writes_another_row_and_records_do_not_interfere(store: Any) -> None:
    bus = EventBus()
    finished: List[GameProblemFeedbackDeliveryPayload] = []

    async def _capture(event_name: str, payload: GameProblemFeedbackDeliveryPayload, source: str) -> None:
        del event_name, source
        finished.append(payload)

    bus.on(CoreEvents.GAME_PROBLEM_FEEDBACK_DELIVERY_FINISHED, _capture, GameProblemFeedbackDeliveryPayload)
    poster = FakePoster()
    service = _service(store, bus, poster)
    first_id = await _seed_feedback(store, intent="想挖到铁矿", observed="附近没有铁矿")
    second_id = await _seed_feedback(store, intent="想造个房子", observed="材料不够")

    first_row = await service.push_to_group(first_id)
    second_row = await service.push_to_group(second_id)
    resent_row = await service.push_to_group(first_id, manual=True)
    await bus.wait_until_drained()
    await bus.cleanup()

    # 手动重发与自动推送走同一路径：同一记录多一行，各自带自己的回执与事件；
    # 同一毫秒内连续投递时两行时刻可以相同，不能拿墙钟唯一性当隔离判据
    assert first_row is not None and second_row is not None and resent_row is not None
    first_rows = await store.game_problem_feedback_delivery.list_deliveries(first_id)
    second_rows = await store.game_problem_feedback_delivery.list_deliveries(second_id)
    assert len(first_rows) == 2 and len(second_rows) == 1
    assert resent_row.id != first_row.id
    assert resent_row.success is True
    assert [row.id for row in first_rows] == [first_row.id, resent_row.id]
    assert [row.id for row in second_rows] == [second_row.id]
    assert [payload.feedback_id for payload in finished] == [first_id, second_id, first_id]
    assert [payload.timestamp_ms for payload in finished] == [
        first_row.created_at_ms,
        second_row.created_at_ms,
        resent_row.created_at_ms,
    ]
    assert first_rows[0].feedback_id == first_id and first_rows[1].feedback_id == first_id
    assert second_rows[0].feedback_id == second_id


def test_build_group_message_falls_back_to_raw_kind_for_unknown_kind() -> None:
    message = build_group_message(feedback_id=1, kind="other", intent="想做 A", observed="结果是 B")
    assert message.startswith('【问题反馈 #1｜other｜完整证据在管理后台"问题反馈"页】')


@pytest.mark.parametrize(
    "kind, label",
    [("blocked", "想做但做不成"), ("unexpected", "表现不对劲")],
)
def test_build_group_message_uses_kind_label(kind: str, label: str) -> None:
    message = build_group_message(feedback_id=5, kind=kind, intent="想做 A", observed="结果是 B")
    assert message == ("【问题反馈 #5｜" + label + '｜完整证据在管理后台"问题反馈"页】想做成：想做 A 实际：结果是 B')


class FakeIssueCreator:
    """假 issue 创建器：可预设返回（或异常），并记录收到的调用。"""

    def __init__(self, results: Optional[List[Any]] = None, error: Optional[Exception] = None) -> None:
        self._results = list(results) if results is not None else []
        self._error = error
        self.calls: List[Dict[str, str]] = []

    async def create_issue(self, *, repo: str, title: str, body: str) -> tuple[bool, str]:
        self.calls.append({"repo": repo, "title": title, "body": body})
        if self._error is not None:
            raise self._error
        if not self._results:
            return (True, "https://github.com/owner/repo/issues/1")
        return self._results.pop(0)


def _issue_service(store: Any, bus: EventBus, issue_creator: FakeIssueCreator) -> ProblemFeedbackPushService:
    return ProblemFeedbackPushService(
        event_bus=bus,
        delivery_repo=store.game_problem_feedback_delivery,
        feedback_repo=store.game_problem_feedback,
        issue_creator=issue_creator,
        maigo_group_channel="",
    )


async def _capture_finished(bus: EventBus) -> List[GameProblemFeedbackDeliveryPayload]:
    finished: List[GameProblemFeedbackDeliveryPayload] = []

    async def _capture(event_name: str, payload: GameProblemFeedbackDeliveryPayload, source: str) -> None:
        del event_name, source
        finished.append(payload)

    bus.on(CoreEvents.GAME_PROBLEM_FEEDBACK_DELIVERY_FINISHED, _capture, GameProblemFeedbackDeliveryPayload)
    return finished


async def test_create_github_issue_success_writes_row_and_event(store: Any) -> None:
    bus = EventBus()
    finished = await _capture_finished(bus)
    creator = FakeIssueCreator(results=[(True, "https://github.com/owner/repo/issues/7")])
    service = _issue_service(store, bus, creator)
    feedback_id = await _seed_feedback(store, intent="想挖到铁矿", observed="附近没有铁矿")

    row = await service.create_github_issue(feedback_id, repo="owner/repo", title="标题", body="正文")
    await bus.wait_until_drained()
    await bus.cleanup()

    assert creator.calls == [{"repo": "owner/repo", "title": "标题", "body": "正文"}]
    assert row is not None
    assert (row.channel, row.success, row.error, row.issue_url) == (
        "github_issue",
        True,
        "",
        "https://github.com/owner/repo/issues/7",
    )
    assert len(finished) == 1
    payload = finished[0]
    assert payload.feedback_id == feedback_id
    assert payload.channel == "github_issue"
    assert payload.success is True
    assert payload.error == ""
    assert payload.issue_url == "https://github.com/owner/repo/issues/7"
    assert payload.timestamp_ms == row.created_at_ms


async def test_create_github_issue_failure_writes_failure_row(store: Any) -> None:
    bus = EventBus()
    finished = await _capture_finished(bus)
    creator = FakeIssueCreator(results=[(False, "gh 退出码 1：仓库不存在")])
    service = _issue_service(store, bus, creator)
    feedback_id = await _seed_feedback(store, intent="想挖到铁矿", observed="附近没有铁矿")

    row = await service.create_github_issue(feedback_id, repo="owner/repo", title="标题", body="正文")
    await bus.wait_until_drained()
    await bus.cleanup()

    assert row is not None
    assert (row.channel, row.success, row.error, row.issue_url) == (
        "github_issue",
        False,
        "gh 退出码 1：仓库不存在",
        "",
    )
    assert len(finished) == 1
    assert finished[0].success is False and finished[0].error == row.error


async def test_record_issue_url_writes_success_row(store: Any) -> None:
    bus = EventBus()
    finished = await _capture_finished(bus)
    creator = FakeIssueCreator()
    service = _issue_service(store, bus, creator)
    feedback_id = await _seed_feedback(store, intent="想挖到铁矿", observed="附近没有铁矿")

    row = await service.record_issue_url(feedback_id, issue_url="https://github.com/owner/repo/issues/9")
    await bus.wait_until_drained()
    await bus.cleanup()

    assert creator.calls == []  # 贴回地址不碰 gh
    assert row is not None
    assert (row.channel, row.success, row.error, row.issue_url) == (
        "github_issue",
        True,
        "",
        "https://github.com/owner/repo/issues/9",
    )
    assert len(finished) == 1
    assert finished[0].issue_url == "https://github.com/owner/repo/issues/9"


async def test_github_methods_return_none_for_missing_record(store: Any) -> None:
    bus = EventBus()
    finished = await _capture_finished(bus)
    creator = FakeIssueCreator()
    service = _issue_service(store, bus, creator)

    assert await service.create_github_issue(999, repo="owner/repo", title="标题", body="正文") is None
    assert await service.record_issue_url(999, issue_url="https://github.com/owner/repo/issues/1") is None
    assert creator.calls == []
    assert await store.game_problem_feedback_delivery.list_deliveries(999) == []
    await bus.wait_until_drained()
    await bus.cleanup()
    assert finished == []
