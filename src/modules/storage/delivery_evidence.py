"""交付证据口径：哪条记录撑得住"做成了"、未交付的终态与未核实的完成说法怎么写。

她嘴上说"做成了"不等于游戏里真做成了：只做了一半、产量为 0、结果未知或只完成放置动作的回执，
以及写着没做成的里程碑与上报，都不能当作完成证据。本模块集中这些判定与文案，供下播整理
（settle_proof）、场次概览、当前动态（game_now）、委派记录（goal_records）与事件抽样共用：
改口径只改这里，不改各调用点。

记录正文本身的写入与拆读（"结果：…｜目的：…"）在 ``task_summary``，本模块不管行格式。
"""

from __future__ import annotations

import re

__all__ = [
    "UNVERIFIED_MARK",
    "counted_receipt",
    "has_failed_word",
    "mark_unverified",
    "result_unconfirmed",
    "unproven_status_text",
]

# 只认结果中带数量和物品的实得动作。库存、需求和缺口各有独立含义。
_RECEIPT = re.compile(
    r"(?:拿到|收到|取得|获得|产出|取出|收获|压出|做出|制成|炼出|烧出|烧成|合成)了?"
    r"\s*(?P<count>[1-9]\d*|[一二三四五六七八九十两]+)\s*[个件块份条把枚张本]\s*(?P<item>[\w.:-]+)"
)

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

# 里程碑、上报里写着没做成的：撑不了"做成了"，不列
_FAILED_WORDS = (
    "没有完成",
    "没完成",
    "未完成",
    "没做成",
    "没成功",
    "失败",
    "失效",
    "没交付",
    "没有开始",
    "没开始",
    "取消了",
    "停着没动",
    "放弃",
)

# 委派没交付的几种终态怎么写（列出来让模型知道这件事没做成，但不能作证；主播单方结单而游戏那边没交付的也不算证据）
_UNPROVEN_STATUS = {
    "undelivered": "停了没交付",
    "closed_by_initiator": "她认定做完了，游戏那边没交付",
    "interrupted": "被重启打断，做到哪不确定",
    "cancelled": "撤掉了",
    "failed": "失败了",
    "timeout": "超时了",
}

# 没核实到的完成说法写进档案时的标记：代码写的，整理报告按它数这一场有几条
UNVERIFIED_MARK = "（游戏记录里没核实到）"
# 档案标题里游戏名那一截（"Minecraft：……"）至多这么长，"她说"插在它后面
_GAME_HEAD_CHARS = 12


def result_unconfirmed(text: str) -> bool:
    """判断目标摘要/回执是否只说明部分完成、零产出、结果未知或仅完成放置启动动作（不能当产出证明）。"""
    raw = str(text or "")
    return any(word in raw for word in _UNCONFIRMED_RESULT_WORDS) or _ZERO_RESULT_RE.search(raw) is not None


def counted_receipt(result: str) -> tuple[int, str] | None:
    """只认结果中带数量和物品的实得动作。库存、需求和缺口各有独立含义。"""
    match = _RECEIPT.search(result)
    if not match or result[: match.start()].endswith(("未", "没", "没有", "需要", "等待", "还要")):
        return None
    raw_count = match["count"]
    if raw_count.isdigit():
        count = int(raw_count)
    else:
        digits = raw_count.translate(str.maketrans("零一二三四五六七八九两", "01234567892"))
        if "十" in digits:
            tens, _, units = digits.partition("十")
            try:
                count = (int(tens) if tens else 1) * 10 + (int(units) if units else 0)
            except ValueError:
                return None
        elif digits.isdigit():
            count = int(digits)
        else:
            return None
    return count, match["item"]


def has_failed_word(text: str) -> bool:
    """里程碑、上报正文里有没有写着没做成的词（有则这条记录撑不了"做成了"）。"""
    raw = str(text or "")
    return any(word in raw for word in _FAILED_WORDS)


def unproven_status_text(status: str) -> str:
    """委派未交付终态的档案写法；认不出的终态原样返回。"""
    return _UNPROVEN_STATUS.get(str(status or ""), str(status or ""))


def mark_unverified(title: str) -> str:
    """没核实到的完成说法写进档案的样子："Minecraft：她说门装好了（游戏记录里没核实到）"。

    标题以游戏名开头时"她说"插在游戏名后面，读起来还是那个游戏里的一件事。
    """
    head, sep, body = title.partition("：")
    if sep and body and len(head) <= _GAME_HEAD_CHARS:
        return f"{head}：她说{body}{UNVERIFIED_MARK}"
    return f"她说{title}{UNVERIFIED_MARK}"
