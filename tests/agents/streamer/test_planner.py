"""Planner ReAct 循环：工具列表、reply 收尾 / 自然终止 / 超步、registry 路由与观察回灌、降级、上下文与记忆、消息构成"""

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agents.streamer.planner import Planner, PlannerConfig, PlannerEnv
from src.agents.streamer.planner_prompt_blocks import PromptBlocks
from src.agents.streamer.room_state import RoomState
from src.agents.streamer.timeline import GameEventBatch, PlayerNote
from src.agents.streamer.trigger_cause import TriggerCause, TriggerKind
from src.modules.llm.payload import Response, ToolCall
from src.modules.storage.models.memory import ArchiveLine, Commitment
from src.modules.tools.models import ToolExecutionResult, ToolSpec
from src.modules.tools.provider import make_provider_from_specs
from src.modules.tools.registry import ToolRegistry
from src.modules.utils.time_utils import now_ms


def _tc(name: str, args: dict, call_id: str = "c1") -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=args)


def _resp(content: str = "", tool_calls: list | None = None) -> Response:
    return Response(success=True, content=content, tool_calls=tool_calls or [])


def _spec(name: str, provider: str = "x", schema: dict | None = {"type": "object"}) -> ToolSpec:  # noqa: B006
    return ToolSpec(name=name, description=name, parameters_schema=schema, kind="sync", provider=provider)


def _registry_mock(*specs: ToolSpec, result: ToolExecutionResult | None = None) -> MagicMock:
    registry = MagicMock()
    registry.list_tools.return_value = list(specs)
    if result is not None:
        registry.invoke = AsyncMock(return_value=result)
    return registry


_REPLY_RESULT = ToolExecutionResult(
    tool_name="streamer_reply",
    success=True,
    structured_content={
        "speech": "测试回复",
        "emotion": {"name": "happy", "intensity": 0.6},
        "actions": [],
        "metadata": {"target": "u1"},
    },
)


def _make_planner(
    chat_responses: list | None = None,
    registry: Any | None = None,
    reply_provider: Any | None = None,
    context_enabled: bool = True,
    max_steps: int = 8,
    elapsed_live_provider: Any | None = None,
    brief_provider: Any | None = None,
    brief_ids_provider: Any | None = None,
    commitment_lookup: Any | None = None,
    brief_archive_ids_provider: Any | None = None,
    archive_lookup: Any | None = None,
    memory_cues_provider: Any | None = None,
    used_archive_ids_provider: Any | None = None,
    game_lead_agent_provider: Any | None = None,
) -> tuple[Planner, MagicMock, MagicMock]:
    """mock LLM（generate）+ mock prompt_service；缺省真注册表 + 注册成功的 reply（reply 经 registry.invoke）。"""
    llm = MagicMock()
    llm.generate = AsyncMock(side_effect=list(chat_responses or []))
    prompt = MagicMock()
    prompt.render = MagicMock(return_value="SYSTEM_PROMPT")

    reg = registry if registry is not None else ToolRegistry()
    prov = reply_provider
    if prov is None:
        prov = MagicMock()
        prov.invoke = AsyncMock(return_value=_REPLY_RESULT)
    if isinstance(reg, ToolRegistry) and not reg.has("streamer_reply"):
        spec = ToolSpec(name="reply", description="主播发言出口", kind="sync", provider="streamer")
        reg.register_provider(make_provider_from_specs("streamer", [(spec, lambda inv: prov.invoke(inv))]))

    planner = Planner(
        config=PlannerConfig(planner_max_steps=max_steps),
        llm_service=llm,
        prompt_service=prompt,
        room_state=RoomState(),
        tool_registry=reg,
        context_enabled=context_enabled,
        env=PlannerEnv(
            reply_provider_factory=lambda: prov,
            elapsed_live_provider=elapsed_live_provider,
            brief_provider=brief_provider,
            brief_ids_provider=brief_ids_provider,
            commitment_lookup=commitment_lookup,
            brief_archive_ids_provider=brief_archive_ids_provider,
            archive_lookup=archive_lookup,
            memory_cues_provider=memory_cues_provider,
            used_archive_ids_provider=used_archive_ids_provider,
            game_lead_agent_provider=game_lead_agent_provider,
        ),
    )
    return planner, llm, prompt


def _msg(text: str = "hi", mid: str = "m1") -> Any:
    msg = MagicMock()
    msg.content, msg.message_id, msg.message_type, msg.platform = text, mid, "danmaku", "bilibili"
    msg.user.name, msg.user.id = "观众", "u_观众"
    return msg


def _history_msg(role: str, content: str, *, message_id: str = "") -> Any:
    msg = MagicMock()
    msg.role = MagicMock(value=role)
    msg.content, msg.message_id = content, message_id
    msg.sender_name = "观众A" if role == "user" else "主播"
    msg.message_type = "danmaku" if role == "user" else "speak"
    return msg


def _reference_message(llm: Any) -> Any:
    """参考段 = 发给 LLM 的消息序列中最后一条 user 消息（序列尾，循环追加在其后）。"""
    return next((m for m in reversed(llm.generate.await_args.args[0]) if m["role"] == "user"), None)


def _tool_messages(llm: Any, call_index: int) -> list:
    return [m for m in llm.generate.await_args_list[call_index].args[0] if m.get("role") == "tool"]


def test_tool_list_comes_straight_from_the_registry() -> None:
    """for_agent("streamer") 注册表结果，全名直出，无二次筛选；registry 缺失时为空。"""
    registry = _registry_mock(_spec("get_work_log", "minecraft"), _spec("reply", "streamer", None))
    # 定义形状由工具域 llm_defs 统一生成（planner 直调模块函数，不经 registry 方法）
    planner, _llm, _prompt = _make_planner(registry=registry)
    tool_list = planner._build_tool_list()
    assert [f["name"] for f in tool_list] == ["minecraft_get_work_log", "streamer_reply"]
    assert all(f["context_section"] == "system_tools" for f in tool_list)

    bare = Planner(
        config=PlannerConfig(), llm_service=MagicMock(), prompt_service=MagicMock(), room_state=RoomState(), tool_registry=None,
        env=PlannerEnv(reply_provider_factory=MagicMock),
    )  # fmt: skip
    assert bare._build_tool_list() == []


async def test_reply_ends_loop_and_natural_termination_is_silent() -> None:
    planner, llm, _prompt = _make_planner(
        [_resp(tool_calls=[_tc("streamer_reply", {"topic_summary": "t", "target": "m1"})])]
    )
    outcome = await planner.plan([_msg()])
    assert (outcome.replied, outcome.speech, outcome.silent_reason) == (True, "测试回复", None)
    assert (outcome.steps, outcome.tool_trace) == (1, ["streamer_reply"])
    assert llm.generate.await_count == 1  # 说话即收尾

    planner, llm, _prompt = _make_planner([_resp("")])
    outcome = await planner.plan([_msg()])
    assert (outcome.replied, outcome.silent_reason, llm.generate.await_count) == (False, "natural", 1)


async def test_plain_text_reply_gets_one_protocol_retry_then_replies_legally() -> None:
    """有观众输入时把回复写成纯文本且未调工具：最多一次协议纠正，纠正后合法调用 streamer_reply 即正常出声。"""
    provider = MagicMock()
    provider.invoke = AsyncMock(return_value=_REPLY_RESULT)
    planner, llm, _prompt = _make_planner(
        [
            _resp("这是完整回复，但没有调用任何工具"),
            _resp(tool_calls=[_tc("streamer_reply", {"topic_summary": "t", "target": "m1"})]),
        ],
        reply_provider=provider,
    )

    outcome = await planner.plan([_msg()])

    assert outcome.replied is True and outcome.speech == "测试回复"
    assert outcome.silent_reason is None
    assert llm.generate.await_count == 2
    retry_request = llm.generate.await_args_list[1].args[0]
    assert any("streamer_reply" in str(m.get("content", "")) for m in retry_request if m.get("role") == "user")


async def test_plain_text_still_violates_protocol_after_retry_is_recorded_separately() -> None:
    """纠正后仍然只回纯文本：不多次重试、不把原文交给 TTS，静默原因单记为 plain_text_dropped。"""
    provider = MagicMock()
    provider.invoke = AsyncMock(return_value=_REPLY_RESULT)
    planner, llm, _prompt = _make_planner(
        [
            _resp("内部计划：先去砍树，再回来做水车"),
            _resp("还是想直接说，但不调用工具"),
        ],
        reply_provider=provider,
    )

    outcome = await planner.plan([_msg()])

    assert outcome.replied is False
    assert outcome.speech is None
    assert outcome.silent_reason == "plain_text_dropped"
    assert llm.generate.await_count == 2
    provider.invoke.assert_not_called()


async def test_autonomous_silence_and_empty_danmaku_response_are_not_retried() -> None:
    """正常自主沉默（无交流输入）与没打算开口的弹幕窗都不触发协议重试。"""
    planner, llm, _prompt = _make_planner([_resp("内心盘算，不打算说话")])
    proactive = await planner.plan([], proactive=True, trigger_cause=TriggerCause(kind=TriggerKind.COLD))
    assert (proactive.replied, proactive.silent_reason, llm.generate.await_count) == (False, "natural", 1)

    planner, llm, _prompt = _make_planner([_resp("")])
    quiet = await planner.plan([_msg()])
    assert (quiet.replied, quiet.silent_reason, llm.generate.await_count) == (False, "natural", 1)


async def test_plain_text_retry_state_is_isolated_between_concurrent_rounds() -> None:
    """两轮并发各有自己的纯文本纠错状态与回复结果，不串消息也不共享重试次数。"""
    provider_a = MagicMock()
    provider_a.invoke = AsyncMock(
        return_value=ToolExecutionResult(
            tool_name="streamer_reply",
            success=True,
            structured_content={"speech": "回复A", "emotion": {"name": "neutral", "intensity": 0.5}},
        )
    )
    provider_b = MagicMock()
    provider_b.invoke = AsyncMock(
        return_value=ToolExecutionResult(
            tool_name="streamer_reply",
            success=True,
            structured_content={"speech": "回复B", "emotion": {"name": "neutral", "intensity": 0.5}},
        )
    )
    planner_a, llm_a, _ = _make_planner(
        [
            _resp("A 的纯文本"),
            _resp(tool_calls=[_tc("streamer_reply", {"topic_summary": "A"})]),
        ],
        reply_provider=provider_a,
    )
    planner_b, llm_b, _ = _make_planner(
        [
            _resp(tool_calls=[_tc("streamer_reply", {"topic_summary": "B"})]),
        ],
        reply_provider=provider_b,
    )

    outcome_a, outcome_b = await asyncio.gather(planner_a.plan([_msg("A")]), planner_b.plan([_msg("B")]))

    assert (outcome_a.speech, outcome_a.silent_reason, llm_a.generate.await_count) == ("回复A", None, 2)
    assert (outcome_b.speech, outcome_b.silent_reason, llm_b.generate.await_count) == ("回复B", None, 1)


async def test_registry_tool_observation_is_fed_back_then_reply_ends() -> None:
    registry = _registry_mock(
        _spec("minecraft_get_state", "minecraft"),
        result=ToolExecutionResult(tool_name="minecraft_get_state", success=True, structured_content={"todo": []}),
    )
    steps = [
        _resp(tool_calls=[_tc("minecraft_get_state", {}, "c1")]),
        _resp(tool_calls=[_tc("streamer_reply", {"topic_summary": "t"}, "c2")]),
    ]
    planner, llm, _prompt = _make_planner(steps, registry=registry)

    outcome = await planner.plan([_msg()])
    assert outcome.replied is True and outcome.tool_trace == ["minecraft_get_state", "streamer_reply"]
    observation = _tool_messages(llm, 1)[0]  # 第二轮 messages 带 tool role + tool_call_id 关联
    assert observation["tool_call_id"] == "c1" and '"todo"' in observation["content"]


async def test_tool_failure_is_fed_back_and_max_steps_goes_silent() -> None:
    failing = ToolExecutionResult(tool_name="tool_x", success=False, error_message="world not loaded")
    planner, llm, _prompt = _make_planner(
        [_resp(tool_calls=[_tc("tool_x", {}, "c1")]), _resp()], registry=_registry_mock(_spec("tool_x"), result=failing)
    )
    outcome = await planner.plan([_msg()])
    assert outcome.replied is False and "world not loaded" in _tool_messages(llm, 1)[0]["content"]

    ok = ToolExecutionResult(tool_name="tool_x", success=True, structured_content={"ok": True})
    looping = [_resp(tool_calls=[_tc("tool_x", {}, f"c{i}")]) for i in range(20)]
    planner, llm, _prompt = _make_planner(looping, registry=_registry_mock(_spec("tool_x"), result=ok), max_steps=3)
    outcome = await planner.plan([_msg()])
    assert (outcome.silent_reason, outcome.steps, llm.generate.await_count) == ("max_steps", 3, 3)


async def test_failures_degrade_without_raising() -> None:
    # reply Provider 未绑定：观察报错，LLM 可调整或自然终止
    unbound = Planner(
        config=PlannerConfig(planner_max_steps=3), llm_service=MagicMock(), prompt_service=MagicMock(), room_state=RoomState(),
        tool_registry=MagicMock(),
    )  # fmt: skip
    unbound._llm_service.generate = AsyncMock(
        side_effect=[_resp(tool_calls=[_tc("streamer_reply", {"topic_summary": "t"})]), _resp()]
    )
    outcome = await unbound.plan([_msg()])
    assert (outcome.replied, outcome.silent_reason) == (False, "natural")

    planner, _llm, prompt = _make_planner([_resp(content="思考中")])
    outcome = await planner.plan([_msg()])
    assert outcome.raw_content == "思考中"  # 原始输出随 outcome 带回
    planner._llm_service.generate = AsyncMock(side_effect=RuntimeError("boom"))
    outcome = await planner.plan([_msg()])
    assert (outcome.silent_reason, outcome.error is not None) == ("llm_error", True)
    assert "boom" in outcome.error

    prompt.render = MagicMock(side_effect=RuntimeError("template missing"))
    outcome = await planner.plan([_msg()])
    assert outcome.silent_reason == "prompt_render_failed" and "template missing" in (outcome.error or "")


async def test_context_assembly_paths() -> None:
    # 禁用上下文：裸消息路径，系统提示词只渲染 behavior_style
    planner, llm, prompt = _make_planner([_resp()], context_enabled=False)
    await planner.plan([_msg("主播好")], history=[])
    messages = llm.generate.await_args.args[0]
    assert messages[1]["role"] == "user" and "主播好" in messages[1]["content"]
    prompt.render.assert_called_once()
    assert prompt.render.call_args.args[0] == "amaidesu_planner_react"

    # forced 标注进参考段（序列尾）；本轮新写入的游戏事件不再重放进参考段——
    # 它们已在决策回合边界追加进对话历史，只有状态跃迁事实块汇总进参考段；字符级 topics 不进 prompt
    planner, llm, _prompt = _make_planner([_resp()])
    planner._room_state.update(_msg("来个落地水"))
    planner._room_state.update(_msg("来个落地水"))
    await planner.plan(
        [_msg()],
        forced=True,
        # 事实块随批次由时间线携带（facts_text），planner 不再自己从行提取
        game_batch=GameEventBatch(
            events=("[20:01 游戏·report] 刚挖到钻石",),
            facts_text="[20:01 游戏·report] 刚挖到钻石",
        ),
    )
    reference = _reference_message(llm)["content"]
    assert "强制回应" in reference and "【当前状态（客观事实）】" in reference and "关键变化" not in reference


@pytest.mark.parametrize(
    ("provider", "expected"),
    [(lambda: 75 * 60_000, "已开播时长: 1 小时 15 分钟"), (None, None), ("boom", None)],
    ids=["provided", "missing", "raises"],
)
async def test_elapsed_live_duration_line(provider, expected) -> None:
    def _boom() -> int:
        raise RuntimeError("rundown down")

    planner, llm, _prompt = _make_planner([_resp()], elapsed_live_provider=_boom if provider == "boom" else provider)
    outcome = await planner.plan([_msg()])  # provider 异常降级为省略该行，不阻断决策
    reference = _reference_message(llm)["content"]
    assert outcome.silent_reason == "natural"
    assert (expected in reference) if expected else ("已开播时长" not in reference)


def test_dialogue_messages_use_native_roles_and_dedup_only_the_tail() -> None:
    planner, _llm, _prompt = _make_planner()
    history = [
        _history_msg("user", "大家好呀", message_id="m1"),
        _history_msg("assistant", "晚上好啊", message_id="m2"),
    ]
    messages = planner._build_dialogue_messages([_msg("主播好", mid="m9")], history)
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    assert "大家好呀" in messages[0]["content"] and "晚上好啊" in messages[1]["content"]
    assert "主播好" in messages[2]["content"] and "[id:m9]" in messages[2]["content"]

    # 历史尾部与本批同 id 的消息剔除；更早的同文保留
    history = [
        _history_msg("user", "上次也说过落地水", message_id="m1"),
        _history_msg("user", "来个落地水", message_id="m9"),
    ]
    joined = "\n".join(m["content"] for m in planner._build_dialogue_messages([_msg("来个落地水", mid="m9")], history))
    assert joined.count("来个落地水") == 1 and "上次也说过落地水" in joined


async def test_batch_is_not_duplicated_from_history_tail_in_the_sent_messages() -> None:
    planner, llm, _prompt = _make_planner([_resp()])
    history = [_history_msg("user", "大家好呀", message_id="m1"), _history_msg("user", "来个落地水", message_id="m9")]
    await planner.plan([_msg("来个落地水", mid="m9")], history=history)

    dialogue = [m for m in llm.generate.await_args.args[0] if m["role"] in ("user", "assistant")][:-1]  # 去掉参考段
    joined = "\n".join(m["content"] for m in dialogue)
    assert joined.count("来个落地水") == 1 and "大家好呀" in joined


def _system_message(llm: Any, call_index: int = -1) -> str:
    return llm.generate.await_args_list[call_index].args[0][0]["content"]


async def test_brief_rides_at_system_prompt_tail_not_in_reference() -> None:
    """记忆摘要接在系统提示词末尾（整场不变，跨决策回合逐字一致可吃前缀缓存），参考段里不出现。"""
    brief = "# 她记得的事（内部参考；以眼前为准，用不上就不提）\n上一场：\n- [档#41] 挖到了钻石"
    planner, llm, _prompt = _make_planner([_resp(), _resp()], brief_provider=lambda: brief)

    await planner.plan([_msg("第一窗")], rundown_text="## 开场")
    await planner.plan([_msg("第二窗", mid="m2")], rundown_text="## 开场")

    system = _system_message(llm)
    assert system == "SYSTEM_PROMPT\n\n" + brief
    assert _system_message(llm, 0) == system
    assert "挖到了钻石" not in _reference_message(llm)["content"]


async def test_brief_omitted_when_absent_or_unreadable() -> None:
    """没有记忆摘要时系统提示词保持原样；记忆摘要读失败只省这一段，决策照常。"""
    planner, llm, _prompt = _make_planner([_resp()])
    await planner.plan([_msg()])
    assert _system_message(llm) == "SYSTEM_PROMPT"

    def broken() -> str:
        raise RuntimeError("简报坏了")

    planner, llm, _prompt = _make_planner([_resp()], brief_provider=broken)
    await planner.plan([_msg()])
    assert _system_message(llm) == "SYSTEM_PROMPT"


# ---------------------------------------------------------------------------
# 当前游戏的玩法：按工具清单说明拼装，经 game_rules 注入系统提示词
# ---------------------------------------------------------------------------


class _GuideProvider:
    """最小工具桩：一个对主播可见的工具 + 一段使用说明。"""

    category = "game"

    def __init__(self, name: str, guide: str, visible_to: list[str] | None = None) -> None:
        self._name = name
        self._guide = guide
        self._visible_to = visible_to

    @property
    def name(self) -> str:
        return self._name

    def list_tools(self):
        return [ToolSpec(name="act", description="动作", kind="sync", provider=self._name, visible_to=self._visible_to)]

    async def invoke(self, invocation):  # type: ignore[no-untyped-def]
        return ToolExecutionResult(tool_name=invocation.tool_name, success=True)

    def guide_for(self, agent_name: str) -> str:
        return self._guide


def test_game_rules_without_guides_says_no_game() -> None:
    """没有任何游戏工具清单：玩法段明说没有游戏，模型不对不存在的游戏工具硬凑动作。"""
    planner, _llm, _prompt = _make_planner()

    assert planner._render_game_rules() == PromptBlocks.NO_GAME_RULES


def test_game_rules_lists_remote_game_guide_without_delegate_rules() -> None:
    """只有遥控型游戏：玩法段就是它的说明，不追加委派守则（prompt 只渲染主模板）。"""
    reg = ToolRegistry()
    reg.register_provider(_GuideProvider("game_x", "X 是遥控型游戏：用 game_x_act 按一下"))
    planner, _llm, prompt = _make_planner(registry=reg)

    rules = planner._render_game_rules()

    assert rules == "- X 是遥控型游戏：用 game_x_act 按一下"
    prompt.render.assert_not_called()


def test_game_rules_appends_delegate_rules_when_framework_guide_present() -> None:
    """framework 工具清单给出说明（有能接收委派的 Agent）：玩法段追加委派守则子模板。"""
    reg = ToolRegistry()
    reg.register_provider(_GuideProvider("framework", "委派型游戏：mc=...", visible_to=["*"]))
    reg.register_provider(_GuideProvider("mc", "Minecraft 走委派"))
    planner, _llm, prompt = _make_planner(registry=reg)
    prompt.render = MagicMock(return_value="【委派守则】")

    rules = planner._render_game_rules()

    assert rules.split(chr(10)) == ["- 委派型游戏：mc=...", "- Minecraft 走委派", "【委派守则】"]
    prompt.render.assert_called_once_with(PromptBlocks.DELEGATE_RULES_TEMPLATE)


@pytest.mark.asyncio
async def test_system_prompt_render_receives_game_rules() -> None:
    """plan() 渲染系统提示词时把拼好的玩法段作为 game_rules 变量传给模板。"""
    reg = ToolRegistry()
    reg.register_provider(_GuideProvider("game_x", "X 的玩法"))
    planner, _llm, prompt = _make_planner(chat_responses=[_resp()], registry=reg)

    await planner.plan([_msg("主播好")])

    kwargs = prompt.render.call_args.kwargs
    assert prompt.render.call_args.args[0] == "amaidesu_planner_react"
    assert kwargs["game_rules"] == "- X 的玩法"


# ---------------------------------------------------------------------------
# 点名 use_memory：编号前缀与回传形态
# ---------------------------------------------------------------------------

_BRIEF_WITH_COMMITMENT = "# 她记得的事（内部参考）\n- [约#7] 讲完鬼故事的结局"


def _commitment(commitment_id: int = 7) -> Commitment:
    return Commitment(
        id=commitment_id,
        what="讲完鬼故事的结局",
        quote="下次接着讲那个鬼故事的结局",
        status="open",
        created_at_ms=1,
        updated_at_ms=1,
    )


def _reply_with_memory(use_memory: Any) -> list:
    return [
        _resp(
            tool_calls=[
                _tc(
                    "streamer_reply",
                    {
                        "topic_summary": "t",
                        "is_novel": True,
                        "emotion": "happy",
                        "intensity": 0.5,
                        "use_memory": use_memory,
                    },
                )
            ]
        )
    ]


def _said(name: str) -> PlayerNote:
    return PlayerNote(who=name, said=True, line=f"[00:10 minecraft 游戏公屏] 玩家 {name}：要不要一起")


def _reply_about_alex(target: str = "", to_player: str = "") -> list:
    """一句在接 Alex 游戏公屏话的回复（话题摘要点到他）；可另填 target 与 to_player。"""
    args: dict = {
        "topic_summary": "接 Alex 在游戏公屏说的话",
        "is_novel": True,
        "emotion": "happy",
        "intensity": 0.5,
    }
    if target:
        args["target"] = target
    if to_player:
        args["to_player"] = to_player
    return [_resp(tool_calls=[_tc("streamer_reply", args)])]


@pytest.mark.parametrize(
    ("speakers", "expected"),
    [
        ((("minecraft", "uuid-a"),), ("minecraft", "uuid-a")),
        ((("minecraft", "uuid-a"), ("minecraft", "uuid-b")), ("", "")),
        ((("minecraft", "uuid-a"), ("minecraft", "?")), ("", "")),
        ((), ("", "")),
    ],
    ids=["只有一位玩家开口", "两位玩家开口", "有认不出的人插话", "没人开口"],
)
async def test_her_line_answers_a_player_only_when_he_alone_spoke(speakers: tuple, expected: tuple) -> None:
    """本回合游戏公屏只来自一位核对过的玩家、她这句又是在回他时，这一窗说的话记成在回应他；否则不猜。"""
    provider = MagicMock()
    provider.invoke = AsyncMock(return_value=_REPLY_RESULT)
    planner, _llm, _prompt = _make_planner(_reply_about_alex(), reply_provider=provider)
    names = {"uuid-a": "Alex", "uuid-b": "Steve"}
    notes = tuple(_said(names[uuid]) for _game, uuid in speakers if uuid in names)

    outcome = await planner.plan([], game_batch=GameEventBatch(chat_speakers=speakers, player_notes=notes))

    assert outcome.replied is True and outcome.reply_player == expected


@pytest.mark.parametrize(
    ("batch", "target", "expected"),
    [
        (True, "m1", ("", "")),
        (True, "[id:m1]", ("", "")),
        (True, "要不要一起", ("", "")),
        (True, "Alex 说的房子", ("minecraft", "uuid-a")),
        (False, "m1", ("minecraft", "uuid-a")),
    ],
    ids=[
        "按编号点了本回合的弹幕：对象是观众",
        "照提示词抄成 [id:…] 写法点了本回合的弹幕：对象是观众",
        "按原文片段点了本回合的弹幕：对象是观众",
        "拿游戏公屏原话当目标、对不上弹幕：照旧在回应玩家",
        "本回合没有弹幕：点的不是弹幕，照旧在回应玩家",
    ],
)
async def test_her_line_answering_a_danmaku_is_not_recorded_as_answering_a_player(
    batch: bool, target: str, expected: tuple
) -> None:
    """回应目标对得上本回合一条弹幕（编号或原文）时，即使本回合只有一位玩家在游戏公屏开口，也不记成在回应他。"""
    provider = MagicMock()
    provider.invoke = AsyncMock(return_value=_REPLY_RESULT)
    planner, _llm, _prompt = _make_planner(_reply_about_alex(target), reply_provider=provider)

    outcome = await planner.plan(
        [_msg("主播要不要一起挖矿")] if batch else [],
        game_batch=GameEventBatch(chat_speakers=(("minecraft", "uuid-a"),), player_notes=(_said("Alex"),)),
    )

    assert outcome.replied is True and outcome.reply_player == expected


async def test_reply_names_the_player_she_actually_answers_not_the_one_who_spoke() -> None:
    """玩家乙扔来钻石、同一窗玩家甲在游戏公屏说"晚上好"，她要谢乙：没点名、话题也没提到甲时不补成甲；
    点名乙时回应对象就是乙，落库也记成在回应乙（否则她接住乙的那句进不了玩家自述候选）；
    点的名对不上找过她的人时都不填。"""
    gift = PlayerNote(
        who="玩家乙",
        said=False,
        line="[00:10 minecraft 动作] 玩家 玩家乙 朝我扔了 3 个钻石",
        game="minecraft",
        uuid="uuid-乙",
    )
    hello = PlayerNote(
        who="玩家甲",
        said=True,
        line="[00:10 minecraft 游戏公屏] 玩家 玩家甲：晚上好",
        game="minecraft",
        uuid="uuid-甲",
    )
    batch = GameEventBatch(chat_speakers=(("minecraft", "uuid-甲"),), player_notes=(gift, hello))

    for to_player, expected, recorded in (
        ("", "", ("", "")),
        ("玩家乙", "玩家乙", ("minecraft", "uuid-乙")),
        ("玩家 玩家乙", "玩家乙", ("minecraft", "uuid-乙")),
        ("编出来的人", "", ("", "")),
    ):
        provider = MagicMock()
        provider.invoke = AsyncMock(return_value=_REPLY_RESULT)
        args: dict = {"topic_summary": "谢玩家乙扔来的钻石", "is_novel": True, "emotion": "happy", "intensity": 0.5}
        if to_player:
            args["to_player"] = to_player
        planner, _llm, _prompt = _make_planner(
            [_resp(tool_calls=[_tc("streamer_reply", args)])], reply_provider=provider
        )

        outcome = await planner.plan([], game_batch=batch)

        attachment = provider.invoke.await_args.args[0].attachment
        assert attachment.reply_to == expected, to_player
        assert outcome.reply_player == recorded, to_player


async def test_thanks_in_a_later_window_is_recorded_for_the_named_player() -> None:
    """乙的礼上一窗写入、这一窗才谢：点名乙时按最近几分钟留着的条目记成在回应乙；
    乙认不出是谁（条目没有 UUID）时回应对象照填，落库不记。"""
    for uuid, recorded in (("uuid-乙", ("minecraft", "uuid-乙")), ("", ("", ""))):
        gift = PlayerNote(
            who="玩家乙",
            said=False,
            line="[00:10 minecraft 动作] 玩家 玩家乙 朝我扔了 3 个钻石",
            timestamp_ms=now_ms(),
            game="minecraft" if uuid else "",
            uuid=uuid,
        )
        provider = MagicMock()
        provider.invoke = AsyncMock(return_value=_REPLY_RESULT)
        planner, _llm, _prompt = _make_planner(
            [_resp("先看看"), _resp(tool_calls=[_tc("streamer_reply", _THANKS)])], reply_provider=provider
        )
        await planner.plan([], game_batch=GameEventBatch(player_notes=(gift,)))

        outcome = await planner.plan([], game_batch=GameEventBatch())

        assert provider.invoke.await_args.args[0].attachment.reply_to == "玩家乙", uuid
        assert outcome.reply_player == recorded, uuid


def _gift_and_hello() -> GameEventBatch:
    """玩家乙扔来钻石、玩家甲在游戏公屏打招呼（时刻取现在：最近几分钟的条目才留到下一窗）。"""
    at = now_ms()
    gift = PlayerNote(
        who="玩家乙", said=False, line="[00:10 minecraft 动作] 玩家 玩家乙 朝我扔了 3 个钻石", timestamp_ms=at
    )
    hello = PlayerNote(who="玩家甲", said=True, line="[00:10 minecraft 游戏公屏] 玩家 玩家甲：晚上好", timestamp_ms=at)
    return GameEventBatch(chat_speakers=(("minecraft", "uuid-甲"),), player_notes=(gift, hello))


_THANKS = {
    "topic_summary": "谢玩家乙扔来的钻石",
    "to_player": "玩家乙",
    "is_novel": True,
    "emotion": "happy",
    "intensity": 0.5,
}
_CHAT = {"topic_summary": "聊挖矿", "is_novel": True, "emotion": "happy", "intensity": 0.5}


async def test_her_reply_marks_that_players_notes_answered_for_later_windows() -> None:
    """她谢了玩家乙扔来的钻石：下一窗交给回复器的条目里，乙的那条标成已接过，甲的不动——
    换个话题时回复器不再把同一份礼谢一遍。"""
    provider = MagicMock()
    provider.invoke = AsyncMock(return_value=_REPLY_RESULT)
    planner, _llm, _prompt = _make_planner(
        [_resp(tool_calls=[_tc("streamer_reply", _THANKS)]), _resp(tool_calls=[_tc("streamer_reply", _CHAT)])],
        reply_provider=provider,
    )

    await planner.plan([], game_batch=_gift_and_hello())
    first = provider.invoke.await_args.args[0].attachment.game_people
    await planner.plan([], game_batch=GameEventBatch())
    later = provider.invoke.await_args.args[0].attachment.game_people

    assert [note.answered for note in first] == [False, False]
    assert [(note.who, note.answered) for note in later] == [("玩家乙", True), ("玩家甲", False)]
    assert planner.recent_player_notes == tuple(later)


async def test_reply_that_did_not_go_out_leaves_notes_unanswered() -> None:
    """谢乙的那句没说出口（回复器失败）：乙的条目不标已接过，下一窗照样能谢。"""
    failed = ToolExecutionResult(tool_name="streamer_reply", success=False, error_message="表达失败")
    provider = MagicMock()
    provider.invoke = AsyncMock(side_effect=[failed, _REPLY_RESULT])
    planner, _llm, _prompt = _make_planner(
        [
            _resp(tool_calls=[_tc("streamer_reply", _THANKS)]),
            _resp("先不说了"),
            _resp(tool_calls=[_tc("streamer_reply", _CHAT)]),
        ],
        reply_provider=provider,
    )

    await planner.plan([], game_batch=_gift_and_hello())
    await planner.plan([], game_batch=GameEventBatch())

    later = provider.invoke.await_args.args[0].attachment.game_people
    assert [note.answered for note in later] == [False, False]


async def test_reset_player_notes_forgets_last_sessions_players() -> None:
    """场次复位：留着的玩家条目清空，下一窗交给回复器的是空的。"""
    provider = MagicMock()
    provider.invoke = AsyncMock(return_value=_REPLY_RESULT)
    planner, _llm, _prompt = _make_planner(
        [_resp(tool_calls=[_tc("streamer_reply", _THANKS)]), _resp(tool_calls=[_tc("streamer_reply", _CHAT)])],
        reply_provider=provider,
    )
    await planner.plan([], game_batch=_gift_and_hello())
    assert len(planner.recent_player_notes) == 2

    planner.reset_player_notes()
    await planner.plan([], game_batch=GameEventBatch())

    assert planner.recent_player_notes == ()
    assert provider.invoke.await_args.args[0].attachment.game_people == []


async def test_sole_speaker_is_filled_in_only_when_the_topic_names_him() -> None:
    """Planner 没点名时：话题摘要提到本回合唯一开口的玩家才补上他，没提到就不填。"""
    hello = PlayerNote(who="玩家甲", said=True, line="[00:10 minecraft 游戏公屏] 玩家 玩家甲：晚上好")
    batch = GameEventBatch(chat_speakers=(("minecraft", "uuid-甲"),), player_notes=(hello,))

    for summary, expected, recorded in (
        ("玩家甲来打招呼了", "玩家甲", ("minecraft", "uuid-甲")),
        ("天黑了该回家了", "", ("", "")),
    ):
        provider = MagicMock()
        provider.invoke = AsyncMock(return_value=_REPLY_RESULT)
        args = {"topic_summary": summary, "is_novel": True, "emotion": "happy", "intensity": 0.5}
        planner, _llm, _prompt = _make_planner(
            [_resp(tool_calls=[_tc("streamer_reply", args)])], reply_provider=provider
        )

        outcome = await planner.plan([], game_batch=batch)

        assert provider.invoke.await_args.args[0].attachment.reply_to == expected, summary
        assert outcome.reply_player == recorded, summary


async def test_use_memory_accepts_single_item_list_and_renders_spoken_form() -> None:
    provider = MagicMock()
    provider.invoke = AsyncMock(return_value=_REPLY_RESULT)
    commitments = {7: _commitment()}

    async def lookup(commitment_id: int) -> Any:
        return commitments.get(commitment_id)

    planner, _llm, _prompt = _make_planner(
        _reply_with_memory(["约#7"]),
        reply_provider=provider,
        brief_provider=lambda: _BRIEF_WITH_COMMITMENT,
        brief_ids_provider=lambda: [7],
        commitment_lookup=lookup,
    )

    outcome = await planner.plan([_msg()])

    assert outcome.replied is True and outcome.memory_refs == ["约#7"]
    attachment = provider.invoke.await_args.args[0].attachment
    assert "讲完鬼故事的结局" in attachment.remembered
    assert "约#7" not in attachment.remembered, "回复器档不带编号"


async def test_use_memory_rejects_archive_prefix_and_multi_values(loguru_capture: Any) -> None:
    """档#7 是档案行编号，不能借承诺 7 的编号混进来；认不出的前缀不猜；一次只能点名一条。"""
    provider = MagicMock()
    provider.invoke = AsyncMock(return_value=_REPLY_RESULT)
    commitments = {7: _commitment(), 8: _commitment(8)}

    async def lookup(commitment_id: int) -> Any:
        return commitments.get(commitment_id)

    responses = [
        *_reply_with_memory("档#7"),
        *_reply_with_memory("话#7"),
        *_reply_with_memory(["约#7", "约#8"]),
        *_reply_with_memory(42),
    ]
    planner, _llm, _prompt = _make_planner(
        responses,
        reply_provider=provider,
        brief_provider=lambda: _BRIEF_WITH_COMMITMENT,
        brief_ids_provider=lambda: [7, 8],
        commitment_lookup=lookup,
    )

    for _index in range(4):
        outcome = await planner.plan([_msg()])
        assert outcome.memory_refs == []

    messages = [record["message"] for record in loguru_capture.records]
    assert any("档案行编号 7 不在本回合" in message for message in messages)
    assert any("认不出" in message and "话#7" in message for message in messages)
    assert any("一次只能点名一条" in message for message in messages)
    assert any("类型认不出" in message for message in messages)


_ARCHIVE_LINE = ArchiveLine(
    id=41, live_session_id=3, text="Minecraft：女仆取名团子", quote="就叫团子", evidence_chat_id=5
)


async def _archive_lookup(line_id: int) -> Any:
    return _ARCHIVE_LINE if line_id == _ARCHIVE_LINE.id else None


async def test_use_memory_accepts_archive_line_in_the_brief() -> None:
    """简报里标着 档#41 的行能点名：台词拿到这一行的标题（不带编号），编号写法随台词回传。"""
    provider = MagicMock()
    provider.invoke = AsyncMock(return_value=_REPLY_RESULT)
    planner, _llm, _prompt = _make_planner(
        _reply_with_memory("档#41"),
        reply_provider=provider,
        brief_archive_ids_provider=lambda: [41],
        archive_lookup=_archive_lookup,
    )

    outcome = await planner.plan([_msg()])

    assert outcome.replied is True and outcome.memory_refs == ["档#41"]
    attachment = provider.invoke.await_args.args[0].attachment
    assert "女仆取名团子" in attachment.remembered
    assert "档#41" not in attachment.remembered and "就叫团子" not in attachment.remembered


async def test_use_memory_accepts_archive_line_from_this_batch_cards() -> None:
    """本批记忆线索带来的档案行也能点名；不在简报也不在卡片里的编号按没填处理。"""
    cues = SimpleNamespace(text="【这一批想起来的事】\n- [档#41] 女仆取名团子", archive_ids=(41,), labels={})

    async def cues_provider(batch: Any, open_games: Any, game_players: Any) -> Any:
        return cues

    provider = MagicMock()
    provider.invoke = AsyncMock(return_value=_REPLY_RESULT)
    planner, _llm, _prompt = _make_planner(
        [*_reply_with_memory("档#41"), *_reply_with_memory("档#41")],
        reply_provider=provider,
        archive_lookup=_archive_lookup,
        memory_cues_provider=cues_provider,
    )

    assert (await planner.plan([_msg()])).memory_refs == ["档#41"]

    cues = SimpleNamespace(text="", archive_ids=(), labels={})
    assert (await planner.plan([_msg(mid="m2")])).memory_refs == [], "下一批没有这张卡、简报也没列，不认"


def _reply_to(target: str, use_memory: str, **extra: Any) -> list:
    return [
        _resp(
            tool_calls=[
                _tc(
                    "streamer_reply",
                    {
                        "topic_summary": "t",
                        "is_novel": True,
                        "emotion": "happy",
                        "intensity": 0.5,
                        "use_memory": use_memory,
                        "target": target,
                        **extra,
                    },
                )
            ]
        )
    ]


def _repeat_planner(responses: list, **kwargs: Any) -> tuple[Planner, MagicMock, MagicMock]:
    """档#41 本场已提过、在简报里能点名的 Planner；返回（Planner, LLM, 回复器桩）。"""
    provider = MagicMock()
    provider.invoke = AsyncMock(return_value=_REPLY_RESULT)
    planner, llm, _prompt = _make_planner(
        responses,
        reply_provider=provider,
        brief_archive_ids_provider=lambda: [41],
        archive_lookup=_archive_lookup,
        used_archive_ids_provider=lambda: [41],
        **kwargs,
    )
    return planner, llm, provider


_PLAIN_REPLY = _resp(
    tool_calls=[_tc("streamer_reply", {"topic_summary": "换个话题", "is_novel": True, "emotion": "happy"})]
)


async def test_archive_line_already_mentioned_is_bounced_once_when_nobody_asked() -> None:
    """第 58 场 14 条旧事里 8 条各提了两次，第二次都是冷场时主动点名：本场已提过的档案行，
    没人问起时这句先退回一次，她换个话题再说；退回次数记进本回合收场。"""
    planner, llm, provider = _repeat_planner([*_reply_with_memory("档#41"), _PLAIN_REPLY])

    bounced = await planner.plan([], proactive=True)

    assert bounced.replied is True and bounced.memory_refs == [] and bounced.steps == 2
    assert bounced.memory_repeat_bounces == 1
    # 同一窗的消息序列是追加写的：退回理由是第一句 reply 的工具结果
    refusal = " ".join(str(message.get("content") or "") for message in llm.generate.await_args_list[1].args[0])
    assert "档#41 这件事本场已经提过" in refusal and "这一窗只退这一次" in refusal
    assert provider.invoke.await_count == 1, "退回的那句没交给回复器"


async def test_second_mention_in_the_same_window_goes_out_and_still_counts() -> None:
    """退过一次还点名同一条：照常说出去，不再退（原先会一路退到步数用完、整窗不说话）；点名留着，
    这句照样记成提过、计进唠叨指标——去掉点名时她照样会说那件事，却漏记了。"""
    planner, _llm, provider = _repeat_planner([*_reply_with_memory("档#41"), *_reply_with_memory("档#41")])

    outcome = await planner.plan([], proactive=True)

    assert (outcome.replied, outcome.memory_refs, outcome.memory_repeat_bounces) == (True, ["档#41"], 1)
    assert provider.invoke.await_args.args[0].arguments["use_memory"] == "档#41"
    assert "女仆取名团子" in provider.invoke.await_args.args[0].attachment.remembered


async def test_window_that_goes_quiet_after_the_bounce_records_its_own_reason() -> None:
    """退回之后这一窗没再开口：静默原因单独记，复盘分得清是被退回还是自然不说。"""
    planner, _llm, _provider = _repeat_planner([*_reply_with_memory("档#41"), _resp(content="那就不说了")])

    outcome = await planner.plan([], proactive=True)

    assert (outcome.replied, outcome.silent_reason, outcome.memory_repeat_bounces) == (False, "memory_repeat_held", 1)


async def test_viewer_question_from_the_previous_window_is_answered_with_the_memory() -> None:
    """观众上一窗问"那个女仆叫啥"，这一窗冷场时才回、target 指着那条：那条已在历史里，算有人问，照常点名。"""
    planner, _llm, _provider = _repeat_planner(_reply_to("m0", "档#41"))
    history = [_history_msg("user", "那个女仆叫啥来着", message_id="m0")]

    outcome = await planner.plan([], proactive=True, history=history)

    assert (outcome.replied, outcome.memory_refs, outcome.memory_repeat_bounces) == (True, ["档#41"], 0)


async def test_player_asking_in_game_chat_gets_the_memory_when_she_answers_him() -> None:
    """玩家在游戏公屏问起旧事、她在回他：to_player 写他，或没写、话题摘要提到本回合唯一开口的他，都照常点名
    （和唠叨指标把回应玩家算作有人问同一口径；只写在摘要里就退回的话，她会换话题不答）。
    to_player 写的人对不上最近找过她的玩家时不算。"""
    asked = PlayerNote(who="玩家甲", said=True, line="[00:10 minecraft 游戏公屏] 玩家 玩家甲：你那女仆叫啥")

    for extra in ({"to_player": "玩家甲"}, {"topic_summary": "回玩家甲问的女仆名字"}):
        planner, _llm, _provider = _repeat_planner(_reply_to("", "档#41", **extra))
        outcome = await planner.plan([], proactive=True, game_batch=GameEventBatch(player_notes=(asked,)))
        assert (outcome.replied, outcome.memory_refs, outcome.memory_repeat_bounces) == (True, ["档#41"], 0), extra

    planner, _llm, _provider = _repeat_planner([*_reply_to("", "档#41", to_player="玩家丙"), _PLAIN_REPLY])
    outcome = await planner.plan([], proactive=True, game_batch=GameEventBatch(player_notes=(asked,)))
    assert outcome.memory_repeat_bounces == 1, "玩家丙没找过她，这句不是在回人"


async def test_busy_window_does_not_wave_through_an_unprompted_repeat() -> None:
    """本回合有弹幕、也有玩家在游戏公屏开口，但她这句没在回任何人（target 不指弹幕、没写 to_player）：照样退回。
    热闹时段几乎每回合都有弹幕和游戏公屏话，按"本回合有人开口"放行，这道拦截就形同虚设。"""
    chatter = PlayerNote(who="玩家甲", said=True, line="[00:10 minecraft 游戏公屏] 玩家 玩家甲：晚上好")
    planner, _llm, provider = _repeat_planner([*_reply_with_memory("档#41"), _PLAIN_REPLY])

    outcome = await planner.plan([_msg("主播今天玩啥")], game_batch=GameEventBatch(player_notes=(chatter,)))

    assert (outcome.replied, outcome.memory_refs, outcome.memory_repeat_bounces) == (True, [], 1)
    assert provider.invoke.await_count == 1, "退回的那句没交给回复器"


async def test_card_pushed_by_someone_and_answering_a_danmaku_are_not_bounced() -> None:
    """本回合弹幕或玩家开口推上来的卡指向这一条、或这句的 target 指着本回合一条弹幕：都算在回人。"""
    asked_card = SimpleNamespace(text="", archive_ids=(41,), asked_archive_ids=(41,), labels={})

    async def cues_provider(batch: Any, open_games: Any, game_players: Any) -> Any:
        return asked_card

    planner, _llm, _provider = _repeat_planner(_reply_with_memory("档#41"), memory_cues_provider=cues_provider)
    assert (await planner.plan([], proactive=True)).memory_refs == ["档#41"]

    planner, _llm, _provider = _repeat_planner(_reply_to("m1", "档#41"))
    assert (await planner.plan([_msg("那个女仆叫啥")])).memory_refs == ["档#41"], "回本回合那条弹幕"


def _registry_with_chat_send(
    chat_result: ToolExecutionResult,
    reply_provider: Any,
) -> tuple[ToolRegistry, AsyncMock]:
    """构造同时提供 minecraft_chat_send 与 streamer_reply 的真实注册表，返回注册表与游戏公屏发送调用桩。"""
    registry = ToolRegistry()
    chat_handler = AsyncMock(return_value=chat_result)
    chat_spec = ToolSpec(name="chat_send", description="直发游戏公屏文字", kind="sync", provider="minecraft")
    reply_spec = ToolSpec(name="reply", description="主播口播出口", kind="sync", provider="streamer")
    registry.register_provider(make_provider_from_specs("minecraft", [(chat_spec, chat_handler)]))
    registry.register_provider(
        make_provider_from_specs("streamer", [(reply_spec, lambda inv: reply_provider.invoke(inv))])
    )
    return registry, chat_handler


def _reply_player_args(player_name: str = "玩家甲", summary: str = "回应玩家甲在游戏公屏的提问") -> dict[str, Any]:
    return {
        "topic_summary": summary,
        "reply_guidance": "自然接上对方在游戏公屏问的事",
        "to_player": player_name,
        "is_novel": True,
        "emotion": "happy",
        "intensity": 0.5,
    }


async def test_game_chat_reply_bounces_once_before_replier_then_marks_answered_after_chat_send() -> None:
    """玩家游戏公屏发问时首次仅调 streamer_reply 会在进回复器前退回一次；补调 minecraft_chat_send 成功后放行并标已回。"""
    provider = MagicMock()
    provider.invoke = AsyncMock(return_value=_REPLY_RESULT)
    chat_ok = ToolExecutionResult(
        tool_name="minecraft_chat_send",
        success=True,
        structured_content={"success": True, "message": "在修压机呢"},
    )
    registry, chat_handler = _registry_with_chat_send(chat_ok, provider)
    responses = [
        _resp(tool_calls=[_tc("streamer_reply", _reply_player_args(), call_id="r1")]),
        _resp(
            tool_calls=[
                _tc("minecraft_chat_send", {"text": "在修压机呢"}, call_id="g1"),
                _tc("streamer_reply", _reply_player_args(), call_id="r2"),
            ]
        ),
    ]
    planner, llm, _prompt = _make_planner(responses, registry=registry, reply_provider=provider)
    chat_note = PlayerNote(
        who="玩家甲",
        said=True,
        line="[21:10 minecraft 游戏公屏] 玩家 玩家甲：麦麦你在忙啥",
        timestamp_ms=now_ms(),
    )

    outcome = await planner.plan([], proactive=True, game_batch=GameEventBatch(player_notes=(chat_note,)))

    assert outcome.replied is True and outcome.steps == 2
    assert chat_handler.await_count == 1
    assert provider.invoke.await_count == 1, "首次被拦在回复器调用之前，仅第二次真正调用回复器"
    bounce_obs = " ".join(str(msg.get("content") or "") for msg in llm.generate.await_args_list[1].args[0])
    assert "minecraft_chat_send" in bounce_obs and "held_reply" in bounce_obs
    delivered_people = provider.invoke.await_args.args[0].attachment.game_people
    assert [note.answered for note in delivered_people] == [False]
    assert [(note.who, note.said, note.answered) for note in planner.recent_player_notes] == [("玩家甲", True, True)]


async def test_second_reply_without_chat_send_passes_through_without_marking_chat_answered() -> None:
    """同轮第二次仍仅调用 streamer_reply 时放行出声防整窗静默，但只标纯送礼已回，未发游戏公屏的 chat 绝不标已回。"""
    provider = MagicMock()
    provider.invoke = AsyncMock(return_value=_REPLY_RESULT)
    chat_ok = ToolExecutionResult(
        tool_name="minecraft_chat_send",
        success=True,
        structured_content={"success": True, "message": "收到"},
    )
    registry, chat_handler = _registry_with_chat_send(chat_ok, provider)
    responses = [
        _resp(tool_calls=[_tc("streamer_reply", _reply_player_args(), call_id="r1")]),
        _resp(tool_calls=[_tc("streamer_reply", _reply_player_args(), call_id="r2")]),
    ]
    planner, _llm, _prompt = _make_planner(responses, registry=registry, reply_provider=provider)
    ts = now_ms()
    gift_note = PlayerNote(
        who="玩家甲",
        said=False,
        line="[21:09 minecraft 动作] 玩家 玩家甲 朝我扔了 2 个铁锭",
        timestamp_ms=ts - 1000,
    )
    chat_note = PlayerNote(
        who="玩家甲",
        said=True,
        line="[21:10 minecraft 游戏公屏] 玩家 玩家甲：够不够用呀",
        timestamp_ms=ts,
    )

    outcome = await planner.plan([], proactive=True, game_batch=GameEventBatch(player_notes=(gift_note, chat_note)))

    assert outcome.replied is True and outcome.steps == 2
    assert chat_handler.await_count == 0
    assert provider.invoke.await_count == 1
    assert [(note.said, note.answered) for note in planner.recent_player_notes] == [
        (False, True),
        (True, False),
    ]


@pytest.mark.parametrize(
    "failed_result",
    [
        ToolExecutionResult(
            tool_name="minecraft_chat_send",
            success=True,
            structured_content={"success": False, "error": "发送未确认：游戏侧没有回报这句话已交出去"},
        ),
        ToolExecutionResult(
            tool_name="minecraft_chat_send",
            success=False,
            error_message="游戏未连接",
        ),
    ],
    ids=["dict_business_false", "registry_exec_false"],
)
async def test_failed_chat_send_payload_does_not_count_as_game_chat_answered(
    failed_result: ToolExecutionResult,
) -> None:
    """minecraft_chat_send 返回业务失败（success=False）或执行失败时不算已发游戏公屏：首次口播照拦，二次放行后 chat 仍未标已回。"""
    provider = MagicMock()
    provider.invoke = AsyncMock(return_value=_REPLY_RESULT)
    registry, chat_handler = _registry_with_chat_send(failed_result, provider)
    responses = [
        _resp(
            tool_calls=[
                _tc("minecraft_chat_send", {"text": "收到啦"}, call_id="g1"),
                _tc("streamer_reply", _reply_player_args(), call_id="r1"),
            ]
        ),
        _resp(tool_calls=[_tc("streamer_reply", _reply_player_args(), call_id="r2")]),
    ]
    planner, _llm, _prompt = _make_planner(responses, registry=registry, reply_provider=provider)
    chat_note = PlayerNote(
        who="玩家甲",
        said=True,
        line="[21:11 minecraft 游戏公屏] 玩家 玩家甲：听得见吗",
        timestamp_ms=now_ms(),
    )

    outcome = await planner.plan([], proactive=True, game_batch=GameEventBatch(player_notes=(chat_note,)))

    assert outcome.replied is True and outcome.steps == 2
    assert chat_handler.await_count == 1
    assert provider.invoke.await_count == 1, "同一步的游戏公屏发送业务失败，首次口播仍在回复器前被退回"
    assert [(note.who, note.said, note.answered) for note in planner.recent_player_notes] == [("玩家甲", True, False)]


async def test_successful_chat_send_without_spoken_reply_marks_round_chat_answered() -> None:
    """本轮真实成功调用 minecraft_chat_send 后自然终止不口播时，本回合待回的游戏公屏发言照常标记为已回。"""
    provider = MagicMock()
    provider.invoke = AsyncMock(return_value=_REPLY_RESULT)
    chat_ok = ToolExecutionResult(
        tool_name="minecraft_chat_send",
        success=True,
        structured_content={"success": True, "message": "马上过来"},
    )
    registry, chat_handler = _registry_with_chat_send(chat_ok, provider)
    responses = [
        _resp(tool_calls=[_tc("minecraft_chat_send", {"text": "马上过来"}, call_id="g1")]),
        _resp(content="已在游戏公屏回过，直播间不重复念"),
    ]
    planner, _llm, _prompt = _make_planner(responses, registry=registry, reply_provider=provider)
    chat_note = PlayerNote(
        who="玩家甲",
        said=True,
        line="[21:12 minecraft 游戏公屏] 玩家 玩家甲：来东边看一眼",
        timestamp_ms=now_ms(),
    )

    outcome = await planner.plan([], proactive=True, game_batch=GameEventBatch(player_notes=(chat_note,)))

    assert outcome.replied is False and chat_handler.await_count == 1
    assert [(note.who, note.said, note.answered) for note in planner.recent_player_notes] == [("玩家甲", True, True)]


async def test_danmaku_round_passes_low_reasoning_effort_while_proactive_keeps_default() -> None:
    """纯弹幕响应轮向 LLM 透传 reasoning_effort='low' 压缩延迟；主动轮与运营提醒轮保留 profile 默认思考预算。"""
    from src.modules.events.payloads.room import RoomMessagePayload, RoomMessageUser

    danmaku = RoomMessagePayload(
        message_type="danmaku",
        user=RoomMessageUser(id="u_fast", name="快问观众"),
        content="今天吃啥呀",
    )

    # 1) 纯弹幕响应轮 → reasoning_effort="low"
    planner_dm, llm_dm, _ = _make_planner([_resp(content="")])
    await planner_dm.plan([danmaku], proactive=False)
    assert llm_dm.generate.await_args.kwargs.get("reasoning_effort") == "low"

    # 2) 游戏主控轻从态弹幕轮（即使携带背景游戏事件）→ reasoning_effort="low"
    planner_lead, llm_lead, _ = _make_planner(
        [_resp(content="")],
        game_lead_agent_provider=lambda: "adventure",
    )
    await planner_lead.plan([danmaku], proactive=False, game_batch=GameEventBatch(has_urgent=True))
    assert llm_lead.generate.await_args.kwargs.get("reasoning_effort") == "low"

    # 3) 主动规划轮 → 不覆盖 reasoning_effort
    planner_pro, llm_pro, _ = _make_planner([_resp(content="")])
    await planner_pro.plan([], proactive=True)
    assert "reasoning_effort" not in llm_pro.generate.await_args.kwargs

    # 4) 运营提醒轮 → 不覆盖 reasoning_effort
    planner_rem, llm_rem, _ = _make_planner([_resp(content="")])
    await planner_rem.plan([danmaku], proactive=False, reminders="请重点介绍赞助活动")
    assert "reasoning_effort" not in llm_rem.generate.await_args.kwargs

    # 5) 主播主控态突发游戏急事轮 → 不覆盖 reasoning_effort
    planner_urgent, llm_urgent, _ = _make_planner([_resp(content="")])
    await planner_urgent.plan([danmaku], proactive=False, game_batch=GameEventBatch(has_urgent=True))
    assert "reasoning_effort" not in llm_urgent.generate.await_args.kwargs

    # 6) profile 已显式设为关思考（none/off/disabled）时，纯弹幕轮绝不反升为 low
    for disabled_effort in ("none", "off", "disabled"):
        planner_off, llm_off, _ = _make_planner([_resp(content="")])
        llm_off.get_profile_reasoning_effort = MagicMock(return_value=disabled_effort)
        await planner_off.plan([danmaku], proactive=False)
        assert "reasoning_effort" not in llm_off.generate.await_args.kwargs

    # 7) AsyncMock(side_effect=...) 回调未声明 reasoning_effort 时自动解包跳过，不抛 TypeError
    planner_strict, llm_strict, _ = _make_planner([])
    called_strict: list[dict[str, Any]] = []

    async def _strict_generate(
        messages: list[Any], *, tools: Any = None, profile: str = "", on_delta: Any = None
    ) -> Response:
        called_strict.append({"messages": messages, "tools": tools, "profile": profile, "on_delta": on_delta})
        return _resp(content="")

    llm_strict.generate = AsyncMock(side_effect=_strict_generate)
    outcome_strict = await planner_strict.plan([danmaku], proactive=False)
    assert outcome_strict.error is None and len(called_strict) == 1


async def test_protocol_retry_allows_deliberate_silence_and_respects_budget() -> None:
    planner, llm, _ = _make_planner([_resp(content="待发"), _resp(content="")])
    outcome = await planner.plan([_msg("你好")])
    assert llm.generate.await_count == 2 and outcome.silent_reason == "natural"
    planner, llm, _ = _make_planner([_resp(content="待发")])
    planner.max_steps = 1
    outcome = await planner.plan([_msg("你好")])
    assert llm.generate.await_count == 1 and outcome.silent_reason == "plain_text_dropped"


@pytest.mark.parametrize("target", ["pine", ""])
async def test_public_chat_does_not_answer_both_players(target: str) -> None:
    provider = MagicMock()
    sent = ToolExecutionResult(
        tool_name="minecraft_chat_send", success=True, structured_content={"success": True, "message": "来了"}
    )
    registry, _ = _registry_with_chat_send(sent, provider)
    args = {"text": "来了", **({"reply_player": target} if target else {})}
    planner, _, _ = _make_planner(
        [_resp(tool_calls=[_tc("minecraft_chat_send", args, call_id="g1")]), _resp(content="")],
        registry=registry,
        reply_provider=provider,
    )
    notes = tuple(
        PlayerNote(who=name, said=True, line=name + "：来看看", timestamp_ms=now_ms()) for name in ("Pine", "Oak")
    )
    await planner.plan([], proactive=True, game_batch=GameEventBatch(player_notes=notes))
    assert {n.who: n.answered for n in planner.recent_player_notes} == {"Pine": bool(target), "Oak": False}
