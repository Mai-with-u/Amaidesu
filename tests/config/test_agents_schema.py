"""Agents 配置 Schema：enabled 名单、各 Agent 子配置（类型由包内权威配置提供，中央树只引用）、UI 元数据、往返"""

from __future__ import annotations

from pathlib import Path
from typing import get_args

import pytest
from pydantic import ValidationError

from src.agents.minecraft.config import MinecraftConfig, MinecraftIdleTodoNudgeConfig, MinecraftStepPictureConfig
from src.agents.streamer.config import StreamerConfig
from src.agents.text_adv.config import TextAdvConfig
from src.modules.agents.factory import AGENT_BINDINGS
from src.modules.config.agents_schemas import AgentsConfig, AgentsRootConfig, AgentType
from src.modules.config.multi_file_loader import generate_default_configs, load_config_dir
from tests.config.helpers import read_doc


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    return tmp_path / "config"


def test_enabled_list_accepts_known_agents_only() -> None:
    assert isinstance(AgentsRootConfig().agents, AgentsConfig)
    cfg = AgentsConfig()
    assert isinstance(cfg.enabled, list) and "streamer" in cfg.enabled
    assert len(AgentsConfig(enabled=["streamer", "minecraft", "text_adv"]).enabled) == 3
    for bad in (["unknown_agent"], ["streamer", "game"]):  # [agents.game] 分类层已移除，"game" 不再是合法 Agent 名
        with pytest.raises(ValidationError):
            AgentsConfig(enabled=bad)
    with pytest.raises(ValidationError):
        AgentsConfig(game={"engine": "minecraft", "max_steps": 50})


def test_enabled_options_and_agent_type_stay_aligned_with_the_factory() -> None:
    extra = AgentsConfig.model_fields["enabled"].json_schema_extra or {}
    assert extra.get("x-options") == list(get_args(AgentType)) and "x-ui-type" not in extra  # 候选名单供下拉/多选渲染
    assert (
        set(get_args(AgentType)) == set(AGENT_BINDINGS) == {"streamer", "minecraft", "text_adv", "game_2048"}
    )  # factory 登记表键集与配置 Schema 的 Literal 双源对齐，无分类层


def test_streamer_defaults_are_the_full_package_config() -> None:
    cfg = AgentsConfig()
    streamer = cfg.streamer
    assert isinstance(streamer, StreamerConfig)  # 默认就是完整配置，确保加载器自动补齐子树
    assert streamer.persona.bot_name == "麦麦"
    assert (streamer.persona.profile_file, streamer.persona.active_outfit) == (
        "src/agents/streamer/profiles/maimai_profile.md",
        "",
    )
    assert not hasattr(streamer.persona, "audience_salutation")  # 称呼模板变量已随退役删除
    assert streamer.context.enabled is True and not hasattr(
        streamer.context, "memory_recall_long_term"
    )  # 画像按本批发言人全量注入，无条数上限
    assert (streamer.background.light_tick_ms, streamer.background.compressor.concurrency) == (5_000, 1)
    assert (streamer.background.compressor.queue_max, streamer.batch.batch_window_ms) == (100, 3_000)
    assert streamer.batch.danmaku_quiet_window_ms == 800
    assert streamer.force.force_message_types == ["super_chat", "guard", "gift"]
    assert (streamer.proactive.enabled, streamer.word_filter.enabled, streamer.command.prefix) == (True, False, "/")
    assert streamer.command.tool_mappings == []  # 工具映射表默认空：委派 mappings 不受影响
    assert streamer.thinking_stream.enabled is True
    assert streamer.lead_mode == "dynamic"
    assert (
        streamer.game_lead_idle_fallback_ms,
        streamer.game_lead_silence_nudge_ms,
        streamer.game_lead_self_wake_ms,
        streamer.game_lead_commentary_min_interval_ms,
    ) == (0, 75_000, 300_000, 8_000)
    assert streamer.game_wrapup_announcement_wait_ms == 30_000  # 收尾宣告等待上限默认 30 秒
    assert streamer.opening_planner_suppress_ms == 30_000  # 开播规划器抑制窗口默认 30 秒
    assert not hasattr(streamer, "narrative")  # 叙事回放配置已随追加式历史退役


def test_minecraft_config_comes_from_its_package_and_has_no_step_limit() -> None:
    cfg = AgentsConfig(minecraft={"events_wait_ms": 4000})
    assert isinstance(cfg.minecraft, MinecraftConfig) and cfg.minecraft.events_wait_ms == 4000
    assert "history_mode" not in MinecraftConfig().context.model_dump()
    assert "active_fold" not in MinecraftConfig().context.model_dump()

    defaults = AgentsConfig().minecraft
    assert (defaults.context.max_tokens, defaults.context.window_ratio) == (0, 0.5)  # 预算默认不封顶，按窗口比例
    with pytest.raises(ValidationError):  # 预算上限不允许负数（0 = 不封顶是合法值）
        AgentsConfig(minecraft={"context": {"max_tokens": -1}})
    assert defaults.commentary_guard_window_ms == 2000  # 默认 2 秒极短瞬态守卫窗
    assert (
        "max_steps" not in defaults.model_dump()
        and "max_steps" not in MinecraftConfig.model_json_schema()["properties"]
    )
    with pytest.raises(ValidationError):  # 旧步数键须经配置迁移清理，不能成为可编辑但不生效的参数
        AgentsConfig(minecraft={"max_steps": 50})


def test_minecraft_drawing_builder_defaults_and_constraints() -> None:
    drawing = AgentsConfig().minecraft.drawing_builder
    assert (drawing.enabled, drawing.max_validation_retries) == (True, 3)

    custom = AgentsConfig(
        minecraft={"drawing_builder": {"enabled": False, "max_validation_retries": 5}}
    ).minecraft.drawing_builder
    assert (custom.enabled, custom.max_validation_retries) == (False, 5)

    with pytest.raises(ValidationError):  # 重试上限不允许负数
        AgentsConfig(minecraft={"drawing_builder": {"max_validation_retries": -1}})


def test_minecraft_step_picture_defaults() -> None:
    """行动步画面默认开启、可默认构造；嵌套段可显式关掉，连败停拍上限可配且拒绝负数。"""
    step = AgentsConfig().minecraft.step_picture
    assert step.enabled is True
    assert step.max_consecutive_failures == 24

    custom = AgentsConfig(
        minecraft={"step_picture": {"enabled": False, "max_consecutive_failures": 3}}
    ).minecraft.step_picture
    assert custom.enabled is False
    assert custom.max_consecutive_failures == 3

    with pytest.raises(ValidationError):  # 连败停拍上限不允许负数
        AgentsConfig(minecraft={"step_picture": {"max_consecutive_failures": -1}})

    assert (
        "max_per_task" not in step.model_dump()
        and "max_per_task" not in MinecraftStepPictureConfig.model_json_schema()["properties"]
    )
    with pytest.raises(ValidationError):  # 旧按尝试计额键须经配置迁移清理，不能成为可编辑但不生效的参数
        AgentsConfig(minecraft={"step_picture": {"max_per_task": 10}})


def test_minecraft_picture_max_width_default_and_bounds() -> None:
    """画面最宽像素默认 960，可配置；低于下限或超过上限都拒绝。"""
    assert AgentsConfig().minecraft.picture.max_width == 960

    custom = AgentsConfig(minecraft={"picture": {"max_width": 640}}).minecraft.picture
    assert custom.max_width == 640

    with pytest.raises(ValidationError):
        AgentsConfig(minecraft={"picture": {"max_width": 319}})
    with pytest.raises(ValidationError):
        AgentsConfig(minecraft={"picture": {"max_width": 7681}})


def test_materialized_agents_toml_holds_drawing_builder_section(config_dir: Path) -> None:
    """首启生成的 agents.toml 直接物化出 [agents.minecraft.drawing_builder]，加载不因新段硬错。"""
    generate_default_configs(config_dir)
    doc = read_doc(config_dir, "agents.toml")
    section = doc["agents"]["minecraft"]["drawing_builder"].unwrap()
    assert section == {"enabled": True, "max_validation_retries": 3}

    load_config_dir(config_dir)  # 物化出的段必须是加载器认识的键，未知键会在这里抛 ConfigValidationError


def test_text_adv_config_comes_from_its_package() -> None:
    text_adv = AgentsConfig().text_adv
    assert isinstance(text_adv, TextAdvConfig)
    assert (text_adv.monitor_index, text_adv.region, text_adv.auto_button_xy) == (1, None, None)
    assert text_adv.keys == {"advance": "space", "skip": "ctrl", "menu": "backspace"}
    assert (text_adv.stability_sample_ms, text_adv.stability_consecutive, text_adv.stability_timeout_ms) == (
        150,
        2,
        5_000,
    )
    assert (text_adv.no_change_limit, text_adv.max_recent_screens, text_adv.game_window_title_keyword) == (20, 10, "")

    custom = AgentsConfig(text_adv={"auto_button_xy": [120, 240], "region": [0, 0, 1920, 1080]}).text_adv
    assert custom.auto_button_xy == (120, 240) and custom.region == [0, 0, 1920, 1080]


def test_model_dump_round_trip_keeps_custom_values() -> None:
    cfg = AgentsConfig(streamer={"persona": {"bot_name": "测试"}}, minecraft={"events_wait_ms": 4000})
    restored = AgentsConfig.model_validate(cfg.model_dump())
    assert restored.streamer.persona.bot_name == "测试" and restored.minecraft.events_wait_ms == 4000


class TestStreamerCommandToolMappings:
    """观众命令的工具映射表：遥控型游戏的命令直接变成一次固定工具调用。"""

    def test_tool_mappings_parse_as_list_of_tables(self):
        cfg = StreamerConfig.from_dict(
            {
                "command": {
                    "tool_mappings": [
                        {"command": "up", "tool": "game_2048_press", "arguments": {"key": "up"}},
                        {"command": "restart", "tool": "game_2048_press"},
                    ]
                }
            }
        )
        items = cfg.command.tool_mappings
        assert [(m.command, m.tool, m.arguments) for m in items] == [
            ("up", "game_2048_press", {"key": "up"}),
            ("restart", "game_2048_press", {}),
        ]

    def test_tool_mappings_default_empty_keeps_delegate_mappings_independent(self):
        cfg = StreamerConfig.from_dict({"command": {"mappings": {"come": "到主播身边来"}}})
        assert cfg.command.mappings == {"come": "到主播身边来"}
        assert cfg.command.tool_mappings == []


def test_minecraft_problem_feedback_defaults_and_toggle() -> None:
    defaults = AgentsConfig().minecraft.problem_feedback
    assert defaults.enabled is True
    assert defaults.push.maigo_group == ""

    custom = AgentsConfig(
        minecraft={"problem_feedback": {"enabled": False, "push": {"maigo_group": "dev"}}}
    ).minecraft.problem_feedback
    assert custom.enabled is False
    assert custom.push.maigo_group == "dev"


def test_materialized_agents_toml_holds_problem_feedback_section(config_dir: Path) -> None:
    """首启生成的 agents.toml 直接物化出 [agents.minecraft.problem_feedback]（含 push 子段），加载不因新段硬错。"""
    generate_default_configs(config_dir)
    doc = read_doc(config_dir, "agents.toml")
    section = doc["agents"]["minecraft"]["problem_feedback"].unwrap()
    assert section == {"enabled": True, "push": {"maigo_group": ""}}

    load_config_dir(config_dir)  # 物化出的段必须是加载器认识的键，未知键会在这里抛 ConfigValidationError


def test_minecraft_idle_todo_nudge_defaults_and_constraints() -> None:
    """空闲待办提醒默认 3 分钟阈值、5 分钟冷却；允许设为 0 关闭并拒绝负数。"""
    defaults = AgentsConfig().minecraft.idle_todo_nudge
    assert isinstance(defaults, MinecraftIdleTodoNudgeConfig)
    assert (defaults.threshold_ms, defaults.cooldown_ms) == (180_000, 300_000)

    custom = AgentsConfig(
        minecraft={"idle_todo_nudge": {"threshold_ms": 0, "cooldown_ms": 60_000}}
    ).minecraft.idle_todo_nudge
    assert (custom.threshold_ms, custom.cooldown_ms) == (0, 60_000)

    with pytest.raises(ValidationError):
        AgentsConfig(minecraft={"idle_todo_nudge": {"threshold_ms": -1}})
    with pytest.raises(ValidationError):
        AgentsConfig(minecraft={"idle_todo_nudge": {"cooldown_ms": -1}})


def test_materialized_agents_toml_holds_idle_todo_nudge_section(config_dir: Path) -> None:
    """首启生成的 agents.toml 直接物化出 [agents.minecraft.idle_todo_nudge]，加载不因新段硬错。"""
    generate_default_configs(config_dir)
    doc = read_doc(config_dir, "agents.toml")
    section = doc["agents"]["minecraft"]["idle_todo_nudge"].unwrap()
    assert section == {"threshold_ms": 180_000, "cooldown_ms": 300_000}

    load_config_dir(config_dir)
