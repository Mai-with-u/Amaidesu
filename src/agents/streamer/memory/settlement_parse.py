"""下播整理读模型输出的解析：从模型原文取 JSON 对象与列表字段，认不出时按整场输出读不懂处理。

解析层是整理管线里最底层的纯函数层（只读模型原文与台词行字段，不调模型、不碰库），整场整理的错误
类型 SettleError 也定义在这里，供 settle 的取料、调用、校验各环节向上引用（依赖方向单向：settle → 本模块）。
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Tuple

from src.modules.logging import get_logger

if TYPE_CHECKING:
    # 仅类型注解引用：运行时不反向 import settle（依赖方向单向，settle → 本模块）
    from src.agents.streamer.memory.settle import SettleMaterial
    from src.modules.storage.models.chat import SettleSpeechLine

# 与 settle.py 取同一个日志名：整理管线的日志按 SessionSettler 过滤，跨文件保持同一来源可见
logger = get_logger("SessionSettler")


class SettleError(Exception):
    """这一场整理不下去（模型调用失败、输出读不懂、取料失败）。"""


def parse_json_object(text: str) -> Dict[str, Any]:
    """从模型输出里取出 JSON 对象；取不出抛 SettleError。

    只按第一个左花括号到最后一个右花括号截取：模型常见地加一句开场白、或者把 JSON
    包在代码块里，这两种都能救回来；截出来的不是合法对象就算这一场输出读不懂。
    """
    cleaned = (text or "").strip()
    if not cleaned:
        raise SettleError("模型返回空内容")
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
        raise SettleError("模型输出里没有 JSON 对象")
    try:
        data = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError as exc:
        raise SettleError(f"模型输出的 JSON 读不懂：{exc}") from exc
    if not isinstance(data, dict):
        raise SettleError("模型输出的不是 JSON 对象")
    return data


# 承诺那次输出里排在最后的玩家自述字段：输出被截断时多半断在这一段
_PLAYER_CANDIDATES_KEY = '"player_candidates"'


def parse_commitment_output(text: str) -> Tuple[Dict[str, Any], bool]:
    """承诺那次的输出：整段读不懂、而去掉最后的 ``player_candidates`` 后读得懂时，只丢自述、用前面的。

    玩家自述排在输出最后，输出到长度上限被截断时多半断在这一段；它是附带的，不该让承诺与"她说欠着"
    跟着整场重来、下次再白调一遍模型。断在自述之前的照旧算整场输出读不懂。
    返回（解析出的对象, 自述是否因截断被丢掉）。
    """
    try:
        return parse_json_object(text), False
    except SettleError as exc:
        cleaned = (text or "").strip()
        start = cleaned.find("{")
        cut = cleaned.find(_PLAYER_CANDIDATES_KEY)
        if start < 0 or cut <= start:
            raise
        head = cleaned[start:cut].rstrip().rstrip(",")
        try:
            data = json.loads(f"{head}}}")
        except json.JSONDecodeError:
            raise exc from None
        if not isinstance(data, dict):
            raise exc from None
        return data, True


def _parse_commitment_step(raw: Any, material: SettleMaterial) -> Dict[str, Any]:
    """找承诺那笔的输出解析：顺带报告自述段被截断丢掉的情况。"""
    data, candidates_cut = parse_commitment_output(raw)
    if candidates_cut:
        logger.warning(f"场次 {material.live_session_id}：找承诺那次的输出断在玩家自述那段，本场不出自述候选")
    return data


def _reply_player_of(line: SettleSpeechLine) -> Optional[int]:
    """这一行台词在回应的玩家；它在回一条弹幕时不算（对象是那位观众）。

    台词落库时已经不再给回弹幕的行记回应玩家；升级前落库的行可能两样都记了，这里再挡一次，
    答应观众的事不会因为那一窗恰好只有一位玩家开口就记到玩家头上。
    """
    if line.reply_player_id is None or line.reply_chat_id is not None:
        return None
    return int(line.reply_player_id)


def _list_field(data: Mapping[str, Any], key: str) -> List[Any]:
    """模型输出里取一个列表字段：缺失当空列表，不是列表按输出读不懂处理。"""
    rows = data.get(key)
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise SettleError(f"模型输出的 {key} 不是列表")
    return rows
