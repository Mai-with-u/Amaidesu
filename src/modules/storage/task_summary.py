"""游戏单步成功记录的写入与拆读。摘要先留结果，读旧记录时分开目的和实际回执。"""

from __future__ import annotations

import re

_RECEIPT = re.compile(
    r"(?:拿到|收到|取得|获得|产出|取出|收获|压出|做出|制成)了?\s*(?P<count>[1-9]\d*)\s*[个件块份条把枚张本]\s*(?P<item>[\w.:-]+)"
)
_RESULT = "结果："
_PURPOSE = "｜目的："
_MAX_CHARS = 120


def counted_receipt(result: str) -> tuple[int, str] | None:
    """只认结果中带数量和物品的实得动作。库存、需求和缺口各有独立含义。"""
    match = _RECEIPT.search(result)
    if not match or result[: match.start()].endswith(("未", "没", "没有", "需要", "等待", "还要")):
        return None
    return int(match["count"]), match["item"]


def format_task_summary(result: str, purpose: str) -> str:
    """目的随结果保留，单有目的时没有可登记的成功回执。"""
    if not result:
        return ""
    message = _RESULT + result
    if purpose and purpose != result and len(message) + len(_PURPOSE) + 1 < _MAX_CHARS:
        message += _PURPOSE + purpose
    return message if len(message) <= _MAX_CHARS else message[: _MAX_CHARS - 1] + "…"


def split_task_summary(message: str) -> tuple[str, str]:
    """返回结果和目的。旧行按当时的“目的：结果”读法只拆第一个全角冒号。"""
    if message.startswith(_RESULT):
        result, _, purpose = message.removeprefix(_RESULT).partition(_PURPOSE)
        return result.strip(), purpose.strip()
    purpose, sep, result = message.partition("：")
    return (result.strip(), purpose.strip()) if sep else (message, "")
