"""提示词不教已被 Mod 删除的能力与宿主专用工具。

Mod 删掉了 wait 能力（站着等条件没有看头，也没有超时），提示词与直播策略
技能里都不能再教它（退役能力名单守护）；events 事件流只给宿主读、不注册给
模型，系统提示词正文不把它写成模型可用的工具或信息来源，两处工具对照
（系统提示词技能目录段、直播策略技能）也不能再列它；
工具调用边界与笔记口径的三处一致性（提示词↔工具说明↔技能）保留在这里。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

from src.agents.minecraft.skill_support import SkillSupport
from src.agents.minecraft.state import MinecraftAgentState
from src.agents.minecraft.tools import build_notebook_spec
from src.modules.logging import get_logger
from src.modules.prompts import get_prompt_manager, reset_prompt_manager
from src.modules.skills import SkillLibrary

_SKILL = Path(__file__).parents[2] / "src" / "agents" / "minecraft" / "skills" / "streaming" / "streaming_policy.md"


async def _no_flush() -> None:
    """目录段拼接不吸收回复，冲刷回调给空实现占位。"""
    return None


# 注册给模型的 MaiCraft 工具全名；宿主专用的 maicraft_events 不在其中
_MODEL_VISIBLE_MAICRAFT_TOOLS = ("maicraft_observe", "maicraft_lookup", "maicraft_execute", "maicraft_goal")


def _game_prompt() -> str:
    reset_prompt_manager()
    try:
        return get_prompt_manager().render("amaidesu_minecraft_agent")
    finally:
        reset_prompt_manager()


def test_game_prompt_does_not_teach_the_removed_wait_ability() -> None:
    """提示词不再教 wait 能力，改指 timer 与 sleep。"""
    game = _game_prompt()
    assert "能力 `wait`" not in game
    assert "`sleep`" in game


def test_skill_policy_does_not_teach_the_removed_wait_ability() -> None:
    """直播策略技能里同样不留已删除的 wait 能力。"""
    text = _SKILL.read_text(encoding="utf-8")
    assert "`wait`" not in text


def test_removed_wait_tool_is_not_taught_anywhere() -> None:
    """minecraft_wait 已移除：游戏侧提示词不得再教它（话轮结束即让出，无需工具）。"""
    game = _game_prompt()
    assert "minecraft_wait" not in game


def test_game_prompt_covers_station_registration_and_three_way_memory_tool_boundaries() -> None:
    """提示词明确箱式加工站登记流程及 minecraft_rules / minecraft_notebook / minecraft_skill 三分边界。"""
    game = _game_prompt()
    assert 'remember(operation="station")' in game
    assert "minecraft_rules" in game
    assert "minecraft_notebook" in game
    assert "minecraft_skill" in game
    assert "scope=world" in game and "scope=global" in game


def test_notebook_boundary_excludes_changing_numbers_across_prompt_tool_and_skill() -> None:
    """笔记只写跨批次还成立的信息：提示词、笔记工具说明、直播策略技能三处口径保持一致。"""
    # 三处在 §5 人设话语改写中统一为对"你"的表述
    changing_numbers = "背包里现在有多少、身上穿的装备、你此刻在哪、血量多少"
    game = _game_prompt()
    assert "只写跨批次之后还站得住的信息" in game and changing_numbers in game and "当场 `observe(self)`" in game

    description = build_notebook_spec().description
    assert "只写跨批次之后还站得住的信息" in description and changing_numbers in description

    assert changing_numbers in _SKILL.read_text(encoding="utf-8")


def _catalog_section_text(tmp_path: Path) -> str:
    """带本地技能库的技能目录段全文；目录段只在有技能可读时拼入系统提示词。"""
    (tmp_path / "chop_trees.md").write_text(
        "---\nname: chop_trees\ndescription: chop guide\nagents: [minecraft]\ncategory: survival\n---\nbody\n",
        encoding="utf-8",
    )
    library = SkillLibrary()
    library.register_scan_root(tmp_path)
    library.load_all()

    async def _no_tool(name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        del arguments
        return {"ok": True, "data": {"echo": name}}

    support = SkillSupport(
        skills=library,
        agent_name="minecraft",
        state=MinecraftAgentState(),
        logger=get_logger("test_minecraft_prompt_rules"),
        maicraft_ready=lambda: True,
        mcp_client=lambda: None,
        execute_tool=_no_tool,
        absorb_reply=lambda name, arguments, observation: None,
        flush_self_chats=_no_flush,
    )
    return support.catalog_section()


def test_skill_catalog_mapping_has_no_host_only_events(tmp_path: Path) -> None:
    """系统提示词技能目录段的工具对照只列注册给模型的四个工具，不列宿主专用的 maicraft_events。"""
    section = _catalog_section_text(tmp_path)
    assert "maicraft_events" not in section
    for name in _MODEL_VISIBLE_MAICRAFT_TOOLS:
        assert name in section


def test_skill_policy_mapping_has_no_host_only_events() -> None:
    """直播策略技能的工具对照只列注册给模型的四个工具，不列宿主专用的 maicraft_events。"""
    text = _SKILL.read_text(encoding="utf-8")
    assert "maicraft_events" not in text
    for name in _MODEL_VISIBLE_MAICRAFT_TOOLS:
        assert name in text


def test_game_prompt_does_not_advertise_host_only_events() -> None:
    """events 只给宿主读、不注册给模型，系统提示词不得把它写成模型可用的工具或信息来源。"""
    assert "events" not in _game_prompt()
