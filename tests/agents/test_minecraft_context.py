"""验证任务历史按预算集中整理、保留原要求和完整调用组。"""

import json
from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agents.minecraft.config import MinecraftConfig, MinecraftContextConfig
from src.agents.minecraft.context import (
    INSTRUCTION_KEY,
    MinecraftRequestBudget,
    close_interrupted_calls,
    prune_sent_chat_supplements,
    strip_unsendable,
    trim_task_instructions,
)
from src.modules.config.agents_schemas import AgentsConfig
from src.modules.llm.payload import Response
from src.modules.prompts import get_prompt_manager, reset_prompt_manager
from src.modules.tools.registry import ToolRegistry
from src.modules.tools.tasks import REPLY_NOTE_KEY, TaskRecords, TaskTracker

from .minecraft_v1_fakes import (
    FakeMaicraft,
    ScriptLlm,
    _call,
    _resp,
    _wait_until,
    assemble_minecraft_agent,
    make_minecraft_agent,
)


@pytest.fixture(autouse=True)
def _chars_as_tokens(chars_as_tokens: None) -> None:
    """整个文件按字符数计 token：转用 tests/conftest.py 的共享夹具。"""


def tokens(messages: list[dict]) -> int:
    """与整理器同口径的历史 token 数（不含工具声明）。"""
    return MinecraftRequestBudget(MagicMock(), MinecraftContextConfig()).measure(messages, [])


def history() -> list[dict]:
    """包含多轮完整工具往返，预算超限来自历史累积而非孤立协议消息。"""
    messages = [{"role": "system", "content": "完成玩家目标"}, {"role": "user", "content": "建好；禁止取私人箱子"}]
    for i in range(15):
        messages.extend(
            [
                {
                    "role": "assistant",
                    "content": "检查已有资料",
                    "tool_calls": [
                        {"id": f"c{i}", "type": "function", "function": {"name": "observe", "arguments": "{}"}}
                    ],
                },
                {"role": "tool", "tool_call_id": f"c{i}", "content": "已确认的原生组件资料" * 350},
            ]
        )
    return messages


def test_interrupted_calls_have_unknown_receipts_and_config_stays_in_minecraft() -> None:
    """中断后补齐缺失回执而不伪造成功；预算字段随 Minecraft 配置独立装配。"""
    messages = history()
    messages.pop()
    close_interrupted_calls(messages)
    assert messages[-1]["tool_call_id"] == "c14" and '"outcome_known":false' in messages[-1]["content"]
    stable = deepcopy(messages)
    close_interrupted_calls(messages)
    assert messages == stable
    config = AgentsConfig.model_validate({"minecraft": {"context": {"max_tokens": 64000}}})
    assert config.minecraft.context.max_tokens == 64000
    assert "context" not in config.text_adv.model_dump()


def test_context_budget_defaults_follow_window_ratio_without_cap() -> None:
    """预算默认不封顶（max_tokens=0）：预算 = 窗口 × window_ratio，换模型窗口自动缩放。"""
    config = MinecraftContextConfig()
    assert config.max_tokens == 0
    lines = MinecraftRequestBudget(
        ScriptLlm(lambda _messages: Response(success=True, content="")), config
    ).budget_lines()
    assert lines.budget == 64_000  # 剧本替身查不到窗口：按保守 128k 兜底 × 0.5


@pytest.mark.parametrize("used_steps", [49, 50, 75])
async def test_game_loop_continues_past_fifty_steps(used_steps: int) -> None:
    """任务步数不受额外整理调用影响。"""
    llm = MagicMock()
    llm.generate = AsyncMock(return_value=Response(success=True, content="施工已核验，目标完成", finish_reason="stop"))
    context = MinecraftContextConfig(max_tokens=24000)
    agent = assemble_minecraft_agent(config=MinecraftConfig(context=context), llm=llm)
    agent._task_instructions = ["建好，保留原有约束"]
    agent._task_run_state.finished = False
    agent._task_steps = used_steps
    agent._messages = history()
    agent._running = True
    await agent._run_task_batch()
    assert agent._task_steps == used_steps + 1 and not agent._task_run_state.suspended
    assert agent._task_run_state.finished and llm.generate.await_count == 1
    assert tokens(llm.generate.call_args[0][0]) <= 24000


async def test_over_budget_stows_oldest_records_instead_of_waiting_for_a_summary() -> None:
    """超预算时直接移出旧记录不等摘要：最老的大条回执当场换成占位、原文进块库，这一步直接行动、不调摘要模型。"""
    llm = MagicMock()
    llm.generate = AsyncMock(return_value=Response(success=True, content="施工已核验，目标完成", finish_reason="stop"))
    agent = assemble_minecraft_agent(config=MinecraftConfig(context=MinecraftContextConfig(max_tokens=24000)), llm=llm)
    agent._task_instructions = ["建好，保留原有约束"]
    agent._task_run_state.finished = False
    agent._messages = history()
    agent._running = True
    await agent._run_task_batch()
    assert agent._task_run_state.finished and not agent._task_run_state.suspended
    # 只有一次行动推理，没有摘要请求；进请求的历史已降到预算以下，最老的回执换成了可取回的占位
    assert llm.generate.await_count == 1
    sent = llm.generate.call_args[0][0]
    assert tokens(sent) <= 24000
    assert "minecraft_context_recall" in str(sent)
    assert not any(m.get("tool_call_id") == "c0" for m in sent)
    assert any(m.get("tool_call_id") == "c14" for m in sent)


def test_template_states_how_to_play_with_maicraft_v1() -> None:
    """系统提示词写明 v1 的玩法：五个工具各管什么、一次一个动手目标、等待靠宿主通知、完成标准与底线。"""
    reset_prompt_manager()
    try:
        prompt = assemble_minecraft_agent(prompt_manager=get_prompt_manager())._system_prompt()
    finally:
        reset_prompt_manager()
    for tool in ("maicraft_observe", "maicraft_lookup", "maicraft_execute", "maicraft_goal"):
        assert tool in prompt
    assert "minecraft_wait" not in prompt, "wait 工具已移除：话轮结束即让出，不再教这个调用"
    assert "maicraft_events" not in prompt, "事件流只给宿主读"
    assert "[开局资料]" in prompt
    assert "error.fields" in prompt and "unconfirmed" in prompt


def test_supplement_instructions_keep_original_plus_recent_and_prune_sent_chat() -> None:
    """固定层补充指令只留委派原话加最近 4 条（去重），纯游戏公屏回话发出后当场摘除，复合指令保留。"""
    raw = ["把树场的四棵橡树苗补栽好"]
    for idx in range(1, 20):
        raw.append(f"[主播补充]\n第 {idx} 次调整要求")
    raw.append("[主播补充]\n第 19 次调整要求")
    trimmed = trim_task_instructions(raw)
    assert trimmed == [
        "把树场的四棵橡树苗补栽好",
        "[主播补充]\n第 16 次调整要求",
        "[主播补充]\n第 17 次调整要求",
        "[主播补充]\n第 18 次调整要求",
        "[主播补充]\n第 19 次调整要求",
    ]

    with_chats = [
        "在游戏聊天里跟大家问好并去修门",
        "[主播补充]\n在游戏聊天里回 玩家甲：「树苗刚种完啦！」\n\n[来源对话：逐字引用]\n玩家甲: 种完没",
        "[主播补充]\n在游戏聊天里回 玩家甲：「好嘞」，再去东边砍十块橡木",
        "[运营原话]\n原样打这一句：收到啦",
    ]
    after_first = prune_sent_chat_supplements(with_chats, "树苗刚种完啦！")
    assert len(after_first) == 3
    assert "树苗刚种完啦" not in "\n".join(after_first)
    after_second = prune_sent_chat_supplements(after_first, "好嘞")
    assert len(after_second) == 3, "带后续动作要求的复合补充不能当纯回话删掉"
    after_third = prune_sent_chat_supplements(after_second, "收到啦")
    assert after_third == [
        "在游戏聊天里跟大家问好并去修门",
        "[主播补充]\n在游戏聊天里回 玩家甲：「好嘞」，再去东边砍十块橡木",
    ]
    # 第 0 条委派原话即使包含刚发出的字也不动
    assert prune_sent_chat_supplements(after_third, "在游戏聊天里跟大家问好并去修门") == after_third


async def test_mid_task_supplements_are_not_pinned_as_instruction_barriers_and_world_switch_clears_notes() -> None:
    """中途递话不打 INSTRUCTION_KEY 固定层钉子；换存档时同步清空旧世界的推理旁注与目标终态。"""
    registry = ToolRegistry()
    records = TaskRecords()
    tracker = TaskTracker(registry, records=records)
    records.register(
        task_id="deleg_1",
        source="agent",
        provider="framework",
        tool="framework_delegate",
        initiator="streamer",
        executor="minecraft",
    )
    server = FakeMaicraft()
    server.enter_world("w-new", "新的世界")
    rounds = iter(
        [
            Response(
                success=True,
                content="岩浆池已记成地点。",
                tool_calls=[_call("maicraft_execute", {"goal": {"ability": "gather", "purpose": "采木头"}})],
            ),
            _resp("等目标跑完。"),
            _resp("收到补充，继续等目标跑完。"),
        ]
    )
    agent, llm, _bus = await make_minecraft_agent(
        server, lambda _m: next(rounds, _resp("继续等。")), registry=registry, tracker=tracker
    )
    agent.receive_delegation(instruction="把营地的树苗栽好", task_id="deleg_1")
    await _wait_until(lambda: agent.tracked_goal_ids == [1] and agent.batch_active is False)
    record = records.get("deleg_1")
    assert record is not None and record.snapshot.get(REPLY_NOTE_KEY) == "岩浆池已记成地点。"

    agent.receive_prompt(content="顺便把门口填平", source="planner-react")
    await _wait_until(lambda: len(llm.seen) >= 3 and agent.batch_active is False)
    pinned_instructions = [m for m in llm.seen[-1] if m.get(INSTRUCTION_KEY)]
    assert len(pinned_instructions) == 1 and pinned_instructions[0]["content"] == "把营地的树苗栽好"

    # 存档从「新的世界」切回「麦窝」：旧世界的推理判断旁注清空
    server.enter_world("w-home", "麦窝")
    await _wait_until(
        lambda: (records.get("deleg_1") is not None) and records.get("deleg_1").snapshot.get(REPLY_NOTE_KEY) == ""
    )
    await agent.stop()


def test_strip_unsendable_swaps_only_the_binary_and_keeps_the_receipt_readable() -> None:
    """请求被拒时只换掉那串 base64：回执其余字段原样，换完仍是合法 JSON；正常长文本和短 base64 不动。"""
    receipt = json.dumps({"ok": True, "data": {"name": "箱子", "png": "iVBOR" + "Qk" * 110_000}}, ensure_ascii=False)
    long_text = json.dumps(
        {"machines": [{"id": f"m{i}", "note": "接着一段线缆"} for i in range(9000)]}, ensure_ascii=False
    )
    messages = [
        {"role": "system", "content": "系统说明"},
        {"role": "tool", "tool_call_id": "c1", "content": receipt},
        {"role": "tool", "tool_call_id": "c2", "content": long_text},
        {"role": "user", "content": [{"type": "text", "text": "短的 " + "Qk" * 6000}]},
    ]

    assert strip_unsendable(messages) == 1
    data = json.loads(messages[1]["content"])
    assert data["data"]["name"] == "箱子" and data["data"]["png"].startswith("[这里原有 220005 字连续 base64")
    assert messages[2]["content"] == long_text and messages[3]["content"][0]["text"].endswith("Qk" * 6000)
    assert strip_unsendable(messages) == 0


def test_fallback_prompt_is_used_when_the_template_cannot_render() -> None:
    """模板渲染失败时不崩：内建兜底提示词顶上，系统提示词仍是一段非空文本。"""
    manager = MagicMock()
    manager.render.side_effect = RuntimeError("模板坏了")
    prompt = assemble_minecraft_agent(prompt_manager=manager)._system_prompt()
    assert prompt.strip(), "模板不可用时必须有内建兜底提示词"
