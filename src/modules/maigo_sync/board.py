"""MaiGO 留言板的留言条目解析与面向提示词的渲染。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, List, Sequence

__all__ = [
    "BoardMaterialEntry",
    "BoardMessageEntry",
    "parse_board_messages",
    "render_board_messages_for_prompt",
]


@dataclass
class BoardMaterialEntry:
    """留言附带的一份材料：链接（带 url 与可选标题）或图片（带 media_id）。"""

    kind: str
    url: str = ""
    title: str = ""
    material_id: Any = None
    mime_type: str = ""


@dataclass
class BoardMessageEntry:
    """留言板上的一条留言：贴留言端的原始事件快照，带提及与材料。"""

    id: int
    source_branch: str
    kind: str
    summary: str
    created_at_ms: int = 0
    reaction: str = ""
    materials: List[BoardMaterialEntry] = field(default_factory=list)


def _parse_material(item: Any) -> BoardMaterialEntry:
    """解析单条材料；非 dict 按空材料处理，字段逐项容错。"""
    if not isinstance(item, dict):
        return BoardMaterialEntry(kind="")
    raw_material_id = item.get("material_id")
    try:
        material_id: Any = int(raw_material_id) if raw_material_id is not None else None
    except (TypeError, ValueError):
        material_id = raw_material_id
    return BoardMaterialEntry(
        kind=str(item.get("kind") or "").strip(),
        url=str(item.get("url") or "").strip(),
        title=str(item.get("title") or "").strip(),
        material_id=material_id,
        mime_type=str(item.get("mime_type") or "").strip(),
    )


def parse_board_messages(raw: Any) -> List[BoardMessageEntry]:
    """把服务端返回的 ``board_messages`` 列表解析为条目对象；逐项容错，跳过缺 id 或 summary 的坏行。"""
    if not isinstance(raw, list):
        return []
    entries: List[BoardMessageEntry] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            message_id = int(item.get("id") or 0)
        except (TypeError, ValueError):
            continue
        summary = str(item.get("summary") or "").strip()
        if message_id <= 0 or not summary:
            continue
        materials_raw = item.get("materials")
        materials = [_parse_material(mat) for mat in materials_raw] if isinstance(materials_raw, list) else []
        try:
            created_at_ms = int(item.get("created_at_ms") or 0)
        except (TypeError, ValueError):
            created_at_ms = 0
        entries.append(
            BoardMessageEntry(
                id=message_id,
                source_branch=str(item.get("source_branch") or "").strip(),
                kind=str(item.get("kind") or "").strip(),
                summary=summary,
                created_at_ms=created_at_ms,
                reaction=str(item.get("reaction") or "").strip(),
                materials=materials,
            )
        )
    return entries


def render_board_messages_for_prompt(entries: Sequence[BoardMessageEntry]) -> str:
    """把留言条目渲染成每条一行的提示词文本（不写 JSON，材料并入行内括注）。"""
    lines: List[str] = []
    for entry in entries:
        parts = [f"- #{entry.id}（来自{entry.source_branch or '未知端'}）：{entry.summary}"]
        for mat in entry.materials:
            if mat.kind == "link" and mat.url:
                title = f"：{mat.title}" if mat.title else ""
                parts.append(f"（附链接{title}）")
            elif mat.kind == "image":
                parts.append("（附图）")
        if entry.reaction:
            parts.append(f"对方备注：{entry.reaction}")
        lines.append("".join(parts))
    return "\n".join(lines)
