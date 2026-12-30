"""长台词按发声单位预算拆成多次合成的段。

发言管线把整条回复作为一次合成请求发给语音服务端，服务端对过长输入会截断
音频（只回开头一小段，文本越长截得越狠）。这里在客户端把超过预算的台词拆
成多段，每段单独请求合成、段内不超预算。拆段只发生在播放队列入队这一层，
业务事件与字幕仍整段一次，观察面不感知拆段。

切分规则：
- 只在句末标点（。！？…）切段；段尾句末标点保留在段内（引擎在句号处自然收束）；
- 引号内的停顿标点不算切点（引语里的感叹号不是这句话的结束）；
- 贪心打包：从头逐句累积，装得下就并进同一段，装不下在上一句末尾切段；
- 单句自身超预算时按 分号→逗号 的优先级找最接近中点的切点二分，递归到
  每块不超预算为止；无切点则整句保留（允许超预算），绝不硬切字符。

发声单位口径与 ``src.modules.tts.streaming_playback.estimate_text_features``
完全一致（中日韩汉字与字母数字计数，空白标点不计）——直接复用该函数，
不另立一份计数。
"""

from __future__ import annotations

from typing import List

from src.modules.tts.streaming_playback import estimate_text_features

__all__ = ["split_synthesis_segments"]


# 句末标点：只有它们是常规切点；分号与逗号是句内停顿，不算句末（只作单句
# 超预算时的兜底切点，见 ``_bisect_oversized``）
_SENTENCE_END_CHARS = "。！？…"
# 分号与逗号（半全角都认）：单句超预算兜底二分的切点字符，按此顺序取优先级
_FALLBACK_SPLIT_CHARS = ("；;", "，,")
# 引号配对表：开引号 → 对应闭引号。直角引号「」在出声规范化时已被删，这里
# 仍认全表，使本函数对未经规范化的文本同样成立。
_QUOTE_CLOSERS = {"“": "”", "『": "』", "「": "」", '"': '"'}


def _units(text: str) -> int:
    """文本的发声单位数（口径同 ``estimate_text_features``）。"""
    return estimate_text_features(text).units


def split_synthesis_segments(text: str, budget: int) -> List[str]:
    """把一段台词拆成若干段，每段的发声单位数都不超预算，按序逐段合成。

    预算 ``budget`` ≤ 0 表示不拆分（整段一次请求）；整段本就在预算内时
    原样单段返回。所有段按序拼接恒等于原文（逐句切片，不丢字符）；无切点
    的超长单句整句保留，允许超预算。
    """
    if budget <= 0:
        return [text]
    if _units(text) <= budget:
        return [text]
    chunks: List[str] = []
    for sentence in _split_top_level_sentences(text):
        if _units(sentence) <= budget:
            chunks.append(sentence)
        else:
            chunks.extend(_bisect_oversized(sentence, budget))
    return _pack_chunks(chunks, budget)


def _split_top_level_sentences(text: str) -> List[str]:
    """把文本切成句列表：每句带自己的句末标点，全部句子按序拼接等于原文。

    只在引号外的句末标点处断句；连用的句末标点（"！？""……"）归同一句、
    跟在句尾一起出声。引号配对用栈跟踪：开引号压栈、栈顶闭引号弹栈，栈空
    时遇到的句末标点才是切点。
    """
    sentences: List[str] = []
    start = 0
    quote_closers: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote_closers and ch == quote_closers[-1]:
            quote_closers.pop()
        elif ch in _QUOTE_CLOSERS:
            quote_closers.append(_QUOTE_CLOSERS[ch])
        elif not quote_closers and ch in _SENTENCE_END_CHARS:
            end = i + 1
            while end < n and text[end] in _SENTENCE_END_CHARS:
                end += 1
            sentences.append(text[start:end])
            start = end
            i = end
            continue
        i += 1
    if start < n:
        sentences.append(text[start:])
    return sentences


def _pack_chunks(chunks: List[str], budget: int) -> List[str]:
    """把句块贪心打包成段：装得下就并进当前段，装不下在上一块末尾切段。

    段数按从头累积的贪心取到最少能装下的段数；尾部没凑满的段在这里收口。
    """
    segments: List[str] = []
    current: List[str] = []
    current_units = 0
    for chunk in chunks:
        chunk_units = _units(chunk)
        if current and current_units + chunk_units > budget:
            segments.append("".join(current))
            current = []
            current_units = 0
        current.append(chunk)
        current_units += chunk_units
    if current:
        segments.append("".join(current))
    return segments


def _bisect_oversized(piece: str, budget: int) -> List[str]:
    """单句自身超预算时的兜底：按 分号→逗号 优先级找最接近中点的切点二分。

    每层先试分号、没有再试逗号；选中使左右两半发声单位最均衡的切点后对
    两半各自递归，直到每块不超预算。两级切点都没有（或切点后右侧为空）时
    整块保留——宁可超预算，不把话硬切成半个词。切点标点保留在左半段尾，
    引擎在标点停顿处自然收束。
    """
    total = _units(piece)
    if total <= budget:
        return [piece]
    for chars in _FALLBACK_SPLIT_CHARS:
        cuts = [pos for pos in _top_level_cut_positions(piece, chars) if pos < len(piece)]
        if cuts:
            best = min(cuts, key=lambda pos: abs(_units(piece[:pos]) - total / 2))
            return _bisect_oversized(piece[:best], budget) + _bisect_oversized(piece[best:], budget)
    return [piece]


def _top_level_cut_positions(text: str, chars: str) -> List[int]:
    """引号外切点字符的落刀位置（字符之后），引号内的停顿不算切点。"""
    positions: List[int] = []
    quote_closers: List[str] = []
    for i, ch in enumerate(text):
        if quote_closers and ch == quote_closers[-1]:
            quote_closers.pop()
        elif ch in _QUOTE_CLOSERS:
            quote_closers.append(_QUOTE_CLOSERS[ch])
        elif not quote_closers and ch in chars:
            positions.append(i + 1)
    return positions
