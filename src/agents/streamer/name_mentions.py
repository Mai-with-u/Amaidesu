"""名字匹配的统一实现：主播侧所有"某段文本是否提到某位玩家/观众"的判定与定位共用一把尺子。

匹配口径（宽松档）：全名大小写不敏感子串即命中；主播口头常把带后缀的昵称叫成前半截
（如 "Player_abc" 叫成 "Player"、"观众甲Abc" 叫成 "观众甲"），因此长度达标的汉字片段
（≥2 字）与字母数字片段（≥3 字符）也视为命中。

进房/上线问候的三张特征词表与"哪条弹幕算问候报到、哪句台词算重复欢迎"的判定也属主于此：
出声前欢迎去重、房间态势的已欢迎核销与批次回礼豁免多处共用同一套口径，词表与判定收在
本模块、各消费方从这里单向取用。
"""

from __future__ import annotations

import re
from typing import Tuple

__all__ = [
    "ARRIVAL_ECHO_WORDS",
    "ARRIVAL_WELCOME_WORDS",
    "GREETING_WORDS",
    "VIEWER_GREETING_MARKERS",
    "find_name_pos",
    "is_greeting_sentence",
    "looks_like_viewer_greeting",
    "mentions_name",
    "mentions_name_or_short_form",
]

# 名字切主片段：中文连字或英文数字连串（如 "Player_abc" -> ["Player", "abc"]，"观众甲Abc" -> ["观众甲", "Abc"]）
_NAME_PART = re.compile(r"[A-Za-z0-9]+|[一-鿿]+")

# 进房/上线欢迎强特征词：无论是否正在回应观众弹幕，已欢迎过的人再次被用此类措辞欢迎都属于重复欢迎
ARRIVAL_WELCOME_WORDS: Tuple[str, ...] = (
    "欢迎",
    "进来了",
    "刚进来",
    "上线",
    "进来坐",
    "进来别客气",
    "随便坐",
    "新来的",
    "新面孔",
    "来到直播间",
)

# 进房/上线迎客弱特征词：非回复观众弹幕时属于顺口重复迎客，但观众发弹幕寒暄时常作正常呼应，不视作重复进房欢迎
ARRIVAL_ECHO_WORDS: Tuple[str, ...] = (
    "来啦",
    "来了",
)

# 进房/上线欢迎词全集（不含"好呀/你好/哈喽/嗨/早安/午安/晚上好"等日常问候回礼词，避免误剥对观众弹幕的正常打招呼）
GREETING_WORDS: Tuple[str, ...] = ARRIVAL_WELCOME_WORDS + ARRIVAL_ECHO_WORDS

# 观众弹幕的进房问候/报到特征词：弹幕内容命中其一才视作"她在对这位观众回礼问好"，
# 获得回礼豁免；普通话题弹幕（问游戏进度、闲聊）不在豁免之列，对已欢迎观众的
# 顺带欢迎句照常剥除（场107：观众弹幕问期末考，口播仍顺带"老马也来了，欢迎欢迎"）
VIEWER_GREETING_MARKERS: Tuple[str, ...] = (
    "你好",
    "你们好",
    "大家好",
    "各位好",
    "我来了",
    "俺来了",
    "来啦",
    "报到",
    "早上好",
    "上午好",
    "中午好",
    "下午好",
    "晚上好",
    "早安",
    "午安",
    "晚安",
    "哈喽",
    "哈罗",
    "hello",
)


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


def looks_like_viewer_greeting(text: str) -> bool:
    """判断一条观众弹幕是不是进房问候/报到类消息（"主播你好""我来啦""大家好"等）。

    用途：批次里的问候弹幕发送者才获得回礼豁免（她顺口呼应"来啦"不算重复欢迎）；
    普通话题弹幕的发送者不豁免，对已欢迎观众的顺带欢迎句照常剥除。判定只看
    内容特征词，与发送者是谁无关。
    """
    lowered = (text or "").strip().lower()
    if not lowered:
        return False
    return any(marker.lower() in lowered for marker in VIEWER_GREETING_MARKERS)


def mentions_name_or_short_form(name: str, text: str) -> bool:
    """文本是否以 ``name`` 的全名或其尾字双字简称点到这位观众/玩家（欢迎去重专用的放宽尺）。

    主播口播常把较长的昵称叫成末尾两个字（场107：进房名单「超级邪恶老马」，
    口播说「老马也来了」），全名子串匹配覆盖不到这种简称；仅在欢迎去重路径
    放宽到尾字双字简称（昵称至少 4 字且末两字都是汉字），通用名字匹配尺
    :func:`mentions_name` 保持严格口径不变。
    """
    if mentions_name(name, text):
        return True
    cleaned = (name or "").strip()
    if len(cleaned) < 4:
        return False
    trailing = cleaned[-2:]
    if not all("一" <= ch <= "鿿" for ch in trailing):
        return False
    return trailing.lower() in (text or "").lower()


def is_greeting_sentence(sentence: str, name: str, *, replying: bool = False) -> bool:
    """判断单句 ``sentence`` 是不是在重复欢迎 ``name`` 进房或上线（日常问候回礼与普通互动不算）。

    当 ``replying=True``（本轮正在回复该观众的弹幕/消息）时，仅识别强进房/上线欢迎词，
    把「来啦/来了」这类对观众寒暄的正常呼应也放行，避免误削回礼首句。
    """
    if not mentions_name_or_short_form(name, sentence):
        return False
    words = ARRIVAL_WELCOME_WORDS if replying else GREETING_WORDS
    return any(word in sentence for word in words)
