"""按模型窗口计算请求预算，保留原始指令和完整的工具调用。"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping

from src.agents.minecraft.config import MinecraftContextConfig
from src.modules.context import BudgetLines, DOC_KEY, TokenCounter, resolve_budget_lines
from src.modules.llm.capabilities import ProfileContextWindowLookup, validate_llm_capability
from src.modules.llm.engine import inline_payload_spans
from src.modules.logging import get_logger

logger = get_logger("MinecraftContext")

FACTS_KEY = "_minecraft_context_facts"
OPENING_KEY = "_minecraft_opening"
OPENING_DOC_KEY = "opening"
# 开任务的主播指令消息的内部标记：移出旧记录时保留它，原话始终逐字留在历史里
INSTRUCTION_KEY = "_minecraft_instruction"
# 固定层里除委派原话外至多保留最近几条补充指令（更早的留在历史里，超出请求预算时随较早操作记录移出且原文可查回，避免 60+ 条互相推翻）
MAX_RECENT_SUPPLEMENTS = 4
STATE_KEY = "_minecraft_task_state"

_OPENING_HEADER = "[开局资料] 宿主已代为读取下面几项，这些不是你发起的调用；仍有效时直接使用，不重复读取。"
_OPENING_FRESHNESS_NOTE = (
    "[时效说明] 以下是开播时刻代读的现场快照；物品数量、位置等会随之后的行动变化，"
    "以最新的任务状态消息与实时观察结果为准。"
)
# 请求发不出去时换下二进制的说明：写清原来有多少、为什么没送到、要用怎么办
_UNSENDABLE_NOTE = (
    "[这里原有 {chars} 字连续 base64：二进制被当成文字带进了回执，整条请求发不出去，宿主已把它换成这句说明；"
    "要用里面的东西就换个方式查]"
)


_SOURCE_DIALOGUE_MARKER = "\n\n[来源对话："
_PROMPT_TAG_PREFIX = re.compile(r"^(?:\[(?:主播补充|运营原话)\]\s*)+")
_COMPOUND_CLAUSE_HINTS = ("再去", "顺便去", "顺带去", "接着去", "然后去", "同时", "另外", "并且")


def trim_task_instructions(instructions: list[str], *, max_supplements: int = MAX_RECENT_SUPPLEMENTS) -> list[str]:
    """裁剪固定层的指令列表：第 0 条委派原话始终保留，后续补充去重后只留最近若干条。"""
    if len(instructions) <= 1:
        return list(instructions)
    head = instructions[0]
    deduped_rev: list[str] = []
    seen: set[str] = set()
    for item in reversed(instructions[1:]):
        if item in seen:
            continue
        seen.add(item)
        deduped_rev.append(item)
    supplements = list(reversed(deduped_rev))
    if max_supplements <= 0:
        return [head]
    return [head, *supplements[-max_supplements:]]


def _is_fulfilled_chat_supplement(supplement: str, sent_text: str) -> bool:
    """补充指令是否只是刚才已发出的那句游戏公屏回话（不含其他后续任务要求）。"""
    clean_sent = sent_text.strip()
    if not clean_sent:
        return False
    body = supplement.split(_SOURCE_DIALOGUE_MARKER, 1)[0].strip()
    body = _PROMPT_TAG_PREFIX.sub("", body).strip()
    if clean_sent not in body:
        return False
    if not any(kw in body for kw in ("游戏聊天", "游戏公屏", "游戏公屏", "原样打")):
        return False
    shell = body
    for quoted in (f"「{clean_sent}」", f"“{clean_sent}”", f'"{clean_sent}"', clean_sent):
        if quoted in shell:
            shell = shell.replace(quoted, "", 1)
            break
    shell = shell.strip()
    if len(shell) > 40 or "\n" in shell or ";" in shell or "；" in shell:
        return False
    return not any(hint in shell for hint in _COMPOUND_CLAUSE_HINTS)


def prune_sent_chat_supplements(instructions: list[str], sent_text: str) -> list[str]:
    """游戏公屏台词确认发出后，从固定层的补充指令里移掉对应的纯回话条目（不动第 0 条委派原话）。"""
    if len(instructions) <= 1 or not sent_text.strip():
        return list(instructions)
    return [
        instructions[0],
        *(item for item in instructions[1:] if not _is_fulfilled_chat_supplement(item, sent_text)),
    ]


def is_pinned_message(message: Mapping[str, Any]) -> bool:
    """角色说明、当前规矩及原始指令不随普通历史移出。"""
    return message.get("role") == "system" or any(message.get(key) for key in (FACTS_KEY, INSTRUCTION_KEY))


def json_text(value: Any) -> str:
    """稳定序列化工作证据，避免空格变化制造重复正文。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def opening_message(reads: list[tuple[str, dict[str, Any], dict[str, Any]]]) -> dict[str, Any]:
    """宿主代读的开局资料 → 一条紧跟任务指令的消息：开头说明来历，之后每项一段"调用名 参数"加回复。

    不伪装成模型自己发起的工具调用：DeepSeek 官方端点核对工具调用 id、Gemini 3 要求函数调用
    带签名，宿主代读单列来源和观察时刻。
    """
    parts = [{"type": "text", "text": f"{_OPENING_HEADER}\n{_OPENING_FRESHNESS_NOTE}"}]
    for name, arguments, observation in reads:
        parts.append({"type": "text", "text": f"\n\n### {name} {json_text(arguments)}\n{json_text(observation)}"})
    opening = {"role": "user", "content": parts, OPENING_KEY: True, DOC_KEY: OPENING_DOC_KEY}
    # 在预算判断和原文归档前只去除内嵌二进制，避免它挤掉同一观察里的位置和实体。
    strip_unsendable([opening])
    return opening


def strip_unsendable(messages: list[dict[str, Any]]) -> int:
    """请求被装配守卫拒发时：把历史里每串会被拒的连续 base64 换成一句说明，返回换了几处。

    只换二进制那一段，回执其余内容原样留着；判定规则与守卫同一份。base64 落在 JSON 字符串值里，
    换成中文说明后整段 JSON 仍然合法，模型照常能读。
    """
    replaced = 0

    def _clean(text: str) -> str:
        nonlocal replaced
        spans = inline_payload_spans(text)
        if not spans:
            return text
        pieces: list[str] = []
        last = 0
        for start, end in spans:
            pieces.append(text[last:start])
            pieces.append(_UNSENDABLE_NOTE.format(chars=end - start))
            last = end
        pieces.append(text[last:])
        replaced += len(spans)
        return "".join(pieces)

    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            message["content"] = _clean(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    part["text"] = _clean(part["text"])
    return replaced


def close_interrupted_calls(messages: list[dict[str, Any]]) -> None:
    """恢复被中断的批次前补齐未知回执，模型必须先核实这些动作而不是自动重试。"""
    pending: dict[str, Any] = {}
    for message in messages:
        if message.get("role") == "assistant":
            pending.update({call["id"]: call for call in message.get("tool_calls", [])})
        elif message.get("role") == "tool":
            pending.pop(message.get("tool_call_id", ""), None)
    for call_id in pending:
        messages.append(
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": json_text(
                    {
                        "ok": False,
                        "error": {
                            "code": "interrupted_result_unknown",
                            "outcome_known": False,
                            "message": "上一批在完整回执返回前被中断；先查询实际任务和现场，不能直接重放动作。",
                        },
                    }
                ),
            }
        )


class MinecraftRequestBudget:
    """只做本地计数，换模型后按新窗口重新换算。"""

    def __init__(self, llm: Any, config: MinecraftContextConfig, *, profile: str = "minecraft") -> None:
        validate_llm_capability(llm, ProfileContextWindowLookup, parameter="llm")
        self._llm = llm
        self._config = config
        self._profile = profile
        self._counter = TokenCounter()

    def budget_lines(self) -> BudgetLines:
        """按当前模型窗口换算本次生效的预算与三条预算线（窗口每次现查，换模型即时生效）。"""
        window = 0
        try:
            value = self._llm.get_profile_context_window(self._profile)
            window = value if isinstance(value, int) else 0
        except Exception as exc:  # noqa: BLE001 - 窗口查不到按未配置处理，预算换算不中断任务
            logger.warning(f"查询模型上下文窗口失败，按未配置处理：{exc}")
        return resolve_budget_lines(self._config, window)

    def measure(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> int:
        """历史与工具声明的 token 数：工具声明每步都随请求发出，一并计入预算。"""
        return self._counter.messages(messages) + self._counter.tools(tools)
