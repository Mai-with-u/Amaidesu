"""Minecraft 请求上下文构成审计：分类 token、重复回执与重复动态注入。"""

from __future__ import annotations

from src.agents.minecraft.context_audit import CONTEXT_CATEGORIES, audit_minecraft_request


def test_context_audit_categorizes_sections_and_finds_duplicate_receipts() -> None:
    messages = [
        {
            "role": "assistant",
            "content": "先看看背包",
            "tool_calls": [{"id": "c1", "function": {"name": "maicraft_observe", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "观察自身：背包=面包×2"},
        {"role": "tool", "tool_call_id": "c1", "content": "观察自身：背包=面包×2"},
        {
            "role": "user",
            "content": '[当前任务状态，仅作核对]\n{"todo": []}',
            "_minecraft_task_state": True,
        },
        {
            "role": "user",
            "content": '[当前存档公共规矩]\n{"world_social_rules": []}',
            "_social_rules": True,
        },
        {"role": "user", "content": "[长期记忆] 以前答应过修桥"},
        {"role": "user", "content": "[现在 20:00]"},
        {"role": "user", "content": "[现在 20:00]"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "这是行动步画面"},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA=="}},
            ],
        },
    ]
    result = audit_minecraft_request(
        messages=messages,
        tools=[{"name": "maicraft_observe"}],
        system_text="你是游戏 Agent",
    )
    assert set(result["sections"]) == set(CONTEXT_CATEGORIES)
    assert result["sections"]["system_prompt"]["tokens"] > 0
    assert result["sections"]["tools"]["tokens"] > 0
    assert result["sections"]["game_observations"]["tokens"] > 0
    assert result["sections"]["task_state"]["tokens"] > 0
    assert result["sections"]["social_facts"]["tokens"] > 0
    assert result["sections"]["long_term_memory"]["tokens"] > 0
    assert result["sections"]["dynamic_injections"]["tokens"] > 0
    assert result["sections"]["images"]["count"] == 1
    assert result["sections"]["images"]["tokens"] == 1000
    kinds = {item["kind"] for item in result["findings"]}
    assert "duplicate_tool_receipts" in kinds
    assert "duplicate_dynamic_injections" in kinds
    assert result["total_tokens"] == sum(bucket["tokens"] for bucket in result["sections"].values())


def test_context_audit_reads_real_diagnostic_parts_and_flat_tool_calls() -> None:
    """真实请求快照用 parts / 扁平 name+arguments；审计必须能读到正文、图片与工具名。"""
    messages = [
        {
            "role": "assistant",
            "parts": [{"type": "text", "text": "先看看背包"}],
            "tool_calls": [
                {"id": "c1", "name": "maicraft_observe", "arguments": {}},
                {"id": "c2", "name": "maicraft_execute", "arguments": {}},
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "parts": [{"type": "text", "text": "观察自身：背包=面包×2"}]},
        {"role": "tool", "tool_call_id": "c1", "parts": [{"type": "text", "text": "观察自身：背包=面包×2"}]},
        {"role": "tool", "tool_call_id": "c2", "parts": [{"type": "text", "text": "执行回执：走到门口"}]},
        {"role": "tool", "tool_call_id": "c2", "parts": [{"type": "text", "text": "执行回执：走到门口"}]},
        {"role": "user", "parts": [{"type": "text", "text": "[长期记忆] 以前答应过修桥"}]},
        {"role": "user", "parts": [{"type": "text", "text": "[现在 20:00]"}]},
        {"role": "user", "parts": [{"type": "text", "text": "[现在 20:00]"}]},
        {"role": "user", "parts": [{"type": "image_ref", "ref": "img_1"}]},
    ]
    result = audit_minecraft_request(
        messages=messages,
        tools=[
            {"name": "maicraft_observe", "description": "", "parameters": {}},
            {"name": "maicraft_execute", "description": "", "parameters": {}},
        ],
        system_text="你是游戏 Agent",
    )
    assert result["sections"]["history"]["tokens"] > 0
    assert result["sections"]["game_observations"]["tokens"] > 0
    assert result["sections"]["tool_receipts"]["tokens"] > 0
    assert result["sections"]["long_term_memory"]["tokens"] > 0
    assert result["sections"]["dynamic_injections"]["tokens"] > 0
    assert result["sections"]["images"]["count"] == 1
    assert result["sections"]["images"]["tokens"] == 1000
    kinds = {item["kind"] for item in result["findings"]}
    assert {"duplicate_tool_receipts", "duplicate_dynamic_injections"} <= kinds
    assert result["total_tokens"] == sum(bucket["tokens"] for bucket in result["sections"].values())


def test_context_audit_does_not_flag_empty_text_as_duplicate() -> None:
    """空正文不能互相算重复回执或重复动态注入。"""
    messages = [
        {"role": "tool", "parts": []},
        {"role": "tool", "parts": []},
        {"role": "user", "parts": []},
        {"role": "user", "parts": []},
    ]
    result = audit_minecraft_request(messages=messages, tools=[], system_text="")
    assert result["findings"] == []
