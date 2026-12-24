"""游戏 Agent 的 observe self 读数会作为证据事件落库，供下播核验当前持有。"""

from __future__ import annotations

from typing import Any, Dict, List

from src.modules.events.names import CoreEvents
from src.modules.events.payloads.game import GameSelfObservedPayload
from src.modules.llm.payload import Response
from tests.agents.minecraft_v1_fakes import (
    FakeMaicraft,
    ScriptLlm,
    _call,
    _reports,
    _resp,
    _wait_until,
    make_minecraft_agent,
)


def _first_observe_self_then_deliver(messages: List[Dict[str, Any]]) -> Response:
    if not any(message.get("role") == "tool" for message in messages):
        return _resp(calls=[_call("maicraft_observe", {"what": "self"}, "obs-self")])
    return _resp(calls=[_call("minecraft_report", {"kind": "delivery", "content": "看过背包了"}, "rep")])


async def test_observe_self_emits_structured_inventory_evidence() -> None:
    server = FakeMaicraft()
    server.self_view = {
        **server.self_view,
        "held": "createaddition:copper_wire",
        "inventory": [{"item": "createaddition:copper_wire", "count": 2}],
    }
    llm = ScriptLlm(_first_observe_self_then_deliver)
    agent, _llm, bus = await make_minecraft_agent(server, llm=llm)
    try:
        agent.receive_delegation(instruction="看看背包里的铜线", task_id="d-self-obs")
        await _wait_until(lambda: len(_reports(bus)) == 1)
        emitted = [
            call.args[1]
            for call in bus.emit.await_args_list
            if call.args and call.args[0] == CoreEvents.GAME_SELF_OBSERVED
        ]
        assert len(emitted) == 1
        payload = emitted[0]
        assert isinstance(payload, GameSelfObservedPayload)
        assert payload.held == "createaddition:copper_wire"
        assert payload.inventory == [
            {"item": "createaddition:copper_wire", "name": "createaddition:copper_wire", "count": 2}
        ]
    finally:
        await agent.stop()
