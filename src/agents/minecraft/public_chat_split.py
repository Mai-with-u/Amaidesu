"""游戏公屏消息拆发：把超长的普通公屏 chat 目标按句界确定性拆成几条自然短句发送。

只做纯文本切分与目标结构展开，不依赖游戏状态也不调用模型。
"""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

# 游戏公屏单条消息温和提醒的字数阈值（非阻断）：超过该字数时在 maicraft_execute 返回的 notes 附轻提醒
PUBLIC_CHAT_SOFT_LENGTH_LIMIT = 45
# 游戏公屏自动按句界拆发的阈值、单段期望宽度与最大分片数（<= MaiCraft CutIns 排队上限 4，留出 1 槽余量）
PUBLIC_CHAT_SPLIT_THRESHOLD = 55
PUBLIC_CHAT_CHUNK_TARGET_CHARS = 42
PUBLIC_CHAT_MAX_CHUNKS = 3
PUBLIC_CHAT_MIN_CHUNK_CHARS = 8
# 宿主自动拆发附加提示的识别前缀（用于避免外层吸收阶段重复追加普通超长提醒）
_PUBLIC_CHAT_SPLIT_NOTE_MARKER = "宿主已按句界拆成"
# 强句末标点与次级停顿标点（按自然语流切分超长游戏公屏，零额外 LLM 成本）
_STRONG_SENTENCE_SPLIT_RE = re.compile(r"[^\n。！？!?…]+(?:[。！？!?…]+[”’」』）)\]]*)?|\n+")
_SECONDARY_CLAUSE_SPLIT_RE = re.compile(r"[^；;，,、：:]+(?:[；;，,、：:]+[”’」』）)\]]*)?")
# 标识符内部的半角冒号（两侧均为 ASCII 字母数字/下划线，如 ``minecraft:firework_rocket``）不是停顿：
# 切分前换成原文不会出现的占位符躲开次级标点表，切完换回，标识符完整不切；全角冒号照常可切
_IDENTIFIER_COLON_RE = re.compile(r"(?<=[A-Za-z0-9_]):(?=[A-Za-z0-9_])")
_IDENTIFIER_COLON_SENTINEL = "\x00"


def _protect_identifier_colons(unit: str) -> str:
    """把标识符内部的半角冒号替换为占位符，让次级停顿切分跳过它们。"""
    return _IDENTIFIER_COLON_RE.sub(_IDENTIFIER_COLON_SENTINEL, unit)


def _restore_identifier_colons(unit: str) -> str:
    """把占位符还原为半角冒号（与 :func:`_protect_identifier_colons` 成对使用）。"""
    return unit.replace(_IDENTIFIER_COLON_SENTINEL, ":")


# 递归提取 sequence 嵌套步骤时的安全深度上限
_MAX_SEQUENCE_GOAL_DEPTH = 8


def _ability_short_name(ability: str) -> str:
    """提取去掉命名空间前缀的能力短名（如 ``maicraft:remember`` → ``remember``）。"""
    return str(ability or "").strip().rsplit(":", 1)[-1].lower()


def _read_chat_goal_message(goal: Mapping[str, Any]) -> Optional[str]:
    """从 ``chat`` 目标中读取消息文本：优先 ``parameters.message``，缺失时兼容顶层快捷字段 ``goal.message``。"""
    params = goal.get("parameters")
    if isinstance(params, Mapping):
        raw_param_msg = params.get("message")
        if isinstance(raw_param_msg, str):
            return raw_param_msg
    raw_shortcut = goal.get("message")
    if isinstance(raw_shortcut, str):
        return raw_shortcut
    return None


def _split_long_clause_safely(clause: str, *, max_len: int) -> List[str]:
    """对没有任何标点断口的极长片段按字宽安全分段，尽量避免在连续 ASCII 词或数字中间切断。"""
    text = clause.strip()
    if len(text) <= max_len:
        return [text] if text else []
    parts: List[str] = []
    start = 0
    total = len(text)
    while start < total:
        remaining = total - start
        if remaining <= max_len:
            piece = text[start:].strip()
            if piece:
                parts.append(piece)
            break
        cut = start + max_len
        # 优先在切点前找空白符；若无空白且切点落在 ASCII 字母数字中间，向前回退避开断词
        space_pos = text.rfind(" ", start + max(1, max_len // 2), cut + 1)
        if space_pos > start:
            cut = space_pos
        elif (
            cut < total
            and text[cut - 1].isascii()
            and text[cut - 1].isalnum()
            and text[cut].isascii()
            and text[cut].isalnum()
        ):
            back = cut - 1
            while back > start + max(1, max_len // 2) and text[back - 1].isascii() and text[back - 1].isalnum():
                back -= 1
            if back > start + max(1, max_len // 2):
                cut = back
        piece = text[start:cut].strip()
        if piece:
            parts.append(piece)
        start = cut
        while start < total and text[start].isspace():
            start += 1
    return parts


def _pack_chat_units(units: Sequence[str], *, target_len: int, max_chunks: int) -> List[str]:
    """按目标宽度贪心合并相邻短句，控制在 max_chunks 段以内且尽量避免末尾碎句。"""
    cleaned_units = [u.strip() for u in units if u and u.strip()]
    if not cleaned_units:
        return []
    chunks: List[str] = []
    current = ""
    for unit in cleaned_units:
        if not current:
            current = unit
            continue
        if len(current) + len(unit) <= target_len or len(chunks) >= max_chunks - 1:
            current = f"{current}{unit}"
        else:
            chunks.append(current)
            current = unit
    if current:
        chunks.append(current)
    # 若末段过短且前面至少还有一段，把过短尾句并回前一段以保证观感自然
    if len(chunks) >= 2 and len(chunks[-1]) < PUBLIC_CHAT_MIN_CHUNK_CHARS:
        chunks[-2] = f"{chunks[-2]}{chunks[-1]}"
        chunks.pop()
    return chunks[:max_chunks]


def split_public_chat_message(
    text: str,
    *,
    threshold: int = PUBLIC_CHAT_SPLIT_THRESHOLD,
    max_chunks: int = PUBLIC_CHAT_MAX_CHUNKS,
) -> List[str]:
    """确定性按中文标点/句界把超长普通游戏公屏消息拆成 2–3 条自然短句（零额外 LLM 成本）。

    规则：
    - 空白返回空列表；以 ``/`` 开头（命令）或长度不超过 ``threshold`` 时原样返回单条；
    - 优先按换行与强句末标点（。！？!?…）切分，再对仍超宽的原子句按逗号/分号/顿号等次级标点细分；
    - 合并成不超过 ``max_chunks`` 条的均衡短句，保证完整不丢字、不改写原意。
    """
    raw = str(text or "").strip()
    if not raw:
        return []
    if raw.startswith("/") or len(raw) <= threshold or max_chunks <= 1:
        return [raw]

    # 先按换行与强句末标点提取自然原子句
    strong_units: List[str] = []
    for match in _STRONG_SENTENCE_SPLIT_RE.finditer(raw):
        piece = match.group(0).strip()
        if piece:
            strong_units.append(piece)
    if not strong_units:
        strong_units = [raw]

    # 对仍然偏长的原子句，按次级停顿标点进一步细拆，避免单段过宽
    desired_chunks = min(
        max_chunks, max(2, (len(raw) + PUBLIC_CHAT_CHUNK_TARGET_CHARS - 1) // PUBLIC_CHAT_CHUNK_TARGET_CHARS)
    )
    target_len = max(PUBLIC_CHAT_CHUNK_TARGET_CHARS, (len(raw) + desired_chunks - 1) // desired_chunks)
    refined_units: List[str] = []
    for unit in strong_units:
        if len(unit) <= target_len:
            refined_units.append(unit)
            continue
        sub_units = [
            _restore_identifier_colons(m.group(0).strip())
            for m in _SECONDARY_CLAUSE_SPLIT_RE.finditer(_protect_identifier_colons(unit))
            if m.group(0).strip()
        ]
        if len(sub_units) >= 2:
            for sub in sub_units:
                if len(sub) > threshold:
                    refined_units.extend(_split_long_clause_safely(sub, max_len=target_len))
                else:
                    refined_units.append(sub)
        else:
            refined_units.extend(_split_long_clause_safely(unit, max_len=target_len))

    chunks = _pack_chat_units(refined_units, target_len=target_len, max_chunks=max_chunks)
    if len(chunks) <= 1 and len(raw) > threshold:
        # 极端场景（单段无标点合并后仍未拆开）：按安全字宽强制均分
        forced = _split_long_clause_safely(raw, max_len=target_len)
        chunks = _pack_chat_units(forced, target_len=target_len, max_chunks=max_chunks)
    return chunks or [raw]


def _normalize_chat_goal_with_message(goal: Mapping[str, Any], message: str) -> Dict[str, Any]:
    """基于原 chat 目标拷贝生成携带规范 ``parameters.message`` 的单条游戏公屏目标（移除顶层快捷 message）。"""
    cloned: Dict[str, Any] = deepcopy(dict(goal))
    cloned.pop("message", None)
    raw_params = cloned.get("parameters")
    params: Dict[str, Any] = dict(raw_params) if isinstance(raw_params, Mapping) else {}
    params["message"] = message
    cloned["parameters"] = params
    return cloned


def expand_sequence_chat_steps(
    goal: Mapping[str, Any],
    *,
    threshold: int = PUBLIC_CHAT_SPLIT_THRESHOLD,
    _depth: int = 0,
) -> Tuple[Dict[str, Any], int]:
    """把 ``sequence`` 内嵌的超长普通游戏公屏 chat 步骤原地展开为连续短句步骤，返回 ``(新目标, 拆出的总句数)``。"""
    cloned: Dict[str, Any] = deepcopy(dict(goal))
    if _depth > _MAX_SEQUENCE_GOAL_DEPTH:
        return cloned, 0
    steps = cloned.get("steps")
    if not isinstance(steps, list):
        return cloned, 0
    new_steps: List[Any] = []
    expanded_total = 0
    for step in steps:
        if not isinstance(step, Mapping):
            new_steps.append(step)
            continue
        short = _ability_short_name(str(step.get("ability") or ""))
        if short == "chat" and not step.get("target"):
            raw_msg = _read_chat_goal_message(step)
            cleaned = raw_msg.strip() if isinstance(raw_msg, str) else ""
            if cleaned and not cleaned.startswith("/") and len(cleaned) > threshold:
                chunks = split_public_chat_message(cleaned, threshold=threshold)
                if len(chunks) >= 2:
                    expanded_total += len(chunks)
                    for chunk in chunks:
                        new_steps.append(_normalize_chat_goal_with_message(step, chunk))
                    continue
        elif short == "sequence":
            sub_goal, sub_expanded = expand_sequence_chat_steps(step, threshold=threshold, _depth=_depth + 1)
            if sub_expanded > 0:
                expanded_total += sub_expanded
                new_steps.append(sub_goal)
                continue
        new_steps.append(step)
    cloned["steps"] = new_steps
    return cloned, expanded_total


def plan_public_chat_split_arguments(
    arguments: Mapping[str, Any],
    *,
    threshold: int = PUBLIC_CHAT_SPLIT_THRESHOLD,
) -> Tuple[List[Dict[str, Any]], int, int]:
    """检查 ``maicraft_execute`` 是否需要宿主自动拆发超长普通游戏公屏，返回 ``(调用参数列表, 原字数, 拆出句数)``。

    - 顶层普通游戏公屏 ``chat``（无 target、非 ``/`` 命令、长度超阈）：拆为 2–3 次独立 ``chat`` 调用依次下发
      （保持 ``CUTS_IN`` 插队语义，绝不改写为 ``sequence`` 以免打断当前在跑的主目标）；若带 ``request_key``
      则按分片派生独立幂等键，防止 Mod 侧把后续分片当重复请求吞掉。
    - ``sequence`` 内嵌超长普通游戏公屏 ``chat``：原地展开为多步 ``chat``，不改变外层序列语义。
    - ``dry_run=True`` 或未超阈时原样返回单次调用且拆出句数为 0。
    """
    base_args = dict(arguments)
    if base_args.get("dry_run") is True:
        return [base_args], 0, 0
    goal = base_args.get("goal")
    if not isinstance(goal, Mapping):
        return [base_args], 0, 0
    short = _ability_short_name(str(goal.get("ability") or ""))
    if short == "chat" and not goal.get("target"):
        raw_msg = _read_chat_goal_message(goal)
        cleaned = raw_msg.strip() if isinstance(raw_msg, str) else ""
        if cleaned and not cleaned.startswith("/") and len(cleaned) > threshold:
            chunks = split_public_chat_message(cleaned, threshold=threshold)
            if len(chunks) >= 2:
                raw_req_key = base_args.get("request_key")
                req_key = str(raw_req_key).strip() if isinstance(raw_req_key, str) and raw_req_key.strip() else ""
                planned: List[Dict[str, Any]] = []
                for idx, chunk in enumerate(chunks, start=1):
                    part_args = dict(base_args)
                    part_args["goal"] = _normalize_chat_goal_with_message(goal, chunk)
                    if req_key:
                        part_args["request_key"] = f"{req_key}#part-{idx}"
                    else:
                        part_args.pop("request_key", None)
                    planned.append(part_args)
                return planned, len(cleaned), len(chunks)
    if short == "sequence":
        expanded_goal, expanded_count = expand_sequence_chat_steps(goal, threshold=threshold)
        if expanded_count > 0:
            rewritten = dict(base_args)
            rewritten["goal"] = expanded_goal
            return [rewritten], 0, expanded_count
    return [base_args], 0, 0
