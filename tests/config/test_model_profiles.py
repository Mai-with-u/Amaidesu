"""model.toml 的 profile 与引用身份字段：用途集合封闭、引用名空白规范化、建造用途沿用游戏模型"""

import pytest
from pydantic import ValidationError

from src.modules.config.errors import ConfigValidationError
from src.modules.config.model_schemas import (
    LLMModelConfig,
    LLMProfileConfig,
    LLMProfilesConfig,
    LLMProviderConfig,
    ModelRootConfig,
)
from src.modules.config.multi_file_loader import (
    _ROOT_SCHEMAS,
    _validate_file,
    generate_default_configs,
    validate_config_updates,
)


def _base_model_raw() -> dict:
    """能通过引用校验的最小 model.toml 原始数据。"""
    return {
        "llm_providers": [{"name": "p1", "client_type": "openai", "base_url": "https://api.test/v1", "api_key": "k"}],
        "llm_models": [{"name": "m1", "model_identifier": "id-1", "api_provider": "p1"}],
        # 嵌入默认引用硅基流动条目；最小数据里没有那个条目，关掉嵌入免得引用落空
        "embedding": {"enabled": False},
        "llm_profiles": {
            name: {"model_list": ["m1"]}
            for name in ("planner", "replier", "summary", "minecraft", "vision", "simulator")
        },
    }


def test_profile_set_is_closed_and_unknown_keys_fail_with_the_key_name() -> None:
    assert set(LLMProfilesConfig().model_dump()) == {  # 缺省种子含独立建造用途，设计预算不再影响游戏决策
        "planner",
        "replier",
        "summary",
        "settle",
        "minecraft",
        "minecraft_builder",
        "vision",
        "simulator",
        "tts",
        "verifier",
    }
    assert _ROOT_SCHEMAS["model.toml"] is ModelRootConfig  # 封闭集合校验挂在 model.toml 加载路径上
    instance, _ = _validate_file("model.toml", _base_model_raw())
    assert set(instance.llm_profiles.model_dump()) == set(LLMProfilesConfig.model_fields)  # tts 缺省沿用决策模型引用

    raw = _base_model_raw()
    raw["llm_profiles"]["totally_unknown"] = {"model_list": ["m1"]}
    with pytest.raises(ValidationError, match="totally_unknown"):  # extra=forbid
        ModelRootConfig(**raw)
    with pytest.raises(ConfigValidationError, match="totally_unknown"):  # 加载期硬错并指出未知键
        _validate_file("model.toml", raw)


def test_builder_profile_follows_the_minecraft_models_unless_chosen_explicitly() -> None:
    inherited = LLMProfilesConfig(minecraft={"model_list": ["custom-game"], "temperature": 0.1})
    assert inherited.minecraft_builder.model_list == ["custom-game"]  # 用户没有 default 模型时仍引用已有游戏模型
    assert inherited.minecraft_builder.temperature != inherited.minecraft.temperature

    explicit = LLMProfilesConfig(
        minecraft={"model_list": ["game"]}, minecraft_builder={"model_list": ["designer"], "temperature": 0.9}
    )
    assert (explicit.minecraft_builder.model_list, explicit.minecraft_builder.temperature) == (["designer"], 0.9)


def test_fallback_profile_must_exist_and_must_not_cycle() -> None:
    valid = LLMProfilesConfig(
        settle={"model_list": ["settle"], "fallback_profile": " planner "},
        planner={"model_list": ["planner"]},
    )
    assert valid.settle.fallback_profile == "planner"
    with pytest.raises(ValidationError, match="未知用途档"):
        LLMProfilesConfig(settle={"model_list": ["settle"], "fallback_profile": "missing"})
    with pytest.raises(ValidationError, match="不能指向自己"):
        LLMProfilesConfig(settle={"model_list": ["settle"], "fallback_profile": "settle"})
    with pytest.raises(ValidationError, match="循环引用"):
        LLMProfilesConfig(
            summary={"model_list": ["summary"], "fallback_profile": "settle"},
            settle={"model_list": ["settle"], "fallback_profile": "summary"},
        )
    assert LLMProviderConfig().account_fault_cooldown_ms == 120_000


def test_model_entry_enabled_defaults_true_and_survives_dump_roundtrip() -> None:
    """enabled 停用开关：缺省启用（纯新增字段，存量文件由漂移写回补默认值）；序列化往返保真。"""
    assert LLMModelConfig().enabled is True
    disabled = LLMModelConfig(name="m1", api_provider="p1", enabled=False)
    assert disabled.enabled is False
    assert LLMModelConfig(**disabled.model_dump()).enabled is False


def test_disabled_model_entry_still_participates_in_reference_validation() -> None:
    """停用只是名单消费处过滤：注册表条目与名单引用照常，引用校验不因 enabled=false 豁免。"""
    raw = _base_model_raw()
    raw["llm_models"][0]["enabled"] = False
    instance, _ = _validate_file("model.toml", raw)
    assert instance.llm_models[0].enabled is False
    raw_broken = _base_model_raw()
    raw_broken["llm_models"][0]["api_provider"] = "nowhere"
    with pytest.raises(ConfigValidationError, match="nowhere"):
        _validate_file("model.toml", raw_broken)


def test_reference_identity_fields_are_stripped_but_typing_and_references_still_validate(tmp_path) -> None:
    """provider 名/模型名/api_provider/model_list 相互引用；WebUI 手输混入首尾空格会让校验报"在可用列表里却判未找到"。"""
    assert LLMProviderConfig(name="  dashscope  ").name == "dashscope"
    model = LLMModelConfig(name=" qwen-flash ", api_provider=" p1 ")
    assert (model.name, model.api_provider) == ("qwen-flash", "p1")
    assert LLMProfileConfig(model_list=[" m1 ", "m2\t"]).model_list == ["m1", "m2"]
    with pytest.raises(ValidationError):  # 非字符串原样穿透，仍由类型校验拒绝
        LLMModelConfig(api_provider=123)
    with pytest.raises(ValidationError, match="未在 llm_providers 中找到"):  # 规范化不弱化引用校验
        ModelRootConfig(
            llm_providers=[{"name": "p1", "client_type": "openai", "base_url": "https://api.test/v1"}],
            llm_models=[{"name": "m1", "model_identifier": "id-1", "api_provider": "nowhere"}],
        )

    generate_default_configs(tmp_path)  # 回归：同批新增 provider 与引用它的 model，任一侧带首尾空格均可落盘
    validate_config_updates(
        tmp_path,
        "model.toml",
        {
            "llm_providers": [
                {"name": "deepseek", "client_type": "openai", "base_url": "https://api.test/v1", "api_key": "k"},
                {"name": "dashscope ", "client_type": "openai", "base_url": "https://example/v1", "api_key": "k2"},
                # WebUI 整表提交时带上文件里已有的硅基流动条目（嵌入默认引用它）
                {"name": "siliconflow", "client_type": "openai", "base_url": "https://api.siliconflow.cn/v1"},
            ],
            "llm_models": [
                {"name": "default", "model_identifier": "id-1", "api_provider": "deepseek"},
                {
                    "name": "qwen3.8-omni-flash",
                    "model_identifier": "qwen3.8-omni-flash",
                    "api_provider": " dashscope",
                    "visual": True,
                },
            ],
        },
    )
