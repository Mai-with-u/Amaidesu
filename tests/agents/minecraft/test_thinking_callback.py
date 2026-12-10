"""minecraft 思考回调（WaitingMixin._build_thinking_callback）：reasoning 转发与 stream_end 翻译。

只测回调构造逻辑本身：用最小桩对象承载 mixin（真实 Agent 的装配见 wiring 测试）。
"""

from __future__ import annotations

from typing import Any, Dict, List

from src.agents.minecraft.agent_waiting import WaitingMixin


class _RecordingSink:
    def __init__(self) -> None:
        self.delta_calls: List[Dict[str, Any]] = []
        self.end_calls: List[Dict[str, Any]] = []

    def on_thinking_delta(self, *, round_id: str, phase: str, step: int, seq: int, text_delta: str) -> None:
        self.delta_calls.append(
            {"round_id": round_id, "phase": phase, "step": step, "seq": seq, "text_delta": text_delta}
        )

    def on_thinking_end(self, *, round_id: str, phase: str, step: int) -> None:
        self.end_calls.append({"round_id": round_id, "phase": phase, "step": step})


class _AgentStub(WaitingMixin):
    """只装 _thinking_sink 的最小桩：_build_thinking_callback 只读这一个属性。"""

    def __init__(self, sink: Any) -> None:
        self._thinking_sink = sink


def test_callback_forwards_reasoning_and_translates_stream_end():
    sink = _RecordingSink()
    agent = _AgentStub(sink)
    seq_box: List[int] = [0]
    callback = agent._build_thinking_callback("mc_round1", step=3, seq_box=seq_box)

    callback("reasoning", "挖矿前思考")
    callback("content", "正文丢弃")
    callback("stream_end", "")

    assert sink.delta_calls == [
        {"round_id": "mc_round1", "phase": "minecraft", "step": 3, "seq": 1, "text_delta": "挖矿前思考"}
    ]
    assert sink.end_calls == [{"round_id": "mc_round1", "phase": "minecraft", "step": 3}]
    # 结束信号不占 seq
    assert seq_box == [1]


def test_callback_returns_none_without_sink():
    agent = _AgentStub(None)
    assert agent._build_thinking_callback("mc_round1", step=1, seq_box=[0]) is None
