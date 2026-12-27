"""ToolRegistry：注册去重、invoke 失败不抛、Provider 注册与分类、可见名单（visible_to）、result 事件、停用列表"""

from __future__ import annotations

from typing import List

import pytest
from loguru import logger

from src.modules.events.event_bus import EventBus
from src.modules.events.payloads.tool_result import ToolResultPayload
from src.modules.tools import ToolInvocation, ToolProvider, ToolRegistry, ToolSpec
from src.modules.tools.models import (
    TOOL_CALL_OUTCOME_CIRCUIT_TRIPPED,
    TOOL_CALL_OUTCOME_DISABLED,
    TOOL_CALL_OUTCOME_ERROR,
    TOOL_CALL_OUTCOME_SUCCESS,
    TOOL_CALL_OUTCOME_UNKNOWN_TOOL,
    ResultBlock,
    ToolCallObservation,
    ToolExecutionResult,
)
from src.modules.tools.llm_defs import to_llm_definitions
from src.modules.tools.operations import ToolOperations
from src.modules.tools.registry import default_tool_registry, set_default_registry
from src.modules.tools.provider import BaseToolProvider, make_provider_from_specs
from src.modules.types.game_save import GameSave
from src.modules.types.game_situation import GameSituation, NearbyPlace
from tests.modules.tools.fakes import SavedGameProvider


def _ops(registry: ToolRegistry) -> ToolOperations:
    return ToolOperations(registry)


@pytest.fixture
def registry() -> ToolRegistry:
    return ToolRegistry()


async def _ok(inv: ToolInvocation) -> ToolExecutionResult:
    return ToolExecutionResult(tool_name=inv.tool_name, success=True, content="ok")


def _provider(name: str, *tool_names: str) -> ToolProvider:
    """每个工具都用 _ok 实现的最小 Provider。"""
    return make_provider_from_specs(
        name, [(ToolSpec(name=n, description=n, kind="sync", provider=name), _ok) for n in tool_names]
    )


class _SampleProvider(ToolProvider):
    category = "game"  # 自声明归属分类（provider 名与分类正交）

    @property
    def name(self) -> str:
        return "game"

    def __init__(self) -> None:
        # 声明名是裸名；对外全名 = <provider>_<工具名>
        self._specs: List[ToolSpec] = [
            ToolSpec(name="p_a", description="a", kind="sync", provider="game"),
            ToolSpec(name="p_b", description="b", kind="sync", provider="game"),
        ]

    def list_tools(self):
        return list(self._specs)

    async def invoke(self, invocation: ToolInvocation) -> ToolExecutionResult:
        if invocation.tool_name in ("game_p_a", "game_p_b"):
            return ToolExecutionResult(
                tool_name=invocation.tool_name, success=True, content="from_" + invocation.tool_name[-1]
            )
        return ToolExecutionResult(tool_name=invocation.tool_name, success=False, error_message="not_in_provider")


async def test_invoke_never_raises_for_unknown_or_failing_tools(registry: ToolRegistry) -> None:
    """核心契约：未知工具与实现抛异常都返回失败 result，调用方不会收到异常。"""
    res = await registry.invoke(ToolInvocation(tool_name="definitely_not_a_tool", source="test"))
    assert isinstance(res, ToolExecutionResult) and res.success is False
    assert res.tool_name == "definitely_not_a_tool" and ("未知" in res.error_message or "未找到" in res.error_message)
    many = await registry.invoke_many([ToolInvocation(tool_name=f"missing_{i}") for i in range(5)])
    assert len(many) == 5 and not any(r.success for r in many)

    async def bad(inv: ToolInvocation) -> ToolExecutionResult:
        raise RuntimeError("boom!")

    registry.register(ToolSpec(name="bad", description="raise", kind="sync"), bad)
    failed = await registry.invoke(ToolInvocation(tool_name="bad"))
    assert failed.success is False and "boom!" in failed.error_message


async def test_unknown_tool_error_suggests_closest_legal_name(registry: ToolRegistry) -> None:
    """误拼的工具名与注册表内合法名足够接近时，报错附带纠正建议。"""
    for name in ("minecraft_observe", "memory_recall"):
        registry.register(ToolSpec(name=name, description=name, kind="sync"), _ok)
    res = await registry.invoke(ToolInvocation(tool_name="minecraft_obsevre", source="test"))
    assert res.success is False
    assert res.error_message.startswith("未知工具: 'minecraft_obsevre'")
    assert "minecraft_observe" in res.error_message


async def test_unknown_tool_error_keeps_plain_message_without_close_match(registry: ToolRegistry) -> None:
    """误拼的工具名与注册表内所有合法名都不相似时，报错保持原文案。"""
    for name in ("minecraft_observe", "memory_recall"):
        registry.register(ToolSpec(name=name, description=name, kind="sync"), _ok)
    res = await registry.invoke(ToolInvocation(tool_name="totally_unrelated", source="test"))
    assert res.success is False
    assert res.error_message == "未知工具: 'totally_unrelated'"


async def test_register_dedup_keeps_first_and_collection_protocol(registry: ToolRegistry) -> None:
    async def impl(content: str):
        async def run(inv: ToolInvocation) -> ToolExecutionResult:
            return ToolExecutionResult(tool_name="dup", success=True, content=content)

        return run

    spec = ToolSpec(name="dup", description="dedup", kind="sync")
    assert registry.register(spec, await impl("A")) is True
    assert registry.register(spec, await impl("B")) is False  # 重复注册保留先注册的
    assert (await registry.invoke(ToolInvocation(tool_name="dup"))).content == "A"
    assert "dup" in registry and "not_in" not in registry and len(registry) == 1
    assert registry.get("dup").name == "dup"


async def test_provider_registration_full_names_category_and_idempotence(registry: ToolRegistry) -> None:
    provider = _SampleProvider()
    assert registry.register_provider(provider) == 2
    assert registry.register_provider(provider) == 0  # 同一 Provider 重复注册返回 0

    tools = registry.list_tools()
    assert {t.full_name for t in tools} == {"game_p_a", "game_p_b"}  # 注册键 = 派生全名
    assert {t.name for t in tools} == {"p_a", "p_b"}  # spec 原样存储，声明名仍是裸名
    assert len(registry.list_tools(provider="game")) == 2 and registry.list_tools(provider="framework") == []
    assert registry.list_categories() == ["game"]
    assert {t.full_name for t in registry.list_tools(category="game")} == {"game_p_a", "game_p_b"}
    assert registry.list_tools(category="avatar") == []

    res = await registry.invoke(ToolInvocation(tool_name="game_p_a"))
    assert (res.success, res.content, res.tool_name) == (True, "from_a", "game_p_a")


async def test_provider_name_spec_provider_mismatch_rejected(registry: ToolRegistry) -> None:
    class Mismatched(_SampleProvider):
        @property
        def name(self) -> str:
            return "other"

    with pytest.raises(ValueError) as exc_info:  # fail-fast：provider.name 与 spec.provider 不同值
        registry.register_provider(Mismatched())
    assert "other" in str(exc_info.value) and "game" in str(exc_info.value)


def test_result_event_naming_and_full_name_derivation() -> None:
    assert ToolSpec(name="speak", description="a", kind="async").resolve_result_event() == "tool.result.speak"
    custom = ToolSpec(name="set_goal", description="g", kind="async", result_event="tool.result.set_goal_feedback")
    assert custom.resolve_result_event() == "tool.result.set_goal_feedback"
    assert ToolSpec(name="todo", description="d", kind="sync", provider="minecraft").full_name == "minecraft_todo"
    assert ToolSpec(name="echo", description="d", kind="sync").full_name == "echo"  # 匿名工具兜底为工具名


def test_to_llm_definitions_shape(registry: ToolRegistry) -> None:
    schema = {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]}
    registry.register(ToolSpec(name="t", description="D", kind="sync", parameters_schema=schema), _ok)
    (definition,) = to_llm_definitions(registry)
    assert (definition["name"], definition["description"]) == ("t", "D") and "parameters" in definition


async def test_make_provider_from_specs_registers_by_full_name_without_touching_default_registry() -> None:
    saved = default_tool_registry()
    sentinel = ToolRegistry()
    set_default_registry(sentinel)
    try:
        reg = ToolRegistry()
        assert reg.register_provider(_provider("simple", "hi")) == 1 and reg.has("simple_hi")
        res = await reg.invoke(ToolInvocation(tool_name="simple_hi"))
        assert (res.success, res.tool_name) == (True, "simple_hi")
        assert sentinel.has("simple_hi") is False  # 注册不写入默认单例
    finally:
        set_default_registry(saved)


# tool.result.<name> 结果事件广播


async def _registry_with_bus() -> tuple[EventBus, ToolRegistry, list[tuple[str, ToolResultPayload]]]:
    bus = EventBus(enable_stats=False)
    received: list[tuple[str, ToolResultPayload]] = []

    async def on_result(event_name: str, payload: ToolResultPayload, source: str) -> None:
        received.append((event_name, payload))

    bus.on("tool.result.#", on_result, ToolResultPayload)
    return bus, ToolRegistry(event_bus=bus), received


async def test_invoke_emits_tool_result_event_with_arguments_and_image_intact() -> None:
    bus, registry, received = await _registry_with_bus()
    registry.register(ToolSpec(name="my_tool", description="d", kind="sync"), _ok)
    await registry.invoke(ToolInvocation(tool_name="my_tool", source="test", arguments={"city": "上海", "n": 3}))
    await registry.invoke(ToolInvocation(tool_name="my_tool", source="test"))

    image = "A" * 2048  # UI 通道契约：structured_content 里的 base64 截图原样进事件，WebUI 工具卡靠它展示

    async def screen(inv: ToolInvocation) -> ToolExecutionResult:
        return ToolExecutionResult(
            tool_name=inv.tool_name, success=True, structured_content={"text": "", "latency_ms": 12, "image": image}
        )

    registry.register(ToolSpec(name="look_at_screen", description="d", kind="sync", provider="vision"), screen)
    await registry.invoke(ToolInvocation(tool_name="vision_look_at_screen", source="test"))
    await bus.wait_until_drained()  # emit 为 fire-and-forget，等派发任务落地

    assert [name for name, _ in received] == ["tool.result.my_tool"] * 2 + ["tool.result.vision_look_at_screen"]
    first, second, shot = (p for _, p in received)
    assert (first.tool_name, first.status, first.result) == ("my_tool", "success", {"content": "ok"})
    assert first.arguments == {"city": "上海", "n": 3} and second.arguments == {}  # 缺省入参落空 dict，不落 None
    assert shot.result["image"] == image


async def test_image_content_blocks_are_noted_but_never_copied_into_the_event() -> None:
    """工具另带的图片内容块（MCP 的画面）只给模型看：事件里写一句带了几张图，不抄 base64，也不改写工具结果。"""
    bus, registry, received = await _registry_with_bus()
    picture = "B" * 4096
    structured = {"ok": True}

    async def with_picture(inv: ToolInvocation) -> ToolExecutionResult:
        blocks = [ResultBlock(kind="text", text='{"ok": true}'), ResultBlock(kind="image", data=picture)]
        return ToolExecutionResult(
            tool_name=inv.tool_name,
            success=True,
            content='{"ok": true}',
            blocks=blocks,
            structured_content=structured if inv.arguments.get("structured") else None,
        )

    registry.register(ToolSpec(name="observe", description="d", kind="sync", provider="game"), with_picture)
    await registry.invoke(ToolInvocation(tool_name="game_observe", arguments={}))
    await registry.invoke(ToolInvocation(tool_name="game_observe", arguments={"structured": True}))
    await bus.wait_until_drained()

    text_only, with_structured = (payload for _, payload in received)
    assert text_only.result == {"content": '{"ok": true}', "attached_images": "带了 1 张图（原图不进事件）"}
    assert with_structured.result == {"ok": True, "attached_images": "带了 1 张图（原图不进事件）"}
    assert structured == {"ok": True}, "事件用新字典，工具结果本身不变"
    assert picture not in str([payload.model_dump() for _, payload in received])


async def test_event_extras_reach_only_the_event_not_the_tool_result() -> None:
    """event_extras 是事件旁路：附加字段（如改前快照）只进 tool.result payload，工具结果本体不动。"""
    bus, registry, received = await _registry_with_bus()

    async def writer(inv: ToolInvocation) -> ToolExecutionResult:
        return ToolExecutionResult(
            tool_name=inv.tool_name,
            success=True,
            structured_content={"success": True, "content": "新全文"},
            event_extras={"prev_content": "旧全文"},
        )

    registry.register(ToolSpec(name="doc_writer", description="d", kind="sync"), writer)
    result = await registry.invoke(ToolInvocation(tool_name="doc_writer", source="test"))
    await bus.wait_until_drained()  # emit 为 fire-and-forget，等派发任务落地

    ((_, payload),) = received
    assert payload.result == {"success": True, "content": "新全文", "prev_content": "旧全文"}
    assert result.structured_content == {"success": True, "content": "新全文"}, "模型可见内容不含附加字段"
    assert result.content == "" and result.blocks == []


async def test_invoke_failure_is_broadcast_as_error_and_no_bus_is_silent() -> None:
    bus, registry, received = await _registry_with_bus()

    async def bad(inv: ToolInvocation) -> ToolExecutionResult:
        raise RuntimeError("boom!")

    registry.register(ToolSpec(name="bad_tool", description="d", kind="sync"), bad)
    assert (await registry.invoke(ToolInvocation(tool_name="bad_tool"))).success is False
    await bus.wait_until_drained()
    ((_, payload),) = received
    assert payload.status == "error" and "boom!" in payload.error_message

    quiet = ToolRegistry()  # 未挂载 EventBus 不广播
    quiet.register(ToolSpec(name="quiet", description="d", kind="sync"), _ok)
    assert (await quiet.invoke(ToolInvocation(tool_name="quiet"))).success is True


# 可见名单：注册处声明；for_agent 按名单过滤；invoke 不查名单


def _face(registry: ToolRegistry, agent: str) -> set[str]:
    return {s.full_name for s in registry.list_tools(for_agent=agent)}


def test_visible_to_defaults_to_streamer_and_for_agent_filters(registry: ToolRegistry) -> None:
    # 名单随 spec 声明：secret 显式给 minecraft，open 未声明落默认（fail-closed 仅主播）
    provider = make_provider_from_specs(
        "mixed",
        [
            (ToolSpec(name="open", description="open", kind="sync", provider="mixed"), _ok),
            (
                ToolSpec(name="secret", description="secret", kind="sync", provider="mixed", visible_to=["minecraft"]),
                _ok,
            ),
        ],
    )
    registry.register_provider(provider)
    assert registry.visible_to_of("mixed_open") == ["streamer"]  # 未声明 = 默认仅主播（fail-closed）
    assert registry.visible_to_of("mixed_secret") == ["minecraft"]
    assert _face(registry, "streamer") == {"mixed_open"}
    assert _face(registry, "minecraft") == {"mixed_secret"}
    assert {s.full_name for s in registry.list_tools()} == {"mixed_open", "mixed_secret"}  # 不传 for_agent = 运营全集


def test_scoped_owner_of_projects_single_non_default_visible_agent(registry: ToolRegistry) -> None:
    """归属投影：名单恰为单个非默认 Agent 时视为专属归属，其余形态无归属。"""
    registry.register_provider(
        make_provider_from_specs(
            "mixed",
            [
                (ToolSpec(name="open", description="open", kind="sync", provider="mixed"), _ok),
                (
                    ToolSpec(
                        name="scoped", description="scoped", kind="sync", provider="mixed", visible_to=["minecraft"]
                    ),
                    _ok,
                ),
                (
                    ToolSpec(
                        name="shared",
                        description="shared",
                        kind="sync",
                        provider="mixed",
                        visible_to=["streamer", "minecraft"],
                    ),
                    _ok,
                ),
            ],
        )
    )
    assert _ops(registry).scoped_owner_of("mixed_scoped") == "minecraft"
    assert _ops(registry).scoped_owner_of("mixed_shared") == ""  # 多 Agent 共享无专属归属
    assert _ops(registry).scoped_owner_of("mixed_open") == ""  # 默认名单不算归属
    assert _ops(registry).scoped_owner_of("ghost_tool") == ""  # 未注册工具


def test_providers_returns_snapshot_copy_without_exposing_internal_list(registry: ToolRegistry) -> None:
    provider = _provider("solo", "only")
    registry.register_provider(provider)
    snapshot = registry.providers()
    assert snapshot == [provider]
    snapshot.clear()
    assert registry.providers() == [provider]  # 外部改快照不动登记


def test_wildcard_visible_to_is_visible_to_every_agent(registry: ToolRegistry) -> None:
    # vision_look_at_screen 的 spec 显式 ["*"]：text_adv 的观察循环经它读屏，不吃默认名单
    registry.register_provider(
        make_provider_from_specs(
            "vision",
            [(ToolSpec(name="look_at_screen", description="d", kind="sync", provider="vision", visible_to=["*"]), _ok)],
        )
    )
    assert registry.visible_to_of("vision_look_at_screen") == ["*"]
    for agent in ("streamer", "minecraft", "text_adv", "anyone"):
        assert "vision_look_at_screen" in _face(registry, agent)


@pytest.mark.parametrize(
    ("visible_to", "match"),
    [
        ([], "非空列表"),
        (["*", "streamer"], "单独出现"),  # '*' 只能单独出现
        ([42], "非空字符串"),  # 元素必须是非空字符串
    ],
)
def test_invalid_visible_to_is_rejected(registry: ToolRegistry, visible_to: list, match: str) -> None:
    spec = ToolSpec(name="p_a", description="a", kind="sync", provider="game", visible_to=list(visible_to))
    with pytest.raises(ValueError, match=match):
        registry.register_provider(make_provider_from_specs("game", [(spec, _ok)]))


async def test_visible_list_is_not_enforced_by_invoke_and_clear_resets_it(registry: ToolRegistry) -> None:
    async def _from_a(inv: ToolInvocation) -> ToolExecutionResult:
        return ToolExecutionResult(tool_name=inv.tool_name, success=True, content="from_a")

    registry.register_provider(
        make_provider_from_specs(
            "game",
            [(ToolSpec(name="p_a", description="a", kind="sync", provider="game", visible_to=["minecraft"]), _from_a)],
        )
    )
    # 名单只管可见性：LLM 编名直调仍按已知工具执行（受众治理在注册期收敛，已知边界）
    assert "game_p_a" not in _face(registry, "streamer")
    res = await registry.invoke(ToolInvocation(tool_name="game_p_a"))
    assert (res.success, res.content) == (True, "from_a")

    registry.clear()
    assert registry.visible_to_of("game_p_a") == ["streamer"]  # clear 同步清空名单，回到默认


# 停用列表


def test_apply_disabled_warns_on_unmatched_names_and_defers_until_registration(registry: ToolRegistry) -> None:
    provider = _SampleProvider()
    registry.register_provider(provider)

    messages: list[str] = []
    handler_id = logger.add(lambda m: messages.append(m), level="WARNING")
    try:
        effective = registry.apply_disabled(["game_p_a", "不存在的工具名"])
    finally:
        logger.remove(handler_id)
    assert effective == 1 and registry.is_disabled("game_p_a") and registry.disabled_tools == ["game_p_a"]
    assert any("不存在的工具名" in m for m in messages)  # 防改名后静默失效

    # 连接型 Provider 降级登记时 apply_disabled 先行：未注册条目进待生效集，工具日后注册时承接停用态
    registry.apply_disabled(["game_late_tool"])
    assert registry.is_disabled("game_late_tool") is False
    registry.register(ToolSpec(name="late_tool", description="d", kind="sync", provider="game"), provider.invoke)
    assert registry.is_disabled("game_late_tool") is True
    assert all(s.full_name != "game_late_tool" for s in registry.list_tools())  # 转正后对 LLM 不可见


# =============================================================================
# 工具清单使用说明：guides(for_agent) 按可见名单收集
# =============================================================================


class _GuidedProvider(BaseToolProvider):
    """带使用说明的 Provider：说明文本可按读者区分，也可配置为抛异常。"""

    category = "game"

    def __init__(
        self, name: str, guide: str, *, raise_on_guide: bool = False, visible_to: List[str] | None = None
    ) -> None:
        self._name = name
        self._guide = guide
        self._raise = raise_on_guide
        self._visible_to = visible_to

    @property
    def name(self) -> str:
        return self._name

    def list_tools(self):
        return [ToolSpec(name="act", description="动作", kind="sync", provider=self._name, visible_to=self._visible_to)]

    async def invoke(self, invocation: ToolInvocation) -> ToolExecutionResult:
        return ToolExecutionResult(tool_name=invocation.tool_name, success=True)

    def guide_for(self, agent_name: str) -> str:
        if self._raise:
            raise RuntimeError("说明坏了")
        return f"{self._guide}（读者 {agent_name}）" if self._guide else ""


def test_guides_collects_visible_providers_in_registration_order(registry: ToolRegistry) -> None:
    """只收对该 Agent 可见且说明非空的提供者，按注册顺序返回 (提供者名, 说明)。"""
    registry.register_provider(_GuidedProvider("alpha", "甲的玩法"))
    registry.register_provider(_GuidedProvider("beta", ""))
    registry.register_provider(_GuidedProvider("gamma", "丙的玩法", visible_to=["other"]))
    registry.register_provider(_GuidedProvider("delta", "丁的玩法", visible_to=["*"]))

    guides = registry.guides(for_agent="streamer")

    assert guides == [("alpha", "甲的玩法（读者 streamer）"), ("delta", "丁的玩法（读者 streamer）")]
    assert registry.guides(for_agent="other") == [
        ("gamma", "丙的玩法（读者 other）"),
        ("delta", "丁的玩法（读者 other）"),
    ]


def test_guides_skips_disabled_tools_and_broken_guides(registry: ToolRegistry) -> None:
    """工具全部停用的提供者不算可见；说明抛异常的提供者跳过，不影响其余说明。"""
    registry.register_provider(_GuidedProvider("alpha", "甲的玩法"))
    registry.register_provider(
        _GuidedProvider("broken", "坏的", raise_on_guide=True),
    )
    registry.register_provider(_GuidedProvider("muted", "静音的"))
    registry.apply_disabled(["muted_act"])

    assert registry.guides(for_agent="streamer") == [("alpha", "甲的玩法（读者 streamer）")]


def test_current_saves_collects_only_visible_save_aware_games(registry: ToolRegistry) -> None:
    """只收分存档、对读者可见的游戏；不分存档的、不可见的、停用的、读取失败的都不在结果里。"""
    registry.register_provider(SavedGameProvider("minecraft", GameSave(id="ab12", name="新的世界")))
    registry.register_provider(SavedGameProvider("lobby", GameSave()))
    registry.register_provider(SavedGameProvider("board", None))
    registry.register_provider(_GuidedProvider("chess", "下棋"))
    registry.register_provider(SavedGameProvider("hidden", GameSave(id="x"), visible_to=["other"]))
    registry.register_provider(SavedGameProvider("muted", GameSave(id="y")))
    registry.register_provider(SavedGameProvider("broken", GameSave(id="z"), raise_on_save=True))
    registry.apply_disabled(["muted_act"])

    saves = registry.current_saves(for_agent="streamer")

    assert saves == {"minecraft": GameSave(id="ab12", name="新的世界"), "lobby": GameSave()}
    assert saves["minecraft"].known and not saves["lobby"].known


def test_current_situations_collects_only_visible_games_that_report_one(registry: ToolRegistry) -> None:
    """只收给出了情境、对读者可见的游戏；报不出的、不可见的、读取失败的都不在结果里。"""
    near_home = GameSituation(places=(NearbyPlace(name="家", distance=12),), age_ms=300)
    registry.register_provider(SavedGameProvider("minecraft", GameSave(id="ab12"), situation=near_home))
    registry.register_provider(SavedGameProvider("board", None))
    registry.register_provider(_GuidedProvider("chess", "下棋"))
    registry.register_provider(SavedGameProvider("hidden", situation=near_home, visible_to=["other"]))
    registry.register_provider(SavedGameProvider("broken", situation=near_home, raise_on_situation=True))

    assert registry.current_situations(for_agent="streamer") == {"minecraft": near_home}


def test_guides_default_empty_for_plain_provider(registry: ToolRegistry) -> None:
    """没覆写说明的 Provider（基类默认空串、简单工具路径）不出现在结果里。"""

    async def _impl(invocation: ToolInvocation) -> ToolExecutionResult:
        return ToolExecutionResult(tool_name=invocation.tool_name, success=True)

    spec = ToolSpec(name="echo", description="回显", kind="sync", provider="plain")
    spec = ToolSpec(name="echo", description="回显", kind="sync", provider="plain", visible_to=["*"])
    registry.register_provider(make_provider_from_specs("plain", [(spec, _impl)]))

    assert registry.guides(for_agent="streamer") == []


class _TaggedProvider(BaseToolProvider):
    """区分不同同名 Provider 实例、分类与可见名单，用于验证所有权分裂与显式接管行为。"""

    def __init__(
        self,
        name: str,
        *,
        category: str,
        visible_to: List[str],
        tag: str,
        fail_invoke: bool = False,
    ) -> None:
        self._name = name
        self.category = category
        self._visible_to = visible_to
        self._tag = tag
        self._fail_invoke = fail_invoke

    @property
    def name(self) -> str:
        return self._name

    def list_tools(self) -> List[ToolSpec]:
        return [
            ToolSpec(
                name="ping",
                description=self._tag,
                kind="sync",
                provider=self._name,
                visible_to=self._visible_to,
            )
        ]

    async def invoke(self, invocation: ToolInvocation) -> ToolExecutionResult:
        if self._fail_invoke:
            raise RuntimeError(f"{self._tag} broken")
        return ToolExecutionResult(tool_name=invocation.tool_name, success=True, content=self._tag)


async def test_duplicate_provider_does_not_split_ownership_or_visible_to(registry: ToolRegistry) -> None:
    """默认先注册保留时，被跳过的同名后注册 Provider 不得覆写旧主的 _tool_owner 或 _visible_to。"""
    first = _TaggedProvider("dup", category="mcp", visible_to=["streamer"], tag="first")
    second = _TaggedProvider("dup", category="game", visible_to=["minecraft"], tag="second")

    assert registry.register_provider(first) == 1
    assert registry.register_provider(second) == 0

    assert registry.provider_of_tool("dup_ping") is first
    assert registry.visible_to_of("dup_ping") == ["streamer"]
    assert next(s for s in registry.list_tools() if s.full_name == "dup_ping").description == "first"
    res = await registry.invoke(ToolInvocation(tool_name="dup_ping"))
    assert res.success and res.content == "first"


async def test_replace_existing_provider_transfers_ownership_and_survives_old_unregister(
    registry: ToolRegistry,
) -> None:
    """显式 replace_existing=True 接管同名工具槽位、清空旧熔断历史，且卸载旧主不误伤新主。"""
    first = _TaggedProvider("shared", category="mcp", visible_to=["streamer"], tag="old", fail_invoke=True)

    # 用低阈值熔断旧工具，确认新主接管后会清掉旧主的熔断计数
    strict_registry = ToolRegistry(failure_threshold=1)
    assert strict_registry.register_provider(first) == 1
    await strict_registry.invoke(ToolInvocation(tool_name="shared_ping"))
    assert strict_registry.is_tripped("shared_ping") is True

    second = _TaggedProvider("shared", category="game", visible_to=["minecraft"], tag="new")
    assert strict_registry.register_provider(second, replace_existing=True) == 1
    assert strict_registry.is_tripped("shared_ping") is False
    assert strict_registry.provider_of_tool("shared_ping") is second
    assert strict_registry.visible_to_of("shared_ping") == ["minecraft"]
    assert {s.full_name for s in strict_registry.list_tools(category="game")} == {"shared_ping"}

    # 卸载已被接管的旧主不得误删新主的工具与分类
    assert strict_registry.unregister_provider(first) == 0
    assert strict_registry.provider_of_tool("shared_ping") is second
    res = await strict_registry.invoke(ToolInvocation(tool_name="shared_ping"))
    assert res.success and res.content == "new"


# invoke 出口埋点：工具调用观测记录（call_recorder 回调）


async def test_each_invoke_path_records_exactly_one_observation() -> None:
    """五条返回路径（未知/停用/熔断短路/执行成功/执行异常）每条恰好产出一条正确结局的记录。"""
    unknown_store: list[ToolCallObservation] = []
    disabled_store: list[ToolCallObservation] = []
    success_store: list[ToolCallObservation] = []
    error_store: list[ToolCallObservation] = []
    circuit_store: list[ToolCallObservation] = []

    def _recorder_for(store: list[ToolCallObservation]):
        async def recorder(observation: ToolCallObservation) -> None:
            store.append(observation)

        return recorder

    # 未知工具：短路路径无 spec，工具名与结局用请求侧信息
    unknown_registry = ToolRegistry(call_recorder=_recorder_for(unknown_store))
    await unknown_registry.invoke(ToolInvocation(tool_name="no_such_tool", source="planner-react"))
    (observation,) = unknown_store
    assert observation.outcome == TOOL_CALL_OUTCOME_UNKNOWN_TOOL and observation.tool_name == "no_such_tool"
    assert observation.caller_source == "planner-react"

    # 已停用拒回
    disabled_registry = ToolRegistry(call_recorder=_recorder_for(disabled_store))
    disabled_registry.register(ToolSpec(name="flaky", description="d", kind="sync"), _ok)
    disabled_registry.apply_disabled(["flaky"])
    await disabled_registry.invoke(ToolInvocation(tool_name="flaky", source="planner-react"))
    (observation,) = disabled_store
    assert observation.outcome == TOOL_CALL_OUTCOME_DISABLED and observation.tool_name == "flaky"

    # 执行成功：工具名用注册全名
    success_registry = ToolRegistry(call_recorder=_recorder_for(success_store))
    success_registry.register(ToolSpec(name="flaky", description="d", kind="sync", provider="game"), _ok)
    await success_registry.invoke(ToolInvocation(tool_name="game_flaky", source="planner-react"))
    (observation,) = success_store
    assert observation.outcome == TOOL_CALL_OUTCOME_SUCCESS and observation.tool_name == "game_flaky"
    assert observation.error_message == ""

    # 执行异常：结局 error，错误文案来自结果的 error_message
    error_registry = ToolRegistry(call_recorder=_recorder_for(error_store))

    async def bad(inv: ToolInvocation) -> ToolExecutionResult:
        raise RuntimeError("boom!")

    error_registry.register(ToolSpec(name="flaky", description="d", kind="sync"), bad)
    result = await error_registry.invoke(ToolInvocation(tool_name="flaky"))
    (observation,) = error_store
    assert result.success is False
    assert observation.outcome == TOOL_CALL_OUTCOME_ERROR and "boom!" in observation.error_message

    # 熔断短路：低阈值让第一次执行失败跳闸，第二次调用被拒
    circuit_registry = ToolRegistry(failure_threshold=1, call_recorder=_recorder_for(circuit_store))
    circuit_registry.register(ToolSpec(name="flaky", description="d", kind="sync"), bad)
    await circuit_registry.invoke(ToolInvocation(tool_name="flaky"))  # 第一次：执行失败（error）
    await circuit_registry.invoke(ToolInvocation(tool_name="flaky"))  # 第二次：熔断短路（circuit_tripped）
    assert [o.outcome for o in circuit_store] == [TOOL_CALL_OUTCOME_ERROR, TOOL_CALL_OUTCOME_CIRCUIT_TRIPPED]
    assert circuit_store[1].error_message == "工具已熔断，探活恢复中"


async def test_short_circuit_records_even_without_tool_result_event() -> None:
    """熔断短路此前不广播 tool.result 事件，但埋点必须落一条 circuit_tripped 记录。"""
    store: list[ToolCallObservation] = []

    async def recorder(observation: ToolCallObservation) -> None:
        store.append(observation)

    bus = EventBus(enable_stats=False)
    received: list[str] = []

    async def on_result(event_name: str, payload: ToolResultPayload, source: str) -> None:
        received.append(event_name)

    bus.on("tool.result.#", on_result, ToolResultPayload)

    async def boom(inv: ToolInvocation) -> ToolExecutionResult:
        raise RuntimeError("boom")

    registry = ToolRegistry(event_bus=bus, failure_threshold=1, call_recorder=recorder)
    registry.register(ToolSpec(name="greet", description="d", kind="sync"), boom)
    await registry.invoke(ToolInvocation(tool_name="greet"))  # 第一次：执行失败，广播事件 + 记 error
    await registry.invoke(ToolInvocation(tool_name="greet"))  # 第二次：已熔断，短路不广播事件
    await bus.wait_until_drained()

    assert received == ["tool.result.greet"]
    assert [o.outcome for o in store] == [TOOL_CALL_OUTCOME_ERROR, TOOL_CALL_OUTCOME_CIRCUIT_TRIPPED]
    assert all(o.tool_name == "greet" for o in store)


async def test_recorder_failure_does_not_affect_invoke_return_or_events() -> None:
    """记录回调抛异常时 invoke 返回值与 tool.result 事件行为不受影响（只记 warning）。"""
    bus = EventBus(enable_stats=False)
    received: list[str] = []

    async def on_result(event_name: str, payload: ToolResultPayload, source: str) -> None:
        received.append(event_name)

    bus.on("tool.result.#", on_result, ToolResultPayload)

    async def broken_recorder(observation: ToolCallObservation) -> None:
        raise RuntimeError("db down")

    registry = ToolRegistry(event_bus=bus, call_recorder=broken_recorder)
    registry.register(ToolSpec(name="my_tool", description="d", kind="sync"), _ok)
    result = await registry.invoke(ToolInvocation(tool_name="my_tool", source="test"))
    await bus.wait_until_drained()

    assert result.success is True and result.content == "ok"
    assert received == ["tool.result.my_tool"]


async def test_observation_carries_invocation_context() -> None:
    """观测记录透传调用的 source / invoking_agent / round_id 与起止时刻。"""
    store: list[ToolCallObservation] = []

    async def recorder(observation: ToolCallObservation) -> None:
        store.append(observation)

    registry = ToolRegistry(call_recorder=recorder)
    registry.register(ToolSpec(name="ctx", description="d", kind="sync"), _ok)
    await registry.invoke(
        ToolInvocation(
            tool_name="ctx",
            source="minecraft-react",
            invoking_agent="minecraft",
            round_id="round-7",
        )
    )

    (observation,) = store
    assert observation.caller_source == "minecraft-react"
    assert observation.invoking_agent == "minecraft"
    assert observation.round_id == "round-7"
    assert observation.started_ms > 0 and observation.ended_ms >= observation.started_ms
    assert observation.duration_ms == observation.ended_ms - observation.started_ms
    assert observation.error_message == ""
