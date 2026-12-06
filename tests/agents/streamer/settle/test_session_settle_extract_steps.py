"""下播整理的并发执行与思考强度：并行抽取步骤保序、reasoning effort 覆盖。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, List, Optional

import pytest

from src.agents.streamer.memory.settle import (
    SessionSettler,
)
from src.modules.llm.payload import Response
from src.modules.prompts import PromptManager
from src.modules.storage.database import SQLiteDatabase
from src.modules.storage.models.memory import PendingArchiveLine, SettleReport
from tests.agents.streamer.settle.helpers import ended_session, make_settler, reply, speech
from tests.modules.llm.fakes import FakeLLMManager, FakeStream, chunk, engine_with, make_openai_client, usage

# ---------------------------------------------------------------------------
# 并发执行与思考强度控制
# ---------------------------------------------------------------------------


class _BarrierParallelLLM:
    """用异步栅栏验证多笔提取真正并发进入 generate：只有全部到达栅栏才一起放行。"""

    def __init__(self, expected_parallel: int, replies: List[str]) -> None:
        self._expected = expected_parallel
        self._replies = list(replies)
        self._arrived = 0
        self._all_entered = asyncio.Event()
        self.calls: List[dict[str, Any]] = []

    async def generate(
        self,
        input: Any,
        *,
        profile: Optional[str] = None,
        system: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        on_delta: Any = None,
    ) -> Response:
        index = self._arrived
        self._arrived += 1
        self.calls.append(
            {
                "input": input,
                "profile": profile,
                "system": system,
                "reasoning_effort": reasoning_effort,
                "on_delta": on_delta,
            }
        )
        if self._arrived >= self._expected:
            self._all_entered.set()
        # 若为串行执行，这里会在第 1 笔永久卡死并触发 timeout；只有真并发才能三笔同时过栅栏
        await asyncio.wait_for(self._all_entered.wait(), timeout=3.0)
        return Response(success=True, content=self._replies[index])


class _NarrowSignatureLLM:
    """不接收 reasoning_effort 也不接收 **kwargs 的窄签名模型替身：验证能力探测不触发 TypeError。"""

    def __init__(self, replies: List[str]) -> None:
        self._replies = list(replies)
        self.call_count = 0

    async def generate(self, prompt: str, *, profile: Optional[str] = None, system: Optional[str] = None) -> Response:
        self.call_count += 1
        return Response(success=True, content=self._replies.pop(0))


async def test_settle_runs_extract_steps_in_parallel_and_preserves_downstream_order(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """archive / commitment / closure 三笔经 asyncio.gather 真正并发调用，返回后仍严格先了结旧承诺再建新承诺。"""
    session_id = await ended_session(store)
    old = await store.commitments.insert_commitment(what="修铁轨", quote="下次修铁轨", now_ms_value=100)
    assert old is not None
    await speech(
        store,
        session_id,
        "铁轨修完啦，改天去挖黑曜石",
        timestamp_ms=1_100,
        memory_refs=json.dumps([f"C#{old}"]),
    )

    llm = _BarrierParallelLLM(
        expected_parallel=3,
        replies=[
            '{"archive": [{"line": 1, "title": "把铁轨修完了", "quote": "铁轨修完啦"}]}',
            '{"commitments": [{"line": 1, "quote": "改天去挖黑曜石", "what": "去挖黑曜石", "to": "everyone",'
            ' "game": "Minecraft", "same_as": null}]}',
            '{"closed": [{"id": %d, "line": 1, "quote": "铁轨修完啦"}]}' % old,
        ],
    )
    settler = make_settler(store, llm, prompt_manager)

    assert await settler.settle_session(session_id) is True
    assert len(llm.calls) == 3
    # 默认压低思考强度，避免整理阶段单笔狂想数万字超时
    assert [call["reasoning_effort"] for call in llm.calls] == ["low", "low", "low"]
    # 下游确定性顺序：旧承诺先被认出了结，因此同一句点了旧承诺编号的新答应仍能正常登记
    closed = await store.commitments.get_commitment(commitment_id=old)
    assert closed is not None and closed.status == "closed"
    open_list = await store.commitments.list_commitments(statuses=["open"])
    assert [item.what for item in open_list] == ["去挖黑曜石"]


async def test_settle_reasoning_effort_override_and_narrow_stub_compatibility(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """reasoning_effort=None 时不覆盖档位默认值；遇到不接收该参数的窄签名替身时优雅跳过不下发。"""
    session_a = await ended_session(store, started_at_ms=1_000)
    await speech(store, session_a, "今天聊得很开心", timestamp_ms=1_100)
    llm_default = reply('{"archive": []}', '{"commitments": []}')
    settler_no_override = SessionSettler(
        sessions_repo=store.sessions,
        chat_repo=store.chat,
        commitments_repo=store.commitments,
        event_repo=store.events,
        archive_repo=store.archive,
        llm_service=llm_default,
        prompt_manager=prompt_manager,
        clock=lambda: 7_777,
        reasoning_effort=None,
    )
    assert await settler_no_override.settle_session(session_a) is True
    assert all("reasoning_effort" not in call for call in llm_default.calls)

    session_b = await ended_session(store, started_at_ms=5_000)
    await speech(store, session_b, "明天继续挖矿", timestamp_ms=5_100)
    narrow_llm = _NarrowSignatureLLM(['{"archive": []}', '{"commitments": []}'])
    settler_narrow = make_settler(store, narrow_llm, prompt_manager)
    assert await settler_narrow.settle_session(session_b) is True
    assert narrow_llm.call_count == 2


async def test_settle_respects_profile_reasoning_effort_and_falls_back_to_low_when_unset(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """未显式传构造参数时：若 model.toml 的 settle 档位已配 reasoning_effort（如 none）则尊重配置；留空时兜底 low。"""
    # 场景 1：settle 档位显式配了 reasoning_effort="none" 且指向 DeepSeek → 不被默认 low 覆盖，流式请求翻译为 thinking.disabled
    session_a = await ended_session(store, started_at_ms=1_000)
    await speech(store, session_a, "今天顺利下播啦", timestamp_ms=1_100)
    client_ds, sdk_ds = make_openai_client({"base_url": "https://api.deepseek.com"})
    sdk_ds.chat.completions.create.side_effect = [
        FakeStream([chunk(content='{"archive": []}'), chunk(usage=usage(10, 5))]),
        FakeStream([chunk(content='{"commitments": []}'), chunk(usage=usage(10, 5))]),
    ]
    async with engine_with(
        client_ds,
        {"settle": {"temperature": 0.3, "reasoning_effort": "none"}},
        base_url="https://api.deepseek.com",
    ) as manager:
        settler = make_settler(store, manager, prompt_manager)
        assert await settler.settle_session(session_a) is True
    assert sdk_ds.chat.completions.create.await_count == 2
    for call in sdk_ds.chat.completions.create.await_args_list:
        assert "reasoning_effort" not in call.kwargs
        assert call.kwargs["extra_body"] == {"thinking": {"type": "disabled"}}

    # 场景 2：settle 档位 reasoning_effort 为空串（未配置）→ 兜底透传 low 到 SDK
    session_b = await ended_session(store, started_at_ms=5_000)
    await speech(store, session_b, "明天继续造房子", timestamp_ms=5_100)
    client_low, sdk_low = make_openai_client({"base_url": "https://api.deepseek.com"})
    sdk_low.chat.completions.create.side_effect = [
        FakeStream([chunk(content='{"archive": []}'), chunk(usage=usage(10, 5))]),
        FakeStream([chunk(content='{"commitments": []}'), chunk(usage=usage(10, 5))]),
    ]
    async with engine_with(
        client_low,
        {"settle": {"temperature": 0.3, "reasoning_effort": ""}},
        base_url="https://api.deepseek.com",
    ) as manager:
        settler = make_settler(store, manager, prompt_manager)
        assert await settler.settle_session(session_b) is True
    assert [call.kwargs.get("reasoning_effort") for call in sdk_low.chat.completions.create.await_args_list] == [
        "low",
        "low",
    ]


@pytest.mark.parametrize("slow_effort", ["high", "max", "xhigh", "HIGH"])
async def test_settle_warns_once_for_slow_profile_reasoning_effort_without_overriding(
    store: SQLiteDatabase,
    prompt_manager: PromptManager,
    loguru_capture: Any,
    slow_effort: str,
) -> None:
    """settle 档位显式配置高思考慢档位（high/max/xhigh）时，单次整理仅告警一次且不篡改用户配置。"""
    session = await ended_session(store, started_at_ms=2_000)
    await speech(store, session, "今天把工坊收拾好了", timestamp_ms=2_100)
    await store.commitments.insert_commitment(
        what="下次把水车接通",
        quote="下次把水车接通",
        created_session_id=session - 1 if session > 1 else None,
        now_ms_value=1_000,
    )

    class _SlowProfileLLM(FakeLLMManager):
        def get_profile_reasoning_effort(self, profile: str) -> Optional[str]:
            return slow_effort if profile == "settle" else None

    llm = _SlowProfileLLM(
        responses=[
            Response(success=True, content='{"archive": []}'),
            Response(success=True, content='{"commitments": []}'),
            Response(success=True, content='{"closed": []}'),
        ]
    )
    settler = make_settler(store, llm, prompt_manager)
    assert await settler.settle_session(session) is True

    # 3 笔并行调用均尊重用户显式档位（不覆盖成 low），且慢档告警单次整理仅记录 1 次不刷屏
    assert len(llm.calls) == 3
    assert all("reasoning_effort" not in call for call in llm.calls)
    slow_warnings = [
        r["message"] for r in loguru_capture.records if r["level"] == "WARNING" and "高思考强度" in r["message"]
    ]
    assert len(slow_warnings) == 1
    assert slow_effort in slow_warnings[0]
    assert "停机中断" in slow_warnings[0] and "low" in slow_warnings[0]


@pytest.mark.parametrize("fast_effort", ["low", "none", ""])
async def test_settle_does_not_warn_for_fast_or_unset_reasoning_effort(
    store: SQLiteDatabase,
    prompt_manager: PromptManager,
    loguru_capture: Any,
    fast_effort: str,
) -> None:
    """settle 档位配置 low/none 或留空时不产生高思考强度告警。"""
    session = await ended_session(store, started_at_ms=3_000)
    await speech(store, session, "今天播得很开心", timestamp_ms=3_100)

    class _FastProfileLLM(FakeLLMManager):
        def get_profile_reasoning_effort(self, profile: str) -> Optional[str]:
            return fast_effort if profile == "settle" else None

    llm = _FastProfileLLM(
        responses=[
            Response(success=True, content='{"archive": []}'),
            Response(success=True, content='{"commitments": []}'),
        ]
    )
    settler = make_settler(store, llm, prompt_manager)
    assert await settler.settle_session(session) is True

    slow_warnings = [
        r["message"] for r in loguru_capture.records if r["level"] == "WARNING" and "高思考强度" in r["message"]
    ]
    assert slow_warnings == []


async def test_settle_cancel_reaps_parallel_step_tasks_cleanly(tmp_path: Path, prompt_manager: PromptManager) -> None:
    """外层取消 _extract 并发阶段时，所有在途子任务被显式取消并回收，关闭 SQLite 不会触发残留写库异常。"""
    db = SQLiteDatabase(tmp_path / "cancel_reap.db")
    await db.initialize()
    entered = 0
    all_entered = asyncio.Event()
    cancelled_count = 0
    block_forever = asyncio.Event()

    class _HangingParallelLLM:
        async def generate(self, input: Any, **kwargs: Any) -> Response:
            nonlocal entered, cancelled_count
            del input, kwargs
            entered += 1
            if entered >= 2:
                all_entered.set()
            try:
                await block_forever.wait()
            except asyncio.CancelledError:
                cancelled_count += 1
                raise
            return Response(success=True, content="{}")

    try:
        session_id = await ended_session(db)
        await speech(db, session_id, "今天来测试取消回收", timestamp_ms=1_100)
        settler = make_settler(db, _HangingParallelLLM(), prompt_manager)
        material = await settler._collect_material(
            (await db.sessions.get_live_session(live_session_id=session_id)),
            await db.chat.list_session_speech_for_settle(live_session_id=session_id),
        )
        task = asyncio.create_task(settler._extract(material))
        await asyncio.wait_for(all_entered.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # 两个并发子任务必须在外层退出前全部收到取消并完成回收
        assert cancelled_count == 2
    finally:
        await db.close()


async def test_settle_progress_correction_not_flagged_unhandled_and_feeds_closure_context(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """verdict='progress' 的更正既不会在下播报假 unhandled 告警，也会与本场已结案更正一并注入了结旧承诺上下文。"""
    s1 = await ended_session(store, started_at_ms=1_000)
    prev_chat = await speech(store, s1, "营地东门还没封顶", timestamp_ms=1_500)
    await store.sessions.apply_settlement(
        live_session_id=s1,
        settled_at_ms=2_100,
        now_ms_value=2_100,
        archive_lines=[
            PendingArchiveLine(
                text="Minecraft：营地东门还没封顶",
                quote="营地东门还没封顶",
                evidence_chat_id=int(prev_chat),
                game="Minecraft",
                in_snapshot=True,
            )
        ],
        commitments=[],
        closures=[],
        settle_report=None,
    )
    snap = await store.archive.latest_snapshot(kind="live", min_duration_ms=0)
    assert snap is not None and len(snap.lines) == 1
    arch_id = int(snap.lines[0].line.id)

    comm_open = await store.commitments.insert_commitment(
        what="补还 PlayerA 三颗钻石",
        quote="下次还你三颗钻石",
        game="Minecraft",
        created_session_id=s1,
        now_ms_value=1_600,
    )
    comm_closed = await store.commitments.insert_commitment(
        what="帮 PlayerB 修木桥",
        quote="帮你修好木桥",
        game="Minecraft",
        created_session_id=s1,
        now_ms_value=1_700,
    )
    assert comm_open is not None and comm_closed is not None

    s2 = await ended_session(store, started_at_ms=5_000_000)
    await speech(store, s2, "今天先往 PlayerA 箱子里放了两颗钻石，还差一颗下次补上", timestamp_ms=5_015_000)

    # 1. 对档案行记录一条 progress（模拟异常/边界情况）→ 不应被误判 unhandled，也不能当 drop 依据
    corr_arch_prog = await store.memory_corrections.insert_and_apply(
        live_session_id=s2,
        target_kind="archive",
        archive_line_id=arch_id,
        verdict="progress",
        summary="东门搭了一半框架",
        evidence_kind="game_receipt",
        evidence_quote="搭好框架",
        source="streamer",
        created_at_ms=14_000,
    )
    # 2. 对 comm_open 记录一条 progress（仍保持 open）
    corr_comm_prog = await store.memory_corrections.insert_and_apply(
        live_session_id=s2,
        target_kind="commitment",
        commitment_id=comm_open,
        verdict="progress",
        summary="已存进 2 颗钻石，还欠 1 颗",
        evidence_kind="game_receipt",
        evidence_quote="往 PlayerA 放的木桶存进了 2 个钻石",
        source="streamer",
        created_at_ms=15_100,
    )
    # 3. 对 comm_closed 当场结案 done（已改为 closed）
    corr_comm_done = await store.memory_corrections.insert_and_apply(
        live_session_id=s2,
        target_kind="commitment",
        commitment_id=comm_closed,
        verdict="done",
        summary="木桥已经修完并验收",
        evidence_kind="game_receipt",
        evidence_quote="木桥完工",
        source="streamer",
        created_at_ms=16_000,
    )

    llm = reply(
        '{"previous": [{"old": 1, "op": "keep"}], "archive": []}',
        '{"commitments": []}',
        '{"closed": []}',
    )
    settler = make_settler(store, llm, prompt_manager)

    assert await settler.settle_session(s2) is True

    # 了结旧承诺调用（第 3 笔）的提示词同时看见 progress 进展与本场已通过 correction 结案的承诺
    closure_prompt = str(llm.calls[2]["input"])
    assert "【本场承诺场内更正与进展" in closure_prompt
    assert f"约#{comm_open} [本场进展·仍未了结] 已存进 2 颗钻石，还欠 1 颗" in closure_prompt
    assert f"约#{comm_closed} [场内已结案·做完了] 木桥已经修完并验收" in closure_prompt

    # 三条更正全部标为 applied，不产生任何 unhandled 假告警
    corrs = {row.id: row for row in await store.memory_corrections.list_by_session(live_session_id=s2)}
    assert corrs[corr_arch_prog.id].settled_disposition == "applied"
    assert corrs[corr_comm_prog.id].settled_disposition == "applied"
    assert corrs[corr_comm_done.id].settled_disposition == "applied"

    sess2 = await store.sessions.get_live_session(live_session_id=s2)
    assert sess2 is not None
    unregistered = json.loads(sess2.settle_report)["unregistered"] if sess2.settle_report else []
    assert unregistered == []

    # comm_open 仍为 open，comm_closed 仍为 closed
    assert (await store.commitments.get_commitment(commitment_id=comm_open)).status == "open"
    assert (await store.commitments.get_commitment(commitment_id=comm_closed)).status == "closed"


async def test_settle_cross_promise_correction_visible_counted_but_no_disposition(
    store: SQLiteDatabase, prompt_manager: PromptManager
) -> None:
    """跨端约定结案留痕行：下播取料可见、计入 corrections_made 指标，但不触发承诺处置也不报 unhandled。"""
    s1 = await ended_session(store, started_at_ms=1_000)
    comm = await store.commitments.insert_commitment(
        what="帮 PlayerA 修风车",
        quote="下次帮你修风车",
        game="Minecraft",
        created_session_id=s1,
        now_ms_value=1_600,
    )
    assert comm is not None

    s2 = await ended_session(store, started_at_ms=5_000_000)
    await speech(store, s2, "风车修好啦", timestamp_ms=5_015_000)

    # 跨端约#N 结案留痕（工具结案成功后写的只记录行；N 是 MaiGO 中心编号，本地承诺表无对应行）
    await store.memory_corrections.insert_record(
        live_session_id=s2,
        target_kind="cross_promise",
        verdict="done",
        summary="风车已经修好",
        evidence_kind="self_seen",
        target_number=82,
        source="streamer",
        created_at_ms=15_000,
    )

    llm = reply(
        '{"previous": [], "archive": []}',
        '{"commitments": []}',
        '{"closed": []}',
    )
    settler = make_settler(store, llm, prompt_manager)

    assert await settler.settle_session(s2) is True

    # 取料（第 1 笔）提示词可见该留痕，且明示无需处理；了结旧承诺调用的承诺更正段不收它
    archive_prompt = str(llm.calls[0]["input"])
    assert "跨端约#82" in archive_prompt
    assert "跨端约定结案留痕（本地无对应行，无需处理）" in archive_prompt
    if len(llm.calls) > 2:
        assert "跨端约#82" not in str(llm.calls[2]["input"])

    # 处置回填为 applied（不产生 unhandled 复核告警）
    rows = await store.memory_corrections.list_by_session(live_session_id=s2)
    assert len(rows) == 1 and rows[0].settled_disposition == "applied"

    sess2 = await store.sessions.get_live_session(live_session_id=s2)
    assert sess2 is not None and sess2.settle_report is not None
    report = SettleReport.model_validate_json(sess2.settle_report)
    assert report.unregistered == []
    # 统计指标计入该留痕行
    assert report.side_effects is not None and report.side_effects.corrections_made == 1
