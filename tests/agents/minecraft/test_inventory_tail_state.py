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
        self._shown_commitment_ledger: Dict[str, Any] = {}
        self._known_places_cache: Dict[str, Any] = {}
        self._shown_known_places: Dict[str, Any] = {}
        self._inventory_readings_cache: Dict[str, Any] = {}
        self._shown_inventory_readings: Dict[str, Any] = {}
        self._inventory_readings_dirty: bool = False
        self._shown_context: Dict[str, Any] = {}
        # _current_task_context / _restate_if_swallowed 依赖的最小成员
        self._task_instructions: List[str] = []
        self._task_steps: int = 0
        self._interaction_only: bool = False
        self._fold_enabled: bool = False
        self._mc_state = _McStateStub()
        self._goal_records = _GoalRecordsStub()
        self._creatures = _CreaturesStub()
        self._food_taken = _ViewStub()
        self._others_things = _ViewStub()
        self._social_rules = _ViewStub()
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
    def format_recent_human_lines(self) -> str:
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


def test_seed_marks_dirty_so_next_tail_state_carries_inventory() -> None:
    """开局代读后置脏：第二步起的尾部任务状态就带权威背包，头部代读值被折叠丢掉也不丢读数。"""
    agent = _AgentStub(in_lead_mode=True)
    agent._note_inventory_readings({"inventory": [{"item": "minecraft:bread", "count": 5}]})
    agent._seed_shown_inventory_readings()
    assert agent._inventory_readings_dirty is True

    messages: List[Dict[str, Any]] = [{"role": "system", "content": "系统提示词"}]
    agent._append_lead_tail_state_if_changed(messages)
    assert len(messages) == 2
    assert '"inventory":{"minecraft:bread":5}' in messages[-1]["content"]
    assert agent._inventory_readings_dirty is False


def test_seed_with_empty_cache_does_not_mark_dirty() -> None:
    """代读没拿到背包读数（如游戏未就绪）时不置脏，尾部状态不追加空读数。"""
    agent = _AgentStub(in_lead_mode=True)
    agent._seed_shown_inventory_readings()
    assert agent._inventory_readings_dirty is False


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


def test_restate_after_fold_carries_inventory_and_blocks_tail_duplicate() -> None:
    """折叠吞掉尾部任务状态后补回的那份自带背包读数，且尾部通道不会紧接着重复追加同一份。"""
    agent = _AgentStub(in_lead_mode=True)
    agent._task_instructions = ["去挖点木头"]
    agent._note_inventory_readings({"inventory": [{"item": "minecraft:bread", "count": 5}]})
    # 尾部通道先把这份读数发出去（模拟折叠前的那条任务状态）
    messages: List[Dict[str, Any]] = [{"role": "system", "content": "系统提示词"}]
    agent._append_lead_tail_state_if_changed(messages)
    assert len(messages) == 2

    # 模拟折叠把这条任务状态正文折掉
    before = agent._state_texts(messages)
    messages[-1]["content"] = "[已折叠 b1 …]"
    agent._restate_if_swallowed(messages, before)
    assert len(messages) == 3
    assert '"inventory":{"minecraft:bread":5}' in messages[-1]["content"]
    # 补发即对齐已展示读数：尾部通道不再重复追加
    assert agent._shown_inventory_readings == {"minecraft:bread": 5}
    assert agent._inventory_readings_dirty is False
    tail_count = len(messages)
    agent._append_lead_tail_state_if_changed(messages)
    assert len(messages) == tail_count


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
