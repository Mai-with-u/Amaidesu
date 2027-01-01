"""读工作文档时附在笔记后面的当前状态快照。

工作笔记由模型全量覆盖写：模型会把当时的背包、装备、位置、血量一起抄进去，
下一批读到就照抄旧数字，说出来和现场对不上。读工作文档时服务端现查一次
``observe(self)``，把位置、背包、装备、血量写成一段附在笔记后面——读的人以这段
快照为准，笔记里的同类数字只当历史参考。

现查失败（游戏未连接、读取出错）时写明"当前不可用"，不中断读取。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .attention_matrix import dimension_name, item_name
from .known_places import base_summary
from .maicraft import MaicraftReply
from .mod_facts import chain_mining_text, low_gear_bar_note, mod_features_text

__all__ = ["RESTORED_TODOS_NOTICE", "SNAPSHOT_TITLE", "build_snapshot", "unavailable_snapshot"]

#: 快照段的抬头
SNAPSHOT_TITLE = "【当前状态快照】"

#: 待办清单恢复自上一场且本场尚未重写时，附在待办清单后面的固定说明
#:（判定见 state.py 的 ``todos_from_last_session``；模型照说明先重建本场待办，重写后说明自动消失）
RESTORED_TODOS_NOTICE = (
    "——以上恢复自上一场收播，其中记的持有数量与位置是当时的快照，不代表现在。"
    "本场待办尚未建立：先观察当场情况（背包；要动用库存的先查 ME 网络），再重写本场待办。"
    "重写时把群里便条里还没结的一并过一遍，该接的记进本场待办。"
    "旧条目逐条处置：仍要做的按当场情况改写后保留，失效的移出；"
    "带约#N / 便条#N 的只保留承诺本身（欠谁、欠多少），不带持有位置。"
    "写完待办，同时写下一两件今天自己想做的事（想玩的内容、想给观众看的东西）。"
)

#: 装备与手持栏位低比例进度条提醒阈值（bar_percent <= 20 时附低耐久或低电量提醒）
_LOW_GEAR_BAR_PERCENT = 20
_ARMOR_SLOTS = frozenset({"head", "chest", "legs", "feet"})
_SLOT_PREFIXES: Dict[str, str] = {
    "mainhand": "手上拿着",
    "offhand": "副手拿着",
    "head": "",
    "chest": "",
    "legs": "",
    "feet": "",
}


def unavailable_snapshot(reason: str = "游戏连接还没就绪") -> str:
    """现查不可用时的快照段：写明当前不可用，不中断读取。"""
    return (
        f"{SNAPSHOT_TITLE}当前不可用（{reason}）：这一段没有现查的数字，"
        "笔记正文里的背包、装备、位置、血量只能当历史参考。"
    )


def _number(value: Any) -> Optional[str]:
    """数值 → 短字符串；不是数就当没有。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    rounded = round(float(value), 1)
    return str(int(rounded)) if rounded == int(rounded) else str(rounded)


def _position_text(data: Dict[str, Any]) -> Optional[str]:
    """当前位置：维度 + 坐标（没有坐标就只写维度）。"""
    position = data.get("position") if isinstance(data.get("position"), dict) else {}
    axes = [_number(position.get(axis)) for axis in ("x", "y", "z")]
    dimension = dimension_name(str(position.get("dimension") or ""))
    if all(axis is not None for axis in axes):
        where = f"{dimension} " if dimension else ""
        return f"{where}({', '.join(str(axis) for axis in axes)})"
    return dimension or None


def _health_text(data: Dict[str, Any]) -> Optional[str]:
    """血量与饱食度（Mod 只报还剩多少，报了才写）。"""
    health = _number(data.get("health"))
    food = _number(data.get("food"))
    parts = []
    if health is not None:
        parts.append(f"血量 {health}")
    if food is not None:
        parts.append(f"饱食 {food}")
    return "、".join(parts) if parts else None


def _damaged_durability_suffix(entry: Dict[str, Any]) -> str:
    """背包物品带有效未满耐久时生成后缀（如『（耐久 1/250）』）；满耐久或旧版无字段返回空串。"""
    durability = entry.get("durability")
    max_durability = entry.get("max_durability")
    if (
        isinstance(durability, int)
        and not isinstance(durability, bool)
        and isinstance(max_durability, int)
        and not isinstance(max_durability, bool)
        and max_durability > 0
        and 0 <= durability < max_durability
    ):
        return f"（耐久 {durability}/{max_durability}）"
    return ""


def _low_gear_bars(data: Dict[str, Any]) -> List[tuple[str, str, int]]:
    """提取手持与护甲栏位中 bar_percent <= 20 的低比例进度条条目（栏位名、物品 ID、整数百分比）。"""
    raw_bars = data.get("gear_bars")
    if not isinstance(raw_bars, list):
        return []
    low: List[tuple[str, str, int]] = []
    for bar in raw_bars:
        if not isinstance(bar, dict):
            continue
        slot = str(bar.get("slot") or "").strip()
        raw_item = str(bar.get("item") or "").strip()
        percent = bar.get("bar_percent")
        if (
            slot not in _SLOT_PREFIXES
            or not raw_item
            or isinstance(percent, bool)
            or not isinstance(percent, (int, float))
            or not (0 <= percent <= _LOW_GEAR_BAR_PERCENT)
        ):
            continue
        low.append((slot, raw_item, int(round(percent))))
    return low


def _equipment_text(data: Dict[str, Any]) -> Optional[str]:
    """身上的装备：护甲与手上拿的东西；对应手持或护甲格进度条 ≤20% 时按装备类型附低耐久或低电量提醒。"""
    low_bars = _low_gear_bars(data)
    consumed_indices: set[int] = set()
    parts: List[str] = []
    for item in data.get("armor") or []:
        if not isinstance(item, str) or not item:
            continue
        matched = next(
            (
                idx
                for idx, (slot, bar_item, _pct) in enumerate(low_bars)
                if idx not in consumed_indices and slot in _ARMOR_SLOTS and bar_item == item
            ),
            None,
        )
        if matched is not None:
            consumed_indices.add(matched)
            parts.append(f"{item_name(item)}{low_gear_bar_note(item, low_bars[matched][2])}")
        else:
            parts.append(item_name(item))
    held = data.get("held")
    if isinstance(held, str) and held:
        matched = next(
            (
                idx
                for idx, (slot, _bar_item, _pct) in enumerate(low_bars)
                if idx not in consumed_indices and slot == "mainhand"
            ),
            None,
        )
        if matched is not None:
            consumed_indices.add(matched)
            # 依进度条所属物品区分低电量与低耐久，避免带电装备在快照里被写成低耐久
            bar_item, pct = low_bars[matched][1], low_bars[matched][2]
            parts.append(f"手上拿着{item_name(held)}{low_gear_bar_note(bar_item, pct)}")
        else:
            parts.append(f"手上拿着{item_name(held)}")
    for idx, (slot, bar_item, pct) in enumerate(low_bars):
        if idx in consumed_indices:
            continue
        prefix = _SLOT_PREFIXES[slot]
        parts.append(f"{prefix}{item_name(bar_item)}{low_gear_bar_note(bar_item, pct)}")
    return "、".join(parts) if parts else None


def _inventory_text(data: Dict[str, Any]) -> Optional[str]:
    """背包：按物品合并后的名称、数量及受损装备的剩余耐久。"""
    entries = data.get("inventory")
    if not isinstance(entries, list):
        return None
    parts: List[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = item_name(str(entry.get("item") or ""))
        if not name:
            continue
        count = _number(entry.get("count"))
        base = f"{name} ×{count}" if count is not None else name
        parts.append(f"{base}{_damaged_durability_suffix(entry)}")
    return "、".join(parts) if parts else None


def _base_text(data: Dict[str, Any]) -> Optional[str]:
    """恢复旧笔记时先核实哪些工程还在发展，床的位置仍按游戏实际读数。"""
    bases = base_summary(data)
    if not bases:
        return None
    labels = {"main": "主基地", "outpost": "分基地", "retired": "停用基地"}
    parts = []
    for base in bases:
        distance = f"（{base['distance']} 格）" if "distance" in base else ""
        parts.append(f"{labels.get(base['status'], '基地')}「{base['name']}」{distance}")
    respawn = data.get("respawn")
    if isinstance(respawn, dict) and respawn.get("base"):
        certainty = "在" if respawn.get("confirmed") is True else "可能在"
        parts.append(f"重生点{certainty}「{respawn['base']}」")
    return "，".join(parts)


def build_snapshot(reply: MaicraftReply, fallback_facts: Optional[Dict[str, str]] = None) -> str:
    """一次 ``observe(self)`` 的回复 → 给读者看的当前状态快照段。"""
    if not reply.ok:
        reason = reply.error_message or reply.error_code or "读取失败"
        return f"{SNAPSHOT_TITLE}当前不可用（{reason}）：这一段没有现查的数字，笔记里的同类数字只能当历史参考。"
    data = reply.data
    extra = fallback_facts or {}
    lines = [f"{SNAPSHOT_TITLE}读工作文档这一刻现查的，以这里的数字为准："]
    fields = [
        ("基地", _base_text(data)),
        ("位置", _position_text(data)),
        ("状态", _health_text(data)),
        ("装备", _equipment_text(data)),
        ("背包", _inventory_text(data)),
        ("实例能力", mod_features_text(data) or extra.get("mod_features")),
        ("最近挖掘", chain_mining_text(data.get("last_chain_mining")) or extra.get("last_chain_mining")),
        ("近期留坑", extra.get("recent_pits")),
    ]
    written = False
    for label, value in fields:
        if value:
            lines.append(f"{label}：{value}")
            written = True
    if not written:
        lines.append("这次没读到可用的身体数据（位置、装备、背包、血量都没报）。")
    return "\n".join(lines)
