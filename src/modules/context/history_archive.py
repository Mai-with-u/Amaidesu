"""只读原文存取。归档时保存一次文本，不保留可变消息对象或图片本体。"""

from __future__ import annotations

from typing import Any, List, Mapping, Sequence

_MAX_HITS = 8
_SNIPPET_RADIUS = 160


class HistoryArchive:
    """单次任务的原文库。清空后编号继续增长，过期引用不能指向新存档的记录。"""

    def __init__(self) -> None:
        self._entries: dict[str, str] = {}
        self._next_id = 1

    def clear(self) -> None:
        self._entries.clear()

    def archive(self, originals: Sequence[Mapping[str, Any]]) -> str:
        if not originals:
            raise ValueError("不能保存空记录")
        ref = f"b{self._next_id}"
        self._entries[ref] = _render(originals)
        self._next_id += 1
        return ref

    def recall(self, *, block: str = "", query: str = "", max_chars: int, offset: int = 0) -> dict[str, Any]:
        """指定编号可按字符续读。跨记录查询先查最近的原文，同一次查询共享展示预算。"""
        block, query = block.strip(), query.strip()
        if max_chars <= 0 or offset < 0 or (offset and (query or not block)):
            return {"ok": False, "error": "续读需要原文编号、非负偏移量和正数页长"}
        if not block and not query:
            return {"ok": False, "error": "block 和 query 至少填一个"}
        if block:
            text = self._entries.get(block)
            if text is None:
                return {"ok": False, "error": f"当前任务没有原文 {block}"}
            if query:
                hits = _snippets(text, query)
                return {"ok": True, "block": block, "hits": _limit(hits, max_chars)} if hits else _miss(query, block)
            result: dict[str, Any] = {"ok": True, "block": block, "original": text[offset : offset + max_chars]}
            if offset + max_chars < len(text):
                result.update(next_offset=offset + max_chars, truncated=f"原文共 {len(text)} 字，可带 offset 继续读")
            return result
        matches = []
        for ref, text in reversed(self._entries.items()):
            for snippet in _limit(_snippets(text, query), max_chars):
                matches.append({"block": ref, "snippet": snippet})
                max_chars -= len(snippet)
                if max_chars <= 0 or len(matches) >= _MAX_HITS:
                    return {"ok": True, "hits": matches}
        return {"ok": True, "hits": matches} if matches else _miss(query, "")


def _limit(snippets: list[str], remaining: int) -> list[str]:
    result = []
    for snippet in snippets:
        if remaining <= 0:
            break
        result.append(snippet[:remaining])
        remaining -= len(snippet)
    return result


def _content_text(content: Any) -> str:
    """正文转纯文本：分段正文只取文本段，图像引用写一个占位。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        pieces = []
        for part in content:
            if isinstance(part, Mapping) and part.get("type") == "text":
                pieces.append(str(part.get("text", "")))
            elif isinstance(part, Mapping) and part.get("type") in ("image_ref", "image_url"):
                pieces.append("[图]")
            else:
                pieces.append(str(part))
        return "".join(pieces)
    return str(content)


def _render(messages: Sequence[Mapping[str, Any]]) -> str:
    """把一段原文渲染成可读文本：每条一行起头写角色，助手的工具调用写出名字和参数。"""
    lines = []
    for message in messages:
        role = str(message.get("role") or "")
        text = _content_text(message.get("content"))
        calls = [
            f"{call.get('id', '')} {(call.get('function') or {}).get('name', '')} {(call.get('function') or {}).get('arguments', '')}"
            for call in message.get("tool_calls") or []
        ]
        if calls:
            text = (text + "\n" if text else "") + "调用 " + "；".join(calls)
        lines.append(f"{role}: {text}")
    return "\n".join(lines)


def _snippets(text: str, query: str) -> List[str]:
    """在文本里找关键词，返回命中处前后各一段的片段；整句找不到时按空格拆开逐词找。"""
    folded = text.casefold()
    terms = [query] + (query.split() if len(query.split()) > 1 else [])
    for term in terms:
        needle = term.casefold()
        positions: List[int] = []
        start = folded.find(needle)
        while start >= 0 and len(positions) < _MAX_HITS:
            if not positions or start - positions[-1] > _SNIPPET_RADIUS * 2:
                positions.append(start)
            start = folded.find(needle, start + len(needle))
        if positions:
            return [text[max(0, at - _SNIPPET_RADIUS) : at + len(needle) + _SNIPPET_RADIUS] for at in positions]
    return []


def _miss(query: str, block: str) -> dict[str, Any]:
    where = f"块 {block}" if block else "块库"
    return {"ok": True, "hits": [], "note": f"{where}里没找到「{query}」"}
