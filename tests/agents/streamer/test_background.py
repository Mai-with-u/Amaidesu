"""BackgroundMaintainer 单元测试——一句话话题摘要

- ``_parse_summary``：纯文本 / 代码围栏 / 旧 JSON 契约兼容 / 只取首行 / 截长
- ``_summarize_topic``：弹幕 + 时间窗 SC 进摘要输入；摘要写进 RoomState；
  不再从摘要循环里提取观众事实，也不再投递画像任务

主播自己的记忆（场次档案 / 观众画像）在收播时生成，测试见
``tests/agents/streamer/test_streamer_memory.py``。
"""

from __future__ import annotations

import asyncio
from typing import Any, List, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agents.streamer.background import BackgroundMaintainer
from src.agents.streamer.config import StreamerBackgroundConfig
from src.agents.streamer.room_state import RoomState
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.streamer import StreamerAudienceTopicSummaryPayload
from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.models.chat import LiveChatMessage, SuperChatRecord
from tests.agents.streamer.helpers import stub_prompt


def _make_maintainer(
    *,
    llm_response: str = "观众在聊考试",
    llm_success: bool = True,
    danmaku_texts: Optional[List[str]] = None,
    sc_messages: Optional[List[str]] = None,
    event_bus: Optional[EventBus] = None,
) -> tuple[BackgroundMaintainer, MagicMock]:
    """构造带 mock LLM / mock 仓储的 BackgroundMaintainer（摘要链路全通）。

    弹幕与 SC 内容可自定义；默认 2 条弹幕 + 1 条 SC（合计 3 条，满足
    摘要的最少观众发言下限）。
    """
    room_state = MagicMock()
    rs_snap = MagicMock()
    rs_snap.heat = "low"
    rs_snap.topics = []
    room_state.get_snapshot = MagicMock(return_value=rs_snap)
    room_state.last_message_ms = None

    llm = MagicMock()
    response = MagicMock()
    response.ok = llm_success
    response.success = llm_success
    response.content = llm_response
    llm.generate = AsyncMock(return_value=response)

    prompt_manager = MagicMock()
    prompt_manager.render = MagicMock(return_value="PROMPT")

    session_manager = MagicMock()
    session_manager.resolve_pk = AsyncMock(return_value=1)

    chat_repo = MagicMock()
    # 读面按真实契约模型返回（消费方取模型字段）
    texts = danmaku_texts if danmaku_texts is not None else ["下周要考试了", "复习不过来了"]
    chat_repo.list_recent_live_chat = AsyncMock(
        return_value=[
            LiveChatMessage(
                id=i + 1,
                live_session_id=1,
                timestamp_ms=100 + i,
                sender_role="viewer",
                message_type="danmaku",
                message_id=f"m{i + 1}",
                sender_name=f"观众{i}",
                sender_id=f"u{i}",
                platform="bilibili",
                content=text,
            )
            for i, text in enumerate(texts)
        ]
    )
    sc_texts = sc_messages if sc_messages is not None else ["加油"]
    chat_repo.list_super_chats_since = AsyncMock(
        return_value=[
            SuperChatRecord(
                id=i + 1,
                live_session_id=1,
                timestamp_ms=200 + i,
                message_id=f"s{i + 1}",
                user_name=f"观众乙{i}",
                user_id=f"u{i}",
                platform="bilibili",
                message=text,
            )
            for i, text in enumerate(sc_texts)
        ]
    )

    maintainer = BackgroundMaintainer(
        config=StreamerBackgroundConfig(summary_interval_ms=1000),
        room_state=room_state,
        llm_service=llm,
        chat_repo=chat_repo,
        session_manager=session_manager,
        event_bus=event_bus,
        prompt_manager=prompt_manager,
    )
    return maintainer, llm


class TestParseSummary:
    def test_plain_sentence(self) -> None:
        maintainer, _ = _make_maintainer()
        assert maintainer._parse_summary("观众在聊下周的考试") == "观众在聊下周的考试"

    def test_markdown_fence_and_quotes_stripped(self) -> None:
        maintainer, _ = _make_maintainer()
        assert maintainer._parse_summary("```\n「在聊新皮肤」\n```") == "在聊新皮肤"

    def test_legacy_json_contract_tolerated(self) -> None:
        """模型偶尔仍按旧契约输出 JSON：只取 summary 值，facts 忽略。"""
        maintainer, _ = _make_maintainer()
        raw = '{"summary": "在聊考试", "facts": [{"message_id": "m1", "fact": "x"}]}'
        assert maintainer._parse_summary(raw) == "在聊考试"

    def test_first_line_only_and_capped(self) -> None:
        maintainer, _ = _make_maintainer()
        assert maintainer._parse_summary("第一句\n第二句解释") == "第一句"
        assert len(maintainer._parse_summary("长" * 300)) == 80


class TestSummarizeTopic:
    @pytest.mark.asyncio
    async def test_summary_written_to_room_state(self) -> None:
        """摘要写进 RoomState；输入同时含弹幕与时间窗内的 SC。"""
        maintainer, llm = _make_maintainer(llm_response="观众在聊考试")
        await maintainer._summarize_topic(now_ms=10_000)

        maintainer._room_state.set_topic_summary.assert_called_with("观众在聊考试", now_ms=10_000)
        prompt = llm.generate.await_args.args[0]
        assert "下周要考试了" in prompt
        assert "发送 SC：加油" in prompt

    @pytest.mark.asyncio
    async def test_no_profile_task_enqueued(self) -> None:
        """摘要循环不再投递画像任务——常客印象改在收播时整理。"""
        maintainer, _ = _make_maintainer(llm_response='{"summary": "在聊考试", "facts": []}')
        await maintainer._summarize_topic(now_ms=10_000)
        assert maintainer._compress_queue.empty()

    @pytest.mark.asyncio
    async def test_llm_failure_keeps_previous_summary(self) -> None:
        """LLM 失败 → 不写摘要、不推进摘要时刻（下轮重试）。"""
        maintainer, _ = _make_maintainer(llm_success=False)
        await maintainer._summarize_topic(now_ms=10_000)
        maintainer._room_state.set_topic_summary.assert_not_called()
        assert maintainer._last_summary_ms == 0


class TestTopicSummaryEvent:
    """摘要落地后的观众话题摘要事件（streamer.audience_topic_summary）。

    事件经真实 EventBus 订阅捕获并用 wait_until_drained() 等派发落地；
    发布失败不得影响摘要生成与落库主链。
    """

    async def test_success_publishes_event_with_text(self) -> None:
        """摘要成功后发事件：文本 = 摘要句，场次归属 = 解析到的场次。"""
        bus = EventBus(enable_stats=False)
        received: List[StreamerAudienceTopicSummaryPayload] = []

        async def _capture(event_name: str, payload: StreamerAudienceTopicSummaryPayload, source: str) -> None:
            received.append(payload)

        bus.on(CoreEvents.STREAMER_AUDIENCE_TOPIC_SUMMARY, _capture, StreamerAudienceTopicSummaryPayload)
        maintainer, _ = _make_maintainer(event_bus=bus)

        await maintainer._summarize_topic(now_ms=10_000)
        await bus.wait_until_drained()

        assert len(received) == 1
        assert received[0].text == "观众在聊考试"
        assert received[0].live_session_id == 1
        assert received[0].updated_ms == 10_000

    async def test_clear_path_publishes_empty_text(self) -> None:
        """无观众弹幕的清空路径同样发事件，text 为空串（前端据此回空态）。"""
        bus = EventBus(enable_stats=False)
        received: List[StreamerAudienceTopicSummaryPayload] = []

        async def _capture(event_name: str, payload: StreamerAudienceTopicSummaryPayload, source: str) -> None:
            received.append(payload)

        bus.on(CoreEvents.STREAMER_AUDIENCE_TOPIC_SUMMARY, _capture, StreamerAudienceTopicSummaryPayload)
        maintainer, _ = _make_maintainer(danmaku_texts=[], sc_messages=[], event_bus=bus)

        await maintainer._summarize_topic(now_ms=10_000)
        await bus.wait_until_drained()

        assert len(received) == 1
        assert received[0].text == ""

    async def test_publish_failure_does_not_break_summary_chain(self) -> None:
        """事件发布抛异常只降级：摘要照常写进 RoomState、摘要时刻照常推进。"""

        class _BrokenBus:
            async def emit(self, *_args: Any, **_kwargs: Any) -> None:
                raise RuntimeError("总线不可用")

        maintainer, _ = _make_maintainer(event_bus=_BrokenBus())

        await maintainer._summarize_topic(now_ms=10_000)

        maintainer._room_state.set_topic_summary.assert_called_with("观众在聊考试", now_ms=10_000)
        assert maintainer._last_summary_ms == 10_000


class TestSummaryRetryBackoff:
    """摘要失败退避：退避窗口内门控不放行，等待时长逐次翻倍封顶，成功后清零。"""

    @pytest.mark.asyncio
    async def test_failure_blocks_gate_until_retry_after(self) -> None:
        """失败一次后，退避窗口内不投递任务；窗口过后恢复放行。"""
        maintainer, _ = _make_maintainer(llm_success=False)
        await maintainer._summarize_topic(now_ms=10_000)
        assert maintainer._summary_retry_after_ms == 15_000

        await maintainer._maybe_summarize(now_ms=14_999)
        assert maintainer._compress_queue.empty()

        await maintainer._maybe_summarize(now_ms=15_000)
        assert maintainer._compress_queue.qsize() == 1

    @pytest.mark.asyncio
    async def test_backoff_doubles_and_caps(self) -> None:
        """连续失败时退避按 5→10→20→40→80→120 秒翻倍，之后封顶 120 秒。"""
        maintainer, _ = _make_maintainer(llm_success=False)
        expected_waits = [5_000, 10_000, 20_000, 40_000, 80_000, 120_000, 120_000]
        now_ms = 10_000
        for wait in expected_waits:
            await maintainer._summarize_topic(now_ms=now_ms)
            assert maintainer._summary_retry_after_ms == now_ms + wait
            now_ms = maintainer._summary_retry_after_ms

    @pytest.mark.asyncio
    async def test_success_resets_backoff(self) -> None:
        """一次成功后退避时刻与等待时长都清零，下次失败重新从基础值起算。"""
        maintainer, _ = _make_maintainer(llm_success=False)
        await maintainer._summarize_topic(now_ms=10_000)
        assert maintainer._summary_retry_backoff_ms == 10_000

        maintainer2, _ = _make_maintainer(llm_success=True)
        assert maintainer2._summary_retry_backoff_ms == 5_000
        await maintainer2._summarize_topic(now_ms=10_000)
        assert maintainer2._summary_retry_after_ms == 0
        assert maintainer2._summary_retry_backoff_ms == 5_000
        assert maintainer2._last_summary_ms == 10_000


class TestSummaryQueueDedup:
    """队列去重：已有待消费的摘要任务时，门控不重复入队。"""

    @pytest.mark.asyncio
    async def test_pending_task_prevents_duplicate_enqueue(self) -> None:
        maintainer, _ = _make_maintainer(llm_response="观众在聊考试")
        await maintainer._maybe_summarize(now_ms=10_000)
        assert maintainer._compress_queue.qsize() == 1
        assert maintainer._summary_pending is True

        await maintainer._maybe_summarize(now_ms=50_000)
        assert maintainer._compress_queue.qsize() == 1

    @pytest.mark.asyncio
    async def test_pending_cleared_after_consumption(self) -> None:
        """任务被压缩 worker 消费完复位待办标记，门控可再次放行。"""
        maintainer, _ = _make_maintainer(llm_response="观众在聊考试")
        await maintainer._maybe_summarize(now_ms=10_000)
        maintainer._running = True
        loop_task = asyncio.create_task(maintainer._compress_loop())
        try:
            while maintainer._summary_pending:
                await asyncio.sleep(0)
        finally:
            maintainer._running = False
            loop_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await loop_task

        assert maintainer._compress_queue.empty()
        await maintainer._maybe_summarize(now_ms=50_000)
        assert maintainer._compress_queue.qsize() == 1


class TestSummaryMinMessages:
    """观众发言太少不调模型：弹幕 + 付费留言合计不足 3 条时保留原摘要。"""

    @pytest.mark.asyncio
    async def test_too_few_messages_skips_llm_and_keeps_summary(self) -> None:
        maintainer, llm = _make_maintainer(danmaku_texts=["第一条"], sc_messages=["好棒"])
        await maintainer._summarize_topic(now_ms=10_000)
        llm.generate.assert_not_called()
        maintainer._room_state.set_topic_summary.assert_not_called()

    @pytest.mark.asyncio
    async def test_minimum_reached_calls_llm(self) -> None:
        """1 条弹幕 + 2 条 SC 合计 3 条，达到下限，正常调用。"""
        maintainer, llm = _make_maintainer(
            llm_response="观众在聊考试",
            danmaku_texts=["第一条"],
            sc_messages=["好棒", "再来一个"],
        )
        await maintainer._summarize_topic(now_ms=10_000)
        llm.generate.assert_awaited_once()
        maintainer._room_state.set_topic_summary.assert_called_with("观众在聊考试", now_ms=10_000)

    @pytest.mark.asyncio
    async def test_failure_backoff_not_armed_by_too_few_messages(self) -> None:
        """发言不足是正常跳过而非失败：不进入退避，下轮窗口照常触发。"""
        maintainer, _ = _make_maintainer(danmaku_texts=["仅有一条"], sc_messages=[])
        await maintainer._summarize_topic(now_ms=10_000)
        assert maintainer._summary_retry_after_ms == 0
        await maintainer._maybe_summarize(now_ms=11_000)
        assert maintainer._compress_queue.qsize() == 1


class _FakeSessionManager:
    """可控场次主键解析替身，供观众数心跳与话题摘要落库测试共用。"""

    def __init__(self, pk: int | None = 777, *, raises: Exception | None = None) -> None:
        self._pk = pk
        self._raises = raises

    async def resolve_pk(self) -> int | None:
        if self._raises is not None:
            raise self._raises
        return self._pk


def _make_stats_maintainer(
    repo: MagicMock,
    session_manager: Optional[_FakeSessionManager],
    *,
    audience_total: int = 0,
) -> BackgroundMaintainer:
    room_state = RoomState()
    if audience_total:
        room_state.set_audience_total(audience_total, now_ms=1_000)
    return BackgroundMaintainer(
        StreamerBackgroundConfig(),
        room_state=room_state,
        sessions_repo=repo,
        session_manager=session_manager,
        prompt_manager=MagicMock(),
    )


@pytest.mark.parametrize("audience_total", [1234, 0], ids=["after_push", "before_any_push"])
async def test_write_live_session_persists_audience_total(audience_total: int) -> None:
    """心跳写入快照累计观看人次（推送未到过时为 0 = 未知）。"""
    repo = MagicMock()
    repo.update_live_session_stats = AsyncMock(return_value=True)
    await _make_stats_maintainer(repo, _FakeSessionManager(777), audience_total=audience_total)._write_live_session(
        now_ms=2_000
    )

    kwargs = repo.update_live_session_stats.await_args.kwargs
    # open-live 无当前在线推送，viewer_count 无数据源
    assert (kwargs["live_session_id"], kwargs["audience_total"], kwargs["viewer_count"]) == (777, audience_total, 0)


@pytest.mark.parametrize(
    "session_manager",
    [None, _FakeSessionManager(pk=None), _FakeSessionManager(raises=RuntimeError("boom"))],
    ids=["no_manager", "resolve_none", "resolve_fails"],
)
async def test_write_live_session_skips_without_session(session_manager: Optional[_FakeSessionManager]) -> None:
    """场次管理器缺失、归属解析失败或解析为 None（无进行中场次）：降级跳过，不阻断轻循环。"""
    repo = MagicMock()
    repo.update_live_session_stats = AsyncMock(return_value=True)
    await _make_stats_maintainer(repo, session_manager)._write_live_session(now_ms=2_000)
    repo.update_live_session_stats.assert_not_awaited()


async def test_persist_appends_timeline_and_refreshes_topic_snapshot(store: SQLiteDatabase) -> None:
    """话题摘要落库：timeline_summary 追加历史，topics 仅保留最新一轮快照投影。"""
    room_state = RoomState()
    room_state.set_topic_summary("占位", now_ms=1)
    maintainer = BackgroundMaintainer(
        StreamerBackgroundConfig(summary_interval_ms=60_000),
        room_state=room_state,
        sessions_repo=store.sessions,
        chat_repo=store.chat,
        topic_repo=store.topics,
        session_manager=_FakeSessionManager(777),
        prompt_manager=stub_prompt(),
    )
    await maintainer._persist_topic_snapshot("第一轮摘要", now_ms=60_000, previous_summary_ms=0)
    await maintainer._persist_topic_snapshot("第二轮摘要", now_ms=120_000, previous_summary_ms=60_000)

    timeline = await store.execute("SELECT * FROM timeline_summary ORDER BY id")
    rows = [(t["live_session_id"], t["start_ms"], t["end_ms"], t["summary"]) for t in timeline]
    assert rows == [(777, 0, 60_000, "第一轮摘要"), (777, 60_000, 120_000, "第二轮摘要")]

    (topic,) = await store.execute("SELECT * FROM topics")
    assert (topic["source"], topic["label"]) == ("summary", "第二轮摘要")
    assert topic["score"] == pytest.approx(1.0)


async def test_persist_skipped_without_topic_repo() -> None:
    """未注入 topic_repo 时静默跳过落库。"""
    maintainer = BackgroundMaintainer(
        StreamerBackgroundConfig(), room_state=RoomState(), topic_repo=None, prompt_manager=stub_prompt()
    )
    await maintainer._persist_topic_snapshot("摘要", now_ms=1_000, previous_summary_ms=0)


async def test_persist_skipped_when_resolve_pk_none() -> None:
    """resolve_pk 返回 None（无进行中场次）：跳过话题快照落库，不写任何表。"""
    topic_repo = MagicMock()
    topic_repo.insert_timeline_summary = AsyncMock()
    topic_repo.delete_session_topics = AsyncMock()
    topic_repo.insert_topic = AsyncMock()
    maintainer = BackgroundMaintainer(
        StreamerBackgroundConfig(),
        room_state=RoomState(),
        topic_repo=topic_repo,
        session_manager=_FakeSessionManager(pk=None),
        prompt_manager=stub_prompt(),
    )
    await maintainer._persist_topic_snapshot("摘要", now_ms=1_000, previous_summary_ms=0)
    topic_repo.insert_timeline_summary.assert_not_awaited()
    topic_repo.delete_session_topics.assert_not_awaited()
    topic_repo.insert_topic.assert_not_awaited()
