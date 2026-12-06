"""build_frontend_groups 的模型用途分配视图：容器节点透传字段用途说明、用途字段的行分组齐全。

容器键（如 model.llm_profiles.planner）既是带 description 的扁平字段又是更深层
字段的父级；容器吸收该字段后必须把用途说明带到前端，且每个用途的字段都
有行分组（超时与放弃 / 生成参数 / 选择策略）。
"""

from __future__ import annotations

from typing import Any

import pytest

from src.modules.config.model_schemas import LLMProfilesConfig
from src.modules.config.webui import build_frontend_groups

# 封闭用途集合的字段名（与 LLMProfilesConfig 字段定义一一对应）
PROFILE_NAMES = [
    "minecraft",
    "minecraft_builder",
    "planner",
    "replyer",
    "settle",
    "simulator",
    "summary",
    "tts",
    "verifier",
    "vision",
]


class _FakeConfigService:
    """build_frontend_groups 只用到 main_config、base_dir 与 get_file_section。"""

    def __init__(self, main_config: dict[str, Any]) -> None:
        self.main_config = main_config
        self.base_dir = ""

    def get_file_section(self, file_stem: str, default: Any = None) -> dict:
        return default if default is not None else {}


def _iter_nodes(nodes: list[dict]) -> list[dict]:
    out: list[dict] = []
    for node in nodes:
        out.append(node)
        out.extend(_iter_nodes(node.get("children", [])))
    return out


def _model_group_fields() -> list[dict]:
    groups = build_frontend_groups(_FakeConfigService({}))["groups"]
    return next(g for g in groups if g["key"] == "model")["fields"]


@pytest.mark.parametrize("profile_name", PROFILE_NAMES)
def test_profile_container_description_matches_schema(profile_name: str) -> None:
    expected = LLMProfilesConfig.model_fields[profile_name].description
    assert expected, f"LLMProfilesConfig.{profile_name} 缺 description，测试前提不成立"

    node = next(f for f in _iter_nodes(_model_group_fields()) if f["key"] == f"model.llm_profiles.{profile_name}")
    assert node["description"] == expected


@pytest.mark.parametrize(
    ("field_key", "row"),
    [
        ("model.llm_profiles.verifier.slow_threshold_ms", "profile-timeout"),
        ("model.llm_profiles.verifier.give_up_ms", "profile-timeout"),
        ("model.llm_profiles.verifier.temperature", "profile-gen"),
        ("model.llm_profiles.verifier.reasoning_effort", "profile-gen"),
        ("model.llm_profiles.verifier.selection_strategy.name", "profile-strategy"),
        ("model.llm_profiles.verifier.selection_strategy.seed", "profile-strategy"),
    ],
)
def test_verifier_fields_have_row_layout(field_key: str, row: str) -> None:
    fields = {f["key"]: f for f in _iter_nodes(_model_group_fields())}
    assert fields[field_key]["row"] == row
