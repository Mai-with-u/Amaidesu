"""背包读数并入尾部状态通道（WaitingMixin）与开局资料时效标注的单元测试。

只测 mixin 逻辑本身：用最小桩对象承载（真实 Agent 的装配与 e2e 行为见 wiring 测试）。
"""

from __future__ import annotations

from typing import Any, Dict, List

from src.agents.minecraft.agent_waiting import WaitingMixin
from src.agents.minecraft.context import opening_message


class _AgentStub(WaitingMixin):
    """只装尾部状态通道用到的属性的最小桩。"""

    def __init__(self, *, in_lead_mode: bool) -> None:
        self._in_lead_mode = in_lead_mode
        self._commitment_ledger_cache: Dict[str, Any] = {}
        self._shown_commitment_ledger: Dict[str, Any] = {}
        self._known_places_cache: Dict[str, Any] = {}
        self._shown_known_places: Dict[str, Any] = {}
        self._inventory_readings_cache: Dict[str, Any] = {}
        self._shown_inventory_readings: Dict[str, Any] = {}
        self._inventory_readings_dirty: bool = False
        self._shown_context: Dict[str, Any] = {}


def test_note_inventory_readings_extracts_item_counts_ignoring_durability() -> None:
    """背包读数只取物品名与数量，不带耐久与无关字段；缺失数量按"?"记。"""
    agent = _AgentStub(in_lead_mode=True)
    agent._note_inventory_readings(
        {
            "inventory": [
                {"item": "minecraft:bread", "count": 5},
                {"item": "minecraft:iron_pickaxe", "count": 1, "dur": 12},
                {"item": "minecraft:unknown_item"},
                {"not_an_item": True},
                "garbage",
            ]
        }
    )
    assert agent._inventory_readings_cache == {
        "minecraft:bread": 5,
        "minecraft:iron_pickaxe": 1,
        "minecraft:unknown_item": "?",
    }
    assert agent._inventory_readings_dirty is True


def test_note_inventory_readings_no_dirty_when_same_as_shown() -> None:
    agent = _AgentStub(in_lead_mode=True)
    agent._shown_inventory_readings = {"minecraft:bread": 5}
    agent._note_inventory_readings({"inventory": [{"item": "minecraft:bread", "count": 5}]})
    assert agent._inventory_readings_dirty is False


def test_note_inventory_readings_ignores_non_list_payload() -> None:
    agent = _AgentStub(in_lead_mode=True)
    agent._note_inventory_readings({"inventory": None})
    agent._note_inventory_readings({})
    assert agent._inventory_readings_cache == {}
    assert agent._inventory_readings_dirty is False


def test_lead_tail_state_appends_changed_inventory_and_never_touches_head() -> None:
    """读数变化时在尾部追加一条 [当前任务状态]，既有消息原样不动。"""
    agent = _AgentStub(in_lead_mode=True)
    messages: List[Dict[str, Any]] = [{"role": "system", "content": "系统提示词"}, {"role": "user", "content": "指令"}]
    agent._note_inventory_readings({"inventory": [{"item": "minecraft:bread", "count": 5}]})
    agent._append_lead_tail_state_if_changed(messages)

    assert len(messages) == 3
    tail = messages[-1]
    assert tail["role"] == "user"
    assert tail["content"].startswith("[当前任务状态]")
    assert '"inventory":{"minecraft:bread":5}' in tail["content"]
    # 已展示读数同步、脏标记清零
    assert agent._shown_inventory_readings == {"minecraft:bread": 5}
    assert agent._inventory_readings_dirty is False
    # 前部消息纹丝不动
    assert messages[0] == {"role": "system", "content": "系统提示词"}
    assert messages[1] == {"role": "user", "content": "指令"}


def test_lead_tail_state_skips_when_readings_unchanged() -> None:
    """读数没变不追加，避免每轮塞重复消息。"""
    agent = _AgentStub(in_lead_mode=True)
    agent._shown_inventory_readings = {"minecraft:bread": 5}
    agent._note_inventory_readings({"inventory": [{"item": "minecraft:bread", "count": 5}]})
    messages: List[Dict[str, Any]] = [{"role": "system", "content": "系统提示词"}]
    agent._append_lead_tail_state_if_changed(messages)
    assert len(messages) == 1


def test_lead_tail_state_skips_when_not_in_lead_mode() -> None:
    agent = _AgentStub(in_lead_mode=False)
    agent._note_inventory_readings({"inventory": [{"item": "minecraft:bread", "count": 5}]})
    messages: List[Dict[str, Any]] = [{"role": "system", "content": "系统提示词"}]
    agent._append_lead_tail_state_if_changed(messages)
    assert len(messages) == 1


def test_seed_shown_readings_prevents_append_right_after_opening() -> None:
    """开局资料里已带全量背包：种子后读数未变就不追加尾部状态；再变化才追加。"""
    agent = _AgentStub(in_lead_mode=True)
    agent._note_inventory_readings({"inventory": [{"item": "minecraft:bread", "count": 5}]})
    agent._seed_shown_inventory_readings()
    messages: List[Dict[str, Any]] = [{"role": "system", "content": "系统提示词"}]
    agent._append_lead_tail_state_if_changed(messages)
    assert len(messages) == 1

    # 吃掉面包后再读：读数变化触发追加
    agent._note_inventory_readings({"inventory": [{"item": "minecraft:bread", "count": 3}]})
    agent._append_lead_tail_state_if_changed(messages)
    assert len(messages) == 2
    assert '"inventory":{"minecraft:bread":3}' in messages[-1]["content"]


def test_opening_message_carries_freshness_note_in_head_part() -> None:
    """开局资料在生成时就带时效标注，且与来历说明同段写在消息开头（折叠保留消息开头时标注随之保留）。"""
    msg = opening_message([("maicraft_observe", {"what": "self"}, {"ok": True, "data": {"health": 20}})])
    assert msg["role"] == "user"
    parts = [part["text"] for part in msg["content"]]
    assert len(parts) == 2
    assert parts[0].startswith("[开局资料]")
    assert "[时效说明] 以下是开播时刻代读的现场快照" in parts[0]
    assert "随之后的行动变化" in parts[0]
    assert all("时效说明" not in part for part in parts[1:])
