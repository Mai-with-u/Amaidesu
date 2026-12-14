"""游戏单步成功记录的写入与拆读。摘要先留结果，读旧记录时分开目的和实际回执。"""

from __future__ import annotations

import re

_RECEIPT = re.compile(
    r"(?:拿到|收到|取得|获得|产出|取出|收获|压出|做出|制成)了?\s*(?P<count>[1-9]\d*)\s*[个件块份条把枚张本]\s*(?P<item>[\w.:-]+)"
)
_RESULT = "结果："
_PURPOSE = "｜目的："
_MAX_CHARS = 120

# 只做了一半、部分拿到、产量为 0、结果未知或只完成放置/启动动作的回执，不能证明目标产出了成果
_UNCONFIRMED_RESULT_WORDS = (
    "只做了一半",
    "部分拿到",
    "按图建了一部分",
    "只做了一部分",
    "实际产量未知",
    "可能已被转运",
    "还差",
    "没进背包",
    "未新增",
    "没弄齐",
    "没有开始",
    "没有能靠近",
    "不等待出货",
    "已跳过本次收货",
    "稍后自行来取",
    "等待产出",
    "等产出",
    "已把料放进",
)
_ZERO_RESULT_RE = re.compile(
    r"(?:新增|收进背包|拿到|做了|做成)\s*0(?:\s*/\s*\d+)?(?:\s*(?:件|个|步))?|(?<!\d)0\s*/\s*\d+"
)


def result_unconfirmed(text: str) -> bool:
    """判断目标摘要/回执是否只说明部分完成、零产出、结果未知或仅完成放置启动动作（不能当产出证明）。"""
    raw = str(text or "")
    return any(word in raw for word in _UNCONFIRMED_RESULT_WORDS) or _ZERO_RESULT_RE.search(raw) is not None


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
