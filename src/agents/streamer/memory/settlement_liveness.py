"""下播整理模型调用的活性信号：流式增量计数、面板进度文案刷新与并发阶段聚合状态。

模型不给总进度，"还在跑"只能靠流式输出的增量证明：这里记录最近一次收到增量的时刻、
思考与正文的累计字数和正文末端文字，供两个刷新协程周期写成面板进度文案。单步调用与
多笔并发调用各有一个刷新协程；时间流逝按注入时钟算，测试能把时间握在手里。
运行时不反向 import settle（依赖方向单向，settle → 本模块）。
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, List, Optional, Protocol, Sequence, TypeVar

# 模型整理阶段刷新面板进度文案的间隔（秒）：文案只报已过秒数、已输出字数与最近一次输出的时刻，
# 不报百分比——模型不给进度，报百分比就是编的
_LIVENESS_REFRESH_INTERVAL_S = 2.0
# 浮层实时输出预览带的文字尾巴长度（字符）：最近输出过长的正文只留末端，预览滚动刷新
_OUTPUT_TAIL_CHARS = 80

T = TypeVar("T")


class ProgressReporter(Protocol):
    """整理进度上报口（后台任务面板用）：text 必带；模型调用期间另带输出信号。

    output_chars / output_tail 只由模型调用的刷新协程填（流式正文字数与文字尾巴），
    其余上报点走默认值，把上一次调用留下的尾巴清掉。
    """

    async def __call__(self, text: str, *, output_chars: int = 0, output_tail: str = "") -> None: ...


@dataclass
class _LivenessState:
    """一次模型调用期间的活性记录：最近一次收到输出增量的时刻（毫秒；0 表示还没收到）。

    reasoning_chars / content_chars 分别累计思考与正文的流式增量字数，content_tail 滚动
    保留正文末端若干字符——字数与尾巴是模型不给总量时仅有的真实进度信号。
    """

    last_activity_ms: int = 0
    reasoning_chars: int = 0
    content_chars: int = 0
    content_tail: str = ""


@dataclass
class _ParallelLivenessState:
    """并发模型调用期间的聚合活性状态：记录整体完成数、仍在跑的步骤名与汇总吐字活性。"""

    total_calls: int
    done_calls: int = 0
    active_labels: List[str] = field(default_factory=list)
    liveness: _LivenessState = field(default_factory=_LivenessState)


def _format_parallel_headline(active_labels: Sequence[str], done_calls: int, total_calls: int) -> str:
    """生成并发整理阶段的顶部进度文案：反映当前仍在跑的步骤与整体已完成笔数。"""
    if not active_labels:
        return f"模型整理已完成（{done_calls}/{total_calls}）"
    lead = active_labels[0]
    if total_calls > 1:
        return f"{lead}等 {total_calls} 笔并行中（已完成 {done_calls}/{total_calls}）"
    return f"{lead}（已完成 {done_calls}/{total_calls}）"


def _supports_kwarg(fn: Any, kwarg_name: str) -> bool:
    """探测目标可调用对象是否接受指定关键字参数（含 ``**kwargs``），避免给窄签名测试替身传参报错。"""
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in signature.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or (
            param.name == kwarg_name
            and param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        ):
            return True
    return False


def _make_delta_recorder(state: _LivenessState, clock: Callable[[], int]) -> Callable[[str, str], None]:
    """模型输出增量回调：记下"刚刚出过字"与累计字数、正文尾巴，文案由刷新协程写。"""

    def _on_delta(kind: str, text_delta: str) -> None:
        if not text_delta:
            return
        state.last_activity_ms = int(clock())
        if kind == "content":
            state.content_chars += len(text_delta)
            state.content_tail = (state.content_tail + text_delta)[-_OUTPUT_TAIL_CHARS:]
        elif kind == "reasoning":
            state.reasoning_chars += len(text_delta)

    return _on_delta


async def _tick_parallel_liveness(
    parallel_state: _ParallelLivenessState, progress: ProgressReporter, clock: Callable[[], int]
) -> None:
    """周期刷新并发模型整理阶段的整体进度文案：并发摘要打头，汇总活性信号跟后。"""
    started_ms = int(clock())
    state = parallel_state.liveness
    while True:
        now_ms = int(clock())
        idle_s = max(0, (now_ms - state.last_activity_ms) // 1000) if state.last_activity_ms else 0
        if state.content_chars:
            phase = f"模型输出中（已 {state.content_chars} 字，最后活动 {idle_s}s 前）"
        elif state.reasoning_chars:
            phase = f"模型思考中（已 {state.reasoning_chars} 字，最后活动 {idle_s}s 前）"
        else:
            elapsed_s = max(0, (now_ms - started_ms) // 1000)
            phase = f"模型整理中（已 {elapsed_s} 秒）"
        tail = " ".join(state.content_tail.split())
        headline = _format_parallel_headline(
            parallel_state.active_labels, parallel_state.done_calls, parallel_state.total_calls
        )
        await progress(f"{headline} · {phase}", output_chars=state.content_chars, output_tail=tail)
        await asyncio.sleep(_LIVENESS_REFRESH_INTERVAL_S)


async def _tick_liveness(
    state: _LivenessState, progress: ProgressReporter, label: str, clock: Callable[[], int]
) -> None:
    """周期刷新单步模型整理阶段的进度文案：步骤标签打头，模型阶段与真实信号跟后。

    阶段文案按收到的增量分流：出过正文报"模型输出中（已 N 字）"，只出过思考报
    "模型思考中（已 N 字）"，什么都没出报"模型整理中（已 N 秒）"。刷新节奏按真实
    时间走（面板要看的是"过了多久"），文案里的秒数按注入时钟算，这样测试能把
    时间流逝握在手里。
    """
    started_ms = int(clock())
    while True:
        now_ms = int(clock())
        idle_s = max(0, (now_ms - state.last_activity_ms) // 1000) if state.last_activity_ms else 0
        if state.content_chars:
            phase = f"模型输出中（已 {state.content_chars} 字，最后活动 {idle_s}s 前）"
        elif state.reasoning_chars:
            phase = f"模型思考中（已 {state.reasoning_chars} 字，最后活动 {idle_s}s 前）"
        else:
            elapsed_s = max(0, (now_ms - started_ms) // 1000)
            phase = f"模型整理中（已 {elapsed_s} 秒）"
        tail = " ".join(state.content_tail.split())
        await progress(f"{label} · {phase}", output_chars=state.content_chars, output_tail=tail)
        await asyncio.sleep(_LIVENESS_REFRESH_INTERVAL_S)


async def _call_with_liveness(
    *,
    label: str,
    progress: ProgressReporter,
    live: bool,
    call: Callable[[Optional[Callable[[str, str], None]]], Awaitable[T]],
    clock: Callable[[], int],
) -> T:
    """跑一次模型调用，调用期间持续刷新面板进度文案。

    ``call`` 收到增量回调（可能为 None）后发起调用。模型不给总量，只给"还在跑"、
    "最近一次输出是什么时候"与"已输出多少字"三件事，文案因此写成
    "第 N 笔/共 M 笔：步骤 · 模型输出中（已 N 字，最后活动 Xs 前）"的形态，
    不给百分比——报了也是编的。调用结束后把文案还原成纯步骤标签：字数与
    输出尾巴只属于调用期间，不能留着一句不再刷新的活性时间戳冒充还在跑。
    """
    if not live:
        return await call(None)
    state = _LivenessState()
    ticker = asyncio.create_task(_tick_liveness(state, progress, label, clock))
    try:
        return await call(_make_delta_recorder(state, clock))
    finally:
        ticker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await ticker
        await progress(label)
