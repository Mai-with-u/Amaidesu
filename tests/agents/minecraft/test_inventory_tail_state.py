"""背包读数并入尾部状态通道（WaitingMixin）与开局资料时效标注的单元测试。

只测 mixin 逻辑本身：用最小桩对象承载（真实 Agent 的装配与 e2e 行为见 wiring 测试）。
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from src.agents.minecraft.agent_waiting import WaitingMixin
from src.agents.minecraft.context import opening_message


class _AgentStub(WaitingMixin):
    """只装尾部状态通道与任务状态组配用到的属性的最小桩。"""

    def __init__(self, *, in_lead_mode: bool) -> None:
        self._in_lead_mode = in_lead_mode
        self._commitment_ledger_cache: Dict[str, Any] = {}
        self._known_places_cache: Dict[str, Any] = {}
        self._inventory_readings_cache: Dict[str, Any] = {}
        # _current_task_context / _restate_if_swallowed 依赖的最小成员
        self._task_instructions: List[str] = []
        self._task_steps: int = 0
        self._interaction_only: bool = False
        self._mc_state = _McStateStub()
        self._goal_records = _GoalRecordsStub()
        self._creatures = _CreaturesStub()
        self._food_taken = _ViewStub()
        self._others_things = _ViewStub()
        self._social_rules = _ViewStub()
        from src.agents.minecraft.game_work import GameWork

        self._work = GameWork()
        self._world = _WorldStub()
        self._chat_gate = _ChatGateStub()
        self._mining_facts = _ViewStub()
        self._task_run_state = _TaskRunStateStub()


class _McStateStub:
    """_mc_state 的最小桩：todo/笔记/规矩全空。"""

    def __init__(self) -> None:
        self.todos: List[Any] = []
        self.notebook: Dict[str, Any] = {}
        self.pinned_rules: List[str] = []
        self.session_rules: List[str] = []
        self.todos_from_last_session: bool = False

    def todo_doc(self) -> Dict[str, Any]:
        return {"todos": []}


class _GoalRecordsStub:
    def all_notes_sorted(self) -> List[Any]:
        return []

    def recent_finished(self) -> List[Any]:
        return []


class _CreaturesStub:
    world_key: str = ""

    def named_view(self) -> Dict[str, Any]:
        return {}


class _ViewStub:
    """_food_taken / _others_things / _social_rules / _mining_facts 的空视图桩。"""

    def view(self, _world_key: str) -> Dict[str, Any]:
        return {}


class _WorldStub:
    def save_fields(self) -> Tuple[str, str]:
        return ("", "")


class _ChatGateStub:
    def format_recent_human_lines(self, *, include_dialogue: bool = True) -> str:
        return ""

    def merged_todo_doc(self, model_todos: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """测试桩没有宿主挂账的运营递话，原样返回模型待办。"""
        return model_todos


class _TaskRunStateStub:
    finished: bool = False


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
    assert agent._current_task_context()["inventory"] == agent._inventory_readings_cache


def test_multiple_stacks_and_missing_counts_are_not_mistaken_for_gains() -> None:
    agent = _AgentStub(in_lead_mode=True)
    agent._note_inventory_readings(
        {
            "inventory": [
                {"item": "stone", "count": 20},
                {"id": "stone", "count": 14},
                {"item": "ore", "count": 1},
                {"item": "ore"},
            ]
        }
    )
    assert agent._current_task_context()["inventory"] == {"stone": 34, "ore": "?"}


def test_note_inventory_readings_ignores_non_list_payload() -> None:
    agent = _AgentStub(in_lead_mode=True)
    agent._note_inventory_readings({"inventory": None})
    agent._note_inventory_readings({})
    assert agent._inventory_readings_cache == {}


def test_inventory_is_a_fresh_snapshot_even_when_unchanged() -> None:
    agent = _AgentStub(in_lead_mode=True)
    agent._note_inventory_readings({"inventory": [{"item": "stone", "count": 20}]})
    before = agent._current_task_context()
    assert before == agent._current_task_context()
    agent._note_inventory_readings({"inventory": [{"item": "stone", "count": 3}]})
    assert agent._current_task_context()["inventory"] == {"stone": 3}
    assert before["inventory"] == {"stone": 20}
    agent._note_inventory_readings({"inventory": []})
    assert "inventory" not in agent._current_task_context()


def test_current_task_context_carries_inventory_only_in_lead_mode_with_cache() -> None:
    """主控态且读数缓存非空时任务状态带 inventory；非主控态或空缓存不带。"""
    lead = _AgentStub(in_lead_mode=True)
    lead._note_inventory_readings({"inventory": [{"item": "minecraft:bread", "count": 5}]})
    assert lead._current_task_context()["inventory"] == {"minecraft:bread": 5}

    empty_cache = _AgentStub(in_lead_mode=True)
    assert "inventory" not in empty_cache._current_task_context()

    not_lead = _AgentStub(in_lead_mode=False)
    not_lead._note_inventory_readings({"inventory": [{"item": "minecraft:bread", "count": 5}]})
    assert "inventory" not in not_lead._current_task_context()


def test_opening_message_carries_freshness_note_in_head_part() -> None:
    """开局资料在生成时就带时效标注，且与来历说明同段写在消息开头（移出时保留消息开头，标注随之保留）。"""
    msg = opening_message([("maicraft_observe", {"what": "self"}, {"ok": True, "data": {"health": 20}})])
    assert msg["role"] == "user"
    parts = [part["text"] for part in msg["content"]]
    assert len(parts) == 2
    assert parts[0].startswith("[开局资料]")
    assert "[时效说明] 以下是开播时刻代读的现场快照" in parts[0]
    assert "随之后的行动变化" in parts[0]
    assert all("时效说明" not in part for part in parts[1:])
