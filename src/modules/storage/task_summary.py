"""游戏单步成功记录的写入与拆读。摘要先留结果，读旧记录时分开目的和实际回执。

本模块只管记录正文的行格式（写入与拆读），不判定记录能不能当作交付证据；
判定与终态文案在 ``delivery_evidence``。``result_unconfirmed`` / ``counted_receipt``
从这里转出，是给既有调用点（如 minecraft 的 goal_records）保留的引用入口，判定本体只有一份。
"""

from __future__ import annotations

from src.modules.storage.delivery_evidence import counted_receipt, result_unconfirmed

__all__ = [
    "counted_receipt",
    "format_task_summary",
    "result_unconfirmed",
    "split_task_summary",
]

_RESULT = "结果："
_PURPOSE = "｜目的："
_MAX_CHARS = 120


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
