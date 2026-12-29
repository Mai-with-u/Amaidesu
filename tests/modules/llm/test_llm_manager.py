"""LLMManager：三层配置装配与校验、单模型重试、选模策略、跨模型故障切换、清理与档位能力出口

客户端实现登记在 _CLIENT_DISPATCH 调度表（持有类引用），替身必须 patch 调度表本身。
"""

import asyncio
from typing import Any, Dict
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.modules.config.model_schemas import LLMProfilesConfig
from src.modules.llm.bootstrap import KNOWN_PROFILE_NAMES, ProfileNames, validate_profile_binding
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads.core import CoreErrorPayload
from src.modules.llm.clients import _CLIENT_DISPATCH
from src.modules.llm.engine import (
    ERROR_ALERT_THROTTLE_MS,
    LLMManager,
    RetryConfig,
    _ACCOUNT_PROBE_LEASE_MS,
    _account_key,
)
from src.modules.llm.errors import FatalError, LLMTimeoutError, RetryableError
from src.modules.llm.payload import Response, Usage


def _ok(content: str = "Test response", model: str = "gpt-4o-mini", **kwargs: Any) -> Response:
    usage = Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    return Response(success=True, content=content, model=model, usage=usage, **kwargs)


def _backend(generate: Any = None) -> MagicMock:
    backend = MagicMock()
    backend.generate = generate or AsyncMock(return_value=_ok())
    backend.cleanup = AsyncMock()
    return backend


def _config(models: Dict[str, Any], profiles: Dict[str, Any], providers=("p1",), **provider_extra: Any) -> dict:
    """models: 名称 → model_identifier 或完整模型字段（api_provider 缺省为首个 provider）。"""
    model_list = []
    for name, spec in models.items():
        fields = {"model_identifier": spec} if isinstance(spec, str) else dict(spec)
        model_list.append({"name": name, "api_provider": providers[0], **fields})
    return {
        "llm_providers": [{"name": p, "client_type": "openai", **provider_extra} for p in providers],
        "llm_models": model_list,
        "llm_profiles": {
            name: profile if isinstance(profile, dict) else {"model_list": profile}
            for name, profile in profiles.items()
        },
    }


def _two_account_config(
    profiles: Dict[str, Any],
    *,
    cooldown_ms: int = 120_000,
    same_identifier: bool = False,
) -> dict:
    """两个独立账户（不同端点与密钥）的配置：故障切换必须跨账户才算有效冗余。"""
    return {
        "llm_providers": [
            {
                "name": "p1",
                "client_type": "openai",
                "base_url": "https://a.example/v1",
                "api_key": "key-a",
                "account_fault_cooldown_ms": cooldown_ms,
            },
            {
                "name": "p2",
                "client_type": "openai",
                "base_url": "https://b.example/v1",
                "api_key": "key-b",
                "account_fault_cooldown_ms": cooldown_ms,
            },
        ],
        "llm_models": [
            {
                "name": "m1",
                "model_identifier": "id-shared" if same_identifier else "id-m1",
                "api_provider": "p1",
            },
            {
                "name": "m2",
                "model_identifier": "id-shared" if same_identifier else "id-m2",
                "api_provider": "p2",
            },
        ],
        "llm_profiles": {
            name: profile if isinstance(profile, dict) else {"model_list": profile}
            for name, profile in profiles.items()
        },
    }


async def _setup(config: dict, *backends: MagicMock, retry: RetryConfig | None = None) -> LLMManager:
    manager = LLMManager()
    if retry is not None:
        manager._retry_config = retry
    factory = MagicMock(side_effect=list(backends)) if len(backends) > 1 else MagicMock(return_value=backends[0])
    with patch.dict(_CLIENT_DISPATCH, {"openai": factory}):
        await manager.setup(config)
    return manager


async def test_setup_builds_one_client_per_provider_and_price_table() -> None:
    config = _config(
        {
            "free": "free-model-id",
            "paid": {"model_identifier": "paid-model-id", "price_in": 1.0, "price_out": 2.0},
        },
        {"planner": ["paid"], "replier": ["free"], "vision": ["free"]},
        api_key="custom-key",
        base_url="https://custom.api.com/v1",
    )
    factory = MagicMock(return_value=_backend())
    manager = LLMManager()
    with patch.dict(_CLIENT_DISPATCH, {"openai": factory}):
        await manager.setup(config)

    # profile 维度不再各自构造 client；client 只拿 provider 配置，model 由调用方每次传入
    assert factory.call_count == 1
    client_config = factory.call_args[0][0]
    assert (client_config["api_key"], client_config["base_url"]) == ("custom-key", "https://custom.api.com/v1")
    assert "model" not in client_config
    assert list(manager._providers) == ["p1"] and len(manager._models) == 2
    assert set(manager._profiles) == {"planner", "replier", "vision"}
    assert set(manager._model_prices) == {"paid-model-id"}
    assert manager._model_prices["paid-model-id"]["price_in"] == 1.0


async def test_success_response_records_latency_breakdown_without_faking_connection() -> None:
    """成功返回带耗时分解；流式首 Token/生成可测，客户端没上报的连接耗时保持 None。"""

    async def _generate(*, request: Any, model: str, on_delta: Any = None, **kwargs: Any) -> Response:
        del request, model, kwargs
        if on_delta is not None:
            on_delta("content", "hello")
        return _ok()

    backend = _backend(_generate)
    manager = await _setup(_config({"m1": "id-m1"}, {"planner": ["m1"]}), backend)
    deltas: list[str] = []
    response = await manager.generate("hi", profile="planner", on_delta=lambda kind, text: deltas.append(kind))
    assert response.success and deltas == ["content"]
    timings = response.timings
    assert timings is not None
    assert timings["attempt_count"] == 1
    assert timings["queue_wait_ms"] >= 0
    assert timings["first_token_ms"] is not None and timings["first_token_ms"] >= 0
    assert timings["generation_ms"] is not None and timings["generation_ms"] >= 0
    assert timings["connection_ms"] is None
    assert timings["tool_wait_ms"] is None
    assert timings["total_ms"] >= timings["attempt_ms"] >= 0


@pytest.mark.parametrize(
    ("config", "match"),
    [
        (_config({"m1": "id1"}, {"planner": ["m1"]}) | {"llm_providers": []}, "llm_providers"),
        (
            _config({"m1": "id1"}, {"planner": ["m1"]})
            | {"llm_providers": [{"name": "test", "client_type": "unknown_backend"}]},
            "未注册的客户端类型",
        ),
        (
            _config({"m1": {"model_identifier": "id1", "api_provider": "nonexistent"}}, {"planner": ["m1"]}),
            "llm_models",
        ),
        (_config({"m1": "id1"}, {"planner": ["m1"]}, providers=("p1", "p1")), "重复的 provider name"),
        (_config({"m1": "id1"}, {"planner": ["nonexistent"]}), "引用未知 model"),
        (_config({"m1": "id1"}, {"planner": []}), "model_list 为空"),
        (
            _config({"m1": {"model_identifier": "id1", "enabled": False}}, {"planner": ["m1"]}),
            "全部处于停用状态",
        ),
        (
            _config({"m1": "id1"}, {"planner": {"model_list": ["m1"], "selection_strategy": {"name": "bogus"}}}),
            "selection_strategy",
        ),
    ],
)
async def test_setup_fails_fast_on_invalid_config(config: dict, match: str) -> None:
    with patch.dict(_CLIENT_DISPATCH, {"openai": MagicMock(return_value=_backend())}):
        with pytest.raises(ValueError, match=match):
            await LLMManager().setup(config)


async def test_setup_skips_disabled_models_and_keeps_registry_entry() -> None:
    """停用模型不进用途快照：名单消费处过滤，注册表索引与用途名单引用原样保留。"""
    config = _config(
        {
            "down": {"model_identifier": "id-down", "enabled": False},
            "up": "id-up",
        },
        {"planner": ["down", "up"]},
    )
    manager = await _setup(config, _backend())
    profile = manager._profiles["planner"]
    assert [m.model_name for m in profile.models] == ["up"]
    assert "down" in manager._models  # 注册表条目保留：引用计数与价格表不受停用影响


async def test_generate_with_unknown_profile_raises() -> None:
    manager = await _setup(_config({"m1": "id1"}, {"planner": ["m1"]}), _backend())
    with pytest.raises(ValueError, match="未配置"):
        await manager.generate("Test", profile="unknown_profile")


async def test_single_model_retries_until_success_or_exhaustion() -> None:
    calls = 0

    async def flaky(**kwargs):
        nonlocal calls
        calls += 1
        if calls < 3:
            raise Exception("API Error")
        return _ok("Success after retries")

    config = _config({"m1": "id1"}, {"planner": ["m1"]})
    # 默认 max_retries=3：失败 2 次后第 3 次成功
    manager = await _setup(config, _backend(flaky), retry=RetryConfig(base_delay=0.01))
    assert (await manager.generate("Test", profile="planner")).content == "Success after retries"
    assert calls == 3

    calls = 0

    async def always_fail(**kwargs):
        nonlocal calls
        calls += 1
        raise Exception("Persistent API Error")

    manager = await _setup(config, _backend(always_fail), retry=RetryConfig(max_retries=2, base_delay=0.01))
    response = await manager.generate("Test", profile="planner")
    assert response.success is False and "Persistent API Error" in response.error
    assert calls == 2  # 首次 + 1 次重试


async def test_sequential_and_balance_selection() -> None:
    backend = _backend()
    config = _config(
        {"m1": "id-m1", "m2": "id-m2"},
        {
            "planner": {"model_list": ["m1", "m2"], "selection_strategy": {"name": "sequential"}},
            "replier": {"model_list": ["m1", "m2"], "selection_strategy": {"name": "balance"}},
        },
    )
    manager = await _setup(config, backend)
    for _ in range(3):
        await manager.generate("Test", profile="planner")
    for _ in range(2):
        await manager.generate("Test", profile="replier")

    used = [c.kwargs["model"] for c in backend.generate.call_args_list]
    # sequential 始终取首位；balance 取调用最少者，并列时取靠前的
    assert used == ["id-m1"] * 3 + ["id-m1", "id-m2"]


async def test_random_selection_is_reproducible_with_seed() -> None:
    config = _config(
        {"m1": "id-m1", "m2": "id-m2", "m3": "id-m3"},
        {"planner": {"model_list": ["m1", "m2", "m3"], "selection_strategy": {"name": "random", "seed": 42}}},
    )
    chosen = []
    for _ in range(2):
        backend = _backend()
        await (await _setup(config, backend)).generate("Test", profile="planner")
        chosen.append(backend.generate.call_args.kwargs["model"])
    assert chosen[0] == chosen[1]


async def test_failover_advances_to_next_model_and_reports_all_failures() -> None:
    config = _config({"m1": "id-m1", "m2": "id-m2"}, {"planner": ["m1", "m2"]}, max_retries=0)
    calls: Dict[str, int] = {}

    async def first_fails(**kwargs):
        model = kwargs["model"]
        calls[model] = calls.get(model, 0) + 1
        if model == "id-m1":
            raise Exception("upstream error")
        return _ok("success from m2", model="id-m2")

    response = await (await _setup(config, _backend(first_fails))).generate("Test", profile="planner")
    # 引擎把响应 model 归一为引用名（m2），上游自报的标识符（id-m2）不出引擎
    assert (response.content, response.model) == ("success from m2", "m2")
    assert calls == {"id-m1": 1, "id-m2": 1}

    async def always_fail(**kwargs):
        raise Exception(f"fail-{kwargs['model']}")

    response = await (await _setup(config, _backend(always_fail))).generate("Test", profile="planner")
    assert response.success is False
    assert "全部模型失败" in response.error and "m1" in response.error and "m2" in response.error


async def test_cleanup_dedups_shared_clients_and_isolates_errors() -> None:
    shared = _backend()
    manager = await _setup(_config({"m1": "id1"}, {"planner": ["m1"], "replier": ["m1"]}), shared)
    assert manager._provider_clients["p1"] is shared
    await manager.cleanup()
    assert shared.cleanup.await_count == 1

    failing, ok = _backend(), _backend()
    failing.cleanup = AsyncMock(side_effect=Exception("Cleanup error"))
    config = _config(
        {"m1": "id1", "m2": {"model_identifier": "id2", "api_provider": "p2"}},
        {"planner": ["m1"], "replier": ["m2"]},
        providers=("p1", "p2"),
    )
    manager = await _setup(config, failing, ok)
    assert manager._provider_clients == {"p1": failing, "p2": ok}
    await manager.cleanup()
    ok.cleanup.assert_awaited_once()
    assert manager._provider_clients == {} and manager._providers == {}


def test_profile_names_closed_set() -> None:
    assert KNOWN_PROFILE_NAMES == {
        ProfileNames.PLANNER,
        ProfileNames.REPLIER,
        ProfileNames.SUMMARY,
        ProfileNames.SETTLE,
        ProfileNames.MINECRAFT,
        ProfileNames.MINECRAFT_BUILDER,
        ProfileNames.VISION,
        ProfileNames.TTS,
        ProfileNames.SIMULATOR,
        ProfileNames.VERIFIER,
    }
    assert validate_profile_binding("planner") is None
    with pytest.raises(ValueError, match="unknown"):
        validate_profile_binding("unknown")


def test_profile_names_constants_match_config_schema_fields() -> None:
    """ProfileNames 常量与配置 schema 字段双向钉死。

    常量类是手抄字面量：schema 改名/增删字段而常量没跟上，或常量抄错，
    任一方向漂移都会在此暴露（封闭集合的成员权威是 ``LLMProfilesConfig``）。
    """
    constants = {
        value for key, value in vars(ProfileNames).items() if not key.startswith("_") and isinstance(value, str)
    }
    assert constants == set(LLMProfilesConfig.model_fields)
    assert constants == KNOWN_PROFILE_NAMES


async def test_generate_audio_dispatches_with_voice_and_format() -> None:
    backend = _backend()
    audio = _ok("你好", model="qwen3-omni", audio_base64="QUJD", audio_format="wav")
    backend.generate_audio = AsyncMock(return_value=audio)
    manager = await _setup(_config({"omni": "qwen3-omni"}, {"tts": ["omni"], "summary": ["omni"]}), backend)

    # 缺省走 tts 档位；音频字段经记录往返无损
    result = await manager.generate_audio("你好", voice="Chelsie")
    assert (result.audio_base64, result.audio_format, result.content) == ("QUJD", "wav", "你好")
    kwargs = backend.generate_audio.await_args.kwargs
    assert (kwargs["model"], kwargs["voice"], kwargs["audio_format"]) == ("qwen3-omni", "Chelsie", "wav")

    assert (await manager.generate_audio("x", profile="summary", voice="Chelsie")).success is True
    # 音色缺失在进入 failover 前快速失败
    backend.generate_audio.reset_mock()
    with pytest.raises(ValueError, match="voice"):
        await manager.generate_audio("你好", voice="")
    backend.generate_audio.assert_not_awaited()


async def test_profile_capabilities_visual_and_context_window() -> None:
    """visual 取 failover 首位模型；上下文窗口取名单内已配置窗口的最小值（故障切换可能落到任一模型）。"""
    config = _config(
        {
            "vision-model": {"model_identifier": "vision-id", "visual": True, "context_window": 1_000_000},
            "small": {"model_identifier": "small-id", "context_window": 128_000},
            "unknown": "unknown-id",
        },
        {
            "planner": ["vision-model", "small", "unknown"],
            "replier": ["unknown", "vision-model"],
            "summary": ["unknown"],
        },
    )
    manager = await _setup(config, _backend())

    assert [manager.is_profile_visual(p) for p in ("planner", "replier", "no-such")] == [True, False, False]
    windows = [manager.get_profile_context_window(p) for p in ("planner", "replier", "summary", "no-such")]
    assert windows == [128_000, 1_000_000, 0, 0]


# ---------------- 运行告警：全部模型失败旁路发布 core.error ----------------


def _capture_core_error(bus: EventBus) -> list[CoreErrorPayload]:
    """收集 core.error 告警（后台扇出，断言前先 wait_until_drained）。"""
    alerts: list[CoreErrorPayload] = []

    async def _capture(event_name: str, payload: CoreErrorPayload, source: str) -> None:
        alerts.append(payload)

    bus.on(CoreEvents.CORE_ERROR, _capture, model_class=CoreErrorPayload)
    return alerts


async def _setup_with_alert_channel(config: dict, backend: MagicMock, bus: EventBus, clock: Any) -> LLMManager:
    """装配接了告警通道（event_bus + 注入时钟）的引擎。"""
    manager = LLMManager(event_bus=bus, clock=clock.now_ms)
    manager._retry_config = RetryConfig(max_retries=0)
    with patch.dict(_CLIENT_DISPATCH, {"openai": MagicMock(return_value=backend)}):
        await manager.setup(config)
    return manager


async def test_all_models_failed_emits_core_error_alert(event_bus: EventBus, fake_clock: Any) -> None:
    """全部模型失败：发布一条 core.error，message 写清 profile、尝试过的模型与原因。"""
    config = _config({"m1": "id-m1"}, {"planner": ["m1"]})
    alerts = _capture_core_error(event_bus)

    async def always_fail(**kwargs):
        raise Exception("HTTP 402 insufficient balance")

    manager = await _setup_with_alert_channel(config, _backend(always_fail), event_bus, fake_clock)
    response = await manager.generate("Test", profile="planner")
    await event_bus.wait_until_drained()

    assert response.success is False
    assert len(alerts) == 1
    message = alerts[0].message or ""
    assert "全部模型失败" in message and "planner" in message and "m1" in message and "402" in message


async def test_all_models_failed_alert_throttled_within_window(event_bus: EventBus, fake_clock: Any) -> None:
    """同类告警 5 分钟窗口内只发布第一条；拨过窗口后再次全部失败才发第二条。"""
    config = _config({"m1": "id-m1"}, {"planner": ["m1"]})
    alerts = _capture_core_error(event_bus)

    async def always_fail(**kwargs):
        raise Exception("upstream down")

    manager = await _setup_with_alert_channel(config, _backend(always_fail), event_bus, fake_clock)
    assert (await manager.generate("Test", profile="planner")).success is False
    assert (await manager.generate("Test", profile="planner")).success is False
    await event_bus.wait_until_drained()
    assert len(alerts) == 1

    fake_clock.tick(ERROR_ALERT_THROTTLE_MS)
    assert (await manager.generate("Test", profile="planner")).success is False
    await event_bus.wait_until_drained()
    assert len(alerts) == 2


async def test_failover_backup_success_does_not_alert(event_bus: EventBus, fake_clock: Any) -> None:
    """单模型失败但备胎接住：不发 core.error（只有全部模型失败才告警）。"""
    config = _config({"m1": "id-m1", "m2": "id-m2"}, {"planner": ["m1", "m2"]})
    alerts = _capture_core_error(event_bus)

    async def first_fails(**kwargs):
        if kwargs["model"] == "id-m1":
            raise Exception("upstream error")
        return _ok("success from m2", model="id-m2")

    manager = await _setup_with_alert_channel(config, _backend(first_fails), event_bus, fake_clock)
    response = await manager.generate("Test", profile="planner")
    await event_bus.wait_until_drained()

    assert response.success is True and response.model == "m2"
    assert alerts == []


# ---------------- 运行告警：账户级错误切换成功旁路发布 core.error ----------------


@pytest.mark.parametrize("status_code", [401, 402, 403])
async def test_account_error_failover_emits_core_error_alert(
    event_bus: EventBus, fake_clock: Any, status_code: int
) -> None:
    """账户级错误切换到备胎成功：发布一条 core.error，文案含状态码、失败模型与切换目标。"""
    config = _two_account_config({"planner": ["m1", "m2"]})
    alerts = _capture_core_error(event_bus)

    async def m1_account_error(**kwargs):
        if kwargs["model"] == "id-m1":
            raise FatalError("upstream rejected", status_code=status_code)
        return _ok("success from m2", model="id-m2")

    manager = await _setup_with_alert_channel(config, _backend(m1_account_error), event_bus, fake_clock)
    response = await manager.generate("Test", profile="planner")
    await event_bus.wait_until_drained()

    assert response.success is True and response.model == "m2"
    assert len(alerts) == 1
    message = alerts[0].message or ""
    assert f"HTTP {status_code}" in message
    assert "m1" in message and "已切换 m2" in message
    assert "充值" in message


async def test_fatal_400_failover_does_not_alert(event_bus: EventBus, fake_clock: Any) -> None:
    """400 参数错误切换不发账户级告警：它救不回来，最终由"全部模型失败"告警覆盖。"""
    config = _config({"m1": "id-m1", "m2": "id-m2"}, {"planner": ["m1", "m2"]})
    alerts = _capture_core_error(event_bus)

    async def m1_bad_request(**kwargs):
        if kwargs["model"] == "id-m1":
            raise FatalError("invalid parameter", status_code=400)
        return _ok("success from m2", model="id-m2")

    manager = await _setup_with_alert_channel(config, _backend(m1_bad_request), event_bus, fake_clock)
    response = await manager.generate("Test", profile="planner")
    await event_bus.wait_until_drained()

    assert response.success is True
    assert alerts == []


async def test_account_error_alert_throttled_within_window(event_bus: EventBus, fake_clock: Any) -> None:
    """账户级切换告警 5 分钟窗口内只发第一条；拨过窗口后才发下一条。"""
    config = _two_account_config({"planner": ["m1", "m2"]}, cooldown_ms=1_000)
    alerts = _capture_core_error(event_bus)

    async def m1_account_error(**kwargs):
        if kwargs["model"] == "id-m1":
            raise FatalError("insufficient balance", status_code=402)
        return _ok("success from m2", model="id-m2")

    manager = await _setup_with_alert_channel(config, _backend(m1_account_error), event_bus, fake_clock)
    await manager.generate("Test", profile="planner")
    # 冷却结束后的探测再次撞 402：告警窗口内重复发生只发第一条
    fake_clock.tick(1_000)
    await manager.generate("Test", profile="planner")
    await event_bus.wait_until_drained()
    assert len(alerts) == 1

    fake_clock.tick(ERROR_ALERT_THROTTLE_MS)
    fake_clock.tick(1_000)
    await manager.generate("Test", profile="planner")
    await event_bus.wait_until_drained()
    assert len(alerts) == 2


async def test_account_error_alert_without_event_bus(fake_clock: Any) -> None:
    """事件总线未挂载：账户级告警只记日志，切换照常成功不炸。"""
    config = _two_account_config({"planner": ["m1", "m2"]})

    async def m1_account_error(**kwargs):
        if kwargs["model"] == "id-m1":
            raise FatalError("insufficient balance", status_code=402)
        return _ok("success from m2", model="id-m2")

    manager = LLMManager(clock=fake_clock.now_ms)
    manager._retry_config = RetryConfig(max_retries=0)
    with patch.dict(_CLIENT_DISPATCH, {"openai": MagicMock(return_value=_backend(m1_account_error))}):
        await manager.setup(config)
    response = await manager.generate("Test", profile="planner")
    assert response.success is True and response.model == "m2"


# ---------------- 持续致命故障观测：区分余额 / 鉴权 / 连不上 vs 瞬时可重试错误 ----------------


@pytest.mark.parametrize(
    ("exc", "expected_kind", "expected_label"),
    [
        (FatalError("insufficient balance", status_code=402), "balance", "余额不足"),
        (FatalError("invalid api key", status_code=401), "auth", "鉴权失败"),
        (FatalError("account banned", status_code=403), "auth", "鉴权失败"),
        (RetryableError("connection refused", is_connection_error=True), "unreachable", "连不上"),
    ],
)
async def test_all_failed_fatal_fault_records_profile_since_ms_and_clears_on_recovery(
    event_bus: EventBus, fake_clock: Any, exc: Exception, expected_kind: str, expected_label: str
) -> None:
    """用途档全部模型因 402 / 401 / 403 / 端点连不上倒下时，标记 fault_kind 并登记 since_ms；恢复成功后立即消除。"""
    config = _config({"m1": "id-m1"}, {"minecraft": ["m1"]})
    healthy = False

    async def call_model(**kwargs):
        if healthy:
            return _ok("recovered", model="id-m1")
        raise exc

    manager = await _setup_with_alert_channel(config, _backend(call_model), event_bus, fake_clock)
    first_at = fake_clock.now_ms()
    first = await manager.generate("Test", profile="minecraft")
    assert first.success is False
    assert first.fault_kind == expected_kind
    faults = manager.fatal_faults()
    assert len(faults) == 1
    assert faults[0]["profile"] == "minecraft"
    assert faults[0]["kind"] == expected_kind
    assert faults[0]["kind_label"] == expected_label
    assert faults[0]["since_ms"] == first_at

    # 故障持续期间再次失败，since_ms 保持最初发生时刻不往后漂移
    fake_clock.tick(60_000)
    second = await manager.generate("Test", profile="minecraft")
    assert second.fault_kind == expected_kind
    assert manager.fatal_faults()[0]["since_ms"] == first_at

    # 充值或网络恢复后首次成功，持续故障立即清空
    fake_clock.tick(120_000)
    healthy = True
    recovered = await manager.generate("Test", profile="minecraft")
    assert recovered.success is True
    assert manager.fatal_faults() == []


@pytest.mark.parametrize(
    "transient_exc",
    [
        RetryableError("请求过于频繁（429），稍后重试"),
        RetryableError("服务端临时性失败（HTTP 503）"),
        RetryableError("响应内容为空"),
        LLMTimeoutError("LLM 请求超时"),
        FatalError("invalid parameter", status_code=400),
    ],
)
async def test_retryable_or_transient_errors_never_trigger_fatal_fault_banner(
    event_bus: EventBus, fake_clock: Any, transient_exc: Exception
) -> None:
    """副作用护栏：429 限流、5xx 临时故障、空响应、单次超时、400 参数错误都不触发首页致命告警。"""
    config = _config({"m1": "id-m1"}, {"minecraft": ["m1"]})

    async def transient_fail(**kwargs):
        raise transient_exc

    manager = await _setup_with_alert_channel(config, _backend(transient_fail), event_bus, fake_clock)
    res = await manager.generate("Test", profile="minecraft")
    assert res.success is False
    assert res.fault_kind is None
    assert manager.fatal_faults() == []


async def test_transient_connection_blip_recovered_by_retry_or_backup_does_not_trigger_fatal_fault(
    event_bus: EventBus, fake_clock: Any
) -> None:
    """副作用护栏：瞬时断连重试后成功、或主档 402 切换到备档成功，用途档整体仍可用，不记入致命故障表。"""
    config = _config({"m1": "id-m1", "m2": "id-m2"}, {"planner": ["m1", "m2"]})
    attempts = 0

    async def blip_then_ok(**kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RetryableError("connection reset", is_connection_error=True)
        return _ok("ok", model=kwargs["model"])

    manager = LLMManager(event_bus=event_bus, clock=fake_clock.now_ms)
    manager._retry_config = RetryConfig(max_retries=2, base_delay=0.0)
    with patch.dict(_CLIENT_DISPATCH, {"openai": MagicMock(return_value=_backend(blip_then_ok))}):
        await manager.setup(config)

    res = await manager.generate("Test", profile="planner")
    assert res.success is True
    assert manager.fatal_faults() == []


async def test_account_circuit_skips_same_faulty_account_across_profiles_and_recovers(
    fake_clock: Any,
) -> None:
    """同一账户被多用途共用：一次 402 后其他用途不再撞它；冷却后单次探测成功即恢复。"""
    config = _two_account_config(
        {"planner": ["m1", "m2"], "replier": ["m1", "m2"]},
        cooldown_ms=1_000,
    )
    calls: list[str] = []
    healthy_bad = False

    async def call_model(**kwargs):
        calls.append(kwargs["model"])
        if kwargs["model"] == "id-m1" and not healthy_bad:
            raise FatalError("insufficient balance", status_code=402)
        return _ok(f"ok-{kwargs['model']}", model=kwargs["model"])

    manager = LLMManager(clock=fake_clock.now_ms)
    manager._retry_config = RetryConfig(max_retries=0)
    with patch.dict(_CLIENT_DISPATCH, {"openai": MagicMock(return_value=_backend(call_model))}):
        await manager.setup(config)

    first = await manager.generate("Test", profile="planner")
    assert first.success is True and first.model == "m2"
    assert calls.count("id-m1") == 1
    assert [item["provider"] for item in manager.account_circuits()] == ["p1"]

    second = await manager.generate("Test", profile="replier")
    assert second.success is True and second.model == "m2"
    assert calls.count("id-m1") == 1, "熔断账户在冷却期内不得被另一个 profile 再次请求"

    fake_clock.tick(1_000)
    healthy_bad = True
    recovered = await manager.generate("Test", profile="planner")
    assert recovered.success is True and recovered.model == "m1"
    assert calls.count("id-m1") == 2
    assert manager.account_circuits() == []


async def test_account_circuit_does_not_affect_same_model_served_by_other_account(
    fake_clock: Any,
) -> None:
    """同名模型由另一账户提供时不受故障账户影响。"""
    config = _two_account_config({"planner": ["m1", "m2"]}, same_identifier=True, cooldown_ms=60_000)
    providers = config["llm_providers"]
    assert providers[0]["api_key"] != providers[1]["api_key"]
    assert config["llm_models"][0]["model_identifier"] == config["llm_models"][1]["model_identifier"]
    assert _account_key(providers[0]) != _account_key(providers[1])

    bad_calls = 0

    async def bad_generate(**kwargs):
        nonlocal bad_calls
        bad_calls += 1
        raise FatalError("invalid api key", status_code=401)

    bad_backend = _backend(bad_generate)
    good_backend = _backend()
    manager = LLMManager(clock=fake_clock.now_ms)
    manager._retry_config = RetryConfig(max_retries=0)
    factory = MagicMock(side_effect=[bad_backend, good_backend])
    with patch.dict(_CLIENT_DISPATCH, {"openai": factory}):
        await manager.setup(config)
    # m1 与 m2 是同一 model_identifier、不同账户：m1 失败后 m2 仍会被请求并成功
    result = await manager.generate("Test", profile="planner")
    assert result.success is True and result.model == "m2"
    assert bad_calls == 1
    assert good_backend.generate.await_count == 1
    # 再次调用时只跳过故障账户 p1，p2 上的同名模型继续可用
    second = await manager.generate("Test", profile="planner")
    assert second.success is True and second.model == "m2"
    assert bad_calls == 1
    assert good_backend.generate.await_count == 2


async def test_concurrent_calls_share_single_probe_and_skip_circuit_account(fake_clock: Any) -> None:
    """冷却后并发请求只放一个探测请求，其余请求共享熔断状态并改走备用账户。"""
    config = _two_account_config({"planner": ["m1", "m2"]}, cooldown_ms=1_000)
    bad_calls = 0
    backup_calls = 0
    probe_gate = asyncio.Event()
    probe_started = asyncio.Event()
    backups_started = asyncio.Event()
    healthy = False

    async def call_model(**kwargs):
        nonlocal bad_calls, backup_calls
        if kwargs["model"] == "id-m1":
            bad_calls += 1
            if healthy:
                probe_started.set()
                await probe_gate.wait()
                return _ok("probe-ok", model="id-m1")
            raise FatalError("insufficient balance", status_code=402)
        backup_calls += 1
        if backup_calls >= 5:
            backups_started.set()
        return _ok("backup-ok", model="id-m2")

    manager = LLMManager(clock=fake_clock.now_ms)
    manager._retry_config = RetryConfig(max_retries=0)
    with patch.dict(_CLIENT_DISPATCH, {"openai": MagicMock(return_value=_backend(call_model))}):
        await manager.setup(config)
    assert (await manager.generate("Test", profile="planner")).success is True
    assert bad_calls == 1
    fake_clock.tick(1_000)
    healthy = True
    tasks = [asyncio.create_task(manager.generate("Test", profile="planner")) for _ in range(5)]
    await probe_started.wait()
    await backups_started.wait()
    probe_gate.set()
    results = await asyncio.gather(*tasks)
    assert all(result.success for result in results)
    assert bad_calls == 2, "冷却后的 5 个并发请求只允许 1 个探测发往熔断账户"


async def test_account_probe_lease_reopens_after_hanging_probe(fake_clock: Any) -> None:
    """冷却后的探针若挂起超过租约，到期允许新的单次探测，避免整个账户永久锁死。"""
    config = _two_account_config({"planner": ["m1", "m2"]}, cooldown_ms=1_000)
    calls: list[str] = []
    attempt = 0
    probe_started = asyncio.Event()
    hang_forever = asyncio.Event()

    async def call_model(**kwargs):
        nonlocal attempt
        call_name = kwargs["model"]
        calls.append(call_name)
        if call_name == "id-m1":
            attempt += 1
            if attempt == 1:
                raise FatalError("insufficient balance", status_code=402)
            if attempt == 2:
                probe_started.set()
                await hang_forever.wait()
            return _ok("probe-ok", model="id-m1")
        return _ok("backup-ok", model="id-m2")

    manager = LLMManager(clock=fake_clock.now_ms)
    manager._retry_config = RetryConfig(max_retries=0)
    with patch.dict(_CLIENT_DISPATCH, {"openai": MagicMock(return_value=_backend(call_model))}):
        await manager.setup(config)
    assert (await manager.generate("Test", profile="planner")).success is True
    fake_clock.tick(1_000)
    hanging = asyncio.create_task(manager.generate("Test", profile="planner"))
    await probe_started.wait()
    assert calls.count("id-m1") == 2

    # 租约未到期时其他请求跳过该账户
    fake_clock.tick(1_000)
    skipped = await manager.generate("Test", profile="planner")
    assert skipped.success is True and skipped.model == "m2"
    assert calls.count("id-m1") == 2

    # 探针挂起超过租约后放行新探测并恢复账户
    fake_clock.tick(_ACCOUNT_PROBE_LEASE_MS)
    recovered = await manager.generate("Test", profile="planner")
    assert recovered.success is True and recovered.model == "m1"
    assert calls.count("id-m1") == 3
    assert manager.account_circuits() == []
    hanging.cancel()
    await asyncio.gather(hanging, return_exceptions=True)


async def test_settle_falls_back_to_configured_profile_chain(fake_clock: Any) -> None:
    """settle/summary 通过 fallback_profile 复用已有用途档模型链，主模型故障后切到备用账户。"""
    config = _two_account_config(
        {
            "settle": {"model_list": ["m1"], "fallback_profile": "planner"},
            "planner": ["m2"],
        }
    )
    calls: list[str] = []

    async def call_model(**kwargs):
        calls.append(kwargs["model"])
        if kwargs["model"] == "id-m1":
            raise FatalError("insufficient balance", status_code=402)
        return _ok("settled", model="id-m2")

    manager = LLMManager(clock=fake_clock.now_ms)
    manager._retry_config = RetryConfig(max_retries=0)
    with patch.dict(_CLIENT_DISPATCH, {"openai": MagicMock(return_value=_backend(call_model))}):
        await manager.setup(config)
    assert [model.model_name for model in manager._profiles["settle"].models] == ["m1", "m2"]

    result = await manager.generate("Test", profile="settle")
    assert result.success is True and result.model == "m2"
    assert calls == ["id-m1", "id-m2"]
    # m1 账户被熔断后，summary 若没有独立备用链也不能再次撞它
    second = await manager.generate("Test", profile="settle")
    assert second.success is True and second.model == "m2"
    assert calls.count("id-m1") == 1
