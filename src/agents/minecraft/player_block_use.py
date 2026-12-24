"""别的玩家用了一下机器与机关：Mod 的 ``player_block_use`` 事件读成给主播的一句话。

服务端已经筛过范围（16 格内、有方块实体的或发红石信号的方块；开门、踩压力板这类环境动作不推），
Mod 按人与方块合并成一条：同一名玩家对着同一格 2 秒内的连着点攒次数，安静 2 秒后发出；
一名玩家一分钟最多 12 条，再多的合成一条只写总次数。那句话按先后写谁、拿着什么、对哪个方块、
在你哪个方位几格、连着几下，例如"玩家 Alex（e4）拿着铁剑，使用了拉杆（你前方 2 格），连着 4 下"；
溢出的合并条只有"玩家 Alex 这一分钟又对机器操作了 12 次"，方块、坐标与手持物缺省。

主播这头要的是一句能顺口接的话：谁、动了什么、连着几下照说（次数是观众听得懂的），
观察编号与方位距离去掉；口径与肢体动作同族——这是别人对周围机器与机关的正常玩法，不是打她。
"""

from __future__ import annotations

import re
from typing import Any, Dict, Final

__all__ = ["PLAYER_BLOCK_USE", "block_use_of", "spoken_line"]

#: Mod 事件种类：别的玩家用了一下机器与机关；给主播的叙事种类与它同名
PLAYER_BLOCK_USE: Final = "player_block_use"

#: 事件里结构化事实的字段名（Mod 的 ``EventFacts.field()`` 给的名字：谁、对哪格、几下、手持什么）
_DETAIL_KEY = "player_block_use"

#: 紧跟在英文玩家名后面的观察编号（e4 这类）：去掉后留一个空格，不粘成"Alex拿着铁剑"
_ID_AFTER_NAME = re.compile(r"(?<=[A-Za-z0-9_])\s*[（(][a-z]\d+[）)](?=[^\s，；：。、,;:])")
#: 括号里的观察编号：给游戏 Agent 对号用的，主播念出来没有意义
_OBSERVATION_IDS = re.compile(r"\s*[（(][a-z]\d+[）)]")
#: 括号里的方位距离（"（你前方 2 格）"）：那格机器在哪是定位遥测，主播用不上
_BEARING_ASIDE = re.compile(
    r"\s*[（(]\s*你?(?:脚边|(?:左前方|右前方|左后方|右后方|前方|后方|左侧|右侧|上方|下方)(?:\s*\d+\s*格)?)\s*[）)]"
)

#: 给主播的口径：这是别人对周围机器与机关的正常玩法，不当威胁讲
_HOW_TO_TAKE_IT = "有人在对周围的机器与机关动手（按钮、拉杆、开机器或箱子这类），多半是好奇在玩，不是打我"


def block_use_of(event: Dict[str, Any]) -> Dict[str, Any]:
    """事件附带的 ``player_block_use`` 结构化事实（谁、对哪格方块、连着几下、手持什么）的副本；缺省给空字典。"""
    detail = event.get(_DETAIL_KEY)
    return dict(detail) if isinstance(detail, dict) else {}


def spoken_line(message: str) -> str:
    """给主播的一句话：谁动了什么照说（连着几下保留），观察编号与方位距离去掉，后面跟着怎么接的口径。"""
    text = _OBSERVATION_IDS.sub("", _ID_AFTER_NAME.sub(" ", _BEARING_ASIDE.sub("", str(message or ""))))
    fact = text.strip().rstrip("。") or "有玩家动了周围的机器与机关"
    return f"{fact}。{_HOW_TO_TAKE_IT}"
