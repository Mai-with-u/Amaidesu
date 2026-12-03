"""名字匹配的统一实现：主播侧所有"某段文本是否提到某位玩家/观众"的判定与定位共用一把尺子。

匹配口径（宽松档）：全名大小写不敏感子串即命中；主播口头常把带后缀的昵称叫成前半截
（如 "Player_abc" 叫成 "Player"、"观众甲Abc" 叫成 "观众甲"），因此长度达标的汉字片段
（≥2 字）与字母数字片段（≥3 字符）也视为命中。
"""

from __future__ import annotations

import re

__all__ = ["find_name_pos", "mentions_name"]

# 名字切主片段：中文连字或英文数字连串（如 "Player_abc" -> ["Player", "abc"]，"观众甲Abc" -> ["观众甲", "Abc"]）
_NAME_PART = re.compile(r"[A-Za-z0-9]+|[一-鿿]+")


def find_name_pos(name: str, text: str) -> int:
    """返回 ``text`` 中首次命中 ``name`` 的偏移（无命中返回 -1），口径与 :func:`mentions_name` 一致。

    依次考虑全名与名字主片段，取最早出现的命中位置；调用方需要"提到谁在前、谁在后"的排序时用它，
    只关心是否命中时直接用 :func:`mentions_name`。
    """
    clean_name = (name or "").strip()
    clean_text = (text or "").strip()
    if not clean_name or not clean_text:
        return -1
    lowered_text = clean_text.lower()
    earliest = lowered_text.find(clean_name.lower())
    for part in sorted(_NAME_PART.findall(clean_name), key=len, reverse=True):
        min_len = 2 if "一" <= part[0] <= "鿿" else 3
        if len(part) >= min_len:
            pos = lowered_text.find(part.lower())
            if pos >= 0 and (earliest < 0 or pos < earliest):
                earliest = pos
    return earliest


def mentions_name(name: str, text: str) -> bool:
    """文本 ``text`` 是否点到了 ``name``（全名大小写不敏感匹配，或够长的名字主片段匹配）。"""
    return find_name_pos(name, text) >= 0
