"""工厂构造参数与依赖清单契约：factory 从 AgentDeps 字段派生 StreamerAgent 参数包字段。

各派生清单（``_STREAMER_SERVICE_DEPS_FIELDS`` / ``_STREAMER_SPEECH_DEPS_FIELDS`` /
``_STREAMER_REPO_FIELDS``）里的名字必须同时是 AgentDeps 的字段（仓储清单对应
``_DATABASE_REPO_FIELDS`` 的键）与对应参数包的字段，否则派生出的 kwargs 会在
构造期静默缺参或多参。
"""

from __future__ import annotations

from dataclasses import fields as dataclass_fields

from src.agents.streamer.constructor_params import (
    StreamerRepos,
    StreamerServices,
    StreamerSpeechChain,
)
from src.modules.agents.deps import AgentDeps
from src.modules.agents.factory import (
    _DATABASE_REPO_FIELDS,
    _STREAMER_REPO_FIELDS,
    _STREAMER_SERVICE_DEPS_FIELDS,
    _STREAMER_SPEECH_DEPS_FIELDS,
)


def _pack_field_names(pack_cls: type) -> set[str]:
    return {field.name for field in dataclass_fields(pack_cls)}  # type: ignore[arg-type]


def test_streamer_service_deps_fields_exist_on_deps_and_pack() -> None:
    deps_field_names = {field.name for field in dataclass_fields(AgentDeps)}
    missing_on_deps = set(_STREAMER_SERVICE_DEPS_FIELDS) - deps_field_names
    assert not missing_on_deps, (
        f"_STREAMER_SERVICE_DEPS_FIELDS 引用了 AgentDeps 不存在的字段: {sorted(missing_on_deps)}"
    )
    missing_on_pack = set(_STREAMER_SERVICE_DEPS_FIELDS) - _pack_field_names(StreamerServices)
    assert not missing_on_pack, (
        f"_STREAMER_SERVICE_DEPS_FIELDS 引用了 StreamerServices 不存在的字段: {sorted(missing_on_pack)}"
    )


def test_streamer_speech_deps_fields_exist_on_deps_and_pack() -> None:
    deps_field_names = {field.name for field in dataclass_fields(AgentDeps)}
    missing_on_deps = set(_STREAMER_SPEECH_DEPS_FIELDS) - deps_field_names
    assert not missing_on_deps, f"_STREAMER_SPEECH_DEPS_FIELDS 引用了 AgentDeps 不存在的字段: {sorted(missing_on_deps)}"
    missing_on_pack = set(_STREAMER_SPEECH_DEPS_FIELDS) - _pack_field_names(StreamerSpeechChain)
    assert not missing_on_pack, (
        f"_STREAMER_SPEECH_DEPS_FIELDS 引用了 StreamerSpeechChain 不存在的字段: {sorted(missing_on_pack)}"
    )


def test_streamer_repo_fields_exist_on_database_mapping_and_pack() -> None:
    missing_on_mapping = set(_STREAMER_REPO_FIELDS) - set(_DATABASE_REPO_FIELDS)
    assert not missing_on_mapping, (
        f"_STREAMER_REPO_FIELDS 在 _DATABASE_REPO_FIELDS 没有对应仓储: {sorted(missing_on_mapping)}"
    )
    missing_on_pack = set(_STREAMER_REPO_FIELDS) - _pack_field_names(StreamerRepos)
    assert not missing_on_pack, f"_STREAMER_REPO_FIELDS 引用了 StreamerRepos 不存在的字段: {sorted(missing_on_pack)}"
