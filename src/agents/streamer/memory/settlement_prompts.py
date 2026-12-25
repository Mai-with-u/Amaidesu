"""下播整理各次模型调用的用户提示词：把原料 SettleMaterial 里的对应段落按固定版式拼成提示词文字。

只拼文字、不调模型：各次调用的系统提示词正文在 ``src/agents/streamer/prompts/``，用户提示词由这里的
函数从原料取段拼装。离线评测按同一个函数拼提示词，量的就是生产实际发出去的文字。
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, List, Sequence

from src.agents.streamer.memory.settle_cues import render_places
from src.modules.storage.models.memory import MemoryCorrection
from src.modules.storage.repos.memory_corrections import CORRECTION_VERDICT_LABELS

if TYPE_CHECKING:
    # SettleMaterial 只作类型注解引用：运行时不反向 import settle（依赖方向单向，settle → 本模块）
    from src.agents.streamer.memory.settle import SettleMaterial
    from src.agents.streamer.memory.settlement_validation import PendingReviewClaim


def _render_commitment_corrections(corrections: Sequence[MemoryCorrection]) -> str:
    """将本场针对承诺的场内更正与进展渲染为紧凑参考段，供下播「了结旧承诺」核对进展与已结案状态。"""
    lines: List[str] = []
    for item in corrections:
        if item.target_kind != "commitment" or item.commitment_id is None:
            continue
        quote_part = f"（依据「{item.evidence_quote}」）" if item.evidence_quote else ""
        if item.verdict == "progress":
            lines.append(f"- 约#{item.commitment_id} [本场进展·仍未了结] {item.summary}{quote_part}")
        else:
            label = CORRECTION_VERDICT_LABELS.get(item.verdict, item.verdict)
            lines.append(f"- 约#{item.commitment_id} [场内已结案·{label}] {item.summary}{quote_part}")
    if not lines:
        return ""
    return (
        "【本场承诺场内更正与进展（供核对：标「本场进展」的仍未了结；标「场内已结案」的已当场处理无需重复了结）】\n"
        + "\n".join(lines)
    )


def close_user_prompt(material: SettleMaterial) -> str:
    """了结那次调用的用户提示词：记录里还没了结的承诺 + 本场承诺进展/结案记录 + 本场台词 + 一句问法。

    问法列全四种了结（做完了、不做了、坦白做不到、换个方式兑现），与了结系统提示词的口径一致：
    只问"做完或不做了"的话，她当众说"那个我真弄不来"之后这条承诺了结不了，会一直留在记忆摘要里，
    她要么反复道歉，要么硬说做完了。离线评测按同一个函数拼提示词，量的就是生产实际发出去的文字。
    """
    commitment_notes = _render_commitment_corrections(material.corrections)
    return (
        f"【还没了结的承诺】\n{material.open_text}\n\n"
        + (f"{commitment_notes}\n\n" if commitment_notes else "")
        + f"【本场她说的话】\n{material.speech_text}\n\n"
        + (f"{material.records_text}\n\n" if material.records_text else "")
        + "请判断这些承诺里有哪些在这一场被她当众交代了结果：做完了、不做了、坦白做不到，或者换了个方式兑现。"
    )


def _archive_prompt_of(material: SettleMaterial) -> str:
    return (
        f"【上一份档案】\n{material.previous_text or '没有'}\n\n"
        + (f"{material.corrections_text}\n\n" if material.corrections_text else "")
        + f"【现行承诺表】\n{material.open_text or '没有'}\n\n"
        + f"【本场她说的话】\n{material.speech_text}\n\n"
        + (f"{material.players.archive_text}\n\n" if material.players.archive_text else "")
        + f"{material.games_text or '【本场没有玩游戏】'}\n\n"
        + (f"{material.records_text}\n\n" if material.records_text else "")
        + f"{render_places(material.places)}\n\n"
        "请写出这一场的档案。"
    )


def _commitment_prompt_of(material: SettleMaterial) -> str:
    return (
        f"【她能做的事】\n{material.abilities_text}\n\n"
        f"{material.games_text or '【本场没有玩游戏】'}\n\n"
        f"【还没了结的承诺】\n{material.open_text or '没有'}\n\n"
        f"【已了结的承诺】\n{material.closed_text or '没有'}\n\n"
        f"【已判误记的承诺（这些话不是承诺）】\n{material.void_text or '没有'}\n\n"
        f"【本场她说的话】\n{material.speech_text}\n\n"
        + (f"{material.players.text}\n\n" if material.players.text else "")
        + "请找出这一场她新答应的、还没兑现的事。"
    )


def _social_prompt_of(material: SettleMaterial) -> str:
    return f"{material.social.text}\n\n请核对本场证据，更新这个游戏环境的社交事实。"


def review_user_prompt(material: SettleMaterial, pending: Sequence["PendingReviewClaim"]) -> str:
    """复核那笔调用的用户提示词：与整理同一份【游戏记录】清单 + 待复核条目 + 一句判定问法。

    记录清单段与整理请求逐字相同（推理服务按相同文本块命中前缀缓存）；三条判定口径与输出
    格式由复核系统提示词（memory_settle_review_system）交代。离线评测按同一个函数拼提示词。
    """
    lines = []
    for index, item in enumerate(pending, start=1):
        when = datetime.fromtimestamp(max(0, int(item.at_ms)) / 1000).strftime("%H:%M")
        lines.append(f"{index}. 「{item.claim_text}」（游戏 {item.game}，她说这句的时刻 {when}）")
    return (
        (f"{material.records_text}\n\n" if material.records_text else "")
        + "【待复核的完成说法】\n"
        + "\n".join(lines)
        + "\n\n"
        + "请逐条判断【游戏记录】里的记录能不能证明该说法确实在游戏里做成了，按复核规矩输出 JSON。"
    )
