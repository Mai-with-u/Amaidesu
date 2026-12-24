"""Minecraft Agent 请求上下文构成审计（只读估算，不改变发给模型的内容）。

把一次实际请求拆成系统提示词、工具声明、历史消息、游戏观察、普通工具回执、任务状态、
长期记忆、社交事实、图片与动态注入，同时统计完全重复的工具回执/动态注入行。用于排查
重复快照与过期注入，估算口径与 ``context_meter`` 相同（tiktoken 不可用时退化启发式）。
"""

from __future__ import annotations

from collections import Counter
import hashlib
import json
from typing import Any, Dict, Iterable, List, Mapping, Sequence

from src.modules.llm.context_meter import count_text_tokens

__all__ = ["CONTEXT_CATEGORIES", "audit_minecraft_request"]

CONTEXT_CATEGORIES = (
    "system_prompt",
    "tools",
    "history",
    "game_observations",
    "tool_receipts",
    "task_state",
    "long_term_memory",
    "social_facts",
    "images",
    "dynamic_injections",
)
_IMAGE_TOKENS = 1000


def _content_parts(message: Mapping[str, Any]) -> tuple[str, int]:
    content = message.get("parts")
    if content is None:
        content = message.get("content")
    if isinstance(content, str):
        return content, 0
    if not isinstance(content, list):
        return "", 0
    texts: List[str] = []
    images = 0
    for part in content:
        if isinstance(part, str):
            texts.append(part)
        elif isinstance(part, Mapping):
            part_type = str(part.get("type") or "")
            if (
                part_type in ("image", "image_ref", "image_url")
                or part.get("image")
                or part.get("image_url")
                or part.get("ref")
            ):
                images += 1
            elif isinstance(part.get("text"), str):
                texts.append(str(part["text"]))
            else:
                texts.append(json.dumps(dict(part), ensure_ascii=False, default=str))
    return "\n".join(texts), images


def _message_tokens(message: Mapping[str, Any]) -> int:
    text, images = _content_parts(message)
    tokens = count_text_tokens(text) + images * _IMAGE_TOKENS
    tool_calls = message.get("tool_calls")
    if tool_calls:
        tokens += count_text_tokens(json.dumps(tool_calls, ensure_ascii=False, default=str))
    return tokens + 4


def _tool_call_names(messages: Sequence[Mapping[str, Any]]) -> Dict[str, str]:
    names: Dict[str, str] = {}
    for message in messages:
        for call in message.get("tool_calls") or []:
            if not isinstance(call, Mapping):
                continue
            call_id = call.get("id")
            function = call.get("function") if isinstance(call.get("function"), Mapping) else {}
            name = function.get("name") or call.get("name")
            if call_id and name:
                names[str(call_id)] = str(name)
    return names


def _category_of(message: Mapping[str, Any], call_names: Mapping[str, str]) -> str:
    role = str(message.get("role") or "")
    text, _ = _content_parts(message)
    if role == "system":
        return "system_prompt"
    if message.get("_minecraft_task_state") or message.get("_minecraft_instruction"):
        return "task_state"
    if message.get("_social_rules") or message.get("_minecraft_social_rules"):
        return "social_facts"
    if message.get("_minecraft_opening") or text.startswith("[开局资料]"):
        return "game_observations"
    if role == "tool":
        name = call_names.get(str(message.get("tool_call_id") or ""), "").lower()
        if "memory" in name or "社交事实" in text or "长期记忆" in text:
            return "social_facts" if "社交事实" in text or "social_fact" in name else "long_term_memory"
        if any(token in name for token in ("observe", "glance", "find", "places", "machine_inspect")):
            return "game_observations"
        return "tool_receipts"
    if role == "assistant":
        return "history"
    if any(
        marker in text
        for marker in (
            "[继续原游戏任务]",
            "[当前任务状态",
        )
    ):
        return "task_state"
    if "社交事实" in text or "social_facts" in text:
        return "social_facts"
    if "长期记忆" in text or "[记忆摘要]" in text or "memory_recall" in text:
        return "long_term_memory"
    if any(
        marker in text
        for marker in (
            "[现在 ",
            "[直播间刚说过]",
            "[直播间更早已播]",
            "[直播间建议]",
            "[当前存档公共规矩]",
            "[流程单",
            "[主控交接简报]",
            "[继续原游戏任务]",
            "[系统]",
            "[游戏公屏",
        )
    ):
        return "dynamic_injections"
    return "history"


def _text_key(text: str) -> str:
    return hashlib.sha1(" ".join(text.split()).encode("utf-8", "ignore")).hexdigest()


def audit_minecraft_request(
    *,
    messages: Iterable[Mapping[str, Any]],
    tools: Sequence[Any] = (),
    system_text: str = "",
) -> Dict[str, Any]:
    """统计一次请求的各段 token 估算、重复回执/重复动态行与总估算值。"""
    message_list = list(messages)
    call_names = _tool_call_names(message_list)
    buckets: Dict[str, Dict[str, Any]] = {key: {"tokens": 0, "count": 0} for key in CONTEXT_CATEGORIES}
    tool_tokens = count_text_tokens(json.dumps(list(tools), ensure_ascii=False, default=str)) if tools else 0
    if tool_tokens:
        buckets["tools"]["tokens"] = tool_tokens
        buckets["tools"]["count"] = len(tools)
    system_tokens = count_text_tokens(system_text) if system_text else 0
    if system_tokens:
        buckets["system_prompt"]["tokens"] = system_tokens
        buckets["system_prompt"]["count"] = 1

    seen_tool: Counter[str] = Counter()
    duplicate_tool_tokens = 0
    duplicate_tool_count = 0
    duplicate_dynamic_count = 0
    duplicate_dynamic_tokens = 0
    seen_dynamic: Counter[str] = Counter()
    for message in message_list:
        role = str(message.get("role") or "")
        if role == "system":
            # 系统提示词以 system_text 或消息正文只计一次
            if not system_tokens:
                text, _ = _content_parts(message)
                buckets["system_prompt"]["tokens"] += count_text_tokens(text)
                buckets["system_prompt"]["count"] += 1
            continue
        category = _category_of(message, call_names)
        text, images = _content_parts(message)
        text_tokens = _message_tokens(message) - images * _IMAGE_TOKENS
        if images:
            buckets["images"]["tokens"] += images * _IMAGE_TOKENS
            buckets["images"]["count"] += images
        buckets[category]["tokens"] += text_tokens
        buckets[category]["count"] += 1
        if role == "tool":
            if text.strip():
                key = _text_key(text)
                seen_tool[key] += 1
                if seen_tool[key] > 1:
                    duplicate_tool_count += 1
                    duplicate_tool_tokens += text_tokens
        if category == "dynamic_injections":
            if text.strip():
                key = _text_key(text)
                seen_dynamic[key] += 1
                if seen_dynamic[key] > 1:
                    duplicate_dynamic_count += 1
                    duplicate_dynamic_tokens += text_tokens
    total = sum(bucket["tokens"] for bucket in buckets.values())
    findings: List[Dict[str, Any]] = []
    if duplicate_tool_count:
        findings.append(
            {
                "kind": "duplicate_tool_receipts",
                "count": duplicate_tool_count,
                "tokens": duplicate_tool_tokens,
                "note": "内容完全相同的重复工具回执，可评估折叠/去重",
            }
        )
    if duplicate_dynamic_count:
        findings.append(
            {
                "kind": "duplicate_dynamic_injections",
                "count": duplicate_dynamic_count,
                "tokens": duplicate_dynamic_tokens,
                "note": "内容完全相同的重复动态注入行",
            }
        )
    return {
        "message_count": len(message_list),
        "tool_count": len(tools),
        "total_tokens": total,
        "sections": buckets,
        "findings": findings,
    }
