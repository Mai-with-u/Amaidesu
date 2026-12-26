"""行动历史只存原始操作和精简回执。变化中的任务状态只在发请求时读取。"""

from __future__ import annotations

import json
from typing import Any

from src.modules.context import DOC_KEY, HistoryArchive, TokenCounter, group_spans

from .context import INSTRUCTION_KEY, OPENING_KEY, is_pinned_message, json_text, strip_unsendable
from .context_fold import RECALL_HINT

Message = dict[str, Any]


# 只精简可再次查询的目录。物品变化、施工步骤、失败明细及未知类型始终保留。
_DIRECTORY_FIELDS = frozenset(
    {
        "devices",
        "contents",
        "heard",
        "ports",
        "facilities",
        "network_stock",
        "records",
        "connections",
        "entities",
        "stations",
    }
)


def _project_lists(value: Any, targets: set[str], field: str = "") -> Any:
    """缩短已知目录，额外保留明确查询的目标，不能用目录的局部样本证明不存在。"""
    if isinstance(value, dict):
        return {key: _project_lists(item, targets, key) for key, item in value.items()}
    if not isinstance(value, list):
        return value
    if field not in _DIRECTORY_FIELDS or len(value) <= 12:
        return [_project_lists(item, targets) for item in value]
    selected = []
    for i, item in enumerate(value):
        if i < 8 or i >= len(value) - 2 or (targets and any(term in json_text(item) for term in targets)):
            selected.append(_project_lists(item, targets))
    if len(selected) < len(value):
        selected.append({"省略条数": len(value) - len(selected)})
    return selected


def _complete(group: list[Message]) -> bool:
    """只有每个调用都有对应回执，整组才可以退出当前对话。"""
    calls = group[0].get("tool_calls") or []
    return not calls or {c.get("id") for c in calls} == {m.get("tool_call_id") for m in group[1:]}


class RecentHistory:
    """只在写入大回执或预算不足时移出原文。每个任务使用 Agent 已有的原文查询工具。"""

    def __init__(self, *, doc_exempt_max_tokens: int = 0) -> None:
        self._doc_limit = doc_exempt_max_tokens
        self._counter = TokenCounter()
        self._first: str = ""
        self._last: str = ""

    def clear(self) -> None:
        self._first = self._last = ""

    def switch_world(self, messages: list[Message], store: HistoryArchive) -> None:
        """换存档只保留角色说明、任务原话和进行中的调用组，旧现场不能当成新现场。"""
        keep = []
        for start, end in group_spans(messages):
            first = messages[start]
            if first.get("role") == "system" or first.get(INSTRUCTION_KEY):
                keep.extend(messages[start:end])
            elif not _complete(messages[start:end]):
                keep.extend(messages[start:end])
        messages[:] = keep
        self.clear()
        store.clear()

    def references(self) -> str:
        return f"较早操作原文 {self._first} 至 {self._last}，{RECALL_HINT}" if self._first else ""

    def receipt(
        self,
        store: HistoryArchive,
        call_id: str,
        observation: dict[str, Any],
        *,
        expand: bool,
        arguments: dict[str, Any] | None = None,
    ) -> Message:
        raw = json.dumps(observation, ensure_ascii=False, default=str)
        message = {"role": "tool", "tool_call_id": call_id, "content": raw}
        if strip_unsendable([message]):
            return message
        if expand or not isinstance(observation, dict) or len(raw) < 4000:
            return message
        targets = {
            v
            for k, v in (arguments or {}).items()
            if k in {"query", "id", "target", "item", "filter", "name"} and isinstance(v, str) and v
        }
        projected = _project_lists(observation, targets)
        if projected == observation or len(json_text(projected)) + 256 >= len(raw):
            return message
        block = store.archive([message])
        projected["原文编号"] = block
        projected["列表说明"] = f"列表有省略，不能据此判断不存在。{RECALL_HINT}"
        return {**message, "content": json_text(projected)}

    def fit_latest(self, messages: list[Message], store: HistoryArchive, *, excess: int) -> bool:
        """超大单条回执也不能拆散调用组；保留可定位原文的编号和结果开头。"""
        changed = False
        for index, message in enumerate(messages):
            if message.get(OPENING_KEY) and isinstance(message.get("content"), list):
                # 开局代读也可能是本次请求的最后一组，只缩短其中超大的观察。
                parts = list(message["content"])
                for i, part in enumerate(parts):
                    if not isinstance(part, dict) or part.get("type") != "text":
                        continue
                    text = part.get("text", "")
                    if len(text) < 1024:
                        continue
                    ref = store.archive([{"role": "user", "content": text}])
                    parts[i] = {**part, "text": f"{text[:160]}… [部分开局资料 {ref}，{RECALL_HINT}]"}
                    changed = True
                if parts != message["content"]:
                    messages[index] = {**message, "content": parts}
                    excess -= self._counter.message(message) - self._counter.message(messages[index])
                    if excess <= 0:
                        break
                continue
            if message.get("role") != "tool" or message.get("_archived_receipt"):
                continue
            cost = self._counter.message(message)
            if cost < 512:
                continue
            ref = store.archive([message])
            preview = str(message.get("content", ""))[:160]
            messages[index] = {
                **message,
                "content": f"[部分回执 {ref}，{RECALL_HINT}] {preview}…",
                "_archived_receipt": True,
            }
            changed = True
            excess -= cost - self._counter.message(messages[index])
            if excess <= 0:
                break
        return changed

    def archive_completed(self, messages: list[Message], store: HistoryArchive) -> None:
        """请求被服务端拒绝而必须重开时，已完成的操作仍能按原文查证。"""
        for start, end in group_spans(messages):
            group = messages[start:end]
            if _complete(group) and not any(is_pinned_message(m) for m in group):
                self._save(store, group)

    def _save(self, store: HistoryArchive, group: list[Message]) -> None:
        block = store.archive(group)
        self._first = self._first or block
        self._last = block

    def _documents(self, messages: list[Message]) -> set[int]:
        """文档键首次出现的顺序决定淘汰顺序，后续查阅只更新该键对应的最新原文。"""
        if not self._doc_limit:
            return set()
        latest = {m[DOC_KEY]: i for i, m in enumerate(messages) if m.get(DOC_KEY)}
        remaining = self._doc_limit
        keep = set()
        for index in reversed(latest.values()):
            remaining -= self._counter.message(messages[index])
            if remaining < 0:
                break
            keep.add(index)
        return keep

    def trim(self, messages: list[Message], store: HistoryArchive, *, excess: int, keep: int) -> bool:
        """只移走已结束的整组操作，不拆开调用与结果，不收起当前请求的最新一组。"""
        spans = group_spans(messages)
        protected = self._documents(messages)
        cut: set[int] = set()
        for start, end in spans[: max(0, len(spans) - max(1, keep))]:
            group = messages[start:end]
            if any(i in protected for i in range(start, end)) or any(is_pinned_message(m) for m in group):
                continue
            if not _complete(group):
                continue
            self._save(store, group)
            cut.update(range(start, end))
            excess -= self._counter.messages(group)
            if excess <= 0:
                break
        if cut:
            messages[:] = [m for i, m in enumerate(messages) if i not in cut]
        return bool(cut)
