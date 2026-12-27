"""按游戏实际结果向主播说明哪些动作已停、仍在安全收尾、来不及撤回或待核实。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List

__all__ = ["GoalStopOutcome", "cancel_receipt", "stop_goal_label", "stop_receipt"]

# 能力名的命名空间前缀：念给主播没有信息量
_ABILITY_PREFIX = "maicraft:"


@dataclass
class GoalStopOutcome:
    """一次直连取消在跑目标的结果：停下的目标与没停住的目标（都按目标在做什么列出；没停住的原因只进日志）。"""

    stopping: List[str] = field(default_factory=list)
    completed: List[str] = field(default_factory=list)
    stopped: List[str] = field(default_factory=list)
    not_stopped: List[str] = field(default_factory=list)


def stop_goal_label(ability: str, purpose: str) -> str:
    """回执里怎么称呼一个目标：有目的写目的（"挖铁矿"），没有就写去掉前缀的能力名（"gather"）。"""
    return purpose.strip() or ability.removeprefix(_ABILITY_PREFIX)


def _goals_part(outcome: GoalStopOutcome) -> str:
    """目标的实际处境，未确认停止的动作不能报成已经停稳。"""
    if outcome.stopping or outcome.completed:
        parts = []
        for labels, status in (
            (outcome.stopped, "已停止"),
            (outcome.stopping, "正在安全停手"),
            (outcome.completed, "已经结束，来不及撤回"),
            (outcome.not_stopped, "待核实"),
        ):
            if labels:
                parts.append("、".join(labels) + status)
        return "，".join(parts)
    if not outcome.stopped and not outcome.not_stopped:
        return "当时没有在跑的目标"
    if not outcome.not_stopped:
        return f"在跑的目标都停下了（{'、'.join(outcome.stopped)}）"
    parts: List[str] = []
    if outcome.stopped:
        parts.append(f"停下了{'、'.join(outcome.stopped)}")
    parts.append(f"{'、'.join(outcome.not_stopped)}没停住，可能还在做")
    return "；".join(parts)


def stop_receipt(outcome: GoalStopOutcome, *, held_delegations: int, cancel_delegations: bool) -> str:
    """急停回执：被叫停了 → 目标停没停住 → 手上的活撤没撤（默认不撤，活还留着）。

    ``held_delegations`` 是叫停前手上记着的委派单数：没有活就不提活的去留，
    免得她以为手上还有一件事。
    """
    text = f"游戏里的动作被叫停了：{_goals_part(outcome)}"
    if cancel_delegations:
        text += "；手上的活也撤了" if held_delegations else "；手上本来没有活"
    elif held_delegations:
        text += "；手上的活还留着，等下一步安排"
    return text


def cancel_receipt(outcome: GoalStopOutcome, *, cancelled: bool, by_operator: bool) -> str:
    """撤单回执：手上的活撤没撤成 → 目标停没停住。

    我自己撤的说"我撤掉了"；后台撤的只说"被撤掉了"，不点是谁撤的（她照着念也不会说出后台的人）。
    目标在核对任务号之前就先叫停了（让游戏立刻停手），所以没撤成时目标那一段照样如实写。
    """
    if by_operator:
        head = "游戏里手上的活被撤掉了" if cancelled else "要撤的活游戏这边没找到，没撤成"
    else:
        head = "我撤掉了游戏里手上的活" if cancelled else "我要撤的活游戏这边没找到，没撤成"
    return f"{head}：{_goals_part(outcome)}"
