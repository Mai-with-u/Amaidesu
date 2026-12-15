"""下播整理的活性信号：后台任务面板进度、取料与模型阶段的超时告警。"""

from __future__ import annotations

import asyncio
from typing import Any, List

from src.agents.streamer.memory.settle import (
    SessionSettler,
)
from src.modules.background import BackgroundTaskRegistry
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.background import BackgroundTaskChangedPayload
from src.modules.events.payloads.live import LiveEndedPayload
from src.modules.llm.payload import Response
from src.modules.prompts import PromptManager
from src.modules.storage.database import SQLiteDatabase
from tests.agents.streamer.helpers import FakeRoundExecutor, make_streamer_agent
from tests.agents.streamer.settle.helpers import ended_session, make_settler, reply, speech
from tests.modules.llm.fakes import FakeLLMManager

# ---------------------------------------------------------------------------
# 后台任务登记（底栏任务面板可见性）
# ---------------------------------------------------------------------------


def _registry_with_recorder() -> tuple[BackgroundTaskRegistry, EventBus, List[BackgroundTaskChangedPayload]]:
    """装配登记处 + 真实 EventBus，收集全部 background.task.changed 载荷供断言。"""
    bus = EventBus()
    payloads: List[BackgroundTaskChangedPayload] = []

    async def record(event_name: str, payload: BackgroundTaskChangedPayload, source: str) -> None:
        payloads.append(payload)

    bus.on(CoreEvents.BACKGROUND_TASK_CHANGED, record, model_class=BackgroundTaskChangedPayload)
    return BackgroundTaskRegistry(bus), bus, payloads


async def test_settle_reports_background_task_progress(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    """整理一场：登记 → 并发整体进度（含已完成 k/N） → 完成注销；载荷始终带该任务完整现状。"""
    registry, bus, payloads = _registry_with_recorder()
    session_id = await ended_session(store)
    old = await store.commitments.insert_commitment(what="画生日贺图", quote="下播给你画张生日贺图", now_ms_value=100)
    assert old is not None
    await speech(store, session_id, "生日贺图那个我是真弄不来，跟你说声抱歉", timestamp_ms=1_100)
    llm = reply(
        '{"archive": []}',
        '{"commitments": []}',
        '{"closed": [{"id": %d, "line": 1, "quote": "生日贺图那个我是真弄不来"}]}' % old,
    )
    settler = make_settler(store, llm, prompt_manager, task_registry=registry)

    assert await settler.settle_session(session_id) is True
    await bus.wait_until_drained()

    assert payloads[0].state == "running" and payloads[0].progress_text == ""
    assert payloads[0].task_id == f"settle-{session_id}"
    assert payloads[0].title.startswith("整理场次：")
    texts = [payload.progress_text for payload in payloads]
    assert any("3 笔并行中（已完成 0/3）" in text for text in texts), texts
    assert any("已完成 1/3" in text for text in texts), texts
    assert any("已完成 2/3" in text for text in texts), texts
    assert "模型整理已完成（3/3）" in texts, texts
    assert payloads[-1].state == "finished" and payloads[-1].failure_reason is None
    assert registry.snapshot() == []  # 终态任务不留行


async def test_settle_failure_reports_failed_with_reason(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    """整理失败：面板按 failed 注销并带原因，登记处不留行（重试由下轮调度接管）。"""
    registry, bus, payloads = _registry_with_recorder()
    session_id = await ended_session(store)
    await speech(store, session_id, "下次接着讲那个鬼故事的结局")
    llm = reply("这不是 JSON")
    settler = make_settler(store, llm, prompt_manager, task_registry=registry)

    assert await settler.settle_session(session_id) is False
    await bus.wait_until_drained()

    assert payloads[-1].state == "failed"
    assert payloads[-1].failure_reason is not None
    assert registry.snapshot() == []


async def test_settle_without_registry_runs_unchanged(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    """不装配登记处（None）时整理照常跑：可见性是可选增强，不挡主流程。"""
    session_id = await ended_session(store)
    await speech(store, session_id, "下次接着讲那个鬼故事的结局")
    llm = reply('{"archive": []}', '{"commitments": []}')
    assert await make_settler(store, llm, prompt_manager).settle_session(session_id) is True


# ---------------------------------------------------------------------------
# 取料进度与模型整理阶段的活性信号
# ---------------------------------------------------------------------------


class _SlowLLM(FakeLLMManager):
    """应答前先让出事件循环的假模型：整理阶段的刷新协程因此有机会写出进度文案。

    ``emit_delta`` 为真时顺带回调一次正文增量，``emit_reasoning`` 为真时回调一次
    思考增量，模拟模型边生成边吐字。
    """

    def __init__(self, *contents: str, emit_delta: bool = False, emit_reasoning: bool = False) -> None:
        super().__init__(responses=[Response(success=True, content=content) for content in contents])
        self._emit_delta = emit_delta
        self._emit_reasoning = emit_reasoning

    async def generate(self, input: Any, **kwargs: Any) -> Response:
        on_delta = kwargs.get("on_delta")
        if on_delta is not None and self._emit_delta:
            on_delta("content", "整理中")
        if on_delta is not None and self._emit_reasoning:
            on_delta("reasoning", "想一想")
        await asyncio.sleep(0.01)
        return await super().generate(input, **kwargs)


class _JumpingClock:
    """每次取时刻都往前跳一截的假时钟：用来造出"某一步等了很久"。"""

    def __init__(self, step_ms: int) -> None:
        self._step_ms = step_ms
        self._calls = 0

    def __call__(self) -> int:
        self._calls += 1
        return 7_777 + self._calls * self._step_ms


async def test_settle_reports_material_step_progress(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    """取料逐步报进度：面板能看到"取料 k/N：步骤名"，据此区分在干活与卡住。"""
    registry, bus, payloads = _registry_with_recorder()
    session_id = await ended_session(store)
    await speech(store, session_id, "下次接着讲那个鬼故事的结局")
    llm = reply('{"archive": []}', '{"commitments": []}')
    settler = make_settler(store, llm, prompt_manager, task_registry=registry)

    assert await settler.settle_session(session_id) is True
    await bus.wait_until_drained()

    texts = [payload.progress_text for payload in payloads]
    assert "取料 0/10：读游戏玩家与游戏公屏" in texts, texts
    assert "取料 8/10：读本场游戏记录" in texts, texts
    assert "取料 9/10：读游戏社交事实" in texts, texts


async def test_settle_warns_when_material_step_is_slow(
    store: SQLiteDatabase, prompt_manager: PromptManager, loguru_capture: Any
) -> None:
    """单步取料等太久：日志点名步骤与已等待时长，运营者据此定位卡住的步骤。"""
    session_id = await ended_session(store)
    await speech(store, session_id, "下次接着讲那个鬼故事的结局")
    llm = reply('{"archive": []}', '{"commitments": []}')
    settler = SessionSettler(
        sessions_repo=store.sessions,
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        event_repo=store.events,
        archive_repo=store.archive,
        llm_service=llm,
        prompt_manager=prompt_manager,
        clock=_JumpingClock(61_000),
    )

    assert await settler.settle_session(session_id) is True

    warnings = [r["message"] for r in loguru_capture.records if r["level"] == "WARNING"]
    assert any("读游戏玩家与游戏公屏" in message and "61000" in message for message in warnings), warnings


async def test_settle_reports_model_stage_elapsed(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    """并发模型整理期间面板报并行进度摘要加已过秒数（不给百分比）：模型不提供进度，报百分比是编的。"""
    registry, bus, payloads = _registry_with_recorder()
    session_id = await ended_session(store)
    await speech(store, session_id, "下次接着讲那个鬼故事的结局")
    llm = _SlowLLM('{"archive": []}', '{"commitments": []}')
    settler = make_settler(store, llm, prompt_manager, task_registry=registry)

    assert await settler.settle_session(session_id) is True
    await bus.wait_until_drained()

    texts = [payload.progress_text for payload in payloads]
    assert "整理本场档案等 2 笔并行中（已完成 0/2） · 模型整理中（已 0 秒）" in texts, texts


async def test_settle_reports_model_output_activity(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    """模型出过字后面板改报汇总输出字数与最近活动时间：说明并发整理仍在吐字，不是卡住。"""
    registry, bus, payloads = _registry_with_recorder()
    session_id = await ended_session(store)
    await speech(store, session_id, "下次接着讲那个鬼故事的结局")
    llm = _SlowLLM('{"archive": []}', '{"commitments": []}', emit_delta=True)
    settler = make_settler(store, llm, prompt_manager, task_registry=registry)

    assert await settler.settle_session(session_id) is True
    await bus.wait_until_drained()

    texts = [payload.progress_text for payload in payloads]
    assert any("2 笔并行中（已完成 0/2） · 模型输出中（已 6 字，最后活动 0s 前）" in text for text in texts), texts
    # 输出信号随载荷一起走：面板浮层拿汇总字数与文字尾巴画实时预览
    carried = [payload for payload in payloads if payload.output_tail]
    assert carried, texts
    assert all(payload.output_chars == 6 and payload.output_tail == "整理中整理中" for payload in carried)


async def test_settle_reports_reasoning_phase(store: SQLiteDatabase, prompt_manager: PromptManager) -> None:
    """只出思考没出正文时面板报汇总思考字数：思考也在推进，不算卡住；尾巴仍为空（正文才有预览）。"""
    registry, bus, payloads = _registry_with_recorder()
    session_id = await ended_session(store)
    await speech(store, session_id, "下次接着讲那个鬼故事的结局")
    llm = _SlowLLM('{"archive": []}', '{"commitments": []}', emit_reasoning=True)
    settler = make_settler(store, llm, prompt_manager, task_registry=registry)

    assert await settler.settle_session(session_id) is True
    await bus.wait_until_drained()

    texts = [payload.progress_text for payload in payloads]
    assert any("2 笔并行中（已完成 0/2） · 模型思考中（已 6 字，最后活动 0s 前）" in text for text in texts), texts
    assert all(payload.output_chars == 0 and payload.output_tail == "" for payload in payloads)


async def test_settle_resets_panel_to_step_label_after_each_call(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """并发模型调用全部结束后文案还原为纯完成标签并清零输出预览：过期的活性时间戳不冒充还在跑。"""
    registry, bus, payloads = _registry_with_recorder()
    session_id = await ended_session(store)
    await speech(store, session_id, "下次接着讲那个鬼故事的结局")
    llm = _SlowLLM('{"archive": []}', '{"commitments": []}', emit_delta=True)
    settler = make_settler(store, llm, prompt_manager, task_registry=registry)

    assert await settler.settle_session(session_id) is True
    await bus.wait_until_drained()

    texts = [payload.progress_text for payload in payloads]
    assert "整理本场档案等 2 笔并行中（已完成 0/2）" in texts, texts
    assert "模型整理已完成（2/2）" in texts, texts
    # 完成态还原载荷不带调用期留下的输出信号
    reset_payloads = [payload for payload in payloads if payload.progress_text == "模型整理已完成（2/2）"]
    assert reset_payloads
    assert all(payload.output_chars == 0 and payload.output_tail == "" for payload in reset_payloads)


class _CleanupSignalRecorder:
    """下播记录器观察替身：在 finish_stream_end 被调用时置位事件，用于确认外层整理等待已超时放行清理。"""

    def __init__(self) -> None:
        self.cleaned = asyncio.Event()

    def set_cleanup_on_live_ended(self, enabled: bool) -> None:
        del enabled

    async def wait_writes_idle(self, timeout_ms: int) -> bool:
        del timeout_ms
        return True

    async def finish_stream_end(self, *, clear_masks: bool) -> None:
        del clear_masks
        self.cleaned.set()


class _ArchiveIndexSignalRepo:
    """包装真实 MemoryIndexRepo：当全文索引写入本场新档案行时置位事件，供测试零睡眠同步断言。"""

    def __init__(self, repo: Any) -> None:
        self._repo = repo
        self.archive_indexed = asyncio.Event()
        self.indexed_documents: List[str] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._repo, name)

    async def write_full_text(self, *, source: str, items: Any) -> int:
        written = int(await self._repo.write_full_text(source=source, items=items))
        if source == "archive" and written > 0:
            self.indexed_documents.extend(doc.document for doc, _tokens in items)
            self.archive_indexed.set()
        return written


async def test_settle_timeout_wakes_memory_indexer_when_shielded_task_commits(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """_settle_this_session 外层超时先行执行下播清理后，受 shield 保护的后台整理落库成功时仍经回调叫醒记忆索引。"""
    session_id = await ended_session(store, started_at_ms=10_000)
    await speech(store, session_id, "下次去海底神殿探险", timestamp_ms=10_500)

    gate = asyncio.Event()
    llm = FakeLLMManager(
        responses=[
            Response(
                success=True,
                content='{"archive": [{"line": 1, "title": "约好去海底神殿探险", "quote": "下次去海底神殿探险"}]}',
            ),
            Response(success=True, content='{"commitments": []}'),
        ],
        gate=gate,
    )
    bus = EventBus()
    recorder_probe = _CleanupSignalRecorder()
    index_probe = _ArchiveIndexSignalRepo(store.memory_index)
    agent = make_streamer_agent(
        {"background": {"enabled": False}, "mouth": {"enabled": False}},
        llm=llm,
        prompt=prompt_manager,
        event_bus=bus,
        round_executor=FakeRoundExecutor(),
        chat_repo=store.chat,
        sessions_repo=store.sessions,
        commitments_repo=store.commitments,
        archive_repo=store.archive,
        memory_index_repo=index_probe,
        stream_recorder=recorder_probe,
        settle_wait_ms=0,
    )
    await agent.start()
    try:
        await bus.emit(
            CoreEvents.LIVE_ENDED,
            LiveEndedPayload(
                live_session_id=session_id,
                ended_at_ms=1_810_000,
                duration_ms=1_800_000,
                kind="live",
            ),
            "test",
        )
        await asyncio.wait_for(recorder_probe.cleaned.wait(), timeout=5.0)
        await asyncio.wait_for(llm.gate_reached.wait(), timeout=5.0)
        assert index_probe.archive_indexed.is_set() is False

        gate.set()
        await asyncio.wait_for(index_probe.archive_indexed.wait(), timeout=5.0)
        assert any("约好去海底神殿探险" in doc for doc in index_probe.indexed_documents)
    finally:
        await agent.stop()
        await bus.cleanup()
