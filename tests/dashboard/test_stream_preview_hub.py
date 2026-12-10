"""StreamPreviewHub 测试：缓冲 + 合帧推送 + 生命周期。"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

from src.modules.dashboard.stream_preview import StreamPreviewHub
from tests.config.helpers import wait_until


def _make_hub(flush_interval_ms: int = 20, buffer_max: int = 100):
    ws = MagicMock()
    ws.broadcast_stream = AsyncMock(return_value=1)
    hub = StreamPreviewHub(ws, flush_interval_ms=flush_interval_ms, buffer_max=buffer_max)
    return hub, ws


def _delta(round_id="round_1", phase="planner", step=1, seq=1, text="想"):
    return {"round_id": round_id, "phase": phase, "step": step, "seq": seq, "text_delta": text}


async def test_deltas_batched_into_single_stream_message():
    """flush 窗口内的多条 delta 合帧为一条流消息批量推送。"""
    hub, ws = _make_hub(flush_interval_ms=20)
    hub.on_thinking_delta(**_delta(seq=1, text="想"))
    hub.on_thinking_delta(**_delta(seq=2, text="了"))
    hub.on_thinking_delta(**_delta(phase="replyer", step=1, seq=3, text="说"))

    # 轮询到 flush 循环完成一次推送这一确定性信号
    await wait_until(lambda: ws.broadcast_stream.await_count == 1, what="flush 循环合帧推送")

    ws.broadcast_stream.assert_awaited_once()
    stream_type, data = ws.broadcast_stream.await_args.args
    assert stream_type == "thinking.delta"
    assert [d["text_delta"] for d in data["deltas"]] == ["想", "了", "说"]
    await hub.stop()


async def test_flush_loop_exits_when_idle_and_restarts_on_new_delta():
    """空闲后 flush 循环退出（无泄漏 task）；新 delta 到达重新惰性启动。"""
    hub, ws = _make_hub(flush_interval_ms=20)
    hub.on_thinking_delta(**_delta(seq=1))
    await asyncio.sleep(0.1)
    first_task = hub._flush_task

    # 轮询到 flush 循环空闲退出（task 置空或已完成）这一确定性信号
    await wait_until(
        lambda: first_task is None or first_task.done() or hub._flush_task is None, what="flush 循环空闲退出"
    )
    # 空闲退出：task 置空或已完成
    assert first_task is None or first_task.done() or hub._flush_task is None

    hub.on_thinking_delta(**_delta(seq=2))
    assert hub._flush_task is not None
    # 轮询到重启后的第二次推送这一确定性信号
    await wait_until(lambda: ws.broadcast_stream.await_count == 2, what="新 delta 重新触发推送")
    assert ws.broadcast_stream.await_count == 2
    await hub.stop()


async def test_buffer_overflow_drops_oldest():
    """缓冲超限丢最旧（deque maxlen 语义）。"""
    hub, ws = _make_hub(flush_interval_ms=5000, buffer_max=3)
    for seq in range(1, 6):
        hub.on_thinking_delta(**_delta(seq=seq, text=f"t{seq}"))
    # 手动触发一次 flush（不等长窗口）
    batch = []
    while hub._buffer:
        batch.append(hub._buffer.popleft())
    assert [d["seq"] for d in batch] == [3, 4, 5]
    await hub.stop()


async def test_stop_discards_pending_and_ignores_new_deltas():
    """stop 后残余缓冲丢弃，新 delta 被忽略。"""
    hub, ws = _make_hub(flush_interval_ms=5000)
    hub.on_thinking_delta(**_delta(seq=1))
    await hub.stop()
    hub.on_thinking_delta(**_delta(seq=2))
    assert ws.broadcast_stream.await_count == 0


async def test_push_failure_is_swallowed():
    """推送异常吞掉（best-effort），flush 循环不崩。"""
    hub, ws = _make_hub(flush_interval_ms=20)
    ws.broadcast_stream = AsyncMock(side_effect=Exception("ws down"))
    hub.on_thinking_delta(**_delta(seq=1))
    # 轮询到推送尝试发生（异常在循环内吞掉）这一确定性信号
    await wait_until(lambda: ws.broadcast_stream.await_count == 1, what="推送失败被吞掉后循环继续")
    ws.broadcast_stream.assert_awaited_once()
    await hub.stop()


async def test_end_flushes_deltas_first_then_end_frame():
    """结束标记先把此前的增量整批推完，再单独推结束帧（顺序契约）。"""
    hub, ws = _make_hub(flush_interval_ms=20)
    hub.on_thinking_delta(**_delta(seq=1, text="想"))
    hub.on_thinking_delta(**_delta(seq=2, text="了"))
    hub.on_thinking_end(round_id="round_1", phase="planner", step=1)

    await wait_until(lambda: ws.broadcast_stream.await_count == 2, what="增量批与结束帧先后推送")

    calls = ws.broadcast_stream.await_args_list
    assert [call.args[0] for call in calls] == ["thinking.delta", "thinking.end"]
    assert [d["text_delta"] for d in calls[0].args[1]["deltas"]] == ["想", "了"]
    assert calls[1].args[1] == {"round_id": "round_1", "phase": "planner", "step": 1}
    await hub.stop()


async def test_end_alone_starts_flush_loop():
    """结束标记自身能拉起 flush 循环（可能没有后续增量）。"""
    hub, ws = _make_hub(flush_interval_ms=20)
    hub.on_thinking_end(round_id="round_1", phase="replyer", step=1)

    # end 前没有积累增量：不推空 delta 帧，只单独推 end 帧
    await wait_until(lambda: ws.broadcast_stream.await_count == 1, what="end 独立拉起的推送")
    stream_type, data = ws.broadcast_stream.await_args.args
    assert stream_type == "thinking.end"
    assert data == {"round_id": "round_1", "phase": "replyer", "step": 1}
    await hub.stop()


async def test_end_dropped_before_ws_attached():
    """ws 未绑定（attach_ws 前）时结束标记与增量同语义：缓冲照常、推送跳过、缓冲清空。"""
    ws = MagicMock()
    ws.broadcast_stream = AsyncMock(return_value=1)
    hub = StreamPreviewHub(None, flush_interval_ms=20)
    hub.on_thinking_end(round_id="round_1", phase="planner", step=1)
    await wait_until(lambda: hub._flush_task is None or hub._flush_task.done(), what="flush 循环空跑退出")
    ws.broadcast_stream.assert_not_awaited()
    assert not hub._buffer
    await hub.stop()
